"""손으로 쓴 채점 문제로 점수를 낸다. 학습 데이터 생성기와 따로 작성했다.

uv run python -m ml.evaluate            # 전부
uv run python -m ml.evaluate --wrong    # 틀린 문제도 보기

문제 형식: `종류 | [내일|DATE] [3교시|PERIOD] 휴강` (셀은 종류 없이, 줄바꿈은 ⏎)
- dev: 생성기를 고칠 때 보는 문제 / test: 마지막에 점수만 재는 문제
"""

import argparse
import re
from pathlib import Path

from app.ai.model import WEIGHTS, Tagger, cell_tagger, sentence_tagger

FOLDER = Path(__file__).parent / "eval"
MARK = re.compile(r"\[([^\[\]|]+)\|([A-Z]+)\]")


def read(name: str) -> list[tuple[str, set, str | None]]:
    rows = []
    for line in (FOLDER / f"{name}.txt").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        intent = None
        if name.startswith("sentence"):
            intent, line = (part.strip() for part in line.split(" | ", 1))
        text, spans, at = "", set(), 0
        line = line.replace("⏎", "\n")
        for m in MARK.finditer(line):
            text += line[at : m.start()]
            spans.add((m[2], len(text), len(text) + len(m[1])))
            text, at = text + m[1], m.end()
        rows.append((text + line[at:], spans, intent))
    return rows


def score(name: str, wrong: bool = False, tagger: Tagger | None = None) -> dict[str, float]:
    if tagger is None:
        tagger = sentence_tagger() if name.startswith("sentence") else cell_tagger()
    hit = made = need = whole = intents = 0
    rows = read(name)
    for text, spans, intent in rows:
        got = tagger(text)
        found = {(s.label, s.start, s.end) for s in got.spans}
        hit, made, need = hit + len(found & spans), made + len(found), need + len(spans)
        intents += got.intent == intent
        ok = found == spans and got.intent == intent
        whole += ok
        if wrong and not ok:
            extra = [(s.label, s.text) for s in got.spans if (s.label, s.start, s.end) not in spans]
            miss = [(tag, text[a:b]) for tag, a, b in sorted(spans - found)]
            print(f"  ✗ {text!r} {intent}→{got.intent} 잘못 {extra} 놓침 {miss}")
    f1 = 2 * hit / (made + need)
    return {
        "문제": len(rows),
        "종류": intents / len(rows),
        "낱말 F1": f1,
        "모두 맞음": whole / len(rows),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*")
    parser.add_argument("--wrong", action="store_true")
    args = parser.parse_args()
    names = args.names or sorted(p.stem for p in FOLDER.glob("*.txt"))
    kinds = sorted({n.split("_")[0] for n in names})
    if missing := [k for k in kinds if not (WEIGHTS / f"{k}.npz").exists()]:
        parser.exit(1, f"학습된 모델이 없어요 ({', '.join(missing)}). 먼저 ml.train 을 돌리세요.\n")
    for name in names:
        result = score(name, args.wrong)
        print(
            name, " · ".join(f"{k} {v:.1%}" if k != "문제" else f"{v}개" for k, v in result.items())
        )


if __name__ == "__main__":
    main()
