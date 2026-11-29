#!/bin/bash
# Run ON THE INSTANCE as root before an application upgrade: sudo bash /opt/argus/backup-full.sh
# Produces a full-fidelity rollback backup under /opt/argus/backups/<UTC timestamp>-full/ and proves
# it restores, without stopping the API (the worker is paused for the copy and restarted on exit):
#   1. pg_dump the live database (custom format; the live DB is only read);
#   2. pg_restore that dump into a new database argus_verify_<ts>;
#   3. compare per-table row counts of the live DB and the restored copy, and record the dump's
#      SHA-256 in a manifest.
# Unlike export-evidence.sh nothing is redacted: the dump holds credential *hashes* (never
# plaintext tokens), so it stays on the instance (root-only, 0600) and is never copied off it.
# Never overwrites: the output directory must not exist. Never drops or deletes any database.
set -euo pipefail
umask 077
home=${ARGUS_HOME:-/opt/argus}
cd "$home"
ts=$(date -u +%Y%m%dT%H%M%SZ)
out=$home/backups/$ts-full
db=argus_verify_$(echo "$ts" | tr "A-Z" "a-z")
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

# Pause the worker so the live DB is quiescent while it is dumped; SQS keeps any new events.
dc stop worker >/dev/null
trap 'dc start worker >/dev/null' EXIT
live=$(counts argus)
revision=$(psql_in -d argus -c "select version_num from alembic_version")
dc exec -T postgres pg_dump -U argus -d argus -Fc > "$out/argus-full.dump"
chmod 0600 "$out/argus-full.dump"
sha=$(sha256sum "$out/argus-full.dump" | cut -d' ' -f1)

psql_in -d argus -c "create database $db"
dc exec -T postgres pg_restore -U argus -d "$db" --exit-on-error < "$out/argus-full.dump"
restored=$(counts "$db")
restored_revision=$(psql_in -d "$db" -c "select version_num from alembic_version")

cat > "$out/manifest.json" <<EOF
{
  "created_utc": "$ts",
  "image_tag": "${tag_env#ARGUS_IMAGE_TAG=}",
  "dump": "argus-full.dump",
  "dump_sha256": "$sha",
  "alembic_revision": "$revision",
  "restored_alembic_revision": "$restored_revision",
  "verification_database": "$db",
  "live_row_counts": "$live",
  "restored_row_counts": "$restored"
}
EOF
cat "$out/manifest.json"
test "$live" = "$restored" || { echo "row counts differ between live DB and restore" >&2; exit 1; }
test "$revision" = "$restored_revision" || { echo "schema revision differs" >&2; exit 1; }
echo "OK: full backup at $out restores with identical row counts"
