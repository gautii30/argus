#!/bin/bash
# Run on the operator machine from the repo root:
#   deploy/ec2/fetch-and-verify-export.sh <host> <export timestamp>
# Copies /opt/argus/backups/<ts>/ to backups/aws-staging/<ts>/ (gitignored, must not exist yet),
# checks the SHA-256, restores the dump into a throwaway local PostgreSQL container (started with
# --rm and no volume, so stopping it leaves nothing behind) and compares per-table row counts and
# the credential redaction with the manifest. Writes verification.json next to the dump.
set -euo pipefail
host=${1:?host}
ts=${2:?export timestamp}
KEY=${ARGUS_SSH_KEY:-$HOME/.ssh/argus-staging-ed25519}
SSH=(ssh -i "$KEY" -o IdentitiesOnly=yes)
dest=${ARGUS_EXPORT_DEST_ROOT:-backups/aws-staging}/$ts
test ! -e "$dest" || { echo "refusing: $dest exists" >&2; exit 1; }
mkdir -p "$dest"
chmod 700 "$dest"

if [ -n "${ARGUS_EXPORT_SOURCE_DIR:-}" ]; then  # local rehearsal: copy from a directory instead
  tar -C "$ARGUS_EXPORT_SOURCE_DIR" -cf - "$ts" | tar -C "$(dirname "$dest")" -xf -
else
  "${SSH[@]}" "ec2-user@$host" "sudo tar -C /opt/argus/backups -cf - $ts" | tar -C "$(dirname "$dest")" -xf -
fi
manifest=$dest/manifest.json
expected_sha=$(jq -r .dump_sha256 "$manifest")
actual_sha=$(shasum -a 256 "$dest/argus-sanitized.dump" | cut -d' ' -f1)
test "$expected_sha" = "$actual_sha" || { echo "SHA-256 mismatch" >&2; exit 1; }

name=argus-export-verify-$(echo "$ts" | tr 'A-Z' 'a-z')
docker run -d --rm --name "$name" -e POSTGRES_PASSWORD=verify_only -e POSTGRES_USER=argus \
  -e POSTGRES_DB=argus pgvector/pgvector:pg16 >/dev/null
trap 'docker stop "$name" >/dev/null' EXIT
until docker exec "$name" pg_isready -U argus -d argus >/dev/null 2>&1; do sleep 1; done
sleep 2
docker exec -i "$name" pg_restore -U argus -d argus --no-owner --exit-on-error < "$dest/argus-sanitized.dump"
restored=$(docker exec "$name" psql -U argus -d argus -At -c "select string_agg(format('%s=%s', relname, n_live), ',' order by relname) from (
  select c.relname, (xpath('/row/n/text()', query_to_xml(format('select count(*) as n from public.%I', c.relname), false, true, '')))[1]::text::bigint as n_live
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
  where n.nspname = 'public' and c.relkind = 'r') t")
leaks=$(docker exec "$name" psql -U argus -d argus -At -c "select count(*) from (
  select api_key_hash h from projects union all select credential_hash from actor_credentials
  union all select credential_hash from reviewer_credentials) t where h not like 'redacted-%'")
expected=$(jq -r .export_row_counts "$manifest")
status=passed
[ "$restored" = "$expected" ] && [ "$leaks" = "0" ] || status=failed
jq -n --arg ts "$ts" --arg sha "$actual_sha" --arg restored "$restored" --arg expected "$expected" \
  --arg leaks "$leaks" --arg status "$status" --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  '{export: $ts, verified_at_utc: $at, sha256: $sha, restored_row_counts: $restored,
    manifest_row_counts: $expected, unredacted_credential_hashes: ($leaks|tonumber), status: $status}' \
  > "$dest/verification.json"
cat "$dest/verification.json"
test "$status" = passed
