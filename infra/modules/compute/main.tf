locals {
  # ECR repo names are unique per account+region, not per VPC — a second
  # environment can't create its own "broker"/"worker" repos without
  # colliding with the first. create_ecr_repos lets a caller (prod) skip
  # creation and hand in an already-existing repo URL instead.
  broker_repo_url = var.create_ecr_repos ? aws_ecr_repository.broker[0].repository_url : var.broker_image_url
  worker_repo_url = var.create_ecr_repos ? aws_ecr_repository.worker[0].repository_url : var.worker_image_url
}

data "aws_region" "current" {}

# Log group names are account+region unique (same class of collision as the IAM
# role / namespace names), so the cluster name is baked in to keep cost and prod apart.
resource "aws_cloudwatch_log_group" "broker" {
  name              = "/ecs/${var.cluster_name}/broker"
  retention_in_days = 7
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/ecs/${var.cluster_name}/worker"
  retention_in_days = 7
}

# Each attempt ends as acked, failed, or lease-expired; Day 13's alarm divides these
# via metric math. The log line format ("event=<name>,") is a contract with the broker's
# logEvent(); the trailing comma stops one event name matching as a prefix of another.
# Namespace includes cluster_name so cost and prod never write into the same metrics.
locals {
  attempt_outcome_filters = {
    JobsAcked     = "event=job_acked,"
    JobsFailed    = "event=job_failed,"
    LeasesExpired = "event=lease_expired,"
  }
}

resource "aws_cloudwatch_log_metric_filter" "attempt_outcome" {
  for_each = local.attempt_outcome_filters

  name           = "${var.cluster_name}-${each.key}"
  pattern        = "\"${each.value}\""
  log_group_name = aws_cloudwatch_log_group.broker.name

  metric_transformation {
    name          = each.key
    namespace     = "Aegis/${var.cluster_name}"
    value         = "1"
    default_value = "0"
  }
}

# Fires when more than 5% of attempts end badly (failed or lease expired) in 2 of
# the last 3 periods. Assumes at least 3 workers (about 60 attempts/min when the
# queue has work) so a 60s period comfortably clears alarm_min_attempts.
# Blind spots: if volume drops below alarm_min_attempts (very slow attempts, little
# traffic, dead broker) this reads as healthy. That needs a separate queue-age alarm.
locals {
  # metric_query id => metric name (ids must start with a lowercase letter)
  alarm_inputs = {
    acked   = "JobsAcked"
    failed  = "JobsFailed"
    expired = "LeasesExpired"
  }
}

resource "aws_cloudwatch_metric_alarm" "attempt_error_rate" {
  alarm_name        = "${var.cluster_name}-attempt-error-rate"
  alarm_description = "More than 5% of job attempts failed or expired"

  comparison_operator = "GreaterThanThreshold"
  threshold           = 0.05
  evaluation_periods  = 3
  datapoints_to_alarm = 2
  treat_missing_data  = "notBreaching"

  # ALARM only, no ok_actions: recovering shouldn't start an incident investigation.
  alarm_actions = var.alarm_action_arns

  dynamic "metric_query" {
    for_each = local.alarm_inputs
    content {
      id = metric_query.key

      metric {
        namespace   = aws_cloudwatch_log_metric_filter.attempt_outcome[metric_query.value].metric_transformation[0].namespace
        metric_name = aws_cloudwatch_log_metric_filter.attempt_outcome[metric_query.value].metric_transformation[0].name
        period      = var.alarm_period_seconds
        stat        = "Sum"
      }
    }
  }

  metric_query {
    id         = "total"
    expression = "FILL(acked, 0) + FILL(failed, 0) + FILL(expired, 0)"
  }

  metric_query {
    id          = "error_rate"
    label       = "Attempt error rate"
    expression  = "IF(total >= ${var.alarm_min_attempts}, (FILL(failed, 0) + FILL(expired, 0)) / total, 0)"
    return_data = true
  }
}

resource "aws_ecs_cluster" "main" {
  name = var.cluster_name

  service_connect_defaults {
    namespace = aws_service_discovery_http_namespace.main.arn
  }
}

resource "aws_service_discovery_http_namespace" "main" {
  # Cloud Map HTTP namespaces are account+region scoped (no VPC
  # association), so this needs to be unique across environments too.
  name = "${var.cluster_name}-main"
}

resource "aws_iam_role" "main" {
  # Same reasoning as the namespace above — IAM role names are account-wide
  # unique, not scoped per VPC.
  name = "${var.cluster_name}-task-exec-role"

  # Terraform's "jsonencode" function converts a
  # Terraform expression result to valid JSON syntax.
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ecs-tasks.amazonaws.com"
        }
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "main" {
  role       = aws_iam_role.main.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_ecs_task_definition" "broker" {
  family                   = "${var.task_family_prefix}broker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"

  execution_role_arn = aws_iam_role.main.arn

  container_definitions = jsonencode([
    {
      name  = "app"
      image = "${local.broker_repo_url}:${var.image_tag}"

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.broker.name
          "awslogs-region"        = data.aws_region.current.region
          "awslogs-stream-prefix" = "broker"
        }
      }

      portMappings = [
        {
          name          = "broker"
          containerPort = 8080
          hostPort      = 8080
          protocol      = "tcp"
        }
      ]

      environment = [
        {
          name  = "DB_DSN"
          value = var.db_dsn
        },
        {
          name  = "AUTH_TOKEN"
          value = var.auth_token
        }
      ]
    }
  ])

}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${var.task_family_prefix}worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"

  execution_role_arn = aws_iam_role.main.arn

  container_definitions = jsonencode([
    {
      name  = "app"
      image = "${local.worker_repo_url}:${var.image_tag}"

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.worker.name
          "awslogs-region"        = data.aws_region.current.region
          "awslogs-stream-prefix" = "worker"
        }
      }

      environment = [
        {
          name  = "BROKER_URL"
          value = "http://broker:8080"
        },
        {
          name  = "AUTH_TOKEN"
          value = var.auth_token
        }
      ]
    }
  ])

}

resource "aws_ecs_service" "broker" {
  name            = "broker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.broker.arn
  desired_count   = 1
  depends_on      = [aws_iam_role_policy_attachment.main]
  launch_type     = "FARGATE"

  network_configuration {
    assign_public_ip = var.assign_public_ip
    security_groups  = [var.compute_security_group_id]
    subnets          = var.subnet_ids
  }

  # Empty for cost (no ALB) — for prod, target_group_arn is set and this
  # attaches the service to the ALB's target group.
  dynamic "load_balancer" {
    for_each = var.target_group_arn != "" ? [var.target_group_arn] : []
    content {
      target_group_arn = load_balancer.value
      container_name   = "app"
      container_port   = 8080
    }
  }

  service_connect_configuration {
    enabled = true
    service {
      port_name = "broker"
      client_alias {
        dns_name = "broker"
        port     = 8080
      }
    }
  }
}

resource "aws_ecs_service" "worker" {
  name            = "worker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.worker.arn
  desired_count   = var.worker_desired_count # starting value only, see lifecycle below
  depends_on      = [aws_iam_role_policy_attachment.main]
  launch_type     = "FARGATE"

  network_configuration {
    assign_public_ip = var.assign_public_ip
    security_groups  = [var.compute_security_group_id]
    subnets          = var.subnet_ids
  }

  service_connect_configuration {
    enabled = true
  }

  # Workers are scaled outside Terraform. Without this, any apply (including the
  # rollback command the incident agent suggests) would set the count back to 0.
  lifecycle {
    ignore_changes = [desired_count]
  }
}

resource "aws_ecr_repository" "broker" {
  count                = var.create_ecr_repos ? 1 : 0
  name                 = "broker"
  force_delete         = true
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_repository" "worker" {
  count                = var.create_ecr_repos ? 1 : 0
  name                 = "worker"
  force_delete         = true
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}
