variable "region" { type = string }

variable "name" {
  type        = string
  default     = "zonal-spot-lab"
  description = "Cluster name, prefix of every name and value of the Project tag. Cleanup and FIS select by it."
}

variable "vpc_name" {
  type        = string
  description = "Name tag of the existing VPC. This code never creates or changes a VPC."
}

variable "zones" {
  type        = map(object({ az = string, cidr = string }))
  description = "Keys a, b, c. New private subnets, one per zone; the CIDRs must be free in the VPC."
}

variable "access_subnet_cidr" {
  type        = string
  description = "A /28 for the Session Manager host that forwards kubectl to the private API endpoint."
}

variable "kubernetes_version" {
  type    = string
  default = "1.37"
}

variable "system_nodes" {
  type        = object({ type = string, size = number })
  default     = { type = "m7g.xlarge", size = 3 }
  description = "On-Demand nodes for controllers, Prometheus and the load clients. size = 0 parks the lab."
}

variable "ipv6_subnet_cidrs" {
  type        = map(string)
  default     = {}
  description = "Optional, from terraform/ipv6. Adding or removing it changes the subnets in place, never the cluster."
}

variable "egress_only_gateway_id" {
  type        = string
  default     = null
  description = "Optional, from terraform/ipv6."
}

variable "flow_logs" {
  type        = bool
  default     = false
  description = "VPC flow logs of the new subnets only, to S3. Turn on for the traffic cost measurement."
}

variable "audit_log" {
  type        = bool
  default     = false
  description = "Audit log of the API server to CloudWatch Logs. Only for the runs that ask who deleted something: it is billed by volume."
}

variable "ignore_tag_keys" {
  type        = list(string)
  default     = []
  description = "Tags that other automation in the account adds to instances. Terraform leaves them alone."
}
