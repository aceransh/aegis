variable "alarm_arn" {
  description = "ARN of the one CloudWatch alarm allowed to invoke the incident-agent function"
  type        = string
}

variable "cluster_name" {
  description = "Environment's cluster name (e.g. cost, prod); prefixes resource names so environments don't collide"
  type        = string
}
