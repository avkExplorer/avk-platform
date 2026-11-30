output "url" {
  value = "https://${var.hostname}"
}

output "cluster" {
  value = aws_ecs_cluster.lab.name
}

output "service" {
  value = aws_ecs_service.app.name
}

output "migrate_task_definition" {
  value = length(aws_ecs_task_definition.migrate) > 0 ? aws_ecs_task_definition.migrate[0].arn : ""
}

output "subnets" {
  value = aws_subnet.public[*].id
}

output "task_security_group" {
  value = aws_security_group.task.id
}

output "log_group" {
  value = aws_cloudwatch_log_group.app.name
}

output "db_endpoint" {
  value = aws_db_instance.lab.address
}
