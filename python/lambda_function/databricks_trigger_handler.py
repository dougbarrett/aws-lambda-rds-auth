"""
Lambda -> Databricks: trigger a Databricks job from an AWS Lambda function.

THE ASYMMETRY (this is the point of the file)
---------------------------------------------
Every other direction demonstrated in this repo is credential-free:

    Lambda      -> Aurora    execution role signs an RDS auth token
    Databricks  -> Aurora    UC service credential signs an RDS auth token
    Lambda      -> S3/SES    execution role signs the API request
    Databricks  -> S3/Lambda UC service credential signs the API request

In every one of those, AWS IAM is on BOTH ends of the call: the caller gets
credentials from its runtime and the callee is an AWS service that trusts SigV4.
There is nothing to store.

This direction breaks that. Databricks is not an AWS service and does not
authenticate callers with AWS IAM. It authenticates with its own identities:
a personal access token (PAT) or an OAuth service principal (M2M client id +
client secret). Nothing about a Lambda execution role means anything to a
Databricks workspace, so there is no token dance that turns AWS identity into
Databricks identity. A stored secret is unavoidable here. This module keeps it
in AWS Secrets Manager, which is the best available answer -- IAM then controls
who may READ the secret -- but that is damage control, not elimination. Be
honest about it rather than describing this path as "IAM-based".

Concretely, what IAM still buys you:
  - secretsmanager:GetSecretValue on exactly one secret ARN, scoped to this
    function's execution role.
  - CloudTrail records every read of that secret.
  - Rotation of the Databricks credential is an AWS-side operation.
What IAM does NOT buy you: authentication to Databricks. The secret is real,
it is long-lived (a PAT) or medium-lived (an OAuth client secret), and if it
leaks the AWS side cannot revoke it -- only Databricks can.

THE SECURE-BY-DEFAULT ALTERNATIVE
---------------------------------
If the goal is merely "run a Databricks job on a schedule", do not build this.
Databricks' own scheduler (a job schedule, or a file-arrival / table-update
trigger) runs the job from inside the workspace, as the job owner or a
workspace service principal. No outbound AWS->Databricks call happens, so no
Databricks credential ever leaves the workspace and there is no secret for AWS
to hold. That removes this entire class of risk for free.

Reach for this handler only when the trigger genuinely originates in AWS and
cannot be expressed as a Databricks trigger -- for example an S3 event or an
SQS message that must start a run immediately, with AWS-side data in the run
parameters. Note that "a file landed in S3" often IS expressible as a
Databricks file-arrival trigger, so check that first.

If you do need this direction, prefer an OAuth service principal (M2M) over a
PAT: the client secret can be rotated and scoped to a service principal that
owns nothing but the job, whereas a PAT carries a human user's full workspace
authority and typically outlives the person's memory of creating it.

NOT EXERCISED IN THIS PROJECT
-----------------------------
This module is written against the documented Databricks Jobs 2.2 and OIDC
endpoints. The OAuth M2M exchange in particular was NOT run against a live
workspace here -- the workspace used for this project is Free Edition and was
driven with a PAT. Treat the OAuth code path as reviewed-but-unverified.

CONFIGURATION
-------------
    DATABRICKS_HOST        workspace URL, e.g. https://dbc-xxxx.cloud.databricks.com
                           must be https -- the credential rides in a header
    DATABRICKS_SECRET_ID   Secrets Manager secret name or ARN holding the credential
    DATABRICKS_JOB_ID      optional default job id for the run-now path
    DATABRICKS_SECRET_REGION  optional, defaults to AWS_REGION (the function's own)
    DATABRICKS_HTTP_TIMEOUT_SECONDS  optional, default 30

The secret may be any of these three shapes:
    "dapi..."                                        raw PAT string
    {"token": "dapi..."}                             PAT as JSON
    {"client_id": "...", "client_secret": "..."}     OAuth M2M  <- recommended

NETWORKING
----------
The workspace URL is reached over the public internet. The Aurora handler in
this same directory is VPC-attached (it has to be, to reach the cluster), and a
VPC-attached Lambda has NO route to the internet unless its subnet has a NAT
gateway or a Databricks PrivateLink endpoint. If this handler shares that VPC
configuration and neither exists, the call will hang until the HTTP timeout.

Standard library + boto3 only, so this needs no packaging beyond the Lambda
runtime's own boto3.
"""

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3

DATABRICKS_HOST = os.environ["DATABRICKS_HOST"].strip().rstrip("/")
if "://" not in DATABRICKS_HOST:
    DATABRICKS_HOST = "https://" + DATABRICKS_HOST
if not DATABRICKS_HOST.startswith("https://"):
    # Refuse rather than downgrade. Every request this module makes carries a
    # Databricks bearer token (or HTTP Basic client credentials) in a header; over
    # plain http those cross the wire in cleartext. Testing that "http://" is
    # rejected here is a check that can actually fail, unlike a warning nobody reads.
    raise ValueError(
        f"DATABRICKS_HOST must be https (got {DATABRICKS_HOST!r}); "
        "the workspace credential is sent as a request header and must not travel in cleartext"
    )

DATABRICKS_SECRET_ID = os.environ["DATABRICKS_SECRET_ID"]
DEFAULT_JOB_ID = os.environ.get("DATABRICKS_JOB_ID")
HTTP_TIMEOUT_SECONDS = float(os.environ.get("DATABRICKS_HTTP_TIMEOUT_SECONDS", "30"))

# The secret is nearly always in the function's own region; allow an override for
# the cross-region case rather than hardcoding either.
SECRET_REGION = os.environ.get("DATABRICKS_SECRET_REGION") or os.environ.get("AWS_REGION")

# Refresh an OAuth token this many seconds before it actually expires, so a run
# that starts just under the wire does not race the expiry.
_TOKEN_EXPIRY_SKEW_SECONDS = 60


class DatabricksApiError(RuntimeError):
    """Non-2xx from the Databricks REST API.

    Carries the status and the response body, never the request headers -- the
    bearer token lives in the headers and must not travel into logs or into a
    Step Functions error payload.
    """

    def __init__(self, status, path, body):
        self.status = status
        self.path = path
        self.body = body
        super().__init__(f"Databricks API {path} returned HTTP {status}: {body}")


# --------------------------------------------------------------------------
# Secret redaction
# --------------------------------------------------------------------------
# Defence in depth: we never deliberately put a credential into a message, but a
# misconfigured proxy or an error page that echoes the request could. Every
# outbound error string goes through _scrub() first.
_SECRET_VALUES = set()
_SECRET_VALUES_LOCK = threading.Lock()


def _register_secret_value(value):
    # Short strings would turn _scrub into a mangler; a real credential is long.
    if isinstance(value, str) and len(value) >= 12:
        with _SECRET_VALUES_LOCK:
            _SECRET_VALUES.add(value)


def _scrub(text):
    if not text:
        return text
    with _SECRET_VALUES_LOCK:
        values = tuple(_SECRET_VALUES)
    for value in values:
        text = text.replace(value, "[REDACTED]")
    return text


# --------------------------------------------------------------------------
# Credential load -- module scope, so it is paid once per cold start
# --------------------------------------------------------------------------
# Same lesson as the boto3 client cache in iam_mysql_auth/connector.py: measured
# elsewhere in this project, building a fresh Session/client per call cost ~409ms
# (credential resolution dominates) against 0.249ms for a cached client. A
# GetSecretValue call is a network round trip on top of that. Doing both at
# import time means every warm invocation pays zero. It also fails the INIT
# phase loudly on a missing or malformed secret, which is what you want -- the
# same fail-fast style as handler.py reading os.environ at module scope.
_SECRETS_CLIENT = boto3.client("secretsmanager", region_name=SECRET_REGION)


def _load_credential():
    """Read the secret once and classify it. Returns ("pat", token) or
    ("oauth", (client_id, client_secret)).

    The raw payload is parsed and discarded here; it is never returned, logged,
    or attached to an exception. Parse failures report the shape we expected,
    not the bytes we got.
    """
    response = _SECRETS_CLIENT.get_secret_value(SecretId=DATABRICKS_SECRET_ID)
    if "SecretString" in response:
        raw = response["SecretString"]
    else:
        raw = base64.b64decode(response["SecretBinary"]).decode("utf-8")
    raw = raw.strip()

    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None

    if isinstance(parsed, dict):
        client_id = parsed.get("client_id")
        client_secret = parsed.get("client_secret")
        # OAuth wins when both shapes are present: if someone stored both, the
        # service principal is the one we want to use.
        if client_id and client_secret:
            _register_secret_value(client_secret)
            return "oauth", (client_id, client_secret)

        token = parsed.get("token") or parsed.get("pat") or parsed.get("access_token")
        if token:
            _register_secret_value(token)
            return "pat", token

        raise ValueError(
            f"Secret {DATABRICKS_SECRET_ID} is JSON but has none of the expected keys: "
            "'token' (PAT) or 'client_id' + 'client_secret' (OAuth M2M)"
        )

    if raw:
        # Bare string in the secret: treat it as a PAT.
        _register_secret_value(raw)
        return "pat", raw

    raise ValueError(f"Secret {DATABRICKS_SECRET_ID} is empty")


_AUTH_MODE, _CREDENTIAL = _load_credential()

# OAuth access tokens are short-lived (typically 1h), so they are cached in the
# execution environment and reused across warm invocations, exactly like the
# boto3 client above. A PAT needs no cache -- it IS the bearer token, which is
# precisely what makes it the worse option.
_TOKEN_CACHE = {"token": None, "expires_at": 0.0}
_TOKEN_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse to follow redirects.

    This is a credential-leak fix, not a style preference. urllib's default
    HTTPRedirectHandler.redirect_request (checked against CPython 3.12, the Lambda
    runtime here) copies EVERY request header except content-length/content-type
    onto the redirect target -- including Authorization. So a 301/302/303 from a
    mistyped, stale, or hijacked DATABRICKS_HOST would hand our Databricks bearer
    token, or the Basic-encoded OAuth client credentials, to whatever host the
    Location header names, and urlopen would return that host's 200 as if it were
    the workspace's. Returning None here declines the redirect, which makes the
    error chain fall through to HTTPDefaultErrorHandler and raise HTTPError with
    the 3xx code, so the caller sees the redirect instead of silently following it.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirects())


def _request(path, *, data, content_type, extra_headers=None):
    """POST to the workspace and return the decoded JSON body.

    The opener raises HTTPError for >=400 and (see _NoRedirects) for 3xx as well;
    2xx is still asserted explicitly afterwards so no other non-2xx status can be
    mistaken for success.
    """
    url = DATABRICKS_HOST + path
    headers = {"Content-Type": content_type, "User-Agent": "iam-auth-poc-lambda/1.0"}
    if extra_headers:
        headers.update(extra_headers)

    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            status = response.status
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as error:
        # error.read() is the Databricks error envelope (error_code + message).
        # It is worth surfacing -- 401/403 vs INVALID_PARAMETER_VALUE vs
        # RESOURCE_DOES_NOT_EXIST are very different problems -- but it is
        # scrubbed and truncated on the way out. Note that a 401 here is a
        # DATABRICKS permission problem; no amount of AWS IAM will fix it.
        try:
            error_body = error.read().decode("utf-8", "replace")
        finally:
            error.close()
        raise DatabricksApiError(error.code, path, _scrub(error_body)[:1000]) from None
    except urllib.error.URLError as error:
        # Most commonly a VPC-attached Lambda with no NAT route (see module
        # docstring) or a wrong DATABRICKS_HOST.
        raise RuntimeError(
            f"Could not reach {DATABRICKS_HOST} ({_scrub(str(error.reason))}). "
            "Check DATABRICKS_HOST and, if this function is VPC-attached, that the "
            "subnet has a NAT gateway or PrivateLink route to the workspace."
        ) from None

    if not 200 <= status < 300:
        raise DatabricksApiError(status, path, _scrub(body)[:1000])

    return json.loads(body) if body else {}


def _exchange_client_credentials(client_id, client_secret):
    """OAuth M2M: swap a service principal's client id/secret for a short-lived
    bearer token.

    RECOMMENDED over a PAT for production. The client secret can be rotated in
    Databricks and in Secrets Manager independently, the identity is a service
    principal that can be granted CAN_MANAGE_RUN on exactly one job and nothing
    else, and the thing that actually crosses the wire on each API call is a
    ~1h token rather than the long-lived credential itself.

    NOT EXERCISED IN THIS PROJECT: the workspace available here was driven with
    a PAT, so this exchange is written from the documented OIDC endpoint and has
    not been run end to end. Verify it before relying on it.
    """
    form = urllib.parse.urlencode(
        {"grant_type": "client_credentials", "scope": "all-apis"}
    ).encode("utf-8")

    # Client credentials go in the HTTP Basic header rather than the form body so
    # they do not end up in any intermediary's request-body logging.
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    # Register the ENCODED blob too, not just the raw secret: an error page that
    # echoes the Authorization header would show the base64 form, which is
    # trivially reversible but would sail straight through a scrubber that only
    # knows the plaintext.
    _register_secret_value(basic)

    payload = _request(
        "/oidc/v1/token",
        data=form,
        content_type="application/x-www-form-urlencoded",
        extra_headers={"Authorization": f"Basic {basic}"},
    )

    token = payload.get("access_token")
    if not token:
        # Deliberately does not echo the payload: on some error shapes the
        # response body repeats parts of the request.
        raise RuntimeError("OAuth token response contained no access_token")

    _register_secret_value(token)
    expires_in = float(payload.get("expires_in", 3600))
    # Clamp the skew to half the lifetime. Subtracting a flat 60s from a token
    # that Databricks says lives for 60s or less would put expires_at in the past,
    # so every single call would re-exchange -- turning the cache into a guaranteed
    # extra round trip instead of a saved one.
    skew = min(_TOKEN_EXPIRY_SKEW_SECONDS, expires_in / 2.0)
    return token, time.time() + expires_in - skew


def _bearer_token():
    if _AUTH_MODE == "pat":
        return _CREDENTIAL

    client_id, client_secret = _CREDENTIAL
    with _TOKEN_LOCK:
        if _TOKEN_CACHE["token"] and time.time() < _TOKEN_CACHE["expires_at"]:
            return _TOKEN_CACHE["token"]
        token, expires_at = _exchange_client_credentials(client_id, client_secret)
        _TOKEN_CACHE["token"] = token
        _TOKEN_CACHE["expires_at"] = expires_at
        return token


def _jobs_api(path, payload):
    try:
        return _request(
            path,
            data=json.dumps(payload).encode("utf-8"),
            content_type="application/json",
            extra_headers={"Authorization": f"Bearer {_bearer_token()}"},
        )
    except DatabricksApiError as error:
        if error.status == 401 and _AUTH_MODE == "oauth":
            # The cached token was rejected -- revoked service principal, rotated
            # client secret, or a clock that let a dead token look live. Drop it so
            # the next invocation on this warm container re-exchanges instead of
            # replaying a token that is now guaranteed to fail until its own expiry.
            with _TOKEN_LOCK:
                _TOKEN_CACHE["token"] = None
                _TOKEN_CACHE["expires_at"] = 0.0
        # Re-raise either way. Retrying here would mask a genuine Databricks
        # permission problem (a 401 from a service principal that was never granted
        # CAN_MANAGE_RUN looks identical) behind a second identical failure.
        raise


# --------------------------------------------------------------------------
# The two ways to start a run
# --------------------------------------------------------------------------
def _run_now(event):
    """Start an EXISTING job. The job definition (tasks, compute, permissions,
    notifications) lives in the workspace; AWS supplies only parameters. This is
    the shape to prefer -- it keeps the workspace as the source of truth and
    keeps the AWS-side payload trivially small.
    """
    job_id = event.get("job_id", DEFAULT_JOB_ID)
    if job_id is None:
        raise ValueError("run_now requires 'job_id' in the event or DATABRICKS_JOB_ID in the environment")

    payload = {"job_id": int(job_id)}

    # Parameter style depends on how the job is defined: job_parameters for
    # job-level parameters, notebook_params/python_named_params for task-level.
    # Pass through whichever the caller supplies instead of guessing.
    for key in ("job_parameters", "notebook_params", "python_params",
                "python_named_params", "jar_params", "spark_submit_params"):
        if key in event:
            payload[key] = event[key]

    # An idempotency token makes a retried Lambda invocation (SQS redrive,
    # EventBridge retry, Step Functions catch) return the SAME run instead of
    # starting a duplicate. Worth setting to something derived from the source
    # event id.
    if event.get("idempotency_token"):
        payload["idempotency_token"] = event["idempotency_token"]

    return _jobs_api("/api/2.2/jobs/run-now", payload)


def _runs_submit(event):
    """Start a ONE-OFF run that has no saved job definition.

    Useful when the work itself is defined by the AWS-side event, but note the
    tradeoff: the task spec now lives in the Lambda payload, so the workspace no
    longer owns the definition of what runs. Omitting a compute spec runs the
    task on serverless, which is the only option in the workspace used here.
    """
    if "tasks" in event:
        tasks = event["tasks"]  # full passthrough for anything this helper does not model
    else:
        notebook_path = event.get("notebook_path")
        if not notebook_path:
            raise ValueError("submit requires either 'tasks' or 'notebook_path' in the event")
        task = {
            "task_key": event.get("task_key", "lambda_triggered_task"),
            "notebook_task": {
                "notebook_path": notebook_path,
                "base_parameters": event.get("base_parameters", {}),
            },
        }
        # Only attach compute when explicitly asked for; no compute block means
        # serverless.
        if event.get("existing_cluster_id"):
            task["existing_cluster_id"] = event["existing_cluster_id"]
        tasks = [task]

    payload = {"run_name": event.get("run_name", "lambda-triggered-run"), "tasks": tasks}
    if event.get("idempotency_token"):
        payload["idempotency_token"] = event["idempotency_token"]

    return _jobs_api("/api/2.2/jobs/runs/submit", payload)


def handler(event, context):
    """Trigger a Databricks job run and return its run_id.

    action=run_now (default when a job_id is available) starts an existing job.
    action=submit starts a one-off notebook task.

    This is fire-and-forget on purpose: it returns as soon as Databricks accepts
    the run. Do NOT poll for completion inside the Lambda -- you would be paying
    Lambda duration to watch a job that can run for hours. Poll from Step
    Functions, or have the Databricks job report its own completion.

    Bad input and API failures RAISE rather than returning a 200 with an error
    body, so the invoker (Step Functions, EventBridge, SQS redrive) sees a
    genuine failure and can retry. Errors never carry the bearer token.
    """
    event = event or {}

    action = event.get("action")
    if not action:
        action = "run_now" if (event.get("job_id") or DEFAULT_JOB_ID) else "submit"

    if action == "run_now":
        result = _run_now(event)
    elif action == "submit":
        result = _runs_submit(event)
    else:
        raise ValueError(f"unknown action {action!r}; expected 'run_now' or 'submit'")

    run_id = result.get("run_id")
    if run_id is None:
        # Without this, a 2xx carrying an unexpected body -- an SSO login page from
        # a host that is not the workspace, a future API revision, an empty 204 --
        # would be reported below as statusCode 200 with "run_id": null. That is a
        # success claim that cannot fail, which is worse than no claim at all: the
        # whole point of this handler is that the run STARTED. Only a body that
        # actually names a run counts as one.
        raise RuntimeError(
            f"Databricks accepted the {action} request but returned no run_id; "
            f"response keys were {sorted(result)}. Nothing can be assumed to have started."
        )

    # Log the run identity and the auth MODE -- never the credential. Knowing
    # whether a cold start used the PAT branch or the OAuth branch is the one
    # piece of auth information worth having in CloudWatch.
    print(f"triggered databricks run action={action} run_id={run_id} auth_mode={_AUTH_MODE}")

    return {
        "statusCode": 200,
        "body": json.dumps({
            "action": action,
            "run_id": run_id,
            "number_in_job": result.get("number_in_job"),
            "auth_mode": _AUTH_MODE,
            # The honest label for this direction, carried in the response so it
            # shows up in whatever consumes it.
            "credential_source": f"aws secretsmanager: {DATABRICKS_SECRET_ID}",
        }),
    }
