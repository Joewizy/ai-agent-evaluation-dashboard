"""Sample runs for a hosted demo, whose database is wiped whenever the host restarts.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import storage
from app.schemas import Diagnosis, MetricResult, Run

SAMPLE_FILE = Path(__file__).parent / "sample_runs.json"


def load_if_empty() -> int:
    """Returns how many runs were loaded: none unless switched on, and none if any run is already stored."""
    if os.environ.get("EVAL_SAMPLE_DATA") != "1" or storage.has_runs():
        return 0
    now = datetime.now(timezone.utc)
    samples = json.loads(SAMPLE_FILE.read_text(encoding="utf-8"))
    for sample in samples:
        storage.insert_run(Run(**sample["run"], received_at=now - timedelta(hours=sample["hours_ago"])))
        storage.save_evaluation(
            [MetricResult.model_validate(result) for result in sample["results"]],
            Diagnosis.model_validate(sample["diagnosis"]),
        )
    return len(samples)
