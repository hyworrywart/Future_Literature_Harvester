"""Project persisted search observations into the workbench's four views."""

from __future__ import annotations

from collections import Counter
import re
import unicodedata

FAILURE_STATUSES = {"failed", "rate_limited", "retrying", "interrupted"}
TERMINAL_FAILURE_STATUSES = {"failed", "rate_limited"}
WORDS = re.compile(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+")


def _normal_text(value: str) -> str:
    return " ".join(WORDS.findall(unicodedata.normalize("NFKC", value).casefold()))


def _coverage_map(works: list[dict], yearly: list[dict], facets: list[dict],
                  providers: tuple[str, ...]) -> dict:
    rows = {
        row["year"]: {
            **row,
            "gap": max(0, row["target"] - row["count"]),
            "sources": dict.fromkeys(providers, 0),
            "facets": dict.fromkeys((facet["id"] for facet in facets), 0),
        }
        for row in yearly
    }
    facet_terms = {
        facet["id"]: tuple(
            f" {normalized} " for term in facet["terms"] if (normalized := _normal_text(term))
        )
        for facet in facets
    }
    for work in works:
        row = rows.get(work["year"])
        if row is None:
            continue
        sources = set()
        texts = set()
        for version in work["versions"]:
            sources.add(version["provider"])
            observations = version["provenance"]
            sources.update(entry["provider"] for values in observations.values() for entry in values)
            if facet_terms:
                for field in ("title", "abstract"):
                    for entry in observations.get(field, ()):
                        texts.add(f" {_normal_text(entry['value'])} ")
        for provider in sources.intersection(providers):
            row["sources"][provider] += 1
        for facet_id, terms in facet_terms.items():
            if any(term in text for term in terms for text in texts):
                row["facets"][facet_id] += 1
    return {"facets": facets, "rows": list(rows.values())}


def snapshot(run: dict, works: list[dict], attempts: list[dict], sightings: int,
             yearly: list[dict], providers: tuple[str, ...], candidate: dict | None) -> dict:
    plan = run.get("planning") or {}
    facets = plan.get("need", {}).get("questions", [])
    statuses = Counter(attempt["status"] for attempt in attempts)
    return {
        "frontier": {
            "next": candidate,
            "completed": statuses["succeeded"],
            "failed": sum(statuses[status] for status in TERMINAL_FAILURE_STATUSES),
            "used": len(attempts),
            "budget": run["request_budget"],
        },
        "evidence": {
            "works": len(works),
            "versions": sum(len(work["versions"]) for work in works),
            "sightings": sightings,
        },
        "coverage": _coverage_map(works, yearly, facets, providers),
        "failures": [attempt for attempt in attempts if attempt["status"] in FAILURE_STATUSES],
    }
