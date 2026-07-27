"""Measure what happens when IAM authentication is toggled on an EXISTING cluster.

This is the question that matters when retrofitting IAM auth onto a database that is
already serving traffic, and it is not answered by building a cluster with the flag
already on:

  1. Does the modify force a reboot, or is it applied online?
  2. Do connections that are already open get dropped?
  3. How long until the change actually takes effect?

The AWS console's "Modify" screen calls the same ModifyDBCluster API used here, so the
timings apply to either route.

Usage:
  python test_enable_iam_auth_modify.py --cluster-id <id> --db-host <writer endpoint> \
      --region <region> --db-user <user> --db-name <db> --ssl-ca-path <pem> \
      --admin-profile <profile with rds:ModifyDBCluster> [--out results.json]
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import boto3
import pymysql

from iam_mysql_auth import generate_auth_token


def _now():
    return datetime.now(timezone.utc).isoformat()


def _cluster(rds, cid):
    c = rds.describe_db_clusters(DBClusterIdentifier=cid)["DBClusters"][0]
    members = c.get("DBClusterMembers", [])
    inst_status = {}
    if members:
        ids = [m["DBInstanceIdentifier"] for m in members]
        for i in rds.describe_db_instances(
            Filters=[{"Name": "db-cluster-id", "Values": [cid]}]
        )["DBInstances"]:
            if i["DBInstanceIdentifier"] in ids:
                inst_status[i["DBInstanceIdentifier"]] = {
                    "status": i["DBInstanceStatus"],
                    "pending": {k: v for k, v in (i.get("PendingModifiedValues") or {}).items()},
                }
    return {
        "status": c["Status"],
        "iam_auth": c["IAMDatabaseAuthenticationEnabled"],
        "pending": {k: v for k, v in (c.get("PendingModifiedValues") or {}).items()},
        "instances": inst_status,
    }


def _new_iam_connection(a):
    """Fresh token, fresh connection. Returns (ok, error)."""
    try:
        tok = generate_auth_token(host=a.db_host, port=a.db_port,
                                  region=a.region, db_user=a.db_user)
        c = pymysql.connect(host=a.db_host, port=a.db_port, user=a.db_user,
                            password=tok, database=a.db_name,
                            ssl_ca=a.ssl_ca_path, connect_timeout=15)
        c.close()
        return True, None
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:120]}"


def _watch(rds, a, want_iam, phase, timeout, held, results):
    """Poll until new IAM connections reach the desired state, recording the timeline."""
    start = time.monotonic()
    first_match = None
    saw_status = set()
    held_broke_at = None

    while time.monotonic() - start < timeout:
        el = round(time.monotonic() - start, 1)
        st = _cluster(rds, a.cluster_id)
        saw_status.add(st["status"])
        for i in st["instances"].values():
            saw_status.add("instance:" + i["status"])

        ok, err = _new_iam_connection(a)

        held_ok = None
        if held is not None and held_broke_at is None:
            try:
                with held.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                held_ok = True
            except Exception as e:  # noqa: BLE001
                held_ok = False
                held_broke_at = el
                results.setdefault("held_connection", {})["broke_at_seconds"] = el
                results["held_connection"]["error"] = f"{type(e).__name__}: {str(e)[:100]}"

        results[phase]["timeline"].append({
            "elapsed_seconds": el, "cluster_status": st["status"],
            "iam_auth_flag": st["iam_auth"], "pending": st["pending"],
            "instances": st["instances"], "new_iam_connection_ok": ok,
            "new_iam_error": err, "held_connection_ok": held_ok,
        })
        print(f"  t+{el:6.1f}s status={st['status']:<12} flag={st['iam_auth']!s:<5} "
              f"new_conn={ok!s:<5} held={held_ok}" + (f"  {err[:60]}" if err else ""), flush=True)

        if ok is want_iam and first_match is None:
            first_match = el
            results[phase]["effective_after_seconds"] = el
            # one confirming poll, then stop
            time.sleep(a.interval)
            ok2, _ = _new_iam_connection(a)
            if ok2 is want_iam:
                break
            first_match = None
            results[phase].pop("effective_after_seconds", None)

        time.sleep(a.interval)

    results[phase]["statuses_observed"] = sorted(saw_status)
    return first_match


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--cluster-id", required=True)
    p.add_argument("--db-host", required=True)
    p.add_argument("--db-port", type=int, default=3306)
    p.add_argument("--region", required=True)
    p.add_argument("--db-user", required=True)
    p.add_argument("--db-name", required=True)
    p.add_argument("--ssl-ca-path", required=True)
    p.add_argument("--admin-profile", default=None,
                   help="profile holding rds:ModifyDBCluster (the app role should NOT have it)")
    p.add_argument("--interval", type=int, default=10)
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--out", default="-")
    a = p.parse_args()

    rds = (boto3.Session(profile_name=a.admin_profile) if a.admin_profile
           else boto3.Session()).client("rds", region_name=a.region)

    results = {"started_utc": _now(), "cluster_id": a.cluster_id,
               "disable": {"timeline": []}, "enable": {"timeline": []}}

    before = _cluster(rds, a.cluster_id)
    results["before"] = before
    print(f"[{_now()}] before: status={before['status']} iam_auth={before['iam_auth']}")
    if not before["iam_auth"]:
        print("IAM auth is already disabled; this test expects it enabled to start.", file=sys.stderr)
        return 2

    ok, err = _new_iam_connection(a)
    print(f"  baseline new IAM connection: {ok} {err or ''}")
    results["baseline_iam_connection_ok"] = ok

    # A connection opened BEFORE the change, held across it, to see whether an
    # in-flight session is disturbed by the modify.
    tok = generate_auth_token(host=a.db_host, port=a.db_port, region=a.region, db_user=a.db_user)
    held = pymysql.connect(host=a.db_host, port=a.db_port, user=a.db_user, password=tok,
                           database=a.db_name, ssl_ca=a.ssl_ca_path,
                           connect_timeout=30, read_timeout=20)
    results["held_connection"] = {"opened": True, "broke_at_seconds": None}
    print("  opened a connection to hold across the modify")

    try:
        # --- disable ---------------------------------------------------------
        print(f"\n[{_now()}] DISABLING IAM auth (ApplyImmediately=True)")
        t0 = time.monotonic()
        rds.modify_db_cluster(DBClusterIdentifier=a.cluster_id,
                              EnableIAMDatabaseAuthentication=False,
                              ApplyImmediately=True)
        results["disable"]["api_call_seconds"] = round(time.monotonic() - t0, 2)
        _watch(rds, a, want_iam=False, phase="disable", timeout=a.timeout,
               held=held, results=results)

        # --- re-enable -------------------------------------------------------
        print(f"\n[{_now()}] RE-ENABLING IAM auth (ApplyImmediately=True)")
        t0 = time.monotonic()
        rds.modify_db_cluster(DBClusterIdentifier=a.cluster_id,
                              EnableIAMDatabaseAuthentication=True,
                              ApplyImmediately=True)
        results["enable"]["api_call_seconds"] = round(time.monotonic() - t0, 2)
        _watch(rds, a, want_iam=True, phase="enable", timeout=a.timeout,
               held=held, results=results)
    finally:
        try:
            held.close()
        except Exception:  # noqa: BLE001
            pass
        results["after"] = _cluster(rds, a.cluster_id)

    d, e = results["disable"], results["enable"]
    results["summary"] = {
        "disable_effective_after_seconds": d.get("effective_after_seconds"),
        "enable_effective_after_seconds": e.get("effective_after_seconds"),
        "held_connection_survived": results["held_connection"].get("broke_at_seconds") is None,
        # configuring-iam-database-auth is an ONLINE transition status, not an outage, so
        # it must not be counted as a reboot. Only genuinely disruptive states count here.
        "disruptive_status_observed": any(
            any(bad in s for bad in ("reboot", "unavailable", "failing-over", "stopped"))
            for s in d.get("statuses_observed", []) + e.get("statuses_observed", [])),
        "statuses_seen": sorted(set(d.get("statuses_observed", []) + e.get("statuses_observed", []))),
        "iam_auth_restored": results["after"]["iam_auth"],
    }
    results["finished_utc"] = _now()

    print("\n=== SUMMARY ===")
    for k, v in results["summary"].items():
        print(f"  {k}: {v}")

    text = json.dumps(results, indent=2, default=str)
    if a.out == "-":
        print(text)
    else:
        with open(a.out, "w") as f:
            f.write(text)
    return 0 if results["after"]["iam_auth"] else 1


if __name__ == "__main__":
    sys.exit(main())
