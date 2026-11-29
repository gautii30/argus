# Offline plan checks with a mocked AWS provider: no credentials, no AWS API calls.
#   docker run --rm -v "$PWD:/repo" -w /repo/infra/ec2-staging hashicorp/terraform:1.9 test

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111122223333" }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { value = "ami-0123456789abcdef0" }
  }
  mock_data "aws_vpc" {
    defaults = { id = "vpc-0123456789abcdef0" }
  }
  mock_data "aws_subnets" {
    defaults = { ids = ["subnet-0bbbbbbbbbbbbbbbb", "subnet-0aaaaaaaaaaaaaaaa"] }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
}

variables {
  ssh_ingress_cidr = "198.51.100.7/32"
  ssh_public_key   = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyForPlanOnly mock"
  budget_email     = "alerts@example.com"
}

run "plan_shape" {
  command = plan

  assert {
    condition     = aws_instance.this.instance_type == "t4g.medium"
    error_message = "instance type"
  }
  assert {
    condition     = aws_instance.this.metadata_options[0].http_tokens == "required" && aws_instance.this.metadata_options[0].http_put_response_hop_limit == 2
    error_message = "IMDSv2 required with hop limit 2"
  }
  assert {
    condition     = aws_instance.this.disable_api_termination == true
    error_message = "termination protection on"
  }
  assert {
    condition     = aws_instance.this.credit_specification[0].cpu_credits == "standard"
    error_message = "standard CPU credits"
  }
  assert {
    condition     = aws_instance.this.root_block_device[0].volume_type == "gp3" && aws_instance.this.root_block_device[0].volume_size == 20 && aws_instance.this.root_block_device[0].encrypted == true
    error_message = "20 GiB encrypted gp3"
  }
  assert {
    condition     = aws_instance.this.subnet_id == "subnet-0aaaaaaaaaaaaaaaa"
    error_message = "deterministic default subnet"
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.ssh[0].cidr_ipv4 == "198.51.100.7/32" && aws_vpc_security_group_ingress_rule.ssh[0].from_port == 22 && aws_vpc_security_group_ingress_rule.ssh[0].to_port == 22
    error_message = "only SSH from the operator /32"
  }
  assert {
    condition     = aws_sqs_queue.events.visibility_timeout_seconds == 30 && aws_sqs_queue.events.receive_wait_time_seconds == 10 && aws_sqs_queue.events.sqs_managed_sse_enabled
    error_message = "events queue settings"
  }
  assert {
    condition     = aws_iam_role.instance.permissions_boundary == "arn:aws:iam::111122223333:policy/ArgusStagingInstanceBoundary"
    error_message = "instance role must carry the boundary"
  }
  assert {
    condition     = aws_budgets_budget.monthly.limit_amount == "10" && length(aws_budgets_budget.monthly.notification) == 4
    error_message = "budget with four alerts"
  }
}

run "rejects_non_graviton_and_open_ssh" {
  command = plan
  variables {
    instance_type    = "t3.medium"
    ssh_ingress_cidr = "0.0.0.0/0"
  }
  expect_failures = [var.instance_type, var.ssh_ingress_cidr]
}

run "defaults_add_no_ssm_resources" {
  command = plan

  assert {
    condition     = length(aws_iam_role_policy.ssm_session) == 0 && length(aws_ssm_document.port_forward) == 0
    error_message = "SSM is opt-in"
  }
  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.ssh) == 1
    error_message = "SSH stays until SSM is verified"
  }
}

run "ssm_enabled_ssh_removed" {
  command = plan
  variables {
    enable_ssm         = true
    enable_ssh_ingress = false
  }

  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.ssh) == 0
    error_message = "no inbound rule at all"
  }
  assert {
    condition     = length(aws_iam_role_policy.ssm_session) == 1 && aws_iam_role_policy.ssm_session[0].name == "argus-ssm-session"
    error_message = "instance gets only the Session Manager actions"
  }
  assert {
    condition     = jsondecode(aws_ssm_document.port_forward[0].content).parameters.portNumber.allowedValues == ["3000", "8000"]
    error_message = "port forwarding limited to dashboard and API"
  }
}
