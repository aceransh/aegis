variable "alarm_arn" {
  description = "ARN of the one CloudWatch alarm allowed to invoke the incident-agent function"
  type        = string
}

variable "github_repo" {
  description = "Repository to fetch diffs from, as owner/name"
  type        = string
}

variable "watched_service" {
  description = "ECS service whose deployed image tag is compared with the previous one"
  type        = string
  default     = "worker"
}

variable "cluster_name" {
  description = "Environment's cluster name (e.g. cost, prod); prefixes resource names so environments don't collide"
  type        = string
}
