variable "username" {
  sensitive = true
  type      = string
}

variable "password" {
  sensitive = true
  type      = string
}

variable "auth_token" {
  sensitive = true
  type      = string
}

variable "image_tag" {
  description = "Commit SHA tag of the broker and worker images to deploy"
  type        = string
}

variable "alert_email" {
  description = "Where budget warnings are sent"
  type        = string
}

locals {
  db_dsn = "host=${module.database.db_address} port=${module.database.db_port} user=${var.username} password=${var.password} dbname=${module.database.db_name} sslmode=require"
}

# ECR repos are shared across environments — the same images deploy to both
# cost and prod, and repo names are account+region unique, so prod looks up
# cost's existing repos instead of creating its own (which would collide).
data "aws_ecr_repository" "broker" {
  name = "broker"
}

data "aws_ecr_repository" "worker" {
  name = "worker"
}

module "compute" {
  source                    = "../../modules/compute"
  cluster_name              = "prod"
  subnet_ids                = [aws_subnet.private_app_a.id, aws_subnet.private_app_b.id]
  compute_security_group_id = aws_security_group.compute.id
  assign_public_ip          = false
  db_dsn                    = local.db_dsn
  # Read through the listener so the broker service waits for it: ECS rejects a target
  # group that no load balancer is using yet.
  target_group_arn     = aws_lb_listener.broker.default_action[0].target_group_arn
  create_ecr_repos     = false
  broker_image_url     = data.aws_ecr_repository.broker.repository_url
  worker_image_url     = data.aws_ecr_repository.worker.repository_url
  auth_token           = var.auth_token
  image_tag            = var.image_tag
  alarm_action_arns    = [module.agent.function_arn]
  task_family_prefix   = "prod-"
  worker_desired_count = 3 # the alarm's minimum volume assumes at least 3 workers
}

# Before first use, create /aegis/prod/github-token and /aegis/prod/slack-webhook in SSM.
module "agent" {
  source       = "../../modules/agent"
  cluster_name = "prod"
  alarm_arn    = module.compute.alarm_arn
  github_repo  = "aceransh/aegis"
}

module "database" {
  source                = "../../modules/database"
  subnets               = [aws_subnet.private_data_a.id, aws_subnet.private_data_b.id]
  username              = var.username
  password              = var.password
  rds_security_group_id = aws_security_group.rds.id
  multi_az              = true

  # Unlike cost, this data is meant to outlive a session.
  subnet_group_name         = "prod-main"
  storage_encrypted         = true
  backup_retention_period   = 7
  deletion_protection       = true
  skip_final_snapshot       = false
  final_snapshot_identifier = "aegis-prod-final"
}

resource "aws_budgets_budget" "prod" {
  name         = "budget-aegis-prod-monthly"
  budget_type  = "COST"
  limit_amount = "200"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }
}

output "alb_dns_name" {
  value = aws_lb.broker.dns_name
}
