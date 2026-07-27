terraform {
  required_version = ">= 1.5.0"

  required_providers {
    databricks = {
      source  = "databricks/databricks"
      version = "~> 1.50"
    }
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.70.0"
    }
  }
}

# Auth comes from DATABRICKS_HOST + DATABRICKS_TOKEN environment variables so the
# token never lands in a tfvars file or in state as a provider argument.
# See README.md for generating the token.
provider "databricks" {}

provider "aws" {
  region = data.terraform_remote_state.aws.outputs.region
}

# Reads the AWS root's local state so we don't duplicate endpoints/ARNs by hand.
# Requires `terraform apply` to have been run in ../ first.
data "terraform_remote_state" "aws" {
  backend = "local"

  config = {
    path = "../terraform.tfstate"
  }
}

data "databricks_spark_version" "lts" {
  long_term_support = true
}

data "databricks_node_type" "smallest" {
  local_disk = true
}
