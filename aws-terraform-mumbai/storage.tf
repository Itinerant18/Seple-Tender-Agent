# --- Secret: container only. The value is copied from Singapore by CLI (never
# through Terraform state) and edited for the new DB password / host.
resource "aws_secretsmanager_secret" "main" {
  name                    = "${local.name}-secrets"
  description             = "SEPLE tender platform secrets (Mumbai)"
  recovery_window_in_days = 7
}

# --- Ops bucket: box config (box/*) + backups (backups/*).
resource "aws_s3_bucket" "ops" {
  bucket = "${local.name}-mum-ops-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "ops" {
  bucket                  = aws_s3_bucket.ops.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "ops" {
  bucket = aws_s3_bucket.ops.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "ops" {
  bucket = aws_s3_bucket.ops.id
  rule {
    id     = "expire-backups"
    status = "Enabled"
    filter { prefix = "backups/" }
    expiration { days = 30 }
  }
}

locals {
  box_files = fileset("${path.module}/box", "*")
}

resource "aws_s3_object" "box_files" {
  for_each = local.box_files
  bucket   = aws_s3_bucket.ops.id
  key      = "box/${each.value}"
  source   = "${path.module}/box/${each.value}"
  etag     = filemd5("${path.module}/box/${each.value}")
}

# Non-secret box settings, generated so names stay in one place.
resource "aws_s3_object" "box_env" {
  bucket  = aws_s3_bucket.ops.id
  key     = "box/box.env"
  content = <<-EOF
    AWS_REGION=${var.aws_region}
    ECR=${local.ecr}
    SECRET_ID=${aws_secretsmanager_secret.main.name}
    OPS_BUCKET=${aws_s3_bucket.ops.id}
    BOX_PRIVATE_IP=${local.box_ip}
    VPC_CIDR=${local.vpc}
    API_HOSTS="${var.api_hosts}"
    AGENT_HOSTS="${var.agent_hosts}"
  EOF
}

# --- ECR. CI tags every image with the commit SHA, so an "untagged only" rule
# never fires (Singapore piled up ~190 images per repo). Keep the newest 10 of
# any tag.
resource "aws_ecr_repository" "repo" {
  for_each             = toset(["api", "agent", "scanner", "searxng"])
  name                 = "${local.name}-${each.key}"
  image_tag_mutability = "MUTABLE"
}

resource "aws_ecr_lifecycle_policy" "repo" {
  for_each   = aws_ecr_repository.repo
  repository = each.value.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep newest 10 images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 10
      }
      action = { type = "expire" }
    }]
  })
}

# --- EFS: scanner browser sessions + Tender247 block_guard state. ~200 MB,
# cents per month. Same access point layout as Singapore (uid/gid 1000).
resource "aws_efs_file_system" "main" {
  creation_token = "${local.name}-mum-efs"
  encrypted      = true
  tags           = { Name = "${local.name}-efs" }
}

resource "aws_efs_mount_target" "main" {
  file_system_id  = aws_efs_file_system.main.id
  subnet_id       = aws_subnet.private.id
  security_groups = [aws_security_group.efs.id]
}

resource "aws_efs_access_point" "seple_sessions" {
  file_system_id = aws_efs_file_system.main.id
  posix_user {
    gid = 1000
    uid = 1000
  }
  root_directory {
    path = "/seple_sessions"
    creation_info {
      owner_gid   = 1000
      owner_uid   = 1000
      permissions = "0755"
    }
  }
  tags = { Name = "${local.name}-ap-seple-sessions" }
}
