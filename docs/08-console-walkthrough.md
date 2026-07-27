# Enabling IAM auth from the AWS Console (existing databases)

For retrofitting IAM database authentication onto a cluster or instance that already
exists and already serves traffic, without Terraform.

> **Provenance of the steps on this page.** The RDS console navigation, the button and
> section labels, and the maintenance-window default in section 2 are taken from AWS's own
> documentation ("Enabling and disabling IAM database authentication", Aurora User Guide,
> docs.aws.amazon.com). **This project never opened the console** — not the RDS console and
> not the IAM console. The IAM work in section 4 and the DB-instance flow in section 3 are
> *not* covered by that AWS page, so no click path is asserted for either; both are given as
> CLI commands, which is what you should rely on regardless. Everything else in this
> guide — token lifetime, error strings, pooling behaviour, failover timings — was measured
> against a live Aurora Serverless v2 cluster (`8.0.mysql_aurora.3.08.0` / MySQL 8.0.39,
> us-east-2) and is reported as measured in [Test results](07-test-results.md). Where this
> page says "measured", it means measured. Where it says "AWS documents", it means the
> label came out of the docs and nobody here clicked it.

The console can do exactly two of the four things you need. It can flip the cluster/instance
flag, and it can create and attach the IAM policy. It **cannot** create the database user —
that is SQL over a live connection — and it cannot verify that any of it works.

| Piece | Console can do it? |
|---|---|
| Enable the IAM auth flag on the cluster/instance | Yes — `Modify` flow |
| Create the `rds-db:connect` policy and attach it to a role | Yes — IAM (console or CLI; only the CLI is spelled out here) |
| Create the DB user with `AWSAuthenticationPlugin` | **No** — SQL client only |
| Verify the whole path end to end | **No** — CLI + `mysql` client |

---

## 1. Preflight

Run these checks before you touch anything. Each one is a hard stop.

### Aurora Serverless v1 is disqualified

Aurora Serverless **v1 cannot do IAM database authentication at all**. There is no flag to
enable, in the console or anywhere else. If that is what you have, the retrofit is a
migration to Serverless v2 or to provisioned instances first. See
[AWS setup](02-aws-setup.md) for the version distinctions.

### All instances in the cluster must be compatible

AWS states the constraint directly:

> "You can only enable IAM authentication if all DB instances in the DB cluster are
> compatible with IAM."

On a cluster you inherited, that means every reader and every writer, not just the one you
connect to. AWS also directs you to check region and engine-version availability for IAM
database authentication before assuming it is offered. Neither the compatibility check nor
the region/version matrix was exercised by this project — we built one clean cluster on a
version that supports it.

### Aurora is cluster-level; non-Aurora RDS is instance-level

This is the distinction that sends people to the wrong page of the console.

| Engine | Where the setting lives | API | CLI |
|---|---|---|---|
| Aurora (MySQL, PostgreSQL) | The **DB cluster** | `ModifyDBCluster` | `aws rds modify-db-cluster` |
| Non-Aurora RDS (MySQL, PostgreSQL, …) | The **DB instance** | `ModifyDBInstance` | `aws rds modify-db-instance` |

The CLI flags are the same either way: `--enable-iam-database-authentication` /
`--no-enable-iam-database-authentication`.

### If you restore from a snapshot or do a PITR

The restored database **inherits the IAM auth setting from the source snapshot** unless you
explicitly override it during the restore. A cluster you enabled IAM auth on, snapshotted
before that change, and later restored, comes back with IAM auth off. Check the flag after
any restore rather than assuming.

---

## 2. Existing Aurora cluster: the console Modify flow

AWS documents that every creation and modification workflow has a **Database
authentication** section. For an existing cluster:

1. Open the Amazon RDS console at `https://console.aws.amazon.com/rds/`
2. In the navigation pane, choose **Databases**
3. Choose the DB cluster that you want to modify
4. Choose **Modify**
5. In the **Database authentication** section, choose **IAM database authentication** to
   enable it. (To disable it later, choose **Password authentication** or **Password and
   Kerberos authentication** in the same section.)
6. *Optional* — under **Log exports**, choose the **iam-db-auth-error log** option. See the
   caveat below before you do.
7. Choose **Continue**
8. **In the Scheduling of modifications section, choose Immediately.**
9. Choose **Modify cluster**

### Step 8 is the one that bites

> **By default, Aurora performs the modification during the next maintenance window.**

This is the single most likely way to believe you enabled IAM auth and be wrong. You walked
the whole flow, the console accepted it, the cluster shows no error — and the setting is
queued, not applied. Your application keeps returning MySQL 1045 `Access denied` and you go
hunting through IAM policies for a problem that is not there.

Choosing **Immediately** in **Scheduling of modifications** overrides the default. The CLI
equivalent is `--apply-immediately`.

Confirm the flag from outside the console rather than trusting the screen:

```bash
aws rds describe-db-clusters \
  --db-cluster-identifier <cluster-id> \
  --region <region> \
  --query 'DBClusters[0].IAMDatabaseAuthenticationEnabled' \
  --output text
```

`True` means it is live now. `False` means it is either not set or still pending. To see
what is queued but not applied:

```bash
aws rds describe-db-clusters \
  --db-cluster-identifier <cluster-id> \
  --region <region> \
  --query 'DBClusters[0].PendingModifiedValues' \
  --output json
```

The whole thing without the console, if you prefer:

```bash
aws rds modify-db-cluster \
  --db-cluster-identifier <cluster-id> \
  --region <region> \
  --enable-iam-database-authentication \
  --apply-immediately
```

### The iam-db-auth-error log export (untested lead)

AWS offers, under **Log exports** in the same Modify flow, an **iam-db-auth-error log**
option that publishes IAM DB authentication logs to CloudWatch Logs.

This is worth knowing about because of a measured problem: **an expired token and a missing
`rds-db:connect` permission produce the identical error** —

```
ERROR 1045 (28000): Access denied for user '<db_user>'@'<host>' (using password: YES)
```

Byte-identical. The database gives you nothing to tell those two apart. A dedicated IAM
auth error log is the obvious place to look for disambiguation, and it is the most
promising lead we have for it.

**It was not enabled or tested by this project.** Whether the log actually distinguishes
expired-token from missing-permission is unverified. Treat it as a lead to try, not as a
solution to rely on. AWS notes it consumes storage and incurs charges, so enabling it
permanently on a busy cluster is a cost decision, not a free diagnostic.

See [Troubleshooting](06-troubleshooting.md) for how to separate those two causes without
the log.

### What actually happens when you click Modify (measured)

The console's Modify screen calls the same `ModifyDBCluster` API this project drove
directly, so these observations apply to either route. Measured on a live Aurora
Serverless v2 cluster by toggling the setting with apply-immediately:

| Observation | Result |
|---|---|
| Cluster status during the change | `configuring-iam-database-auth` |
| Reboot, failover or unavailability | **None observed** |
| A connection held open across the change | **Survived** |
| Time until **enabling** took effect | **~24 s** |
| Time until **disabling** took effect | **~133 s** |

Three consequences for a change plan on a live database:

1. **No downtime for the change itself.** Aurora uses a dedicated online status rather than
   rebooting, and established sessions are not dropped. You do not need a maintenance
   window to turn this on — only to satisfy your own change process.
2. **It is not instant.** Enabling took roughly 24 seconds to take effect. If you enable it
   and immediately test, a `1045` may simply mean "not live yet". Wait and retry before you
   start debugging your policy.
3. **Trust a successful connection, not the flag.** During the transition the API's
   `IAMDatabaseAuthenticationEnabled` value and the actual connection behaviour disagreed.
   The only reliable signal that it is live is an IAM-authenticated connection succeeding.

Reproduce with `scripts/test_enable_iam_auth_modify.py`. Full data in
[Test results](07-test-results.md).

---

## 3. Existing non-Aurora RDS instance

> **This project only exercised Aurora MySQL.** Non-Aurora RDS MySQL was never tested end
> to end here. The AWS documentation quoted in section 2 is written against clusters, and
> the only thing it says that generalises is that *every* creation and modification
> workflow has a **Database authentication** section. Anything below about how the
> instance-level flow looks on screen is **inferred from the cluster flow — not quoted from
> AWS documentation and not observed.** The CLI commands are the part to trust.

What definitely differs is the object the setting lives on: for non-Aurora RDS you modify
the **DB instance**, and there is no cluster-level flag to set. Expect the same
**Database authentication** section, and expect the same next-maintenance-window default
that AWS documents for clusters — confirm both on the screen in front of you rather than
against this page.

CLI, which is documented and unambiguous:

```bash
aws rds modify-db-instance \
  --db-instance-identifier <instance-id> \
  --region <region> \
  --enable-iam-database-authentication \
  --apply-immediately
```

Verify:

```bash
aws rds describe-db-instances \
  --db-instance-identifier <instance-id> \
  --region <region> \
  --query 'DBInstances[0].IAMDatabaseAuthenticationEnabled' \
  --output text
```

The other instance-level difference matters in section 4: the policy resource ARN uses the
instance's `DbiResourceId` (`db-XXXX`), not a cluster resource id.

---

## 4. The IAM policy

### Get the resource id first

The policy ARN does **not** contain the cluster name. It contains the cluster **resource
id**, which looks like `cluster-XXXXXXXXXXXXXXXXXXXXXXXXXX`. Using the human-readable
cluster identifier here produces a policy that looks correct, attaches without complaint,
and grants nothing — and the failure is, again, MySQL 1045.

Aurora cluster:

```bash
aws rds describe-db-clusters \
  --db-cluster-identifier <cluster-id> \
  --region <region> \
  --query 'DBClusters[0].DbClusterResourceId' \
  --output text
```

Non-Aurora RDS instance:

```bash
aws rds describe-db-instances \
  --db-instance-identifier <instance-id> \
  --region <region> \
  --query 'DBInstances[0].DbiResourceId' \
  --output text
```

Use the CLI for this even if you are doing the rest in the console. The AWS documentation
quoted on this page does not say where the console surfaces the resource id, and this
project never looked, so no console location is claimed here. The two commands above are
the source of truth; copy the value out of a terminal.

### Create the policy

> The IAM console is **outside** the scope of the AWS page quoted in section 2, and nobody
> here opened it. The document below is the load-bearing part; create it by whatever route
> your account allows. The `aws iam` commands after it are the unambiguous version.

The policy document:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AllowRdsIamConnect",
      "Effect": "Allow",
      "Action": "rds-db:connect",
      "Resource": "arn:aws:rds-db:<region>:<account-id>:dbuser:<CLUSTER_RESOURCE_ID>/<db_user>"
    }
  ]
}
```

Substitutions:

| Placeholder | Value |
|---|---|
| `<region>` | e.g. `us-east-2` |
| `<account-id>` | 12-digit AWS account id |
| `<CLUSTER_RESOURCE_ID>` | `cluster-XXXX` from the CLI above (or `db-XXXX` for non-Aurora RDS) |
| `<db_user>` | the database username, exactly as created in section 5 |

Same thing from a shell — save the JSON above as `rds-connect-policy.json` first:

```bash
aws iam create-policy \
  --policy-name <policy-name> \
  --policy-document file://rds-connect-policy.json
```

Two measured properties of this policy:

- **It is cluster-scoped, not endpoint-scoped.** One token authenticated against both the
  writer and the reader endpoints. You do not need separate policies or separate tokens per
  endpoint.
- **The `<db_user>` in the ARN must match the database user exactly.** The resource segment
  is the only place the two systems are joined; IAM has no view into the database's user
  list and will not tell you they disagree.

### Attach it to a role

Attach the policy to whatever role your workload already runs as — EC2 instance role,
Lambda execution role, ECS task role, Unity Catalog service credential role. Again, no
IAM console click path is asserted here; this is the command:

```bash
aws iam attach-role-policy \
  --role-name <workload-role-name> \
  --policy-arn arn:aws:iam::<account-id>:policy/<policy-name>
```

> **Drift warning, from a real incident on this project.** A Unity Catalog trust policy was
> set with the AWS CLI, and a later unrelated `terraform apply` **reverted it**, breaking
> the credential with the misleading error "the AWS IAM role in the Unity Catalog credential
> is not configured correctly". If any part of your IAM estate is under Terraform (or
> CloudFormation, or CDK), out-of-band changes to those resources — console or CLI alike —
> are temporary. Make the change by hand to unblock yourself, then move it into the IaC that
> owns the role before the next apply erases it.

---

## 5. The database user — not possible from the console

There is no console screen for this. The IAM auth flag and the policy tell AWS to issue and
honour tokens; the database still needs a user account that is configured to accept them.
That requires a SQL client connected to the database, authenticated as an existing
administrative user (typically the master user, with its password).

### Aurora MySQL 3.x / MySQL 8.0

```sql
CREATE USER '<db_user>'@'%' IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
ALTER USER '<db_user>'@'%' REQUIRE SSL;
GRANT ALL PRIVILEGES ON `<db>`.* TO '<db_user>'@'%';
```

Narrow the `GRANT` to what the workload actually needs; `ALL PRIVILEGES` is shown because
that is what was verified.

### The REQUIRE SSL trap

On MySQL 8.0, `REQUIRE SSL` goes on `CREATE USER` / `ALTER USER`. It does **not** go on
`GRANT`.

AWS's own documentation shows the MySQL 5.7 form, which puts `REQUIRE SSL` on the `GRANT`:

```sql
-- MySQL 5.7 shape. SYNTAX ERROR on MySQL 8.0 / Aurora MySQL 3.x.
GRANT <privileges> ON `<db>`.* TO '<db_user>'@'%' REQUIRE SSL;
```

Pasted into an Aurora MySQL 3.x cluster, that is a syntax error, and it is easy to read the
failure as "the plugin isn't available" rather than "this statement is from the previous
major version".

### Version caveats

| Engine | Status here |
|---|---|
| Aurora MySQL 3.x / MySQL 8.0 | Verified. Use the three statements above. |
| RDS MySQL 5.7 / Aurora MySQL 2.x | **Not tested.** On 5.7 the `GRANT … REQUIRE SSL` form *is* correct — that is what the AWS docs are written against. |
| Aurora / RDS PostgreSQL | **Not tested at all.** PostgreSQL uses a completely different mechanism: `GRANT rds_iam TO <user>`. None of the MySQL SQL on this page applies. |

Full context in [AWS setup](02-aws-setup.md).

---

## 6. Verification

Nothing you did in the console proves the path works. Verify from a shell.

### Step 1: generate a token — and understand what this does not prove

```bash
aws rds generate-db-auth-token \
  --hostname <cluster-endpoint>.<region>.rds.amazonaws.com \
  --port 3306 \
  --region <region> \
  --username <db_user>
```

**Measured: token generation never fails.** (Measured through boto3's
`generate_db_auth_token`; the CLI command above is the same local signing.) It produces a
presigned URL for any principal, whether or not that principal holds `rds-db:connect`,
whether or not the database user exists, whether or not IAM auth is even enabled on the
cluster. A token in your terminal proves nothing except that your CLI has credentials.

**The database is what rejects.** Only an actual connection attempt is a test.

### Step 2: connect with the token as the password

```bash
TOKEN=$(aws rds generate-db-auth-token \
  --hostname <cluster-endpoint>.<region>.rds.amazonaws.com \
  --port 3306 \
  --region <region> \
  --username <db_user>)

mysql \
  --host=<cluster-endpoint>.<region>.rds.amazonaws.com \
  --port=3306 \
  --user=<db_user> \
  --ssl-mode=REQUIRED \
  --password="$TOKEN" \
  --execute="SELECT CURRENT_USER(), @@hostname;"
```

The token **is** the password. TLS is required because the user was created `REQUIRE SSL`.

### Step 3: test the reader endpoint with the same token

The policy is cluster-scoped — measured, one token authenticated against both writer and
reader endpoints. Re-run step 2 against the reader endpoint using the same `$TOKEN` value.
If the writer works and the reader does not, the problem is not the IAM policy.

### If you get 1045

```
ERROR 1045 (28000): Access denied for user '<db_user>'@'<host>' (using password: YES)
```

Candidate causes, all presenting identically:

| Cause | Check |
|---|---|
| The Modify is still queued for the maintenance window | `describe-db-clusters` → `IAMDatabaseAuthenticationEnabled` is `True`, and `PendingModifiedValues` is empty |
| Policy ARN uses the cluster *name* instead of the resource id | Compare the ARN against `DbClusterResourceId` |
| `<db_user>` in the ARN ≠ the DB user | Exact string match, both sides |
| DB user missing or not using `AWSAuthenticationPlugin` | `SELECT user, host, plugin FROM mysql.user;` as the master user |
| Token expired | Regenerate and retry immediately |

**Measured on token lifetime:** the token declares `X-Amz-Expires=900` (15 minutes).
Observed acceptance was wider — last accepted at 19.34 min, first rejected at 20.35 min —
but treat **15 minutes as the contract** and refresh at 10–12 minutes. Do not build on the
extra. Expiry is **checked only at connect time**: an already-open connection survived well
past it (22 probes over 21.4 minutes, 7 of them past TTL, all fine). And a token is **not
single-use** — 20 concurrent connections from one token.

Also measured: a cold connect after resume from 0 ACU took **8 seconds**. If your client's
connect timeout is short (MySqlConnector defaults to 15s), raise it to 60s before concluding
that IAM auth is broken. See [Troubleshooting](06-troubleshooting.md) and
[Test results](07-test-results.md).

---

## 7. What this page does not cover

Explicitly out of scope, and not verified by this project:

- **The console UI itself, beyond the AWS-documented steps quoted above.** No screen on this
  page was observed. If a label has moved since the documentation was written, the
  documentation is what this page reflects, not the current console.
- **The `iam-db-auth-error` CloudWatch log export.** Never enabled, never tested. Whether it
  disambiguates expired-token from missing-permission is a promising lead only.
- **Non-Aurora RDS MySQL end to end.** Only Aurora MySQL was exercised.
- **MySQL 5.7 / Aurora MySQL 2.x syntax**, and **PostgreSQL entirely** (`GRANT rds_iam TO
  <user>` was never run).
- **Migrating an application that already authenticates with a password** — coexistence of
  password and IAM users during cutover, and the rollback path. This project created one
  clean user on an empty database. If you are retrofitting a live application, this is the
  gap that matters most to you and it is not answered here.
- **RDS Proxy with IAM authentication.**
- **Databricks classic compute / instance profiles end to end.** The AWS side was built and
  verified; it was never exercised, because Databricks Free Edition is serverless-only. See
  [Databricks](05-databricks.md).
- **`spark.read.jdbc` with IAM tokens** — the static-password-in-options hazard. The
  documented remedy is the `JdbcConnectionProvider` SPI (Spark 3.1+); not implemented here.

---

## Next

- [How it works](01-how-it-works.md) — what the token actually is
- [AWS setup](02-aws-setup.md) — the same three pieces, in Terraform (greenfield)
- [Terraform for existing infrastructure](09-terraform-existing-infra.md) — the codified
  equivalent of this page, including how to manage only the IAM side of a cluster you do
  not own
- [.NET migration](03-dotnet-migration.md) · [Python migration](04-python-migration.md)
- [Troubleshooting](06-troubleshooting.md) — the 1045 decision tree
- [Test results](07-test-results.md) — every measured number cited above

> If the cluster is managed by Terraform, prefer
> [09-terraform-existing-infra.md](09-terraform-existing-infra.md) over this page. A change
> made here will be reverted by the next `terraform apply` — that happened in this project
> and cost real debugging time.
