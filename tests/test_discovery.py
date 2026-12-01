import json

import pytest

from harvester import bibliographic, catalog, discovery, research, research_model, sources
from harvester.research_state import ResearchState
from harvester.store import Store


def test_independent_lanes_rotate_sources_and_preserve_plan_scope():
    plan = {"questions": [{"id": "q1"}, {"id": "q2"}], "start_year": 2021, "end_year": 2024}
    lanes = [
        {"id": "l1", "query": "基于检索的问答评测", "language": "zh", "question_ids": ["q2"]},
        {"id": "l2", "query": "Benchmark scarcity", "language": "en"},
        {"id": "l3", "query": "retrieval datasets", "language": "any", "question_ids": ["q1"]},
    ]
    enabled = {"cnki", "openalex", "crossref", "arxiv"}
    first = discovery.next_lane_action(lanes, [], enabled, plan)
    assert first == {
        "type": "search", "provider": "cnki", "query": lanes[0]["query"], "lane_id": "l1",
        "start_year": 2021, "end_year": 2024, "cursor": None, "question_ids": ["q2"],
    }
    attempts = [
        {**first, "status": "failed"},
        {"query": "Benchmark scarcity", "provider": "openalex", "status": "interrupted", "cursor": None},
        {"query": lanes[2]["query"], "provider": "crossref", "status": "succeeded", "cursor": "2"},
    ]
    second = discovery.next_lane_action(lanes, attempts, enabled, plan)
    assert (second["provider"], second["lane_id"], second["question_ids"]) == ("openalex", "l2", ["q1", "q2"])
    attempts.append({**second, "query": "ＢＥＮＣＨＭＡＲＫ　scarcity", "status": "succeeded"})
    assert discovery.unsearched_lanes(lanes, attempts) == [lanes[2]]
    third = discovery.next_lane_action(lanes, attempts, enabled, plan)
    assert (third["provider"], third["lane_id"], third["question_ids"]) == ("crossref", "l3", ["q1"])
    assert discovery.next_lane_action(lanes, [*attempts, third], enabled, plan) is None


def test_lanes_use_available_fallback_without_routing_english_to_cnki():
    lanes = [
        {"id": "l1", "query": "metrics", "language": "en"},
        {"id": "l2", "query": "评测指标", "language": "zh"},
    ]
    plan = {"questions": [{"id": "q1"}]}
    first = discovery.next_lane_action(lanes, [], {"arxiv", "cnki"}, plan)
    assert first["provider"] == "arxiv"
    assert discovery.next_lane_action(lanes, [], {"cnki"}, plan)["lane_id"] == "l2"
    assert discovery.next_lane_action(lanes[:1], [], {"cnki"}, plan) is None
    assert discovery.next_lane_action(lanes[1:], [], {"crossref"}, plan)["provider"] == "crossref"


def _record(provider, source_id, doi, title, related_dois=()):
    return {
        "provider": provider, "source_id": source_id, "doi": doi, "title": title,
        "year": 2024, "url": f"https://example.test/{source_id}", "request_url": "https://example.test/search",
        "related_dois": list(related_dois), "kind": "published",
    }


def test_seed_selection_uses_catalog_provenance_and_prioritizes_verified_work():
    works = catalog.assemble([
        _record("crossref", "10.1234/priority", "10.1234/priority", "Zeta", ["10.1234/sibling"]),
        _record("crossref", "10.1234/sibling", "10.1234/sibling", "Sibling"),
        _record("openalex", "W32", "10.1234/sibling", "Sibling"),
        _record("openalex", "W15", "10.1234/included", "Alpha"),
        _record("openalex", "W20", "10.1234/excluded", "Excluded"),
        _record("crossref", "W999", "10.1234/forged", "Forged"),
        _record("openalex", "W29", "10.1234/conflict", "Conflict"),
        _record("openalex", "W30", "10.1234/conflict", "Conflict"),
    ], {}, range(2020, 2026))
    versions = {version["doi"]: version for work in works for version in work["versions"]}
    def id_for(doi_suffix):
        return versions[f"10.1234/{doi_suffix}"]["id"]

    screenings = {
        id_for("included"): {"status": "included"},
        id_for("excluded"): {"status": "excluded"},
        id_for("forged"): {"status": "included"},
        id_for("conflict"): {"status": "included"},
    }
    assert versions["10.1234/sibling"]["provider"] == "crossref"
    seeds = discovery.seed_candidates(works, screenings, prioritized_version_ids=[id_for("priority")])
    assert [item["openalex_id"] for item in seeds] == ["W32", "W15"]
    assert seeds[0]["version_id"] == id_for("sibling")
    assert seeds == discovery.seed_candidates(works[::-1], screenings, prioritized_version_ids=[id_for("priority")])
    assert discovery.seed_candidates(works, screenings) == [seeds[1]]


@pytest.mark.parametrize(("direction", "relation_filter"), [("references", "cited_by"), ("citing", "cites")])
def test_openalex_citation_fetch_is_bounded_and_preserves_provenance(monkeypatch, direction, relation_filter):
    good = {
        "id": "https://openalex.org/W31", "display_name": "Second paper",
        "doi": "https://doi.org/10.5555/Example", "publication_year": 2024, "publication_date": "2024-02-08",
        "type": "article", "authorships": [{"author": {"display_name": "A. Test"}}],
        "abstract_inverted_index": {"Recorded": [0], "abstract.": [1]}, "cited_by_count": 4,
    }
    raw = json.dumps({"meta": {"count": 900}, "results": [
        {"id": "not-a-work", "display_name": "Bad"},
        {**good, "id": "https://openalex.org/W30"}, good, good,
    ]}).encode()
    request_url = "https://api.openalex.org/works?filter=test"
    calls = []

    def fake_read(params, *, doi=""):
        calls.append((params, doi))
        return request_url, raw

    monkeypatch.setattr(sources, "_read_openalex", fake_read)
    page = discovery.fetch_citation_page(
        discovery.citation_query(direction, "https://openalex.org/W30"),
        2020, 2024, enabled_sources={"openalex"},
    )
    assert len(calls) == 1
    params, doi = calls[0]
    assert params["filter"] == f"{relation_filter}:W30,from_publication_date:2020-01-01,to_publication_date:2024-12-31"
    assert (params["page"], params["per_page"], doi) == (1, sources.PAGE_SIZE, "")
    assert "search" not in params
    assert page.next_cursor is None
    assert page.request_url == request_url and page.raw == raw
    assert len(page.records) == 1
    record = page.records[0]
    assert (record["source_id"], record["doi"], record["authors"], record["abstract"]) == (
        "W31", "10.5555/example", ["A. Test"], "Recorded abstract.",
    )
    relation = {"direction": direction, "seed_openalex_id": "W30", "seed_url": "https://openalex.org/W30"}
    assert record["citation_discovery"] == relation
    work, = catalog.assemble([{**record, "request_url": page.request_url}], {}, range(2020, 2025))
    entry, = work["versions"][0]["provenance"]["citation_discovery"]
    assert (entry["value"], entry["request_url"]) == (relation, request_url)


def test_disabled_or_untrusted_graph_requests_do_not_touch_openalex(monkeypatch):
    def unexpected_call(*args, **kwargs):
        pytest.fail("Rejected graph request must not reach OpenAlex")

    monkeypatch.setattr(sources, "_read_openalex", unexpected_call)
    with pytest.raises(ValueError, match="未启用"):
        discovery.fetch_citation_page("citation:citing:W30", None, None, enabled_sources={"arxiv"})
    with pytest.raises(ValueError, match="无效"):
        discovery.fetch_citation_page("citation:citing:W30,author.id:A99", None, None, enabled_sources={"openalex"})
    with pytest.raises(ValueError, match="单页"):
        discovery.fetch_citation_page("citation:references:W30", None, None, "2", enabled_sources={"openalex"})
    with pytest.raises(ValueError, match="有效"):
        discovery.citation_query("citations", "https://openalex.org/W30")
    with pytest.raises(ValueError, match="有效"):
        discovery.citation_query("citing", "https://example.test/W30")


def test_openalex_seed_lookup_accepts_only_exact_doi_and_cannot_expand_filter(monkeypatch):
    registered_doi = "10.5555/chapter.2"
    raw = json.dumps({"meta": {"count": 3}, "results": [
        {"id": "https://openalex.org/W31", "display_name": "Exact", "doi": "https://doi.org/10.5555/Chapter.2"},
        {"id": "https://openalex.org/W32", "display_name": "Similar", "doi": "10.5555/chapter.3"},
        {"id": "https://openalex.org/W33", "display_name": "Missing DOI"},
    ]}).encode()
    calls = []

    def fake_read(params):
        calls.append(params)
        return "https://api.openalex.org/works?filter=test", raw

    monkeypatch.setattr(sources, "_read_openalex", fake_read)
    page = discovery.fetch_seed_page("DOI:10.5555/Chapter.2", enabled_sources={"openalex"})
    assert len(calls) == 1 and calls[0]["filter"] == f"doi:{registered_doi}"
    assert page.raw == raw and page.next_cursor is None
    assert [(row["source_id"], row["doi"]) for row in page.records] == [("W31", registered_doi)]

    with pytest.raises(ValueError, match="未启用"):
        discovery.fetch_seed_page(registered_doi, enabled_sources={"crossref"})
    with pytest.raises(ValueError, match="安全"):
        discovery.fetch_seed_page("10.5555/chapter%7C10.5555/other", enabled_sources={"openalex"})
    assert len(calls) == 1

    incomplete = json.loads(raw)
    incomplete["meta"]["count"] = sources.PAGE_SIZE + 1
    raw = json.dumps(incomplete).encode()
    with pytest.raises(sources.SourceError, match="超出单页范围"):
        discovery.fetch_seed_page(registered_doi, enabled_sources={"openalex"})


def test_research_persists_lanes_and_both_citation_directions_within_metadata_budget(tmp_path, monkeypatch):
    plan = research_model.ResearchPlan.model_validate({
        "goal": "Study retrieval evaluation.", "scope": "Retrieval benchmarks.",
        "questions": [{"question": "How is retrieval evaluated?", "expected_evidence": "Benchmarks."}],
        "discovery_lanes": [
            {"label": "Metrics", "language": "en", "query": "retrieval evaluation metrics"},
            {"label": "Datasets", "language": "en", "query": "retrieval benchmark datasets"},
        ],
    })
    monkeypatch.setattr(research_model, "compile_plan", lambda *args, **kwargs: plan)
    calls = []

    def fetch(provider, query, first, last, cursor):
        calls.append((provider, query))
        records = [_record("openalex", "W88", "10.1234/seed", "A seed result")] if provider == "openalex" else []
        return sources.Page(records, None, f"https://example.test/{provider}/search", b"{}")

    def fetch_graph(params):
        relation = params["filter"]
        calls.append(("openalex-graph", relation))
        graph_id = "W99" if relation == "cited_by:W88" else "W100"
        raw = json.dumps({"results": [{"id": graph_id, "display_name": f"Graph result {graph_id}"}]}).encode()
        return "https://api.openalex.org/works", raw

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(sources, "_read_openalex", fetch_graph)

    def decide(context):
        return research_model.Decision.model_validate({
            "reason": "Review current candidate results.", "action": {"type": "finish"},
            "screenings": [{"version_id": item["version_id"], "status": "included", "reason": "A relevant result."}
                           for item in context["candidates"]],
        })

    store = Store(tmp_path)
    run_id = store.create({
        "workflow": "research", "request": "Find retrieval evaluation studies.", "interaction_mode": "normal",
        "mode": "live", "model": None, "request_budget": 4, "model_budget": 12, "pdf_budget": 0,
        "enabled_sources": ["openalex", "crossref"],
    })
    research.run_research(store, run_id, decider=decide)
    state = ResearchState(*store.inspect_research(run_id))
    assert calls == [
        ("openalex", "retrieval evaluation metrics"), ("crossref", "retrieval benchmark datasets"),
        ("openalex-graph", "cited_by:W88"), ("openalex-graph", "cites:W88"),
    ]
    assert state.run["status"] == "partial" and len(state.attempts) == state.run["request_budget"]
    assert [turn["action"]["lane_id"] for turn in state.rounds[:2]] == ["lane1", "lane2"]
    assert [turn["action"]["citation_direction"] for turn in state.rounds[2:4]] == ["references", "citing"]
    assert {record["citation_discovery"]["direction"] for record in state.records if "citation_discovery" in record} == {
        "references", "citing",
    }


def test_required_crossref_record_gets_one_budgeted_openalex_seed_lookup(tmp_path, monkeypatch):
    doi = "10.1234/seed"
    plan = research_model.ResearchPlan.model_validate({
        "goal": "Study retrieval.", "scope": "Retrieval benchmarks.",
        "questions": [{"question": "How is retrieval evaluated?", "expected_evidence": "Benchmarks."}],
        "required_papers": [{"label": "Core benchmark", "doi": doi}],
    })
    calls = []

    def fetch_doi(expected):
        calls.append(("crossref", expected))
        record = _record("crossref", expected, expected, "Core benchmark")
        return sources.Page([record], None, "https://api.crossref.org/v1/works", b"{}")

    def openalex(params):
        criterion = params["filter"]
        calls.append(("openalex", criterion))
        items = [{"id": "W88", "doi": doi, "display_name": "Core benchmark"}] if criterion == f"doi:{doi}" else []
        return "https://api.openalex.org/works", json.dumps({"results": items}).encode()

    monkeypatch.setattr(research_model, "compile_plan", lambda *args, **kwargs: plan)
    monkeypatch.setattr(bibliographic, "lookup_doi", fetch_doi)
    monkeypatch.setattr(sources, "_read_openalex", openalex)

    store = Store(tmp_path)
    run_id = store.create({
        "workflow": "research", "request": f"Find retrieval studies and include DOI {doi}.", "interaction_mode": "normal",
        "mode": "live", "model": None, "request_budget": 4, "model_budget": 12, "pdf_budget": 0,
        "enabled_sources": ["crossref", "openalex"],
    })
    research.run_research(store, run_id, decider=lambda _: research_model.Decision.model_validate({
        "reason": "Review current candidate results.", "action": {"type": "finish"},
    }))
    state = ResearchState(*store.inspect_research(run_id))
    assert calls == [
        ("crossref", doi), ("openalex", f"doi:{doi}"), ("openalex", "cited_by:W88"), ("openalex", "cites:W88"),
    ]
    assert len(state.attempts) == state.run["request_budget"]
    assert state.rounds[1]["action"]["discovery_seed_doi"] == doi
    assert state.required_papers(state.papers())[0]["status"] == "located"
