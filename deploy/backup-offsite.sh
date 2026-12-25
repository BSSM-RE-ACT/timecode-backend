#!/bin/sh
# 서버 밖 백업 — 한 시간마다 새 덤프를 외부 저장소로 복사하고 OFFSITE_KEEP_DAYS(기본 30일) 지난 것은 지운다
# 저장소 접속 정보는 RCLONE_CONFIG_OFFSITE_* 환경변수 (prod.env.example 참고)
# 즉시 한 번만: ./deploy.sh compose run --rm backup-offsite once
set -eu

DEST="${OFFSITE_PATH:?OFFSITE_PATH 필요 (예: offsite:timecode-backup)}"
KEEP="${OFFSITE_KEEP_DAYS:-30}"

sync_once() {
  rclone copy /backups "$DEST" --include 'timecode-*.dump' || return 1
  rclone delete "$DEST" --include 'timecode-*.dump' --min-age "${KEEP}d" || return 1
  # 최근 25시간 안의 덤프가 외부에 있을 때만 정상으로 본다
  recent=$(rclone lsf "$DEST" --include 'timecode-*.dump' --max-age 25h) || return 1
  if [ -z "$recent" ]; then
    echo "[offsite] 최근 25시간 안의 백업이 없음" >&2
    return 1
  fi
  echo "[offsite] $(date '+%F %T') 최신: $(echo "$recent" | sort | tail -n 1)"
  if [ -n "${SENTRY_BACKUP_CRON_URL:-}" ]; then
    wget -q -O /dev/null "$SENTRY_BACKUP_CRON_URL?status=ok" || echo "[offsite] Sentry 체크인 실패" >&2
  fi
}

if [ "${1:-}" = "once" ]; then
  sync_once
  exit
fi

while :; do
  sync_once || echo "[offsite] 실패" >&2
  sleep 3600
done
