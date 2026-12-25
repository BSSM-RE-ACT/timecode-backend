#!/bin/sh
# 서버 최초 설정 — 배포 폴더를 만들고 비밀값을 생성한다. 다시 실행해도 기존 .env 는 바꾸지 않는다
#   git clone https://github.com/BSSM-RE-ACT/timecode-backend && ./timecode-backend/deploy/setup.sh
set -eu

SRC=$(cd "$(dirname "$0")" && pwd)
DIR="${DEPLOY_DIR:-/srv/timecode}"

command -v openssl >/dev/null || { echo "openssl 이 필요합니다" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || {
  echo "Docker Engine 과 compose 플러그인을 먼저 설치하세요: https://docs.docker.com/engine/install/" >&2
  exit 1
}

if [ ! -w "$DIR" ]; then
  sudo mkdir -p "$DIR"
  sudo chown "$(id -un)" "$DIR"
fi
mkdir -p "$DIR/backups"
chmod 700 "$DIR/backups"
install -m 644 "$SRC/compose.prod.yml" "$DIR/"
install -m 755 "$SRC/deploy.sh" "$SRC/backup.sh" "$SRC/backup-offsite.sh" "$DIR/"

if [ -e "$DIR/.env" ]; then
  echo "$DIR/.env 가 이미 있어서 그대로 둡니다"
else
  umask 077
  sed -e "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(openssl rand -hex 24)/" \
    -e "s/^JWT_SECRET=.*/JWT_SECRET=$(openssl rand -hex 32)/" \
    -e "s/^MCP_SIGNING_KEY=.*/MCP_SIGNING_KEY=$(openssl rand -hex 32)/" \
    "$SRC/prod.env.example" > "$DIR/.env"
  password=$(sed -n 's/^POSTGRES_PASSWORD=//p' "$DIR/.env")
  sed -i "s/<POSTGRES_PASSWORD>/$password/" "$DIR/.env"
  echo "$DIR/.env 를 만들었습니다 (DB 비밀번호·JWT 키는 자동 생성)"
fi

echo "비어 있는 값:"
grep -E '^[A-Z_]+=$' "$DIR/.env" | sed 's/=$//; s/^/  - /' || echo "  없음"
echo "채운 뒤: cd $DIR && ./deploy.sh api latest"
