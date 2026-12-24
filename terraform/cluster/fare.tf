# What the fare sale application needs: one table, a free way to it, one queue for the reclaim controller, and least
# privilege per service account. Everything is new; nothing that belongs to somebody else in the account is changed.
resource "aws_dynamodb_table" "ledger" {
  name         = "${var.name}-ledger"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  attribute {
    name = "pk"
    type = "S"
  }
  on_demand_throughput { # a ceiling for mistakes; the largest test needs about half of it
    max_write_request_units = 10000
    max_read_request_units  = 20000
  }
  ttl {
    attribute_name = "exp"
    enabled        = true
  }
  # A real ledger also wants point_in_time_recovery and deletion_protection_enabled.
}

# Own endpoint with only our route table: the existing one in this VPC belongs to other route tables.
resource "aws_vpc_endpoint" "dynamodb" {
  vpc_id            = data.aws_vpc.this.id
  service_name      = "com.amazonaws.${var.region}.dynamodb"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.node.id]
  tags              = { Name = "${var.name}-dynamodb" }
}

data "aws_prefix_list" "dynamodb" {
  name = "com.amazonaws.${var.region}.dynamodb"
}

# The controller gets the same events as Karpenter, but at once. Karpenter's own queue is delayed by scripts/04-app.sh.
resource "aws_sqs_queue" "guard" {
  name                      = "${var.name}-guard"
  message_retention_seconds = 300
  sqs_managed_sse_enabled   = true
}

resource "aws_cloudwatch_event_rule" "guard" {
  for_each = {
    notice = { "detail-type" = ["EC2 Spot Instance Interruption Warning"] }
    gone   = { "detail-type" = ["EC2 Instance State-change Notification"], detail = { state = ["shutting-down", "terminated"] } }
  }
  name          = "zsl-guard-${each.key}"
  event_pattern = jsonencode(merge({ source = ["aws.ec2"] }, each.value))
}

resource "aws_cloudwatch_event_target" "guard" {
  for_each = aws_cloudwatch_event_rule.guard
  rule     = each.value.name
  arn      = aws_sqs_queue.guard.arn
}

data "aws_iam_policy_document" "guard_queue" {
  statement {
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.guard.arn]
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [for r in aws_cloudwatch_event_rule.guard : r.arn]
    }
  }
}

resource "aws_sqs_queue_policy" "guard" {
  queue_url = aws_sqs_queue.guard.url
  policy    = data.aws_iam_policy_document.guard_queue.json
}

locals {
  pod_roles = { # service account in namespace "fare" -> what it may do
    app   = { actions = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"], arn = aws_dynamodb_table.ledger.arn }
    load  = { actions = ["dynamodb:BatchGetItem", "dynamodb:BatchWriteItem"], arn = aws_dynamodb_table.ledger.arn }
    guard = { actions = ["sqs:ReceiveMessage", "sqs:DeleteMessage"], arn = aws_sqs_queue.guard.arn }
  }
}

data "aws_iam_policy_document" "pod_assume" {
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "pod" {
  for_each           = local.pod_roles
  name               = "${var.name}-pod-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.pod_assume.json
}

resource "aws_iam_role_policy" "pod" {
  for_each = local.pod_roles
  name     = "only"
  role     = aws_iam_role.pod[each.key].id
  policy   = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = each.value.actions, Resource = each.value.arn }] })
}

resource "aws_eks_pod_identity_association" "pod" {
  for_each        = local.pod_roles
  cluster_name    = aws_eks_cluster.this.name
  namespace       = "fare"
  service_account = each.key
  role_arn        = aws_iam_role.pod[each.key].arn
}

# ---- faults: only instances that carry all three tags. bench/strike.py never starts this template itself. It copies it
# with a tag value of its own for every run, so the nodes that are hit are exactly the ones that were chosen and recorded. How many Spot
# instances one experiment may interrupt is an account quota (default 5).
locals {
  node_faults = {
    reclaim   = { action = "aws:ec2:send-spot-instance-interruptions", type = "aws:ec2:spot-instance", key = "SpotInstances", params = { durationBeforeInterruption = "PT2M" } }
    terminate = { action = "aws:ec2:terminate-instances", type = "aws:ec2:instance", key = "Instances", params = {} }
  }
}

resource "aws_fis_experiment_template" "nodes" {
  for_each    = local.node_faults
  description = "${var.name}: ${each.key}, application nodes tagged for it"
  role_arn    = aws_iam_role.fis.arn
  stop_condition {
    source = "aws:cloudwatch:alarm"
    value  = aws_cloudwatch_metric_alarm.abort.arn
  }
  action {
    name      = "go"
    action_id = each.value.action
    dynamic "parameter" {
      for_each = each.value.params
      content {
        key   = parameter.key
        value = parameter.value
      }
    }
    target {
      key   = each.value.key
      value = "nodes"
    }
  }
  target {
    name           = "nodes"
    resource_type  = each.value.type
    selection_mode = "ALL"
    resource_tag {
      key   = "Project"
      value = var.name
    }
    resource_tag {
      key   = "karpenter.sh/nodepool"
      value = "app"
    }
    resource_tag {
      key   = "zonal-lab-fault"
      value = each.key
    }
    filter {
      path   = "State.Name"
      values = ["running"]
    }
  }
  tags = { Name = "${var.name}-${each.key}" }
}

resource "aws_fis_experiment_template" "no_capacity_anywhere" {
  description = "${var.name}: no new instances in any of the three zones"
  role_arn    = aws_iam_role.fis.arn
  stop_condition {
    source = "aws:cloudwatch:alarm"
    value  = aws_cloudwatch_metric_alarm.abort.arn
  }
  action {
    name      = "ice"
    action_id = "aws:ec2:api-insufficient-instance-capacity-error"
    parameter {
      key   = "duration"
      value = "PT5M"
    }
    parameter {
      key   = "availabilityZoneIdentifiers"
      value = join(",", [for z in var.zones : z.az])
    }
    parameter {
      key   = "percentage"
      value = "100"
    }
    target {
      key   = "Roles"
      value = "karpenter"
    }
  }
  target {
    name           = "karpenter"
    resource_type  = "aws:iam:role"
    selection_mode = "ALL"
    resource_arns  = [module.karpenter.iam_role_arn]
  }
  tags = { Name = "${var.name}-no-capacity-anywhere" }
}

output "table" { value = aws_dynamodb_table.ledger.name }
output "guard_queue_url" { value = aws_sqs_queue.guard.url }
output "dynamodb_cidrs" { value = data.aws_prefix_list.dynamodb.cidr_blocks }
output "node_fis" { value = merge({ for k, t in aws_fis_experiment_template.nodes : k => t.id }, { no_capacity_anywhere = aws_fis_experiment_template.no_capacity_anywhere.id }) }
