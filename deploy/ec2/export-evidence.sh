#!/bin/bash
# Run ON THE INSTANCE as root: sudo bash /opt/argus/export-evidence.sh
# Produces a sanitized PostgreSQL export under /opt/argus/backups/<UTC timestamp>/ without stopping
# the API (the worker is paused for the copy and restarted on exit):
#   1. pg_dump the live database into a new database argus_export_<ts> (the live DB is only read);
#   2. in that copy only, replace every credential hash (project keys, actor and reviewer tokens)
#      with a non-credential placeholder;
#   3. pg_dump the sanitized copy (custom format) and write a manifest with per-table row counts of
#      the live DB and the copy, plus the dump's SHA-256.
# Telemetry payloads are already allowlisted/sanitized before queueing; customers are synthetic.
# Never overwrites: the output directory must not exist. Never drops or deletes live data.
set -euo pipefail
umask 077
home=${ARGUS_HOME:-/opt/argus}
cd "$home"
ts=$(date -u +%Y%m%dT%H%M%SZ)
out=$home/backups/$ts
db=argus_export_$(echo "$ts" | tr "A-Z" "a-z")
test ! -e "$out" || { echo "refusing: $out exists" >&2; exit 1; }
install -d -m 0700 "$out"

tag_env=$(cat image-tag.env)
compose_file=${ARGUS_COMPOSE_FILE:-docker-compose.ec2.yml}
# shellcheck disable=SC2086 # ARGUS_COMPOSE_CMD may be "docker-compose" in a local rehearsal
dc() { env "$tag_env" ${ARGUS_COMPOSE_CMD:-docker compose} -f "$compose_file" "$@"; }
psql_in() { dc exec -T postgres psql -v ON_ERROR_STOP=1 -U argus -At "$@"; }

counts() {
  psql_in -d "$1" -c "select string_agg(format('%s=%s', relname, n_live), ',' order by relname) from (
    select c.relname, (xpath('/row/n/text()', query_to_xml(format('select count(*) as n from public.%I', c.relname), false, true, '')))[1]::text::bigint as n_live
    from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind = 'r') t"
}

# Pause the worker so the live DB is quiescent while it is copied; SQS keeps any new events.
dc stop worker >/dev/null
trap 'dc start worker >/dev/null' EXIT
psql_in -d argus -c "create database $db"
dc exec -T postgres sh -c "pg_dump -U argus -d argus | psql -v ON_ERROR_STOP=1 -q -U argus -d $db" >/dev/null
psql_in -d "$db" -c "
  update projects set api_key_hash = 'redacted-' || md5(id);
  update actor_credentials set credential_hash = 'redacted-' || md5(id);
  update reviewer_credentials set credential_hash = 'redacted-' || md5(id);"
dc exec -T postgres pg_dump -U argus -d "$db" -Fc > "$out/argus-sanitized.dump"

live=$(counts argus)
copy=$(counts "$db")
sha=$(sha256sum "$out/argus-sanitized.dump" | cut -d' ' -f1)
leaks=$(psql_in -d "$db" -c "select count(*) from (
  select api_key_hash h from projects union all select credential_hash from actor_credentials
  union all select credential_hash from reviewer_credentials) t where h not like 'redacted-%'")
cat > "$out/manifest.json" <<EOF
{
  "created_utc": "$ts",
  "image_tag": "${tag_env#ARGUS_IMAGE_TAG=}",
  "dump": "argus-sanitized.dump",
  "dump_sha256": "$sha",
  "live_row_counts": "$live",
  "export_row_counts": "$copy",
  "unredacted_credential_hashes_in_export": $leaks
}
EOF
cat "$out/manifest.json"
test "$live" = "$copy" || { echo "row counts differ between live DB and export" >&2; exit 1; }
test "$leaks" = "0" || { echo "credential hashes remain in export" >&2; exit 1; }
echo "OK: sanitized export at $out"
