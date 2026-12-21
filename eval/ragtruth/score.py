"""Score the claim checker and DeepEval against RAGTruth's human labels.

    python3 eval/ragtruth/score.py sample
    python3 eval/ragtruth/score.py pilot --show

Reads the raw verdicts written by run_tools.py and makes no judge calls. The scoring rules are
described in README.md.
"""

import argparse
import json
import math
import random
import re
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).parent
TOOLS = ("checker", "deepeval")
LEVELS = ("answer", "sentence")
WEAK_MATCH = 0.5
BOOTSTRAP_ROUNDS = 2000

ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "st", "vs", "etc", "e.g", "i.e", "a.m", "p.m", "approx", "no", "u.s", "oz", "min"}
STOPWORDS = set("a an the and or but of to in on at for from by with as is are was were be been it its this that these those".split())
SENTENCE_END = re.compile(r"\n+|[.!?][\"')\]]*(?=\s+[\"'(\[]?[A-Z0-9])")
CITATION = re.compile(r"\s*[(\[]?passages? [\d, and]+[)\]]?\.?\s*", re.IGNORECASE)


# Reading results

def read_records(path: Path) -> list[dict]:
    """Read JSON objects from a file, one per line or pretty-printed."""
    text, decoder, position, records = path.read_text(encoding="utf-8"), json.JSONDecoder(), 0, []
    while position < len(text):
        if text[position].isspace():
            position += 1
            continue
        record, position = decoder.raw_decode(text, position)
        records.append(record)
    return records


def results_path(name: str, model: str) -> Path:
    return HERE / "results" / f"{name}-{model.replace(':', '-')}.jsonl"


def load_results(name: str, model: str) -> dict[str, dict[str, dict]]:
    """Successful results by answer id, then by tool."""
    results: dict[str, dict[str, dict]] = defaultdict(dict)
    for record in read_records(results_path(name, model)):
        if not record["error"]:
            results[record["id"]][record["tool"]] = record
    return results


# Matching claims to sentences

def split_sentences(text: str) -> list[tuple[int, int]]:
    """Return the (start, end) offsets of each sentence.

    Line breaks always end a sentence; abbreviations and list numbers do not. Pieces without letters
    and bare citations such as "(Passage 1)" are dropped.
    """
    cuts = [0]
    for match in SENTENCE_END.finditer(text):
        if not match.group().startswith("\n"):
            words = text[cuts[-1]:match.start()].split()
            before = words[-1].lower().strip("(\"'") if words else ""
            if before in ABBREVIATIONS or (before.isdigit() and len(words) == 1):
                continue
        cuts.append(match.end())
    cuts.append(len(text))

    spans = []
    for start, end in zip(cuts, cuts[1:]):
        piece = text[start:end]
        if re.search(r"[A-Za-z]", piece) and not CITATION.fullmatch(piece):
            spans.append((start + len(piece) - len(piece.lstrip()), start + len(piece.rstrip())))
    return spans


def words_of(text: str) -> set[str]:
    """Content words and numbers, with words cut to five letters as a light stemmer."""
    found = re.findall(r"\d+(?:[.,]\d+)*|[a-z]+", text.lower())
    return {w if w[0].isdigit() else w[:5] for w in found if w not in STOPWORDS}


def match_sentence(claim: str, sentences: list[str]) -> tuple[int, float]:
    """Return the index of the sentence that best matches a claim, and the share of the claim it covers.

    Claim words are weighted by inverse sentence frequency within the answer.
    """
    sentence_words = [words_of(s) for s in sentences]
    weight = {
        w: math.log(1 + len(sentences) / max(1, sum(w in s for s in sentence_words))) for w in words_of(claim)
    }
    total = sum(weight.values()) or 1.0
    scores = [sum(weight[w] for w in weight if w in s) / total for s in sentence_words]
    best = max(range(len(sentences)), key=lambda i: scores[i])
    return best, scores[best]


def overlaps(text: str, a: tuple[int, int], b: tuple[int, int]) -> bool:
    """True if two spans share at least one word character."""
    return bool(re.search(r"\w", text[max(a[0], b[0]):max(0, min(a[1], b[1]))]))


def score_row(row: dict, results: dict) -> dict:
    """Compare each tool's flags with the human labels for one answer. implicit_true labels count as clean."""
    response = row["response"]
    spans = split_sentences(response)
    sentences = [response[a:b] for a, b in spans]
    real = [label for label in row["labels"] if not label["implicit_true"]]
    implicit = [label for label in row["labels"] if label["implicit_true"]]

    def touching(labels: list[dict]) -> list[list[dict]]:
        return [[l for l in labels if overlaps(response, span, (l["start"], l["end"]))] for span in spans]

    real_hits, implicit_hits = touching(real), touching(implicit)
    scored = {
        "source_id": row["source_id"],
        "truth": bool(real),
        "sentence_truth": [bool(hits) for hits in real_hits],
        "sentence_types": [{l["label_type"] for l in hits} for hits in real_hits],
        "sentence_implicit": [bool(i) and not r for i, r in zip(implicit_hits, real_hits)],
        "sentences": sentences,
    }
    for tool in TOOLS:
        flagged = [False] * len(sentences)
        matches = []
        for claim in results[tool]["claims"]:
            index, share = match_sentence(claim["claim"], sentences)
            flagged[index] |= claim["verdict"] != "supported"
            matches.append((claim, index, share))
        scored[tool] = {"flag": any(flagged), "sentences": flagged, "matches": matches}
    return scored


# Statistics

def prf(pairs: list[tuple[bool, bool]]) -> dict:
    """Precision, recall, F1 and counts from (truth, flagged) pairs. A rate is None when undefined."""
    tp = sum(t and f for t, f in pairs)
    fp = sum(f and not t for t, f in pairs)
    fn = sum(t and not f for t, f in pairs)
    return {
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "f1": 2 * tp / (2 * tp + fp + fn) if tp + fp + fn else None,
        "counts": f"{tp} caught, {fn} missed, {fp} false alarms, {len(pairs) - tp - fp - fn} correctly passed",
    }


def pairs_for(scored: list[dict], tool: str, level: str) -> list[tuple[bool, bool]]:
    if level == "answer":
        return [(s["truth"], s[tool]["flag"]) for s in scored]
    return [pair for s in scored for pair in zip(s["sentence_truth"], s[tool]["sentences"])]


def bootstrap_draws(scored: list[dict]) -> list[list[dict]]:
    """Resample whole source questions, since several answers can share one."""
    groups = defaultdict(list)
    for s in scored:
        groups[s["source_id"]].append(s)
    groups = list(groups.values())
    rng = random.Random(0)
    return [[s for g in rng.choices(groups, k=len(groups)) for s in g] for _ in range(BOOTSTRAP_ROUNDS)]


def percentile_95(values: list[float]) -> tuple[float, float]:
    values = sorted(values)
    return values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]


def intervals(draws: list[list[dict]], tool: str, level: str) -> dict[str, tuple[float, float]]:
    values = defaultdict(list)
    for drawn in draws:
        for name, value in prf(pairs_for(drawn, tool, level)).items():
            if name != "counts" and value is not None:
                values[name].append(value)
    return {name: percentile_95(v) for name, v in values.items()}


def f1_gap_interval(draws: list[list[dict]], level: str) -> tuple[float, float]:
    """95% interval for checker F1 minus DeepEval F1, paired on the same draws."""
    gaps = []
    for drawn in draws:
        a, b = (prf(pairs_for(drawn, tool, level))["f1"] for tool in TOOLS)
        if a is not None and b is not None:
            gaps.append(a - b)
    return percentile_95(gaps)


def mcnemar(scored: list[dict]) -> tuple[int, int, float]:
    """Exact McNemar test on per-answer correctness. Returns (only checker right, only DeepEval right, p)."""
    right = {tool: [s[tool]["flag"] == s["truth"] for s in scored] for tool in TOOLS}
    only_checker = sum(c and not d for c, d in zip(right["checker"], right["deepeval"]))
    only_deepeval = sum(d and not c for c, d in zip(right["checker"], right["deepeval"]))
    n, k = only_checker + only_deepeval, min(only_checker, only_deepeval)
    p = min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2**n) if n else 1.0
    return only_checker, only_deepeval, p


# Report

def print_prf(scored: list[dict]) -> None:
    draws = bootstrap_draws(scored)
    for level in LEVELS:
        print(f"\nPer {level}")
        for tool in TOOLS:
            result, ranges = prf(pairs_for(scored, tool, level)), intervals(draws, tool, level)
            cells = [
                f"{k} {result[k]:.0%} ({ranges[k][0]:.0%}-{ranges[k][1]:.0%})" if result[k] is not None else f"{k} n/a"
                for k in ("precision", "recall", "f1")
            ]
            print(f"  {tool:9} {'  '.join(cells)}   [{result['counts']}]")


def print_paired(scored: list[dict]) -> None:
    draws = bootstrap_draws(scored)
    print("\nPaired comparison (same answers, resampled by source question)")
    for level in LEVELS:
        low, high = f1_gap_interval(draws, level)
        print(f"  {level:9} checker F1 minus DeepEval F1: 95% interval {low:+.0%} to {high:+.0%}")
    only_checker, only_deepeval, p = mcnemar(scored)
    print(f"  McNemar on answers: only the checker right on {only_checker}, only DeepEval right on {only_deepeval}, p = {p:.2g}")


def print_failures_as_misses(rows: list[dict], results: dict) -> None:
    """Rescore with DeepEval's failed answers counted as flagging nothing."""
    attempted = [row for row in rows if "checker" in results[row["id"]]]
    failed = [row for row in attempted if "deepeval" not in results[row["id"]]]
    if not failed:
        return
    on_bad = sum(any(not l["implicit_true"] for l in row["labels"]) for row in failed)
    rescored = [score_row(row, {"deepeval": {"claims": []}, **results[row["id"]]}) for row in attempted]
    print(f"\nDeepEval's {len(failed)} failures counted as flagging nothing ({on_bad} of them on bad answers), "
          f"on all {len(attempted)} answers the checker finished")
    print_prf(rescored)


def print_by_kind(scored: list[dict]) -> None:
    def cells(selected) -> str:
        parts = []
        for tool in TOOLS:
            hits = [flag for s in scored for keep, flag in zip(selected(s), s[tool]["sentences"]) if keep]
            parts.append(f"{tool} {sum(hits)} of {len(hits)}")
        return "   ".join(parts)

    print("\nBad sentences caught, by kind of hallucination (a sentence can carry more than one kind)")
    for kind in sorted({k for s in scored for types in s["sentence_types"] for k in types}):
        print(f"  {kind:24} {cells(lambda s: [kind in types for types in s['sentence_types']])}")
    print(f"  {'True but not in sources':24} {cells(lambda s: s['sentence_implicit'])}"
          "   (counted as clean; flagging them is a false alarm)")


def print_cost(ready: list[dict], results: dict, scored: list[dict]) -> None:
    print("\nCost and matching")
    for tool in TOOLS:
        records = [results[row["id"]][tool] for row in ready]
        matches = [m for s in scored for m in s[tool]["matches"]]
        weak = sum(share < WEAK_MATCH for _, _, share in matches)
        n = len(records)
        print(f"  {tool:9} {sum(r['seconds'] for r in records) / n:.1f}s, {sum(r['calls'] for r in records) / n:.1f} calls, "
              f"{sum(r['tokens_in'] for r in records) / n:.0f} tokens in, {sum(r['tokens_out'] for r in records) / n:.0f} out per answer; "
              f"{len(matches)} claims, {weak} matched weakly (<{WEAK_MATCH:.0%})")


def show(row: dict, s: dict) -> None:
    """Print one answer sentence by sentence, with the human labels and each tool's flags."""
    print(f"\n{'=' * 100}\n{row['id']}  {row['model']}  people say: {'BAD' if s['truth'] else 'clean'}   Q: {row['question']}")
    for i, sentence in enumerate(s["sentences"]):
        marks = " ".join(["HUMAN" if s["sentence_truth"][i] else "  -  "] + [t.upper() if s[t]["sentences"][i] else "-".center(8) for t in TOOLS])
        print(f"  [{i}] {marks:24} {sentence}")
    for label in row["labels"]:
        print(f"  human span ({label['label_type']}, implicit_true={label['implicit_true']}): {label['text']}")
    for tool in TOOLS:
        for claim, index, share in s[tool]["matches"]:
            if claim["verdict"] != "supported" or share < WEAK_MATCH:
                print(f"  {tool}: {claim['verdict']} -> [{index}] match {share:.0%}: {claim['claim']}  | {claim['reason']}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("name", help="pilot or sample")
    parser.add_argument("--show", action="store_true", help="print every answer with its labels and flags")
    parser.add_argument("--model", default="qwen3:8b", help="judge model whose results to score")
    args = parser.parse_args()

    rows = read_records(HERE / f"{args.name}.jsonl")
    results = load_results(args.name, args.model)
    ready = [row for row in rows if len(results[row["id"]]) == len(TOOLS)]
    if not ready:
        raise SystemExit("No answers finished by both tools yet.")
    scored = [score_row(row, results[row["id"]]) for row in ready]

    if args.show:
        for row, s in zip(ready, scored):
            show(row, s)

    print(f"\n{len(ready)} of {len(rows)} answers finished by both tools, {sum(s['truth'] for s in scored)} bad. "
          f"{sum(len(s['sentences']) for s in scored)} sentences, {sum(sum(s['sentence_truth']) for s in scored)} bad.")
    print_prf(scored)
    print_paired(scored)
    print_failures_as_misses(rows, results)
    print_by_kind(scored)
    print_cost(ready, results, scored)


if __name__ == "__main__":
    main()
