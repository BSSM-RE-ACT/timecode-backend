# 배포

```
main 머지 ─▶ Deploy 워크플로 (백엔드·프론트 레포가 같은 방식)
            ├ ci      : 테스트
            ├ build   : ghcr.io/bssm-re-act/timecode-{backend,frontend}:{sha, latest}
            └ deploy  : (AUTO_DEPLOY=true 일 때만) 서버 runner → /srv/timecode/deploy.sh {api|web} <sha> → 외부 확인

timecode.bssm.dev       ─┐ Cloudflare              ┌ web:8080 (학생·교사 웹) ─┐
timecode-admin.bssm.dev ─┘ Tunnel ─▶ cloudflared ─▶└ web:8081 (관리자 웹) ────┴ /api ─▶ api:8000 ─▶ db · redis
```

서버에 여는 포트는 없고 Cloudflare Tunnel로만 들어온다. 관리자 로그인이 도메인을 확인하므로
`timecode-admin.bssm.dev/api`도 같은 API로 연결된다.
장애 대응·복구·학기 시작 때 할 일은 [docs/operations.md](../docs/operations.md).

## 서버 최초 설정 (한 번)

amd64 리눅스 서버 기준. 시작하기 전에 두 레포의 Actions › Deploy 에서 `build`가 성공했는지 본다 (서버가 받을 이미지가 여기서 만들어진다. `deploy`는 자동 배포를 켜기 전까지 건너뛴다).

1. **Docker** [Engine + compose 플러그인](https://docs.docker.com/engine/install/) 설치. `sudo` 없이 쓰려면 `sudo usermod -aG docker $USER` 후 다시 로그인
2. **폴더·비밀값**
   ```bash
   git clone https://github.com/BSSM-RE-ACT/timecode-backend
   ./timecode-backend/deploy/setup.sh      # /srv/timecode 생성, DB 비밀번호·JWT 키 자동 생성
   nano /srv/timecode/.env                 # 남은 값: ROOT_ADMIN_EMAILS, GOOGLE_*, CLOUDFLARE_TUNNEL_TOKEN, SENTRY_DSN
   ```
3. **Cloudflare Tunnel** — Zero Trust › Networks › Tunnels 에서 터널 생성, 토큰을 `CLOUDFLARE_TUNNEL_TOKEN`에. Public Hostname 두 개:

   | 호스트 | 서비스 |
   | --- | --- |
   | timecode.bssm.dev | `http://web:8080` |
   | timecode-admin.bssm.dev | `http://web:8081` |

4. **Google 로그인** — Google Cloud Console › 사용자 인증 정보 › OAuth 클라이언트(웹). 승인된 리디렉션 URI 두 개:
   - `https://timecode.bssm.dev/api/auth/google/callback`
   - `https://timecode-admin.bssm.dev/api/admin/auth/google/callback`
5. **이미지 받기 권한** — 둘 중 하나
   - 조직 Packages › `timecode-backend`, `timecode-frontend` › Package settings › Change visibility › Public
   - 또는 GitHub Settings › Developer settings › Tokens (classic) 에서 `read:packages`만 켠 토큰을 만들고 서버에서 `docker login ghcr.io -u <GitHub 아이디>` (비밀번호 자리에 토큰)
6. **첫 배포** — 전체(DB·API·웹·터널)가 같이 뜬다
   ```bash
   cd /srv/timecode && ./deploy.sh api latest
   ```
7. **확인**
   - `./deploy.sh compose ps` 에서 전부 Up, `api`·`web`·`db`·`redis`는 healthy
   - `curl https://timecode.bssm.dev/api/health` → `{"status":"ok"}`
   - 최고 관리자로 로그인해 관리자 웹 운영 › 서버 상태에서 DB·Redis·터널이 모두 정상 (`/api/health/deep`은 최고 관리자만 볼 수 있다)
   - 브라우저로 timecode.bssm.dev, timecode-admin.bssm.dev 열기

여기까지면 서비스가 뜬다. 아래는 자동 배포를 켤 때만 필요하다.

### 자동 배포 (self-hosted runner)

- 조직 Settings › Actions › Runners 에서 등록하면 두 레포가 runner 하나를 같이 쓴다. 라벨 `timecode-deploy`, `./svc.sh install && ./svc.sh start`, runner 계정은 `docker` 그룹에 추가하고 `/srv/timecode` 쓰기 권한을 준다.
- 두 레포에 Environment `dev`를 만든다.
- 두 레포의 Settings › Secrets and variables › Actions › Variables 에 `AUTO_DEPLOY`=`true`를 넣는다. 이때부터 main 머지가 서버에 바로 배포된다.
- **레포가 공개라서 주의**: 외부인의 포크 PR이 서버에서 코드를 실행할 수 있다. 등록하기 전에 Settings › Actions › General 에서 포크 PR 실행을 "Require approval for all external contributors"로 바꾸고, 모르는 PR의 워크플로는 승인하지 않는다. 레포를 비공개로 바꾸면 가장 안전하다.

## 새 버전 올리기 (직접)

두 레포의 Actions › Deploy 에서 `build`가 끝난 뒤:

```bash
cd ~/timecode-backend && git pull && ./deploy/setup.sh   # 배포 파일 갱신 (.env 는 그대로)
cd /srv/timecode
./deploy.sh compose run --rm backup once
./deploy.sh api latest
./deploy.sh web latest
./deploy.sh compose up -d --force-recreate backup    # backup.sh 가 바뀌었을 수 있다
```

되돌릴 때를 위해 `latest` 대신 커밋 sha 를 쓰면 어떤 버전인지 `tags.env`에 남는다. `prod.env.example`에 새로 생긴 값은 `.env`에 직접 추가한다.

## 운영 명령 (`/srv/timecode` 에서)

| 하는 일 | 명령 |
| --- | --- |
| 배포 | `./deploy.sh api latest`, `./deploy.sh web latest` |
| 롤백 | `./deploy.sh api <이전 sha>` (현재 태그는 `tags.env`) 또는 Actions › Deploy › Run workflow |
| `.env` 바꾼 뒤 적용 | `./deploy.sh up` |
| 상태 / 로그 | `./deploy.sh compose ps` / `./deploy.sh compose logs -f api` |
| 지금 백업 | `./deploy.sh compose run --rm backup once` |
| 복구 테스트 | `./deploy.sh compose run --rm backup restore-test` |

DB 스키마가 바뀐 버전은 이미지만 롤백하면 안 맞을 수 있다. 그때는 배포 전 백업으로 복구한다.

## 백업

- 매일 03:00(KST) `backups/`에 덤프, 14일 보관. 결과는 `backup_runs` 테이블에 남는다.
- 관리자 운영 탭의 **지금 백업**·**복구 테스트** 버튼은 `backup` 컨테이너가 10초마다 확인해 처리한다. 2분 안에 시작하지 못하면 화면에 실패로 나오니 `./deploy.sh compose logs backup`을 본다. `backup.sh`가 바뀐 뒤에는 `backup` 컨테이너를 다시 만들어야 한다(`./deploy.sh compose up -d --force-recreate backup`).
- **서버 밖 백업**: `.env` 아래쪽 `COMPOSE_PROFILES=offsite` 묶음의 주석을 풀고 채운 뒤 `./deploy.sh up`. 한 시간마다 새 덤프를 복사하고 30일 보관한다. 덤프에 교직원 이름·이메일이 들어 있으니 **비공개 버킷**만 쓴다. 확인은 `./deploy.sh compose run --rm backup-offsite once`.

## 점검 페이지

서버나 터널이 죽으면 Cloudflare 오류 화면 대신 "점검 중"이 나오게 하는 Worker. 한 번만 배포한다.

```bash
cd deploy/maintenance-worker && npx wrangler login && npx wrangler deploy
```

대시보드 Workers › Routes 에서 두 경로의 요청 한도 초과 동작을 **Fail open**으로 둔다 (한도를 넘어도 사이트는 열림).

## Sentry

1. Sentry 프로젝트(FastAPI)를 만들고 DSN을 `SENTRY_DSN`에 넣은 뒤 `./deploy.sh up`
2. 테스트: `./deploy.sh compose exec api python -c "import app.main, sentry_sdk; sentry_sdk.capture_message('배포 테스트'); sentry_sdk.flush()"`
3. Alerts 에서 "새 이슈 발생 시 알림" 규칙을 켠다
4. 백업 감시(선택): Crons 에 하루 한 번 모니터를 만들고 체크인 주소를 `SENTRY_BACKUP_CRON_URL`에 `?` 앞부분까지 넣는다. 서버 밖 백업이 끊기면 알림이 온다
