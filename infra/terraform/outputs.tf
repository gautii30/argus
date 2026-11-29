output "alb_dns_name" {
  value = aws_lb.this.dns_name
}

output "events_queue_url" {
  value = aws_sqs_queue.events.url
}

output "events_dlq_url" {
  value = aws_sqs_queue.dlq.url
}

output "database_endpoint" {
  value     = aws_db_instance.this.endpoint
  sensitive = true
}

output "database_url_secret_arn" {
  value = aws_secretsmanager_secret.database_url.arn
}

output "migration_task_definition_arn" {
  value       = aws_ecs_task_definition.migration.arn
  description = "Run this task explicitly before updating services; there is intentionally no seed task."
}

output "ecs_cluster_arn" {
  value       = aws_ecs_cluster.this.arn
  description = "Cluster used when running the explicit migration task."
}

output "migration_security_group_id" {
  value       = aws_security_group.worker.id
  description = "Attach this security group to the one-off migration task."
}

output "private_subnet_ids" {
  value       = var.private_subnet_ids
  description = "Private subnets for the explicit migration task and application services."
}

output "alarm_topic_arn" {
  value = aws_sns_topic.alarms.arn
}
