# Troubleshooting

Symptom-first lookup for Aurora MySQL IAM authentication failures across .NET, Python, Lambda and Databricks, with the diagnostic commands that actually separate one cause from another.

## Lookup table

| Symptom | Most likely cause | Detail |
|---|---|---|
| `1045 Access denied for user '<u>'@'<ip>' (using password: YES)` | Ambiguous: expired token **or** the signing principal has no `rds-db:connect`. Same error for both. | [1045 Access denied](#1045-access-denied-using-password-yes) |
| Connect hangs, then times out | Networking, never IAM. Lambda outside the VPC, Databricks egress CIDRs not allowlisted, your laptop IP changed, or the cluster is resuming from 0 ACU and the client timeout is too short. | [Connection timeout](#connection-timeout) |
| `1040 Too many connections` | Capacity ceiling, which scales with ACU. Not an auth problem. | [1040 Too many connections](#1040-too-many-connections) |
| `1290 ... running with the --read-only option` | You connected to the reader endpoint and issued a write. | [1290 read-only](#1290-read-only) |
| SQL syntax error near `REQUIRE SSL` | You used the MySQL 5.7 `GRANT ... REQUIRE SSL` form on Aurora MySQL 3.x. | [REQUIRE SSL syntax error](#require-ssl-syntax-error) |
| .NET throws at runtime naming `AWSSDK.SecurityToken` (assembly could not be found) | Package not referenced. It is loaded by reflection, so the build succeeds. | [.NET missing AWSSDK.SecurityToken](#net-missing-awssdksecuritytoken) |
| Server-side connection count climbs forever in a long-running .NET service | Pool fragmentation: MySqlConnector keys pools by connection string and the token is in it. | [.NET pool fragmentation](#net-connection-count-grows-forever) |
| Server-side connection count climbs in a Python service | A new SQLAlchemy `Engine` per token rotation, never disposed. | [SQLAlchemy engine leak](#python-connection-count-grows-forever) |
| Databricks: "the AWS IAM role in the Unity Catalog credential is not configured correctly" | Trust policy is missing a statement, or was reverted out-of-band (a `terraform apply` after a manual CLI edit). | [Unity Catalog credential](#databricks-the-aws-iam-role-in-the-unity-catalog-credential-is-not-configured-correctly) |
| Databricks `JVM_ATTRIBUTE_NOT_SUPPORTED` | RDD APIs (`df.rdd.mapPartitions`, `foreachPartition`) on serverless compute. | [JVM_ATTRIBUTE_NOT_SUPPORTED](#databricks-jvm_attribute_not_supported) |
| Databricks `NO_ACTIVE_SESSION` at pickling time | A `SparkSession` or `dbutils` captured inside an executor closure. | [NO_ACTIVE_SESSION](#databricks-no_active_session) |

Quick discriminator before you read any section: **auth failures come back fast with an error code; networking failures hang and then time out.** If you got a MySQL error number at all, the TCP connection and the TLS handshake succeeded and the problem is not the security group.

---

## 1045 Access denied (using password: YES)

```
MySQL 1045: Access denied for user '<db-iam-user>'@'<client-ip>' (using password: YES)
```

Measured: an **expired token** and a **missing `rds-db:connect`** produce the identical error. Nothing in the message distinguishes them. Work the ladder in order — the early steps are free and client-side.

### 1. Did this happen on an already-open connection?

If so, it is not the token. Measured: an already-open connection survives token expiry — 22 probes over 21.4 minutes, 7 of them past the declared TTL, all succeeded. The token is checked **only at connect time**. A 1045 always comes from a fresh connect, so look at what your pool or driver was doing at that moment, not at the age of the session.

### 2. How old is the token?

Extract the signing time from the token itself. The token is a SigV4 presigned URL, so `X-Amz-Date` and `X-Amz-Expires` are query parameters in the "password" string.

```bash
DB_TOKEN=$(aws rds generate-db-auth-token \
  --hostname <your-cluster-endpoint> \
  --port 3306 \
  --region <region> \
  --username <db-iam-user> \
  --profile <your-profile>)

DB_TOKEN="$DB_TOKEN" python3 - <<'EOF'
import datetime, os, urllib.parse

# The token has no scheme, so give urlsplit one before parsing the query string.
parts = urllib.parse.urlsplit("https://" + os.environ["DB_TOKEN"])
q = urllib.parse.parse_qs(parts.query)
signed = datetime.datetime.strptime(q["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ").replace(
    tzinfo=datetime.timezone.utc
)
age = (datetime.datetime.now(datetime.timezone.utc) - signed).total_seconds()
print(f"signed_at={signed.isoformat()} age_s={age:.1f} declared_ttl_s={q['X-Amz-Expires'][0]}")
EOF
```

The token declares `X-Amz-Expires=900` (15 minutes). The **measured** acceptance window is wider: last accepted at 19.34 min (1160.4s), first rejected at 20.35 min (1221.2s). Those bracket 1200s = 900 + 300, consistent with a 5-minute clock-skew tolerance. This is undocumented.

Two consequences for debugging:

- A token that is 17 minutes old and still works does **not** mean your TTL assumption is wrong. Do not tune against the observed window.
- Recommendation: treat 15 minutes as the contract and refresh at 10-12 minutes. If your token age at failure was under 10 minutes, stop looking at expiry and go to step 3.

Also check client clock skew on the signing machine. Signing is local, so a badly wrong clock produces a token that is already outside the window on arrival.

### 3. Which principal actually signed the token?

This is the step people skip. `generate_db_auth_token` **never fails** — it signs locally and succeeds for *any* principal, including one with no database permissions at all. A token in your hand proves nothing about authorization; only the database's verdict does.

Run this with the *same* profile and environment the failing process uses:

```bash
AWS_PROFILE=<your-profile> aws sts get-caller-identity
```

In Lambda, log it from inside the handler rather than assuming — the execution role is what signs, not whatever your terminal has. In Databricks serverless, the signing identity is the role behind the Unity Catalog service credential, not your user.

A useful positive control: if you have a principal you *know* lacks `rds-db:connect` (in this repo, the Terraform user deliberately does), generate a token with it and connect. Token generation succeeds; the database rejects it with exactly this 1045. That confirms your error is the permission arm of the ambiguity.

### 4. Does that principal have `rds-db:connect` on the right ARN?

The resource ARN format is:

```
arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db-user>
```

Two things go wrong here constantly:

- **`<cluster-resource-id>` is the cluster RESOURCE id (`cluster-XXXXXXXX`), not the cluster name.** A policy written with the cluster name looks correct and never matches.
- **`<db-user>` must be the exact database username**, the one in `CREATE USER`, not the IAM principal name.

Get the resource id and confirm IAM auth is enabled on the cluster in one call:

```bash
aws rds describe-db-clusters \
  --db-cluster-identifier <your-cluster-name> \
  --region <region> \
  --query 'DBClusters[0].{ResourceId:DbClusterResourceId,IamAuth:IAMDatabaseAuthenticationEnabled,Engine:EngineVersion}' \
  --output table
```

Then simulate the exact authorization decision instead of reading the policy by eye:

```bash
aws iam simulate-principal-policy \
  --policy-source-arn arn:aws:iam::<account-id>:role/<your-app-role> \
  --action-names rds-db:connect \
  --resource-arns "arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db-iam-user>" \
  --query 'EvaluationResults[0].EvalDecision' \
  --output text
```

The policy is **cluster-scoped, not endpoint-scoped**: measured, one token authenticated against both the writer and the reader endpoint. So if the writer works and the reader does not, the cause is not the IAM policy.

### 5. Does the database user exist with the IAM plugin?

Terraform cannot create this user — it needs a live database connection, not an AWS API call, so it is easy for the user to be missing in a freshly rebuilt environment. From a session that already works (master credentials):

```sql
SELECT user, host, plugin FROM mysql.user WHERE user = '<db-iam-user>';
```

`plugin` must be `AWSAuthenticationPlugin`. If the row is absent or the plugin is `mysql_native_password`, see [AWS setup](02-aws-setup.md) and re-run the bootstrap.

### 6. Is the client presenting TLS?

The recommended user definition includes `REQUIRE SSL`, so a client connecting without TLS will be rejected. Which error text that produces was **not measured** here, so do not use the message to rule it in or out — just confirm your client is configured for TLS (`SslMode=VerifyFull` plus `SslCa` in .NET, `ssl_ca` in PyMySQL) before spending more time.

### Spark JDBC caveat (untested)

If you are hitting 1045 on Spark executors specifically while the driver connects fine, the likely mechanism is that `spark.read.jdbc` carries the token as a **static string** in the JDBC options, serialized to executors, with no way to refresh. Executors that connect late in a long job would present a stale token. This was **not tested** here. The documented remedy is the `org.apache.spark.sql.jdbc.JdbcConnectionProvider` SPI (Spark 3.1+), which mints credentials per connection. Treat this whole paragraph as untested guidance; the pattern that *was* verified end to end is in [Databricks](05-databricks.md).

---

## Connection timeout

A timeout is a **networking** problem. It is never IAM. IAM rejection is a fast, explicit 1045 after a completed TLS handshake; if you never got a MySQL error number, no packet reached the database or no reply came back.

First establish whether it is DNS, routing, or the security group:

```bash
# In-VPC this must resolve to a PRIVATE address.
dig +short <your-cluster-endpoint>

# Reachability of the MySQL port from wherever the client actually runs.
nc -vz <your-cluster-endpoint> 3306
```

Then match the runtime:

### Lambda

A Lambda that is not VPC-attached cannot reach the cluster. It egresses from AWS's shared, non-fixed IP space, which **cannot** be allowlisted in a security group. Attach the function to the VPC: the cluster endpoint then resolves to a private address and the security group authorizes by security group.

- No NAT gateway is needed. Token signing is local (no AWS API call) and Lambda supplies credentials over the link-local metadata endpoint.
- The execution role needs the `AWSLambdaVPCAccessExecutionRole` managed policy so Lambda can manage ENIs. VPC attachment does not work without it, so check the role before you start reading packet paths.

### Databricks serverless

Serverless compute runs in **Databricks' AWS account**, so its egress CIDRs must be allowlisted on the database security group. The symptom when they are missing is exactly this: a connection **timeout**, not an auth error.

The ranges are published as JSON:

```bash
curl -s https://www.databricks.com/networking/v1/ip-ranges.json \
  | jq '[.. | objects
         | select(.service? == "Databricks"
                  and .type? == "outbound"
                  and .platform? == "aws"
                  and .region? == "<region>")]'
```

Filter on `service=Databricks`, `type=outbound`, `platform=aws`, `region=<your region>`. Inspect the raw document first — the layout is Databricks' to change; the recursive-descent filter above is deliberately schema-agnostic.

These CIDRs are **shared across all Databricks serverless customers** and Databricks rotates them, which is both a security consideration and a recurring maintenance burden. On Premium, prefer NCC dedicated IPs or PrivateLink instead of allowlisting the shared ranges.

### Laptop / workstation

Your public IP changed (new network, ISP re-lease, VPN toggled) and the security group rule still names the old one. Compare:

```bash
curl -s https://checkip.amazonaws.com
```

against the CIDRs on the cluster's security group.

### Cluster resuming from 0 ACU

With `min_capacity = 0` the cluster auto-pauses. **Measured: a cold connect after auto-pause takes 8 seconds.** That is fine against a generous timeout and fatal against a tight one.

MySqlConnector defaults `ConnectionTimeout` to **15 seconds**, which is too short for a resuming cluster — this caused a real test failure here. Recommendation: set 60 seconds in any environment where the cluster can be paused.

```
Server=<your-cluster-endpoint>;Port=3306;Database=<db>;UserID=<db-iam-user>;ConnectionTimeout=60;SslMode=VerifyFull;SslCa=<path>/global-bundle.pem
```

---

## 1040 Too many connections

```
MySQL 1040: Too many connections
```

This is a capacity ceiling and it scales with ACU. **Measured at `max_capacity = 1` ACU: `@@max_connections = 90`. Exactly 90 connections were held; connection 91 failed with 1040.**

The important negative result: it failed with **1040, not 1045**. IAM auth is not the scaling bottleneck. Connect latency also stayed flat (median ~1.5s) from 10 to 90 concurrent connections, so IAM signing is not adding per-connection cost under load either.

Check where you are against the ceiling:

```sql
SELECT @@max_connections AS max_conn;
SHOW STATUS LIKE 'Threads_connected';

SELECT USER, COUNT(*) AS sessions
FROM information_schema.PROCESSLIST
GROUP BY USER
ORDER BY sessions DESC;
```

If the count for your IAM user is far higher than your service's configured pool size, you are not out of capacity — you are leaking pools. Go to [.NET pool fragmentation](#net-connection-count-grows-forever) or [SQLAlchemy engine leak](#python-connection-count-grows-forever).

Otherwise this is a sizing decision: raise `max_capacity` or lower client pool sizes. Behaviour above 1 ACU was **not measured** here, so the 90 figure should not be extrapolated linearly.

---

## 1290 read-only

```
MySQL 1290: The MySQL server is running with the --read-only option so it cannot execute this statement
```

You connected to the **reader** endpoint and issued a write. Measured: the reader endpoint rejects writes with errno 1290.

```sql
SELECT @@read_only, @@hostname;
```

Fix the endpoint, not the permissions. Note that the IAM policy is cluster-scoped: measured, one token authenticated against both the writer and the reader endpoint, so a reader/writer mix-up never shows up as an auth error — it shows up here, at statement execution.

Related, on failover: measured, the writer was promoted in 36.3s, the held connection died at 24.7s, and a **new** IAM connection was writable 1.2s after promotion. IAM auth needs no special failover handling — normal reconnect logic is sufficient, because the token is only checked at connect time. Repeated or concurrent failovers, and failover under active write load, were **not tested**.

---

## REQUIRE SSL syntax error

A syntax error pointing at `REQUIRE SSL` in a `GRANT` statement means you used the MySQL 5.7 form. AWS's own documentation shows it, and it is a **syntax error on Aurora MySQL 3.x (MySQL 8.0)**, where `REQUIRE` moved to `CREATE USER` / `ALTER USER`.

Correct sequence, run once against the writer with master credentials:

```sql
CREATE USER '<db-iam-user>'@'%' IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
ALTER USER '<db-iam-user>'@'%' REQUIRE SSL;
GRANT ALL PRIVILEGES ON `<db>`.* TO '<db-iam-user>'@'%';
FLUSH PRIVILEGES;
```

Verify:

```sql
SELECT user, host, plugin, ssl_type FROM mysql.user WHERE user = '<db-iam-user>';
```

`plugin` must be `AWSAuthenticationPlugin`. An empty `ssl_type` means the `ALTER USER ... REQUIRE SSL` never ran.

Terraform cannot do this step — it needs a live database connection rather than an AWS API call — so it belongs in a bootstrap script that runs after the cluster exists. See [AWS setup](02-aws-setup.md).

If you are on Aurora Serverless **v1**, none of this will work: v1 does not support IAM database authentication at all. You need Serverless v2 or provisioned.

---

## .NET missing AWSSDK.SecurityToken

A runtime failure naming `AWSSDK.SecurityToken` (assembly could not be found) when the credential chain resolves an **assume-role profile**. `AWSSDK.SecurityToken` is loaded by **reflection**, so omitting the reference compiles cleanly and throws only at runtime — typically only in the environment that uses an assume-role profile, which is often not the developer's.

All three packages are required:

```bash
dotnet add package AWSSDK.RDS
dotnet add package MySqlConnector
dotnet add package AWSSDK.SecurityToken
```

Confirm all three are present, including transitively:

```bash
dotnet list package --include-transitive
```

Because this reproduces only under an assume-role profile, add a startup smoke test that resolves credentials and generates one token in every environment you deploy to, rather than relying on local runs. Details in [.NET migration](03-dotnet-migration.md).

---

## .NET connection count grows forever

Symptom: a long-running .NET service whose server-side connection count for the IAM user climbs monotonically, eventually reaching [1040](#1040-too-many-connections), even though the application's pool size is small and it closes every connection.

Cause, measured: **MySqlConnector keys connection pools by connection string.** The IAM token is the password inside that string, so every rotation produces a new string and therefore a **new pool**.

Measured evidence:

| Scenario | Server-side connections |
|---|---|
| Same token, 10 open/close cycles | 1 (pooling works normally) |
| 5 rotated tokens | 5 distinct pools, 5 connections |
| Those 5 pools after 210s idle | Still 5, **not reaped** |
| With `ClearPool` on the superseded string | delta 1 |
| With `IamTokenConnectionFactory` (this repo) | delta 0, token generations advanced 1 -> 6 |

`ConnectionIdleTimeout` (default 180s) is enforced **lazily** — only when that pool is next asked for a connection. An orphaned pool is never asked again, so it is never cleaned up. This is a real leak and it is unbounded in a long-lived process.

Detect it:

```sql
SELECT COUNT(*) AS open_sessions
FROM information_schema.PROCESSLIST
WHERE USER = '<db-iam-user>';
```

Sample that over several token-rotation intervals. Flat is healthy; a staircase that never comes down is this bug.

Minimal remediation — clear the superseded pool whenever the connection string changes:

```csharp
using System;
using Amazon;
using Amazon.RDS.Util;
using MySqlConnector;

public static class ConnectionSource
{
    private static readonly RegionEndpoint Region = RegionEndpoint.GetBySystemName("<region>");
    private const string Endpoint = "<your-cluster-endpoint>";
    private const int MySqlPort = 3306;
    private const string DbUser = "<db-iam-user>";
    private const string Database = "<db>";
    private const string SslCaPath = "<path>/global-bundle.pem";

    private static readonly object Gate = new();
    private static string _current = BuildConnectionString();

    public static MySqlConnection Open()
    {
        string useThis;
        lock (Gate)
        {
            var next = BuildConnectionString();
            if (!string.Equals(next, _current, StringComparison.Ordinal))
            {
                // The old string's pool will never be asked for a connection again,
                // and idle reaping is lazy, so nothing would ever close it.
                using (var carrier = new MySqlConnection(_current))
                {
                    MySqlConnection.ClearPool(carrier);
                }
                _current = next;
            }
            useThis = _current;
        }

        var conn = new MySqlConnection(useThis);
        conn.Open();
        return conn;
    }

    private static string BuildConnectionString()
    {
        // Local SigV4 signing: no AWS API call once the credential chain has resolved.
        var token = RDSAuthTokenGenerator.GenerateAuthToken(Region, Endpoint, MySqlPort, DbUser);
        return new MySqlConnectionStringBuilder
        {
            Server = Endpoint,
            Port = MySqlPort,
            Database = Database,
            UserID = DbUser,
            Password = token,
            SslMode = MySqlSslMode.VerifyFull,
            SslCa = SslCaPath,
            ConnectionTimeout = 60,   // 15s default is too short for a 0-ACU resume
        }.ConnectionString;
    }
}
```

The repo's `IamTokenConnectionFactory` measured **delta 0** under the identical 5-rotation test and is the recommended approach; see [.NET migration](03-dotnet-migration.md).

Two traps when writing a test for this:

- **Do not assert "N rotations produce N distinct pool keys."** Measured, 5 rotations produced only **4** distinct keys, because the token embeds `X-Amz-Date` at 1-second resolution — two rotations within the same second yield an identical token and therefore the same key.
- Do not build a fresh credential-resolving session or client per token. Measured on the Python side, a new boto3 `Session` per call costs **409ms median** (credential resolution for an assume-role profile makes an STS call) versus **2.17ms** reused, and **0.249ms** after client caching. Pure SigV4 signing is **0.08ms**. If your token generation looks slow, it is credential resolution, not signing.

---

## Python connection count grows forever

PyMySQL has **no connection pooling**, so the .NET pool-fragmentation problem does not apply to plain PyMySQL code. If you are seeing growth in a Python service, you are almost certainly on SQLAlchemy.

Measured, open server sessions sampled over a rotation sequence:

| Pattern | Open server sessions |
|---|---|
| One stable `Engine` + a `do_connect` event hook injecting a fresh token per physical connect | `[5, 5, 5, 5]` — flat, with 18 distinct tokens across 21 physical connects |
| A new `Engine` per token rotation, never disposed | `[3, 6, 9, 12]` — linear leak |

The second row was the positive control proving the measurement can detect a leak. If your numbers look like it, search the codebase for `create_engine` inside any function that also generates a token — the engine must be created once and kept.

The working pattern and full code are in [Python migration](04-python-migration.md).

---

## Databricks: "the AWS IAM role in the Unity Catalog credential is not configured correctly"

This message is misleading — it does not tell you *which* part is wrong. On serverless, auth goes through a Unity Catalog **service credential** (`purpose=SERVICE`), created via `POST /api/2.1/unity-catalog/credentials`, whose response returns `unity_catalog_iam_arn` and `external_id`.

Validate first, because it tells you which check failed:

```bash
curl -s -X POST \
  -H "Authorization: Bearer $DATABRICKS_TOKEN" \
  -H "Content-Type: application/json" \
  "https://<your-workspace-host>/api/2.1/unity-catalog/validate-credentials" \
  -d '{"credential_name": "<your-credential-name>", "purpose": "SERVICE"}'
```

The response reports `ASSUME_ROLE`, `SELF_ASSUME_ROLE` and `EXTERNAL_ID_CONDITION`. **All three must be PASS.**

The trust policy needs **three** statements:

1. The Unity Catalog master role, with an `sts:ExternalId` condition.
2. **Self-assume** — the role trusting itself. This is a Unity Catalog requirement and it is the one people miss; it surfaces as `SELF_ASSUME_ROLE` failing.
3. `ec2.amazonaws.com`, for classic compute.

Inspect what is actually on the role right now:

```bash
aws iam get-role \
  --role-name <your-databricks-role-name> \
  --query 'Role.AssumeRolePolicyDocument' \
  --output json
```

### The failure mode that actually happened here

The trust policy was set with the **AWS CLI** instead of in Terraform. It worked — until the next `terraform apply`, which **reverted it** and broke the credential with exactly this misleading error. Nothing in the message points at Terraform.

If the credential worked yesterday and broke with no Databricks-side change, check for an intervening `terraform apply` before anything else. The fix is to codify the trust policy in IaC rather than reapplying it by hand.

Classic compute additionally requires `iam:PassRole` on the workspace's cross-account role and instance profile registration in the workspace (the `databricks_instance_profile` resource needs `iam_role_arn` set when the role name and the instance profile name differ). The AWS side of this was fully built and verified here — role trust, `rds-db:connect`, instance profile association, `iam:PassRole` — but **classic compute was never exercised end to end**, because Databricks Free Edition has no classic compute. Treat classic-compute guidance as unproven.

Detecting Free Edition, which is serverless-only and therefore cannot use instance profiles at all:

```bash
curl -s -H "Authorization: Bearer $DATABRICKS_TOKEN" \
  "https://<your-workspace-host>/api/2.0/clusters/list-node-types"
```

Zero node types returned means serverless-only: no cross-account IAM role, no VPC in your AWS account, no instance profiles.

---

## Databricks JVM_ATTRIBUTE_NOT_SUPPORTED

Serverless compute **forbids RDD APIs**. `df.rdd.mapPartitions(...)` and `df.rdd.foreachPartition(...)` raise `JVM_ATTRIBUTE_NOT_SUPPORTED`.

Use `mapInPandas` or `mapInArrow` instead. Both give you the per-partition boundary you wanted from `mapPartitions`, which is what you need to open one database connection per partition rather than one per row.

The verified per-partition connection pattern is in [Databricks](05-databricks.md).

---

## Databricks NO_ACTIVE_SESSION

Raised at **cloudpickle time**, when the closure is serialized, not on the executor. It means a `SparkSession` — or something that transitively holds one — was captured in a function being shipped to executors.

`dbutils.credentials` is **driver-only**. Executors cannot use it, and capturing the `SparkSession` in an executor closure fails at cloudpickle time with `NO_ACTIVE_SESSION`. So the obvious approach ("just call `dbutils.credentials` inside `mapInPandas`") cannot work.

The verified pattern inverts it:

1. The **driver** obtains frozen temporary AWS credentials from the service credential (valid roughly one hour):
   ```python
   import boto3
   session = boto3.Session(
       botocore_session=dbutils.credentials.getServiceCredentialsProvider("<credential-name>")
   )
   frozen = session.get_credentials().get_frozen_credentials()
   ```
2. Those **AWS credentials** are shipped to executors as plain values.
3. Each executor **signs its own short-lived database token locally** with boto3, at connect time.

The database token is never serialized, so it can never be stale on an executor.

Measured: 4 partitions, 4/4 executors succeeded, **4 distinct backend connection ids**, all 8 input rows accounted for.

Security note: this serializes temporary AWS credentials to executors. On **classic** compute you avoid that entirely, because each executor has the instance profile natively — but classic compute was not exercised here (see above).

---

## What was not measured

Do not infer these from anything on this page:

- Databricks classic compute / instance profile end to end — blocked by environment.
- Spark's built-in JDBC datasource (`spark.read.jdbc`) with IAM tokens.
- Token rotation over hours or days; only minutes were exercised.
- Behaviour above 1 ACU.
- Repeated or concurrent failovers, and failover under active write load.

## See also

- [Concepts and token mechanics](01-how-it-works.md)
- [AWS setup](02-aws-setup.md)
- [.NET migration](03-dotnet-migration.md)
- [Python migration](04-python-migration.md)
- [Databricks](05-databricks.md)
