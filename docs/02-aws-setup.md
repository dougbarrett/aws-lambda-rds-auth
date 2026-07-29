# AWS setup: cluster, database user, IAM

Everything that has to exist on the AWS side before a single line of application code
changes: an Aurora cluster that supports IAM auth, a database user mapped to the IAM
plugin, and an `rds-db:connect` policy attached to the roles your workloads run as.

The three pieces are independent and fail differently. Get them in this order:

| Order | Piece | Created by | Failure symptom if wrong |
|---|---|---|---|
| 1 | Cluster with `iam_database_authentication_enabled` | Terraform | MySQL 1045 `Access denied` |
| 2 | DB user with `AWSAuthenticationPlugin` | SQL over a live connection | MySQL 1045 `Access denied` |
| 3 | `rds-db:connect` on the consumer role | Terraform | MySQL 1045 `Access denied` |

All three surface as the same error. **Measured:** an expired token and a missing
`rds-db:connect` return byte-identical 1045 messages, so the database gives you nothing to
distinguish those two cases with; the remaining causes were not separately measured but
present the same way. See
[Errors and what they actually mean](#errors-and-what-they-actually-mean).

## Aurora requirements

### Serverless v1 is disqualified

Aurora Serverless **v1 does not support IAM database authentication at all**. There is no
parameter to turn on. You need Serverless v2 or provisioned instances.

In Terraform this is a trap, because v2 is *not* `engine_mode = "serverless"`:

| Want | `engine_mode` | Extra |
|---|---|---|
| Serverless v1 (no IAM auth) | `"serverless"` | `scaling_configuration` block |
| Serverless v2 (IAM auth works) | `"provisioned"` | `serverlessv2_scaling_configuration` block, instance class `db.serverless` |
| Provisioned (IAM auth works) | `"provisioned"` | a real instance class |

Verified against `8.0.mysql_aurora.3.08.0` (MySQL 8.0.39). Aurora MySQL 3.x is MySQL 8.0,
which matters for the user-creation syntax below.

### Scale-to-zero and client connect timeouts

`min_capacity = 0` stops compute billing when the cluster is idle. The cost is a cold
start on the next connect.

**Measured:** a cold connect after auto-pause from 0 ACU took **8 seconds**.

That number is larger than some client defaults, which is a real failure mode rather than
a theoretical one:

**Measured:** MySqlConnector's default `ConnectionTimeout` of 15s was too short for a
cluster resuming from 0 ACU and caused a test failure in this repo.

Recommendation: set connect timeouts to 60s on every client that talks to a scale-to-zero
cluster, and keep command timeouts separate from connect timeouts so a slow resume does
not look like a slow query. Per-language settings are in
[.NET migration](03-dotnet-migration.md) and [Python migration](04-python-migration.md).

If you cannot tolerate a cold start, set `min_capacity` to `0.5` or higher instead. The
IAM auth path is identical either way.

### Capacity and connection limits

**Measured at `max_capacity = 1`:**

| Property | Value |
|---|---|
| `@@max_connections` | 90 |
| Connections held simultaneously | 90 (exactly) |
| Connection 91 | failed with **1040 `Too many connections`** |
| Connect latency, 10 to 90 concurrent | flat, median ~1.5s |

The 1040 matters: it is *not* 1045, which means IAM authentication is not the scaling
bottleneck. If you are hitting a connection ceiling, that is Aurora capacity, not token
signing. Behaviour above 1 ACU was not measured.

### Failover

**Measured:** the writer was promoted in 36.3s; a connection held across the event died at
24.7s; a **new** IAM-authenticated connection was writable 1.2s after promotion.

IAM auth needs no special failover handling — reconnect logic you already have is
sufficient, because a fresh token is generated on the reconnect anyway. Repeated
failovers, concurrent failovers, and failover under active write load were not tested.

The reader endpoint rejects writes with errno **1290** (`--read-only`), which is ordinary
Aurora behaviour and unrelated to IAM.

### Terraform: the cluster

Self-contained, minus the VPC and security group, which are yours.

```hcl
variable "region" {
  type    = string
  default = "<region>"
}

variable "subnet_ids" {
  description = "Two or more subnets in different AZs"
  type        = list(string)
}

variable "db_security_group_ids" {
  type = list(string)
}

locals {
  name_prefix = "<your-prefix>"
  database_name = "<your-db>"

  # This MySQL username appears in three places that must agree: the CREATE USER
  # statement, the rds-db:connect resource ARN, and the client's DB_IAM_USER.
  db_iam_username = "<db_user>"
}

data "aws_caller_identity" "current" {}

resource "aws_db_subnet_group" "this" {
  name       = "${local.name_prefix}-subnet-group"
  subnet_ids = var.subnet_ids
}

resource "aws_rds_cluster" "this" {
  cluster_identifier = "${local.name_prefix}-aurora-mysql"
  engine             = "aurora-mysql"

  # Serverless v2 is "provisioned" plus the serverlessv2_scaling_configuration block.
  # engine_mode = "serverless" would select v1, which cannot do IAM auth at all.
  engine_mode    = "provisioned"
  engine_version = "8.0.mysql_aurora.3.08.0"
  database_name  = local.database_name

  master_username = "<master_user>"

  # The master password is generated and stored in Secrets Manager. It is used only to
  # bootstrap the IAM-mapped user below; no application ever reads it.
  manage_master_user_password = true

  iam_database_authentication_enabled = true

  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = var.db_security_group_ids

  storage_encrypted = true

  serverlessv2_scaling_configuration {
    min_capacity = 0 # scales to 0 ACU when idle; costs an 8s cold connect
    max_capacity = 1
  }
}

resource "aws_rds_cluster_instance" "writer" {
  cluster_identifier = aws_rds_cluster.this.id
  identifier         = "${local.name_prefix}-aurora-mysql-1"
  instance_class     = "db.serverless"
  engine             = aws_rds_cluster.this.engine
  engine_version     = aws_rds_cluster.this.engine_version
}

# cluster_resource_id is the value the IAM policy needs. Exporting it here avoids the
# manual describe-db-clusters lookup and keeps the policy correct if the cluster is
# ever recreated.
output "cluster_resource_id" {
  value = aws_rds_cluster.this.cluster_resource_id
}
```

Confirm the flag took effect:

```bash
aws rds describe-db-clusters \
  --db-cluster-identifier <your-cluster-identifier> \
  --region <region> \
  --query 'DBClusters[0].IAMDatabaseAuthenticationEnabled'
```

Toggling `iam_database_authentication_enabled` on an existing cluster is a cluster
modification, not a rebuild. Existing password-authenticated users keep working; IAM auth
is additive.

## The IAM-mapped database user

### Terraform cannot create this

Creating a MySQL user requires a live database connection, not an AWS API call. There is
no AWS API for "make me a database user", so no Terraform AWS provider resource exists for
it. Your options are a one-time bootstrap script (what this repo does — see
`scripts/bootstrap_db.sh`), or a MySQL provider in a separate Terraform workspace that has
network reachability to the cluster.

Treat it as a bootstrap step that runs once per cluster, after `terraform apply`.

### The REQUIRE SSL trap

This is the single most likely thing to break your first attempt.

`REQUIRE SSL` is an **account option**. In MySQL 8.0 — which is what Aurora MySQL 3.x is —
account options were removed from `GRANT` and belong on `CREATE USER` / `ALTER USER`. AWS's
own documentation still shows the MySQL 5.7 form.

```sql
-- WRONG on Aurora MySQL 3.x. This is the form in AWS's docs and it is a syntax error.
GRANT USAGE ON *.* TO 'app_user'@'%' REQUIRE SSL;
```

```sql
-- RIGHT
ALTER USER 'app_user'@'%' REQUIRE SSL;
```

If you get a syntax error near `REQUIRE` while following an AWS tutorial, this is why.

### The statements

```sql
-- 'RDS' is a literal magic string for the plugin, not a password. The account has no
-- password and cannot be used without a valid IAM token.
CREATE USER '<db_user>'@'%' IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';

-- Account option, so it goes here and not on GRANT. Without it the account would accept
-- a plaintext connection, and the token is sent as a cleartext password.
ALTER USER '<db_user>'@'%' REQUIRE SSL;

GRANT ALL PRIVILEGES ON `<your-db>`.* TO '<db_user>'@'%';
FLUSH PRIVILEGES;
```

Narrow `GRANT ALL PRIVILEGES` to what the workload actually needs. IAM controls *whether*
a principal may connect as this user; it has no say in what that user may do once
connected. Two workloads needing different privileges need two database users and two
policy ARNs.

### Bootstrap script

Complete and copy-pasteable. It authenticates as the master user (from Secrets Manager),
creates the IAM user, then proves the token path works.

```bash
#!/usr/bin/env bash
set -euo pipefail

HOST="<your-cluster-endpoint>"
REGION="<region>"
DB_NAME="<your-db>"
IAM_USER="<db_user>"
SECRET_ID="<master-user-secret-arn>"   # terraform: aws_rds_cluster.this.master_user_secret[0].secret_arn
CA_BUNDLE="./global-bundle.pem"

curl -sS -o "$CA_BUNDLE" https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem

SECRET_JSON=$(aws secretsmanager get-secret-value --secret-id "$SECRET_ID" \
  --region "$REGION" --query SecretString --output text)
MASTER_USER=$(echo "$SECRET_JSON" | jq -r .username)

# Exported rather than passed on the command line: argv is visible to other processes.
export MYSQL_PWD=$(echo "$SECRET_JSON" | jq -r .password)

mysql -h "$HOST" -P 3306 -u "$MASTER_USER" \
  --ssl-ca="$CA_BUNDLE" --ssl-mode=VERIFY_CA <<SQL
CREATE USER IF NOT EXISTS '${IAM_USER}'@'%' IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
ALTER USER '${IAM_USER}'@'%' REQUIRE SSL;
GRANT ALL PRIVILEGES ON \`${DB_NAME}\`.* TO '${IAM_USER}'@'%';
FLUSH PRIVILEGES;
SQL
unset MYSQL_PWD

# Verify with a token. Sign as a principal that holds rds-db:connect -- generating the
# token succeeds for any principal, so this only proves anything at connect time.
export MYSQL_PWD=$(aws rds generate-db-auth-token \
  --hostname "$HOST" --port 3306 --username "$IAM_USER" --region "$REGION")

# --enable-cleartext-plugin is required: the token is transmitted as a cleartext
# password, which is only safe because --ssl-mode above verifies the server certificate.
mysql -h "$HOST" -P 3306 -u "$IAM_USER" \
  --ssl-ca="$CA_BUNDLE" --ssl-mode=VERIFY_CA --enable-cleartext-plugin \
  -e "SELECT NOW() AS server_time, CURRENT_USER() AS db_user;"
unset MYSQL_PWD
```

## TLS and the CA bundle

`REQUIRE SSL` means an unencrypted connection is rejected outright. Beyond that, the token
travels as a cleartext password, so an unverified TLS connection is not good enough —
verify the server certificate or the token is exposed to anything that can intercept the
connection.

Download the RDS trust store once and ship it with your application:

```bash
curl -o global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
```

The global bundle covers all regions, so one file works everywhere. Recommended client
settings:

| Client | Setting |
|---|---|
| .NET / MySqlConnector | `SslMode=VerifyFull;SslCa=<path>/global-bundle.pem` |
| PyMySQL / SQLAlchemy | `ssl_ca="<path>/global-bundle.pem"` |
| `mysql` CLI | `--ssl-ca=<path>/global-bundle.pem --ssl-mode=VERIFY_CA --enable-cleartext-plugin` |

## The rds-db:connect policy

### Resource ARN shape

```
arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db_user>
```

Two things people get wrong:

- `<cluster-resource-id>` is the cluster **resource** id (`cluster-XXXXXXXX...`), **not**
  the cluster identifier you chose. Using the friendly name produces a policy that parses
  fine, attaches fine, and denies everything.
- `<db_user>` is the MySQL username, and it must match the `CREATE USER` statement exactly.

**Measured:** the policy is **cluster-scoped, not endpoint-scoped**. One token
authenticated successfully against both the writer endpoint and the reader endpoint. You
do not need — and cannot write — a separate policy per endpoint.

### Finding the cluster resource id

From Terraform (preferred — it survives a cluster replacement):

```hcl
aws_rds_cluster.this.cluster_resource_id
```

From the CLI:

```bash
aws rds describe-db-clusters \
  --db-cluster-identifier <your-cluster-identifier> \
  --region <region> \
  --query 'DBClusters[0].DbClusterResourceId' \
  --output text
```

### The policy

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ConnectAsIamMappedDbUser",
      "Effect": "Allow",
      "Action": "rds-db:connect",
      "Resource": "arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db_user>"
    }
  ]
}
```

That is the whole permission. `rds-db:connect` has no condition keys you need here, and
nothing else in the `rds-db` namespace is required.

Recommendation: keep one policy per database user rather than a `dbuser:<id>/*` wildcard.
The wildcard makes every consumer role able to connect as every database user, which
discards the main reason to have separate database users in the first place.

### Attaching it to consumer roles

Every workload attaches the same policy. That sameness is the point — the authentication
logic is identical across runtimes because the resource ARN, the token, and the database
user are identical.

```hcl
data "aws_iam_policy_document" "rds_connect" {
  statement {
    effect  = "Allow"
    actions = ["rds-db:connect"]
    resources = [
      "arn:aws:rds-db:${var.region}:${data.aws_caller_identity.current.account_id}:dbuser:${aws_rds_cluster.this.cluster_resource_id}/${local.db_iam_username}",
    ]
  }
}

resource "aws_iam_policy" "rds_connect" {
  name   = "${local.name_prefix}-rds-iam-connect"
  policy = data.aws_iam_policy_document.rds_connect.json
}

# --- Lambda ---
resource "aws_iam_role_policy_attachment" "lambda_rds_connect" {
  role       = aws_iam_role.lambda.name
  policy_arn = aws_iam_policy.rds_connect.arn
}

# A Lambda that reaches the cluster must be VPC-attached, which requires ENI management.
resource "aws_iam_role_policy_attachment" "lambda_vpc_access" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

# --- Databricks (serverless service credential, or classic instance profile) ---
resource "aws_iam_role_policy_attachment" "databricks_rds_connect" {
  role       = aws_iam_role.databricks.name
  policy_arn = aws_iam_policy.rds_connect.arn
}

# --- Local development: a role your engineers assume through the credential chain ---
resource "aws_iam_role_policy_attachment" "local_client_rds_connect" {
  role       = aws_iam_role.local_client.name
  policy_arn = aws_iam_policy.rds_connect.arn
}
```

The Databricks role above was exercised end to end only on **serverless** compute, through
a Unity Catalog service credential. The classic-compute path (instance profile) is built
and verified on the AWS side — role trust, `rds-db:connect`, instance profile association,
`iam:PassRole` — but it was **never exercised**, because the workspace used here is
Databricks Free Edition, which is serverless-only. See [Databricks](05-databricks.md).

Do not attach this policy to the Terraform principal. Its absence there is a useful
positive control: the Terraform user can still *generate* a token (signing is local and
always succeeds), and the database rejects it. That is a one-command proof that the
database is really enforcing IAM authorization rather than accepting anything
token-shaped.

## Errors and what they actually mean

**Measured:** an expired token and a missing `rds-db:connect` produce the **identical**
error: MySQL 1045 `Access denied for user '<user>'@'<host>' (using password: YES)`.

**Measured:** `generate_db_auth_token` never fails. It signs locally with no AWS API call
and returns a well-formed token for any principal, including one with no RDS permissions
whatsoever. A successful token generation tells you nothing about authorization.

| Symptom | Likely cause |
|---|---|
| 1045 `Access denied` | Any of: cluster flag off, DB user missing or not using `AWSAuthenticationPlugin`, wrong cluster resource id in the ARN, `rds-db:connect` missing, token older than its TTL, DB username mismatch between `CREATE USER` and the policy ARN |
| 1040 `Too many connections` | Aurora capacity ceiling, not auth. 90 at 1 ACU (measured) |
| 1290 `--read-only` | Writing through the reader endpoint |
| Connect **timeout**, no error code | Network: security group, subnet routing, or a non-VPC Lambda. Never an auth problem |
| TLS/certificate error | Missing or stale CA bundle, or `REQUIRE SSL` with an unencrypted client |

The timeout row is worth internalising. Authentication failures are fast and loud;
reachability failures hang. If you are timing out, stop debugging IAM.

## Least-privilege Terraform policy

Building a tight policy for the Terraform principal took **10 iterations** here. Do not
run Terraform as the account root user.

The finished policy is in
[`terraform/policies/terraform-principal-least-privilege.json`](../terraform/policies/terraform-principal-least-privilege.json)
— zero wildcard actions, resource-scoped wherever the service allows it. Replace
`<ACCOUNT_ID>` and `<PREFIX>` and it is ready to attach.

These are the permissions that were missed, in the order they broke the apply:

| Permission | Why it is needed | Why it is missed |
|---|---|---|
| `iam:PassRole` | Creating an instance profile passes the role to it | Nothing in the config mentions passing a role |
| `ec2:DescribeVpcAttribute` | Provider reads VPC attributes during planning | Not obviously implied by any resource you wrote |
| Individual `rds:Describe*` / `ec2:Describe*` calls | Refresh and plan on every resource | The provider reads far more than your config mentions. Enumerate them — see [Do not wildcard read-only actions](#do-not-wildcard-read-only-actions) |
| KMS grant permissions | `storage_encrypted = true` | In a fresh region the `alias/aws/rds` alias can have a **null target key** until first use, so the failure looks like a broken alias rather than a missing permission |
| `secretsmanager:CreateSecret` | `manage_master_user_password = true` | The secret is created by RDS on your behalf; scope it to `secret:rds!*` |
| `sts:AssumeRole` | Role-chaining and validating assumable roles | |
| `iam:UpdateAssumeRolePolicy` | Managing trust policies (Databricks Unity Catalog needs a specific one) | |
| `rds:FailoverDBCluster` | Only if you exercise failover from Terraform or scripts | |

Deliberately **not** granted: `rds-db:connect`. It belongs on application roles only.

### Do not wildcard read-only actions

Reaching for `ec2:Describe*` or `s3:Get*` to stop the iteration cycle is tempting and
wrong. "Read-only" is not the same as "harmless", and two of these are actively dangerous:

| Wildcard | What it actually grants |
|---|---|
| `s3:Get*` on `Resource: "*"` | Read **every object in every bucket in the account** — a data-exfiltration path, not a convenience |
| `iam:Get*` / `iam:List*` on `"*"` | Full reconnaissance of your identity configuration: roles, policies, trust relationships, attached permissions |
| `ec2:Describe*` | Broad infrastructure inventory, including snapshots and images |
| `kms:ReEncrypt*`, `kms:GenerateDataKey*` | Expands beyond the two or three operations actually required |

Enumerate the actions instead. The policy in this project uses **zero wildcard actions**,
and scopes resources wherever the service supports it:

| Statement | Resource scope |
|---|---|
| S3 | `arn:aws:s3:::<prefix>-*` and `/*` — project buckets only, never `*` |
| IAM role/instance-profile writes | `role/<prefix>-*`, `instance-profile/<prefix>-*` |
| IAM policy writes | `policy/<prefix>-*` |
| Lambda | `function:<prefix>-*` |
| Secrets Manager | `secret:rds!*` (only the RDS-managed master secret) |
| `iam:PassRole` | `role/<prefix>-*`, plus a `iam:PassedToService` condition |
| `iam:CreateServiceLinkedRole` | conditioned on `iam:AWSServiceName` |

### What is still broad, and why

Being straight about the remaining `Resource: "*"` statements rather than implying the
policy is fully locked down:

| Statement | Still `*` because | Could be tightened further? |
|---|---|---|
| EC2 / RDS `Describe…` reads | These APIs do not support resource-level permissions | No — enumerate actions only |
| `iam:GetRole`, `iam:GetPolicy`, … | Kept account-wide for provider refresh convenience | **Yes** — scope to `role/<prefix>-*` and `policy/<prefix>-*` |
| EC2 networking writes | `CreateVpc` and friends cannot reference a resource that does not exist yet | Partially — tag-based conditions (`aws:RequestTag`) on create, resource ARNs on modify/delete |
| RDS writes | Left broad here | **Yes** — `rds:CreateDBCluster` and friends accept `cluster:<prefix>-*` / `db:<prefix>-*` |
| KMS | The AWS-managed `aws/rds` key id is not known until first use | **Yes** — add a `kms:ViaService` condition for `rds.<region>.amazonaws.com` |
| `ses:SendEmail` | Left broad here | **Yes** — scope to the verified identity ARN |

The actions are enumerated everywhere, which is the part that stops a "read-only" grant from
becoming account-wide data access. The resource scoping above is the next increment, and on
a production account it is worth doing — none of it was needed to make this project work,
so none of it was verified here.

Two practical notes from doing this:

- **Enumerating costs iterations.** Each missing action surfaces as one failed apply. Budget
  for that rather than reaching for a wildcard at the first denial. Run `terraform plan`
  after tightening — it exercises the read paths and surfaces most gaps without changing
  anything.
- **Managed policies cap at 6,144 characters, and enumerating will get you there.** The
  policy here lands at ~6,026 — and adding EC2 instance permissions later **exceeded the
  limit for real**. The remedy is a second managed policy attached to the same principal,
  not a broader first one:

  | Policy | Covers |
  |---|---|
  | [`terraform-principal-least-privilege.json`](../terraform/policies/terraform-principal-least-privilege.json) | VPC, RDS, IAM, S3, KMS, Secrets Manager, Lambda, SES |
  | [`terraform-principal-ec2-instances.json`](../terraform/policies/terraform-principal-ec2-instances.json) | EC2 instance lifecycle, split out when the first hit the cap |

  A principal can hold multiple managed policies, so splitting costs nothing but a second
  attachment. Treat the character limit as a prompt to split, never as a reason to widen.

### Codify trust policies in IaC, not the CLI

This happened, and the failure was delayed and misleading. A trust policy set with
`aws iam update-assume-role-policy` worked immediately — then the next `terraform apply`
reverted it, because Terraform owned the role and its state said otherwise. The resulting
error blamed the wrong layer entirely: *"the AWS IAM role in the Unity Catalog credential
is not configured correctly"*.

Anything Terraform owns must be changed in Terraform. Out-of-band fixes have a fuse on
them measured in applies, not minutes. Details of the Databricks trust policy (it needs
three statements, one of which is the role trusting itself) are in
[Databricks](05-databricks.md).

## Network reachability

IAM auth does not change your network requirements, but it changes how failures look —
they become timeouts rather than auth errors. Two consequences worth knowing before you
debug the wrong thing:

- **Lambda must be VPC-attached.** A non-VPC Lambda egresses from AWS's shared, non-fixed
  IP ranges, which cannot be allowlisted in a security group. In-VPC, the cluster endpoint
  resolves to a private address and the security group authorizes by security group id. No
  NAT gateway is needed: token signing is local, and Lambda supplies credentials over the
  link-local metadata endpoint.
- **Databricks serverless compute runs in Databricks' AWS account.** Its egress CIDRs have
  to be allowlisted on the database security group. See [Databricks](05-databricks.md).

## Verification checklist

Before touching application code, confirm all four:

1. `IAMDatabaseAuthenticationEnabled` is `true` on the cluster.
2. `SELECT user, plugin FROM mysql.user WHERE user = '<db_user>';` returns
   `AWSAuthenticationPlugin`.
3. `SHOW CREATE USER '<db_user>'@'%';` includes `REQUIRE SSL`.
4. The bootstrap script's final `SELECT NOW(), CURRENT_USER()` succeeds using a generated
   token, signed as a principal holding `rds-db:connect`.

Then move on to [.NET migration](03-dotnet-migration.md) or
[Python migration](04-python-migration.md). Measured results for everything cited here are
in [Test results](07-test-results.md).
