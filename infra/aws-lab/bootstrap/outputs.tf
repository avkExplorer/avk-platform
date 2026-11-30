output "state_bucket" {
  value = aws_s3_bucket.state.bucket
}

output "deploy_role_arns" {
  value = { for app, role in aws_iam_role.lab_deploy : app => role.arn }
}

output "account_id" {
  value = local.account_id
}
