"""Find the real concurrent-connection ceiling, and prove IAM auth is not what caps it.

Aurora Serverless v2 derives max_connections from the current ACU, and this cluster is
capped at max_capacity=1 ACU, so the ceiling is expected to be modest. A modest ceiling
is a legitimate finding -- what actually matters is WHICH error ends the ramp:

  1040 "Too many connections"  -> server capacity. Expected, fixable with capacity/pooling.
  1045 "Access denied"         -> IAM auth degrading under load. A significant finding,
                                  because 1045 is also what an expired token looks like.
  socket timeout               -> scale-up latency, not a hard limit at all.

Connections are HELD open as the ramp climbs (closing them would measure nothing) and
every one is closed in a finally block, because leaked connections would eat the same
budget the next test needs.

Usage:
  python test_max_connections.py --db-host ... --region ... --db-user ... --db-name ... \
      --ssl-ca-path ... [--step 10] [--max 120] [--out results.json]
"""

import argparse
import json
import os
import socket
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pymysql

from iam_mysql_auth import generate_auth_token

# The codes we need to tell apart. Everything else is lumped into "other" rather than
# guessed at, so an unexpected failure cannot masquerade as a known one.
ER_TOO_MANY_CONNECTIONS = 1040
ER_ACCESS_DENIED = 1045
ER_USER_LIMIT_REACHED = 1203
CR_CONN_HOST_ERROR = 2003
CR_SERVER_LOST = 2013

MODE_MEANING = {
    "server_too_many_connections": "server capacity limit (expected ceiling)",
    "user_resource_limit": "per-user max_user_connections limit, not a global one",
    "auth_access_denied": "AUTH FAILURE under load -- IAM auth is implicated",
    "socket_timeout": "network / Serverless v2 scale-up latency, not a hard limit",
    "network_error": "could not reach the endpoint at all",
    "token_generation_failed": "SigV4 token generation failed client-side",
    "other": "unclassified",
}

# A rung is opened in parallel, so a batch can end with a MIX of modes -- typically a few
# 1040s plus, if IAM auth really is degrading, a 1045. Which one gets reported as the
# limiting factor must not depend on which thread happened to land first in the list, or
# the single finding this test exists to catch would be reported only by luck. Lower sorts
# first = more diagnostically significant.
MODE_SIGNIFICANCE = {
    "auth_access_denied": 0,
    "user_resource_limit": 1,
    "server_too_many_connections": 2,
    "token_generation_failed": 3,
    "other": 4,
    "network_error": 5,
    "socket_timeout": 6,
}


def classify_error(exc):
    """Map an exception to a failure mode. The mode, not the count, is the finding."""
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
    text = f"{type(exc).__name__}: {exc}"

    if code == ER_TOO_MANY_CONNECTIONS:
        mode = "server_too_many_connections"
    elif code == ER_ACCESS_DENIED:
        mode = "auth_access_denied"
    elif code == ER_USER_LIMIT_REACHED:
        mode = "user_resource_limit"
    # Order matters: pymysql reports a connect timeout as OperationalError(2003, "...
    # (timed out)"), so the timeout test has to run before the generic 2003 test.
    elif isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in text.lower():
        mode = "socket_timeout"
    elif code in (CR_CONN_HOST_ERROR, CR_SERVER_LOST):
        mode = "network_error"
    else:
        mode = "other"

    return {"mode": mode, "code": code, "error": text}


def _stats(samples):
    if not samples:
        return {}
    return {"count": len(samples),
            "min": round(min(samples), 3),
            "median": round(statistics.median(samples), 3),
            "max": round(max(samples), 3)}


def open_one(cfg):
    """Open one held connection, timing token generation and TCP/TLS connect apart.

    Splitting the two phases is what lets the report say IAM auth was or was not the
    bottleneck instead of asserting it. A fresh token per connection is also the safer
    choice: one shared token could expire during a slow ramp and surface as 1045, the
    exact error this test exists to attribute correctly.
    """
    t0 = time.perf_counter()
    try:
        token = generate_auth_token(host=cfg["host"], port=cfg["port"],
                                    region=cfg["region"], db_user=cfg["db_user"])
    except Exception as e:  # noqa: BLE001
        # Read the clock only after the call returns -- computing it inside the result
        # literal would time the work that has not happened yet.
        elapsed = time.perf_counter() - t0
        return {"ok": False, "phase": "token", "token_seconds": elapsed,
                "mode": "token_generation_failed", "code": None,
                "error": f"{type(e).__name__}: {e}"}
    t1 = time.perf_counter()
    token_seconds = t1 - t0

    try:
        conn = pymysql.connect(host=cfg["host"], port=cfg["port"], user=cfg["db_user"],
                               password=token, database=cfg["database"],
                               ssl_ca=cfg["ssl_ca_path"],
                               connect_timeout=cfg["connect_timeout"])
    except Exception as e:  # noqa: BLE001
        elapsed = time.perf_counter() - t1
        result = {"ok": False, "phase": "connect", "token_seconds": token_seconds,
                  "connect_seconds": elapsed}
        result.update(classify_error(e))
        return result
    connect_seconds = time.perf_counter() - t1

    return {"ok": True, "conn": conn, "token_seconds": token_seconds,
            "connect_seconds": connect_seconds}


def read_server_context(cfg):
    """Read the server's own view of its limits before spending any of them."""
    result = {}
    opened = open_one(cfg)
    if not opened["ok"]:
        result["error"] = opened["error"]
        result["mode"] = opened["mode"]
        return result
    conn = opened["conn"]
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT @@max_connections, @@max_user_connections, @@version")
            row = cur.fetchone()
            result["max_connections"] = int(row[0])
            result["max_user_connections"] = int(row[1])
            result["version"] = row[2]
            # Not every engine build exposes these; a missing one is not a test failure.
            for name, var in (("aurora_version", "@@aurora_version"),
                              ("innodb_read_io_threads", "@@innodb_read_io_threads")):
                try:
                    cur.execute(f"SELECT {var}")
                    result[name] = cur.fetchone()[0]
                except Exception as e:  # noqa: BLE001
                    result[name] = f"unavailable: {type(e).__name__}"
            result["threads_connected_baseline"] = _threads_connected(conn)
        result["first_connect_seconds"] = round(opened["connect_seconds"], 3)
    finally:
        conn.close()
    return result


def _threads_connected(conn):
    """The server's own count, as a cross-check on the count we think we are holding."""
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW GLOBAL STATUS LIKE 'Threads_connected'")
            row = cur.fetchone()
            return int(row[1]) if row else None
    except Exception:  # noqa: BLE001
        return None


def _probe(conn):
    """Confirm an already-held connection is still usable, not silently reaped."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            return cur.fetchone()[0] == 1
    except Exception:  # noqa: BLE001
        return False


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db-host", default=os.environ.get("DB_HOST"))
    p.add_argument("--db-port", type=int, default=int(os.environ.get("DB_PORT", "3306")))
    p.add_argument("--region", default=os.environ.get("AWS_REGION"))
    p.add_argument("--db-user", default=os.environ.get("DB_USER"))
    p.add_argument("--db-name", default=os.environ.get("DB_NAME"))
    p.add_argument("--ssl-ca-path", default=os.environ.get("SSL_CA_PATH"))
    p.add_argument("--step", type=int, default=10,
                   help="connections opened in parallel per rung of the ramp")
    p.add_argument("--max", type=int, default=120,
                   help="stop climbing here even if nothing has failed")
    # Serverless v2 at min_capacity=0 has to wake up: a cold connect was measured at 8s,
    # and the scale-up under load is slower still. A short timeout fails the test, not the DB.
    p.add_argument("--connect-timeout", type=int, default=60)
    p.add_argument("--out", default="-")
    a = p.parse_args()

    missing = [n for n in ("db_host", "region", "db_user", "db_name", "ssl_ca_path")
               if not getattr(a, n)]
    if missing:
        p.error("missing required config: " + ", ".join("--" + m.replace("_", "-")
                                                        for m in missing))
    # A step of 0 would leave the ramp unable to grow and ThreadPoolExecutor(max_workers=0)
    # raises anyway, so fail on the argument rather than mid-ramp.
    if a.step < 1:
        p.error("--step must be at least 1")

    cfg = {"host": a.db_host, "port": a.db_port, "region": a.region,
           "db_user": a.db_user, "database": a.db_name, "ssl_ca_path": a.ssl_ca_path,
           "connect_timeout": a.connect_timeout}

    results = {"config": {"db_host": a.db_host, "db_port": a.db_port, "region": a.region,
                          "db_user": a.db_user, "db_name": a.db_name,
                          "step": a.step, "max": a.max,
                          "connect_timeout": a.connect_timeout}}

    # Pay the one-off STS/credential cost before anything is timed, so the first rung
    # of the ramp is not slandered by ~400ms of client construction.
    generate_auth_token(host=a.db_host, port=a.db_port, region=a.region, db_user=a.db_user)

    print("reading server limits...", flush=True)
    server = read_server_context(cfg)
    results["server"] = server
    if "max_connections" not in server:
        print(f"could not read server limits: {server.get('error')}", flush=True)
        _emit(results, a.out)
        return 1
    print(f"@@max_connections={server['max_connections']}  "
          f"@@max_user_connections={server['max_user_connections']}  "
          f"aurora_version={server.get('aurora_version')}  "
          f"version={server['version']}", flush=True)
    print(f"Threads_connected before ramp: {server.get('threads_connected_baseline')}  "
          f"(first connect took {server.get('first_connect_seconds')}s)", flush=True)

    held = []
    rungs = []
    first_failure = None
    all_connect_seconds = []
    all_token_seconds = []

    try:
        while len(held) < a.max and first_failure is None:
            batch = min(a.step, a.max - len(held))
            held_before = len(held)
            print(f"opening {batch} more (holding {held_before})...", end=" ", flush=True)

            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=batch) as ex:
                opened = [f.result() for f in [ex.submit(open_one, cfg)
                                               for _ in range(batch)]]
            batch_seconds = time.perf_counter() - t0

            # Successes are retained even when the batch as a whole failed -- they are
            # open sockets on the server and must reach the finally block below.
            successes = [o for o in opened if o["ok"]]
            failures = [o for o in opened if not o["ok"]]
            held.extend(o["conn"] for o in successes)

            connect_seconds = [o["connect_seconds"] for o in successes]
            token_seconds = [o["token_seconds"] for o in successes]
            all_connect_seconds.extend(connect_seconds)
            all_token_seconds.extend(token_seconds)

            rung = {
                "concurrency_before": held_before,
                "attempted": batch,
                "succeeded": len(successes),
                "failed": len(failures),
                "held_after": len(held),
                "batch_wall_seconds": round(batch_seconds, 3),
                "connect_seconds": _stats(connect_seconds),
                "token_seconds": _stats(token_seconds),
                "failure_modes": sorted({f["mode"] for f in failures}),
                "errors": sorted({f["error"] for f in failures})[:3],
            }
            if held:
                rung["oldest_connection_still_alive"] = _probe(held[0])
                rung["server_threads_connected"] = _threads_connected(held[0])
            rungs.append(rung)

            median = rung["connect_seconds"].get("median")
            worst_open = rung["connect_seconds"].get("max")
            print(f"ok={len(successes)} failed={len(failures)} held={len(held)} "
                  f"median_connect={'n/a' if median is None else f'{median}s'} "
                  f"max_connect={'n/a' if worst_open is None else f'{worst_open}s'} "
                  f"server_threads={rung.get('server_threads_connected')}", flush=True)

            if failures:
                worst = min(failures,
                            key=lambda f: MODE_SIGNIFICANCE.get(f["mode"], 4))
                first_failure = {
                    "held_when_first_failed": held_before,
                    "max_successfully_held": len(held),
                    "attempted_in_batch": batch,
                    "succeeded_in_batch": len(successes),
                    "mode": worst["mode"],
                    "mode_meaning": MODE_MEANING[worst["mode"]],
                    "mysql_error_code": worst["code"],
                    "error": worst["error"],
                    "all_modes_in_batch": sorted({f["mode"] for f in failures}),
                    "all_errors_in_batch": sorted({f["error"] for f in failures}),
                }
                for f in failures:
                    print(f"  FAILURE [{f['mode']}] {f['error']}", flush=True)

        results["max_simultaneously_held"] = len(held)
        results["reached_configured_max_without_failure"] = (
            first_failure is None and len(held) >= a.max)
        results["ramp"] = rungs
        results["first_failure"] = first_failure
        results["connect_seconds_overall"] = _stats(all_connect_seconds)
        results["token_seconds_overall"] = _stats(all_token_seconds)
        # Token generation is local SigV4 signing; if it were a meaningful share of
        # connect time under load, that ratio is where it would show up.
        if all_connect_seconds and all_token_seconds:
            results["token_share_of_open_time"] = round(
                sum(all_token_seconds) / (sum(all_token_seconds) + sum(all_connect_seconds)), 5)

        modes = {m for r in rungs for m in r["failure_modes"]}
        results["auth_failures_observed"] = "auth_access_denied" in modes
        results["iam_auth_is_limiting_factor"] = "auth_access_denied" in modes
        if first_failure is None:
            results["limiting_factor"] = "none_up_to_max_" + str(a.max)
        else:
            results["limiting_factor"] = first_failure["mode"]
        # Only rungs that actually got a reading count. Coalescing a missing reading to 0
        # would report a fabricated observation -- "the server had 0 connections" -- for
        # the exact case that produces no reading: a first rung that failed outright.
        threads_seen = [r["server_threads_connected"] for r in rungs
                        if r.get("server_threads_connected") is not None]
        results["held_vs_server_max_connections"] = {
            "server_max_connections": server["max_connections"],
            "max_held_by_this_client": len(held),
            # Other sessions (monitoring, our own prior probes) share the same budget,
            # so this client should be expected to reach slightly fewer than the limit.
            "server_threads_connected_at_peak": max(threads_seen) if threads_seen else None,
        }
    finally:
        closed, close_errors = 0, []
        for c in held:
            try:
                c.close()
                closed += 1
            except Exception as e:  # noqa: BLE001
                close_errors.append(f"{type(e).__name__}: {e}")
        results["closed_connections"] = closed
        results["close_errors"] = close_errors[:3]
        print(f"closed {closed}/{len(held)} connections", flush=True)

    # A ceiling test that leaves the cluster unusable would silently break every later
    # test, so verify the budget actually came back.
    recheck = open_one(cfg)
    if recheck["ok"]:
        results["post_cleanup_reconnect"] = {
            "ok": True, "connect_seconds": round(recheck["connect_seconds"], 3),
            "server_threads_connected": _threads_connected(recheck["conn"])}
        recheck["conn"].close()
    else:
        results["post_cleanup_reconnect"] = {"ok": False, "mode": recheck["mode"],
                                             "error": recheck["error"]}
    print(f"post-cleanup reconnect ok={results['post_cleanup_reconnect']['ok']}", flush=True)

    print("")
    print(f"max simultaneously held : {results['max_simultaneously_held']}")
    print(f"server @@max_connections: {server['max_connections']}")
    print(f"limiting factor         : {results['limiting_factor']} "
          f"({MODE_MEANING.get(results['limiting_factor'], 'ramp hit --max first')})")
    print(f"IAM auth implicated     : {results['iam_auth_is_limiting_factor']}")

    _emit(results, a.out)
    return 0


def _emit(results, out):
    text = json.dumps(results, indent=2, default=str)
    if out == "-":
        print(text)
    else:
        with open(out, "w") as f:
            f.write(text)
        print(f"wrote {out}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
