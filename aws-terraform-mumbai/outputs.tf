output "box_public_ip" {
  description = "Point DNS A records here at cutover (and the temporary *-new test names now)"
  value       = aws_eip.box.public_ip
}

output "box_instance_id" {
  value = aws_instance.box.id
}

output "ecr_registry" {
  value = local.ecr
}

output "ops_bucket" {
  value = aws_s3_bucket.ops.id
}

output "scanner_run_task_network" {
  description = "Network config for one-off scanner tasks (diagnostics)"
  value = {
    subnet         = aws_subnet.private.id
    security_group = aws_security_group.scanner.id
  }
}
