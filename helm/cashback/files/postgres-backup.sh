#!/bin/sh
# =====================================================================
# Backups of the application's Postgres database (docs/BACKUP.md).
#
#   postgres-backup.sh backup    dump, restore the dump into a scratch
#                                Postgres, compare every row with the
#                                original, and only then keep it
#   postgres-backup.sh restore   the latest dump (or $RESTORE_FILE) into
#                                an EMPTY database, compared the same way;
#                                $RESTORE_DB and $RESTORE_HOST (host[:port])
#                                replace those of POSTGRES_DSN
#
# Needs the server binaries of the database's major version: the image is
# postgres:16-alpine, the chart mounts this file into it. Environment:
#   POSTGRES_DSN            any postgresql[+driver]:// URL
#   BACKUP_DIR              where the dumps live            (/backups)
#   BACKUP_RETENTION_DAYS   older dumps are deleted         (14)
#   WORK_DIR                scratch space, ~ the database   (/tmp)
# =====================================================================
set -eu
umask 077

URL="postgresql://${POSTGRES_DSN#*://}"
BACKUP_DIR="${BACKUP_DIR:-/backups}"
KEEP_DAYS="${BACKUP_RETENTION_DAYS:-14}"
WORK=$(mktemp -d "${WORK_DIR:-/tmp}/pgbackup.XXXXXX")
# Rows are compared by their text form: all sessions must render it alike.
# While pg_dump runs, the session that holds its snapshot is idle.
export PGOPTIONS="-c TimeZone=UTC -c DateStyle=ISO,YMD -c IntervalStyle=postgres -c bytea_output=hex -c extra_float_digits=1 -c statement_timeout=0 -c idle_in_transaction_session_timeout=0"

log() { echo ">> $*"; }
die() { echo "!! $*" >&2; exit 1; }
query() { psql "$1" -XqAt -v ON_ERROR_STOP=1 -c "$2"; }

cleanup() {
    [ ! -d "$WORK/data" ] || pg_ctl -D "$WORK/data" -m immediate stop >/dev/null 2>&1 || true
    rm -rf "$WORK" "${PARTIAL:-$WORK}"
}
trap cleanup EXIT

# "<table> <rows> <checksum>" of every table; psql commands, not plain SQL.
CONTENTS=$(cat <<'SQL'
SELECT format('SELECT %L, count(*), coalesce(sum(hashtextextended(backup_row::text, 0)::numeric), 0) FROM %I.%I AS backup_row',
              c.relname, n.nspname, c.relname)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'r' AND n.nspname = 'public'
 ORDER BY c.relname COLLATE "C"
\gexec
SQL
)
contents() { printf '%s\n' "$CONTENTS" | psql "$1" -XqAt -F ' ' -v ON_ERROR_STOP=1; }

# same <expected> <actual>: the difference names the tables.
same() { diff "$1" "$2" >&2 || die "the restored data differ from the original"; }

# A newer pg_dump writes settings an older server does not know: such a dump
# passes the check in the scratch Postgres, but the database cannot take it back.
check_version() {
    base=$(($(query "$URL" "SHOW server_version_num") / 10000))
    own=$(pg_dump --version | sed 's/^[^0-9]*\([0-9]*\).*/\1/')
    [ "$base" = "$own" ] || die "the database is Postgres $base, the programs here are $own: set backup.image to its version"
}

backup() {
    started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    name="cashback-$(echo "$started" | tr -d ':-')"
    PARTIAL="$BACKUP_DIR/.$name.partial"
    # The alert counts from the first attempt, even if no dump ever succeeds.
    query "$URL" "INSERT INTO postgres_backup DEFAULT VALUES ON CONFLICT DO NOTHING"
    check_version

    log "dump of $started"
    # One snapshot for the dump and the checksums: the services keep writing.
    {
        cat <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT pg_export_snapshot() AS snapshot \gset
\setenv DUMP_SNAPSHOT :snapshot
\! pg_dump "$DUMP_URL" --snapshot="$DUMP_SNAPSHOT" --format=custom --no-owner --no-privileges --file="$DUMP_FILE" && : >"$DUMP_OK"
SQL
        printf '%s\nCOMMIT;\n' "$CONTENTS"
    } | DUMP_URL="$URL" DUMP_FILE="$PARTIAL" DUMP_OK="$WORK/dumped" \
        psql "$URL" -XqAt -F ' ' -v ON_ERROR_STOP=1 >"$WORK/original"
    [ -f "$WORK/dumped" ] || die "pg_dump failed"
    [ -s "$WORK/original" ] || die "the database has no tables"

    log "restoring it into a scratch Postgres"
    initdb -D "$WORK/data" -U postgres -A trust -E UTF8 --locale=C >/dev/null
    pg_ctl -D "$WORK/data" -l "$WORK/server.log" -w start >/dev/null \
        -o "-c listen_addresses='' -c unix_socket_directories='$WORK' -c fsync=off -c full_page_writes=off" ||
        { cat "$WORK/server.log" >&2; die "the scratch Postgres did not start"; }
    scratch="host=$WORK user=postgres dbname=postgres"
    pg_restore --exit-on-error --no-owner --dbname="$scratch" "$PARTIAL"
    contents "$scratch" >"$WORK/restored"
    same "$WORK/original" "$WORK/restored"

    cp "$WORK/original" "$BACKUP_DIR/$name.contents"
    mv "$PARTIAL" "$BACKUP_DIR/$name.dump"
    sync
    size=$(wc -c <"$BACKUP_DIR/$name.dump" | tr -d ' ')
    query "$URL" "UPDATE postgres_backup SET succeeded_at = '$started', file = '$name.dump', size_bytes = $size"
    # Only after a success: a failing backup must not eat the last good ones.
    find "$BACKUP_DIR" -maxdepth 1 \( -name 'cashback-*Z.dump' -o -name 'cashback-*Z.contents' \) \
        -mtime "+$KEEP_DAYS" -exec rm -f {} +
    find "$BACKUP_DIR" -maxdepth 1 -name '.cashback-*.partial' -mtime +1 -exec rm -f {} +
    log "$name.dump: $size bytes, $(wc -l <"$WORK/original" | tr -d ' ') tables, restored and identical"
}

restore() {
    server=${URL#*@}
    db=${server#*/}
    URL="${URL%"$server"}${RESTORE_HOST:-${server%%/*}}/${RESTORE_DB:-$db}"
    file="${RESTORE_FILE:-}"
    if [ -z "$file" ]; then
        # The names sort by time.
        for file in "$BACKUP_DIR"/cashback-*.dump; do :; done
        file=${file##*/}
    fi
    dump="$BACKUP_DIR/$file"
    [ -f "$dump" ] && [ -f "${dump%.dump}.contents" ] || die "no $file with its .contents in $BACKUP_DIR"
    [ "$(query "$URL" "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")" = 0 ] ||
        die "the database is not empty: restore only writes into a new one"
    check_version
    log "restoring $file into ${RESTORE_DB:-$db}"
    pg_restore --exit-on-error --single-transaction --no-owner --no-privileges --dbname="$URL" "$dump"
    contents "$URL" >"$WORK/restored"
    same "${dump%.dump}.contents" "$WORK/restored"
    log "restored and identical to the original at the time of the dump"
}

case "${1:-}" in
    backup | restore) "$1" ;;
    *) die "usage: postgres-backup.sh backup | restore" ;;
esac
