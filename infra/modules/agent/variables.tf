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

variable "bedrock_model_id" {
  description = "Inference profile ID of the model that analyses the diff"
  type        = string
  default     = "us.anthropic.claude-haiku-4-5-20251001-v1:0"

  validation {
    condition     = startswith(var.bedrock_model_id, "us.")
    error_message = "The IAM policy assumes a us. inference profile."
  }
}

variable "cluster_name" {
  description = "Environment's cluster name (e.g. cost, prod); prefixes resource names so environments don't collide"
  type        = string
}
