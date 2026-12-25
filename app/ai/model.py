"""직접 학습한 작은 글자 모델 실행 (학습은 ml/train.py). numpy만 쓰고 CPU에서 돈다.

글자마다 "날짜의 첫 글자", "교사 이름의 이어지는 글자" 같은 꼬리표를 붙이고, 문장의 종류를 고른다.
한글은 초성·중성·종성으로 나눠 넣어서 학습에 없던 이름과 글자도 읽는다.
"""

import unicodedata
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import numpy as np

from app.ai.labels import CELL_TAGS, INTENTS, SENTENCE_TAGS

WEIGHTS = Path(__file__).parent / "weights"
MAX_CHARS = 200
_HANGUL, _LAST = 0xAC00, 0xD7A3
SYMBOLS = " \n0123456789abcdefghijklmnopqrstuvwxyz.,/-~()[]:→<>↔·'\"!?_+*ⅠⅡⅢ"
# (초성+기타, 중성, 종성) 크기. 0은 '없음'
SIZES = (1 + 19 + len(SYMBOLS) + 1, 22, 28)


def encode(text: str) -> np.ndarray:
    """글자 수 × 3 (초성 또는 기호, 중성, 종성)"""
    out = np.zeros((len(text), 3), dtype=np.int64)
    for i, ch in enumerate(text):
        code = ord(ch)
        if _HANGUL <= code <= _LAST:
            code -= _HANGUL
            out[i] = (1 + code // 588, 1 + code % 588 // 28, code % 28)
        else:
            at = SYMBOLS.find(ch.lower())
            out[i, 0] = 20 + (at if at >= 0 else len(SYMBOLS))
    return out


def clean(text: str) -> str:
    """전각 문자 등을 보통 글자로 (로마 숫자는 그대로 둔다)"""
    parts = (c if c in "ⅠⅡⅢ" else unicodedata.normalize("NFKC", c) for c in text)
    return unicodedata.normalize("NFC", "".join(parts))


@dataclass(frozen=True)
class Span:
    label: str
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class Parsed:
    text: str
    spans: tuple[Span, ...]
    intent: str | None = None
    confidence: float = 0.0  # 종류를 얼마나 확신하는지 0~1


def spans_of(text: str, tags: list[str]) -> tuple[Span, ...]:
    spans: list[Span] = []
    start, label = 0, ""
    for i, tag in enumerate([*tags, "O"]):
        if label and tag != f"I-{label}":
            spans.append(Span(label, text[start:i], start, i))
            label = ""
        if not label and tag != "O":  # B-로 시작하지 않아도 낱말로 본다
            start, label = i, tag[2:]
    return tuple(spans)


class Tagger:
    def __init__(self, path: Path, tags: tuple[str, ...], intents: tuple[str, ...] = ()):
        with np.load(path) as data:
            self.w = {k: data[k].astype(np.float32) for k in data.files}
        self.tags, self.intents = tags, intents
        self.layers = sum(k.endswith(".conv") for k in self.w)

    def _forward(self, text: str) -> tuple[np.ndarray, np.ndarray]:
        w, ids = self.w, encode(text)
        x = sum(w[f"embed{k}"][ids[:, k]] for k in range(3))
        for n in range(self.layers):
            kernel = w[f"{n}.conv"]  # (폭, 입력, 출력)
            gap, half = int(w[f"{n}.dilation"]), len(kernel) // 2
            pad = np.pad(x, ((gap * half, gap * half), (0, 0)))
            y = w[f"{n}.bias"] + sum(
                pad[k * gap : k * gap + len(x)] @ kernel[k] for k in range(len(kernel))
            )
            x = x + np.maximum(y, 0) @ w[f"{n}.mix"]
            x = (x - x.mean(1, keepdims=True)) / np.sqrt(x.var(1, keepdims=True) + 1e-5)
            x = x * w[f"{n}.scale"] + w[f"{n}.shift"]
        tag = x @ w["tag"] + w["tag_bias"]
        intent = x.max(0) @ w["intent"] + w["intent_bias"] if self.intents else np.zeros(1)
        return tag, intent

    def __call__(self, text: str) -> Parsed:
        text = clean(text)[:MAX_CHARS]
        if not text.strip():
            return Parsed(text, ())
        tag, intent = self._forward(text)
        spans = spans_of(text, [self.tags[i] for i in tag.argmax(1)])
        if not self.intents:
            return Parsed(text, spans)
        p = np.exp(intent - intent.max())
        p /= p.sum()
        return Parsed(text, spans, self.intents[int(p.argmax())], float(p.max()))


@cache
def sentence_tagger() -> Tagger:
    return Tagger(WEIGHTS / "sentence.npz", SENTENCE_TAGS, INTENTS)


@cache
def cell_tagger() -> Tagger:
    return Tagger(WEIGHTS / "cell.npz", CELL_TAGS)
