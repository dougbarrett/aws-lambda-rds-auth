# Databricks side of the PoC

Separate Terraform root (separate state) from `../`, so the AWS infra can be applied
and torn down independently of the Databricks pieces. This root reads `../terraform.tfstate`
for the cluster endpoint and IAM ARNs, so **apply `../` first**.

What it creates:

- An `iam:PassRole` policy attached to your workspace's cross-account role (required, and
  the most commonly missed step — without it, clusters fail to start with the instance profile).
- The instance profile registered in the workspace.
- The job script + the shared `iam_mysql_auth` package + the RDS CA bundle uploaded as
  workspace files.
- A single-node job that runs the same connectivity check as the Lambda.

## Manual prerequisites

These can't be automated from here — do them first:

1. **Databricks account + workspace.** Sign up at databricks.com (AWS, 14-day trial is
   fine). Create a workspace via the Account Console using the **Quickstart / Databricks-managed
   VPC** option. The trial waives Databricks' software fee, but the EC2/NAT it launches
   still bills to your AWS account.
2. **A personal access token**: workspace UI → Settings → Developer → Access tokens →
   Generate. Then:
   ```bash
   export DATABRICKS_HOST=https://<your-workspace>.cloud.databricks.com
   export DATABRICKS_TOKEN=dapi...
   ```
   (The provider reads these from the environment; deliberately not tfvars, so the token
   stays out of files and out of provider config in state.)
3. **The RDS CA bundle** must exist locally for upload:
   ```bash
   mkdir -p ../../python/certs
   curl -o ../../python/certs/global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
   ```
4. **Find the cross-account role name** created during workspace setup:
   ```bash
   AWS_PROFILE=iam-auth-poc aws iam list-roles \
     --query "Roles[?contains(RoleName, 'databricks')].RoleName" --output table
   ```

## The networking gotcha (read this — it will bite otherwise)

Databricks classic compute runs **in your own AWS account**, in a Databricks-managed VPC
that egresses through its own NAT gateway. The Aurora security group only allows the CIDRs
in `allowed_cidr_blocks`, which currently has your laptop's IP — **not** that NAT gateway.
The job will hang and time out connecting until you add it.

After the workspace exists, find the NAT's public IP and add it:

```bash
AWS_PROFILE=iam-auth-poc aws ec2 describe-nat-gateways \
  --query 'NatGateways[].NatGatewayAddresses[].PublicIp' --output table
```

Then append it as `<ip>/32` to `allowed_cidr_blocks` in `../terraform.tfvars` and re-apply
`../`. (For a real deployment you'd put the workspace in a customer-managed VPC and peer or
co-locate it with the database instead of allowlisting a NAT IP.)

## Apply

```bash
export AWS_PROFILE=iam-auth-poc
terraform init
terraform apply -var="databricks_cross_account_role_name=<role name from step 4>"
```

Then run it:

```bash
terraform output -raw run_job_command   # or just trigger it from the job UI
```

Expect in the run output: `Connected via IAM auth. server_time=... db_user=iam_demo_user`

## Things that may need adjusting for your workspace

I couldn't apply this against a live workspace (none exists yet), so these are the spots
most likely to need a tweak:

- **Serverless vs classic compute.** Instance profiles only apply to *classic* compute.
  This config pins a classic `new_cluster` explicitly, which is what you want — but if
  your workspace is configured serverless-only, this approach doesn't apply and you'd
  use a UC service credential instead.
- **`skip_instance_profile_validation`.** Databricks validates the instance profile on
  registration; if the `iam:PassRole` grant hasn't propagated yet you may see a spurious
  failure. Re-apply first; only set this variable true if it persists.
- **Node type.** `data.databricks_node_type` picks the smallest with local disk. If your
  account has instance-type restrictions, set `node_type_id` explicitly.
