variable "aws_region" {
  type        = string
  description = "Region for every regional resource."
  default     = "ap-south-1"
}

variable "name_prefix" {
  type    = string
  default = "argus-staging"
}

variable "expires_after" {
  type        = string
  description = "Informational tag: planned teardown date (teardown is never automatic)."
  default     = "2026-11-02"
}

variable "instance_type" {
  type        = string
  description = "Graviton (arm64) to match the linux/arm64 images built and tested locally."
  default     = "t4g.medium"
  validation {
    condition     = can(regex("^t4g\\.", var.instance_type))
    error_message = "Images are built for linux/arm64; use a t4g (Graviton) instance type."
  }
}

variable "root_volume_gb" {
  type    = number
  default = 20
}

variable "ssh_ingress_cidr" {
  type        = string
  description = "The operator's current public IP as a /32. The only inbound rule."
  validation {
    condition     = can(regex("^\\d{1,3}(\\.\\d{1,3}){3}/32$", var.ssh_ingress_cidr))
    error_message = "ssh_ingress_cidr must be a single IPv4 address in /32 form."
  }
}

variable "ssh_public_key" {
  type        = string
  description = "Public half of an operator-held key pair (the private key never leaves the laptop)."
}

variable "termination_protection" {
  type        = bool
  description = "Keep true while the stack is in use; teardown sets it to false explicitly."
  default     = true
}

variable "budget_limit_usd" {
  type    = number
  default = 10
}

variable "budget_email" {
  type        = string
  description = "Recipient of AWS Budgets alerts."
}

variable "instance_role_boundary_policy_name" {
  type        = string
  description = "Administrator-created permissions boundary required by the deployer's IAM policy."
  default     = "ArgusStagingInstanceBoundary"
}

variable "enable_ssm" {
  type        = bool
  description = "Session Manager port forwarding (no inbound port). Needs boundary v2 first."
  default     = false
}

variable "enable_ssh_ingress" {
  type        = bool
  description = "Keep TCP 22 from ssh_ingress_cidr. Set false only after SSM access is verified."
  default     = true
}
