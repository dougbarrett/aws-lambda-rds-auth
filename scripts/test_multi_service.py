"""One credential source, four AWS services, zero per-service secrets.

The RDS proof-of-concept has two separable halves:

  1. Getting AWS credentials into a runtime (Lambda execution role, EC2 instance
     profile, Databricks Unity Catalog service credential, a locally assumed role).
     This half is SERVICE-AGNOSTIC.
  2. The RDS-specific token dance: generate_db_auth_token() and hand the result to the
     driver as the password. This half is UNIQUE TO RDS.

For S3, Lambda and the SES API there is no half 2 at all. You take the same boto3
Session and call the service client -- the SDK signs each request with SigV4 using the
same credentials. So those services are strictly SIMPLER than RDS, and half 1 is the
entire job. This script demonstrates that by driving all four from ONE Session built
from the default credential chain, with no access key, password or API key anywhere.

It also exercises a two-hop chain: this role invokes the Lambda, and the Lambda's OWN
execution role authenticates to Aurora. What this script OBSERVES is that the rows the
Lambda wrote are readable here over a separate IAM-authenticated connection. That the
Lambda used a different IAM principal is structural (its execution role is the only
credential inside the function, and no secret is passed in the payload), not something
measured here -- the local client role is not granted lambda:GetFunctionConfiguration,
and both ends connect as the same database user, so neither could show it.

Usage:
  python test_multi_service.py --region us-east-2 --bucket <bucket> \
      --lambda-name <fn> --db-host <writer endpoint> --db-user <user> --db-name <db> \
      --ssl-ca-path <pem> [--email-to addr] [--email-from addr] [--out results.json]

Exit code is non-zero only if a service that SHOULD have worked failed. A skipped SES
send (sandbox identity not verified) is reported, not treated as a failure. The run also
fails if the credentials in use are NOT temporary role credentials: every call below
would succeed just as well with long-lived IAM user keys, so without that check the
"no stored secret" claim would be unfalsifiable.
"""

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

from iam_mysql_auth import get_connection

# The Lambda connects as this DB user and inserts exactly this many rows. Asserting on
# both is what makes step 3 a real test rather than a "did it return 200" smoke check.
EXPECTED_LAMBDA_DB_USER = "iam_demo_user@%"
EXPECTED_LAMBDA_INSERTED = 3

TABLE = "demo_events"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _ms(seconds):
    return round(seconds * 1000.0, 3)


def _section(number, title):
    print(f"\n=== {number}. {title} ===", flush=True)


def _err(exc):
    return f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------------------
# Client construction / credential resolution cost
# --------------------------------------------------------------------------------------

def measure_client_costs(session, region, samples=3):
    """Show that the RDS client-caching lesson applies to EVERY service.

    Two costs are easy to confuse:
      - constructing a client (loads the service model off disk, builds the signer)
      - resolving credentials (for an assume-role profile this is a live STS call)

    botocore defers credential resolution until the first signed request, so the STS
    call usually lands on the first API CALL rather than on client construction. Both
    are measured separately here so the docs can quote the right number. The
    fresh-Session comparison is the one that matters: a new Session cannot reuse the
    cached role credentials, so it pays for AssumeRole again, every single time.

    Read the units carefully. cached_client_call_ms and fresh_session_call_ms both
    include a live round trip to STS, so neither is comparable to the sub-millisecond
    figure this project quotes elsewhere for a cached client -- that figure is for
    generate_db_auth_token, which signs locally and makes no network call at all.
    local_sign_only_ms measures that, so the two never get quoted for each other.
    """
    out = {"construction_ms": [], "first_call_ms": None, "cached_client_call_ms": [],
           "fresh_session_call_ms": [], "local_sign_only_ms": [],
           "note": ("cached_client_call_ms and fresh_session_call_ms each include one "
                    "live sts:GetCallerIdentity round trip; their difference is the "
                    "AssumeRole cost. local_sign_only_ms is purely local SigV4 signing "
                    "with no network call.")}

    order = ["sts", "s3", "lambda", "ses", "sts"]
    clients = {}
    for i, svc in enumerate(order):
        t = time.perf_counter()
        c = session.client(svc, region_name=region)
        elapsed = _ms(time.perf_counter() - t)
        label = svc if svc not in clients else f"{svc} (2nd construction)"
        clients.setdefault(svc, c)
        out["construction_ms"].append({"order": i, "service": label, "ms": elapsed})
        print(f"  construct {label:<24} {elapsed:8.2f} ms", flush=True)

    # First signed request on this Session: this is where AssumeRole actually happens.
    sts = clients["sts"]
    t = time.perf_counter()
    sts.get_caller_identity()
    out["first_call_ms"] = _ms(time.perf_counter() - t)
    print(f"  first API call (credential resolution lands here) "
          f"{out['first_call_ms']:8.2f} ms", flush=True)

    for _ in range(samples):
        t = time.perf_counter()
        sts.get_caller_identity()
        out["cached_client_call_ms"].append(_ms(time.perf_counter() - t))

    # The anti-pattern: rebuild Session + client per call. A new Session has its own
    # credential resolver, so the role is assumed again from scratch.
    for _ in range(samples):
        t = time.perf_counter()
        boto3.Session().client("sts", region_name=region).get_caller_identity()
        out["fresh_session_call_ms"].append(_ms(time.perf_counter() - t))

    # Signing with no network at all: generate_db_auth_token is a presigned URL built
    # locally from already-resolved credentials. A throwaway hostname is used because
    # nothing is ever connected to; the token itself is discarded and never printed.
    rds = session.client("rds", region_name=region)
    rds.generate_db_auth_token(DBHostname="unused.invalid", Port=3306, DBUsername="probe")
    for _ in range(samples):
        t = time.perf_counter()
        rds.generate_db_auth_token(DBHostname="unused.invalid", Port=3306,
                                   DBUsername="probe")
        out["local_sign_only_ms"].append(_ms(time.perf_counter() - t))

    cached_avg = sum(out["cached_client_call_ms"]) / len(out["cached_client_call_ms"])
    fresh_avg = sum(out["fresh_session_call_ms"]) / len(out["fresh_session_call_ms"])
    sign_avg = sum(out["local_sign_only_ms"]) / len(out["local_sign_only_ms"])
    out["cached_client_call_avg_ms"] = round(cached_avg, 3)
    out["fresh_session_call_avg_ms"] = round(fresh_avg, 3)
    out["local_sign_only_avg_ms"] = round(sign_avg, 3)
    out["reuse_speedup_x"] = round(fresh_avg / cached_avg, 1) if cached_avg else None
    out["assume_role_overhead_ms"] = round(fresh_avg - cached_avg, 3)

    print(f"  cached client   : {out['cached_client_call_ms']} -> avg {cached_avg:.2f} ms"
          "  (one STS round trip)")
    print(f"  fresh Session   : {out['fresh_session_call_ms']} -> avg {fresh_avg:.2f} ms"
          "  (round trip + AssumeRole)")
    print(f"  local sign only : {out['local_sign_only_ms']} -> avg {sign_avg:.3f} ms"
          "  (no network)")
    print(f"  reuse is {out['reuse_speedup_x']}x cheaper per call; rebuilding the Session "
          f"adds ~{out['assume_role_overhead_ms']:.0f} ms of AssumeRole", flush=True)
    return out, clients


# --------------------------------------------------------------------------------------
# 1. STS
# --------------------------------------------------------------------------------------

def step_sts(sts, session):
    ident = sts.get_caller_identity()
    result = {"status": "ok", "arn": ident["Arn"], "account": ident["Account"],
              "user_id": ident["UserId"], "checks": {}}
    print(f"  Arn     : {ident['Arn']}")
    print(f"  Account : {ident['Account']}")

    # The headline claim is "no stored secret anywhere", and that claim is about WHERE
    # the credentials came from -- nothing else in this run would notice if it were
    # false. Every call below succeeds just as happily with long-lived IAM user keys
    # pasted into the environment, so without this check the claim could not fail.
    # Temporary credentials (assumed role, EC2 instance profile, ECS task role, Lambda
    # execution role, Databricks service credential) always carry a session token and an
    # access key id in the ASIA class; long-lived IAM user keys carry no token and are
    # AKIA. This runs AFTER measure_client_costs on purpose: resolving credentials here
    # first would move the AssumeRole cost out of the first_call_ms measurement.
    creds = session.get_credentials()
    frozen = creds.get_frozen_credentials()
    # Only the four-character key CLASS is recorded. The key id, the secret and the
    # session token are exactly what this project exists to avoid handling, so they are
    # never printed, never returned and never written to the JSON output.
    result["credential_method"] = creds.method
    result["access_key_class"] = frozen.access_key[:4]
    result["has_session_token"] = frozen.token is not None
    result["checks"]["temporary_credentials"] = (
        frozen.token is not None and frozen.access_key.startswith("ASIA"))
    result["checks"]["caller_is_assumed_role"] = ":assumed-role/" in ident["Arn"]

    print(f"  Source  : method={creds.method}  key_class={frozen.access_key[:4]}  "
          f"session_token={'present' if frozen.token else 'ABSENT'}")
    print(f"  temporary_credentials={result['checks']['temporary_credentials']}  "
          f"caller_is_assumed_role={result['checks']['caller_is_assumed_role']}")
    print("  Everything below uses THIS identity -- no other credential is supplied.",
          flush=True)

    if not all(result["checks"].values()):
        result["status"] = "failed"
        result["error"] = ("credentials are not temporary role credentials; the "
                           "no-stored-secret claim does not hold for this run")
        print(f"  FAILED {result['error']}", flush=True)
    return result


# --------------------------------------------------------------------------------------
# 2. S3
# --------------------------------------------------------------------------------------

def step_s3(s3, bucket, test_id):
    """Full object lifecycle, with the delete actually verified rather than assumed."""
    key = f"multi-service-test/{test_id}/payload.bin"
    # bytes(range(256)) catches any text-mode / encoding mangling of the round trip;
    # the random tail means a stale object from an earlier run cannot pass by accident.
    payload = b"".join([
        b"iam-auth-poc multi-service test\n",
        f"test_id={test_id}\n".encode(),
        bytes(range(256)),
        os.urandom(64),
    ])
    digest = hashlib.sha256(payload).hexdigest()
    result = {"status": "ok", "bucket": bucket, "key": key,
              "bytes_written": len(payload), "sha256_written": digest, "checks": {}}

    s3.put_object(Bucket=bucket, Key=key, Body=payload)
    print(f"  PUT     {key} ({len(payload)} bytes, sha256={digest[:16]}...)", flush=True)
    try:
        _s3_lifecycle(s3, bucket, key, payload, result)
    finally:
        # If anything above blew up before the delete was PROVEN, the object is still
        # sitting in the bucket. Left alone it survives into later runs and onto the
        # bill, so make a best-effort removal and record whether it worked. Re-deleting
        # an already-deleted key is harmless and does not alter delete_verified.
        if not result["checks"].get("delete_verified"):
            try:
                s3.delete_object(Bucket=bucket, Key=key)
                result["orphan_cleanup"] = "deleted"
                print(f"  CLEANUP removed unverified object {key}", flush=True)
            except ClientError as e:  # nothing else to try; say so rather than hide it
                result["orphan_cleanup"] = _err(e)
                print(f"  CLEANUP FAILED, object may remain: {_err(e)}", flush=True)

    if not all(result["checks"].values()):
        result["status"] = "failed"
    return result


def _s3_lifecycle(s3, bucket, key, payload, result):
    """GET / LIST / DELETE / verify. Split out so step_s3 can guarantee cleanup even
    when one of these raises."""
    got = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    got_digest = hashlib.sha256(got).hexdigest()
    result["bytes_read"] = len(got)
    result["sha256_read"] = got_digest
    result["checks"]["round_trip_exact"] = (got == payload)
    print(f"  GET     {len(got)} bytes, sha256={got_digest[:16]}... "
          f"exact_match={result['checks']['round_trip_exact']}", flush=True)

    listing = s3.list_objects_v2(Bucket=bucket, Prefix=key).get("Contents", [])
    listed = {o["Key"]: o["Size"] for o in listing}
    result["listed_before_delete"] = listed
    result["checks"]["listed_with_correct_size"] = listed.get(key) == len(payload)
    print(f"  LIST    prefix hit -> {listed}", flush=True)

    s3.delete_object(Bucket=bucket, Key=key)
    print(f"  DELETE  {key}", flush=True)

    # Do not take the delete on faith. A subsequent GET must fail with NoSuchKey; if it
    # succeeds, the delete silently did nothing and this check fails.
    try:
        s3.get_object(Bucket=bucket, Key=key)
        result["checks"]["delete_verified"] = False
        result["get_after_delete"] = "unexpectedly succeeded"
        print("  VERIFY  GET after DELETE SUCCEEDED -- object was not removed", flush=True)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        result["get_after_delete"] = code
        result["checks"]["delete_verified"] = (code == "NoSuchKey")
        print(f"  VERIFY  GET after DELETE raised {code} (expected NoSuchKey)", flush=True)

    after = s3.list_objects_v2(Bucket=bucket, Prefix=key).get("Contents", [])
    result["listed_after_delete"] = [o["Key"] for o in after]
    result["checks"]["absent_from_listing"] = not after


# --------------------------------------------------------------------------------------
# 3. Lambda
# --------------------------------------------------------------------------------------

def step_lambda(lam, function_name):
    """Hop two of the chain: this role invokes the function, the function's own
    execution role does IAM auth against Aurora. No secret is shared between them."""
    result = {"status": "ok", "function_name": function_name, "checks": {}}

    t = time.perf_counter()
    resp = lam.invoke(FunctionName=function_name, InvocationType="RequestResponse",
                      Payload=json.dumps({"action": "write"}).encode())
    result["invoke_seconds"] = round(time.perf_counter() - t, 3)
    result["http_status"] = resp["StatusCode"]
    result["function_error"] = resp.get("FunctionError")

    raw = resp["Payload"].read().decode()
    result["raw_response"] = raw
    print(f"  invoke  http={resp['StatusCode']} function_error={resp.get('FunctionError')} "
          f"in {result['invoke_seconds']}s", flush=True)
    print(f"  raw     {raw}", flush=True)

    if resp.get("FunctionError"):
        result["status"] = "failed"
        result["error"] = "Lambda reported a function error"
        return result

    envelope = json.loads(raw)
    body = json.loads(envelope["body"])
    result["body"] = body

    result["checks"]["status_code_200"] = envelope.get("statusCode") == 200
    result["checks"]["db_user_matches"] = body.get("db_user") == EXPECTED_LAMBDA_DB_USER
    result["checks"]["inserted_matches"] = body.get("inserted") == EXPECTED_LAMBDA_INSERTED
    result["run_id"] = body.get("run_id")

    print(f"  db_user  {body.get('db_user')!r} (expected {EXPECTED_LAMBDA_DB_USER!r}) "
          f"-> {result['checks']['db_user_matches']}")
    print(f"  inserted {body.get('inserted')!r} (expected {EXPECTED_LAMBDA_INSERTED}) "
          f"-> {result['checks']['inserted_matches']}")
    print(f"  run_id   {result['run_id']}", flush=True)

    if not all(result["checks"].values()):
        result["status"] = "failed"
    return result


# --------------------------------------------------------------------------------------
# 4. RDS
# --------------------------------------------------------------------------------------

def step_rds(args, session, lambda_body):
    """Same Session, but this service DOES need half 2 -- the token dance. Reads back the
    rows the Lambda wrote, over a connection this process authenticated itself. See the
    module docstring for what the two-hop claim does and does not demonstrate."""
    run_id = lambda_body["run_id"]
    result = {"status": "ok", "run_id": run_id, "checks": {}}

    # session= is what makes this honest: the exact Session used for S3/Lambda/SES also
    # mints the RDS auth token. One credential source, not four.
    conn = get_connection(host=args.db_host, port=args.db_port, region=args.region,
                          db_user=args.db_user, database=args.db_name,
                          ssl_ca_path=args.ssl_ca_path, session=session)
    try:
        with conn.cursor() as cur:
            try:
                _rds_verify(cur, run_id, lambda_body, result)
            finally:
                # Cleanup lives in a finally so a failed check above cannot leave this
                # run's rows behind. demo_events is shared with every other script in
                # the repo; orphaned rows accumulate and muddy later inspection.
                _rds_cleanup(conn, cur, run_id, result)
    finally:
        conn.close()

    if not all(result["checks"].values()):
        result["status"] = "failed"
    return result


def _rds_verify(cur, run_id, lambda_body, result):
    cur.execute("SELECT CURRENT_USER()")
    db_user = cur.fetchone()[0]
    result["db_user"] = db_user
    # Compare against what the Lambda ACTUALLY reported, not against the constant --
    # otherwise both sides could drift to the same wrong value and still agree.
    result["checks"]["same_db_user_as_lambda"] = (db_user == lambda_body.get("db_user"))
    result["checks"]["db_user_is_expected_iam_user"] = (db_user == EXPECTED_LAMBDA_DB_USER)
    print(f"  connected as {db_user!r} (Lambda saw {lambda_body.get('db_user')!r}, "
          f"expected {EXPECTED_LAMBDA_DB_USER!r})", flush=True)

    cur.execute(
        f"SELECT run_id, source, note, amount FROM {TABLE} "
        "WHERE run_id=%s ORDER BY id", (run_id,))
    rows = [{"run_id": r[0], "source": r[1], "note": r[2], "amount": r[3]}
            for r in cur.fetchall()]
    result["rows"] = rows
    for r in rows:
        print(f"    {r}", flush=True)

    # Cross-check against what the Lambda itself reported, rather than against
    # numbers hardcoded here -- if either side is wrong, this disagrees.
    result["checks"]["row_count_matches_lambda"] = (
        len(rows) == lambda_body.get("remaining_rows"))
    result["checks"]["total_amount_matches_lambda"] = (
        sum(r["amount"] for r in rows) == lambda_body.get("total_amount"))
    # The Lambda deleted one row; that delete must be visible from here too.
    result["checks"]["lambda_delete_visible"] = not any(
        r["note"] == "row to be deleted" for r in rows)
    # Without this, an empty read would satisfy every comparison above (0 == 0).
    result["checks"]["rows_found"] = len(rows) > 0

    print(f"  rows={len(rows)} (Lambda reported {lambda_body.get('remaining_rows')}) "
          f"total={sum(r['amount'] for r in rows)} "
          f"(Lambda reported {lambda_body.get('total_amount')})", flush=True)


def _rds_cleanup(conn, cur, run_id, result):
    try:
        cur.execute(f"DELETE FROM {TABLE} WHERE run_id=%s", (run_id,))
        deleted = cur.rowcount
        conn.commit()

        cur.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE run_id=%s", (run_id,))
        remaining = cur.fetchone()[0]
        result["deleted"] = deleted
        result["remaining_after_cleanup"] = remaining
        result["checks"]["cleanup_verified"] = (remaining == 0)
        print(f"  cleanup deleted={deleted} remaining={remaining}", flush=True)
    except Exception as e:  # noqa: BLE001
        # Record the failure instead of masking whatever exception sent us here, but
        # still fail the check -- a silently missing cleanup_verified would otherwise
        # let all() pass on the remaining checks.
        result["checks"]["cleanup_verified"] = False
        result["cleanup_error"] = _err(e)
        print(f"  cleanup FAILED, rows may remain for run_id={run_id}: {_err(e)}",
              flush=True)


# --------------------------------------------------------------------------------------
# 5. SES
# --------------------------------------------------------------------------------------

def step_ses(ses, email_to, email_from, context):
    """SES over the API (SigV4) works with role credentials and temporary session
    tokens. SES over SMTP does NOT -- SMTP credentials can only be derived from
    long-lived IAM user access keys, never from an assumed role. That is the whole
    reason this demo uses SendEmail instead of SMTP.

    The account is in the SES sandbox, where both sender and recipient must be verified
    identities. Check first and skip honestly rather than reporting a send that the API
    would have rejected.
    """
    result = {"status": "ok", "email_to": email_to, "email_from": email_from}

    if not email_to or not email_from:
        result["status"] = "skipped_no_address_provided"
        print("  no --email-to/--email-from given; skipping", flush=True)
        return result

    identities = sorted({email_to, email_from})
    try:
        attrs = ses.get_identity_verification_attributes(
            Identities=identities)["VerificationAttributes"]
    except ClientError as e:
        # Without ses:GetIdentityVerificationAttributes we cannot know whether a send
        # would land. Skipping is the honest outcome -- do not blind-send and do not
        # claim success.
        code = e.response["Error"]["Code"]
        result["status"] = "skipped_verification_check_denied"
        result["error"] = _err(e)
        print(f"  cannot read verification status ({code}); skipping send", flush=True)
        return result

    statuses = {i: attrs.get(i, {}).get("VerificationStatus", "NotFound")
                for i in identities}
    result["identity_status"] = statuses
    for ident, status in statuses.items():
        print(f"  {ident} -> {status}", flush=True)

    unverified = {i: s for i, s in statuses.items() if s != "Success"}
    if unverified:
        result["status"] = "skipped_identity_not_verified"
        result["unverified"] = unverified
        print(f"  SKIPPING send: {unverified} (sandbox requires Success on both ends)",
              flush=True)
        return result

    services = ", ".join(f"{k}={v}" for k, v in context["service_status"].items())
    subject = f"[iam-auth-poc] multi-service IAM test {context['test_id'][:8]}"
    body = (
        "One AWS credential source reached several services with no per-service secret.\n"
        "\n"
        f"Run started (UTC) : {context['started_utc']}\n"
        f"Region            : {context['region']}\n"
        f"Identity used     : {context['identity_arn']}\n"
        f"Test id           : {context['test_id']}\n"
        f"Lambda run_id     : {context['lambda_run_id']}\n"
        "\n"
        f"Services exercised: {services}\n"
        "\n"
        "STS, S3, Lambda and SES needed nothing but the ambient role credentials -- the\n"
        "SDK signs each request with SigV4. Only RDS needed an extra step, generating a\n"
        "short-lived auth token to use as the database password.\n"
        "\n"
        "This message was sent through the SES API (SendEmail), not SMTP. SMTP\n"
        "credentials cannot be derived from temporary role credentials, so the API is\n"
        "the only path that works without a stored secret.\n"
    )

    resp = ses.send_email(
        Source=email_from,
        Destination={"ToAddresses": [email_to]},
        Message={"Subject": {"Data": subject, "Charset": "UTF-8"},
                 "Body": {"Text": {"Data": body, "Charset": "UTF-8"}}},
    )
    result["message_id"] = resp["MessageId"]
    result["subject"] = subject
    # A MessageId means SES ACCEPTED the message, which is all this test claims: the
    # request was signed with role credentials and authorised. It is not proof of
    # delivery. Note that a From address at a domain you do not control (a gmail.com
    # address, say) cannot be DKIM-signed as that domain, so the receiver's DMARC check
    # sees an unaligned message and may quarantine or silently drop it. Use a domain
    # identity with DKIM if you need mail to actually land.
    result["delivery"] = "accepted_by_ses_not_confirmed_delivered"
    print(f"  ACCEPTED by SES  {email_from} -> {email_to}")
    print(f"  MessageId {resp['MessageId']}")
    print("  (MessageId == accepted for delivery, NOT proof it reached the inbox)",
          flush=True)
    return result


# --------------------------------------------------------------------------------------

def _default_ca_path():
    # Repo layout, not configuration: scripts/ and python/certs/ are siblings.
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "python", "certs", "global-bundle.pem")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--region", default=os.environ.get("AWS_REGION")
                   or os.environ.get("AWS_DEFAULT_REGION"))
    p.add_argument("--bucket", default=os.environ.get("DEMO_BUCKET"))
    p.add_argument("--lambda-name", default=os.environ.get("LAMBDA_FUNCTION_NAME"))
    p.add_argument("--db-host", default=os.environ.get("DB_HOST"))
    p.add_argument("--db-port", type=int, default=int(os.environ.get("DB_PORT", "3306")))
    p.add_argument("--db-user", default=os.environ.get("DB_IAM_USER"))
    p.add_argument("--db-name", default=os.environ.get("DB_NAME"))
    p.add_argument("--ssl-ca-path", default=os.environ.get("DB_SSL_CA_PATH")
                   or _default_ca_path())
    p.add_argument("--email-to", default=os.environ.get("SES_EMAIL_TO")
                   or os.environ.get("SES_EMAIL"))
    p.add_argument("--email-from", default=os.environ.get("SES_EMAIL_FROM")
                   or os.environ.get("SES_EMAIL"))
    p.add_argument("--out", default="-")
    a = p.parse_args()

    missing = [n for n in ("region", "bucket", "lambda_name", "db_host", "db_user", "db_name")
               if not getattr(a, n)]
    if missing:
        p.error("missing required values (pass the flag or set the env var): "
                + ", ".join("--" + m.replace("_", "-") for m in missing))

    # Checked up front because a missing CA bundle surfaces much later as a connection
    # error that reads like an authentication failure -- exactly the ambiguity this
    # project keeps warning about with MySQL 1045.
    if not os.path.isfile(a.ssl_ca_path):
        p.error(f"--ssl-ca-path is not a file: {a.ssl_ca_path}")

    # "default both to the same verified address" -- one flag is enough.
    a.email_to = a.email_to or a.email_from
    a.email_from = a.email_from or a.email_to

    test_id = str(uuid.uuid4())
    results = {"started_utc": _now(), "region": a.region, "test_id": test_id,
               "bucket": a.bucket, "lambda_name": a.lambda_name,
               "db_host": a.db_host, "services": {}}

    print(f"multi-service IAM test  test_id={test_id}  region={a.region}")
    print(f"started {results['started_utc']}", flush=True)

    # ONE Session, from the default credential chain. Nothing below ever supplies an
    # access key, a database password, or an API key.
    session = boto3.Session(region_name=a.region)

    _section(0, "client construction and credential resolution cost")
    results["client_costs"], clients = measure_client_costs(session, a.region)

    _section(1, "sts:GetCallerIdentity")
    try:
        results["services"]["sts"] = step_sts(clients["sts"], session)
    except Exception as e:  # noqa: BLE001 - record whatever the SDK raised
        results["services"]["sts"] = {"status": "failed", "error": _err(e)}
        print(f"  FAILED {_err(e)}", flush=True)

    _section(2, f"S3 object lifecycle in {a.bucket}")
    try:
        results["services"]["s3"] = step_s3(clients["s3"], a.bucket, test_id)
    except Exception as e:  # noqa: BLE001
        results["services"]["s3"] = {"status": "failed", "error": _err(e)}
        print(f"  FAILED {_err(e)}", flush=True)

    _section(3, f"Lambda invoke {a.lambda_name} (role -> Lambda -> its own role -> Aurora)")
    try:
        results["services"]["lambda"] = step_lambda(clients["lambda"], a.lambda_name)
    except Exception as e:  # noqa: BLE001
        results["services"]["lambda"] = {"status": "failed", "error": _err(e)}
        print(f"  FAILED {_err(e)}", flush=True)

    lam_result = results["services"]["lambda"]
    lam_body = lam_result.get("body") if lam_result.get("status") == "ok" else None

    _section(4, "RDS direct: read back the rows the Lambda just wrote")
    if not lam_body or not lam_body.get("run_id"):
        results["services"]["rds"] = {"status": "skipped_no_lambda_run_id"}
        print("  Lambda did not return a usable run_id; nothing to verify", flush=True)
    else:
        try:
            results["services"]["rds"] = step_rds(a, session, lam_body)
        except Exception as e:  # noqa: BLE001
            # A failure before/at connect means nothing deleted the Lambda's rows.
            # Surface the run_id so they can be cleaned up by hand.
            results["services"]["rds"] = {"status": "failed", "error": _err(e),
                                          "run_id": lam_body["run_id"],
                                          "rows_possibly_left_behind": True}
            print(f"  FAILED {_err(e)}")
            print(f"  rows for run_id={lam_body['run_id']} may still be in {TABLE}",
                  flush=True)

    _section(5, "SES API send (SigV4 with role credentials; SMTP could not do this)")
    ses_context = {
        "test_id": test_id,
        "started_utc": results["started_utc"],
        "region": a.region,
        "identity_arn": results["services"]["sts"].get("arn", "unknown"),
        "lambda_run_id": (lam_body or {}).get("run_id", "n/a"),
        "service_status": {k: v.get("status") for k, v in results["services"].items()},
    }
    try:
        results["services"]["ses"] = step_ses(clients["ses"], a.email_to, a.email_from,
                                              ses_context)
    except Exception as e:  # noqa: BLE001
        results["services"]["ses"] = {"status": "failed", "error": _err(e)}
        print(f"  FAILED {_err(e)}", flush=True)

    results["finished_utc"] = _now()
    statuses = {k: v.get("status") for k, v in results["services"].items()}
    failed = sorted(k for k, s in statuses.items() if s == "failed")
    skipped = sorted(k for k, s in statuses.items() if str(s).startswith("skipped"))
    results["summary"] = {
        "service_status": statuses,
        "failed": failed,
        "skipped": skipped,
        # The headline claim, and it is false if any non-skipped service failed.
        "one_credential_source_reached": sorted(k for k, s in statuses.items() if s == "ok"),
        # Observed, not asserted. "secrets_supplied: 0" hardcoded here would be true of
        # the script's own source and say nothing about the run: static IAM user keys in
        # the environment would produce an identical line. These fields come from the
        # credentials actually used (see step_sts) and are None if that check never ran.
        "credential_source": {
            "method": results["services"]["sts"].get("credential_method"),
            "access_key_class": results["services"]["sts"].get("access_key_class"),
            "temporary": results["services"]["sts"].get("checks", {}).get(
                "temporary_credentials"),
        },
    }

    print("\n=== SUMMARY ===")
    for name, status in statuses.items():
        print(f"  {name:<8} {status}")
    cs = results["summary"]["credential_source"]
    print(f"  credentials : method={cs['method']} key_class={cs['access_key_class']} "
          f"temporary={cs['temporary']}")
    cc = results["client_costs"]
    print(f"  client reuse: cached {cc['cached_client_call_avg_ms']}ms vs fresh Session "
          f"{cc['fresh_session_call_avg_ms']}ms per API call ({cc['reuse_speedup_x']}x); "
          f"both include an STS round trip")
    print(f"  local SigV4 signing with no network: "
          f"{cc['local_sign_only_avg_ms']}ms per call")
    print(f"  failed: {failed or 'none'}   skipped: {skipped or 'none'}", flush=True)

    text = json.dumps(results, indent=2, default=str)
    if a.out == "-":
        print(text)
    else:
        with open(a.out, "w") as f:
            f.write(text)
        print(f"\nwrote {a.out}", flush=True)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
