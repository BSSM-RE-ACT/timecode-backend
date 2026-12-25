# AI 도우미 모델 학습

관리자 웹 AI 도우미가 쓰는 작은 모델 2개를 처음부터 학습한다. GPU는 필요 없다.

- `sentence`: "내일 3교시 김민준 선생님 출장" → 종류(보강)와 날짜·교시·교사 **위치**
  시간표 질문("1-2 내일 3교시 뭐야?")도 이 모델이 읽는다. 답은 서버가 시간표에서 찾는다.
- `cell`: 엑셀 셀 "수학\n김민준" → 과목·교사 **위치**

모델은 이름을 외우거나 만들지 않는다. 위치만 찾고 실제 이름은 서버가 DB에서 찾는다.
그래서 학습에는 무작위로 만든 가상 이름만 쓴다. 실제 교사 이름을 넣지 않는다.

## 명령어 (timecode-backend 폴더에서)

```sh
uv run --with torch python -m ml.train       # 학습 (문장용 → 셀용)
uv run python -m ml.status --watch           # 진행상황 (다른 터미널에서)
uv run python -m ml.evaluate                 # 채점
```

- 멈추기는 Ctrl+C, 이어서 하기는 학습 명령에 `--resume`. 마지막 중간 저장(250번마다)부터 이어진다.
- 하나만 학습하려면 `ml.train sentence` 또는 `ml.train cell`.
- 더 오래 학습하려면 `--steps 5000`.
- 끝까지 돌면 `app/ai/weights/*.npz`가 바뀐다. 이 파일을 커밋해야 서버에 반영된다.

## 데이터

| 파일 | 내용 |
| --- | --- |
| `words.py` | 가상 이름 음절, 과목·교실·사유 낱말 |
| `sentences.py`, `cells.py` | 문장·셀 생성기. 학습 중에 계속 새로 만들어서 저장하는 데이터 파일은 없다 |
| `eval/*_dev.txt` | 연습 문제 (`sentence_ask_*`는 시간표 물어보기). 학습 중 점수와 생성기를 고칠 때 본다 |
| `eval/*_test.txt` | 시험 문제. 마지막 점수만 잰다. 이걸 보고 생성기를 고치지 않는다 |

잘못 알아듣는 문장이 나오면 이름을 가상 이름으로 바꿔 `eval/sentence_dev.txt`에 추가하고,
`sentences.py`에 그 말투를 넣은 뒤 다시 학습한다. 틀린 문제는 `ml.evaluate sentence_dev --wrong`으로 본다.

## 보강 교사 추천

보강 기록이 50건 넘게 쌓이면 담당자가 평소 누구를 고르는지 학습해 후보 순서를 바꿀 수 있다.
`.env`의 `DATABASE_URL`을 기록이 있는 DB로 맞추고 실행한다. DB는 읽기만 하고 몇 초면 끝난다.

```sh
uv run python -m ml.recommend --dry-run      # 점수만 보기
uv run python -m ml.recommend                # 지금 규칙보다 나을 때만 저장
```

저장되는 `app/ai/weights/substitute.json`은 기준별 가중치 숫자뿐이다. 지우면 원래 규칙(같은 과목 먼저,
그날 시수 적은 순)으로 돌아간다.
