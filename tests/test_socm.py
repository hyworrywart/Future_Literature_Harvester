from harvester import demo
from harvester.engine import view


def _run(**overrides):
    return {
        "status": "running",
        "start_year": 2023,
        "end_year": 2025,
        "target": 6,
        "request_budget": 4,
        "queries": list(demo.DEMO_QUERIES),
        "strategy": "adaptive",
        **overrides,
    }


def _first_round():
    attempts = []
    sightings = []
    query = demo.DEMO_QUERIES[0]
    for provider in ("arxiv", "crossref"):
        page = demo.fetch_page(provider, query, 2023, 2025)
        sightings.extend({**record, "request_url": page.request_url} for record in page.records)
        attempts.append({
            "provider": provider, "query": query, "start_year": 2023, "end_year": 2025,
            "cursor": None, "next_cursor": page.next_cursor, "status": "succeeded",
        })
    return attempts, sightings


def test_socm_shows_distinct_evidence_and_actual_next_request():
    facets = [
        {"id": "boundary", "label": "定长边界", "question": "是否使用定长边界？", "terms": ["fixed length"]},
        {"id": "substring", "label": "精确匹配", "question": "是否匹配完整词？", "terms": ["engt"]},
    ]
    run = _run(planning={"need": {"questions": facets}})
    attempts, sightings = _first_round()

    state = view(run, attempts, sightings, {})
    socm = state["socm"]
    assert socm["frontier"]["next"]["start_year"] == 2024
    assert socm["frontier"]["next"]["end_year"] == 2024
    assert socm["frontier"]["next"]["provider"] == "arxiv"
    assert socm["frontier"]["completed"] == 2
    assert socm["evidence"] == {"works": 2, "versions": 3, "sightings": 4}
    assert socm["coverage"]["facets"] == facets
    row = socm["coverage"]["rows"][0]
    assert row == {
        "year": 2025, "target": 2, "count": 2, "gap": 0, "sources": {"arxiv": 2, "crossref": 1},
        "facets": {"boundary": 1, "substring": 0},
    }
    assert [item["gap"] for item in socm["coverage"]["rows"]] == [0, 2, 2]

    assert view({**run, "request_budget": 2}, attempts, sightings, {})["socm"]["frontier"]["next"] is None
    assert view({**run, "status": "partial"}, attempts, sightings, {})["socm"]["frontier"]["next"] is None


def test_socm_represents_failed_attempts_and_legacy_runs():
    attempts, sightings = _first_round()
    failure = {**attempts[1], "status": "rate_limited", "detail": "retry-after"}
    state = view(_run(status="interrupted"), [attempts[0], failure], sightings[:2], {})

    assert state["planning"] is None
    assert state["socm"]["coverage"]["facets"] == []
    assert state["socm"]["failures"] == [failure]
    assert state["socm"]["frontier"]["failed"] == 1
    assert state["socm"]["frontier"]["next"]["provider"] == "arxiv"
