# Upload the job script AND the shared iam_mysql_auth package as sibling workspace files.
# Python puts the script's own directory on sys.path, so the job imports the exact same
# package source the Lambda uses -- no wheel build, no DBFS, no UC volume prerequisites.
resource "databricks_workspace_file" "job_script" {
  source = "${path.module}/../../python/databricks_job/run_iam_auth_check.py"
  path   = "${var.workspace_dir}/run_iam_auth_check.py"
}

resource "databricks_workspace_file" "pkg_init" {
  source = "${path.module}/../../python/iam_mysql_auth/iam_mysql_auth/__init__.py"
  path   = "${var.workspace_dir}/iam_mysql_auth/__init__.py"
}

resource "databricks_workspace_file" "pkg_connector" {
  source = "${path.module}/../../python/iam_mysql_auth/iam_mysql_auth/connector.py"
  path   = "${var.workspace_dir}/iam_mysql_auth/connector.py"
}

resource "databricks_workspace_file" "ca_bundle" {
  source = var.ca_bundle_path
  path   = "${var.workspace_dir}/global-bundle.pem"
}

resource "databricks_job" "iam_auth_check" {
  name = var.job_name

  # Job clusters terminate as soon as the run finishes, so there's no idle burn.
  max_concurrent_runs = 1

  task {
    task_key = "iam_auth_check"

    new_cluster {
      # Single-node: no workers, Spark runs in the driver. The job doesn't need a
      # cluster at all really -- it's a plain Python connectivity check -- so this
      # is the cheapest shape that still proves the instance-profile path works.
      num_workers   = 0
      spark_version = data.databricks_spark_version.lts.id
      node_type_id  = data.databricks_node_type.smallest.id

      spark_conf = {
        "spark.master"                     = "local[*, 4]"
        "spark.databricks.cluster.profile" = "singleNode"
      }

      custom_tags = {
        "ResourceClass" = "SingleNode"
      }

      aws_attributes {
        # This is what gives the cluster the rds-db:connect permission, with no
        # keys or secrets anywhere -- same mechanism as the Lambda execution role.
        instance_profile_arn = databricks_instance_profile.rds_iam.id
        availability         = "ON_DEMAND"
        first_on_demand      = 1
        zone_id              = "auto"
      }
    }

    spark_python_task {
      python_file = databricks_workspace_file.job_script.path
      source      = "WORKSPACE"

      parameters = [
        "--db-host", data.terraform_remote_state.aws.outputs.cluster_endpoint,
        "--region", data.terraform_remote_state.aws.outputs.region,
        "--db-user", data.terraform_remote_state.aws.outputs.db_iam_username,
        "--db-name", data.terraform_remote_state.aws.outputs.database_name,
        # open() needs the /Workspace-prefixed WSFS path, unlike python_file above.
        "--ssl-ca-path", databricks_workspace_file.ca_bundle.workspace_path,
      ]
    }

    # boto3 ships with the Databricks Runtime; pymysql does not.
    library {
      pypi {
        package = "PyMySQL>=1.1,<2"
      }
    }
  }

  depends_on = [
    databricks_workspace_file.pkg_init,
    databricks_workspace_file.pkg_connector,
  ]
}
