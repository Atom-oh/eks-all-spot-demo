# NOT APPLIED, NOT TESTED. Off by default: nothing else in this sample needs it. Validated and planned only.
#
# Optional and separate on purpose: it has its own state, so it can be added to or removed from a running lab,
# and `terraform destroy` of the cluster never takes the IPv6 range away from somebody else who started using it.
# scripts/99-down.sh checks that before it destroys this root.
#
# Side effect outside this code: associating an IPv6 range makes AWS add rule 101 (allow ::/0) to the VPC's
# *default* network ACL if nobody ever edited it. Terraform does not show that in the plan.
terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.75" }
  }
}

variable "region" { type = string }
variable "vpc_name" { type = string }
variable "name" {
  type    = string
  default = "zonal-spot-lab"
}

provider "aws" {
  region = var.region
  default_tags { tags = { Project = var.name } }
}

data "aws_vpc" "this" {
  filter {
    name   = "tag:Name"
    values = [var.vpc_name]
  }
}

resource "aws_vpc_ipv6_cidr_block_association" "this" {
  vpc_id                           = data.aws_vpc.this.id
  assign_generated_ipv6_cidr_block = true
}

resource "aws_egress_only_internet_gateway" "this" {
  vpc_id = data.aws_vpc.this.id
  tags   = { Name = var.name }
}

# The last three /64 of the /56, far away from where a console user would start.
output "ipv6_subnet_cidrs" {
  value = { for i, z in ["a", "b", "c"] : z => cidrsubnet(aws_vpc_ipv6_cidr_block_association.this.ipv6_cidr_block, 8, 253 + i) }
}
output "egress_only_gateway_id" { value = aws_egress_only_internet_gateway.this.id }
