data "aws_vpc" "this" {
  filter {
    name   = "tag:Name"
    values = [var.vpc_name]
  }
}

resource "aws_subnet" "node" {
  for_each                        = var.zones
  vpc_id                          = data.aws_vpc.this.id
  availability_zone               = each.value.az
  cidr_block                      = each.value.cidr
  map_public_ip_on_launch         = false
  ipv6_cidr_block                 = lookup(var.ipv6_subnet_cidrs, each.key, null)
  assign_ipv6_address_on_creation = contains(keys(var.ipv6_subnet_cidrs), each.key)
  # No kubernetes.io/role/internal-elb tag: a load balancer controller of another cluster in this shared VPC would
  # discover these subnets by it and place its load balancers here.
  tags = {
    Name                     = "${var.name}-node-${each.key}"
    "karpenter.sh/discovery" = var.name
  }
}

# Regional NAT gateway, manual mode: one gateway that is present in all three zones, so one route is enough and no
# public subnet is needed. Manual, because automatic mode may take up to an hour to grow into a new zone.
resource "aws_eip" "nat" {
  for_each = var.zones
  domain   = "vpc"
  tags     = { Name = "${var.name}-nat-${each.key}" }
}

resource "aws_nat_gateway" "this" {
  vpc_id            = data.aws_vpc.this.id
  availability_mode = "regional"
  connectivity_type = "public"
  dynamic "availability_zone_address" {
    for_each = var.zones
    content {
      availability_zone = availability_zone_address.value.az
      allocation_ids    = [aws_eip.nat[availability_zone_address.key].id]
    }
  }
  tags = { Name = var.name }
}

resource "aws_route_table" "node" {
  vpc_id = data.aws_vpc.this.id
  tags   = { Name = "${var.name}-node" }
}

resource "aws_route" "nat" {
  route_table_id         = aws_route_table.node.id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = aws_nat_gateway.this.id
}

resource "aws_route" "ipv6" {
  count                       = var.egress_only_gateway_id == null ? 0 : 1
  route_table_id              = aws_route_table.node.id
  destination_ipv6_cidr_block = "::/0"
  egress_only_gateway_id      = var.egress_only_gateway_id
}

resource "aws_route_table_association" "node" {
  for_each       = var.zones
  subnet_id      = aws_subnet.node[each.key].id
  route_table_id = aws_route_table.node.id
}

# Free, and keeps image layers off the NAT gateway. Own endpoint: the existing one belongs to other route tables.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = data.aws_vpc.this.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.node.id]
  tags              = { Name = "${var.name}-s3" }
}

# kubectl path: laptop -> Session Manager -> this host -> private API endpoint. No inbound rule, no public address.
resource "aws_subnet" "access" {
  vpc_id            = data.aws_vpc.this.id
  availability_zone = var.zones["b"].az
  cidr_block        = var.access_subnet_cidr
  tags              = { Name = "${var.name}-access" }
}

resource "aws_route_table_association" "access" {
  subnet_id      = aws_subnet.access.id
  route_table_id = aws_route_table.node.id
}

resource "aws_security_group" "access" {
  name        = "${var.name}-access"
  description = "Session Manager host, no inbound"
  vpc_id      = data.aws_vpc.this.id
}

resource "aws_vpc_security_group_egress_rule" "access" {
  security_group_id = aws_security_group.access.id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_iam_role" "access" {
  name               = "${var.name}-access"
  assume_role_policy = data.aws_iam_policy_document.assume["ec2"].json
}

resource "aws_iam_role_policy_attachment" "access" {
  role       = aws_iam_role.access.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "access" {
  name = "${var.name}-access"
  role = aws_iam_role.access.name
}

resource "aws_instance" "access" {
  ami                         = data.aws_ssm_parameter.al2023.insecure_value
  instance_type               = "t4g.small"
  subnet_id                   = aws_subnet.access.id
  vpc_security_group_ids      = [aws_security_group.access.id]
  iam_instance_profile        = aws_iam_instance_profile.access.name
  associate_public_ip_address = false
  metadata_options { http_tokens = "required" }
  root_block_device {
    volume_type = "gp3"
    encrypted   = true
  }
  volume_tags = local.tags
  tags        = { Name = "${var.name}-access" }
  depends_on  = [aws_route.nat]
  lifecycle { ignore_changes = [ami] }
}
