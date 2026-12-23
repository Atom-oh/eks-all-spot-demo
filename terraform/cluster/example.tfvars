# Copy to terraform.tfvars (git-ignored) and fill in your own VPC.
region             = "ap-northeast-2"
vpc_name           = "my-existing-vpc"
access_subnet_cidr = "192.168.44.0/28"
zones = {
  a = { az = "ap-northeast-2a", cidr = "192.168.32.0/22" }
  b = { az = "ap-northeast-2b", cidr = "192.168.36.0/22" }
  c = { az = "ap-northeast-2c", cidr = "192.168.40.0/22" }
}
