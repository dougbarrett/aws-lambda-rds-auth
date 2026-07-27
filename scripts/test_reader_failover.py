"""IAM auth against the Aurora READER endpoint, and behaviour across a failover.

Three questions this answers:
  1. Does IAM auth work on the reader endpoint, and is a token endpoint-specific?
     The IAM policy resource ARN is scoped to the CLUSTER resource id + db user
     (arn:aws:rds-db:REGION:ACCT:dbuser:cluster-XXXX/iam_demo_user), not to a
     hostname -- so ONE token should open connections on BOTH endpoints. That is
     tested as a 2x2 matrix (token minted for each host, used against each host)
     rather than assumed.
     Pass the CLUSTER reader endpoint (cluster-ro-...) as --reader-host, not an
     instance endpoint. The hostname is part of what SigV4 signs, and while a token
     signed for a cluster-level endpoint is accepted by every instance in the
     cluster, a token signed for one INSTANCE endpoint is accepted only by that
     instance -- measured here, and it fails as 1045 Access denied, exactly like an
     expired token or a missing rds-db:connect.
  2. Is the reader actually read-only? A write is attempted there and expected to
     fail. To keep that from passing vacuously (a typo'd statement would also
     "fail"), the SAME statement is run against the writer as a control -- the
     negative test only counts if the control succeeds.
  3. --do-failover only: how long after rds:FailoverDBCluster does a NEW
     IAM-authenticated connection to the writer endpoint work again, and does an
     already-open connection survive? Gated behind a flag because it is disruptive.

Usage:
  python test_reader_failover.py --db-host ... --reader-host ... --region ... \
      --db-user ... --db-name ... --ssl-ca-path ... [--do-failover] [--out results.json]

Hosts also read from DB_HOST / DB_READER_HOST env vars. Run with the client profile
that holds rds-db:connect (AWS_PROFILE=iam-auth-poc-client). That role has no RDS
control-plane rights and the terraform admin has no rds-db:connect, so --do-failover
needs --admin-profile to point describe/failover at a principal that can make them.

Exit codes: 0 all checks passed, 1 a check failed, 2 nothing failed but a check could
not be run (e.g. the reader endpoint currently resolves to the writer because no reader
instance is available). 2 is not success.
"""

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone

import boto3
import pymysql

from iam_mysql_auth import generate_auth_token

# 1290 = ER_OPTION_PREVENTS_STATEMENT ("--read-only option"), 1836 = ER_READ_ONLY_MODE.
# Aurora readers raise one of these; anything else means the write failed for an
# unrelated reason and the negative test did not prove what it claims to prove.
READ_ONLY_ERRNOS = {1290, 1836}

# Aurora Serverless v2 with min_capacity=0 parks the instance; a cold connect has been
# seen to take ~8s, so the default has to be generous or the run fails spuriously.
DEFAULT_CONNECT_TIMEOUT = 60

IDENTITY_SQL = ("SELECT @@innodb_read_only, CURRENT_USER(), USER(), "
                "@@aurora_server_id, @@hostname")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _err(e):
    """Flatten an exception into something JSON-serialisable, keeping the MySQL errno
    because 1045 (access denied) vs 1290 (read-only) is the whole point of some checks."""
    errno = e.args[0] if getattr(e, "args", None) and isinstance(e.args[0], int) else None
    return {"type": type(e).__name__, "errno": errno, "message": str(e)[:300]}


def _connect(host, port, user, token, database, ssl_ca_path, connect_timeout,
             read_timeout=None):
    """Open one connection with a caller-supplied token and report identity.

    The clock is read AFTER pymysql.connect() returns on both paths -- building the
    result dict inline would evaluate the elapsed time before the call ever ran.

    read_timeout matters only for a connection held across a failover: connect_timeout
    does not apply once the socket is up, and an instance that disappears without
    sending a RST would leave the next query blocked on TCP retransmits for minutes,
    stalling the poll loop that is supposed to be measuring the failover.
    """
    started = time.perf_counter()
    try:
        conn = pymysql.connect(host=host, port=port, user=user, password=token,
                               database=database, ssl_ca=ssl_ca_path,
                               connect_timeout=connect_timeout,
                               read_timeout=read_timeout)
    except Exception as e:  # noqa: BLE001
        elapsed = time.perf_counter() - started
        return None, {"host": host, "connected": False,
                      "connect_seconds": round(elapsed, 3), "error": _err(e)}
    elapsed = time.perf_counter() - started

    rec = {"host": host, "connected": True, "connect_seconds": round(elapsed, 3)}
    try:
        with conn.cursor() as cur:
            cur.execute(IDENTITY_SQL)
            read_only, current_user, user_host, server_id, hostname = cur.fetchone()
        rec.update(innodb_read_only=int(read_only), current_user=current_user,
                   user_at_host=user_host, aurora_server_id=server_id, hostname=hostname)
    except Exception as e:  # noqa: BLE001
        rec["identity_error"] = _err(e)
    return conn, rec


def _close(conn):
    if conn is None:
        return
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


def _cluster_state(rds, cluster_id):
    c = rds.describe_db_clusters(DBClusterIdentifier=cluster_id)["DBClusters"][0]
    writer = next((m["DBInstanceIdentifier"] for m in c["DBClusterMembers"]
                   if m["IsClusterWriter"]), None)
    return {"status": c["Status"], "writer": writer,
            "members": {m["DBInstanceIdentifier"]: (
                "writer" if m["IsClusterWriter"] else "reader")
                for m in c["DBClusterMembers"]}}


# --- 1. same token, both endpoints ------------------------------------------------

def test_token_portability(a, results):
    hosts = {"writer": a.db_host, "reader": a.reader_host}
    tokens = {}
    for label, host in hosts.items():
        started = time.perf_counter()
        tokens[label] = generate_auth_token(host=host, port=a.db_port,
                                            region=a.region, db_user=a.db_user)
        print(f"  minted token for {label} host in "
              f"{time.perf_counter() - started:.3f}s", flush=True)

    matrix = []
    for token_label, token in tokens.items():
        for host_label, host in hosts.items():
            conn, rec = _connect(host, a.db_port, a.db_user, token, a.db_name,
                                 a.ssl_ca_path, a.connect_timeout)
            _close(conn)
            rec.update(token_minted_for=token_label, connected_to=host_label)
            matrix.append(rec)
            detail = (f"innodb_read_only={rec.get('innodb_read_only')} "
                      f"instance={rec.get('aurora_server_id')} "
                      f"as={rec.get('current_user')}") if rec["connected"] else \
                     f"FAILED {rec['error']['errno']} {rec['error']['message'][:90]}"
            print(f"  token[{token_label}] -> {host_label:6s} "
                  f"{rec['connect_seconds']:6.2f}s  {detail}", flush=True)

    results["token_portability_matrix"] = matrix
    by_pair = {(r["token_minted_for"], r["connected_to"]): r for r in matrix}
    reader_rec = by_pair[("reader", "reader")]
    writer_rec = by_pair[("writer", "writer")]
    cross = [by_pair[("writer", "reader")], by_pair[("reader", "writer")]]

    results["reader_endpoint"] = {
        "iam_auth_worked": reader_rec["connected"],
        "innodb_read_only": reader_rec.get("innodb_read_only"),
        "current_user": reader_rec.get("current_user"),
        "aurora_server_id": reader_rec.get("aurora_server_id"),
        # A reader reports @@innodb_read_only=1; if this is 0 the "reader" endpoint
        # resolved to the writer (single-instance cluster) and the read-only test below
        # is not meaningful.
        "is_really_a_reader": reader_rec.get("innodb_read_only") == 1,
    }
    results["same_token_both_endpoints"] = {
        "all_four_combinations_connected": all(r["connected"] for r in matrix),
        "cross_endpoint_connected": all(r["connected"] for r in cross),
        "writer_innodb_read_only": writer_rec.get("innodb_read_only"),
        "distinct_instances_hit": sorted(
            {r["aurora_server_id"] for r in matrix if r.get("aurora_server_id")}),
    }


# --- 2. writes rejected on the reader ---------------------------------------------

def test_reader_is_read_only(a, results):
    run_id = f"reader-failover-{uuid.uuid4().hex[:12]}"
    insert_sql = ("INSERT INTO demo_events (run_id, source, note, amount) "
                  "VALUES (%s, %s, %s, %s)")
    params = (run_id, "reader-failover-test", "write attempted on reader endpoint", 1)
    out = {"run_id": run_id, "statement": insert_sql}

    conn, rec = _connect(a.reader_host, a.db_port, a.db_user,
                         generate_auth_token(host=a.reader_host, port=a.db_port,
                                             region=a.region, db_user=a.db_user),
                         a.db_name, a.ssl_ca_path, a.connect_timeout)
    out["reader_connect"] = rec
    if conn is None:
        out["conclusive"] = False
        out["reason"] = "could not connect to reader endpoint"
        results["reader_write_rejected"] = out
        return

    # The reader endpoint CNAMEs to the writer whenever no reader instance is
    # available (none provisioned, or one still coming up). Writing then would just
    # write to the writer and prove nothing, so bail out instead of asserting.
    if rec.get("innodb_read_only") != 1:
        _close(conn)
        out["conclusive"] = False
        out["reason"] = (f"reader endpoint resolved to a WRITABLE instance "
                         f"({rec.get('aurora_server_id')}, innodb_read_only="
                         f"{rec.get('innodb_read_only')}) -- no reader instance is "
                         f"currently serving that endpoint, so read-only enforcement "
                         f"cannot be tested")
        print(f"  SKIPPED: {out['reason']}", flush=True)
        results["reader_write_rejected"] = out
        return

    try:
        # Prove the table is reachable from here first: if the SELECT fails, a failing
        # INSERT would tell us nothing about read-only enforcement.
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM demo_events")
            out["reader_can_read_table"] = True
            out["rows_visible_on_reader"] = cur.fetchone()[0]
    except Exception as e:  # noqa: BLE001
        out["reader_can_read_table"] = False
        out["read_error"] = _err(e)

    try:
        with conn.cursor() as cur:
            cur.execute(insert_sql, params)
        conn.commit()
        out["insert_on_reader_succeeded"] = True  # would mean the reader accepted a write
    except Exception as e:  # noqa: BLE001
        out["insert_on_reader_succeeded"] = False
        out["insert_error"] = _err(e)
    finally:
        _close(conn)

    err = out.get("insert_error") or {}
    msg = (err.get("message") or "").lower()
    out["error_is_read_only"] = (err.get("errno") in READ_ONLY_ERRNOS
                                 or "read-only" in msg or "read only" in msg)
    print(f"  INSERT on reader -> succeeded={out['insert_on_reader_succeeded']} "
          f"errno={err.get('errno')} {err.get('message', '')[:110]}", flush=True)

    # Control: the identical statement on the writer. Without this the negative test
    # could be passing for the wrong reason (bad SQL, missing table, missing grant).
    conn, rec = _connect(a.db_host, a.db_port, a.db_user,
                         generate_auth_token(host=a.db_host, port=a.db_port,
                                             region=a.region, db_user=a.db_user),
                         a.db_name, a.ssl_ca_path, a.connect_timeout)
    out["writer_control_connect"] = rec
    if conn is None:
        out["insert_on_writer_succeeded"] = None
    else:
        try:
            with conn.cursor() as cur:
                cur.execute(insert_sql, params)
                inserted_id = cur.lastrowid
            conn.commit()
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM demo_events WHERE run_id=%s", (run_id,))
                out["rows_written_by_control"] = cur.fetchone()[0]
            out["insert_on_writer_succeeded"] = True
            out["control_row_id"] = inserted_id
        except Exception as e:  # noqa: BLE001
            out["insert_on_writer_succeeded"] = False
            out["writer_insert_error"] = _err(e)
        finally:
            _close(conn)
    print(f"  same INSERT on writer (control) -> "
          f"succeeded={out['insert_on_writer_succeeded']} "
          f"rows={out.get('rows_written_by_control')}", flush=True)

    out["conclusive"] = bool(out.get("insert_on_writer_succeeded")
                             and out.get("reader_can_read_table"))
    results["reader_write_rejected"] = out


# --- 3. failover ------------------------------------------------------------------

def test_failover(a, results):
    # The role that holds rds-db:connect deliberately has no RDS control-plane rights,
    # and the admin principal that does deliberately has no rds-db:connect -- one set of
    # ambient credentials cannot do both halves of this test. DB tokens keep using the
    # ambient credentials; only describe/failover are re-pointed by --admin-profile.
    if a.admin_profile:
        rds = boto3.Session(profile_name=a.admin_profile).client("rds",
                                                                 region_name=a.region)
    else:
        rds = boto3.client("rds", region_name=a.region)

    fo = {"cluster_id": a.cluster_id, "started_utc": _now(),
          "admin_profile": a.admin_profile, "timeline": []}
    try:
        before = _cluster_state(rds, a.cluster_id)
    except Exception as e:  # noqa: BLE001
        fo["conclusive"] = False
        fo["reason"] = (f"cannot read cluster state: {_err(e)['message']} "
                        f"(pass --admin-profile for a principal with "
                        f"rds:DescribeDBClusters + rds:FailoverDBCluster)")
        print(f"  SKIPPED: {fo['reason']}", flush=True)
        results["failover"] = fo
        return
    fo["before"] = before
    print(f"  writer before failover: {before['writer']} "
          f"(members: {before['members']})", flush=True)

    # Aurora rejects a failover with no promotion target; don't disturb the cluster
    # just to collect that error.
    if len(before["members"]) < 2:
        fo["conclusive"] = False
        fo["reason"] = ("cluster has a single instance, so there is nothing to fail "
                        "over to")
        print(f"  SKIPPED: {fo['reason']}", flush=True)
        results["failover"] = fo
        return

    # Opened before the failover so we can watch what happens to it. It is on the
    # writer endpoint, i.e. on the instance that is about to be demoted.
    held, held_rec = _connect(a.db_host, a.db_port, a.db_user,
                              generate_auth_token(host=a.db_host, port=a.db_port,
                                                  region=a.region, db_user=a.db_user),
                              a.db_name, a.ssl_ca_path, a.connect_timeout,
                              read_timeout=a.failover_connect_timeout)
    fo["held_connection_before"] = held_rec
    held_opened = held is not None
    held_alive = held_opened
    if not held_alive:
        print("  WARNING: could not open the pre-failover connection; the "
              "survival check will be inconclusive", flush=True)

    t0 = time.monotonic()
    try:
        rds.failover_db_cluster(DBClusterIdentifier=a.cluster_id)
    except Exception as e:  # noqa: BLE001
        fo["failover_api_error"] = _err(e)
        fo["conclusive"] = False
        _close(held)
        results["failover"] = fo
        print(f"  failover_db_cluster failed: {fo['failover_api_error']}", flush=True)
        return
    fo["failover_api_seconds"] = round(time.monotonic() - t0, 2)
    print(f"  failover_db_cluster returned in {fo['failover_api_seconds']}s; polling",
          flush=True)

    writer_changed_at = None
    cluster_available_at = None
    first_connect_at = None
    first_writable_at = None
    held_failed_at = None
    new_writer = None

    while (time.monotonic() - t0) < a.failover_timeout:
        entry = {"at_seconds": round(time.monotonic() - t0, 1)}

        try:
            state = _cluster_state(rds, a.cluster_id)
            entry.update(cluster_status=state["status"], writer=state["writer"])
            if state["writer"] and state["writer"] != before["writer"]:
                new_writer = state["writer"]
                if writer_changed_at is None:
                    writer_changed_at = entry["at_seconds"]
                if state["status"] == "available" and cluster_available_at is None:
                    cluster_available_at = entry["at_seconds"]
        except Exception as e:  # noqa: BLE001
            entry["describe_error"] = _err(e)

        # Probed before the connect attempt so a slow connect does not inflate the
        # apparent survival time of the held connection.
        if held_alive:
            try:
                with held.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                entry["held_connection_ok"] = True
            except Exception as e:  # noqa: BLE001
                entry["held_connection_ok"] = False
                entry["held_connection_error"] = _err(e)
                held_alive = False
                held_failed_at = round(time.monotonic() - t0, 1)

        # A short timeout here on purpose: during a failover the target instance is
        # being promoted, not parked, and we want a refused attempt recorded as a data
        # point rather than blocking the poll loop for a minute.
        probe_started = round(time.monotonic() - t0, 1)
        conn, rec = _connect(a.db_host, a.db_port, a.db_user,
                             generate_auth_token(host=a.db_host, port=a.db_port,
                                                 region=a.region, db_user=a.db_user),
                             a.db_name, a.ssl_ca_path, a.failover_connect_timeout)
        probe_done = round(time.monotonic() - t0, 1)
        _close(conn)
        entry["new_connection"] = rec
        entry["probe_started_seconds"] = probe_started
        entry["probe_finished_seconds"] = probe_done
        if rec["connected"]:
            if first_connect_at is None:
                first_connect_at = probe_done
            # Connecting is not enough: until the writer-endpoint DNS repoints, the
            # connection can land on the demoted instance and still be read-only.
            if rec.get("innodb_read_only") == 0 and first_writable_at is None:
                first_writable_at = probe_done

        fo["timeline"].append(entry)
        print(f"  t+{entry['at_seconds']:6.1f}s status={entry.get('cluster_status')} "
              f"writer={entry.get('writer')} held_ok={entry.get('held_connection_ok')} "
              f"new_conn={rec['connected']} read_only={rec.get('innodb_read_only')}"
              + ("" if rec["connected"] else
                 f" [{rec['error']['errno']} {rec['error']['message'][:70]}]"),
              flush=True)

        if writer_changed_at is not None and first_writable_at is not None:
            break
        time.sleep(a.failover_poll_interval)

    # Final verdict on the held connection: if it never failed during the poll loop,
    # give it one last chance so "survived" is an observation and not just silence.
    if held_alive:
        try:
            with held.cursor() as cur:
                cur.execute("SELECT @@aurora_server_id")
                fo["held_connection_after"] = {"alive": True,
                                               "aurora_server_id": cur.fetchone()[0]}
        except Exception as e:  # noqa: BLE001
            held_alive = False
            held_failed_at = round(time.monotonic() - t0, 1)
            fo["held_connection_after"] = {"alive": False, "error": _err(e)}
    else:
        fo["held_connection_after"] = {"alive": False, "opened": held_opened,
                                       "failed_at_seconds": held_failed_at}
    _close(held)

    try:
        fo["after"] = _cluster_state(rds, a.cluster_id)
    except Exception as e:  # noqa: BLE001
        # The disruptive half already happened and cannot be re-run cheaply, so an
        # exception here must not throw away the timeline we just spent minutes
        # collecting. Fall back to what the poll loop saw.
        fo["after"] = None
        fo["after_error"] = _err(e)
    fo["writer_before"] = before["writer"]
    fo["writer_after"] = fo["after"]["writer"] if fo["after"] else new_writer
    # An UNKNOWN writer must not read as "changed": None != before["writer"] is true.
    fo["writer_changed"] = (fo["writer_after"] is not None
                            and fo["writer_after"] != before["writer"])
    fo["seconds_to_writer_promoted"] = writer_changed_at
    fo["seconds_to_cluster_available"] = cluster_available_at
    # Upper bounds: measured when the probe finished, and probes only run every
    # --failover-poll-interval seconds.
    fo["seconds_to_first_new_connection"] = first_connect_at
    fo["seconds_to_first_writable_connection"] = first_writable_at
    # None, not False, when the pre-failover connection never opened -- there was no
    # connection to survive, and reporting that as "did not survive" is a free pass.
    fo["held_connection_survived"] = held_alive if held_opened else None
    fo["held_connection_failed_at_seconds"] = held_failed_at
    fo["new_writer_instance"] = new_writer or fo["writer_after"]
    fo["finished_utc"] = _now()
    # Conclusive means the disruptive action ran and we know who the writer is now --
    # NOT that the outcome was good. Folding the outcome in (writer changed AND a
    # writable connection came back) would make the checks derived from it tautologies,
    # and would report a writer that never returned inside --failover-timeout as a skip
    # rather than as the failure it is.
    fo["conclusive"] = fo["writer_after"] is not None
    if not fo["conclusive"]:
        fo["reason"] = ("failover was issued but the cluster writer could not be "
                        "determined afterwards; see timeline/after_error")
    results["failover"] = fo


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db-host", default=os.environ.get("DB_HOST"),
                   help="cluster writer endpoint (env DB_HOST)")
    p.add_argument("--reader-host", default=os.environ.get("DB_READER_HOST"),
                   help="cluster reader endpoint (env DB_READER_HOST)")
    p.add_argument("--db-port", type=int, default=int(os.environ.get("DB_PORT", 3306)))
    p.add_argument("--region", default=os.environ.get("AWS_REGION"))
    p.add_argument("--db-user", default=os.environ.get("DB_IAM_USER"))
    p.add_argument("--db-name", default=os.environ.get("DB_NAME"))
    p.add_argument("--ssl-ca-path", default=os.environ.get("DB_SSL_CA_PATH"))
    p.add_argument("--cluster-id", default=os.environ.get("DB_CLUSTER_ID",
                                                          "iam-auth-poc-aurora-mysql"))
    p.add_argument("--connect-timeout", type=int, default=DEFAULT_CONNECT_TIMEOUT,
                   help="Serverless v2 scaled to zero needs a generous timeout")
    p.add_argument("--do-failover", action="store_true",
                   help="DISRUPTIVE: actually fail the cluster over")
    p.add_argument("--admin-profile", default=os.environ.get("RDS_ADMIN_PROFILE"),
                   help="AWS profile for rds:DescribeDBClusters/FailoverDBCluster only; "
                        "DB tokens always use the ambient credentials")
    p.add_argument("--failover-poll-interval", type=float, default=5.0)
    p.add_argument("--failover-connect-timeout", type=int, default=15)
    p.add_argument("--failover-timeout", type=float, default=600.0)
    p.add_argument("--out", default="-")
    a = p.parse_args()

    missing = [f"--{n.replace('_', '-')}" for n in
               ("db_host", "reader_host", "region", "db_user", "db_name", "ssl_ca_path")
               if not getattr(a, n)]
    if missing:
        p.error("missing required options: " + ", ".join(missing))
    if a.db_host == a.reader_host:
        p.error("--db-host and --reader-host are the same; nothing to compare")

    results = {"started_utc": _now(), "writer_host": a.db_host,
               "reader_host": a.reader_host, "region": a.region,
               "db_user": a.db_user, "cluster_id": a.cluster_id,
               "failover_requested": a.do_failover}

    print(f"[{_now()}] 1/3 one token, both endpoints", flush=True)
    test_token_portability(a, results)

    print(f"[{_now()}] 2/3 writes rejected on the reader endpoint", flush=True)
    test_reader_is_read_only(a, results)

    if a.do_failover:
        print(f"[{_now()}] 3/3 failover of {a.cluster_id} (DISRUPTIVE)", flush=True)
        test_failover(a, results)
    else:
        print(f"[{_now()}] 3/3 failover skipped (pass --do-failover to run it)",
              flush=True)
        results["failover"] = {"skipped": True}

    # A check is True/False, or None when the environment made it untestable. None is
    # deliberately NOT folded into either -- a skipped check reported as a pass is how
    # a suite ends up proving nothing.
    ro = results["reader_write_rejected"]
    reader_is_reader = results["reader_endpoint"]["is_really_a_reader"]
    checks = {
        "reader_endpoint_iam_auth": results["reader_endpoint"]["iam_auth_worked"],
        "one_token_opens_both_endpoints":
            results["same_token_both_endpoints"]["all_four_combinations_connected"],
        # Inconclusive rather than failed when this is false: from the client side we
        # cannot tell "the cluster has no reader by design" from "the reader is down",
        # and both mean untestable rather than broken. Exit code 2 still flags it.
        "reader_endpoint_served_by_a_reader_instance": True if reader_is_reader else None,
        "write_rejected_on_reader":
            (ro.get("insert_on_reader_succeeded") is False
             and bool(ro.get("error_is_read_only"))) if ro.get("conclusive") else None,
    }
    reasons = {}
    if not ro.get("conclusive"):
        reasons["write_rejected_on_reader"] = ro.get("reason", "test was inconclusive")
    if not reader_is_reader:
        reasons["reader_endpoint_served_by_a_reader_instance"] = (
            f"reader endpoint landed on {results['reader_endpoint']['aurora_server_id']} "
            f"with innodb_read_only="
            f"{results['reader_endpoint']['innodb_read_only']}")
    if not checks["one_token_opens_both_endpoints"]:
        reasons["one_token_opens_both_endpoints"] = (
            "if the failures are 1045 on the CROSS combinations only, one of the hosts "
            "is an instance endpoint rather than a cluster endpoint -- see the module "
            "docstring; check token_portability_matrix for which pairs failed")

    if a.do_failover:
        f = results["failover"]
        if f.get("conclusive"):
            checks["failover_changed_writer"] = bool(f.get("writer_changed"))
            checks["writer_reachable_again_via_iam"] = \
                f.get("seconds_to_first_writable_connection") is not None
            if not checks["writer_reachable_again_via_iam"]:
                reasons["writer_reachable_again_via_iam"] = (
                    f"no writable IAM connection within {a.failover_timeout}s")
            survived = f.get("held_connection_survived")
            # None means the pre-failover connection never opened, so nothing was
            # observed -- that is inconclusive, not a pass.
            checks["open_connection_did_not_survive"] = (
                survived is False if survived is not None else None)
            if survived is None:
                reasons["open_connection_did_not_survive"] = (
                    "the pre-failover connection could not be opened, so its fate "
                    "was never observed")
        else:
            checks["failover"] = None
            reasons["failover"] = f.get("reason") or (
                f.get("failover_api_error") or {}).get("message", "failover did not run")

    results["checks"] = checks
    results["check_reasons"] = reasons
    results["failed"] = sorted(k for k, v in checks.items() if v is False)
    results["inconclusive"] = sorted(k for k, v in checks.items() if v is None)
    results["passed"] = not results["failed"] and not results["inconclusive"]
    results["finished_utc"] = _now()

    print("\n--- checks ---", flush=True)
    for name, ok in checks.items():
        label = "PASS" if ok else ("FAIL" if ok is False else "INCONCLUSIVE")
        suffix = f"  ({reasons[name]})" if name in reasons else ""
        print(f"  {label:12s}  {name}{suffix}", flush=True)
    if a.do_failover and results["failover"].get("conclusive"):
        f = results["failover"]
        print(f"  writer {f['writer_before']} -> {f['writer_after']}; "
              f"promoted in {f['seconds_to_writer_promoted']}s; "
              f"new IAM connection writable after "
              f"{f['seconds_to_first_writable_connection']}s; "
              f"held connection failed at {f['held_connection_failed_at_seconds']}s",
              flush=True)

    text = json.dumps(results, indent=2, default=str)
    if a.out == "-":
        print(text)
    else:
        with open(a.out, "w") as fh:
            fh.write(text)
        print(f"wrote {a.out}", flush=True)
    # 0 all good, 1 something is genuinely wrong, 2 nothing failed but something could
    # not be tested -- callers should not treat 2 as success.
    if results["failed"]:
        return 1
    return 2 if results["inconclusive"] else 0


if __name__ == "__main__":
    sys.exit(main())
