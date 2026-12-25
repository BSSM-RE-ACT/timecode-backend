"""학습 진행상황 보기. 학습을 켜 둔 채 다른 터미널에서 실행한다.

uv run python -m ml.status           # 한 번 보기
uv run python -m ml.status --watch   # 2초마다 새로 보기 (Ctrl+C로 닫아도 학습은 계속)
"""

import argparse
import time

from ml.runs import load_run

TITLES = {"sentence": "문장용 (말로 변경 등록)", "cell": "셀용 (엑셀 양식 맞추기)"}
BAR = 30
STALE = 60  # 이만큼(초) 소식이 없으면 꺼진 것으로 본다


def minutes(seconds: float) -> str:
    return f"{int(seconds // 60)}분 {int(seconds % 60)}초"


def describe(name: str, run: dict | None) -> str:
    if run is None:
        return f"{TITLES[name]}\n  아직 시작 안 함"
    step, steps, state = run["step"], run["steps"], run["state"]
    if state == "학습 중" and time.time() - run["updated"] > STALE:
        state = "꺼짐 (--resume 으로 이어서 가능)"
    done = int(BAR * step / steps)
    lines = [
        TITLES[name],
        f"  {state}  [{'█' * done}{'░' * (BAR - done)}] {step}/{steps} ({step / steps:.0%})",
    ]
    time_line = f"  걸린 시간 {minutes(run['seconds'])}"
    if state == "학습 중" and step:
        time_line += f", 남은 시간 약 {minutes(run['seconds'] / step * (steps - step))}"
    lines.append(time_line)
    if run["history"]:
        lines.append("    횟수    손실   낱말 F1   모두 맞음")
        lines += [
            f"  {h['step']:6}  {h['loss']:6.3f}  {h['낱말 F1']:7.1%}  {h['모두 맞음']:8.1%}"
            for h in run["history"][-8:]
        ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--watch", action="store_true", help="2초마다 새로 보기")
    args = parser.parse_args()
    try:
        while True:
            text = "\n\n".join(describe(name, load_run(name)) for name in TITLES)
            print(("\033[H\033[2J" if args.watch else "") + text, flush=True)
            if not args.watch:
                return
            time.sleep(2)
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
