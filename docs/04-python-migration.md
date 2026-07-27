# Migrating a Python codebase

How to move an existing PyMySQL or SQLAlchemy codebase from a stored password to Aurora MySQL IAM authentication, including the shared connector in this repo, the boto3 client-caching cost, AWS Lambda packaging and networking, and the SQLAlchemy pooling pattern.

## What actually changes

An IAM auth token is a SigV4 presigned URL used **as the password**. Nothing else about your driver code changes: same `pymysql.connect`, same cursors, same SQL. The work is in where the password comes from, when it is regenerated, and how your pooling layer reacts to a password that changes.

| Concern | Before (stored password) | After (IAM token) |
|---|---|---|
| Where the secret lives | env var, Secrets Manager, config file | nowhere; signed locally per connect |
| Lifetime | until someone rotates it | declares 15 min (`X-Amz-Expires=900`), checked only at connect |
| Who may connect | anyone holding the string | IAM principal with `rds-db:connect` on `arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db-user>` |
| TLS | optional | not optional; the DB user is created `REQUIRE SSL` |
| Regeneration trigger | rotation event | every new physical connection |
| Failure signature | MySQL 1045 | MySQL 1045 — identical string for an expired token and for a missing `rds-db:connect` |

### Before

```python
import os

import pymysql

connection = pymysql.connect(
    host=os.environ["DB_HOST"],
    port=int(os.environ.get("DB_PORT", "3306")),
    user=os.environ["DB_USER"],
    password=os.environ["DB_PASSWORD"],
    database=os.environ["DB_NAME"],
)
try:
    with connection.cursor() as cursor:
        cursor.execute("SELECT CURRENT_USER()")
        print(cursor.fetchone()[0])
finally:
    connection.close()
```

### After

```python
import os

import boto3
import pymysql

HOST = os.environ["DB_HOST"]
PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ["DB_IAM_USER"]
DB_NAME = os.environ["DB_NAME"]
SSL_CA_PATH = os.environ["DB_SSL_CA_PATH"]

# Module scope on purpose. Building the client is the expensive part (see below);
# signing a token with an existing client is not.
_RDS = boto3.client("rds", region_name=os.environ["AWS_REGION"])

token = _RDS.generate_db_auth_token(DBHostname=HOST, Port=PORT, DBUsername=DB_USER)

connection = pymysql.connect(
    host=HOST,
    port=PORT,
    user=DB_USER,
    password=token,
    database=DB_NAME,
    ssl_ca=SSL_CA_PATH,  # the DB user is REQUIRE SSL, so TLS is mandatory, not a hardening extra
    connect_timeout=60,
)
try:
    with connection.cursor() as cursor:
        cursor.execute("SELECT CURRENT_USER()")
        print(cursor.fetchone()[0])
finally:
    connection.close()
```

Get the CA bundle once and ship it with your artifact:

```bash
curl -o global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
```

## Token rules that affect how you write the code

Measured against a live Aurora Serverless v2 cluster (`8.0.mysql_aurora.3.08.0`, `min_capacity=0`, `max_capacity=1`):

- **The token is checked only at connect time.** An already-open connection survived token expiry across 22 probes over 21.4 minutes, 7 of them past the TTL, all successful. Do not build machinery to "refresh the token" on a live connection — there is nothing to refresh. Regenerate per *new physical connection*.
- **The declared TTL is 15 minutes; the measured acceptance window was wider.** Last accepted at 19.34 min (1160.4 s), first rejected at 20.35 min (1221.2 s), which brackets 1200 s = 900 + 300 and is consistent with a 5-minute clock-skew tolerance. This is undocumented. Recommendation: treat 15 minutes as the contract and refresh at 10-12 minutes; do not write code that depends on the extra 5.
- **Tokens are not single-use.** One token opened 20 concurrent connections with 20 distinct backend ids. Generating one token per connection is fine, but so is reusing one across a short burst.
- **`generate_db_auth_token` never fails.** It signs locally and succeeds for any principal, including one with no `rds-db:connect`. The *database* rejects the token. Do not treat a successful token generation as an authorization check.
- **An expired token and a missing `rds-db:connect` are indistinguishable**: both produce MySQL 1045 `Access denied for user ... (using password: YES)`. When you see 1045, check the IAM policy ARN and the token age; the error will not tell you which one is wrong.
- **`connect_timeout` needs headroom.** Cold connect after auto-pause from 0 ACU measured 8 seconds, so a 10 s connect timeout — the default both in PyMySQL and in this repo's connector — leaves almost none. Recommendation: 60 s on any cluster with `min_capacity = 0`.

## The shared connector in this repo

`python/iam_mysql_auth/iam_mysql_auth/connector.py` is the whole abstraction — about 60 lines, two public functions, both **keyword-only**.

```python
generate_auth_token(*, host, port, region, db_user, session=None) -> str

get_connection(*, host, port, region, db_user, database, ssl_ca_path,
               connect_timeout=10, session=None) -> pymysql.Connection
```

`get_connection` generates a fresh token and opens exactly one new PyMySQL connection with it. `session` is an optional `boto3.Session`; omit it and the ambient default credential chain is used — a Lambda execution role, an EC2/instance-profile role, a Unity Catalog service credential, or a locally assumed role, with no code change between them.

```python
from iam_mysql_auth import get_connection

connection = get_connection(
    host="<your-cluster-endpoint>",
    port=3306,
    region="<region>",
    db_user="<db-user>",
    database="<database>",
    ssl_ca_path="/var/task/global-bundle.pem",
    connect_timeout=60,  # 8 s measured cold connect from 0 ACU; the 10 s default is tight
)
try:
    with connection.cursor() as cursor:
        cursor.execute("SELECT CURRENT_USER()")
        print(cursor.fetchone()[0])
finally:
    connection.close()
```

The module caches RDS clients: a plain dict keyed by region for the no-session case, a `weakref.WeakKeyDictionary` keyed by session (then by region) when you pass one, both guarded by a `threading.Lock` so concurrent first use does not build two clients. The weak keying means passing a throwaway session does not pin it in memory. Boto3 clients refresh their own credentials, so a cached client stays usable for the life of the process.

Nothing in the connector is runtime-specific — the same call is used by `python/lambda_function/handler.py` and by the Databricks job script.

## Client caching: the one performance trap

Signing is cheap. Constructing the thing that signs is not.

| What you do per token | Measured cost |
|---|---|
| SigV4 signing itself | 0.08 ms |
| New `boto3.Session()` per call (assume-role profile) | 409 ms median |
| Reusing one `Session` | 2.17 ms |
| Cached client (this repo's connector) | 378.9 ms first call, then 0.249 ms |

The 409 ms is not signing overhead — it is credential resolution. When the credential chain resolves an assume-role profile, building the session makes an STS call. Put `boto3.Session()` or `boto3.client("rds", ...)` inside your connection helper and you pay that on every connect.

**Rule: build one boto3 session/client per process and reuse it.** In Lambda that means module scope, so the ~379 ms first-call cost lands once per cold start and warm invocations pay 0.249 ms. If your code already threads a `Session` around for other AWS calls, pass it as `session=` and the connector will cache one RDS client per region against it.

## AWS Lambda

Verified end to end: a deployed Lambda using its own execution role performed `CREATE TABLE` plus 3 `INSERT`, 1 `UPDATE` and 1 `DELETE` (2 rows remaining, total 351).

### Networking

- **The function must be VPC-attached.** A non-VPC Lambda egresses from AWS's shared, non-fixed IP pool, which cannot be allowlisted in a security group. In-VPC, the cluster endpoint resolves to a private address and the DB security group can authorize by security group id.
- **No NAT gateway is required.** Token signing is local — no AWS API call — and Lambda supplies credentials over the link-local metadata endpoint. The function needs no route to the internet just to authenticate.
- **Attach `AWSLambdaVPCAccessExecutionRole`** to the execution role so Lambda can manage the ENIs, in addition to your `rds-db:connect` policy.

### Packaging

`boto3` is already in the Lambda Python runtime. You bundle PyMySQL, your shared package, and the CA bundle. From `python/lambda_function/build.sh`:

```bash
#!/usr/bin/env bash
# Builds lambda.zip: handler + pymysql + the shared iam_mysql_auth package + the RDS CA bundle.
set -euo pipefail
cd "$(dirname "$0")"

rm -rf build lambda.zip
mkdir -p build

# python3 -m pip, since a bare `pip` isn't always on PATH.
# --platform/--only-binary target the Lambda runtime, not the local machine (arm Mac here).
PYBIN="${PYTHON:-python3}"
"$PYBIN" -m pip install -r requirements.txt -t build --no-cache-dir \
  --platform manylinux2014_x86_64 --only-binary=:all: --python-version 3.12 2>/dev/null \
  || "$PYBIN" -m pip install -r requirements.txt -t build --no-cache-dir

cp -r ../iam_mysql_auth/iam_mysql_auth build/
cp handler.py build/

if [ -f "../certs/global-bundle.pem" ]; then
  cp ../certs/global-bundle.pem build/
else
  echo "certs/global-bundle.pem not found -- download it first:" >&2
  echo "  mkdir -p ../certs && curl -o ../certs/global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem" >&2
  exit 1
fi

(cd build && zip -rq ../lambda.zip . -x '*.pyc' -x '__pycache__/*')
echo "Built lambda.zip"
```

`requirements.txt` carries a single dependency — `PyMySQL>=1.1,<2` — precisely because boto3 ships with the runtime.

### Handler shape

```python
import json
import os

from iam_mysql_auth import get_connection

# Module scope: resolved once per execution environment, so the boto3 client build
# cost is paid on the cold start rather than on every invocation.
DB_HOST = os.environ["DB_HOST"]
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_IAM_USER = os.environ["DB_IAM_USER"]
DB_NAME = os.environ["DB_NAME"]
DB_SSL_CA_PATH = os.environ.get(
    "DB_SSL_CA_PATH", os.path.join(os.path.dirname(__file__), "global-bundle.pem")
)
REGION = os.environ["AWS_REGION"]  # set by the Lambda runtime


def handler(event, context):
    connection = get_connection(
        host=DB_HOST,
        port=DB_PORT,
        region=REGION,
        db_user=DB_IAM_USER,
        database=DB_NAME,
        ssl_ca_path=DB_SSL_CA_PATH,
        connect_timeout=60,  # cluster may be resuming from 0 ACU
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT CURRENT_USER()")
            db_user = cursor.fetchone()[0]
        return {"statusCode": 200, "body": json.dumps({"db_user": db_user})}
    finally:
        connection.close()
```

Set the function timeout above the cold-connect cost: 8 s was measured for a resume from 0 ACU, on top of your own query time.

Connecting per invocation is the simple, correct default. Token expiry is *not* a reason to reconnect — an open connection survives it — but the behaviour of a connection held across a Lambda freeze/thaw cycle was not measured here, so treat connection reuse across invocations as your own call, guarded by a liveness check.

## SQLAlchemy

### Plain PyMySQL has no problem to solve

PyMySQL has no connection pooling. The .NET failure mode — pools keyed by connection string, so every token rotation mints a new pool and leaks the old one — **does not apply** to plain PyMySQL code. See [.NET migration](03-dotnet-migration.md) for the details of that trap. Adding SQLAlchemy adds a pool, and with it the same class of hazard, so the pattern below matters.

### The pattern that works

One long-lived `Engine` whose URL contains **no password**, plus a `do_connect` event hook that injects a fresh token on each *physical* connect. The Engine identity never changes, so the pool is never fragmented, and every new server-side connection gets a token minted seconds earlier.

```python
import os

from sqlalchemy import create_engine, event, text

from iam_mysql_auth import generate_auth_token

HOST = os.environ["DB_HOST"]
PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ["DB_IAM_USER"]
DB_NAME = os.environ["DB_NAME"]
SSL_CA_PATH = os.environ["DB_SSL_CA_PATH"]
REGION = os.environ["AWS_REGION"]

# No password in the URL. Build this once per process and never rebuild it -- the
# Engine owns the pool, and a replacement Engine means a replacement pool.
engine = create_engine(
    f"mysql+pymysql://{DB_USER}@{HOST}:{PORT}/{DB_NAME}",
    pool_size=5,
    max_overflow=5,
    pool_pre_ping=True,   # a pooled connection can be dead after a failover
    pool_recycle=1800,
)


@event.listens_for(engine, "do_connect")
def _provide_iam_token(dialect, conn_rec, cargs, cparams):
    # Fires once per PHYSICAL connect, not per pool checkout, which is exactly the
    # granularity at which the token is checked.
    cparams["password"] = generate_auth_token(
        host=HOST, port=PORT, region=REGION, db_user=DB_USER
    )
    cparams["ssl_ca"] = SSL_CA_PATH
    cparams["connect_timeout"] = 60
    return None  # returning None lets SQLAlchemy connect with the modified params


if __name__ == "__main__":
    with engine.connect() as connection:
        print(connection.execute(text("SELECT CURRENT_USER()")).scalar())
```

Measured: 21 physical connects produced 18 distinct tokens, and open server-side sessions stayed flat at `[5, 5, 5, 5]` across the run — no growth, no leak. The 18-versus-21 gap is expected: the token embeds `X-Amz-Date` at one-second resolution, so two connects landing in the same second yield an identical string. Do not write an assertion of the form "N connects produce N distinct tokens".

If you do not want the shared package, swap `generate_auth_token(...)` for a module-scope `boto3.client("rds", region_name=REGION).generate_db_auth_token(...)` — the important part is that the client is built once, not per hook invocation.

### The anti-pattern

```python
# ANTI-PATTERN -- measured leak. Do not do this.
from urllib.parse import quote_plus


def get_engine():
    token = generate_auth_token(host=HOST, port=PORT, region=REGION, db_user=DB_USER)
    # The token is a presigned URL, so it has to be percent-encoded to survive a
    # connection URL at all -- itself a hint that it does not belong there.
    return create_engine(
        f"mysql+pymysql://{DB_USER}:{quote_plus(token)}@{HOST}:{PORT}/{DB_NAME}"
    )
```

Each rotation builds a new `Engine` with its own pool. Dropping the reference does not close the sockets. Measured open server-side sessions across four rotations: `[3, 6, 9, 12]` — linear growth. This was run as the positive control proving the flat `[5, 5, 5, 5]` above is a real result and not a blind measurement.

Recommendation: if some constraint forces you to replace an `Engine`, call `engine.dispose()` on the superseded one before dropping it. That is the SQLAlchemy analogue of `MySqlConnection.ClearPool` in .NET, but it was not separately measured here.

### Pool sizing and failover

- **Connection ceiling.** `@@max_connections` was 90 at `max_capacity = 1` ACU. Exactly 90 held; connection 91 failed with 1040 `Too many connections` — not 1045, so IAM auth is not the scaling bottleneck. Size `pool_size + max_overflow` across *all* processes under that ceiling. Connect latency stayed flat (median ~1.5 s) from 10 to 90 concurrent connections. Behaviour above 1 ACU was not measured.
- **Failover needs no IAM-specific handling.** Measured: writer promoted in 36.3 s, the held connection died at 24.7 s, and a new IAM connection was writable 1.2 s after promotion. `pool_pre_ping=True` plus your normal retry logic is sufficient. Repeated or concurrent failovers, and failover under active write load, were not tested.
- **Reader endpoints.** The IAM policy is cluster-scoped, not endpoint-scoped: one token authenticated against both the writer and the reader endpoint. A second `Engine` pointed at the reader needs no second policy — but the reader rejects writes with errno 1290 (`--read-only`).

## Not covered on this page

Databricks specifics — Unity Catalog service credentials, serverless egress CIDR allowlisting, the driver-only nature of `dbutils.credentials`, and the executor pattern that ships frozen temporary AWS credentials so each executor signs its own DB token — are on [the Databricks page](05-databricks.md). Spark's built-in `spark.read.jdbc` datasource was **not tested** with IAM tokens; the known hazard is that the token is a static string in the JDBC options, serialized to executors and unable to refresh, so a long job whose executors connect late would fail with 1045. The documented remedy is the `org.apache.spark.sql.jdbc.JdbcConnectionProvider` SPI (Spark 3.1+), which mints credentials per connection — untested guidance, not a measured result.

## Migration checklist

- [ ] Cluster is Aurora Serverless **v2** or provisioned. Serverless v1 does not support IAM database authentication at all.
- [ ] IAM auth is enabled on the cluster.
- [ ] DB user exists with the IAM plugin, and `REQUIRE SSL` is on the user rather than on the `GRANT`:

  ```sql
  CREATE USER '<db-user>'@'%' IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
  ALTER USER '<db-user>'@'%' REQUIRE SSL;
  GRANT ALL PRIVILEGES ON `<database>`.* TO '<db-user>'@'%';
  ```

  The MySQL 5.7 form `GRANT ... REQUIRE SSL` shown in AWS's own docs is a syntax error on Aurora MySQL 3.x. Terraform cannot create this user — it needs a live DB connection, not an AWS API call.
- [ ] Application role has `rds-db:connect` on `arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db-user>`, using the cluster **resource** id (`cluster-XXXX`), not the cluster name.
- [ ] RDS CA bundle downloaded and shipped with the artifact; `ssl_ca` set on every connect.
- [ ] `DB_PASSWORD` (and any Secrets Manager lookup for it) removed from env vars, config, CI, and local `.env` files.
- [ ] Exactly one boto3 session/client per process, at module scope. No `boto3.Session()` inside a connection helper.
- [ ] Token generated per new physical connection — not per query, and never swapped onto an open connection.
- [ ] `connect_timeout` raised to ~60 s if the cluster can scale to 0 ACU.
- [ ] Lambda: VPC-attached, `AWSLambdaVPCAccessExecutionRole` on the execution role, function timeout above the cold-connect cost.
- [ ] SQLAlchemy: one `Engine` per process, no password in the URL, `do_connect` hook, `pool_pre_ping=True`.
- [ ] No code path creates a second `Engine` per rotation without `dispose()`.
- [ ] Pool sizes across all processes total less than `@@max_connections` for your ACU ceiling.
- [ ] Error handling treats 1045 as ambiguous — expired token *or* missing `rds-db:connect` — and logs the token age and the principal ARN so the two can be told apart.
