variable "region" {
  description = "AWS region for the PoC"
  type        = string
  default     = "us-east-1"
}

variable "name_prefix" {
  description = "Prefix applied to all resource names/tags"
  type        = string
  default     = "iam-auth-poc"
}

variable "vpc_cidr" {
  description = "CIDR block for the PoC VPC"
  type        = string
  default     = "10.20.0.0/16"
}

variable "public_subnet_cidrs" {
  description = "CIDRs for the two public subnets (Aurora requires a subnet group spanning 2+ AZs)"
  type        = list(string)
  default     = ["10.20.1.0/24", "10.20.2.0/24"]
}

variable "allowed_cidr_blocks" {
  description = <<-EOT
    CIDRs allowed to reach the Aurora cluster on port 3306 (your laptop's public IP for
    local .NET testing, plus whatever egress ranges the Lambda/Databricks pieces need
    once you build them). No default on purpose — you must supply this explicitly.
  EOT
  type        = list(string)
}

variable "database_name" {
  description = "Initial database name created on the cluster"
  type        = string
  default     = "demo"
}

variable "master_username" {
  description = "Master (non-IAM) username for the cluster, used only for bootstrap/admin tasks"
  type        = string
  default     = "dbadmin"
}

variable "db_iam_username" {
  description = "MySQL username that will be mapped to IAM authentication (this is the 'dbuser' in the IAM policy ARN)"
  type        = string
  default     = "iam_demo_user"
}

variable "engine_version" {
  description = "Aurora MySQL engine version. Must be 3.08+ to support scaling to 0 ACU. Check availability with: aws rds describe-db-engine-versions --engine aurora-mysql --region <region>"
  type        = string
  default     = "8.0.mysql_aurora.3.08.0"
}

variable "max_acu" {
  description = "Max Aurora Capacity Units for the serverless v2 instance. Keep small for a PoC."
  type        = number
  default     = 1
}

variable "tags" {
  description = "Common tags applied to all resources"
  type        = map(string)
  default = {
    Project = "rds-iam-auth-poc"
  }
}

variable "reader_instance_count" {
  description = "Extra reader instances. 1 enables reader-endpoint and failover testing; 0 keeps the cheapest single-instance setup."
  type        = number
  default     = 0
}

variable "databricks_uc_master_role_arn" {
  description = <<-EOT
    Unity Catalog master role ARN returned when the SERVICE credential is created
    (aws_iam_role.unity_catalog_iam_arn). Empty disables the serverless trust statements.
    Get it with:
      curl -s -H "Authorization: Bearer $DATABRICKS_TOKEN" \
        "$DATABRICKS_HOST/api/2.1/unity-catalog/credentials/<name>"
  EOT
  type        = string
  default     = ""
}

variable "databricks_uc_external_id" {
  description = "External id from the same Unity Catalog credential response."
  type        = string
  default     = ""
}
