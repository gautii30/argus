# ARGUS temporary staging (Option A): one EC2 instance running Docker Compose, real SQS + DLQ,
# an instance role for SQS, SSH-only ingress. Deliberately absent: ECS/Fargate, RDS, ECR, ALB,
# NAT gateways, WAF, custom CloudWatch, Secrets Manager, Elastic IP.

data "aws_caller_identity" "current" {}

data "aws_ssm_parameter" "al2023_arm64" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

locals {
  subnet_id = sort(data.aws_subnets.default.ids)[0]
}

# --- SQS: events queue with a dead-letter queue ---------------------------------------------

resource "aws_sqs_queue" "dlq" {
  name                      = "${var.name_prefix}-events-dlq"
  message_retention_seconds = 1209600 # 14 days, to inspect poison messages
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "events" {
  name                       = "${var.name_prefix}-events"
  visibility_timeout_seconds = 30     # worker persists one batch of <= 10 events well within this
  receive_wait_time_seconds  = 10     # long polling, matches the worker's WaitTimeSeconds
  message_retention_seconds  = 345600 # 4 days
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq.arn
    maxReceiveCount     = 3 # same as the local ElasticMQ configuration
  })
}

resource "aws_sqs_queue_redrive_allow_policy" "dlq" {
  queue_url = aws_sqs_queue.dlq.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.events.arn]
  })
}

# --- IAM: instance role limited to these two queues ------------------------------------------

data "aws_iam_policy_document" "assume_ec2" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "sqs" {
  statement {
    sid = "EventsQueue"
    actions = [
      "sqs:SendMessage",
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
      "sqs:GetQueueUrl",
    ]
    resources = [aws_sqs_queue.events.arn]
  }
  statement {
    sid       = "InspectDeadLetterQueue"
    actions   = ["sqs:GetQueueAttributes", "sqs:GetQueueUrl"]
    resources = [aws_sqs_queue.dlq.arn]
  }
}

resource "aws_iam_role" "instance" {
  name               = "${var.name_prefix}-instance"
  assume_role_policy = data.aws_iam_policy_document.assume_ec2.json
  # Created out of band by an administrator (iam/argus-staging-instance-boundary.json). The deployer
  # may create this role only with this boundary, so the role can never exceed SQS on two queues.
  permissions_boundary = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/${var.instance_role_boundary_policy_name}"
}

resource "aws_iam_role_policy" "sqs" {
  name   = "argus-sqs"
  role   = aws_iam_role.instance.id
  policy = data.aws_iam_policy_document.sqs.json
}

resource "aws_iam_instance_profile" "instance" {
  name = "${var.name_prefix}-instance"
  role = aws_iam_role.instance.name
}

# --- Network: SSH from one /32 only ------------------------------------------------------------

resource "aws_security_group" "instance" {
  name        = "${var.name_prefix}-ssh-only"
  description = "ARGUS staging: SSH from the operator IP only"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  count             = var.enable_ssh_ingress ? 1 : 0
  security_group_id = aws_security_group.instance.id
  description       = "SSH from operator /32"
  cidr_ipv4         = var.ssh_ingress_cidr
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.instance.id
  description       = "Outbound HTTPS to SQS/package repositories"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_key_pair" "operator" {
  key_name   = "${var.name_prefix}-operator"
  public_key = var.ssh_public_key
}

# --- Instance ----------------------------------------------------------------------------------

resource "aws_instance" "this" {
  ami                         = nonsensitive(data.aws_ssm_parameter.al2023_arm64.value)
  instance_type               = var.instance_type
  subnet_id                   = local.subnet_id
  vpc_security_group_ids      = [aws_security_group.instance.id]
  key_name                    = aws_key_pair.operator.key_name
  iam_instance_profile        = aws_iam_instance_profile.instance.name
  associate_public_ip_address = true
  disable_api_termination     = var.termination_protection
  user_data                   = file("${path.module}/../../deploy/ec2/user-data.sh")

  credit_specification {
    cpu_credits = "standard" # no surplus-credit charges; CPU is throttled to baseline instead
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required" # IMDSv2 only
    http_put_response_hop_limit = 2          # one extra hop for bridge-networked containers
    instance_metadata_tags      = "disabled"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true
    delete_on_termination = true # teardown requires a verified export first (deploy/ec2/teardown.sh)
  }

  tags = {
    Name = var.name_prefix
  }

  lifecycle {
    ignore_changes = [ami, user_data]
  }
}

# --- Cost guardrail ----------------------------------------------------------------------------

resource "aws_budgets_budget" "monthly" {
  name         = "${var.name_prefix}-monthly-cost"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_limit_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  dynamic "notification" {
    for_each = [25, 50, 100]
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.budget_email]
    }
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}

moved {
  from = aws_vpc_security_group_ingress_rule.ssh
  to   = aws_vpc_security_group_ingress_rule.ssh[0]
}

# --- Session Manager (opt-in): private access with no inbound port --------------------------------
# The SSM agent ships enabled on Amazon Linux 2023 and reaches SSM over the existing HTTPS egress.
# The instance needs only the five actions Session Manager uses (no Run Command, no S3/KMS
# logging). They are added as an inline policy because the deployer may not attach managed
# policies to this role; the administrator-owned boundary (v2) must allow them first.

data "aws_iam_policy_document" "ssm_session" {
  statement {
    sid = "SessionManagerAgent"
    actions = [
      "ssm:UpdateInstanceInformation",
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
    ]
    resources = ["*"] # these APIs do not support resource-level permissions
  }
}

resource "aws_iam_role_policy" "ssm_session" {
  count  = var.enable_ssm ? 1 : 0
  name   = "argus-ssm-session"
  role   = aws_iam_role.instance.id
  policy = data.aws_iam_policy_document.ssm_session.json
}

# Port forwarding limited to the dashboard (3000) and API (8000) on the instance's loopback.
resource "aws_ssm_document" "port_forward" {
  count           = var.enable_ssm ? 1 : 0
  name            = "ArgusStagingPortForward"
  document_type   = "Session"
  document_format = "JSON"
  content = jsonencode({
    schemaVersion = "1.0"
    description   = "ARGUS staging: forward only the dashboard or API port"
    sessionType   = "Port"
    parameters = {
      portNumber = {
        type          = "String"
        description   = "Remote port on the instance"
        allowedValues = ["3000", "8000"]
        default       = "3000"
      }
      localPortNumber = {
        type           = "String"
        description    = "Local port"
        allowedPattern = "^[0-9]{1,5}$"
        default        = "23000"
      }
    }
    properties = {
      portNumber      = "{{ portNumber }}"
      type            = "LocalPortForwarding"
      localPortNumber = "{{ localPortNumber }}"
    }
  })
}
