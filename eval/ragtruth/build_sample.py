"""Build the RAGTruth QA sample from a pinned commit of the dataset.

    python eval/ragtruth/build_sample.py                                             # sample.jsonl, 200 test answers
    python eval/ragtruth/build_sample.py --split train --size 10 --out pilot.jsonl   # pilot.jsonl

Keeps QA answers with quality "good" from one split and draws a balanced sample: half with at least one
labelled span, half with none, round-robin across the generating models. Each output line holds
id, source_id, model, question, passages, response, hallucinated and labels. Label offsets index
into response.
"""

import argparse
import json
import random
import re
import urllib.request
from collections import defaultdict
from pathlib import Path

COMMIT = "c103204b9ce28d6bbad859304bf30de72b8ed8fe"
BASE_URL = f"https://raw.githubusercontent.com/ParticleMedia/RAGTruth/{COMMIT}/dataset"
HERE = Path(__file__).parent
LABEL_FIELDS = ("start", "end", "text", "label_type", "implicit_true", "due_to_null")


def fetch_jsonl(name: str) -> list[dict]:
    with urllib.request.urlopen(f"{BASE_URL}/{name}") as response:
        return [json.loads(line) for line in response.read().decode("utf-8").splitlines() if line]


def split_passages(text: str) -> list[str]:
    """Split RAGTruth's "passage 1: ...\\n\\npassage 2: ..." block into a list."""
    parts = re.split(r"(?:^|\n\n)passage \d+:", text)
    return [p.strip() for p in parts if p.strip()]


def take_spread(rows: list[dict], n: int, rng: random.Random) -> list[dict]:
    """Take n rows round-robin across models."""
    by_model: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_model[row["model"]].append(row)
    for bucket in by_model.values():
        rng.shuffle(bucket)

    picked: list[dict] = []
    while len(picked) < n and any(by_model.values()):
        for model in sorted(by_model):
            if by_model[model] and len(picked) < n:
                picked.append(by_model[model].pop())
    if len(picked) < n:
        raise SystemExit(f"Only {len(picked)} rows available, asked for {n}")
    return picked


def to_record(response: dict, source: dict) -> dict:
    info = source["source_info"]
    return {
        "id": response["id"],
        "source_id": response["source_id"],
        "model": response["model"],
        "question": info["question"],
        "passages": split_passages(info["passages"]),
        "response": response["response"],
        "hallucinated": bool(response["labels"]),
        "labels": [{k: label[k] for k in LABEL_FIELDS} for label in response["labels"]],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--size", type=int, default=200, help="total answers, split evenly")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--split", choices=["test", "train"], default="test")
    parser.add_argument("--out", default="sample.jsonl", help="file name inside eval/ragtruth/")
    args = parser.parse_args()

    sources = {s["source_id"]: s for s in fetch_jsonl("source_info.jsonl")}
    responses = [
        r
        for r in fetch_jsonl("response.jsonl")
        if r["split"] == args.split and r["quality"] == "good" and sources[r["source_id"]]["task_type"] == "QA"
    ]

    rng = random.Random(args.seed)
    half = args.size // 2
    bad = take_spread([r for r in responses if r["labels"]], half, rng)
    clean = take_spread([r for r in responses if not r["labels"]], args.size - half, rng)

    out = HERE / args.out
    with out.open("w", encoding="utf-8") as f:
        for r in sorted(bad + clean, key=lambda r: int(r["id"])):
            f.write(json.dumps(to_record(r, sources[r["source_id"]]), ensure_ascii=False) + "\n")
    print(f"Wrote {len(bad) + len(clean)} answers ({len(bad)} hallucinated, {len(clean)} clean) to {out}")


if __name__ == "__main__":
    main()
