#!/bin/bash
# Reviewable teardown for the ARGUS EC2 staging stack. NOT run automatically; requires explicit
# operator approval after the interview. Run from the repo root:
#   deploy/ec2/teardown.sh inventory
#   deploy/ec2/teardown.sh destroy backups/aws-staging/<ts>/verification.json
#
# destroy refuses unless:
#   - the given verification.json (from fetch-and-verify-export.sh) says "passed";
#   - the operator types the exact confirmation phrase twice (before disabling termination
#     protection, and again after reviewing the saved destroy plan).
# It destroys only what Terraform created in infra/ec2-staging (state-scoped), and finally lists
# any resources still tagged Stack=argus-staging.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
TF=deploy/ec2/tf.sh
VARS=-var-file=staging.tfvars
REGION=${AWS_REGION:-ap-south-1}
PHRASE="destroy argus-staging"

confirm() {
  local answer
  read -r -p "$1 Type '$PHRASE' to continue: " answer
  [ "$answer" = "$PHRASE" ] || { echo "aborted"; exit 1; }
}

inventory() {
  echo "== Terraform-managed resources"
  "$TF" state list
  echo "== Tagged resources (Stack=argus-staging) in $REGION and global"
  aws resourcegroupstaggingapi get-resources --region "$REGION" \
    --tag-filters Key=Stack,Values=argus-staging --query 'ResourceTagMappingList[].ResourceARN' --output text | tr '\t' '\n'
  aws resourcegroupstaggingapi get-resources --region us-east-1 \
    --tag-filters Key=Stack,Values=argus-staging --query 'ResourceTagMappingList[].ResourceARN' --output text | tr '\t' '\n'
  echo "== Queue depths"
  for q in argus-staging-events argus-staging-events-dlq; do
    url=$(aws sqs get-queue-url --region "$REGION" --queue-name "$q" --query QueueUrl --output text 2>/dev/null || true)
    [ -n "$url" ] && aws sqs get-queue-attributes --region "$REGION" --queue-url "$url" \
      --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
      --query "Attributes" --output json | sed "s/^/$q /"
  done
}

case "${1:-}" in
  inventory)
    inventory
    ;;
  destroy)
    verification=${2:?pass the verification.json of a verified sanitized export}
    [ "$(jq -r .status "$verification")" = passed ] || { echo "export not verified" >&2; exit 1; }
    echo "Verified export: $(dirname "$verification") (sha256 $(jq -r .sha256 "$verification"))"
    inventory
    confirm "Step 1/2 disables EC2 termination protection only."
    "$TF" apply $VARS -var termination_protection=false -target=aws_instance.this
    ts=$(date -u +%Y%m%dT%H%M%SZ)
    plan=destroy-$ts.tfplan
    "$TF" plan -destroy $VARS -out="$plan"
    "$TF" show -no-color "$plan" > "infra/ec2-staging/destroy-$ts.txt"
    echo "Saved destroy plan: infra/ec2-staging/destroy-$ts.txt"
    confirm "Step 2/2 destroys every resource listed in the plan above."
    "$TF" apply "$plan"
    echo "== Remaining tagged resources (expect none)"
    inventory || true
    ;;
  *)
    echo "usage: teardown.sh inventory | destroy <verification.json>" >&2
    exit 1
    ;;
esac
