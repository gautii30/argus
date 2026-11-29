#!/bin/bash
# Run Terraform 1.9 in a container against infra/ec2-staging with short-lived credentials exported
# from the operator's AWS CLI session (aws login / SSO). Credential values travel only through the
# environment of the docker process, never on a command line or to disk.
#   deploy/ec2/tf.sh plan -var-file=staging.tfvars -out=create.tfplan
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
eval "$(aws configure export-credentials --format env)"
exec docker run --rm -i \
  -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN \
  -v "$PWD:/repo" -w /repo/infra/ec2-staging \
  hashicorp/terraform:1.9 "$@"
