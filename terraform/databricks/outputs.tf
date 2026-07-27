output "job_id" {
  description = "Databricks job ID"
  value       = databricks_job.iam_auth_check.id
}

output "job_url" {
  description = "Direct link to the job in the workspace UI"
  value       = databricks_job.iam_auth_check.url
}

output "workspace_files_dir" {
  description = "Workspace folder holding the job script and shared package"
  value       = var.workspace_dir
}

output "run_job_command" {
  description = "Trigger the job from the CLI and follow the output"
  value       = "databricks jobs run-now ${databricks_job.iam_auth_check.id}"
}
