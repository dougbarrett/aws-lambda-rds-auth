# Python IAM auth demos (Lambda + Databricks)

`iam_mysql_auth/` is the shared package: `generate_auth_token()` and
`get_connection()`. Both `lambda_function/handler.py` and
`databricks_job/run_iam_auth_check.py` import it directly and call the exact
same `get_connection(...)` — this is the literal shared-logic piece across
those two runtimes. Only the entry point (Lambda event handler vs. argparse
CLI) and the parameter source (env vars vs. CLI args) differ.

## Layout

```
iam_mysql_auth/         shared package (pip-installable)
lambda_function/        handler.py + requirements.txt + build.sh -> lambda.zip
databricks_job/         run_iam_auth_check.py + setup notes
```

## Prerequisites (both)

- The DB user must exist and be IAM-mapped -- run `terraform output -raw bootstrap_sql`
  from `../terraform` once, if you haven't already.
- Download the RDS CA bundle: `curl -o certs/global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem`
  (from the `python/` directory, so `lambda_function/build.sh` can find it).

## Lambda

```bash
cd lambda_function
./build.sh   # produces lambda.zip
```

Deploy `lambda.zip` to a function using the `lambda_role_arn` Terraform output
as its execution role, with these environment variables:

```
DB_HOST=<cluster_endpoint output>
DB_IAM_USER=iam_demo_user
DB_NAME=demo
```

(`AWS_REGION` is set automatically by the Lambda runtime; `DB_SSL_CA_PATH`
defaults to the bundled `global-bundle.pem` next to the handler.) The function
does not need to be placed in a VPC since the cluster is publicly accessible
for this PoC -- see `../terraform/README.md` for that tradeoff.

Invoke it and expect a 200 with `server_time` and `db_user` in the body.

## Databricks job

See `databricks_job/README.md` -- it covers registering the instance profile
in the workspace, getting the CA bundle and `iam_mysql_auth` onto the cluster,
and the job task configuration.

## Why this proves "same logic"

Both entry points call `iam_mysql_auth.get_connection(host=..., port=...,
region=..., db_user=..., database=..., ssl_ca_path=...)` -- same function,
same arguments, same underlying `boto3` `generate_db_auth_token` call and
`pymysql` connection. Credentials are the only thing that differs, and even
that's automatic in both cases: a Lambda execution role vs. a Databricks
cluster instance profile, both surfaced through the same default AWS
credential chain with no code change.
