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
  type = string
}

locals {
  db_dsn = "host=${module.database.db_address} port=${module.database.db_port} user=${var.username} password=${var.password} dbname=${module.database.db_name} sslmode=require"
}

module "networking" {
  source = "../../modules/networking"
}

module "compute" {
  source                    = "../../modules/compute"
  cluster_name              = "cost"
  subnet_ids                = [module.networking.public_subnet_id]
  compute_security_group_id = module.networking.compute_security_group_id
  db_dsn                    = local.db_dsn
  auth_token                = var.auth_token
  alarm_action_arns         = [module.agent.function_arn]
  image_tag                 = var.image_tag
}

module "agent" {
  source       = "../../modules/agent"
  cluster_name = "cost"
  alarm_arn    = module.compute.alarm_arn
  github_repo  = "aceransh/aegis"
}

module "database" {
  source                = "../../modules/database"
  subnets               = [module.networking.private_subnet_id1, module.networking.private_subnet_id2]
  username              = var.username
  password              = var.password
  rds_security_group_id = module.networking.rds_security_group_id
}

resource "aws_budgets_budget" "cost" {
  name         = "budget-aegis-monthly"
  budget_type  = "COST"
  limit_amount = "5"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = ["anshdesai@me.com"]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = ["anshdesai@me.com"]
  }
}

output "aws_ecr_repository_broker" {
  value = module.compute.aws_ecr_repository_broker_repo_url
}

output "aws_ecr_repository_worker" {
  value = module.compute.aws_ecr_repository_worker_repo_url
}
