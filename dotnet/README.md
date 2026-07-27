# .NET Core IAM auth demo

Console app doing the same two steps as the Python examples: generate a
15-minute IAM auth token (`Amazon.RDS.Util.RDSAuthTokenGenerator`), then open a
TLS connection with it as the password (`MySqlConnector`, `SslMode=VerifyFull`).

Verified working against the live Aurora cluster.

## Prerequisites

- .NET SDK. The project targets LTS `net8.0` but sets `RollForward=LatestMajor`, so it also
  runs on a machine that only has a newer runtime installed (e.g. .NET 10).
- The RDS CA bundle at `../python/certs/global-bundle.pem`
  (`curl -o ../python/certs/global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem`)
- A profile whose identity holds `rds-db:connect` — the `iam-auth-poc-client` profile
  (assumes `local_client_role_arn`). The Terraform profile will **not** work; it has no
  `rds-db:connect` by design.

## Packages

`AWSSDK.RDS` and `MySqlConnector` do the work. `AWSSDK.SecurityToken` is also required —
the SDK loads it **by reflection** when the credential chain resolves an assume-role
profile, so omitting it builds fine and then throws at runtime.

## Run

```bash
export AWS_PROFILE=iam-auth-poc-client
export AWS_REGION=us-east-2
export DB_HOST=$(cd ../terraform && terraform output -raw cluster_endpoint)
export DB_IAM_USER=iam_demo_user
export DB_NAME=demo
export DB_SSL_CA_PATH=../python/certs/global-bundle.pem

dotnet run --project IamAuthMysqlDemo
```

Expect: `Connected via IAM auth. server_time=... db_user=iam_demo_user`

Same env var names as the Lambda/Databricks examples on purpose — same
contract, same steps, just ported to the .NET SDK instead of boto3/PyMySQL.

## Connection pooling with IAM tokens — read before using pooling

`MySqlConnector` keys connection pools by **connection string**, and the IAM token is the
password inside it. Every token rotation therefore creates a **new pool**, and the old
pool keeps its physical connections open. Measured in `../dotnet/PoolingTest`:

- 5 token rotations produced 5 separate pools and 5 server-side connections
- those connections were **still open after 210 s idle** — `ConnectionIdleTimeout` is
  enforced lazily, only when that pool is asked for a connection, so an orphaned pool is
  never cleaned up
- `MySqlConnection.ClearPool(old)` on the superseded string prevents the accumulation

**Do:** cache the token and reuse one connection string for its lifetime; call
`ClearPool` on the old string when you rotate; set `ConnectionTimeout` (the 15 s default
is too short for a cluster resuming from 0 ACU — measured 8 s cold start, but it varies).

**Don't:** generate a token per `OpenAsync()`. That gives every connection its own leaked
pool and defeats pooling entirely.

Run the test:

```bash
export AWS_PROFILE=iam-auth-poc-client AWS_REGION=us-east-2
export DB_HOST=$(cd ../terraform && terraform output -raw cluster_endpoint)
export DB_IAM_USER=iam_demo_user DB_NAME=demo
export DB_SSL_CA_PATH=../python/certs/global-bundle.pem
dotnet run --project PoolingTest          # SKIP_IDLE_TEST=1 to skip the 210 s wait
```
