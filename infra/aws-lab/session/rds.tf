# Lab database: single AZ, smallest burstable instance, encrypted, not reachable from the internet.
# deletion_protection is off and the final snapshot is skipped on purpose: this stack is destroyed after every session.

locals {
  db_name = var.db_name != "" ? var.db_name : replace(var.app, "-", "")
}

resource "random_password" "db" {
  length  = 32
  special = false # keeps the value safe inside a JDBC password without escaping
}

resource "aws_db_subnet_group" "lab" {
  name       = local.name
  subnet_ids = aws_subnet.public[*].id # RDS needs two AZs; the instance itself is NOT publicly accessible
}

resource "aws_db_instance" "lab" {
  identifier                 = local.name
  engine                     = "postgres"
  engine_version             = "17"
  instance_class             = "db.t4g.micro"
  allocated_storage          = 20
  storage_type               = "gp3"
  storage_encrypted          = true
  db_name                    = local.db_name
  username                   = local.db_name
  password                   = random_password.db.result
  db_subnet_group_name       = aws_db_subnet_group.lab.name
  vpc_security_group_ids     = [aws_security_group.db.id]
  publicly_accessible        = false
  multi_az                   = false
  backup_retention_period    = 0
  deletion_protection        = false
  skip_final_snapshot        = true
  auto_minor_version_upgrade = true
  apply_immediately          = true
}

# The password lives in Secrets Manager; the task pulls it at start. recovery_window 0 = deleted at once on destroy,
# otherwise the secret would linger (and bill) for 7-30 days.
resource "aws_secretsmanager_secret" "db" {
  name                    = "avk-lab/${var.app}/db-password"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "db" {
  secret_id     = aws_secretsmanager_secret.db.id
  secret_string = random_password.db.result
}
