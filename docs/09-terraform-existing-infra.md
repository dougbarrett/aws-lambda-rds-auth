# Terraform for pre-existing infrastructure (brownfield)

The `terraform/` directory in this repo builds a cluster, a VPC, roles and a Lambda from
nothing. That is the easy case, and it is not the case you are in if you are reading this
page. You have an Aurora cluster that already exists and already serves traffic, roles that
already exist and are probably managed by someone else, and networking you are not allowed
to touch.

Retrofitting IAM auth onto that means doing three things without breaking anything:

1. Flip `iam_database_authentication_enabled` on a **live** cluster, in place.
2. Attach an `rds-db:connect` policy to roles **you did not create**.
3. Avoid a fight with whatever other Terraform configuration already owns those resources.

The greenfield version of all of this is in [AWS setup](02-aws-setup.md). The click-through
equivalent of step 1 is in [Console walkthrough](08-console-walkthrough.md).

## Greenfield vs brownfield

| | Greenfield | Brownfield |
|---|---|---|
| The cluster | Created by your `apply` | Exists, serving traffic |
| IAM auth flag | Set once, at creation | Flipped on a live resource, in place |
| Who owns the resource | You | Often another team, another state file, another repo |
| Blast radius of a bad plan | An empty cluster nobody uses | A production database, or someone else's config reverted |
| `cluster_resource_id` | An output of your own resource | Must be read out of AWS |
| The roles | You create them | They exist; you may only add to them |
| Failure you will hit | Syntax and ordering | **Replacement** in the plan, and drift wars |
| Covered by | [02-aws-setup.md](02-aws-setup.md) | This page |

The single most important brownfield habit: **read the plan for the word `replaced`.** A
plan that recreates an Aurora cluster is a data-loss event, and Terraform will do it without
hesitation if your configuration disagrees with reality on an argument that forces a new
resource.

## Pick a strategy

| Situation | Strategy | Terraform manages |
|---|---|---|
| The cluster is already a resource in your state | [A](#strategy-a-the-cluster-is-already-in-your-state) | The cluster and the IAM side |
| The cluster exists, is not in state, and you are allowed to own it | [B](#strategy-b-the-cluster-exists-but-is-not-in-state) | The cluster and the IAM side, after `import` |
| The cluster belongs to another team or another configuration | [C](#strategy-c-you-do-not-own-the-cluster-use-data-sources) | The IAM side only |

Strategy C is the common one. Most teams retrofitting IAM auth do not own the database
resource in their own Terraform, and should not try to take it.

Provider details on this page were read from the provider schema pinned in this repo
(`hashicorp/aws` v6.56.0, Terraform v1.15.8). Argument names and deprecations are stable
across recent v5/v6 releases but check your own pin; one attribute rename is called out
below.

## Strategy A: the cluster is already in your state

Set the flag and apply. There is no separate resource and no separate API call — it is one
argument on `aws_rds_cluster`.

```hcl
resource "aws_rds_cluster" "this" {
  cluster_identifier = "<cluster-id>"
  engine             = "aurora-mysql"

  # ...every argument that is already there stays exactly as it is...

  # The only line you are adding.
  iam_database_authentication_enabled = true

  # See below. Without this, AWS queues the change for the next maintenance window.
  apply_immediately = true
}
```

Expected plan, and nothing else on this resource:

```text
  ~ resource "aws_rds_cluster" "this" {
      ~ iam_database_authentication_enabled = false -> true
        # (n unchanged attributes hidden)
    }
```

If the plan says `# forces replacement` or `must be replaced`, stop and fix the
configuration drift first — do not apply.

### apply_immediately semantics

AWS documents the default plainly: the modification is performed during the **next
maintenance window**. Per AWS's documented console procedure you override it by choosing
**"Immediately"** in the **"Scheduling of modifications"** section; the CLI and Terraform
override it with `--apply-immediately` / `apply_immediately = true`. (This project never
opened the console — those labels come from AWS documentation, not from observation.)

| Setting | When the flag actually changes on the cluster |
|---|---|
| `apply_immediately = false` (default) | Next maintenance window |
| `apply_immediately = true` | During the apply |

Two consequences that catch people:

- **A green `terraform apply` does not mean IAM auth is on.** With the default, AWS accepted
  the call but has queued the change, so the cluster can still be rejecting tokens until the
  window passes. Verify against the API, not against a successful apply — see
  [Verify](#verify-what-actually-changed).
- **`apply_immediately` is a property of the resource, not of the argument you are
  changing.** Turning it on applies every pending modification to that cluster in the same
  apply, including anything else your plan touches and anything already queued for the
  window. Read the whole plan before setting it.

### What the change costs you (measured)

Toggling this flag with apply-immediately was measured on a live Aurora Serverless v2
cluster, holding a connection open across the change:

| Observation | Result |
|---|---|
| Cluster status during the change | `configuring-iam-database-auth` |
| Reboot, failover or unavailability | **None observed** |
| Connection held open across the change | **Survived** |
| Time until **enabling** took effect | **~24 s** |
| Time until **disabling** took effect | **~133 s** |

So the flip itself is an **online operation** — no downtime, no dropped sessions, no
maintenance window required by the database. But it is **not instant**, and `terraform apply`
returns before the change is live. Do not chain a smoke test directly onto the apply and
conclude from a `1045` that your policy is wrong; wait, then verify. Treat a successful IAM
connection as the signal, not the API flag, which disagreed with observed behaviour during
the transition.

Reproduce with `scripts/test_enable_iam_auth_modify.py`; full data in
[Test results](07-test-results.md).

### The AWS-documented constraint

AWS states: *"You can only enable IAM authentication if all DB instances in the DB cluster
are compatible with IAM."* Check engine version and region availability before you plan.
Two facts from this project bound that:

- Aurora **Serverless v1 cannot do IAM auth at all**. The `aws_rds_cluster` argument still
  exists in the schema, but the feature does not exist for that engine mode. You need
  Serverless v2 (`engine_mode = "provisioned"` plus `serverlessv2_scaling_configuration`) or
  provisioned instances.
- Everything measured here was on `8.0.mysql_aurora.3.08.0` (MySQL 8.0.39). Aurora MySQL
  2.x / MySQL 5.7 and PostgreSQL were **not tested** — PostgreSQL uses a different
  in-database mechanism entirely (`GRANT rds_iam TO <user>`).

### Non-Aurora RDS is instance-level

Aurora is cluster-level (`ModifyDBCluster`). A non-Aurora RDS instance is instance-level
(`ModifyDBInstance`), so the flag goes on every instance:

```hcl
resource "aws_db_instance" "this" {
  identifier = "<instance-id>"

  iam_database_authentication_enabled = true
  apply_immediately                   = true
}
```

Non-Aurora RDS MySQL was **not exercised end to end in this project**; only Aurora MySQL
was. The argument and the API are documented by AWS, the behaviour under load is not
something this repo measured.

### Rehearsing on a clone

Restoring from a snapshot or a point in time **inherits the IAM auth setting from the source
snapshot** unless you override it explicitly. That makes a restored clone an accurate
rehearsal target for the cutover, and it is the honest way to answer a question this project
never tested: whether your existing password-authenticated users keep working alongside IAM
auth. AWS's documented console procedure presents **"IAM database authentication"** and
**"Password authentication"** as alternatives within the same **"Database authentication"**
section — the enable/disable step is one choice between them. This project created one clean
user on an empty database and never migrated an application that was already using a
password, so nothing here establishes what happens to existing password users. Do not assume
coexistence — prove it on the clone.

## Strategy B: the cluster exists but is not in state

Bring it under management first, then flip the flag as a **second, separate apply**. Two
changes in one plan is how brownfield imports turn into replacements.

### Import command shape

`aws_rds_cluster` imports by **cluster identifier** — the name, not the ARN and not the
`cluster-XXXX` resource id:

```bash
terraform import aws_rds_cluster.this <cluster-id>
```

Cluster instances are separate resources and import by DB instance identifier:

```bash
terraform import aws_rds_cluster_instance.writer <instance-id>
```

### The modern `import` block

Terraform 1.5+ lets you declare the import in code, so it is reviewable in a PR and runs in
CI rather than out of someone's shell:

```hcl
import {
  to = aws_rds_cluster.this
  id = "<cluster-id>"
}

resource "aws_rds_cluster" "this" {
  cluster_identifier = "<cluster-id>"
  # ...
}
```

You can have Terraform write the initial resource block for you:

```bash
terraform plan -generate-config-out=generated_cluster.tf
```

Then move that generated block into your own files and clean it up. Generated
configuration is a starting point, not a finished one — it includes attributes you do not
want to manage and omits `lifecycle`.

### The procedure that does not destroy anything

1. Write (or generate) the resource block. Do **not** set
   `iam_database_authentication_enabled` yet.
2. Import — this writes state only; `terraform import` never modifies anything in AWS.
3. `terraform plan` and iterate on the configuration until the plan is **empty**. This is
   the whole job. Common offenders: `engine_version` (minor version auto-upgrades),
   `master_password` vs `manage_master_user_password`, `availability_zones`,
   `preferred_maintenance_window`, tags applied by an organisation-wide policy.
4. Add guardrails before you ever apply:

```hcl
resource "aws_rds_cluster" "this" {
  # ...

  # deletion_protection is enforced by AWS; prevent_destroy is enforced by Terraform.
  # Use both. They fail at different times: one at apply, one at plan.
  deletion_protection = true

  lifecycle {
    prevent_destroy = true

    # Attributes something else legitimately changes. Each one hides real drift, so
    # justify every entry in a comment.
    ignore_changes = [
      engine_version, # minor version auto-upgrade
      availability_zones,
    ]
  }
}
```

5. Commit the zero-diff state. **Then**, in a separate change, add
   `iam_database_authentication_enabled = true` and `apply_immediately = true` so the diff
   under review is exactly one line.

## Strategy C: you do not own the cluster, use data sources

This is the most common real case and the safest one: Terraform reads the cluster and never
writes to it, so your configuration can never revert, reboot, or replace someone else's
database. You manage only the IAM side.

```hcl
data "aws_rds_cluster" "this" {
  cluster_identifier = "<cluster-id>"
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
data "aws_region" "current" {}
```

### Why the data source matters: resource id, not name

The policy ARN is:

```text
arn:aws:rds-db:<region>:<account-id>:dbuser:<CLUSTER_RESOURCE_ID>/<db_user>
```

`<CLUSTER_RESOURCE_ID>` is the **resource id** (`cluster-XXXXXXXXXXXXXXXXXXXXXXXXXX`), not
the cluster name. Getting this wrong produces a policy that reads as correct and fails at
connect time with MySQL 1045 `Access denied` — which, **measured**, is identical to the error
for an expired token. You will debug the wrong thing for an hour.

Without Terraform you look it up by hand:

```bash
aws rds describe-db-clusters \
  --db-cluster-identifier <cluster-id> \
  --region <region> \
  --query 'DBClusters[0].DbClusterResourceId' \
  --output text
```

For a non-Aurora RDS instance the equivalent is the `DbiResourceId` (`db-XXXX`):

```bash
aws rds describe-db-instances \
  --db-instance-identifier <instance-id> \
  --region <region> \
  --query 'DBInstances[0].DbiResourceId' \
  --output text
```

The data source gets it for you, and keeps getting it — no hardcoded `cluster-XXXX` in your
repo, and if the cluster is ever recreated (restore, migration, DR rebuild) the next apply
follows the new id instead of silently pointing the policy at a resource that no longer
exists.

```hcl
locals {
  dbuser_arn = "arn:${data.aws_partition.current.partition}:rds-db:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:dbuser:${data.aws_rds_cluster.this.cluster_resource_id}/<db_user>"
}
```

> Attribute name: `data.aws_region.current.region` is correct on `hashicorp/aws` v6. On v5
> the attribute is `.name` (deprecated in v6). Everything else on this page is identical
> across both.

**Measured:** the policy is cluster-scoped, not endpoint-scoped — one token built from this
one ARN authenticated against **both** the writer and the reader endpoint. You do not need a
second policy, a second ARN, or a second database user for readers.

### The flag itself is not yours to set

A data source cannot enable IAM auth. Someone with ownership has to, by one of:

- Strategy A or B in their own configuration (**preferred** — see
  [Drift](#drift-out-of-band-changes-are-temporary));
- the console steps in [08-console-walkthrough.md](08-console-walkthrough.md);
- the CLI:

```bash
aws rds modify-db-cluster \
  --db-cluster-identifier <cluster-id> \
  --region <region> \
  --enable-iam-database-authentication \
  --apply-immediately
```

```bash
# Non-Aurora RDS: instance-level
aws rds modify-db-instance \
  --db-instance-identifier <instance-id> \
  --region <region> \
  --enable-iam-database-authentication \
  --apply-immediately
```

If that cluster is Terraform-managed by another team, **running the CLI command is the drift
incident below**. Ask them to change one line of code instead. Disabling is
`--no-enable-iam-database-authentication`.

## A complete module for the common case

Drop this in `modules/rds-iam-auth/`. It reads an existing cluster, builds the
`rds-db:connect` policy from the data source, and attaches it additively to roles that
already exist.

### `main.tf`

```hcl
terraform {
  # check blocks require 1.5+. Drop the check block below if you are on an older version.
  required_version = ">= 1.5"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.0" # v5 works too; use data.aws_region.current.name there
    }
  }
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
data "aws_region" "current" {}

# Read-only. This configuration will never modify the cluster and can never fight the
# team that owns it.
data "aws_rds_cluster" "this" {
  cluster_identifier = var.cluster_identifier
}

# Surface a disabled cluster at plan/apply time instead of shipping a policy that cannot
# work and debugging a 1045 later. An expired token and a missing rds-db:connect are
# indistinguishable at the client (measured), so catching this here saves real time.
# NOTE: a failed check assertion is a WARNING, not an error. It does not block the apply.
check "cluster_has_iam_auth" {
  assert {
    condition     = data.aws_rds_cluster.this.iam_database_authentication_enabled
    error_message = "IAM database authentication is disabled on ${var.cluster_identifier}. The cluster owner must enable it (ModifyDBCluster); this module only grants rds-db:connect."
  }
}

locals {
  # cluster_resource_id is the RESOURCE id (cluster-XXXX), not the cluster name. Reading it
  # from the data source is the entire reason this module uses one.
  dbuser_arns = [
    for u in var.db_iam_usernames :
    "arn:${data.aws_partition.current.partition}:rds-db:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:dbuser:${data.aws_rds_cluster.this.cluster_resource_id}/${u}"
  ]
}

data "aws_iam_policy_document" "rds_connect" {
  statement {
    sid       = "GenerateAndUseIamDbAuthToken"
    effect    = "Allow"
    actions   = ["rds-db:connect"]
    resources = local.dbuser_arns
  }
}

resource "aws_iam_policy" "rds_connect" {
  name        = "${var.name_prefix}-rds-iam-connect"
  description = "rds-db:connect as ${join(", ", var.db_iam_usernames)} on ${var.cluster_identifier}"
  policy      = data.aws_iam_policy_document.rds_connect.json
  tags        = var.tags
}

# Additive: manages exactly one (role, policy) pair per entry and leaves every other
# policy on those roles alone. See the warning section on managed_policy_arns.
resource "aws_iam_role_policy_attachment" "rds_connect" {
  for_each = toset(var.role_names)

  role       = each.value
  policy_arn = aws_iam_policy.rds_connect.arn
}
```

### `variables.tf`

```hcl
variable "cluster_identifier" {
  description = "Identifier (name) of the EXISTING Aurora cluster. Not the ARN, and not the cluster-XXXX resource id — the module reads that from the cluster itself."
  type        = string
}

variable "db_iam_usernames" {
  description = <<-EOT
    MySQL usernames mapped to AWSAuthenticationPlugin. One resource ARN is added to the
    policy per name. These must match the CREATE USER statements exactly — the username is
    part of the policy resource ARN, so a mismatch is an authorisation failure, not a lookup
    failure, and surfaces as MySQL 1045.
  EOT
  type        = list(string)

  validation {
    condition     = length(var.db_iam_usernames) > 0
    error_message = "Supply at least one database username."
  }
}

variable "role_names" {
  description = <<-EOT
    NAMES (not ARNs) of IAM roles that already exist and should be allowed to connect —
    aws_iam_role_policy_attachment takes a role name. These roles are NOT created or
    otherwise modified here; only this one policy is attached.
  EOT
  type        = list(string)
  default     = []
}

variable "name_prefix" {
  description = "Prefix for the IAM policy name. Must be unique within the account."
  type        = string
}

variable "tags" {
  description = "Tags applied to resources created by this module."
  type        = map(string)
  default     = {}
}
```

### `outputs.tf`

```hcl
output "policy_arn" {
  description = "ARN of the rds-db:connect policy. Hand this to whoever owns a role you cannot attach to yourself."
  value       = aws_iam_policy.rds_connect.arn
}

output "dbuser_arns" {
  description = "The resource ARNs the policy grants. Paste one of these into a support ticket rather than describing it in prose."
  value       = local.dbuser_arns
}

output "cluster_resource_id" {
  description = "The cluster-XXXX resource id the policy was built from."
  value       = data.aws_rds_cluster.this.cluster_resource_id
}

output "iam_auth_enabled" {
  description = "Whether IAM database authentication is currently enabled on the cluster (read from AWS, not from your state)."
  value       = data.aws_rds_cluster.this.iam_database_authentication_enabled
}

output "cluster_endpoint" {
  description = "Writer endpoint."
  value       = data.aws_rds_cluster.this.endpoint
}

output "cluster_reader_endpoint" {
  description = "Reader endpoint. Measured: the same token authenticates against both endpoints, because the policy is scoped to the cluster resource id."
  value       = data.aws_rds_cluster.this.reader_endpoint
}

output "attached_role_names" {
  description = "Roles this configuration attached the policy to."
  value       = [for a in aws_iam_role_policy_attachment.rds_connect : a.role]
}
```

### Using it

```hcl
module "rds_iam_auth" {
  source = "./modules/rds-iam-auth"

  cluster_identifier = "<cluster-id>"
  db_iam_usernames   = ["<db_user>"]
  name_prefix        = "<your-prefix>"

  # Roles that already exist, created by other teams / other configurations.
  role_names = [
    "<existing-lambda-role-name>",
    "<existing-ecs-task-role-name>",
  ]
}
```

The module deliberately does **not** create the database user. Nothing in Terraform can —
see [What Terraform cannot do](#what-terraform-cannot-do).

## The authoritative-block trap (it is not just IAM)

The same failure shape shows up in several resources, and it is worth learning once because
it fails **silently and later**, never at the moment you make the mistake.

Some Terraform resources describe a set **authoritatively**: whatever is in the block becomes
the complete set, and anything managed elsewhere is deleted on the next apply. The apply that
deletes your rule usually has nothing to do with it, so the breakage surfaces at a distance
from its cause.

| Resource | Authoritative form | Additive form |
|---|---|---|
| IAM role policies | `aws_iam_role.managed_policy_arns`, `aws_iam_role_policy_attachments_exclusive` | `aws_iam_role_policy_attachment` |
| Security groups | inline `ingress` / `egress` blocks on `aws_security_group` | `aws_vpc_security_group_ingress_rule` / `aws_security_group_rule` |

**This bit us in this repo.** The Aurora security group uses inline `ingress` blocks. A
separate `aws_security_group_rule` was added to let a new EC2 instance reach the database:

```hcl
# WRONG when the target security group uses inline ingress blocks.
# Terraform creates this, then deletes it on the next apply of the group.
resource "aws_security_group_rule" "aurora_from_ec2" {
  type                     = "ingress"
  from_port                = 3306
  to_port                  = 3306
  protocol                 = "tcp"
  security_group_id        = aws_security_group.aurora.id
  source_security_group_id = aws_security_group.app.id
}
```

The instance timed out connecting to Aurora. The symptom pointed at IAM auth; the cause was
that the rule had already been removed. The fix is to put every source in the inline block:

```hcl
ingress {
  description = "MySQL from in-VPC compute"
  from_port   = 3306
  to_port     = 3306
  protocol    = "tcp"
  security_groups = concat(
    [aws_security_group.lambda.id],
    var.ec2_enabled ? [aws_security_group.ec2[0].id] : [],
  )
}
```

**Pick one style per security group and never mix them.** If the group is owned by another
team and uses inline blocks, you cannot safely add a rule to it from your configuration —
hand them the security group id and let them add it, exactly as with an authoritative IAM
role below.

Diagnostically: a connection **timeout** is a networking symptom, never an authentication
one. See [Troubleshooting](06-troubleshooting.md).

## Attaching to roles you did not create

`aws_iam_role_policy_attachment` is the only attachment mechanism that is safe against a
role owned by someone else. The distinction is authoritative vs additive:

| Approach | Semantics | Safe on a role you do not own |
|---|---|---|
| `aws_iam_role_policy_attachment` | Additive. Manages one `(role, policy)` pair. | **Yes** |
| `aws_iam_role.managed_policy_arns` | **Authoritative.** The listed set becomes the role's complete set of attached managed policies; everything else is detached. | **No** |
| `aws_iam_role_policy_attachments_exclusive` | Authoritative by design, same detach behaviour. | **No** |
| `aws_iam_role_policy` (inline) | Additive per named inline policy, but you are writing into the role's inline policy budget and it cannot be shared across roles. | Prefer the managed policy |

`managed_policy_arns` is deprecated in `hashicorp/aws` v6.56.0, and the provider's own
deprecation message states the behaviour outright:

```text
managed_policy_arns is deprecated. Use the aws_iam_role_policy_attachment resource instead.
If Terraform should exclusively manage all managed policy attachments (the current behavior
of this argument), use the aws_iam_role_policy_attachments_exclusive resource as well.
```

"Exclusively manage all managed policy attachments" is the whole warning. If any
configuration anywhere sets `managed_policy_arns` on a role, that configuration owns the
complete list, and your attachment is something it will remove.

### The flip-flop failure

Two configurations, one role. Theirs is authoritative, yours is additive:

1. You apply. The `rds-db:connect` policy is attached. Connections work.
2. They apply, for an unrelated reason. Their authoritative list does not include your
   policy, so AWS detaches it.
3. Connections start failing with MySQL **1045 `Access denied`**.
4. You re-apply. It works again.

That symptom reads as a token problem, not a policy problem, because **measured**: an
expired token and a missing `rds-db:connect` produce byte-identical 1045 errors, and
`generate_db_auth_token` never fails — signing is local and succeeds for any principal. You
will spend the afternoon on token TTLs. See
[Troubleshooting](06-troubleshooting.md).

How to avoid it:

- Grep the other configuration for `managed_policy_arns` and `*_exclusive` before you
  attach anything.
- If it is authoritative, do not fight it: hand the owning team the `policy_arn` output and
  have them add it to their list. Your module still creates and versions the policy; they
  just attach it.
- Never take an existing role into your own state to "fix" this. Two states, one role, is
  the same problem with worse failure modes.
- Run `terraform plan` in CI on both configurations (below) so the flip-flop shows up as a
  plan diff instead of a 1045 at 3am.

## Drift: out-of-band changes are temporary

**A real incident from this project.** The Unity Catalog trust policy on the Databricks role
was set with the AWS CLI rather than in Terraform. It worked, and every Databricks test
passed. Then an unrelated `terraform apply` — it was adding a reader instance — reverted the
role's trust policy to what the configuration said it should be. The next Databricks job
failed with:

```text
Error while retrieving temporary credentials: Failed to get credentials: the AWS IAM role in
the Unity Catalog credential is not configured correctly.
```

The error points at Databricks. The cause was Terraform reasserting its own state, on a
resource nobody thought they were touching. Full write-up in
[Test results §13](07-test-results.md) and [Databricks](05-databricks.md).

### The generalisation, applied to IAM auth

**On a Terraform-managed resource, any change you make in the console or with the CLI is
temporary.** It survives until the next apply of any kind, by anyone, for any reason — and
when it disappears, the failure surfaces somewhere that does not mention Terraform.

Concretely: if you enable IAM auth in the **console** on a cluster whose `aws_rds_cluster`
resource lives in a Terraform configuration that does not set the argument, the next apply
may turn it back off. Every application then fails with 1045 `Access denied` — the same
error as an expired token — and nothing in the failure points at the apply that caused it.

This is not hypothetical bookkeeping. In `hashicorp/aws` v6.56.0,
`iam_database_authentication_enabled` is **Optional and not Computed** on both
`aws_rds_cluster` and `aws_db_instance`. Omitting an argument from your configuration is not
the same as telling Terraform to leave it alone.

### Defences

**1. Put it in code.** The only durable fix. Strategy A or B, reviewed in a PR.

**2. Detect drift in CI.** `terraform plan` exits 2 with `-detailed-exitcode` when there is
a diff. Run it on a schedule, not only on pull requests — drift arrives on its own timeline:

```bash
terraform plan -detailed-exitcode -lock=false
# exit 0 = no changes, 1 = error, 2 = drift or pending changes
```

**3. See what reality changed under you**, without proposing any configuration changes:

```bash
terraform plan -refresh-only
```

**4. Last resort — `ignore_changes`.** If a resource genuinely must be managed out of band,
say so in code:

```hcl
resource "aws_rds_cluster" "this" {
  # ...

  lifecycle {
    # The DBA team owns this toggle and flips it through the console during cutover.
    # Terraform must not assert a value either way.
    ignore_changes = [iam_database_authentication_enabled]
  }
}
```

Understand the cost before you use it: Terraform will now also **fail to turn it back on**
if someone disables it. You have traded a drift war for a silent single point of failure, so
pair it with an external check — the `check` block in the module above (which only warns), or
better, the `describe-db-clusters` query below on a schedule, alarming on the result.

## What Terraform cannot do

### It cannot create the database user

Creating the IAM-mapped MySQL user requires a **live SQL connection**, not an AWS API call.
There is no AWS API for "make me a database user", so there is no `hashicorp/aws` resource
for it. This is a bootstrap step that runs once per cluster:

```sql
CREATE USER '<db_user>'@'%' IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
ALTER USER '<db_user>'@'%' REQUIRE SSL;
GRANT ALL PRIVILEGES ON `<your-db>`.* TO '<db_user>'@'%';
```

`REQUIRE SSL` goes on `CREATE`/`ALTER USER`, **not** on `GRANT`. AWS's own documentation
shows the MySQL 5.7 form `GRANT ... REQUIRE SSL`, which is a syntax error on Aurora MySQL
3.x (MySQL 8.0). On MySQL 5.7 / Aurora MySQL 2.x the 5.7 form is the correct one; this
project only verified MySQL 8.0. The full script, including how it fetches the master
credentials from Secrets Manager, is in [AWS setup](02-aws-setup.md) and
`scripts/bootstrap_db.sh`.

In brownfield this ordering matters more than in greenfield, because the cluster already
exists and someone else owns the master credentials. The sequence is: cluster flag (owner) →
database user (DBA, one SQL session) → IAM policy (you, the module above). All three failing
look identical from the client.

### The community MySQL provider, and why it usually does not help

Community MySQL providers exist in the Terraform registry and can create users and grants.
They are not a drop-in answer for a brownfield retrofit, because they need:

- **Network reachability from wherever Terraform runs** to port 3306 — security group rules
  and routing from your CI runner into a VPC that a production database sits in privately.
  This is usually the blocker.
- **Credentials for the runner.** Either the master password (which reintroduces the exact
  stored secret you are removing) or an IAM token, which would need `rds-db:connect` for
  the runner and expires — the contract is 15 minutes.
- **A state file that now describes database users.** Consider what ends up in it.

None of this was tested in this project. The one-time bootstrap script is what was actually
used, and for a database that already exists and already has a DBA, a reviewed SQL change is
usually the more honest artifact anyway.

### It cannot tell you whether authentication works

`terraform apply` succeeding proves that AWS accepted your API calls. It does not prove a
single connection. Token generation is local SigV4 signing that **never fails** — it
succeeds for any principal, and the database is what rejects. Only a real connection proves
the retrofit. See [.NET](03-dotnet-migration.md), [Python](04-python-migration.md), and
[Troubleshooting](06-troubleshooting.md).

## Verify what actually changed

State is not evidence in brownfield. Ask AWS.

```bash
# Is the flag on, and what is the resource id the policy must use?
aws rds describe-db-clusters \
  --db-cluster-identifier <cluster-id> \
  --region <region> \
  --query 'DBClusters[0].[IAMDatabaseAuthenticationEnabled,DbClusterResourceId]' \
  --output text
```

```bash
# Is the policy still attached to the role? (Run this after someone else's apply.)
aws iam list-attached-role-policies \
  --role-name <existing-role-name> \
  --query "AttachedPolicies[?PolicyName=='<your-prefix>-rds-iam-connect']" \
  --output text
```

```bash
# Does the policy point at the resource id, not the cluster name?
POLICY_ARN="<policy-arn>"
aws iam get-policy-version \
  --policy-arn "$POLICY_ARN" \
  --version-id "$(aws iam get-policy --policy-arn "$POLICY_ARN" \
      --query 'Policy.DefaultVersionId' --output text)" \
  --query 'PolicyVersion.Document' \
  --output json
```

Then connect. The token contract is 15 minutes (**measured** acceptance was wider — last
accepted at 19.34 min, first rejected at 20.35 min — do not build on the extra), expiry is
checked **only at connect time**, and a cold connect against a cluster resumed from 0 ACU
took 8 seconds, which is longer than some client defaults.

## See also

- [How it works](01-how-it-works.md) — token mechanics, policy ARN shape
- [AWS setup](02-aws-setup.md) — the greenfield Terraform and the bootstrap script
- [Console walkthrough](08-console-walkthrough.md) — the click-through equivalent of the flag
- [Troubleshooting](06-troubleshooting.md) — symptom-first lookup, including 1045
- [Test results](07-test-results.md) — the measurements quoted here, and §13, the drift incident
