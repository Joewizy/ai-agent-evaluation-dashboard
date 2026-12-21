"""Run the claim checker and DeepEval's faithfulness metric on the same RAGTruth answers.

    scripts/.venv/bin/python eval/ragtruth/run_tools.py pilot
    scripts/.venv/bin/python eval/ragtruth/run_tools.py sample --model gemini-3.6-flash

Both tools get the question, passages and answer, and use the same judge model with no fallback.
Raw verdicts are written to results/<name>-<model>.jsonl. A re-run skips finished answers and
retries failed ones. Scoring is in score.py.
"""

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

# Read at import time by deepeval and app.judge.
os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
os.environ["JUDGE_FALLBACK_MODEL"] = ""

HERE = Path(__file__).parent
BACKEND = HERE.parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv

load_dotenv(BACKEND / ".env")

from app import judge
from app.checks import claims_supported
from app.evaluate import load_metrics
from app.schemas import Run
from deepeval.metrics import FaithfulnessMetric
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import LLMTestCase
from score import read_records, results_path

RATE_LIMIT_RETRIES = 5


# Judge calls: pacing and usage counting

class Usage(threading.local):
    """Judge calls, time and tokens for the answer the current thread is scoring."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.calls = self.tokens_in = self.tokens_out = 0
        self.seconds = 0.0

    def add(self, body: dict, seconds: float) -> None:
        gemini = body.get("usageMetadata", {})
        self.calls += 1
        self.seconds += seconds
        self.tokens_in += gemini.get("promptTokenCount", 0) + body.get("prompt_eval_count", 0)
        self.tokens_out += (
            gemini.get("candidatesTokenCount", 0) + gemini.get("thoughtsTokenCount", 0) + body.get("eval_count", 0)
        )


class DailyQuotaReached(Exception):
    pass


usage = Usage()
http_post = judge.httpx.post
pace_lock = threading.Lock()
pace = {"gap": 0.0, "next": 0.0}


def wait_for_turn() -> None:
    with pace_lock:
        start = max(time.time(), pace["next"])
        pace["next"] = start + pace["gap"]
    time.sleep(max(0.0, start - time.time()))


def retry_delay(response) -> tuple[float, list[str]]:
    """The delay Gemini asks for after a 429, and the quotas that were exceeded."""
    details = response.json().get("error", {}).get("details", [])
    delay = next((float(d["retryDelay"].rstrip("s")) for d in details if "retryDelay" in d), 30.0)
    quotas = [f"{v.get('quotaId', '')}={v.get('quotaValue', '?')}" for d in details for v in d.get("violations", [])]
    return delay, quotas


def paced_post(*args, **kwargs):
    """httpx.post with request pacing and 429 retries. Records usage for successful calls only."""
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        wait_for_turn()
        started = time.time()
        response = http_post(*args, **kwargs)
        if response.status_code != 429:
            break
        delay, quotas = retry_delay(response)
        if any("PerDay" in q for q in quotas):
            raise DailyQuotaReached(", ".join(quotas))
        if attempt < RATE_LIMIT_RETRIES:
            print(f"  rate limited ({', '.join(quotas) or 'no quota named'}), waiting {delay:.0f}s", flush=True)
            with pace_lock:
                pace["next"] = max(pace["next"], time.time() + delay + 1)
    if response.status_code == 200:
        usage.add(response.json(), time.time() - started)
    return response


judge.httpx.post = paced_post


# The two tools

def run_checker(row: dict, model: str) -> list[dict]:
    """The dashboard's Grounded check, unchanged."""
    metric = next(m for m in load_metrics() if m.id == "groundedness")
    run = Run(
        id=row["id"],
        received_at=datetime.now(timezone.utc),
        agent_name="ragtruth",
        input=row["question"],
        output=row["response"],
        context=row["passages"],
    )
    outcome = claims_supported(run, metric)
    if outcome.could_not_run:
        raise judge.JudgeError(outcome.skipped_reason)
    verdicts = {"passed": "supported", "failed": "contradicted", "missing": "unsupported"}
    return [
        {
            "claim": e.item,
            "verdict": verdicts[e.verdict],
            "quote": e.source,
            "quote_found": e.found_in is not None,
            "reason": e.note,
        }
        for e in outcome.evidence
    ]


class SharedJudge(DeepEvalBaseLLM):
    """Routes DeepEval's calls through app.judge, the same client the checker uses."""

    def load_model(self):
        return self

    def generate(self, prompt: str, schema):
        return schema.model_validate(judge.ask(prompt, schema.model_json_schema(), self.name))

    async def a_generate(self, prompt: str, schema):
        return self.generate(prompt, schema)

    def get_model_name(self):
        return self.name


def run_deepeval(row: dict, model: str) -> list[dict]:
    """DeepEval's FaithfulnessMetric with its own prompts. The pass mark is applied in score.py."""
    metric = FaithfulnessMetric(
        model=SharedJudge(model),
        eval_mode="llm",
        threshold=1.0,
        penalize_ambiguous_claims=True,
        include_reason=False,
        async_mode=False,
    )
    metric.measure(
        LLMTestCase(input=row["question"], actual_output=row["response"], retrieval_context=row["passages"]),
        _show_indicator=False,
    )
    if len(metric.verdicts) != len(metric.claims):
        raise judge.JudgeError(f"{len(metric.verdicts)} verdicts for {len(metric.claims)} claims")
    verdicts = {"yes": "supported", "no": "contradicted", "borderline": "unsupported"}
    return [
        {"claim": claim, "verdict": verdicts[str(v.verdict)], "reason": v.reason}
        for claim, v in zip(metric.claims, metric.verdicts)
    ]


TOOLS = {"checker": run_checker, "deepeval": run_deepeval}


def run_one(row: dict, tool: str, model: str) -> dict:
    """Run one tool on one answer. Errors are recorded, not raised, so the batch continues."""
    usage.reset()
    result = {"id": row["id"], "tool": tool, "judge_model": model, "claims": None, "error": None}
    try:
        result["claims"] = TOOLS[tool](row, model)
    except Exception as error:
        result["error"] = f"{error.__class__.__name__}: {error}"
    result |= {
        "seconds": round(usage.seconds, 1),
        "calls": usage.calls,
        "tokens_in": usage.tokens_in,
        "tokens_out": usage.tokens_out,
    }
    return result


def load_finished(out: Path, model: str) -> list[dict]:
    """Keep successful results from an earlier run, so errors are retried."""
    kept = [r for r in read_records(out) if not r["error"]] if out.exists() else []
    if any(r["judge_model"] != model for r in kept):
        raise SystemExit(f"{out} was made with another judge model. Move it away first.")
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept))
    return kept


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("name", help="pilot or sample")
    parser.add_argument("--model", default=judge.DEFAULT_MODEL)
    parser.add_argument("--workers", type=int, default=1, help="parallel answers; keep 1 for a local model")
    parser.add_argument("--rpm", type=float, default=5, help="Gemini only: maximum calls per minute")
    args = parser.parse_args()

    os.environ["JUDGE_MODEL"] = args.model
    if judge.is_gemini(args.model):
        pace["gap"] = 60 / args.rpm
        if not judge.gemini_key():
            raise SystemExit("Gemini needs GEMINI_API_KEY in backend/.env")

    rows = read_records(HERE / f"{args.name}.jsonl")
    out = results_path(args.name, args.model)
    out.parent.mkdir(exist_ok=True)
    done = {(r["id"], r["tool"]) for r in load_finished(out, args.model)}
    todo = [(row, tool) for row in rows for tool in TOOLS if (row["id"], tool) not in done]
    print(f"{len(done)} done, {len(todo)} to run, judge {args.model}")

    errors = 0
    with ThreadPoolExecutor(args.workers) as pool, out.open("a") as f:
        for result in pool.map(lambda job: run_one(*job, args.model), todo):
            f.write(json.dumps(result, ensure_ascii=False) + "\n")
            f.flush()
            errors += bool(result["error"])
            status = result["error"] or f"{len(result['claims'])} claims"
            print(f"{result['id']} {result['tool']:8} {result['seconds']:6.1f}s  {status}", flush=True)

    judge.unload(args.model)
    print(f"Finished with {errors} errors. Results in {out}")


if __name__ == "__main__":
    main()
