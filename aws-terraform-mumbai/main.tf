# SEPLE tender platform — Mumbai (ap-south-1), single-box design ("option B").
#
# One EC2 box runs Caddy (TLS) + tender-api + hermes agent dashboard + Postgres
# and doubles as the NAT for the private subnet. The daily scanner stays a
# scheduled Fargate task (it needs 4 GB for a few hours a day; keeping it off
# the box keeps the box small).
#
# Separate state from ../aws-terraform (Singapore). Never point this config at
# that state, and never flip that config's region.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project     = "seple-tender"
      Environment = "prod"
      Region      = "mumbai"
      ManagedBy   = "terraform"
    }
  }
}

variable "aws_region" {
  type    = string
  default = "ap-south-1"
}

# Pinned on purpose: a moving "latest AMI" lookup would make Terraform want to
# replace the box (and its data) whenever Amazon publishes a new image.
# AL2023 x86_64, published 2026-12-03.
variable "box_ami" {
  type    = string
  default = "ami-0717b6e82876e98bf"
}

variable "box_instance_type" {
  type    = string
  default = "t3a.medium" # 2 vCPU / 4 GB, x86 to match the existing images
}

# Hostnames Caddy serves (comma-separated). api-new is a temporary test name;
# api.seple.in is added at cutover (Caddy can't get a cert until DNS points at
# the box). The agent dashboard's permanent name is tender.seple.in.
variable "api_hosts" {
  type    = string
  default = "api.seple.in, api-new.seple.in"
}

variable "agent_hosts" {
  type    = string
  default = "tender.seple.in, agent.seple.in"
}

# Kept DISABLED until cutover: exactly one scanner (Singapore or Mumbai) may be
# live, or every alert goes out twice.
variable "scanner_schedule_enabled" {
  type    = bool
  default = true
}

# GeM excluded until it is tested from the Mumbai IP.
variable "scan_sources" {
  type    = string
  default = "TenderTiger,Tender247,WebSearch"
}

data "aws_caller_identity" "current" {}

locals {
  name   = "seple-tender-prod"
  iam    = "seple-tender-prod-mum" # IAM names are global; Singapore owns the unsuffixed ones
  az     = "${var.aws_region}a"
  vpc    = "10.20.0.0/16"
  box_ip = "10.20.0.10" # fixed: the scanner's DATABASE_URL points here
  ecr    = "${data.aws_caller_identity.current.account_id}.dkr.ecr.${var.aws_region}.amazonaws.com"
}
