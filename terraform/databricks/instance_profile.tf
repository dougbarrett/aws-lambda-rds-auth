# The workspace's cross-account role must be allowed to pass the RDS instance profile
# role to the EC2 instances it launches, or cluster start fails with an authorization
# error. This is the piece that's easy to miss when wiring instance profiles by hand.
data "aws_iam_policy_document" "pass_role" {
  statement {
    effect  = "Allow"
    actions = ["iam:PassRole"]
    resources = [
      data.terraform_remote_state.aws.outputs.databricks_instance_role_arn
    ]
  }
}

resource "aws_iam_policy" "pass_role" {
  name        = "iam-auth-poc-databricks-passrole"
  description = "Allows the Databricks cross-account role to pass the RDS IAM-auth instance profile role"
  policy      = data.aws_iam_policy_document.pass_role.json
}

resource "aws_iam_role_policy_attachment" "pass_role" {
  role       = var.databricks_cross_account_role_name
  policy_arn = aws_iam_policy.pass_role.arn
}

# Registers the instance profile in the workspace (equivalent of Admin Console >
# Compute > Instance profiles > Add). iam_role_arn is required here because our role
# name and instance profile name differ (…-instance-role vs …-instance-profile).
resource "databricks_instance_profile" "rds_iam" {
  instance_profile_arn = data.terraform_remote_state.aws.outputs.databricks_instance_profile_arn
  iam_role_arn         = data.terraform_remote_state.aws.outputs.databricks_instance_role_arn
  skip_validation      = var.skip_instance_profile_validation

  depends_on = [aws_iam_role_policy_attachment.pass_role]
}
