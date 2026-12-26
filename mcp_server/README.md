# TCB-17 양식 맞추기 MCP

신뢰할 수 있는 백엔드 환경에서 사용자별 stdio 프로세스로 실행한다.
DB 접속 정보와 서명 키를 AI 클라이언트 설정이나 대화에 넣지 않는다.
서버 운영자가 DATABASE_URL과 무작위 MCP_SIGNING_KEY(32바이트 이상)를
서버 비밀 저장소에서 주입한다. 키를 바꾸면 기존 토큰은 모두 무효화된다.

```sh
uv sync --frozen
uv run python -m mcp_server.tokens issue 42  # 동의한 관리자 users.id 예시
# 출력된 토큰 전체를 서버 프로세스의 MCP_API_TOKEN 환경변수로 안전하게 주입
uv run python -m mcp_server.server
uv run python -m mcp_server.tokens revoke 7  # 토큰의 점 앞 숫자 예시
```

토큰은 import 전용으로 30일간 유효하다. 발급·폐기는 DB 접근 권한이 있는
운영자만 실행한다. 토큰은 모델에 전달하지 않는다.

1. get_template_schema와 get_reference_data에서 열 이름과 허용값을 조회한다.
2. 사람 이름과 이메일이 포함된 원본은 AI에 보내기 전에 로컬에서 제외한다.
   기본시간표(rows)와 방과후(courses) 두 시트의 행만 사용한다. 학생 명단은 받지 않는다. 교사는 사전에 확인한 T<교사 ID> 별칭을 쓴다.
   과목명·교실명·그룹코드·학기코드는 개인정보가 없는 기준값이어야 한다.
3. export_template(rows)는 별칭을 유지한 XLSX를 base64로 반환한다.
   생략하면 빈 양식이다. 별칭 파일은 실명을 요구하는 웹 업로드에 직접 쓰지 않는다.
4. validate_rows(rows)는 기존 /admin/import/dry-run과 검증 함수를 공유한다.
   별칭을 교사 ID로 직접 연결하므로 동명이인도 구분한다.
5. 사용자 확인 후 upload_timetable(preview_id)를 호출한다. 같은 프로세스의 최근
   검증 결과를 같은 토큰으로 15분 안에 한 번 사용할 수 있다. 기준값이 변경되면 다시 검증한다.

```json
{"rows":[{"학기코드":"2027-1","적용시작일":"2027-03-02","요일":"화","교시":1,"그룹코드":"1-1","과목":"수학","교사":"T1","교실":""}]}
```
