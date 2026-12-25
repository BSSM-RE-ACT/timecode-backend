#!/bin/sh
# pg_dump 백업 루프 — 매일 BACKUP_AT(기본 03:00, KST)에 /backups 로 덤프, BACKUP_KEEP_DAYS 일 지난 파일 삭제
# 즉시 한 번만:  ./deploy.sh compose run --rm backup once
# 복구 테스트:   ./deploy.sh compose run --rm backup restore-test   (임시 DB에 복구해 보고 지움)
# 결과는 backup_runs 테이블에 남는다 (관리자 운영 탭에서 조회)
set -eu

: "${POSTGRES_USER:?}" "${POSTGRES_DB:?}" "${POSTGRES_PASSWORD:?}"
export PGPASSWORD="$POSTGRES_PASSWORD"
HOST="${PGHOST:-db}"
KEEP="${BACKUP_KEEP_DAYS:-14}"
AT="${BACKUP_AT:-03:00}"
DIR=/backups

sql() { psql -h "$HOST" -U "$POSTGRES_USER" -d "$1" -v ON_ERROR_STOP=1 -qAtc "$2"; }

# record <kind> <status> <size|NULL> <파일명> — 기록 실패가 백업을 실패로 만들지는 않는다
record() {
  sql "$POSTGRES_DB" "INSERT INTO backup_runs (kind, status, size, location)
    VALUES ('$1', '$2', $3, '$4')" || echo "[backup] backup_runs 기록 실패" >&2
}

# dump <auto|manual>
dump() {
  file="timecode-$(date +%Y%m%d-%H%M%S).dump"
  tmp="$DIR/.$file.part"
  if ! pg_dump -h "$HOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f "$tmp"; then
    rm -f "$tmp"
    record "$1" failed NULL "$file"
    echo "[backup] 실패" >&2
    return 1
  fi
  mv "$tmp" "$DIR/$file"
  record "$1" success "$(stat -c %s "$DIR/$file")" "$file"
  find "$DIR" -name 'timecode-*.dump' -mtime +"$KEEP" -delete
  echo "[backup] $DIR/$file ($(du -h "$DIR/$file" | cut -f1))"
}

# 가장 최근 덤프를 임시 DB에 복구해서 읽히는지 확인한다. 운영 DB는 건드리지 않는다
restore_test() {
  path=$(find "$DIR" -name 'timecode-*.dump' | sort | tail -n 1)
  [ -n "$path" ] || { echo "[restore-test] 덤프가 없음" >&2; return 1; }
  file=$(basename "$path")
  size=$(stat -c %s "$path")
  tmpdb="timecode_restore_test"
  sql postgres "DROP DATABASE IF EXISTS $tmpdb"
  sql postgres "CREATE DATABASE $tmpdb"
  result=failed
  if pg_restore -h "$HOST" -U "$POSTGRES_USER" -d "$tmpdb" --no-owner --exit-on-error "$path" &&
    slots=$(sql "$tmpdb" "SELECT count(*) FROM base_slots") &&
    rev=$(sql "$tmpdb" "SELECT version_num FROM alembic_version") && [ -n "$rev" ]; then
    result=success
    echo "[restore-test] $file: 기본 칸 $slots개, 스키마 $rev"
  fi
  sql postgres "DROP DATABASE IF EXISTS $tmpdb"
  record restore_test "$result" "$size" "$file"
  echo "[restore-test] $result"
  [ "$result" = success ]
}

case "${1:-}" in
  once) dump manual; exit ;;
  restore-test) restore_test; exit ;;
esac

while :; do
  now=$(date +%s)
  next=$(date -d "today $AT" +%s)
  [ "$next" -le "$now" ] && next=$(date -d "tomorrow $AT" +%s)
  echo "[backup] 다음 백업: $(date -d "@$next" '+%F %T %Z')"
  sleep $((next - now))
  dump auto || true
done
