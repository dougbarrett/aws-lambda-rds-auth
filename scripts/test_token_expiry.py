"""Long-running test of IAM token expiry semantics.

Answers two questions that matter for any long-lived job:
  1. Does an already-open connection keep working after its 15-minute token expires?
  2. Is a stale token actually rejected when opening a NEW connection?

Usage:
  python test_token_expiry.py --db-host ... --region ... --db-user ... --db-name ... \
      --ssl-ca-path ... [--duration-min 20]
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import pymysql

from iam_mysql_auth import generate_auth_token, get_connection

TOKEN_TTL_SECONDS = 15 * 60


def _now():
    return datetime.now(timezone.utc)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db-host", required=True)
    p.add_argument("--db-port", type=int, default=3306)
    p.add_argument("--region", required=True)
    p.add_argument("--db-user", required=True)
    p.add_argument("--db-name", required=True)
    p.add_argument("--ssl-ca-path", required=True)
    p.add_argument("--duration-min", type=float, default=20.0)
    p.add_argument("--probe-interval", type=int, default=60)
    p.add_argument("--out", default="-")
    a = p.parse_args()

    common = dict(host=a.db_host, port=a.db_port, region=a.region,
                  db_user=a.db_user, database=a.db_name, ssl_ca_path=a.ssl_ca_path)
    results = {"started_utc": _now().isoformat(), "token_ttl_seconds": TOKEN_TTL_SECONDS,
               "probes": [], "stale_token_new_connection": None,
               "fresh_token_new_connection": None}

    # Token captured up front; deliberately never refreshed for the held connection.
    t0_token = generate_auth_token(host=a.db_host, port=a.db_port,
                                   region=a.region, db_user=a.db_user)
    start = time.monotonic()
    held = get_connection(**common)
    print(f"[{_now().isoformat()}] opened long-lived connection", flush=True)

    stale_tested = False
    deadline = a.duration_min * 60

    while True:
        elapsed = time.monotonic() - start
        if elapsed > deadline:
            break

        # Probe the connection opened at t=0 with its now-possibly-expired token.
        probe = {"elapsed_seconds": round(elapsed, 1),
                 "past_token_ttl": elapsed > TOKEN_TTL_SECONDS}
        try:
            with held.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            probe["held_connection_ok"] = True
        except Exception as e:  # noqa: BLE001 - record whatever the driver raised
            probe["held_connection_ok"] = False
            probe["error"] = f"{type(e).__name__}: {e}"
        results["probes"].append(probe)
        print(f"[{_now().isoformat()}] t+{elapsed:6.0f}s held_ok={probe['held_connection_ok']} "
              f"past_ttl={probe['past_token_ttl']}", flush=True)

        # Once past the TTL, check whether the original token still opens a NEW connection.
        if elapsed > TOKEN_TTL_SECONDS + 60 and not stale_tested:
            stale_tested = True
            try:
                c = pymysql.connect(host=a.db_host, port=a.db_port, user=a.db_user,
                                    password=t0_token, database=a.db_name,
                                    ssl_ca=a.ssl_ca_path, connect_timeout=15)
                c.close()
                results["stale_token_new_connection"] = {
                    "accepted": True, "elapsed_seconds": round(elapsed, 1)}
            except Exception as e:  # noqa: BLE001
                results["stale_token_new_connection"] = {
                    "accepted": False, "elapsed_seconds": round(elapsed, 1),
                    "error": f"{type(e).__name__}: {e}"}
            print(f"  stale-token new connection -> {results['stale_token_new_connection']}", flush=True)

            try:
                c = get_connection(**common)  # freshly generated token
                with c.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                c.close()
                results["fresh_token_new_connection"] = {"accepted": True}
            except Exception as e:  # noqa: BLE001
                results["fresh_token_new_connection"] = {
                    "accepted": False, "error": f"{type(e).__name__}: {e}"}
            print(f"  fresh-token new connection -> {results['fresh_token_new_connection']}", flush=True)

        time.sleep(a.probe_interval)

    try:
        held.close()
    except Exception:  # noqa: BLE001
        pass

    results["finished_utc"] = _now().isoformat()
    ok_past_ttl = [p for p in results["probes"] if p["past_token_ttl"]]
    results["summary"] = {
        "probes_total": len(results["probes"]),
        "probes_after_ttl": len(ok_past_ttl),
        "held_connection_survived_expiry": bool(ok_past_ttl) and all(
            p["held_connection_ok"] for p in ok_past_ttl),
    }

    out = json.dumps(results, indent=2)
    if a.out == "-":
        print(out)
    else:
        with open(a.out, "w") as f:
            f.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
