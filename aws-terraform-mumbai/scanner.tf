# Daily scanner: same image/command/sizing as Singapore, run as a one-shot
# Fargate task from EventBridge. Reaches Postgres on the box's private IP and
# egresses through the box (same EIP).

resource "aws_ecs_cluster" "main" {
  name = "${local.name}-cluster"
}

resource "aws_cloudwatch_log_group" "scanner" {
  name              = "/ecs/${local.name}-scanner"
  retention_in_days = 7
}

resource "aws_iam_role" "ecs_execution" {
  name = "${local.iam}-ecs-exec-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "ecs_execution" {
  role       = aws_iam_role.ecs_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "ecs_execution_secrets" {
  name = "${local.iam}-ecs-exec-secrets"
  role = aws_iam_role.ecs_execution.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action   = ["secretsmanager:GetSecretValue"]
      Effect   = "Allow"
      Resource = aws_secretsmanager_secret.main.arn
    }]
  })
}

resource "aws_iam_role" "ecs_task" {
  name = "${local.iam}-ecs-task-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
    }]
  })
}

locals {
  secret = aws_secretsmanager_secret.main.arn
  # Same set the Singapore scanner task gets today, plus DATABASE_URL (which
  # Singapore put in plain env; here it stays out of Terraform state).
  scanner_secret_keys = [
    "DATABASE_URL",
    "TENDER_TIGER_EMAIL", "TENDER_TIGER_PASSWORD",
    "TENDER247_EMAIL", "TENDER247_PASSWORD",
    "OPENAI_API_KEY", "LLM_MODEL",
    "BRAVE_API_KEY", "APIFY_API_TOKEN",
    "FIRECRAWL_API_KEY", "CONTEXT_DEV_API_KEY", "ZYTE_API",
    "SLACK_WEBHOOK_URL", "TEAMS_WEBHOOK_URL",
    "SMTP_SERVER", "SMTP_PORT", "SMTP_USER", "SMTP_PASS",
    "SENDER_EMAIL", "RECIPIENT_EMAILS",
    "IMAP_SERVER", "IMAP_PORT", "IMAP_USER", "IMAP_PASS",
  ]
}

resource "aws_ecs_task_definition" "scanner" {
  family                   = "${local.name}-scanner"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = 2048
  memory                   = 4096 # Playwright scrapers + SearXNG sidecar
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.ecs_task.arn

  volume {
    name = "seple_sessions"
    efs_volume_configuration {
      file_system_id     = aws_efs_file_system.main.id
      transit_encryption = "ENABLED"
      authorization_config {
        access_point_id = aws_efs_access_point.seple_sessions.id
      }
    }
  }

  container_definitions = jsonencode([
    {
      name      = "tender-scanner"
      image     = "${aws_ecr_repository.repo["scanner"].repository_url}:latest"
      essential = true
      # Hard 3h cap: two uncapped runs hung ~10 days each in Nov 2026.
      command = ["timeout", "10800", "python", "-m", "scheduler.run_once"]
      environment = [
        { name = "SCAN_SOURCES", value = var.scan_sources },
        { name = "SEARXNG_URL", value = "http://localhost:8080" },
        # Tender247 told us cloud-server bots get blocked; a Mumbai AWS IP is
        # still a cloud IP. Email alerts only until a single supervised login
        # test passes from this IP.
        { name = "TENDER247_MODE", value = "email_only" },
      ]
      dependsOn = [{ containerName = "searxng", condition = "START" }]
      secrets   = [for k in local.scanner_secret_keys : { name = k, valueFrom = "${local.secret}:${k}::" }]
      mountPoints = [{
        sourceVolume  = "seple_sessions"
        containerPath = "/root/.seple"
      }]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.scanner.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "scanner"
        }
      }
    },
    {
      name         = "searxng"
      image        = "${aws_ecr_repository.repo["searxng"].repository_url}:latest"
      essential    = false
      portMappings = [{ containerPort = 8080 }]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.scanner.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "searxng"
        }
      }
    }
  ])
}

resource "aws_cloudwatch_event_rule" "scanner" {
  name                = "${local.name}-scanner-schedule"
  description         = "Daily tender scan 00:30 UTC (06:00 IST)"
  schedule_expression = "cron(30 0 * * ? *)"
  state               = var.scanner_schedule_enabled ? "ENABLED" : "DISABLED"
}

resource "aws_iam_role" "events" {
  name = "${local.iam}-events-ecs-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "events" {
  name = "${local.iam}-events-ecs-policy"
  role = aws_iam_role.events.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ecs:RunTask"
        Resource = "${aws_ecs_task_definition.scanner.arn_without_revision}:*"
      },
      {
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = [aws_iam_role.ecs_execution.arn, aws_iam_role.ecs_task.arn]
      }
    ]
  })
}

resource "aws_cloudwatch_event_target" "scanner" {
  rule      = aws_cloudwatch_event_rule.scanner.name
  target_id = "TenderScannerTask"
  arn       = aws_ecs_cluster.main.arn
  role_arn  = aws_iam_role.events.arn

  ecs_target {
    # No revision -> always the latest ACTIVE revision.
    task_definition_arn = aws_ecs_task_definition.scanner.arn_without_revision
    launch_type         = "FARGATE"
    network_configuration {
      subnets          = [aws_subnet.private.id]
      security_groups  = [aws_security_group.scanner.id]
      assign_public_ip = false
    }
  }
}
