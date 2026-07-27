# RDS Aurora IAM Auth PoC — infra

Provisions the AWS side needed to test 15-minute IAM database-auth tokens against
Aurora MySQL from .NET Core, a Python Lambda, and a Databricks job, using the same
underlying logic (SigV4 `rds-db:connect` token → TLS connection) in each.

This pass is infra only. It does **not** create the Lambda function, the .NET app,
the Databricks job code, or a Databricks workspace — see "Next steps" below.

## What this creates

- A minimal VPC (2 public subnets, IGW) — no NAT gateway, kept out to save cost.
- Aurora MySQL (Serverless v2) with `iam_database_authentication_enabled = true`
  and `min_capacity = 0`, so it scales down to 0 ACU and stops billing compute
  when nothing is connected.
- One IAM policy (`rds-db:connect`, scoped to one DB user on this cluster) attached
  to three separate roles — one per runtime you're testing:
  - `lambda_role_arn` — Lambda execution role
  - `databricks_instance_profile_arn` / `databricks_instance_role_arn` — EC2 instance
    profile for a Databricks cluster
  - `local_client_role_arn` — assumable locally for the .NET Core test

## Why Aurora Serverless v2, not v1

v1 does not support IAM database authentication at all, and AWS force-migrated
remaining v1 clusters after March 2025 — it's not usable for this PoC regardless
of budget. v2 added scale-to-zero (min 0 ACU) in Nov 2024, which gets you the same
"free when idle" property with full IAM auth support.

## Cost notes

- At 0 ACU (idle) there's no compute charge — only storage (a few cents/month at
  PoC data sizes) and the Secrets Manager secret for the master password.
- While you're actively demoing, cost is ACU-hours at the on-demand rate for your
  region; `max_acu = 1` keeps a hard ceiling on that.
- No NAT gateway, no always-on EC2/Fargate — the .NET client runs on your laptop,
  Lambda runs its normal pay-per-invocation, and a Databricks cluster only costs
  while it's up (set a short auto-termination on it).
- Run `terraform destroy` when you're done demoing for the day if you want to
  reclaim even the storage/secrets cost.

## Networking tradeoff (read before using this beyond a demo)

The cluster is `publicly_accessible = true`, gated by a security-group CIDR
allowlist plus IAM-token auth and `REQUIRE SSL`. That's intentional simplification
for a PoC — no NAT gateway, no Databricks VPC injection, no PrivateLink. For
anything beyond a demo, move to private subnets + NAT (or VPC endpoints) and put
Lambda and the Databricks cluster in the same VPC as the cluster instead of relying
on public access + IP allowlisting.

## Setup

```bash
cp terraform.tfvars.example terraform.tfvars
# edit allowed_cidr_blocks to your current public IP: curl ifconfig.me

terraform init
terraform apply
```

After `apply`, run the bootstrap SQL once (Terraform can't create MySQL users —
that needs a live DB connection, not an AWS API call):

```bash
terraform output -raw bootstrap_sql
# copy the output, then, using the master_user_secret_arn output to get credentials:
aws secretsmanager get-secret-value --secret-id "$(terraform output -raw master_user_secret_arn)" --query SecretString --output text
# use that username/password to run the bootstrap SQL once against cluster_endpoint
```

Then sanity-check the token flow before wiring up any client code:

```bash
terraform output -raw test_connection_command
# paste/run it — this generates a 15-minute IAM token and connects with it directly
```

## Next steps (not in this pass)

1. Python package for token generation + connection, shared verbatim between the
   Lambda and a Databricks Python/PySpark job.
2. .NET Core equivalent using `AWSSDK.RDS`'s `RDSAuthTokenGenerator` — same
   input/output shape as the Python side, ported rather than shared.
3. Databricks workspace itself is assumed to already exist (or you'll set one up
   separately) — this pass only creates the instance-profile IAM role. Before
   attaching it to a cluster: register `databricks_instance_profile_arn` under
   Admin Console > Instance Profiles, and grant the workspace's cross-account IAM
   role `iam:PassRole` on `databricks_instance_role_arn`.
