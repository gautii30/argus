terraform {
  required_version = ">= 1.7.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Application  = "argus"
      Environment  = "staging"
      ManagedBy    = "terraform"
      Stack        = var.name_prefix
      ExpiresAfter = var.expires_after
    }
  }
}
