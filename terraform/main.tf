terraform {
  required_version = ">= 1.5.0"

  required_providers {
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
    aws = {
      source = "hashicorp/aws"
      # 5.70+ is required for serverlessv2_scaling_configuration.min_capacity = 0 (scale-to-zero)
      version = ">= 5.70.0"
    }
  }
}

provider "aws" {
  region = var.region
}

data "aws_caller_identity" "current" {}

data "aws_availability_zones" "available" {
  state = "available"
}
