output "cluster_endpoint" {
  description = "Writer endpoint for the Aurora cluster"
  value       = aws_rds_cluster.this.endpoint
}

output "cluster_reader_endpoint" {
  description = "Reader endpoint for the Aurora cluster"
  value       = aws_rds_cluster.this.reader_endpoint
}

output "cluster_resource_id" {
  description = "Cluster resource ID used in the rds-db:connect IAM policy ARN"
  value       = aws_rds_cluster.this.cluster_resource_id
}

output "region" {
  description = "Region the cluster lives in (consumed by the databricks/ root)"
  value       = var.region
}

output "db_iam_username" {
  description = "IAM-mapped MySQL username (consumed by the databricks/ root)"
  value       = var.db_iam_username
}

output "database_name" {
  description = "Database name (consumed by the databricks/ root)"
  value       = var.database_name
}

output "master_user_secret_arn" {
  description = "Secrets Manager ARN holding the auto-generated master password (admin/bootstrap use only)"
  value       = aws_rds_cluster.this.master_user_secret[0].secret_arn
}

output "rds_connect_policy_arn" {
  description = "IAM policy granting rds-db:connect as db_iam_username, attached to all three consumer roles"
  value       = aws_iam_policy.rds_connect.arn
}

output "lambda_role_arn" {
  value = aws_iam_role.lambda.arn
}

output "databricks_instance_profile_arn" {
  description = "Register this ARN in the Databricks workspace (Admin Console > Instance Profiles) before a cluster can use it"
  value       = aws_iam_instance_profile.databricks.arn
}

output "databricks_instance_role_arn" {
  description = "The workspace's cross-account IAM role needs iam:PassRole on this ARN"
  value       = aws_iam_role.databricks_instance.arn
}

output "local_client_role_arn" {
  description = "Assume this role locally (e.g. an AWS CLI profile with role_arn + source_profile) to run the .NET client"
  value       = aws_iam_role.local_client.arn
}

output "bootstrap_sql" {
  description = "Run this once against the cluster (as the master user) to create the IAM-mapped DB user"
  value       = <<-EOT
    CREATE USER IF NOT EXISTS '${var.db_iam_username}'@'%' IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS';
    ALTER USER '${var.db_iam_username}'@'%' REQUIRE SSL;
    GRANT ALL PRIVILEGES ON `${var.database_name}`.* TO '${var.db_iam_username}'@'%';
    FLUSH PRIVILEGES;
  EOT
}

output "test_connection_command" {
  description = "Quick manual test once the bootstrap SQL has been run and your IP is in allowed_cidr_blocks"
  value       = <<-EOT
    TOKEN=$(aws rds generate-db-auth-token \
      --hostname ${aws_rds_cluster.this.endpoint} \
      --port 3306 \
      --username ${var.db_iam_username} \
      --region ${var.region})
    mysql -h ${aws_rds_cluster.this.endpoint} -P 3306 -u ${var.db_iam_username} \
      --password="$TOKEN" --enable-cleartext-plugin --ssl-mode=REQUIRED
  EOT
}
