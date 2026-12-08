# One Fargate service for the app, image by digest from GHCR (public repository, so no pull secret is needed).
# Our release images are built for amd64 only, so the lab runs X86_64 tasks (the spec's ARM would fail with "exec format error").

resource "aws_ecs_cluster" "lab" {
  name = local.name
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/avk-lab/${var.app}"
  retention_in_days = 1
}

data "aws_iam_policy_document" "ecs_tasks" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Execution role: pulls the image config, writes logs, reads exactly one secret.
resource "aws_iam_role" "exec" {
  name               = "avk-lab-exec-${var.app}"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks.json
}

resource "aws_iam_role_policy_attachment" "exec" {
  role       = aws_iam_role.exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "exec_secret" {
  name = "read-db-secret"
  role = aws_iam_role.exec.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = [aws_secretsmanager_secret.db.arn]
    }]
  })
}

# Task role: what the running app itself may call in AWS. Nothing.
resource "aws_iam_role" "task" {
  name               = "avk-lab-task-${var.app}"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks.json
}

locals {
  env = merge(var.app_env, {
    SPRING_DATASOURCE_URL      = "jdbc:postgresql://${aws_db_instance.lab.address}:5432/${local.db_name}?sslmode=require"
    SPRING_DATASOURCE_USERNAME = local.db_name
  })

  base_container = {
    image       = var.image
    essential   = true
    environment = [for k, v in local.env : { name = k, value = v }]
    secrets     = [{ name = "SPRING_DATASOURCE_PASSWORD", valueFrom = aws_secretsmanager_secret_version.db.arn }] # via the version: the value must exist first
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.app.name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = "app"
      }
    }
  }
}

resource "aws_ecs_task_definition" "app" {
  family                   = local.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory
  execution_role_arn       = aws_iam_role.exec.arn
  task_role_arn            = aws_iam_role.task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  # Fargate creates an empty volume owned by root (0755), so the non-root app could not write its /tmp and would not start.
  # A short-lived first container (same image, no environment, no secrets) opens the volume up and exits.
  container_definitions = jsonencode([
    {
      name                   = "tmp-init"
      image                  = var.image
      essential              = false
      user                   = "0"
      entryPoint             = ["sh", "-c"] # the image's own entry point is java
      command                = ["chmod 1777 /tmp"]
      readonlyRootFilesystem = true
      mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp" }]
      logConfiguration       = local.base_container.logConfiguration
    },
    merge(local.base_container, {
      name         = "app"
      dependsOn    = [{ containerName = "tmp-init", condition = "SUCCESS" }]
      portMappings = [{ containerPort = var.container_port, protocol = "tcp" }]
      # Hardened like prod: no extra privileges, read-only root filesystem with a tmp dir.
      readonlyRootFilesystem = true
      linuxParameters        = { initProcessEnabled = true }
      mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp" }]
    }),
  ])

  volume {
    name = "tmp"
  }
}

# One-off migration task (same image, command override). Created only when the app declares migrations.
resource "aws_ecs_task_definition" "migrate" {
  count                    = length(var.migrate_command) > 0 ? 1 : 0
  family                   = "${local.name}-migrate"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory
  execution_role_arn       = aws_iam_role.exec.arn
  task_role_arn            = aws_iam_role.task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([merge(local.base_container, {
    name                   = "migrate"
    command                = var.migrate_command
    readonlyRootFilesystem = true
    mountPoints            = [{ sourceVolume = "tmp", containerPath = "/tmp" }]
  })])

  volume {
    name = "tmp"
  }
}

resource "aws_ecs_service" "app" {
  name            = var.app
  cluster         = aws_ecs_cluster.lab.id
  task_definition = aws_ecs_task_definition.app.arn
  desired_count   = 1
  launch_type     = "FARGATE"

  wait_for_steady_state             = true
  health_check_grace_period_seconds = 120 # a Spring app on 0.25 vCPU needs time before the load balancer may judge it

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = [aws_security_group.task.id]
    assign_public_ip = true # no NAT gateway: the task needs a public IP to pull from GHCR; its security group blocks inbound
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.app.arn
    container_name   = "app"
    container_port   = var.container_port
  }

  depends_on = [aws_lb_listener.https]
}
