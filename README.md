# Aurora MySQL IAM authentication — migration guide

Connect to Amazon Aurora MySQL (or RDS MySQL) with **short-lived IAM auth tokens instead of
stored passwords**, from .NET, Python, AWS Lambda, and Databricks — using the same mechanism
in every runtime.

No password in config. No secret in a vault to rotate. No Databricks secret scope.

Everything here was **measured against a live cluster**, not written from documentation. The
numbers, error strings, and failure modes throughout are observations, and anything that was
*not* verified is labelled as such.

## Start here

| Page | What it covers |
|---|---|
| [1. How it works](docs/01-how-it-works.md) | The mechanism: SigV4 token as password, policy shape, token lifetime, why one approach fits every runtime |
| [2. AWS setup](docs/02-aws-setup.md) | Cluster requirements, the IAM-mapped database user, the `rds-db:connect` policy, least privilege |
| [3. .NET migration](docs/03-dotnet-migration.md) | Before/after, the connection-pool leak and the production factory that fixes it |
| [4. Python migration](docs/04-python-migration.md) | Before/after, the shared connector, Lambda specifics, SQLAlchemy pooling |
| [5. Databricks](docs/05-databricks.md) | Serverless vs classic compute, Unity Catalog credentials, networking, Spark executors |
| [6. Troubleshooting](docs/06-troubleshooting.md) | Symptom-first lookup for every failure encountered |
| [7. Test results](docs/07-test-results.md) | The evidence, with an explicit list of what was not proven |
| [8. Console walkthrough](docs/08-console-walkthrough.md) | Enabling IAM auth on an **existing** database without Terraform |
| [9. Terraform for existing infra](docs/09-terraform-existing-infra.md) | Brownfield: import, data sources, and managing only the IAM side of a cluster you do not own |
| [10. Beyond RDS](docs/10-other-aws-services.md) | S3, invoking Lambda, SES (and why SMTP cannot be made credential-free), and the reverse AWS→Databricks direction |

## Greenfield or brownfield?

Most teams arrive here with databases that already exist and already serve traffic.

| Your situation | Start at |
|---|---|
| Building new infrastructure | [2. AWS setup](docs/02-aws-setup.md) |
| Existing database, you use Terraform | [9. Terraform for existing infra](docs/09-terraform-existing-infra.md) |
| Existing database, no Terraform | [8. Console walkthrough](docs/08-console-walkthrough.md) |
| Just changing application code | [3. .NET](docs/03-dotnet-migration.md) / [4. Python](docs/04-python-migration.md) |

Turning IAM auth on for an existing Aurora cluster was measured as an **online change**: no
reboot, no dropped connections, effective about 24 seconds after the API call. It does not
need a maintenance window — but it is not instant either, so do not test it the moment the
apply returns.

## The short version

An IAM auth token is a SigV4-signed string used as the **password**. Every AWS SDK generates
it the same way, so the flow is identical everywhere:

```
generate token (local signing, no API call)  ->  open a TLS connection using it as the password
```

Credentials come from the ambient environment — a Lambda execution role, an EC2 instance
profile, a Unity Catalog service credential, or a locally assumed role — so **no code changes
between runtimes**.

## Three things that will cost you a day if you miss them

1. **`REQUIRE SSL` goes on `CREATE`/`ALTER USER`, not on `GRANT`.** AWS's own documentation
   shows the MySQL 5.7 form `GRANT ... REQUIRE SSL`, which is a syntax error on Aurora
   MySQL 3.x (MySQL 8.0).

2. **A `1045 Access denied` is ambiguous.** An expired token and a missing `rds-db:connect`
   produce byte-identical errors. Token generation *never* fails — it is local signing that
   succeeds for any principal — so the database is the only thing that rejects you. Check
   token age before you start debugging IAM.

3. **Connection timeouts are never an IAM problem.** Every connectivity failure in this
   project was networking: a Lambda outside the VPC, Databricks egress IPs not allowlisted, a
   client timeout shorter than an Aurora resume from zero capacity.

## What is in this repo

```
docs/                       the migration guide (start above)
dotnet/IamAuthMysqlDemo/    .NET client + IamTokenConnectionFactory.cs (production pattern)
dotnet/PoolingTest/         proves the pooling leak and that the factory fixes it
python/iam_mysql_auth/      shared connector used by both Lambda and Databricks
python/lambda_function/     Lambda handler + build script
python/databricks_job/      Databricks job and the verified Spark executor pattern
terraform/                  Aurora, IAM roles, Lambda, security groups
terraform/databricks/       Databricks workspace resources
scripts/                    the test harnesses that produced docs/07-test-results.md
```

The Terraform is a working reference deployment, not a module — read it, take what applies.

## Verified, and not

**Verified end to end** against a live Aurora Serverless v2 cluster: .NET, AWS Lambda (real
deployment, its own execution role), Databricks serverless, and Spark executors each minting
their own token. All four operated on one shared dataset — Lambda wrote rows, Databricks read
them and added its own, .NET read everything.

One credential source was verified reaching **four** services with no per-service secret:
S3, Lambda invoke, Aurora, and SES. The same was proven from a Databricks serverless job,
where a scoping positive-control (`list_buckets -> AccessDenied`) confirms the credential
cannot enumerate the account.

**SES is the exception worth knowing before you plan:** SMTP credentials cannot be derived
from temporary credentials, so the SMTP path **cannot** be made credential-free. Moving to
the SES API is a prerequisite, and that is an application change.

**Not verified**, and labelled throughout: Databricks *classic* compute with an instance
profile (built and verified on the AWS side, but impossible to exercise on a serverless-only
Free Edition workspace), and Spark's built-in `spark.read.jdbc` datasource with IAM tokens.
See [test results](docs/07-test-results.md) for the full list.

## License

MIT — see [LICENSE](LICENSE).
