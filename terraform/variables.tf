variable "aws_region" {
  description = "AWS region to deploy into."
  type        = string
  default     = "ap-south-1"
}

variable "project_name" {
  description = "Prefix used for resource names and tags."
  type        = string
  default     = "autohealops"
}

variable "admin_cidr" {
  description = "CIDR allowed to reach SSH and the Nagios UI on the monitor node, e.g. \"203.0.113.10/32\". Must not be 0.0.0.0/0."
  type        = string

  validation {
    condition     = can(cidrhost(var.admin_cidr, 0)) && var.admin_cidr != "0.0.0.0/0"
    error_message = "admin_cidr must be a valid CIDR and must not be 0.0.0.0/0."
  }
}

variable "http_cidr" {
  description = "CIDR allowed to reach the demo web application on port 80."
  type        = string
  default     = "0.0.0.0/0"
}

variable "public_key" {
  description = "Contents of the SSH public key (e.g. ~/.ssh/id_ed25519.pub) used for the ubuntu user."
  type        = string
}

variable "vpc_cidr" {
  description = "CIDR block for the VPC."
  type        = string
  default     = "10.0.0.0/16"
}

variable "public_subnet_cidr" {
  description = "CIDR block for the subnet that hosts both nodes."
  type        = string
  default     = "10.0.1.0/24"
}

variable "monitor_instance_type" {
  description = "Instance type for the monitor node. Puppet Server needs roughly 4 GB of RAM to be comfortable."
  type        = string
  default     = "t3.medium"
}

variable "workload_instance_type" {
  description = "Instance type for the workload node."
  type        = string
  default     = "t3.micro"
}

variable "root_volume_gb" {
  description = "Root volume size in GiB for both nodes."
  type        = number
  default     = 20
}
