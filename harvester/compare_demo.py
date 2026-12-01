"""Replay the same offline sources with a four-request budget for each strategy."""

from pathlib import Path
from tempfile import TemporaryDirectory

from . import demo
from .engine import run_search, view
from .store import Store


def compare() -> list[dict]:
    with TemporaryDirectory() as directory:
        store = Store(Path(directory))
        results = []
        for strategy in ("fixed", "adaptive"):
            run_id = store.create({
                "mode": "demo", "topic": demo.DEMO_TOPIC, "queries": list(demo.DEMO_QUERIES),
                "start_year": demo.DEMO_START_YEAR, "end_year": demo.DEMO_END_YEAR,
                "target": demo.DEMO_TARGET, "strategy": strategy, "request_budget": demo.DEMO_REQUEST_BUDGET,
            })
            run_search(store, run_id)
            snapshot = store.inspect(run_id)
            result = view(*snapshot)
            result["sightings_count"] = len(snapshot[2])
            result["versions_count"] = sum(work["versions_count"] for work in result["works"])
            results.append(result)
        return results
