output "monitor_public_ip" {
  description = "Public IP of the monitor node (SSH and Nagios UI, restricted to admin_cidr)."
  value       = aws_instance.monitor.public_ip
}

output "admin_cidr" {
  description = "CIDR allowed to reach SSH and the Nagios UI on the monitor node."
  value       = var.admin_cidr
}

output "monitor_private_ip" {
  description = "Private IP of the monitor node."
  value       = aws_instance.monitor.private_ip
}

output "workload_public_ip" {
  description = "Public IP of the workload node (HTTP only)."
  value       = aws_instance.workload.public_ip
}

output "workload_private_ip" {
  description = "Private IP of the workload node (used by Nagios, Ansible and Puppet)."
  value       = aws_instance.workload.private_ip
}

output "ssh_monitor" {
  description = "SSH command for the monitor node."
  value       = "ssh ubuntu@${aws_instance.monitor.public_ip}"
}

output "ssh_workload_via_monitor" {
  description = "SSH to the workload node through the monitor (workload SSH is not exposed publicly)."
  value       = "ssh -J ubuntu@${aws_instance.monitor.public_ip} ubuntu@${aws_instance.workload.private_ip}"
}

output "nagios_url" {
  description = "Nagios web UI (restricted to admin_cidr)."
  value       = "http://${aws_instance.monitor.public_ip}/nagios4/"
}

output "workload_url" {
  description = "Demo application URL."
  value       = "http://${aws_instance.workload.public_ip}/"
}
