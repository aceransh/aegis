variable "cluster_name" {
  type = string
}

variable "subnet_ids" {
  type = list(string)
}

variable "compute_security_group_id" {
  type = string
}

variable "assign_public_ip" {
  type    = bool
  default = true
}

variable "db_dsn" {
  sensitive = true
  type      = string
}

variable "auth_token" {
  sensitive = true
  type      = string
}

variable "target_group_arn" {
  type    = string
  default = ""
}

variable "create_ecr_repos" {
  type    = bool
  default = true
}

variable "broker_image_url" {
  type    = string
  default = ""
}

variable "worker_image_url" {
  type    = string
  default = ""
}

variable "image_tag" {
  type = string
}

# What to notify when the error-rate alarm enters ALARM. Empty means the alarm
# changes state but tells nobody.
variable "alarm_action_arns" {
  type    = list(string)
  default = []
}

# Alarm tuning. Exposed as variables because the worker's behaviour (and so the
# attempt volume) is expected to change.
variable "alarm_period_seconds" {
  type    = number
  default = 60

  validation {
    condition     = var.alarm_period_seconds >= 60 && var.alarm_period_seconds % 60 == 0
    error_message = "alarm_period_seconds must be a multiple of 60 (log-derived metrics are standard resolution)."
  }
}

variable "alarm_min_attempts" {
  type    = number
  default = 20

  validation {
    condition     = var.alarm_min_attempts >= 1
    error_message = "alarm_min_attempts must be at least 1, otherwise the error rate can divide by zero."
  }
}

# Task definition families are account-wide, and the incident agent walks back through a
# family's revisions to find deploy history. Two environments sharing a family would mix
# their histories. Empty keeps the original names.
variable "task_family_prefix" {
  type    = string
  default = ""
}

variable "worker_desired_count" {
  type    = number
  default = 0
}
