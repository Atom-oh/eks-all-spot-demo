output "name" { value = var.name }
output "region" { value = var.region }
output "zones" { value = { for k, z in var.zones : k => z.az } }
output "cluster_endpoint" { value = aws_eks_cluster.this.endpoint }
output "cluster_ca" { value = aws_eks_cluster.this.certificate_authority[0].data }
output "access_instance_id" { value = aws_instance.access.id }
output "node_subnet_ids" { value = { for k, s in aws_subnet.node : k => s.id } }
output "node_role_name" { value = module.karpenter.node_iam_role_name }
output "queue_name" { value = module.karpenter.queue_name }
output "ecr_url" { value = aws_ecr_repository.app.repository_url }
output "nat_gateway_id" { value = aws_nat_gateway.this.id }
output "vpc_id" { value = data.aws_vpc.this.id }
output "abort_alarm" { value = aws_cloudwatch_metric_alarm.abort.alarm_name }
output "flow_bucket" { value = one(aws_s3_bucket.flow[*].id) }
output "fis" {
  value = {
    zone_down    = { for k in keys(var.zones) : k => aws_fis_experiment_template.zone_down[k].id }
    spot_reclaim = { for k, t in aws_fis_experiment_template.spot_reclaim : k => t.id }
    no_capacity  = { for k in keys(var.zones) : k => aws_fis_experiment_template.no_capacity[k].id }
    long = {
      zone_down   = { for k in keys(var.zones) : k => aws_fis_experiment_template.zone_down["${k}-long"].id }
      no_capacity = { for k in keys(var.zones) : k => aws_fis_experiment_template.no_capacity["${k}-long"].id }
    }
  }
}
