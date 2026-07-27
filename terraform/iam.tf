# Single policy granting rds-db:connect for the one IAM-mapped DB user, scoped to this
# cluster. All three consumers (Lambda, Databricks, local .NET) attach the same policy —
# this is the piece that makes the auth logic identical across runtimes: same resource
# ARN shape, same 15-minute token, same REQUIRE SSL DB user on the other end.
data "aws_iam_policy_document" "rds_connect" {
  statement {
    effect  = "Allow"
    actions = ["rds-db:connect"]
    resources = [
      "arn:aws:rds-db:${var.region}:${data.aws_caller_identity.current.account_id}:dbuser:${aws_rds_cluster.this.cluster_resource_id}/${var.db_iam_username}"
    ]
  }
}

resource "aws_iam_policy" "rds_connect" {
  name        = "${var.name_prefix}-rds-iam-connect"
  description = "Allows generating/using an IAM auth token to connect as ${var.db_iam_username} on ${aws_rds_cluster.this.cluster_identifier}"
  policy      = data.aws_iam_policy_document.rds_connect.json
}

# --- Lambda (Python) ---------------------------------------------------------

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = "${var.name_prefix}-lambda-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "lambda_basic" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# Required for a VPC-attached Lambda: lets it create/delete the ENIs it needs in the subnets.
resource "aws_iam_role_policy_attachment" "lambda_vpc_access" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

resource "aws_iam_role_policy_attachment" "lambda_rds_connect" {
  role       = aws_iam_role.lambda.name
  policy_arn = aws_iam_policy.rds_connect.arn
}

# --- Databricks cluster instance profile --------------------------------------
# Databricks classic clusters run on EC2 instances that assume an instance profile.
# This only creates the AWS-side role/profile. Once you have a workspace, you still
# need to: (1) register this instance profile ARN in the workspace (Admin Console >
# Instance Profiles, or the `databricks_instance_profile` Terraform resource), and
# (2) grant the workspace's cross-account IAM role iam:PassRole on this role.

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

# Trust policy for the Databricks role. It must cover BOTH ways Databricks can reach it:
#   - classic compute: EC2 instances assume it via the instance profile
#   - serverless: Unity Catalog's master role assumes it with an external id
# The Unity Catalog statements are codified here on purpose. Setting them with the CLI
# instead works until the next `terraform apply`, which reverts the trust policy and
# breaks the service credential with a misleading "role is not configured correctly".
data "aws_iam_policy_document" "databricks_instance_trust" {
  statement {
    sid     = "Ec2InstanceProfileForClassicCompute"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }

  dynamic "statement" {
    for_each = var.databricks_uc_master_role_arn == "" ? [] : [1]
    content {
      sid     = "UnityCatalogServiceCredential"
      actions = ["sts:AssumeRole"]
      principals {
        type        = "AWS"
        identifiers = [var.databricks_uc_master_role_arn]
      }
      condition {
        test     = "StringEquals"
        variable = "sts:ExternalId"
        values   = [var.databricks_uc_external_id]
      }
    }
  }

  # Unity Catalog requires the role to be able to assume itself. The ARN is built from
  # known values rather than referencing the role resource, which would be a dependency cycle.
  dynamic "statement" {
    for_each = var.databricks_uc_master_role_arn == "" ? [] : [1]
    content {
      sid     = "SelfAssumeRequiredByUnityCatalog"
      actions = ["sts:AssumeRole"]
      principals {
        type        = "AWS"
        identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${var.name_prefix}-databricks-instance-role"]
      }
    }
  }
}

resource "aws_iam_role" "databricks_instance" {
  name               = "${var.name_prefix}-databricks-instance-role"
  assume_role_policy = data.aws_iam_policy_document.databricks_instance_trust.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "databricks_rds_connect" {
  role       = aws_iam_role.databricks_instance.name
  policy_arn = aws_iam_policy.rds_connect.arn
}

resource "aws_iam_instance_profile" "databricks" {
  name = "${var.name_prefix}-databricks-instance-profile"
  role = aws_iam_role.databricks_instance.name
}

# --- Local .NET Core client ----------------------------------------------------
# A role any principal in this account can assume (e.g. via an AWS CLI profile with
# role_arn + source_profile) so the .NET app picks it up through the default
# credential chain without needing long-lived keys.

resource "aws_iam_role" "local_client" {
  name = "${var.name_prefix}-local-dotnet-demo"
  tags = var.tags

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "local_client_rds_connect" {
  role       = aws_iam_role.local_client.name
  policy_arn = aws_iam_policy.rds_connect.arn
}
