# The deployment package is produced by ../python/lambda_function/build.sh, which bundles
# the handler, pymysql, the shared iam_mysql_auth package, and the RDS CA bundle.
locals {
  lambda_zip = "${path.module}/../python/lambda_function/lambda.zip"
}

resource "aws_lambda_function" "iam_auth_demo" {
  function_name = "${var.name_prefix}-iam-auth-demo"
  role          = aws_iam_role.lambda.arn
  handler       = "handler.handler"
  runtime       = "python3.12"
  timeout       = 60
  memory_size   = 256

  filename         = local.lambda_zip
  source_code_hash = filebase64sha256(local.lambda_zip)

  environment {
    variables = {
      DB_HOST     = aws_rds_cluster.this.endpoint
      DB_IAM_USER = var.db_iam_username
      DB_NAME     = var.database_name
      # AWS_REGION is provided by the Lambda runtime automatically and cannot be set here.
    }
  }

  # Attached to the VPC so the cluster endpoint resolves to its private address and the
  # Aurora security group can authorise by security group instead of by IP. No NAT is
  # needed: generate_db_auth_token signs locally (no AWS API call) and Lambda supplies
  # credentials over the link-local metadata endpoint.
  vpc_config {
    subnet_ids         = aws_subnet.public[*].id
    security_group_ids = [aws_security_group.lambda.id]
  }

  tags = var.tags

  depends_on = [aws_iam_role_policy_attachment.lambda_vpc_access]
}

output "lambda_function_name" {
  value       = aws_lambda_function.iam_auth_demo.function_name
  description = "Invoke with: aws lambda invoke --function-name <this> ..."
}
