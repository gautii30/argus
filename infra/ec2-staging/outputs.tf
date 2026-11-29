output "instance_id" {
  value = aws_instance.this.id
}

output "public_ip" {
  value = aws_instance.this.public_ip
}

output "ami_id" {
  value = aws_instance.this.ami
}

output "events_queue_url" {
  value = aws_sqs_queue.events.url
}

output "events_dlq_url" {
  value = aws_sqs_queue.dlq.url
}

output "ssh_tunnel_command" {
  value = "ssh -i ~/.ssh/argus-staging-ed25519 -N -L 3000:127.0.0.1:3000 -L 8000:127.0.0.1:8000 ec2-user@${aws_instance.this.public_ip}"
}

output "ssm_port_forward_commands" {
  value = var.enable_ssm ? [
    "aws ssm start-session --region ${var.aws_region} --target ${aws_instance.this.id} --document-name ArgusStagingPortForward --parameters portNumber=3000,localPortNumber=23000",
    "aws ssm start-session --region ${var.aws_region} --target ${aws_instance.this.id} --document-name ArgusStagingPortForward --parameters portNumber=8000,localPortNumber=28000",
  ] : []
}
