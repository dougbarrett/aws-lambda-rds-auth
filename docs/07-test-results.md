# Test results

All tests run against the live Aurora Serverless v2 cluster in `us-east-2`
(`8.0.mysql_aurora.3.08.0`, IAM auth enabled, `min_capacity = 0`) on 2026-07-26/27.

Reproduce with the scripts in `scripts/`.

---

## 1. Authentication — all three runtimes

| Runtime | How credentials arrived | Result |
|---|---|---|
| AWS Lambda (deployed, in-VPC) | Execution role `iam-auth-poc-lambda-role` | ✅ |
| Databricks serverless | Unity Catalog service credential → AssumeRole | ✅ |
| .NET 8 console (local) | Assumed role via profile | ✅ |
| `mysql` CLI (local) | Assumed role via profile | ✅ |

Every one connected as `iam_demo_user@%` with a 15-minute token over TLS. No password
and no Databricks secret scope anywhere.

## 2. Cross-runtime CRUD on shared data

One `run_id` (`e4d22e16-caf5-436a-bd23-7e0905c13ab8`) written by Lambda, then read by the
others — proving they share one dataset, not just that each can connect.

| Step | Actor | Result |
|---|---|---|
| 1 | Lambda | `CREATE TABLE`, 3 × `INSERT`, 1 × `UPDATE`, 1 × `DELETE` → 2 rows, total 351 |
| 2 | Databricks serverless | Read both Lambda rows; inserted its own (amount 42) |
| 3 | .NET | Read all 3 rows from both sources |
| 4 | Lambda | Read back the Databricks-written row |

The values self-verify: `amount=251` proves the `UPDATE` (250+1) landed, and the
`amount=999` row is absent, proving the `DELETE`.

## 3. Security properties

| Property | Evidence |
|---|---|
| No password / secret scope | Databricks job returned `password_used:false, secret_scope_used:false` |
| TLS enforced | Negotiated `TLS_AES_256_GCM_SHA384` |
| Non-TLS refused | `--ssl-mode=DISABLED` connection rejected |
| Least privilege works | Terraform user (no `rds-db:connect`) is refused by the database |

> The Terraform user's failure is a useful positive control: `generate-db-auth-token`
> **succeeded** for it (signing is local), and the *database* rejected the token. That is
> the expected shape of an authorization failure here.

## 4. Concurrency (`scripts/test_concurrency.py`, 20 workers)

| Test | Result |
|---|---|
| 20 concurrent connections, one token each | 20/20 succeeded |
| 20 concurrent connections sharing **one** token | 20/20 succeeded, 20 distinct backend connection IDs |
| 20 connections held open simultaneously | No errors |
| Connect + query latency under load | median **2.53 s**, max 2.85 s |

**A token is not single-use.** One token opened 20 simultaneous connections, each a
distinct backend session. Within its 15-minute window a token is a reusable credential, so
you do not need one token per connection.

The ~2.5 s connect time is dominated by the TLS handshake to Aurora, not by auth. It is
also measured against a cluster that scales to zero, so some of it is warm-up.

## 5. Performance finding — token generation cost (fixed)

Testing exposed a real defect in `iam_mysql_auth`: it built a new boto3 `Session` and
client on **every** call. Credential resolution for an assume-role profile makes an STS
call, so this cost ~400 ms per connection.

| Approach | Median |
|---|---|
| New `Session` per call (original) | **409 ms** |
| Reused `Session` | 2.17 ms |
| Reused RDS client (signing only) | **0.08 ms** |

The signing itself is genuinely local and effectively free — the cost was entirely client
construction and credential resolution.

**Fix applied:** `connector.py` now caches the RDS client (per region, and per session via
a `WeakKeyDictionary`), guarded by a lock. Cached clients refresh their own credentials, so
this is safe for long-lived processes.

**After the fix:** first call 378.9 ms (one-time), subsequent calls **0.249 ms** — roughly
1500× faster. End-to-end connect+query under 20-way load improved from **4.82 s → 2.53 s**.

> Practically: reuse one boto3 session/client per process. In Lambda that means module
> scope, so the cost is paid once per cold start rather than per invocation.

## 6. Token expiry

See §6.1 below — measured with `scripts/test_token_expiry.py`, which holds one connection
open past the 15-minute TTL while probing it every 60 s, then tries the *original* token on
a *new* connection.

### 6.1 An open connection survives token expiry — confirmed

22-minute run, probing the held connection every 60 s:

```json
{"probes_total": 22, "probes_after_ttl": 7, "held_connection_survived_expiry": true}
```

The last probe at **t+1284 s (21.4 min)** still succeeded on the connection opened at t=0.
The token is checked **only at connect time**; an established session is unaffected by its
expiry. A long-running Databricks job holding a connection will not be interrupted.

### 6.2 The 15-minute figure is not the enforced boundary

The surprise: the **original token was still accepted for a brand-new connection at
t+978.8 s (16.3 min)** — past the documented 15-minute lifetime.

The token is a presigned URL that explicitly declares its own expiry:

```
Action=connect  DBUser=iam_demo_user  X-Amz-Algorithm=AWS4-HMAC-SHA256
X-Amz-Date=20260727T013402Z  X-Amz-Expires=900   <-- 900 s = 15 min
```

So the token *claims* 900 s, but RDS accepted it beyond that. `scripts/test_token_lifetime.py`
measures the real boundary by retrying one token every 60 s until refused.

**Measured boundary** (one token retried every 60 s, 22 attempts):

| | Elapsed | |
|---|---|---|
| Last **accepted** | 1160.4 s | **19.34 min** |
| First **rejected** | 1221.2 s | **20.35 min** |

Rejection is a clean `OperationalError (1045) Access denied ... (using password: YES)` —
indistinguishable from a permissions failure, so **an expired token and a missing
`rds-db:connect` produce the same error.** Check token age before assuming an IAM problem.

The boundary brackets **1200 s = exactly 20 minutes**, i.e. the declared 900 s plus 300 s.
That is consistent with RDS allowing a five-minute clock-skew tolerance on top of the
token's stated expiry. AWS does not document this, so treat it as an observation that fits
the data rather than a specified guarantee.

**Guidance:** treat **15 minutes as the contract** and refresh at or before it. The extra
~5 minutes is undocumented behaviour AWS can remove without notice — never let it become
load-bearing. Practically: refresh at ~10–12 minutes for margin, and remember this only
matters for *new* connections (§6.1).

## 7. .NET connection pooling with rotated tokens (`dotnet/PoolingTest`)

This was flagged earlier as a theoretical risk. It is real, and now measured.

`MySqlConnector` keys its connection pools by **connection string**. The IAM token is the
*password* inside that string, so **every token rotation produces a new pool key**.

| Test | Result |
|---|---|
| A — same token, 10 open/close cycles | **1** distinct backend connection → pooling works normally |
| B — 5 rotations, 1 cycle each | 5 distinct connection strings → **5** distinct backend connections |
| C — retention | **5** idle server-side connections still held |
| D — `ClearPool()` on the superseded string | delta **1** → accumulation prevented |

**Why it matters:** a long-running .NET service refreshing every ~15 minutes creates a new
pool each time. Left alone that is ~96 pools/day, each holding physical connections, which
can exhaust Aurora's `max_connections`.

### 7.1 It is a true leak — stale pools are not self-reaping

`ConnectionIdleTimeout` (default 180 s) might have been expected to reclaim these
automatically. It does not.

| | Server-side connections |
|---|---|
| Baseline | 0 |
| Immediately after 5 rotations | **5** |
| After a further **210 s** idle (past the 180 s default) | **5** |

**Nothing was reclaimed.** The mechanism explains why: `ConnectionIdleTimeout` is enforced
**lazily** — MySqlConnector discards over-idle sessions when a connection is *requested from
that pool*. A pool orphaned by token rotation is never asked for a connection again, so the
check never runs and its sockets stay open for the life of the process.

So the growth is **unbounded in a long-running process** and must be handled explicitly.
`ClearPool()` (test D) is not an optimisation here; it is required.

### 7.3 Recommendations for .NET

1. **Do not generate a token per `OpenAsync()`.** Cache it and reuse the same connection
   string for its lifetime — that keeps one stable pool and preserves pooling entirely.
   This is the single most important point: a token-per-open turns every connection into
   its own leaked pool.
2. **On rotation, `MySqlConnection.ClearPool(oldConnection)`** for the superseded string.
   Verified to prevent accumulation (test D), and **required** — the runtime will not clean
   these up for you (§7.1).
3. **Set `ConnectionTimeout` explicitly.** The 15 s default is too short for a cluster
   resuming from 0 ACU; the test failed until it was raised to 60 s.
4. Prefer rotating on a timer you control (~10–12 min) over reacting to auth failures,
   since an expired token is indistinguishable from a permissions error (§6.2).

### 7.4 The fix, implemented and measured

`dotnet/IamAuthMysqlDemo/IamTokenConnectionFactory.cs` implements all of the above:
caches the token and its connection string, rotates on a timer (default 10 min),
`ClearPool`s the superseded pool, serialises rotation with a `SemaphoreSlim` so a thundering
herd produces one mint, sets `ConnectionTimeout`, and on error 1045 forces exactly one
refresh and retries once before throwing an exception that explains both possible causes.

Run head-to-head under **identical** conditions (`dotnet/PoolingTest`, 5 rotations):

| Approach | Server-side connections after 5 rotations |
|---|---|
| Naive (token per connection string) | **+5** — leaked |
| Manual `ClearPool` on the old string | +1 |
| **`IamTokenConnectionFactory`** | **0** |

Token generations advanced `1→6`, confirming rotation genuinely occurred rather than the
factory simply never refreshing.

> Observed quirk: 5 rotations produced only **4 distinct pool keys**. The token embeds
> `X-Amz-Date` at one-second resolution, so two rotations inside the same second yield an
> identical token and therefore the same pool key. Harmless at a 10-minute cadence, but do
> not write a test that asserts "N rotations ⇒ N distinct keys".

## 8. Aurora scale-to-zero cold start

First connection after the cluster had auto-paused to 0 ACU: **8 s** (measured with the
`mysql` CLI at a 90 s timeout). This is what broke the .NET test at its 15 s default —
budget for it in client timeouts and health checks.

## 9. Reader endpoint and failover (`scripts/test_reader_failover.py`)

A second `db.serverless` instance was added (`reader_instance_count = 1`) so the reader
endpoint has a distinct target and failover has a promotion candidate.

### 9.1 Reader endpoint

| Check | Result |
|---|---|
| IAM auth against the reader endpoint | PASS |
| **One token opens BOTH endpoints** | PASS |
| Reader endpoint served by the reader instance | PASS (`@@innodb_read_only=1`) |
| Write rejected on reader | PASS — `errno 1290 --read-only`, with a control INSERT succeeding on the writer |

**The IAM policy is scoped to the cluster resource ID, not to an endpoint.** A single token
authenticated against the writer *and* the reader. You do not need per-endpoint tokens or
per-endpoint policy statements.

### 9.2 Failover

Triggered with `rds:FailoverDBCluster` (requires an admin principal — the app role has only
`rds-db:connect`, which is correct least privilege):

| Observation | Value |
|---|---|
| Writer promoted | `…-mysql-1` → `…-mysql-reader-1` |
| Time until promotion visible | **36.3 s** |
| Held connection died at | **24.7 s** |
| New IAM connection writable after promotion | **1.2 s** |

**IAM auth requires no special handling across failover.** Because the policy targets the
cluster resource ID, the promoted instance accepts the same credentials immediately. What
your application must handle is ordinary Aurora behaviour: **open connections do not survive
failover** and must be re-established. Combined with §6.1, the rule is: reconnect logic is
driven by connection loss, not by token expiry.

## 10. Connection ceiling under load (`scripts/test_max_connections.py`)

Ramped held connections 10 at a time to first failure.

| Observation | Value |
|---|---|
| `@@max_connections` | **90** |
| Max held simultaneously | **90** |
| Failure at 91+ | `1040 Too many connections` |
| Limiting factor | **Server capacity — not IAM auth** |
| Connect latency, 10 → 90 connections | flat, median ~1.5 s |

The failure mode is the point of this test: `1040` means server capacity, `1045` would have
meant IAM auth degrading under load. Only `1040` occurred, so **IAM auth is not a
scalability bottleneck** — token signing is local and adds ~0.08 ms (§5).

Note `max_connections` scales with ACU, and this cluster is capped at `max_capacity = 1`.
A production cluster with more ACUs will have a proportionally higher ceiling.

## 11. Python / SQLAlchemy pooling (`scripts/test_sqlalchemy_pooling.py`)

Does the .NET pool-fragmentation failure (§7) reproduce in Python? **No — provided you use
the idiomatic pattern.**

| Pattern | Open server sessions across 4 rotations |
|---|---|
| **One stable `Engine` + `do_connect` token injection** | `[5, 5, 5, 5]` — bounded |
| Anti-pattern: new `Engine` per rotation, not disposed | `[3, 6, 9, 12]` — leaks linearly |

With a single Engine, 18 distinct tokens across 21 physical connects still produced a flat
session count. The token is injected per *physical* connect via the `do_connect` event, so
it never becomes part of a pool key — structurally avoiding the .NET problem.

The anti-pattern row is a **positive control**: it proves the measurement can actually
detect a leak, so the flat result above is meaningful rather than a blind spot.

> PyMySQL alone (what the Lambda and Databricks code use) has no pooling, so neither result
> applies to them as written. This matters only if you introduce SQLAlchemy.

## 12. Spark executors: per-executor token minting (Databricks serverless)

The concern: Spark's JDBC datasource takes the token as a **static string** in its options,
serialised to every executor, where it cannot refresh. A long job whose executors connect
late would fail with `1045`. Tested the alternative — mint a token **on each executor**.

Three findings, in the order they were hit:

1. **Serverless forbids RDD APIs.** `df.rdd.mapPartitions` / `foreachPartition` raise
   `JVM_ATTRIBUTE_NOT_SUPPORTED`. The per-partition pattern must be written with
   `mapInPandas` or `mapInArrow`.
2. **`dbutils.credentials` is driver-only.** Executors cannot fetch the Unity Catalog service
   credential: capturing the `SparkSession` in an executor closure fails at cloudpickle time
   with `NO_ACTIVE_SESSION`.
3. **The working pattern**: the driver obtains *frozen temporary AWS credentials* from the
   service credential (~1 hour) and ships those to the executors; each executor then signs
   its **own** short-lived database token locally at connect time. The database token is
   never serialised, so it can never be stale on an executor.

Measured with 4 partitions:

| Observation | Value |
|---|---|
| Executors succeeded | **4 / 4** |
| Distinct backend connection IDs | **4** (each executor opened its own) |
| Input rows accounted for | 8 / 8 |
| Token minted on | the executor, at connect time |

> Security trade-off: this serialises temporary AWS credentials to executors. On **classic**
> compute you avoid it entirely, because every executor already has the instance profile.

`spark.read.jdbc` itself was **not** tested — see §13.

## 13. Infrastructure-as-code drift (a real incident)

The Unity Catalog trust policy was first set with the AWS CLI rather than in Terraform. It
worked, and every Databricks test passed. Then an unrelated `terraform apply` (adding the
reader instance) **reverted `aws_iam_role.databricks_instance` to its ec2-only trust policy**,
and the next Databricks job failed with:

```
Error while retrieving temporary credentials: Failed to get credentials: the AWS IAM role in
the Unity Catalog credential is not configured correctly.
```

The error points at Databricks configuration; the cause was Terraform reasserting its own
state. The trust policy is now codified in `terraform/iam.tf` (with the self-assume ARN built
from known values to avoid a dependency cycle) and survives applies.

**Lesson:** any IAM change made outside IaC on a Terraform-managed resource is temporary, and
its eventual failure will surface somewhere unrelated.

## 14. Toggling IAM auth on an EXISTING cluster (`scripts/test_enable_iam_auth_modify.py`)

Retrofitting IAM auth onto a database that is already serving traffic is a different
question from building one with the flag on. Measured by disabling and re-enabling it on the
live cluster with `ApplyImmediately=True`, while holding a connection open across both.

| Observation | Result |
|---|---|
| Cluster status during the change | `configuring-iam-database-auth` (a dedicated online status) |
| Reboot / unavailable / failover | **None observed** |
| Connection held open across both toggles | **Survived the entire cycle** |
| Time until **disable** took effect | **132.9 s** |
| Time until **enable** took effect | **23.8 s** |

Three things worth carrying into a change plan:

1. **It is an online operation.** Aurora reports a dedicated
   `configuring-iam-database-auth` status rather than rebooting, and an established session
   is not disturbed. No maintenance window is required for the change itself.
2. **It is not instant, and the delay is asymmetric.** Enabling took ~24 s to take effect
   here, disabling ~133 s. If you enable it and immediately test, you can get a `1045` and
   wrongly conclude the change failed or your policy is wrong. Wait and retry before
   debugging.
3. **The API flag flips before behaviour changes.** During the transition,
   `IAMDatabaseAuthenticationEnabled` and the observed connection behaviour disagreed for a
   while. Treat a successful IAM connection, not the flag, as the signal that it is live.

> The console's Modify screen calls the same `ModifyDBCluster` API, so these timings apply to
> either route. Aurora is cluster-level; non-Aurora RDS is instance-level and was not tested.
> Note the default is the **next maintenance window** unless you explicitly apply immediately.

## 15. Least privilege: a wildcard shortcut, and its correction

Worth recording because the reasoning was wrong in an instructive way.

While building the Terraform principal's policy, repeated single-action denials
(`ec2:DescribeVpcAttribute`, then another, then another) were resolved by collapsing the
reads into `ec2:Describe*`, `rds:Describe*`, `iam:Get*`, `iam:List*`, and later `s3:Get*`
and `s3:List*`. The justification at the time was "read-only actions cannot escalate".

**That justification does not hold.** Read access is not harmless access:

| Wildcard used | What it actually granted |
|---|---|
| `s3:Get*` on `Resource: "*"` | Read of **every object in every bucket in the account** — a data-exfiltration path |
| `iam:Get*` / `iam:List*` on `"*"` | Complete reconnaissance of roles, policies, trust relationships and attachments |
| `ec2:Describe*` | Broad infrastructure inventory beyond anything the config touches |

The policy was rewritten with **zero wildcard actions** and with resource scoping wherever
the service supports it (S3 to `iam-auth-poc-*` buckets, IAM writes to project roles and
policies, Lambda to project functions, Secrets Manager to `rds!*`, plus
`iam:PassedToService` and `iam:AWSServiceName` conditions).

**Verified:** `terraform plan` completes with exit 0, no drift and no `AccessDenied`, on the
enumerated-only policy. Plan exercises the provider's read paths, which is exactly where the
Describe calls live.

Two constraints this surfaced:

- **Enumerating costs iterations** — each missing action is one failed apply. That pressure
  is what produced the wildcard shortcut in the first place. Running `terraform plan` after
  tightening surfaces most gaps cheaply, without changing infrastructure.
- **Managed policies cap at 6,144 characters — and this was reached.** The enumerated policy
  is ~6,026. Adding EC2 instance permissions for §17 exceeded the limit, and the fix was a
  second managed policy on the same principal rather than a broader first one. The cap is a
  prompt to split, not a reason to widen.

### 15.1 The same trap in a different resource

The security group carrying Aurora's ingress uses inline `ingress` blocks, which are
**authoritative**: Terraform deletes any rule it does not see there. A separate
`aws_security_group_rule` added to let an EC2 instance reach the database was created, then
silently removed by the next unrelated apply.

The symptom was a **connection timeout** from the instance, which reads like an auth or
network-path problem. The cause was that the rule no longer existed. This is the same shape
as `managed_policy_arns` vs `aws_iam_role_policy_attachment`, already documented one page
earlier — and it was still walked into. Both are now covered in
[Terraform for existing infrastructure](09-terraform-existing-infra.md#the-authoritative-block-trap-it-is-not-just-iam).

Guidance is in [AWS setup](02-aws-setup.md#do-not-wildcard-read-only-actions).

## 16. Not tested

- **Databricks classic compute / instance profile.** Fully built and registered in the
  workspace, but this is a Free Edition workspace (serverless-only, 0 node types), so it
  cannot be exercised without a Premium workspace.
Everything originally on this list has now been measured, except one item that is blocked
by the environment rather than by effort:

- **Databricks classic compute / instance profile — BLOCKED, not merely untested.** The
  AWS side is fully built, registered in the workspace, and verified (role trust,
  `rds-db:connect`, instance profile association, `iam:PassRole`). It cannot be exercised
  because this is a Databricks **Free Edition** workspace, which is serverless-only and
  reports **0 classic node types**. No amount of further testing reaches it; it needs a
  Premium/Enterprise workspace. The serverless path was tested instead and works (§1, §2).

- **Spark's built-in JDBC datasource (`spark.read.jdbc`) with IAM tokens — NOT TESTED.** The
  hazard is structural: the token is a static string in the JDBC options, serialised to
  executors, unable to refresh, so a long job whose executors connect late would fail with
  `1045`. The documented remedy is the `org.apache.spark.sql.jdbc.JdbcConnectionProvider`
  SPI (Spark 3.1+), which mints credentials per connection. Treat as untested guidance.
  The `mapInPandas` pattern in §12 sidesteps the problem entirely and **was** verified.

Genuine remaining limits of this evidence:

- **Duration.** Rotation was exercised over minutes, not the ~96 rotations a day-long
  service would perform, so multi-day pool behaviour is extrapolated from the mechanism
  rather than observed.
- **Scale.** The ceiling was measured at `max_capacity = 1` ACU (90 connections). Behaviour
  at higher ACU is expected to scale but was not measured.
- **Failover count.** One failover was performed. Repeated or concurrent failovers, and
  failover under active write load, were not tested.
- **Regional/AZ failure** beyond a single instance failover.
