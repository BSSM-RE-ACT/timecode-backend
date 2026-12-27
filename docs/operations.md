# 운영 문서

명령은 모두 서버의 `/srv/timecode`에서 실행한다. 배포 방법과 최초 설정은 [deploy/README.md](../deploy/README.md), 환경변수 설명은 [deploy/prod.env.example](../deploy/prod.env.example).

## 장애 대응

먼저 `./deploy.sh compose ps`로 어떤 컨테이너가 죽었는지 본다.

| 증상 | 원인 후보 | 할 일 |
| --- | --- | --- |
| 두 사이트 모두 "점검 중" 또는 Cloudflare 1033 | 서버 꺼짐, 터널 끊김 | 서버가 켜져 있는지 확인 → `./deploy.sh compose logs --tail 50 cloudflared` → `./deploy.sh compose restart cloudflared`. 토큰 오류면 `.env`의 `CLOUDFLARE_TUNNEL_TOKEN` 확인 |
| 화면은 뜨는데 시간표가 안 나옴 (`/api`가 502) | API 죽음 | `./deploy.sh compose logs --tail 100 api`. 방금 배포했다면 롤백 |
| 관리자 웹이 안 되고 `compose ps`에서 `db`가 unhealthy | Postgres 장애, 디스크 가득 참 | `df -h` → `./deploy.sh compose logs --tail 50 db` → `./deploy.sh compose restart db` |
| 로그인이 503, `compose ps`에서 `redis`가 unhealthy | Redis 장애 | `./deploy.sh compose restart redis`. 로그인이 풀릴 수 있다 |
| 배포가 "실패"로 끝남 | 새 버전이 안 뜸 | `./deploy.sh up`으로 이전 태그로 되돌린 뒤 api 로그 확인 |
| 로그인만 안 됨 | Google 설정, 명단 누락 | `.env`의 `GOOGLE_*`가 콘솔의 리디렉션 URI와 같은지, 그 교직원이 명단(Roster)에 있는지 확인 |

재부팅하면 컨테이너는 자동으로 다시 뜬다. 서버를 직접 껐다 켤 때는 먼저 백업한다.

## 백업 복구

**운영 DB의 현재 데이터를 덮어쓴다.** 먼저 지금 상태를 백업해 둔다.

```bash
./deploy.sh compose run --rm backup once        # 지금 상태 보관
ls backups/                                     # 되돌릴 덤프 고르기
./deploy.sh compose stop api
./deploy.sh compose exec -T db pg_restore -U timecode -d timecode --clean --if-exists --exit-on-error < backups/timecode-날짜-시각.dump
./deploy.sh up
./deploy.sh compose ps                          # api·web·db·redis 가 healthy
```

- 서버가 통째로 망가졌으면 새 서버에 최초 설정을 하고, 외부 저장소에서 받은 덤프로 위 과정을 한다.
- 잘못된 변경 몇 건은 DB 복구 대신 관리자 웹의 되돌리기를 쓴다.
- **매달 한 번** 관리자 운영 탭 > 백업에서 **복구 테스트**를 누르거나 `./deploy.sh compose run --rm backup restore-test`를 돌린다. 임시 DB에 복구해 보고 지우므로 운영에는 영향이 없다.

## 학기 시작 때 할 일

1. 지금 상태 백업
2. 관리자 웹에서 새 학기, 교시표, 휴일 등록
3. 교직원 명단 갱신 (전입 추가, 전출 삭제)
4. 교사·교실·과목·학급 기준 데이터 확인
5. 기본 시간표 엑셀 업로드 → 미리보기에서 오류 확인 → 저장
6. 학급 2~3개를 골라 원본 시간표와 비교
7. 복구 테스트 한 번

## 서버 이전 (1~2월, 학교 서버)

1. 새 서버에 최초 설정 1~2. `.env`는 기존 서버 것을 안전하게 옮긴다 (메신저로 보내지 않기)
2. 기존 서버: `./deploy.sh compose stop api web` → 백업 → 덤프를 새 서버로 복사
3. 새 서버: `./deploy.sh compose up -d --wait db` → 위 방법으로 복구
4. 기존 서버: `./deploy.sh compose stop cloudflared`
5. 새 서버: `./deploy.sh up`. 같은 터널 토큰을 쓰면 DNS는 그대로다
6. runner를 새 서버에 등록하고 기존 것은 제거

## 계정·권한

비밀값은 적지 않는다. 담당이 바뀌면 이 표부터 고친다.

| 대상 | 쓰는 곳 | 담당 |
| --- | --- | --- |
| 서버 SSH | 배포·장애 대응 | 임제민 |
| Cloudflare (`bssm.dev`) | DNS, 터널, 점검 페이지, 백업 버킷 | 임제민 |
| Google Cloud Console | 교직원 로그인 | 임제민 |
| Sentry | 오류 알림 | 임제민 |
| GitHub 조직 BSSM-RE-ACT | 코드, 이미지, 배포 | 임제민 |
| 최고 관리자 | `.env`의 `ROOT_ADMIN_EMAILS` | 임제민 |

나가는 사람이 있으면 위 권한을 회수하고 `CLOUDFLARE_TUNNEL_TOKEN`, `JWT_SECRET`, DB 비밀번호를 바꾼다. `JWT_SECRET`을 바꾸면 모두 다시 로그인해야 한다.
