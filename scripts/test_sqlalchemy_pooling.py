"""Does SQLAlchemy pooling suffer the .NET token-rotation leak?

In .NET, MySqlConnector keys its pools by connection STRING. The IAM token is the
password, so it is part of that string -- every token rotation silently mints a brand
new pool, and the abandoned pool's sockets are never reaped (ConnectionIdleTimeout is
only enforced when that pool is next asked for a connection, which never happens).

SQLAlchemy's idiomatic shape is different: ONE long-lived Engine whose pool identity is
the Engine object, with the token injected per PHYSICAL connect via the "do_connect"
event hook. The token therefore never participates in pool identity. That *should* make
the failure mode impossible -- this script proves it rather than assuming it, and then
reproduces the leak deliberately with the anti-pattern (a new Engine per rotation) so
there is a positive control showing the measurement can detect a leak at all.

Server-side truth comes from a SEPARATE, non-pooled connection querying
information_schema.processlist, not from SQLAlchemy's own bookkeeping -- the whole
question is whether the client's idea of its pool matches reality. Rows are matched
against the thread ids this run actually opened, because anything else connecting as the
same DB user (a concurrent test, a Lambda) would otherwise be counted as a leak.

Usage:
  python test_sqlalchemy_pooling.py --db-host ... --region ... --db-user ... \
      --db-name ... --ssl-ca-path ... [--pool-size 5] [--rotations 4] [--out results.json]
"""

import argparse
import hashlib
import json
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

try:
    import sqlalchemy
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.engine import URL
except ImportError:
    # Checked before the local import so the actionable message wins: sqlalchemy is the
    # one dependency the other scripts in this directory do not already pull in.
    sys.stderr.write(
        "sqlalchemy is not installed in this interpreter.\n"
        f"  {sys.executable} -m pip install 'sqlalchemy>=2.0'\n"
        "(pymysql and the iam_mysql_auth package are already required by the other\n"
        "scripts in this directory; only sqlalchemy is missing.)\n"
    )
    raise SystemExit(2)

from iam_mysql_auth import generate_auth_token, get_connection  # noqa: E402


class ConnectRecorder:
    """Counts PHYSICAL connects and fingerprints the token each one used.

    Physical connects are the only place a token is needed. If the pool is doing its
    job this number stays far below the number of logical sessions.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.connects = 0
        self.token_fingerprints = []  # (sha256[:12], X-Amz-Date) per physical connect
        self.backend_ids = set()      # server thread id of every physical connect

    def add_backend_id(self, cid):
        # Counting processlist rows cannot tell OUR sessions from anyone else's using the
        # same DB user (a concurrent test run, a Lambda, a Databricks job). Only the set
        # of thread ids this engine actually opened can, so record it at connect time.
        with self._lock:
            self.backend_ids.add(cid)

    def tracked_ids(self):
        with self._lock:
            return set(self.backend_ids)

    def record(self, token):
        # The token is a presigned URL; X-Amz-Date has 1-second granularity, so two
        # tokens minted inside the same second are byte-identical. Keeping the date
        # alongside the digest makes "same token" vs "same second" distinguishable.
        try:
            amz_date = parse_qs(urlparse("https://" + token).query).get("X-Amz-Date", [""])[0]
        except Exception:  # noqa: BLE001
            amz_date = ""
        fp = (hashlib.sha256(token.encode()).hexdigest()[:12], amz_date)
        with self._lock:
            self.connects += 1
            self.token_fingerprints.append(fp)

    def snapshot(self):
        with self._lock:
            return {
                "physical_connects": self.connects,
                "distinct_tokens": len({f[0] for f in self.token_fingerprints}),
                "distinct_token_timestamps": len({f[1] for f in self.token_fingerprints}),
            }


def build_engine(a, recorder, pool_size, max_overflow):
    """One Engine, stable pool, fresh token injected per physical connect.

    The URL deliberately carries NO password. Anything in the URL would be baked into
    the Engine at construction time and go stale; cparams is rewritten on every physical
    connect, which is the only moment RDS actually checks the token.
    """
    url = URL.create(
        "mysql+pymysql",
        username=a.db_user,
        host=a.db_host,
        port=a.db_port,
        database=a.db_name,
    )
    engine = create_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=a.pre_ping,
        pool_timeout=a.connect_timeout,
        # Serverless v2 with min_capacity=0 can take ~8s to wake; a stingy timeout here
        # produces failures that look like auth errors but are not.
        connect_args={"ssl_ca": a.ssl_ca_path, "connect_timeout": a.connect_timeout},
    )

    @event.listens_for(engine, "do_connect")
    def _inject_iam_token(dialect, conn_rec, cargs, cparams):  # noqa: ANN001
        token = generate_auth_token(
            host=a.db_host, port=a.db_port, region=a.region, db_user=a.db_user
        )
        cparams["password"] = token
        recorder.record(token)
        return None  # let SQLAlchemy do the actual connect with the patched cparams

    @event.listens_for(engine, "connect")
    def _record_backend_id(dbapi_conn, conn_rec):  # noqa: ANN001
        # Fires once per NEW physical connection, before the pool hands it out. Asking
        # the socket for its own CONNECTION_ID() is the only way to attribute a
        # processlist row to this engine rather than to whatever else shares the DB user.
        with dbapi_conn.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            recorder.add_backend_id(cur.fetchone()[0])

    return engine


# A Serverless v2 cluster at min_capacity=0 can answer a cold connect with 1040
# "Too many connections" while it is still ramping. Retrying only that (and raw socket
# failures) keeps a scaling artifact from being reported as a pooling result. 1045 is
# never retried -- an auth failure is a real finding.
_TRANSIENT_ERRNOS = {1040, 2003, 2006, 2013}


def _observer_connection(a):
    last = None
    for attempt in range(a.observer_retries + 1):
        try:
            return get_connection(
                host=a.db_host, port=a.db_port, region=a.region, db_user=a.db_user,
                database=a.db_name, ssl_ca_path=a.ssl_ca_path,
                connect_timeout=a.connect_timeout,
            )
        except Exception as e:  # noqa: BLE001
            errno = e.args[0] if e.args and isinstance(e.args[0], int) else None
            if errno not in _TRANSIENT_ERRNOS or attempt == a.observer_retries:
                raise
            last = f"{type(e).__name__}: {e}"
            print(f"    [observer] transient {last}; retrying "
                  f"({attempt + 1}/{a.observer_retries})", flush=True)
            time.sleep(5)
    raise RuntimeError(last)


def server_sessions(a, label=None, tracked=None):
    """Observe backend sessions for our DB user from OUTSIDE any pool.

    Without the PROCESS privilege a MySQL user only sees its own threads in
    processlist, which is exactly the scope we want. The observing connection is itself
    one of those threads, so it is removed by its own CONNECTION_ID() rather than by
    subtracting 1 -- an assumed count is what turns one surprise row into an off-by-one.

    Two numbers come back and they are NOT interchangeable:
      attributed -- every session for this DB user. Polluted by anything else connecting
                    as that user, so it is context only, never an assertion.
      ours       -- processlist intersected with the thread ids this run actually opened.
                    The only number safe to assert on. A concurrent unrelated test run
                    was once observed adding 30+ sessions, which flipped both the
                    rotation verdict and the anti-pattern control to the wrong answer.
    """
    time.sleep(a.settle)  # closed sockets take a moment to leave processlist
    c = _observer_connection(a)
    try:
        with c.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            observer_id = cur.fetchone()[0]
            cur.execute(
                "SELECT id FROM information_schema.processlist WHERE user = %s",
                (a.db_user,),
            )
            ids = {r[0] for r in cur.fetchall()}
    finally:
        c.close()
    raw = len(ids)
    ids.discard(observer_id)
    attributed = len(ids)
    ours = len(ids & tracked) if tracked else 0
    if label:
        print(f"    [observer] {label}: ours={ours} "
              f"all_sessions_for_user={attributed} (raw={raw})", flush=True)
    return {"label": label, "raw": raw, "attributed": attributed, "ours": ours}


def one_session(engine):
    """A logical session: check out, query, return to pool."""
    with engine.connect() as conn:
        return conn.execute(text("SELECT CONNECTION_ID()")).scalar()


def hold_n(engine, n):
    """Hold n connections open SIMULTANEOUSLY, then return them all to the pool.

    Holding is what forces distinct physical connects -- sequential sessions would just
    hand back the same socket.
    """
    conns = []
    try:
        for _ in range(n):
            conns.append(engine.connect())
        for c in conns:
            c.execute(text("SELECT 1")).scalar()
    finally:
        for c in conns:
            c.close()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db-host", required=True)
    p.add_argument("--db-port", type=int, default=3306)
    p.add_argument("--region", required=True)
    p.add_argument("--db-user", required=True)
    p.add_argument("--db-name", required=True)
    p.add_argument("--ssl-ca-path", required=True)
    p.add_argument("--pool-size", type=int, default=5)
    p.add_argument("--max-overflow", type=int, default=5)
    p.add_argument("--sessions", type=int, default=20,
                   help="sequential logical sessions used to prove reuse")
    p.add_argument("--rotations", type=int, default=4,
                   help="token rotations to force on the single stable Engine")
    p.add_argument("--leaked-engines", type=int, default=4,
                   help="anti-pattern: Engines created and never disposed")
    p.add_argument("--leak-conns-per-engine", type=int, default=3)
    p.add_argument("--rotation-sleep", type=float, default=1.2,
                   help="seconds between rotations so each token gets a distinct X-Amz-Date")
    p.add_argument("--settle", type=float, default=2.0,
                   help="seconds to wait before each processlist observation; a socket we "
                        "just closed can still be in processlist for ~a second, which "
                        "would read as a connection the pool failed to reclaim")
    p.add_argument("--connect-timeout", type=int, default=60)
    p.add_argument("--observer-retries", type=int, default=3,
                   help="retries for the observing connection on transient errors only")
    p.add_argument("--pre-ping", action="store_true",
                   help="enable pool_pre_ping (recommended in prod; off here for clean counts)")
    p.add_argument("--out", default="-")
    a = p.parse_args()

    results = {
        "sqlalchemy_version": sqlalchemy.__version__,
        "config": {
            "pool_size": a.pool_size, "max_overflow": a.max_overflow,
            "sessions": a.sessions, "rotations": a.rotations,
            "leaked_engines": a.leaked_engines,
            "leak_conns_per_engine": a.leak_conns_per_engine,
            "pre_ping": a.pre_ping,
        },
    }
    print(f"sqlalchemy {sqlalchemy.__version__}  pool_size={a.pool_size} "
          f"max_overflow={a.max_overflow}", flush=True)

    baseline = server_sessions(a, "baseline (before any engine)")
    results["baseline"] = baseline
    if baseline["attributed"] != 0:
        print(f"  NOTE: {baseline['attributed']} pre-existing session(s) for {a.db_user} -- "
              "something else is using this DB user concurrently. Harmless: assertions use "
              "'ours', which counts only thread ids this run opened.", flush=True)

    recorder = ConnectRecorder()
    engine = build_engine(a, recorder, a.pool_size, a.max_overflow)

    # --- 1. does the pool actually reuse the backend connection? -----------------
    print(f"\n[1] {a.sessions} sequential sessions on ONE engine", flush=True)
    conn_ids = [one_session(engine) for _ in range(a.sessions)]
    snap1 = recorder.snapshot()
    obs1 = server_sessions(a, "after sequential sessions", recorder.tracked_ids())
    reuse_ok = len(set(conn_ids)) == 1 and snap1["physical_connects"] == 1
    print(f"    backend CONNECTION_ID()s seen: {sorted(set(conn_ids))}", flush=True)
    print(f"    physical connects: {snap1['physical_connects']} for {a.sessions} sessions "
          f"-> reuse={'YES' if reuse_ok else 'NO'}", flush=True)
    results["phase1_pooling"] = {
        "logical_sessions": a.sessions,
        "distinct_backend_connection_ids": len(set(conn_ids)),
        "backend_connection_ids": sorted(set(conn_ids)),
        "physical_connects": snap1["physical_connects"],
        "server_sessions": obs1,
        "pool_reuses_connection": reuse_ok,
    }

    # --- 2. rotate the token repeatedly; does the pool fragment? -----------------
    # dispose() invalidates every pooled socket, so the next checkout must physically
    # reconnect and therefore must mint a new token. This is the SQLAlchemy equivalent
    # of "the app rotated its credential". If the .NET failure mode existed here, each
    # rotation would strand pool_size open sockets and the server count would climb.
    print(f"\n[2] {a.rotations} token rotations on the SAME engine "
          f"(dispose -> refill pool to {a.pool_size})", flush=True)
    rotation_obs = []
    for i in range(a.rotations):
        time.sleep(a.rotation_sleep)
        engine.dispose()
        hold_n(engine, a.pool_size)
        snap = recorder.snapshot()
        obs = server_sessions(a, f"after rotation {i + 1}", recorder.tracked_ids())
        rotation_obs.append({
            "rotation": i + 1,
            "cumulative_physical_connects": snap["physical_connects"],
            "cumulative_distinct_tokens": snap["distinct_tokens"],
            "server_sessions": obs,
        })
        print(f"    rotation {i + 1}: cumulative physical connects="
              f"{snap['physical_connects']}, distinct tokens={snap['distinct_tokens']}, "
              f"open server sessions={obs['ours']}", flush=True)

    rot_counts = [r["server_sessions"]["ours"] for r in rotation_obs]
    snap2 = recorder.snapshot()
    # Falsifiable: if rotations stranded connections, max would be ~pool_size*rotations.
    # No baseline term -- "ours" already excludes every session this run did not open.
    bound = a.pool_size
    rotation_bounded = bool(rot_counts) and max(rot_counts) <= bound
    fragmented_projection = a.pool_size * a.rotations
    print(f"    open sessions across rotations: {rot_counts} "
          f"(bounded expectation <= {bound}; if fragmented would approach "
          f"{fragmented_projection})", flush=True)
    results["phase2_token_rotation"] = {
        "rotations": rotation_obs,
        "open_sessions_per_rotation": rot_counts,
        "bounded_expectation": bound,
        "fragmented_projection": fragmented_projection,
        "total_physical_connects": snap2["physical_connects"],
        "distinct_tokens_used": snap2["distinct_tokens"],
        "distinct_token_timestamps": snap2["distinct_token_timestamps"],
        "pool_stayed_bounded": rotation_bounded,
    }

    # --- 3. exceed pool_size: overflow must be discarded, not accumulated ---------
    over = a.pool_size + a.max_overflow
    print(f"\n[3] hold {over} simultaneous connections (pool_size+max_overflow), "
          "then release", flush=True)
    conns = []
    try:
        for _ in range(over):
            conns.append(engine.connect())
        for c in conns:
            c.execute(text("SELECT 1")).scalar()
        peak = server_sessions(a, "at peak (all held)", recorder.tracked_ids())
    finally:
        for c in conns:
            c.close()
    after_release = server_sessions(a, "after release", recorder.tracked_ids())
    overflow_reclaimed = after_release["ours"] <= bound
    print(f"    peak={peak['ours']}  after_release={after_release['ours']} "
          f"(overflow reclaimed={'YES' if overflow_reclaimed else 'NO'})", flush=True)
    results["phase3_overflow"] = {
        "held_simultaneously": over,
        "peak": peak,
        "after_release": after_release,
        "steady_state_bound": bound,
        "overflow_reclaimed": overflow_reclaimed,
    }

    engine.dispose()
    post_dispose = server_sessions(a, "after disposing the good engine",
                                   recorder.tracked_ids())
    results["phase3_overflow"]["after_dispose"] = post_dispose

    # --- 4. ANTI-PATTERN: a new Engine per rotation, never disposed ---------------
    # The direct analogue of the .NET leak. Each Engine is an independent pool; nothing
    # reaps it while a reference is alive. pool_size is set to the number of connections
    # held so they are retained by the pool rather than treated as overflow (overflow
    # connections ARE closed on return, which would hide the leak).
    print(f"\n[4] ANTI-PATTERN: {a.leaked_engines} new Engines "
          f"({a.leak_conns_per_engine} conns each), none disposed", flush=True)
    leaked, leak_obs = [], []
    leak_recorder = ConnectRecorder()
    for i in range(a.leaked_engines):
        time.sleep(a.rotation_sleep)
        e = build_engine(a, leak_recorder, a.leak_conns_per_engine, 0)
        leaked.append(e)  # holding the reference is what makes this a leak
        hold_n(e, a.leak_conns_per_engine)
        obs = server_sessions(a, f"after leaked engine {i + 1}", leak_recorder.tracked_ids())
        leak_obs.append({"engine": i + 1, "server_sessions": obs})
        print(f"    engine {i + 1}: open server sessions={obs['ours']}", flush=True)

    leak_counts = [o["server_sessions"]["ours"] for o in leak_obs]
    expected_if_leaking = a.leaked_engines * a.leak_conns_per_engine
    leak_reproduces = bool(leak_counts) and leak_counts[-1] > leak_counts[0]

    for e in leaked:
        e.dispose()
    post_cleanup = server_sessions(a, "after disposing every leaked engine",
                                   leak_recorder.tracked_ids())
    # If disposal does not release them, the growth was not ours and the whole
    # attribution above is suspect -- so this check is load-bearing, not cosmetic.
    attribution_confirmed = post_cleanup["ours"] == 0
    print(f"    growth {leak_counts} (would reach ~{expected_if_leaking} if fully leaking); "
          f"after disposing all: {post_cleanup['ours']}", flush=True)
    results["phase4_antipattern"] = {
        "engines": leak_obs,
        "open_sessions_after_each_engine": leak_counts,
        "expected_if_fully_leaking": expected_if_leaking,
        "connects": leak_recorder.snapshot(),
        "accumulates": leak_reproduces,
        "after_disposing_all": post_cleanup,
        "attribution_confirmed_by_cleanup": attribution_confirmed,
    }

    # --- verdict -----------------------------------------------------------------
    reproduces = not (reuse_ok and rotation_bounded and overflow_reclaimed)
    results["verdict"] = {
        "pool_reuses_connections": reuse_ok,
        "token_rotation_fragments_pool": not rotation_bounded,
        "dotnet_failure_mode_reproduces_with_single_engine": reproduces,
        "dotnet_failure_mode_reproduces_with_engine_per_token": leak_reproduces,
        "evidence": {
            "sessions_per_physical_connect": f"{a.sessions}:{snap1['physical_connects']}",
            "distinct_tokens_used": snap2["distinct_tokens"],
            "open_sessions_per_rotation": rot_counts,
            "open_sessions_per_leaked_engine": leak_counts,
        },
    }

    print("\n=== VERDICT ===", flush=True)
    print(f"  single stable Engine + do_connect token injection: "
          f"{'LEAKS' if reproduces else 'does NOT reproduce the .NET failure mode'} "
          f"({snap2['distinct_tokens']} distinct tokens, "
          f"{snap2['physical_connects']} physical connects, open sessions {rot_counts})",
          flush=True)
    print(f"  new Engine per token rotation (anti-pattern): "
          f"{'LEAKS' if leak_reproduces else 'did NOT leak'} "
          f"(open sessions {leak_counts}, released on dispose="
          f"{attribution_confirmed})", flush=True)

    text_out = json.dumps(results, indent=2)
    if a.out == "-":
        print(text_out)
    else:
        with open(a.out, "w") as f:
            f.write(text_out)
        print(f"\nwrote {a.out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
