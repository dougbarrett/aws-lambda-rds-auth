# A long-running .NET service on EC2, authenticating to Aurora with an instance profile.
# Every other runtime in this repo is short-lived, so none of them exercise what a real
# service must survive: the instance-profile credentials rotating underneath a process that
# never restarts, while the RDS token rotates far more frequently on top of it.
#
# Set ec2_longrun_enabled = false (default) to keep this out of the plan entirely.

variable "ec2_longrun_enabled" {
  description = "Launch the EC2 long-running credential test. Off by default; it costs an instance-hour."
  type        = bool
  default     = false
}

variable "ec2_longrun_duration_minutes" {
  description = "How long the test runs before the instance shuts itself down"
  type        = number
  default     = 120
}

variable "ec2_longrun_instance_type" {
  type    = string
  default = "t3.micro"
}

locals {
  ec2_count = var.ec2_longrun_enabled ? 1 : 0
}

data "aws_ami" "al2023" {
  count       = local.ec2_count
  most_recent = true
  owners      = ["amazon"]
  filter {
    name   = "name"
    values = ["al2023-ami-2023.*-x86_64"]
  }
}

data "aws_iam_policy_document" "ec2_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ec2_longrun" {
  count              = local.ec2_count
  name               = "${var.name_prefix}-ec2-longrun-role"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume_role.json
  tags               = var.tags
}

# The whole point: the instance gets rds-db:connect through the instance profile, with no
# credential material on the box at all.
resource "aws_iam_role_policy_attachment" "ec2_longrun_rds" {
  count      = local.ec2_count
  role       = aws_iam_role.ec2_longrun[0].name
  policy_arn = aws_iam_policy.rds_connect.arn
}

# Reads the published binary and writes results back. Scoped to the project bucket.
resource "aws_iam_role_policy_attachment" "ec2_longrun_s3" {
  count      = local.ec2_count
  role       = aws_iam_role.ec2_longrun[0].name
  policy_arn = aws_iam_policy.s3_demo.arn
}

resource "aws_iam_instance_profile" "ec2_longrun" {
  count = local.ec2_count
  name  = "${var.name_prefix}-ec2-longrun-profile"
  role  = aws_iam_role.ec2_longrun[0].name
}

resource "aws_security_group" "ec2_longrun" {
  count       = local.ec2_count
  name_prefix = "${var.name_prefix}-ec2-longrun-"
  description = "Long-running IAM auth test instance"
  vpc_id      = aws_vpc.this.id

  # No ingress at all. The test is driven by user-data and reports through S3, so there is
  # nothing to connect to and no SSH key to manage.
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(var.tags, { Name = "${var.name_prefix}-ec2-longrun-sg" })

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_instance" "longrun" {
  count = local.ec2_count

  ami                    = data.aws_ami.al2023[0].id
  instance_type          = var.ec2_longrun_instance_type
  subnet_id              = aws_subnet.public[0].id
  iam_instance_profile   = aws_iam_instance_profile.ec2_longrun[0].name
  vpc_security_group_ids = [aws_security_group.ec2_longrun[0].id]

  # IMDSv2 required. http_put_response_hop_limit stays at 1: the test runs directly on the
  # host, not in a container, so it does not need the extra hop that containers require.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "disabled"
  }

  # The instance shuts itself down when the test finishes, and terminating on shutdown means
  # no idle instance is left billing if nobody is watching.
  instance_initiated_shutdown_behavior = "terminate"

  user_data_replace_on_change = true
  user_data                   = <<-USERDATA
    #!/bin/bash
    set -xeuo pipefail
    exec > >(tee /var/log/iam-longrun.log) 2>&1

    BUCKET="${aws_s3_bucket.demo.id}"
    mkdir -p /opt/iamtest && cd /opt/iamtest

    curl -sS -o global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
    aws s3 cp "s3://$BUCKET/ec2-longrun/Ec2LongRunTest" ./Ec2LongRunTest
    chmod +x ./Ec2LongRunTest

    export AWS_REGION="${var.region}"
    export DB_HOST="${aws_rds_cluster.this.endpoint}"
    export DB_IAM_USER="${var.db_iam_username}"
    export DB_NAME="${var.database_name}"
    export DB_SSL_CA_PATH=/opt/iamtest/global-bundle.pem
    export RESULTS_BUCKET="$BUCKET"
    export RESULTS_KEY="ec2-longrun/results.json"
    export DURATION_MINUTES="${var.ec2_longrun_duration_minutes}"
    export TOKEN_REFRESH_SECONDS=60
    export CYCLE_SECONDS=30
    export UPLOAD_EVERY_CYCLES=4

    # Never let a crash leave the instance running and billing.
    ./Ec2LongRunTest || echo "test exited non-zero"
    shutdown -h now
  USERDATA

  tags = merge(var.tags, { Name = "${var.name_prefix}-ec2-longrun" })
}

output "ec2_longrun_instance_id" {
  value       = local.ec2_count > 0 ? aws_instance.longrun[0].id : null
  description = "Instance running the long-lived credential test"
}
