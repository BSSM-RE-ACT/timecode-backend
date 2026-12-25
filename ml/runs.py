"""학습 진행 기록 파일 (ml/runs/이름.json). 학습이 쓰고 status가 읽는다."""

import json
import time
from pathlib import Path

RUNS = Path(__file__).parent / "runs"


def save_run(run: dict, state: str) -> None:
    run |= {"state": state, "updated": time.time()}
    # 읽는 쪽이 반만 쓰인 파일을 보지 않게 다른 이름으로 쓰고 바꿔 끼운다
    temp = RUNS / f"{run['name']}.json.tmp"
    temp.write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    temp.replace(RUNS / f"{run['name']}.json")


def load_run(name: str) -> dict | None:
    path = RUNS / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
