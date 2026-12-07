# Phase 9 bootstrap: applied ONCE and kept. It costs cents per month (an S3 bucket and IAM objects).
#   - GitHub OIDC identity provider (no long-lived AWS keys in GitHub, ever)
#   - one IAM role per lab app, assumable only from `repo:<owner>/<app>:environment:lab`
#   - an S3 bucket for the session stack's Terraform state (versioned, encrypted, lockfile locking)
# State for THIS stack is local (AVK_HOME\tfstate\aws-lab-bootstrap.tfstate); it holds no secrets.

terraform {
  required_version = "= 1.17.1"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.50"
    }
  }

  backend "local" {
    path = "/state/aws-lab-bootstrap.tfstate"
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id] # refuse any other account, whatever the credentials say

  default_tags {
    tags = {
      project = "avk-lab"
      managed = "terraform"
    }
  }
}

data "aws_caller_identity" "me" {}

locals {
  account_id = data.aws_caller_identity.me.account_id
  bucket     = "avk-lab-tfstate-${local.account_id}"
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_s3_bucket" "state" {
  bucket = local.bucket
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}

# Deny any request that is not HTTPS.
resource "aws_s3_bucket_policy" "state_tls" {
  bucket = aws_s3_bucket.state.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

# One role per app. The trust policy pins the exact repository AND the GitHub environment `lab`, so a workflow in
# another repo, or one that does not go through the `lab` environment's protection rules, cannot assume it.
data "aws_iam_policy_document" "trust" {
  for_each = toset(var.apps)

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_owner}/${each.key}:environment:lab"]
    }
  }
}

resource "aws_iam_role" "lab_deploy" {
  for_each             = toset(var.apps)
  name                 = "avk-lab-deploy-${each.key}"
  assume_role_policy   = data.aws_iam_policy_document.trust[each.key].json
  max_session_duration = 3600
}

# What the lab workflow may do: roll an ECS service to a new task definition and run a one-off migration task.
# Nothing here can create networks, databases or load balancers; only the owner's own identity runs Terraform.
data "aws_iam_policy_document" "deploy" {
  statement {
    sid       = "EcsRegister"
    actions   = ["ecs:RegisterTaskDefinition", "ecs:DescribeTaskDefinition", "ecs:ListTaskDefinitions"]
    resources = ["*"]
  }
  statement {
    sid       = "EcsRunAndUpdate"
    actions   = ["ecs:UpdateService", "ecs:DescribeServices", "ecs:RunTask", "ecs:DescribeTasks", "ecs:ListTasks", "ecs:StopTask"]
    resources = ["arn:aws:ecs:${var.region}:${local.account_id}:*/avk-lab*", "arn:aws:ecs:${var.region}:${local.account_id}:*/avk-lab/*"]
  }
  statement {
    sid       = "PassOnlyLabRoles"
    actions   = ["iam:PassRole"]
    resources = ["arn:aws:iam::${local.account_id}:role/avk-lab-task-*", "arn:aws:iam::${local.account_id}:role/avk-lab-exec-*"]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }
  statement {
    sid       = "ReadLogs"
    actions   = ["logs:GetLogEvents", "logs:DescribeLogStreams"]
    resources = ["arn:aws:logs:${var.region}:${local.account_id}:log-group:/avk-lab/*:*"]
  }
}

resource "aws_iam_role_policy" "deploy" {
  for_each = toset(var.apps)
  name     = "lab-deploy"
  role     = aws_iam_role.lab_deploy[each.key].id
  policy   = data.aws_iam_policy_document.deploy.json
}
