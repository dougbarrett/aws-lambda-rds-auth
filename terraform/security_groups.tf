resource "aws_security_group" "lambda" {
  name_prefix = "${var.name_prefix}-lambda-"
  description = "Lambda ENIs that connect to the Aurora cluster"
  vpc_id      = aws_vpc.this.id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-lambda-sg" })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_security_group" "aurora" {
  name_prefix = "${var.name_prefix}-aurora-"
  description = "Aurora MySQL IAM-auth PoC cluster access"
  vpc_id      = aws_vpc.this.id

  ingress {
    description = "MySQL from allowed CIDRs (laptop + Databricks serverless egress)"
    from_port   = 3306
    to_port     = 3306
    protocol    = "tcp"
    cidr_blocks = var.allowed_cidr_blocks
  }

  # The Lambda runs inside this VPC, so it reaches the cluster over a private address and
  # is authorised by security group rather than by IP. A Lambda outside the VPC would
  # egress from the Lambda service's shared, non-fixed IPs, which cannot be allowlisted.
  # Every source security group must be listed HERE. This resource uses inline ingress
  # blocks, which are authoritative: Terraform deletes any rule it does not see in them, so
  # a separate aws_security_group_rule pointing at this group is silently removed on the
  # next apply. Same trap as managed_policy_arns vs aws_iam_role_policy_attachment.
  ingress {
    description = "MySQL from in-VPC compute (Lambda, and the long-running EC2 test)"
    from_port   = 3306
    to_port     = 3306
    protocol    = "tcp"
    security_groups = concat(
      [aws_security_group.lambda.id],
      var.ec2_longrun_enabled ? [aws_security_group.ec2_longrun[0].id] : [],
    )
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-aurora-sg" })

  lifecycle {
    create_before_destroy = true
  }
}
