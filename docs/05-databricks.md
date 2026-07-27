# Databricks: serverless and classic compute

How to reach an IAM-authenticated Aurora MySQL cluster from Databricks — the serverless path
(Unity Catalog service credential), the classic path (instance profile), the networking that
makes a timeout look like an auth failure, and what does and does not work on Spark executors.

The token mechanics themselves are the same everywhere; if you have not read them, start with
[Python migration](04-python-migration.md). This page only covers what is specific to Databricks.

## Decide first: is your workspace serverless-only?

This fork determines everything downstream. **Instance profiles are impossible on a
serverless-only workspace** — there is no cross-account IAM role and no VPC in your AWS
account for Databricks to attach one to. Databricks Free Edition is serverless-only.

The reliable detection is the classic node type count. If it returns `0`, you are
serverless-only:

```bash
export DATABRICKS_HOST=https://<your-workspace-host>
export DATABRICKS_TOKEN=<your-pat>

curl -s -H "Authorization: Bearer $DATABRICKS_TOKEN" \
  "$DATABRICKS_HOST/api/2.0/clusters/list-node-types" \
  | python3 -c "import sys, json; print(len(json.load(sys.stdin).get('node_types', [])))"
```

| Result | Compute available | Auth mechanism | Section |
|---|---|---|---|
| `0` node types | Serverless only (Free Edition) | Unity Catalog SERVICE credential | [A](#a-serverless-unity-catalog-service-credential) |
| Non-zero | Classic clusters available | Instance profile (or a service credential for serverless jobs) | [B](#b-classic-compute-instance-profile) |

A workspace with classic compute can use either. A serverless-only workspace has exactly one
option.

## A. Serverless: Unity Catalog service credential

Serverless compute runs in **Databricks' own AWS account**, so it cannot carry an instance
profile from yours. Instead, Unity Catalog assumes a role in your account on the workload's
behalf and hands the result to the notebook as ordinary AWS credentials.

### A.1 Create the credential

The role must already exist and have `rds-db:connect` attached. Create the credential with
`skip_validation` on the first pass — the trust policy cannot be written until this call
returns the values it depends on.

```bash
curl -s -X POST -H "Authorization: Bearer $DATABRICKS_TOKEN" \
  "$DATABRICKS_HOST/api/2.1/unity-catalog/credentials" \
  -d '{
    "name": "<credential-name>",
    "purpose": "SERVICE",
    "aws_iam_role": {"role_arn": "arn:aws:iam::<account-id>:role/<your-role-name>"},
    "skip_validation": true
  }'
```

The response carries two values you need next: `unity_catalog_iam_arn` (the Databricks-side
master role that will assume yours) and `external_id`.

### A.2 The three trust policy statements

All three are required. The self-assume statement — the role trusting **itself** — is a Unity
Catalog requirement and is the one people miss.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "UnityCatalogServiceCredential",
      "Effect": "Allow",
      "Principal": {"AWS": "<unity_catalog_iam_arn from the create response>"},
      "Action": "sts:AssumeRole",
      "Condition": {"StringEquals": {"sts:ExternalId": "<external_id from the create response>"}}
    },
    {
      "Sid": "SelfAssumeRequiredByUnityCatalog",
      "Effect": "Allow",
      "Principal": {"AWS": "arn:aws:iam::<account-id>:role/<your-role-name>"},
      "Action": "sts:AssumeRole"
    },
    {
      "Sid": "Ec2InstanceProfileForClassicCompute",
      "Effect": "Allow",
      "Principal": {"Service": "ec2.amazonaws.com"},
      "Action": "sts:AssumeRole"
    }
  ]
}
```

The third statement is only needed if the same role also backs a classic instance profile.
Keeping both on one role is convenient but not required.

Put this in your IaC, not the CLI — see [the drift incident](#iac-set-this-trust-policy-in-terraform)
below, which is not hypothetical.

### A.3 Validate before going further

```bash
curl -s -X POST -H "Authorization: Bearer $DATABRICKS_TOKEN" \
  "$DATABRICKS_HOST/api/2.1/unity-catalog/validate-credentials" \
  -d '{"credential_name": "<credential-name>", "purpose": "SERVICE"}'
```

The response reports `ASSUME_ROLE`, `SELF_ASSUME_ROLE` and `EXTERNAL_ID_CONDITION`. **All
three must be PASS.** A failure here is far cheaper to read than the runtime error you get
otherwise, which points at Databricks configuration rather than at the trust policy.

### A.4 Using it on the driver

The credential produces a normal botocore credential provider, so it drops into a `boto3.Session`
and everything downstream — token signing included — is unchanged from any other runtime.

```python
# Databricks notebook, serverless compute
%pip install pymysql
dbutils.library.restartPython()

# COMMAND ----------
import urllib.request

import boto3
import pymysql

CREDENTIAL = "<credential-name>"
HOST = "<your-cluster-endpoint>"
PORT = 3306
REGION = "<region>"
DB_USER = "<db_user>"
DATABASE = "<database>"
CA_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
CA_PATH = "/tmp/rds-ca.pem"

urllib.request.urlretrieve(CA_URL, CA_PATH)

# The service credential is the only Databricks-specific line. Everything after it is
# identical to Lambda or a laptop.
session = boto3.Session(
    botocore_session=dbutils.credentials.getServiceCredentialsProvider(CREDENTIAL)
)

token = session.client("rds", region_name=REGION).generate_db_auth_token(
    DBHostname=HOST, Port=PORT, DBUsername=DB_USER
)

# Aurora resuming from 0 ACU took a measured 8 s to accept a connection, and a 15 s driver
# default was measured (in .NET) to be too short for that resume. 60 s is a recommendation,
# not a measured threshold.
conn = pymysql.connect(
    host=HOST, port=PORT, user=DB_USER, password=token, database=DATABASE,
    ssl_ca=CA_PATH, connect_timeout=60,
)
with conn.cursor() as cur:
    cur.execute("SELECT NOW(), CURRENT_USER()")
    print(cur.fetchone())
conn.close()
```

Reuse one `boto3` client for the life of the process rather than constructing a session per
token: building a new `boto3.Session` per call measured 409 ms median (credential resolution
makes an STS call), a reused session 2.17 ms, and a cached client 0.249 ms after the first
call. The signing itself is 0.08 ms.

## B. Classic compute: instance profile

> **Status: built and verified on the AWS side, NOT exercised end to end.** The role trust
> policy, `rds-db:connect`, the instance profile association and `iam:PassRole` were all
> created and verified. No cluster ever launched with it, because the workspace used here is
> Free Edition and has no classic compute. This section is therefore correct as far as the AWS
> control plane can confirm, and unproven beyond that point.

Classic clusters run on EC2 instances **in your AWS account**, so each executor gets the
instance profile natively. That is a real advantage over serverless: no AWS credentials ever
need to be serialized to executors (see [Spark](#spark-on-databricks) below).

Four steps:

1. Trust policy on the role allows `ec2.amazonaws.com` (the third statement in A.2).
2. Attach the `rds-db:connect` policy to that role.
3. Wrap the role in an instance profile.
4. Grant the workspace's **cross-account role** `iam:PassRole` on that role, then register the
   instance profile in the workspace.

Step 4 is the one most often skipped. The workspace's cross-account role is what launches the
EC2 instances, so it is the principal that needs `iam:PassRole` on your role. This ordering was
not exercised against a running cluster here — see the status note above.

```hcl
# The workspace's cross-account role launches the EC2 instances, so it is the principal that
# must be allowed to pass the instance role to them.
data "aws_iam_policy_document" "pass_role" {
  statement {
    effect    = "Allow"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.databricks_instance.arn]
  }
}

resource "aws_iam_policy" "pass_role" {
  name   = "<name-prefix>-databricks-passrole"
  policy = data.aws_iam_policy_document.pass_role.json
}

resource "aws_iam_role_policy_attachment" "pass_role" {
  role       = var.databricks_cross_account_role_name
  policy_arn = aws_iam_policy.pass_role.arn
}

# Registers the profile in the workspace (the Terraform equivalent of Admin Console >
# Compute > Instance profiles > Add). iam_role_arn is required whenever the role name and
# the instance profile name differ, which they do by default if you name them separately.
resource "databricks_instance_profile" "rds_iam" {
  instance_profile_arn = aws_iam_instance_profile.databricks.arn
  iam_role_arn         = aws_iam_role.databricks_instance.arn

  depends_on = [aws_iam_role_policy_attachment.pass_role]
}
```

Registration validates the profile, so apply the `iam:PassRole` attachment first — hence the
explicit `depends_on`. If validation fails immediately after granting it, IAM propagation is
the likely cause; re-apply before reaching for `skip_validation`.

## Networking: a timeout here is not an auth problem

Auth failures surface as `1045 Access denied`. If the connection **hangs and times out**, the
packet never arrived and no amount of IAM work will fix it.

| Where the client runs | What the database security group must allow | Basis |
|---|---|---|
| Databricks serverless | Databricks' published serverless egress CIDRs for your region | measured: missing CIDRs produce a timeout, not an auth error |
| Databricks classic | reachability from wherever the cluster's VPC egresses; allow by security group when that VPC can reach the database VPC directly | not exercised (no classic compute available) |
| In-VPC Lambda | the Lambda's security group | measured: the endpoint resolves to a private address and the SG authorizes by security group |

Serverless compute runs in Databricks' AWS account, so its egress addresses are published
rather than yours to control. The entries you want are the ones with `service=Databricks`,
`type=outbound`, `platform=aws` and your region. This walks the document rather than assuming
its nesting, so it survives a schema change:

```bash
curl -s https://www.databricks.com/networking/v1/ip-ranges.json | python3 -c "
import sys, json

REGION = '<region>'

def records(node):
    if isinstance(node, dict):
        if 'service' in node and 'type' in node:
            yield node
        for value in node.values():
            yield from records(value)
    elif isinstance(node, list):
        for value in node:
            yield from records(value)

for entry in records(json.load(sys.stdin)):
    if (entry.get('service') == 'Databricks'
            and entry.get('type') == 'outbound'
            and entry.get('platform') == 'aws'
            and entry.get('region') == REGION):
        print(json.dumps(entry))
"
```

Allowlist the CIDRs from the matching entries on the database security group.

Two warnings about doing that:

- **These CIDRs are shared across all Databricks serverless customers.** Allowlisting them
  admits network reachability from a large shared pool, not from your workspace specifically.
  The database still requires a token signed by a principal holding `rds-db:connect`, plus TLS,
  so this is not an authorization hole — but it is a weaker network boundary than you may
  assume, and worth stating explicitly in a design review.
- **Databricks rotates them.** A static allowlist will silently rot. On Premium, prefer NCC
  dedicated egress IPs or PrivateLink instead.

## Spark on Databricks

Three constraints stack up here, in the order you hit them.

### Serverless forbids RDD APIs

`df.rdd.mapPartitions` and `df.rdd.foreachPartition` raise `JVM_ATTRIBUTE_NOT_SUPPORTED` on
serverless compute. Any per-partition connection pattern must be written with `mapInPandas`
or `mapInArrow`.

### dbutils.credentials is driver-only

Executors cannot fetch the Unity Catalog service credential themselves. `dbutils` needs the
`SparkSession`, and capturing the session inside an executor closure fails at cloudpickle time
with `NO_ACTIVE_SESSION`. There is no workaround: the credential has to be obtained on the
driver.

### The verified executor pattern

The driver obtains **frozen temporary AWS credentials** from the service credential (valid
roughly an hour) and ships those to the executors. Each executor then **signs its own
short-lived database token locally** at connect time. The database token is never serialized,
so it can never be stale on an executor — which is precisely the failure mode a static token
would produce on a long job.

```python
# Databricks notebook, serverless compute
%pip install pymysql
dbutils.library.restartPython()

# COMMAND ----------
import boto3

CREDENTIAL = "<credential-name>"
HOST = "<your-cluster-endpoint>"
PORT = 3306
REGION = "<region>"
DB_USER = "<db_user>"
DATABASE = "<database>"
CA_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"

session = boto3.Session(
    botocore_session=dbutils.credentials.getServiceCredentialsProvider(CREDENTIAL)
)

# Freeze the temporary credentials on the driver. Only these travel to executors; the
# database token does not, so it cannot arrive expired.
frozen = session.get_credentials().get_frozen_credentials()
AWS = {
    "key": frozen.access_key,
    "secret": frozen.secret_key,
    "token": frozen.token,
    "region": REGION,
}

SCHEMA = "status string, partition_id long, conn_id long, detail string"


def write_partition(iterator):
    # Runs on an executor. Imports are inside the function because the closure is what
    # gets shipped, not the notebook's module state.
    import os
    import urllib.request

    import boto3
    import pandas as pd
    import pymysql

    try:
        from pyspark import TaskContext
        partition_id = TaskContext.get().partitionId()
    except Exception:
        partition_id = -1

    rows = sum(len(pdf) for pdf in iterator)

    ca_path = "/tmp/rds-ca.pem"
    if not os.path.exists(ca_path):
        urllib.request.urlretrieve(CA_URL, ca_path)

    executor_session = boto3.Session(
        aws_access_key_id=AWS["key"],
        aws_secret_access_key=AWS["secret"],
        aws_session_token=AWS["token"],
        region_name=AWS["region"],
    )
    token = executor_session.client("rds").generate_db_auth_token(
        DBHostname=HOST, Port=PORT, DBUsername=DB_USER
    )

    try:
        conn = pymysql.connect(
            host=HOST, port=PORT, user=DB_USER, password=token, database=DATABASE,
            ssl_ca=ca_path, connect_timeout=60,
        )
        with conn.cursor() as cur:
            cur.execute("SELECT CONNECTION_ID()")
            conn_id = int(cur.fetchone()[0])
            cur.execute(
                "INSERT INTO <table> (partition_id, row_count) VALUES (%s, %s)",
                (partition_id, rows),
            )
            conn.commit()
        conn.close()
        yield pd.DataFrame([{
            "status": "ok", "partition_id": partition_id,
            "conn_id": conn_id, "detail": f"rows={rows}",
        }])
    except Exception as exc:
        yield pd.DataFrame([{
            "status": "fail", "partition_id": partition_id,
            "conn_id": -1, "detail": f"{type(exc).__name__}: {exc}",
        }])


df = spark.range(0, 8).repartition(4)
results = df.mapInPandas(write_partition, SCHEMA).toPandas()
print(results)
print("distinct backend connection ids:", results.loc[results.status == "ok", "conn_id"].nunique())
```

Measured with 4 partitions:

| Observation | Value |
|---|---|
| Executors succeeded | 4 / 4 |
| Distinct backend connection ids | 4 |
| Input rows accounted for | 8 / 8 |
| Where the token was minted | on the executor, at connect time |

**Security trade-off:** this serializes temporary AWS credentials to executors. They are
short-lived and scoped to the role, but they are real credentials crossing a serialization
boundary, and that should be a conscious decision rather than an accident. On classic compute
you avoid it entirely — every executor already carries the instance profile, so each can sign
its own token with no shipped credentials at all. That is the strongest technical argument for
classic compute in this design.

### spark.read.jdbc: untested, with a known hazard

**Not tested here.** What follows is guidance from the mechanism, not measurement.

Spark's built-in JDBC datasource takes the password as a **static string** in the options map.
With IAM auth that string is a token: it is serialized to every executor and cannot refresh.
A short job is fine. A long job whose executors open connections well after the driver built
the options would fail with `1045 Access denied` — and, since an expired token and a missing
`rds-db:connect` produce the identical error, it would look like a permissions problem.

The documented remedy is the `org.apache.spark.sql.jdbc.JdbcConnectionProvider` SPI (Spark
3.1+), which mints credentials per connection rather than carrying one string. That was not
exercised here either. The `mapInPandas` pattern above sidesteps the problem completely and
**was** verified, so prefer it until you have tested the SPI yourself.

## IaC: set this trust policy in Terraform

This is a real incident, not a caution.

The Unity Catalog trust policy was first applied with the AWS CLI. It worked; every Databricks
test passed. The next `terraform apply` **reverted the trust policy** to what the Terraform
configuration declared, and the credential broke with:

```
the AWS IAM role in the Unity Catalog credential is not configured correctly
```

The error points at Databricks. The cause was Terraform reasserting the configuration it owns.

Codify all three statements in the IaC that owns the role. One wrinkle worth knowing: the
self-assume statement's principal is the role itself, so referencing the role resource creates
a dependency cycle. Build the ARN from known values instead:

```hcl
data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "databricks_instance_trust" {
  statement {
    sid     = "Ec2InstanceProfileForClassicCompute"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }

  statement {
    sid     = "UnityCatalogServiceCredential"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = [var.databricks_uc_master_role_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "sts:ExternalId"
      values   = [var.databricks_uc_external_id]
    }
  }

  # Principal is this same role. Referencing aws_iam_role.databricks_instance here would be
  # a cycle, so the ARN is composed from values already known at plan time.
  statement {
    sid     = "SelfAssumeRequiredByUnityCatalog"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/<your-role-name>"]
    }
  }
}
```

The general lesson: any IAM change made outside IaC against a Terraform-managed resource is
temporary, and the failure surfaces later, with an error that blames the wrong system.

## Related

- [.NET migration](03-dotnet-migration.md) — connection pooling with rotating tokens
- [Python migration](04-python-migration.md) — PyMySQL and SQLAlchemy patterns
- [Test results](07-test-results.md) — the raw measurements behind every number on this page
