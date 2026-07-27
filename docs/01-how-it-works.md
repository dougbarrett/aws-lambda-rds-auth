# How IAM database authentication works

This page explains what an Aurora MySQL IAM auth token actually is, the two steps every
runtime performs to use one, the IAM policy that authorizes it, and the lifetime and
failure semantics that every other page in this set depends on.

## Mental model

Three sentences carry most of the design consequences:

1. An IAM auth token is a **password-shaped string you generate yourself** — a SigV4
   presigned URL that you pass in the password field of an ordinary MySQL connection.
2. Generating one is **local signing**. It makes no AWS API call, takes 0.08 ms
   (measured), and **succeeds for any principal**, authorized or not.
3. Authorization happens **in the database, at connect time, once**. Nothing re-checks the
   token afterwards.

Everything else follows. Because signing is local and free, the correct design is to mint a
fresh token on every physical connect rather than cache one and schedule refreshes. Because
expiry is only evaluated at connect time, an open connection or a warm pool never needs to
be torn down when its token ages out. Because signing always succeeds, an authorization bug
does not surface where you generated the token — it surfaces as a MySQL error at connect
time, and that error is ambiguous.

## What the token actually is

A SigV4 presigned URL, produced from your AWS credentials plus the endpoint host, port,
region, and target database user. Structurally it looks like this — the parameter set is
whatever SigV4 emits, and only two parameters matter for reasoning about behaviour:

```
<your-cluster-endpoint>:3306/?Action=connect&DBUser=<db-user>
  &X-Amz-Date=<utc-timestamp>          <- 1-second resolution
  &X-Amz-Expires=900                   <- 15 minutes, declared by the token itself
  &X-Amz-Signature=<hex>
```

You never make an HTTP request to that URL. It is a signature that Aurora can verify, and
you hand it to the MySQL driver as the password.

The 1-second resolution of `X-Amz-Date` has one practical consequence: **two tokens
generated within the same second for the same host, user and credentials are byte-identical.**
That matters for .NET connection pooling, where the pool key is the connection string —
see [.NET migration](03-dotnet-migration.md).

## The two steps every runtime performs

Every runtime in this repo does exactly the same two things.

| Step | What happens | Network? |
|---|---|---|
| 1. Generate | Sign a token from the ambient AWS credentials | No AWS call for the signing itself; resolving credentials may hit STS |
| 2. Connect | Open a TLS MySQL connection with the token as the password | Yes |

The SDK call differs only in name:

| Runtime | Call |
|---|---|
| Python (boto3) | `rds_client.generate_db_auth_token(DBHostname, Port, DBUsername, Region)` |
| .NET (AWSSDK.RDS) | `RDSAuthTokenGenerator.GenerateAuthToken(region, host, port, dbUser)` |
| Shell | `aws rds generate-db-auth-token` |

A complete, copy-pasteable Python version of both steps:

```python
import boto3
import pymysql

REGION = "<region>"
HOST = "<your-cluster-endpoint>"
PORT = 3306
DB_USER = "<db-user>"
DB_NAME = "<database>"
SSL_CA = "<path-to>/global-bundle.pem"  # RDS CA bundle

# Module-level client, deliberately reused. Constructing a new boto3 Session per call
# re-resolves credentials, which for an assume-role profile makes an STS call:
# 409 ms median, versus 0.08 ms for the signing itself.
_rds = boto3.client("rds", region_name=REGION)


def connect():
    # Step 1. Local SigV4 signing. This cannot fail on an authorization problem -
    # it produces a valid-looking token for any principal.
    token = _rds.generate_db_auth_token(
        DBHostname=HOST, Port=PORT, DBUsername=DB_USER, Region=REGION
    )

    # Step 2. The token is a bearer credential on the wire, and the DB user is created
    # with REQUIRE SSL, so TLS is mandatory rather than optional hardening.
    # connect_timeout is generous because a cluster resuming from 0 ACU took 8 s.
    return pymysql.connect(
        host=HOST,
        port=PORT,
        user=DB_USER,
        password=token,
        database=DB_NAME,
        ssl={"ca": SSL_CA},
        connect_timeout=60,
    )


conn = connect()
try:
    with conn.cursor() as cur:
        cur.execute("SELECT CURRENT_USER()")
        print(cur.fetchone())
finally:
    conn.close()
```

## Credential flow

```
STEP 1 - LOCAL, NO AWS API CALL
  AWS credentials from the default credential chain:
      AWS Lambda            -> execution role, over the link-local metadata endpoint
      Databricks serverless -> Unity Catalog service credential -> AssumeRole
      developer machine     -> assumed-role profile
      EC2 / classic compute -> instance profile  (not exercised in this repo)
                |
                v
      SigV4 sign  ->  token = presigned URL, declares X-Amz-Expires=900
                      0.08 ms; succeeds for ANY principal, authorized or not

STEP 2 - NETWORK, TLS
  connect(host = writer OR reader endpoint,
          user = <db-user>,
          password = <token>)
                |
                v
      Aurora verifies the signature AND evaluates rds-db:connect on
      arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db-user>
                |
                +--> allowed -> session established.
                |              The token is NEVER re-checked for the life of the
                |              connection (measured: 22 probes over 21.4 min,
                |              7 of them past the token TTL, all succeeded).
                |
                +--> denied  -> MySQL 1045
                               "Access denied for user ... (using password: YES)"
                               Identical error for an expired token and for a
                               principal missing rds-db:connect.
```

## Why the same logic works across .NET, Python, Lambda and Databricks

The two steps never change. The only thing that varies between runtimes is **where the AWS
credentials come from**, and that is handled by the SDK's default credential chain, not by
your code. A Lambda execution role, a Unity Catalog service credential, an EC2 instance
profile, and a locally assumed role all arrive at the same `generate_db_auth_token` /
`GenerateAuthToken` call with the same arguments. Lambda, Databricks serverless and a
developer machine were exercised end to end here; the instance-profile path was not (see
[Databricks](05-databricks.md)).

Two properties make this portable in practice:

- **Signing needs no outbound AWS connectivity.** An in-VPC Lambda with no NAT gateway can
  still mint tokens, because the signing is local and Lambda supplies credentials over the
  link-local metadata endpoint. See the Lambda section of
  [Python migration](04-python-migration.md).
- **The token is just a string.** Any MySQL driver that accepts a password accepts it. There
  is no IAM-specific driver, plugin, or connection-string dialect.

What does differ per runtime is **connection lifecycle management**, and that is where the
real migration work is:

| Runtime | The thing that actually bites |
|---|---|
| .NET / MySqlConnector | Pools are keyed by connection string, so every rotated token creates a new pool. Measured leak. See [.NET migration](03-dotnet-migration.md). |
| Plain PyMySQL | No pooling at all, so the fragmentation problem does not exist. See [Python migration](04-python-migration.md). |
| SQLAlchemy | One stable Engine plus a per-physical-connect hook. A new Engine per rotation leaks linearly (measured). See [Python migration](04-python-migration.md). |
| Databricks serverless | `dbutils.credentials` is driver-only; executors need a different pattern. See [Databricks](05-databricks.md). |

## The IAM policy

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "rds-db:connect",
      "Resource": "arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db-user>"
    }
  ]
}
```

### CLUSTER_RESOURCE_ID is the resource id, not the name

The ARN segment is the cluster **resource id** (`cluster-XXXXXXXXXXXX`), not the cluster
identifier you named it. Getting this wrong produces a policy that looks correct, attaches
cleanly, and denies every connection with a 1045.

```bash
aws rds describe-db-clusters \
  --region <region> \
  --db-cluster-identifier <your-cluster-name> \
  --query 'DBClusters[0].DbClusterResourceId' \
  --output text
```

The final segment must match the MySQL user name you connect as.

### The policy is cluster-scoped, not endpoint-scoped

Measured: **one token authenticated against both the writer endpoint and the reader
endpoint.** You do not need a second policy statement, a second database user, or a separate
token to read from a replica.

Recommendation: still generate the token against the hostname you are about to connect to.
It keeps the code obvious and costs nothing.

If you connect to the reader and issue a write, you get errno **1290** (`--read-only`), which
is a routing bug, not an auth bug.

## Token lifetime

| Property | Value | Status |
|---|---|---|
| Declared in the token (`X-Amz-Expires`) | 900 s / 15 min | Documented contract |
| Last token accepted | 19.34 min (1160.4 s) | Measured |
| First token rejected | 20.35 min (1221.2 s) | Measured |
| Implied real window | brackets 1200 s = 900 + 300 | Measured, consistent with a 5-minute clock-skew tolerance |

The observed acceptance window is **wider than the declared 15 minutes**, but that extra
tolerance is undocumented and is not a contract.

Recommendation: **treat 15 minutes as the lifetime and refresh at 10-12 minutes.** Do not
build anything that depends on the ~20-minute observation.

Rotation behaviour over hours or days was not measured — only minutes were exercised.

### Expiry is checked only at connect time

An already-open connection survives its token's expiry. Measured: 22 probes over 21.4
minutes, 7 of them past the TTL, all succeeded.

This is the single most useful fact for migration planning. It means:

- Long-lived connections do not need to be recycled on a token schedule.
- A warm connection pool does not need to be drained when a token ages out.
- The refresh problem is entirely about **opening new connections**, never about keeping
  existing ones.

Combined with the 0.08 ms signing cost, the recommended pattern is: **do not schedule token
refresh at all — mint a fresh token inside your driver's physical-connect hook.** The token
is then correct by construction and can never be stale.

That holds for any driver that does not fold the password into its pool key — PyMySQL, and
SQLAlchemy via its `do_connect` hook. MySqlConnector does fold it in, so on .NET the token
has to be held stable for an interval and the superseded pool explicitly cleared. See
[.NET migration](03-dotnet-migration.md).

### A token is not single-use

Measured: one token opened 20 concurrent connections, producing 20 distinct backend
connection ids. Within its window a token is an ordinary reusable credential.

## Errors and what they actually mean

### The 1045 ambiguity

Because `generate_db_auth_token` never fails, the first observable symptom of any
authorization problem is a connect-time MySQL error:

```
MySQL error 1045: Access denied for user '<db-user>'@'<host>' (using password: YES)
```

**An expired token and a missing `rds-db:connect` produce the identical error string**
(measured). There is nothing in the message that distinguishes them. Check, roughly in
order of how often each is the cause:

1. The signing principal has no `rds-db:connect` for this cluster and user.
2. The ARN contains the cluster **name** instead of the cluster resource id.
3. The `dbuser` segment of the ARN does not match the user you are connecting as.
4. The database user was not created with `AWSAuthenticationPlugin`.
5. The token is older than its window (only plausible if you cached it).

A useful positive control: the Terraform principal in this repo deliberately has **no**
`rds-db:connect`. Its `generate-db-auth-token` call **succeeds**, and the database rejects
the resulting token — which is exactly the shape of an authorization failure here.

### Triage table

| Symptom | Meaning |
|---|---|
| MySQL 1045, "using password: YES" | Auth failure. Ambiguous: expired token **or** missing `rds-db:connect` **or** a wrong ARN. |
| MySQL 1040, "Too many connections" | Capacity, not auth. Measured at exactly 90 connections at `max_capacity = 1` ACU; connection 91 failed. IAM auth is not the scaling bottleneck. |
| MySQL 1290, `--read-only` | You connected to the reader endpoint and issued a write. |
| Connection **timeout**, no MySQL error at all | Network reachability — security group or routing. This is the signature of missing Databricks serverless egress CIDRs, not of an auth problem. See [Databricks](05-databricks.md). |
| First connect after idle is slow | Cold resume from 0 ACU took 8 s (measured). Raise the driver's connect timeout; MySqlConnector's 15 s default caused a real test failure. |

## Prerequisites this page assumes

IAM auth is not purely an application-side change. Three things must be true on the AWS and
database side first:

- **The cluster must support it.** Aurora Serverless v1 does not support IAM database
  authentication at all. It must be Serverless v2 or provisioned.
- **The database user must exist and use the auth plugin.** On Aurora MySQL 3.x
  (MySQL 8.0):

  ```sql
  CREATE USER '<db-user>'@'%' IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
  ALTER USER '<db-user>'@'%' REQUIRE SSL;
  GRANT ALL PRIVILEGES ON `<database>`.* TO '<db-user>'@'%';
  ```

  `REQUIRE SSL` belongs on `CREATE`/`ALTER USER`, **not** on `GRANT`. AWS's own
  documentation shows the MySQL 5.7 `GRANT ... REQUIRE SSL` form, which is a syntax error on
  Aurora MySQL 3.x.
- **Terraform cannot create that user.** It needs a live database connection, not an AWS API
  call, so it is a bootstrap step outside your IaC apply. See [AWS setup](02-aws-setup.md).

## Where to go next

| Page | Covers |
|---|---|
| [AWS setup](02-aws-setup.md) | Cluster, IAM policy, database user bootstrap, least-privilege Terraform |
| [.NET migration](03-dotnet-migration.md) | MySqlConnector pool fragmentation, required packages, timeouts |
| [Python migration](04-python-migration.md) | PyMySQL, the SQLAlchemy per-connect hook, and Lambda (VPC attachment, why no NAT gateway is needed) |
| [Databricks](05-databricks.md) | Unity Catalog service credentials, serverless egress, driver vs executor |
| [Troubleshooting](06-troubleshooting.md) | Symptom-first index for 1045, 1040, 1290 and connect timeouts |
| [Test results](07-test-results.md) | Every measurement quoted on this page, with how it was produced |
