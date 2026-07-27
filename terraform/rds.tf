resource "aws_db_subnet_group" "this" {
  name       = "${var.name_prefix}-subnet-group"
  subnet_ids = aws_subnet.public[*].id

  tags = merge(var.tags, { Name = "${var.name_prefix}-subnet-group" })
}

resource "aws_rds_cluster" "this" {
  cluster_identifier = "${var.name_prefix}-aurora-mysql"
  engine             = "aurora-mysql"
  engine_mode        = "provisioned" # Serverless v2 uses "provisioned" + serverlessv2_scaling_configuration below
  engine_version     = var.engine_version
  database_name      = var.database_name

  master_username             = var.master_username
  manage_master_user_password = true # master password generated + stored in Secrets Manager, not used for app connections

  iam_database_authentication_enabled = true

  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [aws_security_group.aurora.id]

  storage_encrypted   = true
  skip_final_snapshot = true # fine for a PoC; remove for anything long-lived
  apply_immediately   = true

  serverlessv2_scaling_configuration {
    min_capacity = 0 # scales to 0 ACU and pauses compute billing when idle
    max_capacity = var.max_acu
  }

  tags = var.tags
}

resource "aws_rds_cluster_instance" "this" {
  cluster_identifier = aws_rds_cluster.this.id
  identifier         = "${var.name_prefix}-aurora-mysql-1"
  instance_class     = "db.serverless"
  engine             = aws_rds_cluster.this.engine
  engine_version     = aws_rds_cluster.this.engine_version

  # Publicly accessible so Lambda (not placed in this VPC) and a local .NET client can
  # reach it directly. Access is still gated by the security group CIDR allowlist, IAM
  # auth tokens, and REQUIRE SSL on the DB user. See README for the private-VPC alternative.
  publicly_accessible = true

  tags = var.tags
}

# Second instance so the reader endpoint has somewhere distinct to route, and so
# failover has a promotion target. Added as a separate resource (rather than count on
# the writer) to avoid changing the existing instance's resource address.
resource "aws_rds_cluster_instance" "reader" {
  count = var.reader_instance_count

  cluster_identifier  = aws_rds_cluster.this.id
  identifier          = "${var.name_prefix}-aurora-mysql-reader-${count.index + 1}"
  instance_class      = "db.serverless"
  engine              = aws_rds_cluster.this.engine
  engine_version      = aws_rds_cluster.this.engine_version
  publicly_accessible = true
  promotion_tier      = 1

  tags = var.tags
}
