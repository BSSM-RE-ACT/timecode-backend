# 배포 (TCB-1)

```
main 머지 ─▶ Deploy 워크플로
            ├ ci      : ruff·alembic·pytest
            ├ build   : ghcr.io/bssm-re-act/timecode-backend:{sha, latest}
            └ deploy  : 서버 self-hosted runner → compose pull · up --wait → 외부 헬스체크
```

서버 구성(`compose.prod.yml`): `api` · `db`(Postgres 17) · `redis`(7) · `backup`(pg_dump) · `cloudflared`.
외부로 여는 포트는 없고 Cloudflare Tunnel로만 들어온다.

## 서버 최초 설정 (한 번)

1. Docker Engine + compose 플러그인 설치
2. 배포 폴더·비밀값
   ```bash
   sudo mkdir -p /srv/timecode/backups && sudo chown -R $USER /srv/timecode
   cp deploy/prod.env.example /srv/timecode/.env && chmod 600 /srv/timecode/.env
   # POSTGRES_PASSWORD, DATABASE_URL, JWT_SECRET, GOOGLE_*, CLOUDFLARE_TUNNEL_TOKEN, SENTRY_DSN 채우기
   ```
3. GitHub self-hosted runner 등록 — 레포 Settings › Actions › Runners › New self-hosted runner
   - 라벨에 `timecode-deploy` 추가, `./svc.sh install && ./svc.sh start` 로 서비스 등록
   - runner 계정을 `docker` 그룹에 추가
4. 레포 Settings › Environments 에 `dev` 생성 (필요하면 승인자 지정)
5. main 에 머지하거나 Actions › Deploy › Run workflow

## Cloudflare Tunnel 라우팅

Zero Trust › Networks › Tunnels 에서 터널 생성 → 토큰을 `.env` 의 `CLOUDFLARE_TUNNEL_TOKEN` 에.
Public Hostname 은 위에서부터 순서대로:

| 호스트 | 경로 | 서비스 |
| --- | --- | --- |
| timecode.bssm.dev | `^/api` | `http://api:8000` |
| timecode.bssm.dev | (전체) | 학생·교사 웹 (프론트 배포 시 추가) |
| timecode-admin.bssm.dev | (전체) | 관리자 웹 (프론트 배포 시 추가) |

앱은 `/api` 아래에서 동작하므로 경로를 그대로 넘긴다.

## 운영 명령 (`/srv/timecode` 에서)

| 하는 일 | 명령 |
| --- | --- |
| 상태 | `docker compose -f compose.prod.yml ps` |
| 로그 | `docker compose -f compose.prod.yml logs -f api` |
| 지금 백업 | `docker compose -f compose.prod.yml run --rm backup once` |
| 복구 | `docker compose -f compose.prod.yml exec -T db pg_restore -U timecode -d timecode --clean --if-exists < backups/timecode-YYYYMMDD-HHMMSS.dump` |
| 롤백 | Actions › Deploy › Run workflow 에 이전 sha 입력 (현재 태그는 `DEPLOYED_TAG`) |

백업은 매일 03:00(KST) `backups/` 에 쌓이고 `BACKUP_KEEP_DAYS`(기본 14일) 지나면 지워진다.
서버 디스크 외에 한 벌 더 두려면 `backups/` 를 다른 곳으로 rsync 할 것.

## 학교 서버 이전 (1~2월)

1. 새 서버에 위 "최초 설정" 1~4
2. 기존 서버에서 `run --rm backup once` → 덤프 파일 복사 → 새 서버 `up -d db` 후 복구
3. 새 서버에서 Deploy 실행, 기존 서버 `cloudflared` 를 내리고 새 서버 터널로 전환 (같은 토큰을 쓰면 DNS 변경 없음)
4. 기존 runner 제거
