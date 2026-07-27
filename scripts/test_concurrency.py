"""Concurrency and token-reuse characteristics of IAM auth.

Three things worth knowing before putting this in production:
  1. How expensive is token generation? (it is local SigV4 signing, not an API call)
  2. Can ONE token open MANY connections concurrently, or is it single-use?
  3. What does connection setup cost under parallel load?

Usage:
  python test_concurrency.py --db-host ... --region ... --db-user ... --db-name ... \
      --ssl-ca-path ... [--workers 20]
"""

import argparse
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pymysql

from iam_mysql_auth import generate_auth_token, get_connection


def _timed(fn):
    # fn() must be called BEFORE reading the clock again -- building the result dict
    # inline would evaluate the elapsed time before the call and always report ~0.
    t = time.perf_counter()
    try:
        value = fn()
        return {"ok": True, "seconds": time.perf_counter() - t, "value": value}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "seconds": time.perf_counter() - t,
                "error": f"{type(e).__name__}: {e}"}


def _stats(samples):
    if not samples:
        return {}
    return {"count": len(samples), "min": round(min(samples), 3),
            "median": round(statistics.median(samples), 3),
            "max": round(max(samples), 3)}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db-host", required=True)
    p.add_argument("--db-port", type=int, default=3306)
    p.add_argument("--region", required=True)
    p.add_argument("--db-user", required=True)
    p.add_argument("--db-name", required=True)
    p.add_argument("--ssl-ca-path", required=True)
    p.add_argument("--workers", type=int, default=20)
    p.add_argument("--out", default="-")
    a = p.parse_args()

    common = dict(host=a.db_host, port=a.db_port, region=a.region,
                  db_user=a.db_user, database=a.db_name, ssl_ca_path=a.ssl_ca_path)
    results = {"workers": a.workers}

    # --- 1. cost of generating a token -------------------------------------
    gen = [_timed(lambda: generate_auth_token(
        host=a.db_host, port=a.db_port, region=a.region, db_user=a.db_user))
        for _ in range(20)]
    results["token_generation_seconds"] = _stats([g["seconds"] for g in gen if g["ok"]])

    # --- 2. one token, many concurrent connections -------------------------
    shared_token = generate_auth_token(host=a.db_host, port=a.db_port,
                                       region=a.region, db_user=a.db_user)

    def open_with_shared():
        c = pymysql.connect(host=a.db_host, port=a.db_port, user=a.db_user,
                            password=shared_token, database=a.db_name,
                            ssl_ca=a.ssl_ca_path, connect_timeout=20)
        try:
            with c.cursor() as cur:
                cur.execute("SELECT CONNECTION_ID()")
                return cur.fetchone()[0]
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        shared = list(ex.map(lambda _: _timed(open_with_shared), range(a.workers)))
    conn_ids = [s["value"] for s in shared if s["ok"]]
    results["one_token_many_connections"] = {
        "succeeded": sum(1 for s in shared if s["ok"]),
        "failed": sum(1 for s in shared if not s["ok"]),
        "distinct_backend_connection_ids": len(set(conn_ids)),
        "connect_seconds": _stats([s["seconds"] for s in shared if s["ok"]]),
        "errors": sorted({s["error"] for s in shared if not s["ok"]})[:3],
    }

    # --- 3. token-per-connection under parallel load ------------------------
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        fresh = list(ex.map(lambda _: _timed(lambda: _query_new(common)), range(a.workers)))
    results["token_per_connection"] = {
        "succeeded": sum(1 for s in fresh if s["ok"]),
        "failed": sum(1 for s in fresh if not s["ok"]),
        "connect_and_query_seconds": _stats([s["seconds"] for s in fresh if s["ok"]]),
        "errors": sorted({s["error"] for s in fresh if not s["ok"]})[:3],
    }

    # --- 4. max concurrent open connections held at once --------------------
    conns, held_err = [], None
    try:
        for _ in range(a.workers):
            conns.append(get_connection(**common))
        for c in conns:
            with c.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
    except Exception as e:  # noqa: BLE001
        held_err = f"{type(e).__name__}: {e}"
    finally:
        for c in conns:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
    results["simultaneously_open_connections"] = {"held": len(conns), "error": held_err}

    out = json.dumps(results, indent=2)
    if a.out == "-":
        print(out)
    else:
        with open(a.out, "w") as f:
            f.write(out)
    return 0


def _query_new(common):
    c = get_connection(**common)
    try:
        with c.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            return cur.fetchone()[0]
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
