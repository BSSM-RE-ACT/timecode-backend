# 타임코드 백엔드 (timecode-backend)

BSSM 시간표 서비스 **타임코드** API. FastAPI · SQLAlchemy 2 · PostgreSQL · Alembic · Redis.
프론트(학생·교사 웹, 관리자 웹)는 별도 레포 `timecode-frontend`.

## 빠른 시작

```bash
cp .env.example .env
docker compose up -d          # db, redis, api 실행 → http://localhost:8000/api/docs
```

로컬에서 API만 직접 띄우려면 (db·redis는 compose로):

```bash
docker compose up -d db redis
uv sync
uv run alembic upgrade head
uv run fastapi dev app/main.py   # http://localhost:8000/api/docs
```

### 샘플 시간표 넣기 (개발용)

가상 데이터: 2026-2학기 1학년 1~4반, 1~7교시. 샘플 주 2026-11-16~20에 보강·교체·교실변경·휴강·행사 변경이 있다
(디자인 기준 오늘 = 화 11/17, 1학년 2반). 내용은 `app/sample_data.py`.
`--reset`·`--clear`는 모든 테이블을 비우므로 로컬 DB(localhost, compose의 db)에서만 동작한다.

```bash
uv run python scripts/seed_dev.py --reset   # 비우고 넣기 → /api/timetable/compare?group_id=2&date_from=2026-11-16
uv run python scripts/seed_dev.py --clear   # 테스트(pytest)는 빈 DB를 가정하므로 돌리기 전에 비운다
```

프론트 MSW 목 JSON도 같은 데이터로 만든다: `--export-mock ../timecode-frontend/packages/api/mocks/data/sample-timetable.json`

## 자주 쓰는 명령

| 하는 일 | 명령 |
| --- | --- |
| 테스트 | `uv run pytest` |
| 린트 / 포맷 | `uv run ruff check . --fix` / `uv run ruff format .` |
| 마이그레이션 생성 | `uv run alembic revision --autogenerate -m "add groups"` |
| 마이그레이션 적용 | `uv run alembic upgrade head` |
| OpenAPI 내보내기 | `uv run python scripts/export_openapi.py` → `openapi.json` |

## 배포

main 머지 → GitHub Actions가 테스트·이미지 빌드(GHCR)를 한다. 서버에는 직접 올리고, 레포 변수 `AUTO_DEPLOY=true`면 배포까지 자동이다.
서버 설정·Cloudflare Tunnel·백업·롤백은 [deploy/README.md](deploy/README.md), 장애 대응·복구는 [docs/operations.md](docs/operations.md).

## 폴더 구조

```
app/
  main.py          FastAPI 앱, CORS, root_path=/api
  core/            설정(config), DB 세션, Redis, 권한(require_role)
  api/routes/      라우터 (health, timetable, auth, admin ...)
  models/          SQLAlchemy 모델 — 새 모델은 models/__init__.py 에 import
  schemas/         Pydantic 요청·응답 스키마
  services/        시간표 생성·검증 등 비즈니스 로직 (단위 테스트 필수)
alembic/           마이그레이션
deploy/            운영 compose, 배포·백업 스크립트, 점검 페이지, 배포 문서
docs/              운영 문서, 데모 순서
mcp_server/        양식 맞추기 MCP (4단계)
scripts/           유틸 스크립트
tests/
```

## 규칙

- 서버·DB 시간대는 **Asia/Seoul** 고정 (compose·Dockerfile·DB 접속 옵션에 설정됨)
- 권한 체크는 `Depends(require_role("admin"))`
- API를 바꾸면 `openapi.json`을 갱신해서 같이 커밋 → 프론트가 타입을 다시 생성
- `main` 직접 푸시 금지, PR + 리뷰 1명. 브랜치·PR 제목에 Jira 키 (`feat/TCB-5-timetable-api`)
