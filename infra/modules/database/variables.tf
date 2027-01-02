variable "subnets" {
  type = list(string)
}

variable "username" {
  type      = string
  sensitive = true
}

variable "password" {
  type      = string
  sensitive = true
}

variable "rds_security_group_id" {
  type = string
}

variable "multi_az" {
  type    = bool
  default = false
}

# The defaults suit a database that is destroyed after every session.
variable "subnet_group_name" {
  type    = string
  default = "main" # unique per account and region, so a second environment must change it
}

variable "storage_encrypted" {
  type    = bool
  default = false
}

variable "backup_retention_period" {
  type    = number
  default = null # leave it to the provider
}

variable "deletion_protection" {
  type    = bool
  default = false
}

variable "skip_final_snapshot" {
  type    = bool
  default = true
}

variable "final_snapshot_identifier" {
  type    = string
  default = null
}
