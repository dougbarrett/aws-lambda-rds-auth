variable "databricks_cross_account_role_name" {
  description = <<-EOT
    Name (not ARN) of the IAM role the Databricks workspace uses to launch EC2 in your
    account -- created for you during workspace setup, often named something like
    "databricks-cross-account-role" or "<workspace>-crossaccount". Terraform attaches an
    iam:PassRole policy to it so the workspace is allowed to pass the RDS instance profile
    to a cluster. Find it with:
      aws iam list-roles --query "Roles[?contains(RoleName, 'databricks')].RoleName" --output table
  EOT
  type        = string
}

variable "workspace_dir" {
  description = "Workspace folder the job script + shared package get uploaded to"
  type        = string
  default     = "/Shared/iam-auth-poc"
}

variable "ca_bundle_path" {
  description = <<-EOT
    Local path to the RDS CA bundle, uploaded to the workspace so the job can verify TLS.
    Download it first:
      curl -o ../../python/certs/global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
  EOT
  type        = string
  default     = "../../python/certs/global-bundle.pem"
}

variable "job_name" {
  description = "Name of the Databricks job"
  type        = string
  default     = "iam-auth-poc-aurora-check"
}

variable "skip_instance_profile_validation" {
  description = <<-EOT
    Databricks validates it can actually use the instance profile when registering it.
    That validation can fail spuriously if the iam:PassRole grant hasn't propagated yet.
    Set true only if you hit that and have confirmed the PassRole policy is attached.
  EOT
  type        = bool
  default     = false
}
