# Beyond RDS: S3, Lambda, SES, and the reverse direction

The rest of this guide is about Aurora, because Aurora is the hard case. This page is about
everything else you probably want the same role to do — put an object in S3, invoke a Lambda,
send an email — plus the one direction that IAM genuinely cannot solve.

## The insight: the pattern has two separable halves

Everything in this repo is really two things stacked on each other:

| Half | What it does | Service-specific? |
|---|---|---|
| 1. Credential acquisition | A Lambda execution role, an EC2 instance profile, a Unity Catalog service credential, or a locally assumed role puts AWS credentials in the process | **No.** Identical for every AWS service |
| 2. The RDS token dance | `generate_db_auth_token(...)` produces a SigV4 presigned URL that you pass as the MySQL **password** | **Yes.** Unique to RDS/Aurora |

Half 1 is most of the work — the roles, the trust policies, the Unity Catalog credential, the
`iam:PassRole`, the security groups. Half 2 is two lines of Python.

For S3, invoking Lambda, and the SES API, **there is no half 2**. You take the same session
you already have and call the client:

```
                                    ┌─> session.client("s3").put_object(...)
credentials from the ambient        ├─> session.client("lambda").invoke(...)
environment  ->  boto3.Session()  ──┼─> session.client("sesv2").send_email(...)
(role / instance profile /          │
 UC service credential / profile)   └─> session.client("rds").generate_db_auth_token(...)
                                            └─> hand it to pymysql as the password   <- extra step
```

So the practical conclusion is: **these services are strictly simpler than what the rest of
this guide covers.** If you have done the Aurora migration, you have already paid for them.
Once the credentials are in the runtime, the only per-service work left is writing an IAM
policy that is narrow enough.

There is exactly one exception, and it is the reason this page exists: **SES over SMTP cannot
be made credential-free at all.** See [SES](#ses-the-one-that-cannot-be-made-credential-free).

## 1. What changes per service

| Service | Needs a token dance? | What you call | Gotchas |
|---|---|---|---|
| **RDS / Aurora MySQL** | **Yes** — sign a token, use it as the password | `rds.generate_db_auth_token()` then `pymysql.connect(password=token)` | TLS mandatory; DB user must be mapped to `AWSAuthenticationPlugin`; token declares 15 min and is checked only at connect; `1045` is ambiguous between an expired token and a missing `rds-db:connect` |
| **S3** | No | `s3.put_object` / `get_object` / `list_objects_v2` | Bucket and object ARNs are **two different resources**; `s3:ListBucket` on `arn:...:bucket/*` never matches anything; SSE-KMS needs `kms:GenerateDataKey` on top of the S3 actions |
| **Lambda (invoking one)** | No | `lambda.invoke(FunctionName=..., Payload=...)` | A handler exception still returns HTTP 200 — the signal is `FunctionError`; the response `Payload` is a `StreamingBody`, so it must be `.read()` (once — the stream is not rewindable) and then decoded, twice over if the handler returns an API-Gateway-shaped body; botocore's default 60 s read timeout is shorter than Lambda's 15 min maximum |
| **SES API** | No | `sesv2.send_email` (or `ses.send_email` / `send_raw_email`) — SigV4 over HTTPS | Identities are per region; sandbox requires **both** sender and recipient verified; scope `ses:SendEmail` to the identity ARN rather than `"*"` |
| **SES SMTP** | **N/A — impossible** | SMTP `AUTH LOGIN` on 587/465 with a derived SMTP password | The SMTP password is derived from an IAM **user's** long-lived secret access key. It **cannot be derived from temporary credentials.** This path always requires a stored secret |

Everything in the "No" rows is the same session, the same client-caching rule, and the same
credential chain as the Aurora code — see [Python migration](04-python-migration.md).

## 2. S3

Nothing about S3 is special. The one thing worth doing properly is the policy.

```python
import os

import boto3

REGION = os.environ["AWS_REGION"]
BUCKET = os.environ["DEMO_BUCKET"]  # never hardcode a bucket name; read it from config

# Module scope, for the same reason the RDS client is cached in python/iam_mysql_auth/:
# constructing a Session/client resolves credentials, and for an assume-role profile that
# is an STS call (~409 ms measured). Signing an already-built client's request is 0.08 ms.
# Build one client per process and reuse it. It refreshes its own credentials.
_S3 = boto3.client("s3", region_name=REGION)


def write_then_read(key: str, body: bytes) -> bytes:
    _S3.put_object(Bucket=BUCKET, Key=key, Body=body)
    return _S3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
```

If credentials come from somewhere other than the default chain — an assumed-role profile
locally, or a Unity Catalog service credential on Databricks — build the client from that
session instead. Only the first line changes:

```python
session = boto3.Session(profile_name=os.environ["AWS_PROFILE"])
# on Databricks serverless:
# session = boto3.Session(
#     botocore_session=dbutils.credentials.getServiceCredentialsProvider(CREDENTIAL_NAME))
_S3 = session.client("s3", region_name=REGION)
```

That is the whole S3 story. No token, no expiry to reason about, no TLS trust store to ship.

### Scope the policy to the bucket, not `s3:*`

`s3:*` on `"*"` is the default that people reach for and it is worth resisting, because the
alternative is four lines longer:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
      "Resource": "arn:aws:s3:::<bucket-name>"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::<bucket-name>/<prefix>/*"
    }
  ]
}
```

Two rules explain most S3 `AccessDenied` confusion:

- **Bucket-level actions take the bucket ARN; object-level actions take the object ARN.**
  `s3:ListBucket` written against `arn:aws:s3:::bucket/*` matches nothing, so listing fails
  while `GetObject` on a known key works — a failure shape that looks like a bug in the code.
- **Narrowing to a prefix is free.** `.../raw/*` costs nothing more to write than `.../*` and
  turns "this role can read the bucket" into "this role can read its own directory".

The Terraform in this repo does exactly that, in `terraform/extras.tf`
(`aws_iam_policy.s3_demo`): one statement for the bucket ARN, one for `${bucket}/*`. The same
policy is attached to the Lambda role, the local client role, and the Databricks role — one
policy, three consumers, because the policy describes the *resource*, not the runtime.

## 3. Invoking Lambda

Also no token dance. The only subtleties are error handling and timeouts.

```python
import json
import os

import boto3
from botocore.config import Config

REGION = os.environ["AWS_REGION"]
FUNCTION_NAME = os.environ["DEMO_LAMBDA_NAME"]  # from terraform output, not a literal

# botocore's default read timeout is 60 s, but a synchronous invoke can legitimately run
# for up to 15 minutes; a client-side timeout does NOT stop the function, it just loses the
# response. Retries are disabled because an invoke that timed out may still be running, and
# a retry would run the handler a second time.
_LAMBDA = boto3.client(
    "lambda",
    region_name=REGION,
    config=Config(read_timeout=905, connect_timeout=10, retries={"max_attempts": 0}),
)


def invoke(payload: dict) -> dict:
    response = _LAMBDA.invoke(
        FunctionName=FUNCTION_NAME,
        # "Event" is fire-and-forget: it returns StatusCode 202 with an EMPTY Payload,
        # so everything below (which assumes a body) only applies to RequestResponse.
        InvocationType="RequestResponse",
        Payload=json.dumps(payload).encode(),
    )

    # A handler that raised still comes back as HTTP 200 with StatusCode 200. The only
    # signal that the invocation failed is the FunctionError header.
    # response["Payload"] is a StreamingBody, not bytes: read it exactly once (it cannot
    # be rewound) and only in the branch that is going to use it.
    if "FunctionError" in response:
        raise RuntimeError(
            f"{response['FunctionError']}: {response['Payload'].read().decode()[:500]}"
        )

    result = json.loads(response["Payload"].read())
    # The demo handler returns an API-Gateway-shaped envelope, so the useful part is a JSON
    # string inside a JSON object. Two decodes, not one.
    return json.loads(result["body"]) if isinstance(result.get("body"), str) else result
```

Scope the invoke permission to one function ARN, not `"*"`:

```json
{
  "Effect": "Allow",
  "Action": "lambda:InvokeFunction",
  "Resource": "arn:aws:lambda:<region>:<account-id>:function:<function-name>"
}
```

### Chained credentials: each hop has its own identity

Invoking a Lambda that itself talks to Aurora produces a chain where **no single principal
holds all the permissions**:

```
caller                          Lambda                        Aurora
(assumed role, UC service       execution role                iam_demo_user
 credential, another Lambda)
        │                              │                            │
        │ lambda:InvokeFunction        │ rds-db:connect             │
        │ on ONE function ARN          │ on ONE dbuser ARN          │
        └──────────────────────────────┴────────────────────────────┘
             caller has NO database permission at all
```

Read that diagram as the *target* shape, not as a description of this repo. The demo roles
here deliberately break it: `terraform/iam.tf` attaches `rds-db:connect` to the Databricks
role and to the local client role as well, because the tests need to reach Aurora directly
in order to *verify* what the Lambda wrote. A production caller that only ever needs a
result would not get that grant. Check the attachments, not the prose, before quoting this
as least privilege.

This is worth doing deliberately, not just accepting as a side effect:

- **Each hop is authorized independently.** The caller is granted the right to *ask for a
  result*, not the right to *read the database*. Revoking database access from the caller is
  a no-op because it never had it.
- **The blast radius of a leaked caller credential is the function's contract**, which you
  control — `{"action": "read", "run_id": ...}` — rather than arbitrary SQL.
- **The Lambda's execution role is the only place `rds-db:connect` appears**, so the
  database-side grant has exactly one consumer to audit.

The tradeoff, stated plainly: **the database sees the Lambda, not the caller.**
`CURRENT_USER()` and any DB-side audit log show `iam_demo_user` connecting from the Lambda's
ENI regardless of who invoked it. If you need caller attribution at the data layer, pass a
correlation id in the payload and write it into the row — the demo handler's `run_id` field
exists for exactly this reason. Do not try to recover the caller's identity from the database
side; it is not there.

## 4. SES: the one that cannot be made credential-free

This is the section that changes plans.

### SMTP credentials cannot come from a role

SES SMTP authentication uses a username and password derived from an IAM **user's** access
key: the SMTP password is an HMAC derivation over the user's long-lived secret access key.

**That derivation has no place to put a session token.** Temporary credentials from STS —
which is what a role gives you, in every runtime this guide covers — are only valid when
presented together with their session token. So there is no way to turn a Lambda execution
role, an EC2 instance profile, or a Unity Catalog service credential into a working SMTP
password. It is not a configuration problem or a permissions problem; the credential format
cannot express it.

The consequence is blunt: **if your application sends mail over SMTP, "replace the stored
secret with a role" is not achievable.** You must keep a long-lived IAM user access key
somewhere. The only way out is to stop using SMTP.

### The SES API does work with roles

`SendEmail` / `SendRawEmail` are ordinary SigV4-signed HTTPS calls, identical in shape to S3
or Lambda. Temporary credentials work fine.

```python
import os

import boto3

REGION = os.environ["AWS_REGION"]
SENDER = os.environ["SES_SENDER"]  # must be a verified identity in THIS region

_SES = boto3.client("sesv2", region_name=REGION)


def send(recipient: str, subject: str, text: str) -> str:
    response = _SES.send_email(
        FromEmailAddress=SENDER,
        Destination={"ToAddresses": [recipient]},
        Content={
            "Simple": {
                "Subject": {"Data": subject},
                "Body": {"Text": {"Data": text}},
            }
        },
    )
    return response["MessageId"]
```

The v1 client (`boto3.client("ses")`, `send_email` / `send_raw_email`) works the same way and
takes the same IAM actions. Use `send_raw_email` (v1) or `Content={"Raw": ...}` (v2) when you
need to hand SES a MIME message you built yourself — that is the drop-in shape for code that
was previously assembling MIME for SMTP.

| | SES SMTP | SES API |
|---|---|---|
| Wire protocol | SMTP `AUTH LOGIN`, port 587/465 | HTTPS, SigV4 |
| Credential | SMTP username + password derived from an IAM **user** access key | whatever the ambient role already provides |
| Works with temporary credentials | **No** | **Yes** |
| Where the secret lives | config or a vault, permanently | nowhere |
| Rotation | you own it | none to own |
| Cost to adopt | zero — change host/port | an application change: replace the transport |
| IAM action | `ses:SendRawEmail` (as the IAM user) | `ses:SendEmail` / `ses:SendRawEmail` (as the role) |

### The migration framing

Because SMTP-to-API is an *application* change, it is a prerequisite, not a cleanup task.
Sequence it that way:

1. **Inventory the senders.** Anything holding SMTP credentials — the app, a cron job, a
   third-party form handler, a monitoring tool. Each one is a separate decision; some
   third-party tools only speak SMTP and will keep needing an IAM user.
2. **Replace the transport.** Most mailer layers have an SES API backend (boto3 directly,
   `@aws-sdk/client-sesv2` in Node, `AmazonSimpleEmailServiceV2Client` in .NET). If your code
   already builds MIME, `SendRawEmail` accepts it unchanged.
3. **Grant `ses:SendEmail` to the role** that runs the code, scoped to the identity:

   ```json
   {
     "Effect": "Allow",
     "Action": ["ses:SendEmail", "ses:SendRawEmail"],
     "Resource": "arn:aws:ses:<region>:<account-id>:identity/<domain-or-address>",
     "Condition": {"StringEquals": {"ses:FromAddress": "<from-address>"}}
   }
   ```

   The policy in `terraform/extras.tf` uses `Resource: "*"` for demo simplicity; in
   production, scope it. Unscoped `ses:SendEmail` lets a compromised role send as **any**
   verified identity in the account, which is a phishing primitive with your domain's
   reputation attached.
4. **Verify in a lower environment**, then cut over.
5. **Delete the IAM user and its access keys.** This is the step that actually removes the
   secret; until it happens, the migration has added a code path rather than removed a
   credential. Check CloudTrail for use of the old key before deleting.

Only step 5 realises the security benefit. Steps 1–4 are the price.

### Sandbox: an operational note, not a security one

A new SES account is in the **sandbox**, per region. In the sandbox:

- **Both the sender and the recipient must be verified identities.** Sending to an
  unverified address fails, so an end-to-end test needs a verified mailbox on both ends.
- Quotas are 200 messages per 24 hours and 1 message per second.
- Verification is **per region**. An identity verified in `us-east-1` does not exist in
  `us-east-2`.

Check status before assuming a send failure is an IAM problem:

```bash
aws ses get-identity-verification-attributes \
  --region "$AWS_REGION" --identities "$SES_SENDER"
```

`Pending` means the verification email has been sent and not yet clicked. That produces a
send failure that has nothing to do with credentials — worth ruling out first, in the same
spirit as "connection timeouts are never an IAM problem" in
[troubleshooting](06-troubleshooting.md).

This is also why `scripts/test_multi_service.py` checks verification *before* it sends and
reports `skipped_identity_not_verified` rather than sending blind. A skipped send is
recorded as skipped, never rolled into the "reached" list — a suite that reports a send it
never made proves nothing about whether SigV4 credentials work against SES.

Sandbox limits do not affect anything on this page's *credential* argument. The API works
with roles in the sandbox exactly as it does in production. Production access was not
requested for this project, so nothing here claims to have been exercised at production
sending rates.

## 5. Databricks reaching AWS services

The Unity Catalog service credential from [Databricks](05-databricks.md) is not
RDS-specific — it is a role assumption. Anything you attach to that role becomes available
to the notebook.

### One credential, one role, many policies

```
UC SERVICE credential  ──assumes──>  one IAM role  ──has──>  rds-db:connect      (one dbuser ARN)
   (named, per workspace)                                     ListBucket/Get/Put/DeleteObject
                                                                                 (ONE bucket)
                                                              lambda:InvokeFunction
                                                                                 (ONE function)
```

Not `s3:*`, and not SES: the Databricks role in `terraform/extras.tf` gets exactly the two
policies above. `ses_send` is attached to the Lambda role and the local client role only,
so a notebook that tries to send mail with this credential gets `AccessDenied` — which is
the correct outcome for a role that has no reason to send mail.

You do not create a credential per service. You attach another policy to the role the
credential already assumes, and the notebook picks it up with no Databricks-side change:

```python
import boto3

# Every environment-specific value is a notebook/job parameter, never a literal:
#   credential_name -> the UC service credential   bucket -> terraform output -raw demo_bucket
#   region          -> terraform output -raw region
#   lambda_name     -> terraform output -raw lambda_function_name
CREDENTIAL = dbutils.widgets.get("credential_name")
REGION = dbutils.widgets.get("region")
BUCKET = dbutils.widgets.get("bucket")
FUNCTION_NAME = dbutils.widgets.get("lambda_name")

# One session; every client below is signed by the assumed role's temporary credentials.
session = boto3.Session(
    botocore_session=dbutils.credentials.getServiceCredentialsProvider(CREDENTIAL)
)

print(session.client("sts").get_caller_identity()["Arn"])  # prove which role you got

s3 = session.client("s3", region_name=REGION)
lam = session.client("lambda", region_name=REGION)

s3.put_object(Bucket=BUCKET, Key=f"{RUN_ID}/from-databricks.json", Body=b"{}")
lam.invoke(FunctionName=FUNCTION_NAME, Payload=b'{"action":"write"}')
```

The runnable version — S3, Lambda and Aurora off one session, with the assertions and the
JSON job output — is `python/databricks_job/multi_service_from_databricks.py`. The
equivalent from a laptop or any other runtime with the default credential chain is
`scripts/test_multi_service.py`.

Print the caller identity first, every time. It is one API call and it converts "permission
denied, somewhere" into "this is the role I am, so check that role's policies".

For bulk *data* access, Unity Catalog external locations and volumes are usually the better
route than hand-rolled `boto3` calls — you get governance and lineage. The service credential
is for the cases external locations do not cover: arbitrary API calls like invoking a Lambda,
sending mail, or minting a database token.

### Driver versus executor

This distinction bites on every service, not just RDS:

| | Driver | Executor |
|---|---|---|
| `dbutils` available | Yes | **No** — it requires the `SparkSession`; capturing it in a closure fails at pickling time with `NO_ACTIVE_SESSION` |
| How it gets credentials | `dbutils.credentials.getServiceCredentialsProvider(...)` | Only what the driver serialises into the closure |
| Verified pattern | fetch the credential | receive **frozen temporary credentials**, build a local `boto3.Session`, sign its own requests |

The verified executor pattern is in `python/databricks_job/spark_executor_token_example.py`
(the RDS variant, where each executor mints its own DB token) and in
`multi_service_from_databricks.py` alongside it (the S3 variant, sketched below — no token
to mint at all):

```python
# Driver: freeze the temporary credentials the service credential produced. AWS is a
# plain dict, so the closure pickles without dragging in the SparkSession.
c = session.get_credentials().get_frozen_credentials()
AWS = {"k": c.access_key, "s": c.secret_key, "t": c.token, "region": REGION}

SCHEMA = "status string, pid long, key string, detail string"

def do_partition(pdf_iter):          # a GENERATOR: mapInPandas yields DataFrames back
    import boto3, pandas as pd
    from pyspark import TaskContext
    pid = TaskContext.get().partitionId()
    rows = sum(len(pdf) for pdf in pdf_iter)   # the input iterator must be drained
    # Executor: rebuild a session from the shipped credentials and call the service.
    s = boto3.Session(aws_access_key_id=AWS["k"], aws_secret_access_key=AWS["s"],
                      aws_session_token=AWS["t"], region_name=AWS["region"])
    key = f"{PREFIX}/part-{pid}.json"          # PREFIX/BUCKET are captured strings
    s.client("s3").put_object(Bucket=BUCKET, Key=key, Body=b"{}")  # S3: done, no further step
    # RDS only: sign a DB token locally, at connect time, on the executor.
    yield pd.DataFrame([{"status": "ok", "pid": pid, "key": key, "detail": f"rows={rows}"}])

# Nothing runs until the result is collected; mapInPandas is lazy, and a function that
# returns None instead of yielding fails here rather than silently doing nothing.
records = df.mapInPandas(do_partition, SCHEMA).toPandas().to_dict("records")
```

Report per-partition failures as a `status` column rather than raising, so one bad
executor does not lose the results of the other three — and then assert on the collected
rows on the driver, which is what makes the stage a test instead of a demo.

**The frozen credentials are real, usable AWS credentials.** They are serialised into the
task closure, travel to every executor, and sit in executor memory unredacted. They are
far better than a long-lived access key — short-lived, scoped to the service credential's
role, revocable by revoking the role — but do not log them, do not persist them, and keep
the role least-privileged, because a heap dump of an executor now contains them.

Two rules fall out of this:

- **Ship credentials, never derived tokens.** The AWS credentials live around an hour; a
  database token declares 15 minutes. Serialising a token risks shipping something already
  stale; serialising credentials lets each executor mint what it needs when it needs it.
  For S3/Lambda/SES there is nothing to mint, so this is even simpler.
- **The shipped credentials still expire.** A stage that starts after the underlying STS
  session lapses will fail with an expired-token error. Long-running jobs should re-fetch on
  the driver rather than reuse a broadcast value indefinitely. (Not measured here — the
  measured executor runs were short.)

And the constraint that shapes the code: **serverless compute forbids RDD APIs.**
`df.rdd.mapPartitions` and `foreachPartition` raise `JVM_ATTRIBUTE_NOT_SUPPORTED`. Use
`mapInPandas` or `mapInArrow`, which is what the example above does.

## 6. The reverse direction: AWS calling Databricks

Everything above is *AWS-to-AWS*, where IAM is the whole answer. The reverse direction — a
Lambda that triggers a Databricks job — is a different problem, and it is worth saying so
plainly instead of implying the pattern generalises.

### The asymmetry

**AWS IAM does not authenticate you to Databricks.** Databricks is a separate identity
provider with its own principals. Its REST API accepts:

- a **personal access token (PAT)** — long-lived, tied to a human user, inherits that user's
  entitlements; or
- an **OAuth service principal (M2M)** — a client id and client secret exchanged for a
  short-lived access token.

Neither is derivable from a Lambda execution role. The Unity Catalog service credential
solves the *Databricks-to-AWS* direction only; there is no mirror-image mechanism that lets
an AWS role prove itself to Databricks. So **this direction requires a stored secret.** Any
document that claims a fully credential-free architecture has not looked at this arrow.

```
Databricks  ──> AWS   : UC service credential assumes an IAM role.  No stored secret.
AWS  ──> Databricks   : PAT or OAuth client secret.                 Stored secret, unavoidable.
```

### What to do about it

You cannot remove the secret, so reduce it:

1. **Use an OAuth service principal, not a PAT.** A PAT is bound to a person — it dies when
   they leave, and it carries their entitlements, which are usually far broader than "run
   this one job". A service principal can be granted `CAN_MANAGE_RUN` on a single job and
   nothing else. The stored value is a client secret exchanged for a short-lived token, so
   the credential actually crossing the wire on each call is not the long-lived one.
2. **Put the client id and secret in Secrets Manager** (or Parameter Store with SecureString),
   and scope the Lambda's `secretsmanager:GetSecretValue` to that one secret ARN. Do not put
   the secret in a Lambda environment variable; environment variables are visible to anyone
   with `lambda:GetFunctionConfiguration`.
3. **Retrieve it at module scope, and cache the access token.** `GetSecretValue` is a network
   call and a billed request; doing it per invocation pays for it on every event. The same
   client-caching argument as everywhere else in this repo applies — see the 409 ms figure in
   [test results](07-test-results.md).
4. **Rotate the client secret** on a schedule. This is the residual operational cost that the
   Aurora side of this project eliminated, and it does not go away here.

The handler shape is in `python/lambda_function/databricks_trigger_handler.py`. Unlike
everything else on this page, **it was not exercised against a live workspace** — the
workspace used here is Free Edition and was driven with a PAT, so the OAuth M2M exchange in
particular is written from the documented OIDC endpoint and reviewed, not run. Verify it
before relying on it.

```python
# Module scope, once per container: fetch the credential and classify it. DATABRICKS_SECRET_ID
# is a Secrets Manager name or ARN; the payload may be a bare PAT string, {"token": ...}, or
# {"client_id": ..., "client_secret": ...} (OAuth M2M, the recommended shape).
_AUTH_MODE, _CREDENTIAL = _load_credential()   # reads DATABRICKS_SECRET_ID, then discards the raw bytes

def _bearer_token():
    # PAT mode: the stored value IS the bearer token, which is exactly what makes it worse.
    # OAuth M2M: exchange client id/secret at <host>/oidc/v1/token with
    # grant_type=client_credentials and scope=all-apis, cached until shortly before expiry.
    # Re-exchanging on every call is a pointless round trip.
    ...

def handler(event, context):
    # POST <host>/api/2.2/jobs/run-now with Authorization: Bearer <token from _bearer_token()>
    ...
```

Two details in that file are the whole security argument, and are easy to lose in a rewrite:

- **Errors never carry the credential.** The API error type carries the status, the path and
  the response *body* — never the request headers, which is where the bearer token lives.
  Every outbound error string additionally passes through a scrubber seeded with the secret
  values, so an upstream error page that echoed the request cannot leak one into CloudWatch
  or into a Step Functions error payload.
- **The log line records the auth *mode*, not the credential.** `auth_mode=oauth` vs
  `auth_mode=pat` is the one piece of auth information worth having; the token is not.

### Consider not needing this direction at all

Before building it, check whether the trigger can live on the Databricks side:

- **Scheduled jobs** cover anything time-based.
- **File arrival triggers** on a Unity Catalog external location backed by S3 cover "run when
  new data lands", which is a large share of the reasons people write a Lambda trigger.
- A job that **polls** a queue or table inverts the arrow entirely.

Any of these turns an AWS-to-Databricks call into a Databricks-to-AWS one, which is the
direction IAM handles with no stored secret. The best fix for the asymmetry is usually to
avoid crossing it.

## Measured results

Generated by `scripts/test_multi_service.py --out results.json` (laptop / any default
credential chain) and `python/databricks_job/multi_service_from_databricks.py` (Databricks
serverless). If the block below is empty, nothing has been run — read it as absent
evidence, not as a passing run.

### One credential source, four services (`scripts/test_multi_service.py`)

A single assumed-role session, no per-service secret anywhere:

| Step | Result |
|---|---|
| Credentials in use | `method=assume-role  key_class=ASIA  temporary=True` |
| S3 | PUT / GET / LIST / DELETE — 397 bytes, sha256 round-tripped exactly; `GET` after `DELETE` raised `NoSuchKey` |
| Lambda invoke | HTTP 200 in 1.785 s; the function reported `db_user=iam_demo_user@%`, `inserted=3` |
| RDS | Read back the **same rows** the Lambda wrote (2 rows, total 351) over a separately authenticated connection, then cleaned up |
| SES | **Sent.** `MessageId 010f019fa6bc482a-…` |

The credential line matters: it is what makes the "no stored secrets" claim falsifiable.
The script inspects the resolved credentials and **fails** if they are long-lived IAM user
keys (`AKIA`, no session token), so the run cannot pass by accident with a static key pair
in the environment.

The Lambda step is a two-hop chain: your role invokes the function, and the function's
**own** execution role authenticates to Aurora. Neither hop shares a credential with the
other, and each is scoped independently.

### Client reuse applies to every service, not just RDS

| Measurement | Value |
|---|---|
| Cached client, per API call | 74.3 ms |
| Fresh `Session` per API call | 747.3 ms (**10.1×** slower) |
| Local SigV4 signing, no network | 0.279 ms |

Both of the first two include a live STS round trip, so they are not comparable to the
0.249 ms cached-client figure quoted in [Python migration](04-python-migration.md) — that
one is local signing with no network, and the 0.279 ms row here is its equivalent. The
lesson generalises: build the client once per process.

### SES delivery caveat

A `MessageId` means SES **accepted** the message for delivery. It is not proof of inbox
delivery, and this test does not verify receipt.

### Databricks serverless reaching three services (`python/databricks_job/multi_service_from_databricks.py`)

Same idea from a Databricks **serverless** job, using one Unity Catalog service credential
and no secret scope. Every check passed:

| Check | Observed |
|---|---|
| Identity is an assumed role | `assumed-role/…-databricks-instance-role/…` |
| S3 round trip | `put=289B get=289B equal=True` |
| S3 delete verified | `head_object -> 404` |
| **S3 credential is scoped, not account-wide** | **`list_buckets -> AccessDenied`** |
| Lambda invoked | `StatusCode=200 FunctionError=none` |
| Aurora sees exactly what the Lambda wrote | `driver rows=2 sum=351 \| lambda rows=2 sum=351` |
| Cleanup left nothing | `deleted=2 leftover=0` |
| Every Spark task wrote its own object | `tasks=4 ok=4 distinct_keys=4` |

The `list_buckets -> AccessDenied` row is deliberate. It is a **positive control on the
policy itself**: the credential can reach the one project bucket and provably cannot
enumerate the account. A grant of `s3:Get*`/`s3:List*` on `Resource: "*"` would have made
that check pass silently in the wrong direction. See
[Do not wildcard read-only actions](02-aws-setup.md#do-not-wildcard-read-only-actions).

The credential chain the job reports, end to end:

```
databricks-serverless -> assumed-role/…-databricks-instance-role   (UC service credential)
lambda                -> its own execution role                    (db user iam_demo_user@%)
aurora                -> rds-db:connect token for iam_demo_user
```

Three hops, three distinct identities, zero stored secrets. Each is scoped independently,
so compromising one does not confer the others.

The executor stage used `mapInPandas` (serverless forbids RDD APIs) with each of 4 tasks
minting its own credentials and writing its own S3 object — the same per-executor pattern
proven for Aurora in [Test results](07-test-results.md) §12.

## Verified, and not

**Infrastructure verified.** `terraform/extras.tf` provisions the scoped policies described
above: an S3 bucket with a two-statement policy (bucket ARN plus `${bucket}/*`),
`lambda:InvokeFunction` on a single function ARN, and `ses:SendEmail` / `ses:SendRawEmail`.
Each policy goes only to the roles that need it — one policy, several consumers, no new
credential mechanism:

| Policy | Lambda execution role | Local client role | Databricks UC role |
|---|---|---|---|
| `s3_demo` (bucket + objects) | yes | yes | yes |
| `invoke_demo_lambda` (one function ARN) | no | yes | yes |
| `ses_send` | yes | yes | **no** |
| `ses_identity_read` | no | yes | no |
| `rds_connect` (from `iam.tf`) | yes | yes | yes |

**SES account state observed.** `ses get-identity-verification-attributes` in `us-east-2`
returned `VerificationStatus: Success` for the sender identity, and `sesv2 get-account`
returned `ProductionAccessEnabled: false` with `Max24HourSend: 200` / `MaxSendRate: 1.0` —
i.e. the quoted sandbox quotas are read from the account, not from documentation. The
account is in the **sandbox**.

**Run-level evidence** — which calls actually executed, from which runtime, and what they
returned — is in the results block above and in [test results](07-test-results.md).

**Not verified, and not claimed:**

| Claim | Status |
|---|---|
| SES **production** access behaviour, sending rates, or deliverability | Not verified. The account is in the sandbox |
| SES SMTP with temporary credentials | Not attempted. It is impossible by construction — the derivation has no session-token field — not merely untested |
| Databricks **classic** compute / instance profiles reaching S3, Lambda or SES | Not verified. The workspace is Free Edition: serverless-only, zero classic node types, no instance profiles |
| `databricks_trigger_handler.py` end to end — the OAuth M2M exchange, `jobs/run-now`, `jobs/runs/submit` | **Not verified.** Written against the documented OIDC and Jobs 2.2 endpoints and reviewed, but not run against a live workspace: the workspace here is Free Edition and was driven with a PAT. Treat that whole section as reviewed-but-unexercised |
| A VPC-attached Lambda actually reaching the workspace URL | Not verified. A VPC-attached function has no route to the internet without a NAT gateway or PrivateLink; the failure mode is a hang until the HTTP timeout |
| `spark.read.jdbc` with IAM tokens | Not verified |
| Non-Aurora RDS engines, MySQL 5.7, PostgreSQL, RDS Proxy | Out of scope, not verified |
| Long-running Spark stages outliving the shipped STS credentials | Not measured. The executor runs here were short |
| Third-party mailer libraries' SES API backends | Named as options, not exercised |

## Related

- [How it works](01-how-it-works.md) — the token mechanics that S3, Lambda and SES do *not* need
- [AWS setup](02-aws-setup.md) — roles, trust policies, and the least-privilege argument these policies follow
- [Python migration](04-python-migration.md) — the client-caching rule every example here reuses
- [Databricks](05-databricks.md) — the Unity Catalog service credential and the executor pattern
- [Troubleshooting](06-troubleshooting.md) — symptom-first lookup, including the "timeouts are never IAM" rule
- [Test results](07-test-results.md) — the measurements quoted on this page
