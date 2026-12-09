# The single app box. It holds the database, so it is protected three ways:
#  - AMI pinned + user_data changes ignored -> Terraform never replaces it
#  - termination protection on
#  - all state (Postgres, agent data, Caddy certs) on a separate EBS volume
#    with prevent_destroy; the root disk is disposable.

resource "aws_eip" "box" {
  domain = "vpc"
  tags   = { Name = "${local.name}-box-eip" }
  lifecycle { prevent_destroy = true } # egress IP portals may whitelist
}

resource "aws_iam_role" "box" {
  name = "${local.iam}-box-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "box_ssm" {
  role       = aws_iam_role.box.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy_attachment" "box_ecr" {
  role       = aws_iam_role.box.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
}

resource "aws_iam_role_policy" "box" {
  name = "${local.iam}-box-policy"
  role = aws_iam_role.box.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = aws_secretsmanager_secret.main.arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.ops.arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${aws_s3_bucket.ops.arn}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.ops.arn}/backups/*"
      }
    ]
  })
}

resource "aws_iam_instance_profile" "box" {
  name = "${local.iam}-box-profile"
  role = aws_iam_role.box.name
}

resource "aws_instance" "box" {
  ami                     = var.box_ami
  instance_type           = var.box_instance_type
  subnet_id               = aws_subnet.public.id
  private_ip              = local.box_ip
  vpc_security_group_ids  = [aws_security_group.box.id]
  iam_instance_profile    = aws_iam_instance_profile.box.name
  source_dest_check       = false # it is the NAT for the private subnet
  disable_api_termination = true

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2 # containers (aws cli in deploy) can reach IMDS
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 40 # images: api + scanner are ~6 GB each; a deploy briefly holds two copies
    encrypted   = true
  }

  # Thin: everything real lives in S3 (box/*) so it can change without
  # touching the instance. deploy.sh re-syncs it on every deploy.
  user_data = <<-EOF
    #!/bin/bash
    set -euxo pipefail
    mkdir -p /opt/seple
    aws s3 cp s3://${aws_s3_bucket.ops.id}/box/ /opt/seple/ --recursive --region ${var.aws_region}
    bash /opt/seple/bootstrap.sh
  EOF

  lifecycle {
    ignore_changes = [ami, user_data]
  }

  depends_on = [aws_s3_object.box_files, aws_s3_object.box_env]

  tags = { Name = "${local.name}-box" }
}

resource "aws_eip_association" "box" {
  instance_id   = aws_instance.box.id
  allocation_id = aws_eip.box.id
}

resource "aws_ebs_volume" "data" {
  availability_zone = local.az
  size              = 20
  type              = "gp3"
  encrypted         = true
  tags              = { Name = "${local.name}-data" }
  lifecycle { prevent_destroy = true }
}

resource "aws_volume_attachment" "data" {
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.data.id
  instance_id = aws_instance.box.id
}

# Hardware failure -> AWS moves the box to healthy hardware, same IP + volumes.
resource "aws_cloudwatch_metric_alarm" "box_recover" {
  alarm_name          = "${local.name}-box-recover"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 2
  metric_name         = "StatusCheckFailed_System"
  namespace           = "AWS/EC2"
  period              = 60
  statistic           = "Maximum"
  threshold           = 1
  alarm_actions       = ["arn:aws:automate:${var.aws_region}:ec2:recover"]
  dimensions          = { InstanceId = aws_instance.box.id }
}

# OS hang (instance check) -> reboot.
resource "aws_cloudwatch_metric_alarm" "box_reboot" {
  alarm_name          = "${local.name}-box-reboot"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 3
  metric_name         = "StatusCheckFailed_Instance"
  namespace           = "AWS/EC2"
  period              = 60
  statistic           = "Maximum"
  threshold           = 1
  alarm_actions       = ["arn:aws:automate:${var.aws_region}:ec2:reboot"]
  dimensions          = { InstanceId = aws_instance.box.id }
}

# Weekly snapshot of the data volume, 4 kept. Second line of defence behind
# the nightly pg_dump to S3.
resource "aws_iam_role" "dlm" {
  name = "${local.iam}-dlm-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "dlm.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "dlm" {
  role       = aws_iam_role.dlm.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSDataLifecycleManagerServiceRole"
}

resource "aws_dlm_lifecycle_policy" "data" {
  description        = "${local.name} data volume weekly snapshots"
  execution_role_arn = aws_iam_role.dlm.arn
  state              = "ENABLED"

  policy_details {
    resource_types = ["VOLUME"]
    target_tags    = { Name = "${local.name}-data" }
    schedule {
      name = "weekly"
      create_rule {
        cron_expression = "cron(0 21 ? * SUN *)" # Sun 21:00 UTC = Mon 02:30 IST
      }
      retain_rule { count = 4 }
      copy_tags = true
    }
  }
}
