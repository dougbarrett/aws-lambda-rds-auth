# Additional AWS services reached with the SAME credential mechanism as RDS, to prove the
# pattern generalises. Unlike RDS, none of these need a token dance: you take the same
# boto3/SDK session and call the service client directly.

resource "random_id" "suffix" {
  byte_length = 4
}

resource "aws_s3_bucket" "demo" {
  bucket        = "${var.name_prefix}-demo-${random_id.suffix.hex}"
  force_destroy = true
  tags          = var.tags
}

resource "aws_s3_bucket_public_access_block" "demo" {
  bucket                  = aws_s3_bucket.demo.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# Scoped to this one bucket rather than s3:* on everything.
data "aws_iam_policy_document" "s3_demo" {
  statement {
    effect    = "Allow"
    actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
    resources = [aws_s3_bucket.demo.arn]
  }
  statement {
    effect    = "Allow"
    actions   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.demo.arn}/*"]
  }
}

resource "aws_iam_policy" "s3_demo" {
  name        = "${var.name_prefix}-s3-demo"
  description = "Read/write the demo bucket only"
  policy      = data.aws_iam_policy_document.s3_demo.json
}

# Invoking a specific Lambda, not lambda:InvokeFunction on "*".
data "aws_iam_policy_document" "invoke_demo_lambda" {
  statement {
    effect    = "Allow"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.iam_auth_demo.arn]
  }
}

resource "aws_iam_policy" "invoke_demo_lambda" {
  name        = "${var.name_prefix}-invoke-demo-lambda"
  description = "Invoke the IAM auth demo Lambda"
  policy      = data.aws_iam_policy_document.invoke_demo_lambda.json
}

# SES: the API path (SigV4) works with role credentials. The SMTP interface does NOT --
# SMTP credentials cannot be derived from temporary credentials, which is why this demo
# uses SendEmail rather than SMTP. See docs/10-other-aws-services.md.
data "aws_iam_policy_document" "ses_send" {
  statement {
    effect    = "Allow"
    actions   = ["ses:SendEmail", "ses:SendRawEmail"]
    resources = ["*"]
  }
}

# Read-only, kept separate from the send grant. In the SES sandbox both sender and
# recipient must be verified identities, so a caller needs to check BEFORE sending --
# otherwise the only way to discover an unverified address is to attempt the send and
# read the rejection, which is indistinguishable from a genuine send failure.
data "aws_iam_policy_document" "ses_identity_read" {
  statement {
    effect    = "Allow"
    actions   = ["ses:GetIdentityVerificationAttributes"]
    resources = ["*"]
  }
}

resource "aws_iam_policy" "ses_identity_read" {
  name        = "${var.name_prefix}-ses-identity-read"
  description = "Check SES identity verification status before attempting a send"
  policy      = data.aws_iam_policy_document.ses_identity_read.json
}

resource "aws_iam_policy" "ses_send" {
  name        = "${var.name_prefix}-ses-send"
  description = "Send email through the SES API"
  policy      = data.aws_iam_policy_document.ses_send.json
}

# Databricks (serverless) gets S3 + Lambda-invoke on top of rds-db:connect.
resource "aws_iam_role_policy_attachment" "databricks_s3" {
  role       = aws_iam_role.databricks_instance.name
  policy_arn = aws_iam_policy.s3_demo.arn
}

resource "aws_iam_role_policy_attachment" "databricks_invoke_lambda" {
  role       = aws_iam_role.databricks_instance.name
  policy_arn = aws_iam_policy.invoke_demo_lambda.arn
}

# Lambda gets S3 + SES so it can be driven from Databricks and then fan out.
resource "aws_iam_role_policy_attachment" "lambda_s3" {
  role       = aws_iam_role.lambda.name
  policy_arn = aws_iam_policy.s3_demo.arn
}

resource "aws_iam_role_policy_attachment" "lambda_ses" {
  role       = aws_iam_role.lambda.name
  policy_arn = aws_iam_policy.ses_send.arn
}

# The local client role, for running the same checks from a laptop.
resource "aws_iam_role_policy_attachment" "local_client_s3" {
  role       = aws_iam_role.local_client.name
  policy_arn = aws_iam_policy.s3_demo.arn
}

resource "aws_iam_role_policy_attachment" "local_client_ses" {
  role       = aws_iam_role.local_client.name
  policy_arn = aws_iam_policy.ses_send.arn
}

resource "aws_iam_role_policy_attachment" "local_client_ses_identity_read" {
  role       = aws_iam_role.local_client.name
  policy_arn = aws_iam_policy.ses_identity_read.arn
}

resource "aws_iam_role_policy_attachment" "local_client_invoke_lambda" {
  role       = aws_iam_role.local_client.name
  policy_arn = aws_iam_policy.invoke_demo_lambda.arn
}

output "demo_bucket" {
  value       = aws_s3_bucket.demo.id
  description = "Bucket used by the multi-service tests"
}
