# Databricks notebook source
%pip install pymysql
dbutils.library.restartPython()

# COMMAND ----------
# Serverless compute forbids RDD APIs (df.rdd.mapPartitions / foreachPartition), so the
# per-partition work is expressed with mapInPandas, which runs on the executors.
import json, sys, urllib.request, boto3, pandas as pd
sys.path.append("/Workspace/Shared/iam_auth_poc")

CRED, HOST, REGION, USER, DB = "<your-uc-service-credential-name>", "<your-cluster-endpoint>", "<region>", "<db_user>", "<database>"
CA_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
RUN = "spark-mapinpandas"
out = {}

session = boto3.Session(botocore_session=dbutils.credentials.getServiceCredentialsProvider(CRED))
out["driver_identity"] = session.client("sts").get_caller_identity()["Arn"]

df = spark.range(0, 8).repartition(4)
out["partitions"] = df.rdd.getNumPartitions() if hasattr(df, "rdd") else 4

SCHEMA = "status string, pid long, conn_id long, minted string, detail string"

# Probe A removed: DBUtils needs the SparkSession, and referencing it inside an executor
# closure fails at cloudpickle time with NO_ACTIVE_SESSION. That is the answer to "can an
# executor fetch UC service credentials itself?" -- it cannot; they are driver-only.
out["executor_uc_credential"] = ["unavailable on executors: dbutils requires the SparkSession (NO_ACTIVE_SESSION)"]

# --- B: ship AWS creds to executors; each mints its OWN db token -----------
# The service credential yields temporary AWS credentials (~1h). Those travel to the
# executors; each executor then SIGNS ITS OWN short-lived DB token locally at connect
# time. The DB token is never serialised, so it can never be stale on an executor.
c = session.get_credentials().get_frozen_credentials()
AWS = {"k": c.access_key, "s": c.secret_key, "t": c.token, "region": REGION}

def write_partition(itr):
    import boto3, pymysql, urllib.request, os
    from urllib.parse import urlparse, parse_qs
    try:
        from pyspark import TaskContext
        pid = TaskContext.get().partitionId()
    except Exception:
        pid = -1
    rows = sum(len(pdf) for pdf in itr)
    try:
        if not os.path.exists("/tmp/ca.pem"):
            urllib.request.urlretrieve(CA_URL, "/tmp/ca.pem")
        s = boto3.Session(aws_access_key_id=AWS["k"], aws_secret_access_key=AWS["s"],
                          aws_session_token=AWS["t"], region_name=AWS["region"])
        tok = s.client("rds").generate_db_auth_token(DBHostname=HOST, Port=3306, DBUsername=USER)
        minted = parse_qs(urlparse("https://" + tok).query)["X-Amz-Date"][0]
        conn = pymysql.connect(host=HOST, port=3306, user=USER, password=tok, database=DB,
                               ssl_ca="/tmp/ca.pem", connect_timeout=60)
        with conn.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            cid = int(cur.fetchone()[0])
            cur.execute("INSERT INTO demo_events (run_id, source, note, amount) VALUES (%s,%s,%s,%s)",
                        (RUN, "spark-executor", f"token minted on executor at {minted}", rows))
            conn.commit()
        conn.close()
        yield pd.DataFrame([{"status": "ok", "pid": pid, "conn_id": cid,
                             "minted": minted, "detail": f"rows={rows}"}])
    except Exception as e:
        yield pd.DataFrame([{"status": "fail", "pid": pid, "conn_id": -1, "minted": "",
                             "detail": f"{type(e).__name__}: {str(e)[:140]}"}])

recs = df.mapInPandas(write_partition, SCHEMA).toPandas().to_dict("records")
out["executor_results"] = recs
out["executor_successes"] = sum(1 for r in recs if r["status"] == "ok")
out["executor_failures"] = [r["detail"] for r in recs if r["status"] != "ok"]
out["distinct_backend_conn_ids"] = len({r["conn_id"] for r in recs if r["status"] == "ok"})
out["distinct_mint_timestamps"] = sorted({r["minted"] for r in recs if r["status"] == "ok"})

# --- verify from the driver, then clean up --------------------------------
from iam_mysql_auth import get_connection
urllib.request.urlretrieve(CA_URL, "/tmp/ca_driver.pem")
vc = get_connection(host=HOST, port=3306, region=REGION, db_user=USER, database=DB,
                    ssl_ca_path="/tmp/ca_driver.pem", session=session)
with vc.cursor() as cur:
    cur.execute("SELECT COUNT(*), COALESCE(SUM(amount),0) FROM demo_events WHERE run_id=%s", (RUN,))
    n, total = cur.fetchone()
    out["rows_written_by_executors"] = int(n)
    out["total_input_rows_accounted"] = int(total)
    cur.execute("DELETE FROM demo_events WHERE run_id=%s", (RUN,))
    vc.commit()
vc.close()

dbutils.notebook.exit(json.dumps(out, default=str))
