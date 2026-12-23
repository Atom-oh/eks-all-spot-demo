# Every experiment stops when somebody (or scripts/watchdog) puts 1 into the Abort metric.
resource "aws_cloudwatch_metric_alarm" "abort" {
  alarm_name          = "${var.name}-abort"
  namespace           = var.name
  metric_name         = "Abort"
  statistic           = "Maximum"
  period              = 10
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
}

resource "aws_iam_role" "fis" {
  name               = "${var.name}-fis"
  assume_role_policy = data.aws_iam_policy_document.assume["fis"].json
}

resource "aws_iam_role_policy_attachment" "fis" {
  for_each   = toset(["AWSFaultInjectionSimulatorNetworkAccess", "AWSFaultInjectionSimulatorEC2Access"])
  role       = aws_iam_role.fis.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/${each.key}"
}

data "aws_iam_policy_document" "fis_ice" {
  statement {
    actions   = ["ec2:InjectApiError"]
    resources = ["*"]
    condition {
      test     = "ForAnyValue:StringEquals"
      variable = "ec2:FisActionId"
      values   = ["aws:ec2:api-insufficient-instance-capacity-error"]
    }
    condition {
      test     = "ForAnyValue:StringEquals"
      variable = "ec2:FisTargetArns"
      values   = [module.karpenter.iam_role_arn]
    }
  }
}

resource "aws_iam_role_policy" "fis_ice" {
  name   = "ice"
  role   = aws_iam_role.fis.id
  policy = data.aws_iam_policy_document.fis_ice.json
}

# a, b, c take five minutes; a-long, b-long, c-long take thirty (CRITERIA.md section 9).
locals {
  faults = merge([for k, z in var.zones : {
    (k)         = { zone = k, az = z.az, duration = "PT5M" }
    "${k}-long" = { zone = k, az = z.az, duration = "PT30M" }
  }]...)
}

# One zone dark: only the one new subnet named here, by ARN.
resource "aws_fis_experiment_template" "zone_down" {
  for_each    = local.faults
  description = "${var.name}: cut the node subnet of zone ${each.key}"
  role_arn    = aws_iam_role.fis.arn
  stop_condition {
    source = "aws:cloudwatch:alarm"
    value  = aws_cloudwatch_metric_alarm.abort.arn
  }
  action {
    name      = "cut"
    action_id = "aws:network:disrupt-connectivity"
    parameter {
      key   = "duration"
      value = each.value.duration
    }
    parameter {
      key   = "scope"
      value = "all"
    }
    target {
      key   = "Subnets"
      value = "subnet"
    }
  }
  target {
    name           = "subnet"
    resource_type  = "aws:ec2:subnet"
    selection_mode = "ALL"
    resource_arns  = [aws_subnet.node[each.value.zone].arn]
  }
  tags = { Name = "${var.name}-zone-down-${each.key}" }
}

# Real Spot interruption notices, for at most two nodes of the surge pool in one zone.
resource "aws_fis_experiment_template" "spot_reclaim" {
  for_each    = var.zones
  description = "${var.name}: reclaim Spot nodes in zone ${each.key}"
  role_arn    = aws_iam_role.fis.arn
  stop_condition {
    source = "aws:cloudwatch:alarm"
    value  = aws_cloudwatch_metric_alarm.abort.arn
  }
  action {
    name      = "reclaim"
    action_id = "aws:ec2:send-spot-instance-interruptions"
    parameter {
      key   = "durationBeforeInterruption"
      value = "PT2M"
    }
    target {
      key   = "SpotInstances"
      value = "nodes"
    }
  }
  target {
    name           = "nodes"
    resource_type  = "aws:ec2:spot-instance"
    selection_mode = "COUNT(2)"
    resource_tag {
      key   = "Project"
      value = var.name
    }
    resource_tag {
      key   = "karpenter.sh/nodepool"
      value = "surge-spot"
    }
    filter {
      path   = "Placement.AvailabilityZone"
      values = [each.value.az]
    }
    filter {
      path   = "State.Name"
      values = ["running"]
    }
  }
  tags = { Name = "${var.name}-spot-reclaim-${each.key}" }
}

# EC2 answers Karpenter with InsufficientInstanceCapacity in one zone. It cannot tell Spot from On-Demand.
resource "aws_fis_experiment_template" "no_capacity" {
  for_each    = local.faults
  description = "${var.name}: no new instances in zone ${each.key}"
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
      value = each.value.duration
    }
    parameter {
      key   = "availabilityZoneIdentifiers"
      value = each.value.az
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
  tags = { Name = "${var.name}-no-capacity-${each.key}" }
}

# Bytes per path and zone. Off unless the traffic cost is being measured.
data "aws_caller_identity" "me" {}

resource "aws_s3_bucket" "flow" {
  count         = var.flow_logs ? 1 : 0
  bucket_prefix = "${var.name}-flow-"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "flow" {
  count                   = var.flow_logs ? 1 : 0
  bucket                  = aws_s3_bucket.flow[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_flow_log" "node" {
  for_each                 = var.flow_logs ? var.zones : {}
  subnet_id                = aws_subnet.node[each.key].id
  traffic_type             = "ALL"
  log_destination_type     = "s3"
  log_destination          = aws_s3_bucket.flow[0].arn
  max_aggregation_interval = 60
  log_format               = "$${az-id} $${interface-id} $${flow-direction} $${pkt-srcaddr} $${pkt-dstaddr} $${srcport} $${dstport} $${bytes} $${start} $${end} $${traffic-path}"
  tags                     = { Name = "${var.name}-${each.key}" }
}
