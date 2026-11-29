#!/bin/sh
# pg_dump 백업 루프 — 매일 BACKUP_AT(기본 03:00, KST)에 /backups 로 덤프, BACKUP_KEEP_DAYS 일 지난 파일 삭제
# 즉시 한 번만: docker compose -p timecode -f deploy/compose.prod.yml run --rm backup once
set -eu

: "${POSTGRES_USER:?}" "${POSTGRES_DB:?}" "${POSTGRES_PASSWORD:?}"
export PGPASSWORD="$POSTGRES_PASSWORD"
HOST="${PGHOST:-db}"
KEEP="${BACKUP_KEEP_DAYS:-14}"
AT="${BACKUP_AT:-03:00}"
DIR=/backups

dump() {
  ts=$(date +%Y%m%d-%H%M%S)
  tmp="$DIR/.timecode-$ts.dump.part"
  pg_dump -h "$HOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f "$tmp"
  mv "$tmp" "$DIR/timecode-$ts.dump"
  find "$DIR" -name 'timecode-*.dump' -mtime +"$KEEP" -delete
  echo "[backup] $DIR/timecode-$ts.dump ($(du -h "$DIR/timecode-$ts.dump" | cut -f1))"
}

if [ "${1:-}" = "once" ]; then
  dump
  exit 0
fi

while :; do
  now=$(date +%s)
  next=$(date -d "today $AT" +%s)
  [ "$next" -le "$now" ] && next=$(date -d "tomorrow $AT" +%s)
  echo "[backup] 다음 백업: $(date -d "@$next" '+%F %T %Z')"
  sleep $((next - now))
  dump || echo "[backup] 실패" >&2
done
