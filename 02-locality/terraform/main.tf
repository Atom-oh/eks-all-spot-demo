# Flow logs of the three node subnets that terraform/cluster created, and nothing else. A root of its own, so that the traffic
# measurement can be added to and removed from a running lab. Destroy it before the cluster.
terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.75" }
  }
}

variable "region" { type = string }
variable "name" { type = string }
variable "subnet_ids" { type = map(string) }

provider "aws" {
  region = var.region
  default_tags { tags = { Project = var.name } }
}

resource "aws_s3_bucket" "flow" {
  bucket_prefix = "${var.name}-flow-"
  force_destroy = true # a lab: the logs go with it
}

resource "aws_s3_bucket_public_access_block" "flow" {
  bucket                  = aws_s3_bucket.flow.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_flow_log" "node" {
  for_each                 = var.subnet_ids
  subnet_id                = each.value
  traffic_type             = "ALL"
  log_destination_type     = "s3"
  log_destination          = aws_s3_bucket.flow.arn
  max_aggregation_interval = 60
  log_format               = "$${pkt-srcaddr} $${pkt-dstaddr} $${srcport} $${dstport} $${bytes} $${start} $${end} $${flow-direction} $${log-status} $${pkt-src-aws-service} $${pkt-dst-aws-service}"
  tags                     = { Name = "${var.name}-${each.key}" }
}

output "bucket" { value = aws_s3_bucket.flow.id }
