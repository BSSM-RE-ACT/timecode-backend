#!/bin/sh
# 서버 배포 스크립트 — 워크플로와 사람이 같은 방법으로 배포한다. /srv/timecode 에서 실행
#   ./deploy.sh api <태그>       API 배포 (태그 = git sha 또는 latest)
#   ./deploy.sh web <태그>       학생·교사 웹 + 관리자 웹 배포
#   ./deploy.sh up               지금 태그 그대로 전체 다시 올리기 (.env 를 바꿨을 때)
#   ./deploy.sh compose ...      docker compose 명령 (ps, logs -f api ...)
# 배포한 태그는 tags.env 에 남아서, 한쪽을 배포해도 다른 쪽 버전이 바뀌지 않는다.
set -eu
cd "$(dirname "$0")"
touch tags.env

compose() {
  docker compose --env-file .env --env-file tags.env -f compose.prod.yml "$@"
}

# release <서비스> <변수 이름> <태그> — 실패하면 태그를 되돌려서 다음 up 이 고장 난 버전을 올리지 않게 한다
release() {
  cp tags.env tags.env.prev
  { grep -v "^$2=" tags.env.prev || true; echo "$2=$3"; } > tags.env
  if compose pull "$1" && compose up -d --wait --remove-orphans; then
    echo "[deploy] $1 → $3"
  else
    mv tags.env.prev tags.env
    echo "[deploy] 실패. 이전 버전으로 되돌리려면: ./deploy.sh up" >&2
    exit 1
  fi
}

case "${1:-}" in
  api) release api IMAGE_TAG "${2:?태그가 필요합니다}" ;;
  web) release web WEB_IMAGE_TAG "${2:?태그가 필요합니다}" ;;
  up) compose up -d --wait --remove-orphans ;;
  compose) shift; compose "$@" ;;
  *) sed -n '2,7p' "$0"; exit 2 ;;
esac
