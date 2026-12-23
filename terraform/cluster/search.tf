# The stateful half (CRITERIA.md section 11): a bucket for the OpenSearch remote store, disks for its On-Demand nodes and
# the switch that takes only its Spot nodes away.
resource "aws_s3_bucket" "search" {
  bucket_prefix = "${var.name}-search-"
  force_destroy = true # a lab: 99-down.sh deletes the data with it
}

resource "aws_s3_bucket_public_access_block" "search" {
  bucket                  = aws_s3_bucket.search.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "search" {
  bucket = aws_s3_bucket.search.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "aws:kms" }
    bucket_key_enabled = true
  }
}

# The remote store writes often and small: counted, because requests cost more than the storage here.
resource "aws_s3_bucket_metric" "search" {
  bucket = aws_s3_bucket.search.id
  name   = "all"
}

data "aws_iam_policy_document" "search_bucket" {
  statement {
    sid       = "TlsOnly"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.search.arn, "${aws_s3_bucket.search.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "search" {
  bucket     = aws_s3_bucket.search.id
  policy     = data.aws_iam_policy_document.search_bucket.json
  depends_on = [aws_s3_bucket_public_access_block.search]
}

resource "aws_iam_role" "search" {
  name               = "${var.name}-pod-search"
  assume_role_policy = data.aws_iam_policy_document.pod_assume.json
}

resource "aws_iam_role_policy" "search" {
  name = "only"
  role = aws_iam_role.search.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketMultipartUploads"], Resource = aws_s3_bucket.search.arn },
    { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"], Resource = "${aws_s3_bucket.search.arn}/*" }
  ] })
}

resource "aws_eks_pod_identity_association" "search" {
  cluster_name    = aws_eks_cluster.this.name
  namespace       = "search"
  service_account = "opensearch"
  role_arn        = aws_iam_role.search.arn
}

# Disks for the On-Demand OpenSearch nodes.
resource "aws_iam_role" "ebs_csi" {
  name               = "${var.name}-ebs-csi"
  assume_role_policy = data.aws_iam_policy_document.pod_assume.json
}

resource "aws_iam_role_policy_attachment" "ebs_csi" {
  role       = aws_iam_role.ebs_csi.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"
}

data "aws_eks_addon_version" "ebs_csi" {
  addon_name         = "aws-ebs-csi-driver"
  kubernetes_version = var.kubernetes_version
}

resource "aws_eks_addon" "ebs_csi" {
  cluster_name  = aws_eks_cluster.this.name
  addon_name    = "aws-ebs-csi-driver"
  addon_version = data.aws_eks_addon_version.ebs_csi.version
  pod_identity_association {
    role_arn        = aws_iam_role.ebs_csi.arn
    service_account = "ebs-csi-controller-sa"
  }
  configuration_values = jsonencode({
    controller = { nodeSelector = { "zonal.lab/pool" = "system" }, extraVolumeTags = local.tags }
    node       = { nodeSelector = { "zonal.lab/pool" = "search-data" } } # no daemon on the nodes that do not mount anything
  })
  depends_on = [aws_eks_node_group.system]
}

resource "aws_fis_experiment_template" "search_reclaim" {
  description = "${var.name}: reclaim, OpenSearch search nodes tagged for it"
  role_arn    = aws_iam_role.fis.arn
  stop_condition {
    source = "aws:cloudwatch:alarm"
    value  = aws_cloudwatch_metric_alarm.abort.arn
  }
  action {
    name      = "go"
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
    selection_mode = "ALL"
    resource_tag {
      key   = "Project"
      value = var.name
    }
    resource_tag {
      key   = "karpenter.sh/nodepool"
      value = "search"
    }
    resource_tag {
      key   = "zonal-lab-fault"
      value = "reclaim"
    }
    filter {
      path   = "State.Name"
      values = ["running"]
    }
  }
  tags = { Name = "${var.name}-search-reclaim" }
}

data "aws_prefix_list" "s3" {
  name = "com.amazonaws.${var.region}.s3"
}

resource "aws_ecr_repository" "search" {
  name                 = "${var.name}-opensearch"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true
  encryption_configuration { encryption_type = "AES256" }
}

output "search_bucket" { value = aws_s3_bucket.search.id }
output "search_ecr_url" { value = aws_ecr_repository.search.repository_url }
output "search_fis" { value = aws_fis_experiment_template.search_reclaim.id }
output "s3_cidrs" { value = data.aws_prefix_list.s3.cidr_blocks }
