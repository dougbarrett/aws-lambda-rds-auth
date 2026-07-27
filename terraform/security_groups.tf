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
  ingress {
    description     = "MySQL from the in-VPC Lambda"
    from_port       = 3306
    to_port         = 3306
    protocol        = "tcp"
    security_groups = [aws_security_group.lambda.id]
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
