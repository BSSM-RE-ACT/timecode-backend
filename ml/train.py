"""작은 글자 모델을 처음부터 학습한다. GPU 없이 CPU로 돈다. 사용법은 ml/README.md.

uv run --with torch python -m ml.train            # 문장용, 셀용 차례로
uv run --with torch python -m ml.train sentence   # 하나만
uv run --with torch python -m ml.train --resume   # 멈춘 곳부터 이어서
"""

import argparse
import random
import time

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from app.ai.labels import CELL_TAGS, INTENTS, SENTENCE_TAGS
from app.ai.model import SIZES, WEIGHTS, Tagger, clean, encode
from ml import cells, sentences
from ml.evaluate import score
from ml.runs import RUNS, load_run, save_run

WIDTH = 96
DILATIONS = (1, 2, 4, 8, 16, 1)


class Block(nn.Module):
    def __init__(self, dilation: int):
        super().__init__()
        self.conv = nn.Conv1d(WIDTH, WIDTH, 3, padding=dilation, dilation=dilation)
        self.mix = nn.Linear(WIDTH, WIDTH, bias=False)
        self.norm = nn.LayerNorm(WIDTH)
        self.drop = nn.Dropout(0.1)

    def forward(self, x, mask):
        y = self.conv(x.transpose(1, 2)).transpose(1, 2)
        return self.norm(x + self.drop(self.mix(F.relu(y)))) * mask


class Net(nn.Module):
    def __init__(self, tags: int, intents: int):
        super().__init__()
        self.embed = nn.ModuleList(nn.Embedding(n, WIDTH) for n in SIZES)
        self.blocks = nn.ModuleList(Block(d) for d in DILATIONS)
        self.tag = nn.Linear(WIDTH, tags)
        self.intent = nn.Linear(WIDTH, intents)

    def forward(self, ids, mask):
        m = mask.unsqueeze(-1)
        x = sum(e(ids[..., k]) for k, e in enumerate(self.embed)) * m
        for block in self.blocks:
            x = block(x, m)
        pooled = x.masked_fill(~mask.unsqueeze(-1).bool(), -1e4).max(1).values
        return self.tag(x), self.intent(pooled)

    def save(self, path) -> None:
        w = {f"embed{k}": e.weight for k, e in enumerate(self.embed)}
        for n, b in enumerate(self.blocks):
            w |= {
                f"{n}.conv": b.conv.weight.permute(2, 1, 0),
                f"{n}.bias": b.conv.bias,
                f"{n}.dilation": torch.tensor(float(DILATIONS[n])),
                f"{n}.mix": b.mix.weight.T,
                f"{n}.scale": b.norm.weight,
                f"{n}.shift": b.norm.bias,
            }
        w |= {"tag": self.tag.weight.T, "tag_bias": self.tag.bias}
        w |= {"intent": self.intent.weight.T, "intent_bias": self.intent.bias}
        np.savez_compressed(
            path, **{k: v.detach().numpy().astype(np.float16) for k, v in w.items()}
        )


def batch(make, r: random.Random, size: int, tag_id: dict[str, int]):
    rows = [make(r) for _ in range(size)]
    length = max(len(row[0]) for row in rows)
    ids = np.zeros((size, length, 3), dtype=np.int64)
    mask = np.zeros((size, length), dtype=np.float32)
    tags = np.full((size, length), -100)
    for i, (text, labels, *_) in enumerate(rows):
        n = len(text)
        # clean()은 길이를 바꿀 수 있어서 학습 문장에는 애초에 바뀔 글자를 넣지 않는다
        assert len(clean(text)) == n, text
        ids[i, :n], mask[i, :n] = encode(text), 1
        tags[i, :n] = [tag_id[t] for t in labels]
    intents = [INTENTS.index(row[2]) if len(row) > 2 else 0 for row in rows]
    return tuple(map(torch.from_numpy, (ids, mask, tags))) + (torch.tensor(intents),)


def train(name: str, steps: int, every: int, seed: int, resume: bool) -> None:
    torch.manual_seed(seed)
    r = random.Random(seed)
    is_sentence = name == "sentence"
    tags, make = (SENTENCE_TAGS, sentences.example) if is_sentence else (CELL_TAGS, cells.example)
    tag_id = {t: i for i, t in enumerate(tags)}
    net = Net(len(tags), len(INTENTS))
    opt = torch.optim.AdamW(net.parameters(), lr=2e-3, weight_decay=0.01)

    RUNS.mkdir(exist_ok=True)
    checkpoint = RUNS / f"{name}.pt"
    first, run = 1, {"name": name, "steps": steps, "history": [], "seconds": 0.0}
    if resume and checkpoint.exists():
        saved = torch.load(checkpoint, weights_only=False)  # 직접 만든 파일만 읽는다
        steps, first = saved["steps"], saved["step"] + 1
        run = load_run(name) or run
        if first > steps:
            print(f"[{name}] 이미 {steps}번을 다 돌았어요.")
            return
    plan = torch.optim.lr_scheduler.OneCycleLR(opt, 3e-3, steps, pct_start=0.1)
    if first > 1:
        net.load_state_dict(saved["net"])
        opt.load_state_dict(saved["opt"])
        plan.load_state_dict(saved["plan"])
        r.setstate(saved["random"])
        torch.set_rng_state(saved["torch_random"])
        run["history"] = [h for h in run["history"] if h["step"] < first]

    count = sum(p.numel() for p in net.parameters())
    print(f"[{name}] 파라미터 {count:,}개, {first}~{steps}번", flush=True)
    before, started, losses = run["seconds"], time.monotonic(), []
    run["step"] = first - 1
    save_run(run, "학습 중")
    try:
        for step in range(first, steps + 1):
            ids, mask, answer, intents = batch(make, r, 128, tag_id)
            tag, intent = net(ids, mask)
            loss = F.cross_entropy(tag.transpose(1, 2), answer, label_smoothing=0.02)
            if is_sentence:
                loss = loss + 0.3 * F.cross_entropy(intent, intents, label_smoothing=0.05)
            opt.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            plan.step()
            losses.append(loss.item())
            run |= {"step": step, "seconds": before + time.monotonic() - started}
            if step % every and step != steps:
                if step % 10 == 0:
                    save_run(run, "학습 중")
                continue

            # 중간 저장 + 연습 문제(dev) 채점
            net.eval()
            net.save(RUNS / f"{name}.npz")
            net.train()
            tagger = Tagger(RUNS / f"{name}.npz", tags, INTENTS if is_sentence else ())
            result = score(f"{name}_dev", tagger=tagger)
            run["history"].append({"step": step, "loss": sum(losses) / len(losses), **result})
            losses = []
            torch.save(
                {
                    "step": step,
                    "steps": steps,
                    "net": net.state_dict(),
                    "opt": opt.state_dict(),
                    "plan": plan.state_dict(),
                    "random": r.getstate(),
                    "torch_random": torch.get_rng_state(),
                },
                checkpoint,
            )
            save_run(run, "학습 중")
            last = run["history"][-1]
            print(
                f"[{name}] {step:5}/{steps} 손실 {last['loss']:.3f} "
                f"연습 문제 {last['모두 맞음']:.0%} ({run['seconds']:.0f}초)",
                flush=True,
            )
    except KeyboardInterrupt:
        save_run(run, "멈춤")
        print(f"\n[{name}] 멈췄어요. 이어서 하려면 --resume 을 붙이세요.")
        raise SystemExit(1) from None
    except BaseException:
        save_run(run, "오류")
        raise
    # 끝까지 돌았을 때만 서버가 쓰는 파일을 바꾼다
    WEIGHTS.mkdir(exist_ok=True)
    (WEIGHTS / f"{name}.npz").write_bytes((RUNS / f"{name}.npz").read_bytes())
    save_run(run, "끝")
    print(f"[{name}] 끝. {WEIGHTS.name}/{name}.npz 에 저장했어요.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("names", nargs="*", help="sentence, cell (비우면 둘 다)")
    parser.add_argument("--steps", type=int, default=2500, help="학습 횟수")
    parser.add_argument("--every", type=int, default=250, help="중간 저장·채점 간격")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--resume", action="store_true", help="멈춘 곳부터 이어서")
    args = parser.parse_args()
    if unknown := set(args.names) - {"sentence", "cell"}:
        parser.error(f"모르는 이름: {', '.join(unknown)}")
    for name in args.names or ["sentence", "cell"]:
        train(name, args.steps, args.every, args.seed, args.resume)


if __name__ == "__main__":
    main()
