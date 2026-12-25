# What part 3 adds to the lab: one Aurora PostgreSQL cluster (writer and reader) in the node subnets, and metrics-server for the CPU
# signal. A root of its own: it can be added to a running lab, and it has to go before the cluster (its network interfaces sit in the
# subnets). Readers that Aurora Auto Scaling adds are not in this state; deploy.sh down removes them first.
terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.75" }
  }
}

variable "region" { type = string }
variable "name" { type = string }
variable "vpc_id" { type = string }
variable "subnet_ids" { type = map(string) }
variable "zones" { type = map(string) }
variable "engine_version" {
  type    = string
  default = "17.9"
}
variable "max_connections" {
  type        = number
  default     = 100
  description = "Far below the default of the class, so that a dozen Pods reach the limit."
}

variable "master_password" {
  type      = string
  ephemeral = true
  sensitive = true
}

provider "aws" {
  region = var.region
  default_tags { tags = { Project = var.name, Part = "03-scaling" } }
}

data "aws_eks_cluster" "this" { name = var.name }

resource "aws_eks_addon" "metrics_server" {
  cluster_name         = var.name
  addon_name           = "metrics-server"
  configuration_values = jsonencode({ nodeSelector = { "zonal.lab/pool" = "system" } })
}

resource "aws_db_subnet_group" "this" {
  name       = "${var.name}-aurora"
  subnet_ids = values(var.subnet_ids)
}

resource "aws_security_group" "db" {
  name        = "${var.name}-aurora"
  description = "PostgreSQL from the nodes of the lab, nothing else"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "nodes" {
  security_group_id            = aws_security_group.db.id
  referenced_security_group_id = data.aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  description                  = "Pods use the security group of their node"
}

resource "aws_rds_cluster_parameter_group" "this" {
  name        = "${var.name}-aurora"
  family      = "aurora-postgresql${split(".", var.engine_version)[0]}"
  description = "a low connection limit"
  parameter {
    name         = "max_connections"
    value        = var.max_connections
    apply_method = "pending-reboot" # read when an instance is created
  }
}

resource "aws_rds_cluster" "this" {
  cluster_identifier              = "${var.name}-aurora"
  engine                          = "aurora-postgresql"
  engine_version                  = var.engine_version
  database_name                   = "lab"
  master_username                 = "lab"
  master_password_wo              = var.master_password # write-only: neither in the state nor in a plan
  master_password_wo_version      = 1
  db_subnet_group_name            = aws_db_subnet_group.this.name
  vpc_security_group_ids          = [aws_security_group.db.id]
  db_cluster_parameter_group_name = aws_rds_cluster_parameter_group.this.name
  storage_encrypted               = true
  backup_retention_period         = 1
  copy_tags_to_snapshot           = true
  skip_final_snapshot             = true # a lab
  apply_immediately               = true
}

resource "aws_rds_cluster_instance" "this" {
  for_each                   = { writer = { zone = "a", tier = 0 }, reader = { zone = "b", tier = 1 } }
  identifier                 = "${var.name}-aurora-${each.key}"
  cluster_identifier         = aws_rds_cluster.this.id
  engine                     = aws_rds_cluster.this.engine
  engine_version             = aws_rds_cluster.this.engine_version
  instance_class             = "db.r7g.large"
  availability_zone          = var.zones[each.value.zone]
  promotion_tier             = each.value.tier
  db_subnet_group_name       = aws_db_subnet_group.this.name
  publicly_accessible        = false
  auto_minor_version_upgrade = false
}

output "cluster" { value = aws_rds_cluster.this.id }
output "writer" { value = aws_rds_cluster.this.endpoint }
output "reader" { value = aws_rds_cluster.this.reader_endpoint }
