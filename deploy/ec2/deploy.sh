#!/bin/bash
# Operator-side deployment helper for the ARGUS EC2 staging stack. Run from the repo root.
#   deploy/ec2/deploy.sh build                 build linux/arm64 images tagged with the git SHA
#   deploy/ec2/deploy.sh ship <host>           copy images, compose file and scripts to the instance
#   deploy/ec2/deploy.sh runs <host> <dir>...  copy saved tau2 run directories (read-only use)
#   deploy/ec2/deploy.sh up <host>             start the stack (migrate, api, worker, web)
# Requires a clean working tree so the image tag identifies exactly what was deployed.
# Never copies .env files, keys or tokens; instance secrets are created by make-env.sh on the host.
set -euo pipefail

KEY=${ARGUS_SSH_KEY:-$HOME/.ssh/argus-staging-ed25519}
SSH=(ssh -i "$KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new)

tag() {
  if [ -n "$(git status --porcelain)" ]; then
    echo "refusing: working tree is not clean" >&2
    exit 1
  fi
  git rev-parse --short=12 HEAD
}

cmd=${1:?usage: deploy.sh build|ship|runs|up ...}
case "$cmd" in
  build)
    t=$(tag)
    docker build --platform linux/arm64 -f infra/docker/python.Dockerfile -t "argus-python:$t" .
    docker build --platform linux/arm64 -f infra/docker/web.Dockerfile \
      --build-arg NEXT_PUBLIC_ARGUS_API_URL=/api \
      --build-arg ARGUS_INTERNAL_API_URL=http://api:8000 \
      -t "argus-web:$t" apps/web
    echo "built argus-python:$t argus-web:$t"
    ;;
  ship)
    host=${2:?host}
    t=$(tag)
    docker save "argus-python:$t" "argus-web:$t" | gzip -1 | "${SSH[@]}" "ec2-user@$host" 'sudo docker load'
    scp -i "$KEY" -o IdentitiesOnly=yes deploy/ec2/docker-compose.ec2.yml deploy/ec2/make-env.sh \
      deploy/ec2/export-evidence.sh "ec2-user@$host:/tmp/"
    "${SSH[@]}" "ec2-user@$host" "sudo install -m 0640 -o root -g root /tmp/docker-compose.ec2.yml /opt/argus/ \
      && sudo install -m 0750 -o root -g root /tmp/make-env.sh /tmp/export-evidence.sh /opt/argus/ \
      && echo ARGUS_IMAGE_TAG=$t | sudo tee /opt/argus/image-tag.env >/dev/null"
    ;;
  runs)
    host=${2:?host}
    shift 2
    for run in "$@"; do
      test -d "experiments/results/$run" || { echo "missing run directory: $run" >&2; exit 1; }
    done
    "${SSH[@]}" "ec2-user@$host" 'install -d -m 0700 /tmp/argus-runs'
    for run in "$@"; do
      rsync -a -e "${SSH[*]}" "experiments/results/$run" "ec2-user@$host:/tmp/argus-runs/"
    done
    # Root-owned and read-only for everyone; the container user (uid 10001) only reads /runs.
    "${SSH[@]}" "ec2-user@$host" 'sudo sh -c "cp -a /tmp/argus-runs/. /opt/argus/runs/ && chown -R root:root /opt/argus/runs && chmod 0755 /opt/argus/runs && chmod -R a+rX,a-w /opt/argus/runs/* && ls /opt/argus/runs"'
    ;;
  up)
    host=${2:?host}
    # /opt/argus is root-only (0750), so cd and cat must run as root too.
    "${SSH[@]}" "ec2-user@$host" "sudo sh -c 'cd /opt/argus && env \$(cat image-tag.env) docker compose -f docker-compose.ec2.yml up -d && env \$(cat image-tag.env) docker compose -f docker-compose.ec2.yml ps'"
    ;;
  *)
    echo "unknown command: $cmd" >&2
    exit 1
    ;;
esac
