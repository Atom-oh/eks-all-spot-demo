data "aws_iam_policy_document" "assume" {
  for_each = { ec2 = ["ec2.amazonaws.com", ["sts:AssumeRole"]], eks = ["eks.amazonaws.com", ["sts:AssumeRole", "sts:TagSession"]], fis = ["fis.amazonaws.com", ["sts:AssumeRole"]] }
  statement {
    actions = each.value[1]
    principals {
      type        = "Service"
      identifiers = [each.value[0]]
    }
  }
}

resource "aws_iam_role" "cluster" {
  name               = "${var.name}-cluster"
  assume_role_policy = data.aws_iam_policy_document.assume["eks"].json
}

resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_eks_cluster" "this" {
  name                          = var.name
  version                       = var.kubernetes_version
  role_arn                      = aws_iam_role.cluster.arn
  bootstrap_self_managed_addons = false
  vpc_config {
    subnet_ids              = [for s in aws_subnet.node : s.id]
    endpoint_private_access = true
    endpoint_public_access  = false
  }
  enabled_cluster_log_types = var.audit_log ? ["audit"] : []
  kubernetes_network_config { ip_family = "ipv4" } # fixed at creation; IPv6 egress can be added later
  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = true
  }
  upgrade_policy { support_type = "STANDARD" }
  depends_on = [aws_iam_role_policy_attachment.cluster, aws_cloudwatch_log_group.audit]
}

# Who created and deleted what, with the time of the API server. Made here and not by EKS, so that it goes with the rest.
resource "aws_cloudwatch_log_group" "audit" {
  count             = var.audit_log ? 1 : 0
  name              = "/aws/eks/${var.name}/cluster"
  retention_in_days = 1
}

# Nodes use the cluster security group that EKS creates (it only admits itself). Karpenter finds it by this tag.
resource "aws_ec2_tag" "cluster_sg" {
  for_each    = { "karpenter.sh/discovery" = var.name, Project = var.name }
  resource_id = aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
  key         = each.key
  value       = each.value
}

resource "aws_vpc_security_group_ingress_rule" "api_from_access" {
  security_group_id            = aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
  referenced_security_group_id = aws_security_group.access.id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  description                  = "kubectl through the Session Manager host"
}

module "karpenter" {
  source  = "terraform-aws-modules/eks/aws//modules/karpenter"
  version = "21.30.2"

  cluster_name                  = aws_eks_cluster.this.name
  namespace                     = "karpenter"
  iam_role_name                 = "${var.name}-karpenter"
  iam_role_use_name_prefix      = false
  enable_inline_policy          = true # the managed policy would exceed the 6,144 character limit
  node_iam_role_name            = "${var.name}-node"
  node_iam_role_use_name_prefix = false
  queue_name                    = var.name
  rule_name_prefix              = "zsl-"
}

resource "aws_eks_addon" "before_nodes" {
  for_each                    = toset(["vpc-cni", "kube-proxy", "eks-pod-identity-agent"])
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = each.key
  addon_version               = data.aws_eks_addon_version.this[each.key].version
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
  configuration_values = each.key == "vpc-cni" ? jsonencode({
    enableNetworkPolicy = "true"
    env = {
      ENABLE_PREFIX_DELEGATION = "true"
      WARM_PREFIX_TARGET       = "1"
      ENABLE_V6_EGRESS         = tostring(length(var.ipv6_subnet_cidrs) > 0)
    }
    init = { env = { ENABLE_V6_EGRESS = tostring(length(var.ipv6_subnet_cidrs) > 0) } }
  }) : null
}

resource "aws_eks_addon" "coredns" {
  cluster_name  = aws_eks_cluster.this.name
  addon_name    = "coredns"
  addon_version = data.aws_eks_addon_version.this["coredns"].version
  configuration_values = jsonencode({
    replicaCount = 3
    nodeSelector = { "zonal.lab/pool" = "system" }
    topologySpreadConstraints = [{
      maxSkew       = 1, topologyKey = "topology.kubernetes.io/zone", whenUnsatisfiable = "ScheduleAnyway"
      labelSelector = { matchLabels = { "k8s-app" = "kube-dns" } }
    }]
  })
  depends_on = [aws_eks_node_group.system]
}

data "aws_eks_addon_version" "this" {
  for_each           = toset(["vpc-cni", "kube-proxy", "eks-pod-identity-agent", "coredns"])
  addon_name         = each.key
  kubernetes_version = var.kubernetes_version
}

resource "aws_launch_template" "system" {
  name                   = "${var.name}-system"
  update_default_version = true
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = 40
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }
  dynamic "tag_specifications" {
    for_each = ["instance", "volume", "network-interface"]
    content {
      resource_type = tag_specifications.value
      tags          = merge(local.tags, { Name = "${var.name}-system" })
    }
  }
}

resource "aws_eks_node_group" "system" {
  cluster_name    = aws_eks_cluster.this.name
  node_group_name = "system"
  node_role_arn   = module.karpenter.node_iam_role_arn
  subnet_ids      = [for s in aws_subnet.node : s.id]
  ami_type        = "AL2023_ARM_64_STANDARD"
  capacity_type   = "ON_DEMAND"
  instance_types  = [var.system_nodes.type]
  labels          = { "zonal.lab/pool" = "system" }
  launch_template {
    id      = aws_launch_template.system.id
    version = aws_launch_template.system.latest_version
  }
  scaling_config {
    min_size     = var.system_nodes.size
    desired_size = var.system_nodes.size
    max_size     = max(var.system_nodes.size, 3)
  }
  depends_on = [aws_eks_addon.before_nodes, aws_route.nat, module.karpenter]
}

resource "aws_ecr_repository" "app" {
  name                 = var.name
  force_delete         = true
  image_tag_mutability = "IMMUTABLE"
}
