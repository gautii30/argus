variable "aws_region" {
  type        = string
  description = "AWS region for the stack."
  default     = "us-east-1"
}

variable "environment" {
  type        = string
  description = "Deployment environment name."
  default     = "production"
}

variable "name_prefix" {
  type        = string
  description = "Prefix for ARGUS resources."
  default     = "argus-production"
}

variable "vpc_id" {
  type        = string
  description = "Existing VPC containing public ALB and private application/database subnets."
}

variable "public_subnet_ids" {
  type        = list(string)
  description = "At least two public subnets for the ALB."
  validation {
    condition     = length(var.public_subnet_ids) >= 2
    error_message = "At least two public subnets are required."
  }
}

variable "private_subnet_ids" {
  type        = list(string)
  description = "At least two private subnets for Fargate tasks."
  validation {
    condition     = length(var.private_subnet_ids) >= 2
    error_message = "At least two private application subnets are required."
  }
}

variable "database_subnet_ids" {
  type        = list(string)
  description = "At least two isolated/private subnets for RDS."
  validation {
    condition     = length(var.database_subnet_ids) >= 2
    error_message = "At least two database subnets are required."
  }
}

variable "certificate_arn" {
  type        = string
  description = "ACM certificate ARN covering the web and API hostnames."
}

variable "web_hostname" {
  type        = string
  description = "Dashboard hostname, for example argus.example.com."
}

variable "api_hostname" {
  type        = string
  description = "API hostname baked into the web image and routed by the ALB."
}

variable "web_image" {
  type        = string
  description = "Immutable web image URI including digest or unique tag."
}

variable "python_image" {
  type        = string
  description = "Immutable API/worker/migration image URI including digest or unique tag."
}

variable "api_desired_count" {
  type    = number
  default = 2
}

variable "web_desired_count" {
  type    = number
  default = 2
}

variable "worker_desired_count" {
  type    = number
  default = 2
}

variable "rds_instance_class" {
  type        = string
  description = "Re-measure in staging before changing production capacity."
  default     = "db.t4g.small"
}

variable "alarm_email" {
  type        = string
  description = "Optional email endpoint. Confirmation is required before notifications flow."
  default     = ""
}
