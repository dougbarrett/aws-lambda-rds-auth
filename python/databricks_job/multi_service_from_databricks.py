# Databricks notebook source
# One Unity Catalog service credential, three AWS services, zero stored secrets.
#
# The RDS pattern this repo proves has two separable halves:
#   1. get AWS credentials into the runtime  (service-agnostic)
#   2. the RDS-specific token dance          (generate_db_auth_token -> use it as the password)
# S3 and Lambda have no half 2. Once the boto3 Session exists they are ordinary client
# calls, which makes them strictly simpler than RDS. This notebook runs all three off the
# SAME session so the credential plumbing -- the actual job -- is visible exactly once.
#
# pymysql is not in the serverless image. %pip + restartPython has to be the first cell:
# restartPython throws away the Python interpreter, so anything defined before it is lost.
# Widget VALUES survive (they belong to the notebook, not the interpreter), which is why
# the widgets are declared after the restart and read as job parameters either way.
%pip install pymysql
dbutils.library.restartPython()

# COMMAND ----------
# Configuration. Nothing here is tied to one AWS account or workspace -- every
# environment-specific value arrives as a notebook/job parameter:
#   bucket      -> terraform output -raw demo_bucket
#   lambda_name -> terraform output -raw lambda_function_name
#   db_host     -> terraform output -raw cluster_endpoint
#   db_user     -> terraform output -raw db_iam_username
#   region      -> terraform output -raw region
# credential_name is the Unity Catalog SERVICE credential (Catalog > External Data >
# Credentials). On serverless there is no instance profile to attach; the service
# credential is the only way to hand a role to the compute.
import json
import sys
import time
import urllib.request
import uuid

import boto3
from botocore.exceptions import ClientError

# The shared package is uploaded to the workspace next to this notebook's deployment
# path, not pip-installed. Same iam_mysql_auth the Lambda imports -- byte for byte.
sys.path.append("/Workspace/Shared/iam_auth_poc")

dbutils.widgets.text("credential_name", "", "1 UC service credential")
dbutils.widgets.text("bucket", "", "2 S3 bucket")
dbutils.widgets.text("lambda_name", "", "3 Lambda function name")
dbutils.widgets.text("db_host", "", "4 Aurora writer endpoint")
dbutils.widgets.text("region", "", "5 AWS region")
dbutils.widgets.text("db_user", "iam_demo_user", "6 DB IAM user")
dbutils.widgets.text("db_name", "demo", "7 Database")
dbutils.widgets.text("db_port", "3306", "8 DB port")


def required(name):
    """Fail loudly and early on a missing parameter instead of erroring 200 lines later
    with an opaque boto3 message about an empty bucket name."""
    value = dbutils.widgets.get(name).strip()
    if not value:
        raise ValueError(f"widget '{name}' is required and was empty")
    return value


CREDENTIAL = required("credential_name")
BUCKET = required("bucket")
LAMBDA_NAME = required("lambda_name")
DB_HOST = required("db_host")
REGION = required("region")
DB_USER = required("db_user")
DB_NAME = required("db_name")
DB_PORT = int(required("db_port"))

# Public AWS truststore -- not environment-specific, so it is a constant rather than a
# parameter. Serverless has no DBFS FileStore to stage it from, so fetch it at runtime.
CA_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
CA_PATH = "/tmp/rds-global-bundle.pem"

RUN_ID = f"dbx-multi-{uuid.uuid4().hex[:12]}"
KEY_PREFIX = f"iam-auth-poc/databricks-multi-service/{RUN_ID}"
EXECUTOR_PREFIX = f"{KEY_PREFIX}/executors"

result = {
    "run_id": RUN_ID,
    "region": REGION,
    "compute": "databricks-serverless",
    "credential_source": "unity_catalog_service_credential",
    "secrets_used": False,
}
checks = {}


def check(name, passed, observed):
    """Record a check AND the raw observation behind it. Every one of these can genuinely
    come out False -- they compare real bytes, real row counts and real object keys."""
    checks[name] = {"passed": bool(passed), "observed": observed}
    print(f"  [{'PASS' if passed else 'FAIL'}] {name}: {observed}")
    return bool(passed)


print(f"run_id={RUN_ID}")
print(f"bucket={BUCKET} lambda={LAMBDA_NAME} db_host={DB_HOST} region={REGION}")

# COMMAND ----------
# 1. THE ENTIRE CREDENTIAL PLUMBING. Everything below this cell is ordinary boto3.
t0 = time.perf_counter()
session = boto3.Session(
    botocore_session=dbutils.credentials.getServiceCredentialsProvider(CREDENTIAL),
    region_name=REGION,
)
# One client per service, created once and reused. Rebuilding a Session+client per call
# costs ~409ms here (credential resolution does an STS round trip); a cached client is
# ~0.249ms and signing itself is ~0.08ms. Clients refresh their own credentials.
sts = session.client("sts")
s3 = session.client("s3")
lam = session.client("lambda")

identity = sts.get_caller_identity()
session_setup_seconds = round(time.perf_counter() - t0, 3)
role_arn = identity["Arn"]
print(f"assumed role ARN : {role_arn}")
print(f"account          : {identity['Account']}")
print(f"session setup    : {session_setup_seconds}s")

result["identity"] = {
    "arn": role_arn,
    "account": identity["Account"],
    "user_id": identity["UserId"],
    "session_setup_seconds": session_setup_seconds,
}
# An assumed-role ARN is the proof that this is a role session and not a long-lived IAM
# user key pasted into a secret scope. A stored access key would show arn:aws:iam::...:user/...
check("identity_is_assumed_role", ":assumed-role/" in role_arn, role_arn)

# COMMAND ----------
# 2. S3 round trip: write, read back, byte-compare, delete, confirm the delete.
driver_key = f"{KEY_PREFIX}/driver.json"
payload = json.dumps(
    {
        "run_id": RUN_ID,
        "written_by": "databricks-serverless-driver",
        "role_arn": role_arn,
        "note": "no half 2 -- S3 needs no service-specific token dance",
    },
    sort_keys=True,
).encode()

t0 = time.perf_counter()
put = s3.put_object(Bucket=BUCKET, Key=driver_key, Body=payload, ContentType="application/json")
got = s3.get_object(Bucket=BUCKET, Key=driver_key)
echo = got["Body"].read()
s3_seconds = round(time.perf_counter() - t0, 3)

print(f"key            : s3://{BUCKET}/{driver_key}")
print(f"put etag       : {put['ETag']}")
print(f"bytes put/get  : {len(payload)}/{len(echo)}")
print(f"get last-mod   : {got['LastModified'].isoformat()}")
print(f"round trip     : {s3_seconds}s")

check(
    "s3_round_trip_bytes_identical",
    echo == payload,
    f"put={len(payload)}B get={len(echo)}B equal={echo == payload}",
)

s3.delete_object(Bucket=BUCKET, Key=driver_key)
try:
    s3.head_object(Bucket=BUCKET, Key=driver_key)
    deleted, delete_evidence = False, "head_object still succeeds after delete"
except ClientError as exc:
    code = exc.response["Error"]["Code"]
    deleted = code in ("404", "NoSuchKey", "NotFound")
    delete_evidence = f"head_object -> {code}"
check("s3_object_deleted", deleted, delete_evidence)

# Negative control: the service credential's role is scoped to this ONE bucket. If it
# could list every bucket in the account, the "least privilege" claim would be theatre.
# AccessDenied here is the expected -- and desirable -- outcome.
try:
    buckets = [b["Name"] for b in s3.list_buckets()["Buckets"]]
    scope_probe = f"list_buckets SUCCEEDED, returned {len(buckets)} buckets"
    scoped = False
except ClientError as exc:
    scope_probe = f"list_buckets -> {exc.response['Error']['Code']}"
    scoped = exc.response["Error"]["Code"] in ("AccessDenied", "AccessDeniedException")
check("s3_credential_is_scoped_not_account_wide", scoped, scope_probe)

result["s3_driver"] = {
    "key": driver_key,
    "bytes": len(payload),
    "etag": put["ETag"].strip('"'),
    "round_trip_seconds": s3_seconds,
    "delete_evidence": delete_evidence,
    "scope_probe": scope_probe,
}

# COMMAND ----------
# 3. Lambda: same session, different client. This is the second hop of the chain
#        Databricks serverless (UC service credential -> role)
#     -> Lambda (execution role)
#     -> Aurora (rds-db:connect token)
# Three runtimes, three different roles, no password anywhere in between.
#
# The reverse direction is NOT symmetric and should not be implied: a Lambda calling the
# Databricks REST API cannot authenticate with AWS IAM at all -- Databricks wants its own
# PAT or an OAuth service principal, i.e. a stored secret. AWS IAM only opens AWS doors.
t0 = time.perf_counter()
invoke = lam.invoke(
    FunctionName=LAMBDA_NAME,
    InvocationType="RequestResponse",
    Payload=json.dumps({"action": "write"}).encode(),
)
# Payload is a StreamingBody, so the call is not actually finished until it is drained.
# Stopping the clock before the read would report a duration that excludes the response.
raw = invoke["Payload"].read().decode()
lambda_seconds = round(time.perf_counter() - t0, 3)
print(f"invoke http status : {invoke['StatusCode']}")
print(f"FunctionError      : {invoke.get('FunctionError', '<none>')}")
print(f"raw payload        : {raw[:400]}")
print(f"invoke duration    : {lambda_seconds}s")

# invoke() returns HTTP 200 even when the handler raised; FunctionError is the real signal.
lambda_clean = invoke["StatusCode"] == 200 and "FunctionError" not in invoke
check(
    "lambda_invoked_without_function_error",
    lambda_clean,
    f"StatusCode={invoke['StatusCode']} FunctionError={invoke.get('FunctionError', 'none')}",
)

envelope = json.loads(raw)
body = json.loads(envelope["body"])  # handler returns body as a JSON *string*
LAMBDA_RUN_ID = body["run_id"]
print(f"lambda db_user     : {body['db_user']}")
print(f"lambda run_id      : {LAMBDA_RUN_ID}")
print(f"rows inserted/updated/deleted : {body['inserted']}/{body['updated']}/{body['deleted']}")

# Ask the Lambda to read its own rows back. This proves the parse above is real: a wrong
# run_id would come back with rows == [].
read_back = lam.invoke(
    FunctionName=LAMBDA_NAME,
    InvocationType="RequestResponse",
    Payload=json.dumps({"action": "read", "run_id": LAMBDA_RUN_ID}).encode(),
)
read_back_raw = read_back["Payload"].read().decode()
# Check FunctionError here too. Without it a handler that raised would blow up on the
# ["body"] lookup with a bare KeyError, hiding the actual Lambda traceback that is sitting
# right there in the payload.
if "FunctionError" in read_back:
    raise RuntimeError(
        f"lambda read-back returned FunctionError={read_back['FunctionError']}: {read_back_raw[:600]}"
    )
lambda_rows = json.loads(json.loads(read_back_raw)["body"])["rows"]
print(f"lambda read-back rows : {lambda_rows}")
check(
    "lambda_read_back_returned_its_own_rows",
    len(lambda_rows) == body["remaining_rows"] and len(lambda_rows) > 0,
    f"read={len(lambda_rows)} write_reported={body['remaining_rows']}",
)

result["lambda"] = {
    "function_name": LAMBDA_NAME,
    "status_code": envelope["statusCode"],
    "invoke_seconds": lambda_seconds,
    "db_user_seen_by_lambda": body["db_user"],
    "run_id": LAMBDA_RUN_ID,
    "inserted": body["inserted"],
    "updated": body["updated"],
    "deleted": body["deleted"],
    "remaining_rows": body["remaining_rows"],
    "total_amount": body["total_amount"],
    "rows_read_back_by_lambda": lambda_rows,
}
result["credential_chain"] = [
    f"databricks-serverless -> {role_arn}",
    f"lambda -> its own execution role (db user {body['db_user']})",
    f"aurora -> rds-db:connect token for {DB_USER}",
]

# COMMAND ----------
# 4. Aurora, directly from the driver, through the SAME shared package the Lambda uses.
# Here half 2 finally appears: get_connection mints a token with generate_db_auth_token
# and passes it as the password. Passing session= is the whole Databricks-specific part.
from iam_mysql_auth import get_connection  # noqa: E402

urllib.request.urlretrieve(CA_URL, CA_PATH)

t0 = time.perf_counter()
conn = get_connection(
    host=DB_HOST,
    port=DB_PORT,
    region=REGION,
    db_user=DB_USER,
    database=DB_NAME,
    ssl_ca_path=CA_PATH,
    session=session,
)
connect_seconds = round(time.perf_counter() - t0, 3)
try:
    with conn.cursor() as cur:
        cur.execute("SELECT CURRENT_USER(), @@aurora_version")
        current_user, aurora_version = cur.fetchone()
        cur.execute(
            "SELECT source, note, amount FROM demo_events WHERE run_id=%s ORDER BY id",
            (LAMBDA_RUN_ID,),
        )
        rows = [{"source": r[0], "note": r[1], "amount": r[2]} for r in cur.fetchall()]

    print(f"connect (incl. token mint) : {connect_seconds}s")
    print(f"CURRENT_USER()             : {current_user}")
    print(f"aurora_version             : {aurora_version}")
    for r in rows:
        print(f"  row: {r}")

    check("aurora_connected_as_iam_user", current_user.startswith(DB_USER + "@"), current_user)
    # The strong assertion: rows the LAMBDA wrote, seen by a DIFFERENT role over a
    # DIFFERENT network path, must match what the Lambda reported. A mismatch means one
    # of the two credential paths is not reaching the database we think it is.
    check(
        "aurora_sees_exactly_what_lambda_wrote",
        len(rows) == body["remaining_rows"]
        and sum(r["amount"] for r in rows) == body["total_amount"],
        f"driver rows={len(rows)} sum={sum(r['amount'] for r in rows)} "
        f"| lambda rows={body['remaining_rows']} sum={body['total_amount']}",
    )
    # Print the tuples themselves, not a restatement of the assertion: if this comes out
    # FAIL the whole point is to see WHICH side disagreed.
    driver_tuples = [(r["source"], r["note"], r["amount"]) for r in rows]
    lambda_tuples = [(r["source"], r["note"], r["amount"]) for r in lambda_rows]
    check(
        "aurora_rows_match_lambda_read_back",
        driver_tuples == lambda_tuples,
        f"driver={driver_tuples} lambda={lambda_tuples}",
    )

finally:
    # Cleanup belongs in finally, not in the try: the Lambda has ALREADY written rows by
    # this point, so any failure above (a bad query, a mismatched assertion that raises)
    # would otherwise orphan this run's rows in demo_events for good.
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM demo_events WHERE run_id=%s", (LAMBDA_RUN_ID,))
            deleted_rows = cur.rowcount
            conn.commit()
            cur.execute("SELECT COUNT(*) FROM demo_events WHERE run_id=%s", (LAMBDA_RUN_ID,))
            leftover = int(cur.fetchone()[0])
        check("aurora_cleanup_left_nothing", leftover == 0,
              f"deleted={deleted_rows} leftover={leftover}")
    except Exception as exc:
        # Record the cleanup failure as a FAILED check rather than re-raising: re-raising
        # from a finally would mask whatever real error is already propagating.
        deleted_rows, leftover = None, None
        check("aurora_cleanup_left_nothing", False,
              f"cleanup itself raised {type(exc).__name__}: {str(exc)[:200]} "
              f"-- rows for run_id={LAMBDA_RUN_ID} may remain")
    finally:
        conn.close()

result["aurora"] = {
    "host": DB_HOST,
    "database": DB_NAME,
    "connect_seconds": connect_seconds,
    "current_user": current_user,
    "aurora_version": aurora_version,
    "rows_read": rows,
    "rows_deleted": deleted_rows,
    "rows_leftover_after_cleanup": leftover,
}

# COMMAND ----------
# 5. The EXECUTOR pattern, applied to S3.
#
# Two constraints make this the only shape that works on serverless:
#   - RDD APIs are forbidden (df.rdd.mapPartitions / foreachPartition raise
#     JVM_ATTRIBUTE_NOT_SUPPORTED). mapInPandas / mapInArrow are the supported route.
#   - dbutils is DRIVER-ONLY. Calling getServiceCredentialsProvider inside the closure
#     drags the SparkSession into cloudpickle and fails with NO_ACTIVE_SESSION, so an
#     executor cannot fetch the UC service credential for itself.
#
# So the driver freezes the temporary credentials the service credential already handed
# it and ships THOSE. For RDS the executor then signs its own DB token locally; for S3
# there is no token to sign at all -- the frozen credentials sign the request directly.
#
# SECURITY CAVEAT: those frozen keys are real, usable AWS credentials serialised into the
# task closure. They travel to every executor and sit in executor memory, they are not
# redacted in a heap dump, and they CANNOT be refreshed once shipped (~1h life, so a task
# outliving them fails with ExpiredToken). They are still far better than a long-lived
# access key -- short-lived, scoped to the service credential's role, revocable by
# revoking the role -- but keep that role least-privileged and never log or persist them.
frozen = session.get_credentials().get_frozen_credentials()
FROZEN = {
    "access_key": frozen.access_key,
    "secret_key": frozen.secret_key,
    "token": frozen.token,
    "region": REGION,
}
print(f"shipping temporary credentials to executors: key_id={FROZEN['access_key'][:8]}... "
      f"has_session_token={bool(FROZEN['token'])}")

# AQE will happily coalesce a toy dataset's shuffle down to one partition, which would
# make "each task wrote its own object" trivially true with a single writer. Pin it off so
# the fan-out is real, and record whether serverless actually let us set it. The
# len(records) > 1 assertion below is the real backstop if the setting is ignored.
try:
    spark.conf.set("spark.sql.adaptive.coalescePartitions.enabled", "false")
    aqe_coalesce = spark.conf.get("spark.sql.adaptive.coalescePartitions.enabled")
except Exception as exc:
    aqe_coalesce = f"not settable: {type(exc).__name__}: {str(exc)[:120]}"
print(f"spark.sql.adaptive.coalescePartitions.enabled -> {aqe_coalesce}")

TARGET_PARTITIONS = 4
SOURCE_ROWS = 32
df = spark.range(0, SOURCE_ROWS).repartition(TARGET_PARTITIONS)
SCHEMA = "status string, pid long, rows long, key string, etag string, detail string"


def write_partition_to_s3(pdf_iter):
    """Runs on an EXECUTOR. Everything it needs is either imported locally or captured as
    a plain dict/str -- no SparkSession, no dbutils, no driver objects."""
    import json as _json
    import uuid as _uuid

    import boto3 as _boto3
    import pandas as _pd

    try:
        from pyspark import TaskContext

        pid = int(TaskContext.get().partitionId())
    except Exception:
        pid = -1

    def _scrub(text):
        """The detail string is printed to the driver log AND returned in the job's output
        JSON. An SDK error can quote request material, so strip the credential bytes before
        the string leaves the executor. Scrub first, truncate second -- truncating first
        could leave a half-secret that no longer matches the replace()."""
        for secret in (FROZEN["secret_key"], FROZEN["token"]):
            if secret:
                text = text.replace(secret, "<redacted>")
        return text

    rows = sum(len(pdf) for pdf in pdf_iter)  # the iterator must be drained
    try:
        client = _boto3.Session(
            aws_access_key_id=FROZEN["access_key"],
            aws_secret_access_key=FROZEN["secret_key"],
            aws_session_token=FROZEN["token"],
            region_name=FROZEN["region"],
        ).client("s3")
        key = f"{EXECUTOR_PREFIX}/part-{pid}-{_uuid.uuid4().hex[:8]}.json"
        payload = _json.dumps(
            {"run_id": RUN_ID, "partition_id": pid, "rows": rows, "written_by": "executor"},
            sort_keys=True,
        ).encode()
        put = client.put_object(Bucket=BUCKET, Key=key, Body=payload, ContentType="application/json")
        # Self-check on the executor before claiming success.
        echo = client.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        status = "ok" if echo == payload else "mismatch"
        yield _pd.DataFrame([{"status": status, "pid": pid, "rows": rows, "key": key,
                              "etag": put["ETag"].strip('"'), "detail": ""}])
    except Exception as exc:  # report the failure as data; do not kill the run
        detail = _scrub(f"{type(exc).__name__}: {exc}")[:200]
        yield _pd.DataFrame([{"status": "fail", "pid": pid, "rows": rows, "key": "",
                              "etag": "", "detail": detail}])


t0 = time.perf_counter()
records = df.mapInPandas(write_partition_to_s3, SCHEMA).toPandas().to_dict("records")
executor_seconds = round(time.perf_counter() - t0, 3)
for r in records:
    print(f"  executor pid={r['pid']} status={r['status']} rows={r['rows']} "
          f"key={r['key'] or '-'} detail={r['detail']}")
print(f"executor stage duration : {executor_seconds}s")

ok_records = [r for r in records if r["status"] == "ok"]
keys = [r["key"] for r in ok_records]
distinct_keys = sorted(set(keys))
# "task", not "executor": serverless may schedule all four tasks onto one executor. What is
# actually proven is that four independent task processes each signed their own request.
check(
    "every_task_wrote_its_own_object",
    len(ok_records) == len(records) and len(distinct_keys) == len(records) and len(records) > 1,
    f"tasks={len(records)} ok={len(ok_records)} distinct_keys={len(distinct_keys)}",
)

# Without this, every other check in this cell would still pass if mapInPandas had handed
# the executors empty iterators -- objects would be written, keys would be distinct, and
# not one input row would have been read. Row counts are the only thing that catches it.
rows_seen = sum(r["rows"] for r in records)
check(
    "executors_consumed_every_source_row",
    rows_seen == SOURCE_ROWS,
    f"rows seen across tasks={rows_seen} source rows={SOURCE_ROWS} "
    f"per_task={[r['rows'] for r in records]}",
)

# Cross-process verification: the DRIVER reads back what the EXECUTORS wrote. If the
# executors had silently written nothing (or to another prefix), this comes out empty.
listed = s3.list_objects_v2(Bucket=BUCKET, Prefix=EXECUTOR_PREFIX).get("Contents", [])
listed_keys = sorted(o["Key"] for o in listed)
print(f"driver list_objects_v2 under {EXECUTOR_PREFIX} -> {len(listed_keys)} keys")
check(
    "driver_lists_exactly_the_executor_keys",
    listed_keys == distinct_keys,
    f"listed={len(listed_keys)} reported={len(distinct_keys)} "
    f"only_in_s3={sorted(set(listed_keys) - set(distinct_keys))} "
    f"only_reported={sorted(set(distinct_keys) - set(listed_keys))}",
)

verified_partitions = []
foreign_run_ids = []
executor_rows_in_s3 = 0
for key in listed_keys:
    doc = json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    verified_partitions.append(doc["partition_id"])
    executor_rows_in_s3 += doc["rows"]
    if doc["run_id"] != RUN_ID:
        foreign_run_ids.append(doc["run_id"])
    print(f"  driver read s3://{BUCKET}/{key} -> {doc}")
# The run_id comparison is the point of this check: without it the assertion would pass on
# any four objects that happened to be under the prefix, including a previous run's.
check(
    "executor_objects_carry_this_run_id_and_distinct_partitions",
    len(set(verified_partitions)) == len(listed_keys)
    and len(listed_keys) > 0
    and not foreign_run_ids,
    f"partition_ids={sorted(verified_partitions)} expected_run_id={RUN_ID} "
    f"foreign_run_ids={foreign_run_ids} rows_recorded_in_objects={executor_rows_in_s3}",
)

if listed_keys:
    s3.delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": k} for k in listed_keys]})
remaining = s3.list_objects_v2(Bucket=BUCKET, Prefix=KEY_PREFIX).get("KeyCount", 0)
check("executor_objects_cleaned_up", remaining == 0, f"objects left under {KEY_PREFIX}: {remaining}")

result["s3_executors"] = {
    "api": "mapInPandas (serverless forbids RDD mapPartitions/foreachPartition)",
    "credential_shipping": "driver ships frozen temporary credentials; executors build their own client",
    "requested_partitions": TARGET_PARTITIONS,
    "source_rows": SOURCE_ROWS,
    "rows_seen_by_executors": rows_seen,
    "aqe_coalesce_partitions": aqe_coalesce,
    "tasks_reported": len(records),
    "tasks_ok": len(ok_records),
    "distinct_object_keys": len(distinct_keys),
    "object_keys": distinct_keys,
    "failures": [r["detail"] for r in records if r["status"] != "ok"],
    "driver_listed_keys": listed_keys,
    "stage_seconds": executor_seconds,
    "objects_left_after_cleanup": remaining,
}

# COMMAND ----------
# 6. Structured job output. A job run returns whatever notebook.exit writes, so the caller
# gets JSON instead of having to scrape driver logs.
failed = [name for name, c in checks.items() if not c["passed"]]
result["checks"] = checks
result["failed_checks"] = failed
result["ok"] = not failed
result["services_reached"] = ["s3", "lambda", "rds-aurora-mysql"]
result["notes"] = [
    "One UC service credential covered all three services; only Aurora needed a "
    "service-specific token (generate_db_auth_token), S3 and Lambda were plain client calls.",
    "Executors received frozen temporary credentials from the driver because dbutils is "
    "driver-only; they never touch the UC service credential themselves.",
    "Calling the Databricks REST API from AWS is not the mirror image of this: Databricks "
    "authenticates with a PAT or OAuth service principal, so that direction needs a secret.",
]

print("\n=== summary ===")
for name, c in checks.items():
    print(f"  {'PASS' if c['passed'] else 'FAIL'}  {name}  ({c['observed']})")
print(f"ok={result['ok']} failed_checks={failed}")

# Deliberately exit rather than raise on failure: raising would lose the JSON, and the
# caller can branch on result["ok"], which is more useful than a stack trace.
dbutils.notebook.exit(json.dumps(result, default=str))
