terraform {
  required_version = ">= 1.5.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    local = {
      source  = "hashicorp/local"
      version = "~> 2.4"
    }
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      Project   = var.project_name
      ManagedBy = "terraform"
    }
  }
}

locals {
  # These hostnames are referenced by Puppet (site.pp) and Nagios (hosts.cfg).
  # Change them in all three places if you rename them.
  monitor_hostname  = "autoheal-monitor"
  workload_hostname = "autoheal-workload"
}

# ---------------------------------------------------------------------------
# AMI: latest Ubuntu 22.04 LTS from Canonical
# ---------------------------------------------------------------------------
data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720109477"] # Canonical

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd/ubuntu-jammy-22.04-amd64-server-*"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------
module "network" {
  source = "./modules/network"

  name               = var.project_name
  vpc_cidr           = var.vpc_cidr
  public_subnet_cidr = var.public_subnet_cidr
}

# ---------------------------------------------------------------------------
# Security groups
#
#   monitor  : SSH + Nagios web UI from the admin CIDR only. Puppet (8140)
#              from the workload SG only. The incident API (Phase 4) and any
#              database are never exposed.
#   workload : HTTP from the configured CIDR. SSH, NRPE and ICMP from the
#              monitor SG only (no direct SSH from the internet).
# ---------------------------------------------------------------------------
resource "aws_security_group" "monitor" {
  name        = "${var.project_name}-monitor"
  description = "AutoHealOps monitoring and orchestration node"
  vpc_id      = module.network.vpc_id

  tags = { Name = "${var.project_name}-monitor" }
}

resource "aws_security_group" "workload" {
  name        = "${var.project_name}-workload"
  description = "AutoHealOps application workload node"
  vpc_id      = module.network.vpc_id

  tags = { Name = "${var.project_name}-workload" }
}

# --- monitor ingress ---
resource "aws_vpc_security_group_ingress_rule" "monitor_ssh_admin" {
  security_group_id = aws_security_group.monitor.id
  description       = "SSH from admin CIDR"
  cidr_ipv4         = var.admin_cidr
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
}

resource "aws_vpc_security_group_ingress_rule" "monitor_nagios_ui_admin" {
  security_group_id = aws_security_group.monitor.id
  description       = "Nagios web UI from admin CIDR"
  cidr_ipv4         = var.admin_cidr
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_ingress_rule" "monitor_puppet_from_workload" {
  security_group_id            = aws_security_group.monitor.id
  description                  = "Puppet agent to server"
  referenced_security_group_id = aws_security_group.workload.id
  ip_protocol                  = "tcp"
  from_port                    = 8140
  to_port                      = 8140
}

# --- workload ingress ---
resource "aws_vpc_security_group_ingress_rule" "workload_http_public" {
  security_group_id = aws_security_group.workload.id
  description       = "HTTP to the demo application"
  cidr_ipv4         = var.http_cidr
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_ingress_rule" "workload_http_monitor" {
  security_group_id            = aws_security_group.workload.id
  description                  = "HTTP health checks from monitor"
  referenced_security_group_id = aws_security_group.monitor.id
  ip_protocol                  = "tcp"
  from_port                    = 80
  to_port                      = 80
}

resource "aws_vpc_security_group_ingress_rule" "workload_ssh_monitor" {
  security_group_id            = aws_security_group.workload.id
  description                  = "SSH (Ansible, admin jump) from monitor only"
  referenced_security_group_id = aws_security_group.monitor.id
  ip_protocol                  = "tcp"
  from_port                    = 22
  to_port                      = 22
}

resource "aws_vpc_security_group_ingress_rule" "workload_nrpe_monitor" {
  security_group_id            = aws_security_group.workload.id
  description                  = "NRPE from monitor"
  referenced_security_group_id = aws_security_group.monitor.id
  ip_protocol                  = "tcp"
  from_port                    = 5666
  to_port                      = 5666
}

resource "aws_vpc_security_group_ingress_rule" "workload_icmp_monitor" {
  security_group_id            = aws_security_group.workload.id
  description                  = "ICMP host-alive checks from monitor"
  referenced_security_group_id = aws_security_group.monitor.id
  ip_protocol                  = "icmp"
  from_port                    = -1
  to_port                      = -1
}

# --- egress (apt, Puppet repo). Tighten later if you add a NAT/proxy design.
resource "aws_vpc_security_group_egress_rule" "monitor_all" {
  security_group_id = aws_security_group.monitor.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_vpc_security_group_egress_rule" "workload_all" {
  security_group_id = aws_security_group.workload.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# ---------------------------------------------------------------------------
# SSH key
# ---------------------------------------------------------------------------
resource "aws_key_pair" "admin" {
  key_name   = "${var.project_name}-admin"
  public_key = var.public_key
}

# ---------------------------------------------------------------------------
# Instances
# ---------------------------------------------------------------------------
resource "aws_instance" "monitor" {
  ami                         = data.aws_ami.ubuntu.id
  instance_type               = var.monitor_instance_type
  subnet_id                   = module.network.public_subnet_id
  vpc_security_group_ids      = [aws_security_group.monitor.id]
  key_name                    = aws_key_pair.admin.key_name
  associate_public_ip_address = true

  user_data = templatefile("${path.module}/templates/user_data.sh.tftpl", {
    hostname         = local.monitor_hostname
    puppet_server_ip = "127.0.0.1"
  })
  user_data_replace_on_change = true

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required" # IMDSv2 only
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = var.root_volume_gb
    encrypted   = true
  }

  tags = {
    Name = "${var.project_name}-monitor"
    Role = "monitor"
  }
}

resource "aws_instance" "workload" {
  ami                         = data.aws_ami.ubuntu.id
  instance_type               = var.workload_instance_type
  subnet_id                   = module.network.public_subnet_id
  vpc_security_group_ids      = [aws_security_group.workload.id]
  key_name                    = aws_key_pair.admin.key_name
  associate_public_ip_address = true

  user_data = templatefile("${path.module}/templates/user_data.sh.tftpl", {
    hostname         = local.workload_hostname
    puppet_server_ip = aws_instance.monitor.private_ip
  })
  user_data_replace_on_change = true

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required"
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = var.root_volume_gb
    encrypted   = true
  }

  tags = {
    Name = "${var.project_name}-workload"
    Role = "workload"
  }
}

# ---------------------------------------------------------------------------
# Generated Ansible inventory (uses private IPs; Ansible runs on the monitor)
# ---------------------------------------------------------------------------
resource "local_file" "ansible_inventory" {
  filename        = "${path.module}/../ansible/inventory/hosts.ini"
  file_permission = "0644"
  content = templatefile("${path.module}/templates/inventory.ini.tftpl", {
    monitor_hostname  = local.monitor_hostname
    monitor_ip        = aws_instance.monitor.private_ip
    workload_hostname = local.workload_hostname
    workload_ip       = aws_instance.workload.private_ip
  })
}
