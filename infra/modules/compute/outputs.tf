output "alarm_arn" {
  value = aws_cloudwatch_metric_alarm.attempt_error_rate.arn
}

output "aws_ecr_repository_broker_repo_url" {
  value = local.broker_repo_url
}

output "aws_ecr_repository_worker_repo_url" {
  value = local.worker_repo_url
}

output "ecr_repository_arns" {
  value = concat(aws_ecr_repository.broker[*].arn, aws_ecr_repository.worker[*].arn)
}
