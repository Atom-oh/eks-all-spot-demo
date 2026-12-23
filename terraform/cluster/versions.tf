terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.75" }
  }
}

provider "aws" {
  region = var.region
  default_tags { tags = local.tags }
  ignore_tags { keys = var.ignore_tag_keys }
}

locals {
  tags = { Project = var.name }
}
