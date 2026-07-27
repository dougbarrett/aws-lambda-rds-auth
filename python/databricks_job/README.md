# Databricks job

`run_iam_auth_check.py` calls the same `iam_mysql_auth.get_connection(...)` the Lambda
handler does. Only the entry point differs (argparse vs. Lambda event) and where
credentials come from (cluster instance profile vs. execution role) — both resolve
through the same default AWS credential chain, with no code change.

## Deploying it

Use the Terraform in **`../../terraform/databricks/`** — it uploads this script plus the
`iam_mysql_auth` package as sibling workspace files, registers the instance profile,
attaches the required `iam:PassRole` grant, and creates the job. See that directory's
README for the manual prerequisites (Databricks account, PAT, CA bundle) and the NAT-IP
allowlisting gotcha.

No wheel build or DBFS upload is needed: Python puts the script's own directory on
`sys.path`, so the sibling `iam_mysql_auth/` package imports directly. `pymysql` is
installed as a PyPI cluster library; `boto3` ships with the Databricks Runtime.

## Running it manually

If you'd rather test outside a job (e.g. from a notebook on a cluster with the instance
profile attached), the script is a plain CLI:

```bash
python run_iam_auth_check.py \
  --db-host <cluster_endpoint output> \
  --region us-east-1 \
  --db-user iam_demo_user \
  --db-name demo \
  --ssl-ca-path /Workspace/Shared/iam-auth-poc/global-bundle.pem
```
