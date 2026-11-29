#!/bin/bash
# Run ON THE INSTANCE as root: sudo bash make-env.sh <sqs-queue-url> <aws-region>
# Writes /opt/argus/argus.env and /opt/argus/postgres.env (root:root, mode 600) with a freshly
# generated database password. Refuses to overwrite existing files. Prints no secret values.
set -euo pipefail
umask 077

queue_url=${1:?usage: make-env.sh <sqs-queue-url> <aws-region>}
region=${2:?usage: make-env.sh <sqs-queue-url> <aws-region>}
case "$queue_url" in
  https://sqs."$region".amazonaws.com/*) ;;
  *) echo "refusing: queue URL is not a regional Amazon SQS URL for $region" >&2; exit 1 ;;
esac

for f in /opt/argus/argus.env /opt/argus/postgres.env; do
  if [ -e "$f" ]; then echo "refusing: $f already exists (not overwriting)" >&2; exit 1; fi
done

db_password=$(openssl rand -hex 32)

cat > /opt/argus/postgres.env <<EOF
POSTGRES_DB=argus
POSTGRES_USER=argus
POSTGRES_PASSWORD=${db_password}
EOF

# ARGUS_ENV=staging enables every deployed-environment safeguard in argus_api.config: no project
# key or actor token from the environment, no static AWS keys, no custom SQS endpoint, no SQLite,
# no localhost CORS. The dashboard proxies /api same-origin, so no CORS origin is allowed at all.
cat > /opt/argus/argus.env <<EOF
ARGUS_ENV=staging
ARGUS_DATABASE_URL=postgresql+psycopg://argus:${db_password}@postgres:5432/argus
ARGUS_QUEUE_BACKEND=sqs
ARGUS_SQS_QUEUE_URL=${queue_url}
ARGUS_AWS_REGION=${region}
ARGUS_CORS_ORIGINS=
EOF

chown root:root /opt/argus/argus.env /opt/argus/postgres.env
chmod 600 /opt/argus/argus.env /opt/argus/postgres.env
ls -l /opt/argus/argus.env /opt/argus/postgres.env
