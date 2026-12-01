from collections import Counter
import json
from threading import Barrier, Event
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient

from harvester import research_model, sources
from harvester.app import create_app
from harvester.planner import ModelConfig
from harvester.store import Store


pytestmark = pytest.mark.usefixtures("offline_bibliographic_sources")


REQUEST = "Find research on benchmark design for document retrieval."
TITLES = {
    "arxiv": "A retrieval benchmark indexed by arXiv",
    "crossref": "A retrieval benchmark indexed by Crossref",
    "openalex": "A retrieval benchmark indexed by OpenAlex",
    "dblp": "A retrieval benchmark indexed by DBLP",
    "europepmc": "A retrieval benchmark indexed by Europe PMC",
    "cnki": "文档检索评测基准研究",
}


def _page(provider, doi=None):
    request_url = f"https://{provider}.example/search"
    record = {
        "provider": provider,
        "source_id": f"{provider}-42",
        "url": f"https://{provider}.example/42",
        "title": TITLES[provider],
        "abstract": f"This article describes a retrieval benchmark indexed by {provider}.",
        "year": 2025,
        "doi": doi,
        "kind": "published",
        "publication_type": "journal-article",
    }
    return sources.Page([record], None, request_url, json.dumps(record).encode())


def _search(provider, query=None):
    return {"type": "search", "provider": provider, "query": query or f"benchmark {provider}",
            "question_ids": ["q1"]}


def _batch(*providers):
    return {"type": "search_batch", "tasks": [_search(provider) for provider in providers]}


def _screenings(context, status="included"):
    return [{"version_id": candidate["version_id"], "status": status, "reason": "Benchmark evidence."}
            for candidate in context["candidates"]]


def _source_assessment(context, status="included"):
    return research_model.SourceAssessment.model_validate({
        "screenings": _screenings(context, status),
    })


def _decision_action(context, action):
    coverage = []
    if action["type"] == "finish" and context["candidates"]:
        candidate = context["candidates"][0]
        observation = next(item for item in candidate["observations"] if item["field"] == "abstract")
        coverage.append({"question_id": "q1", "status": "supported", "reason": "Benchmark found.", "gap": "",
                         "evidence": [{"observation_id": observation["id"], "quote": observation["text"]}]})
    return research_model.Decision.model_validate({
        "reason": "Investigate the benchmark evidence.", "action": action,
        "screenings": _screenings(context), "coverage": coverage,
    })


def _start(client, *providers):
    saved = client.get("/api/config").json()
    result = client.put("/api/config", json={**saved["settings"], "revision": saved["revision"],
                                            "enabled_sources": list(providers)})
    result.raise_for_status()
    started = client.post("/api/research", json={"request": REQUEST})
    assert started.status_code == 202
    return started.json()["id"]


def _wait(client, run_id):
    deadline = monotonic() + 8
    while monotonic() < deadline:
        snapshot = client.get(f"/api/runs/{run_id}")
        snapshot.raise_for_status()
        result = snapshot.json()
        if result["status"] not in {"queued", "running"}:
            return result
        sleep(0.01)
    pytest.fail("Parallel research did not reach a terminal or resumable state")


@pytest.fixture(autouse=True)
def _mock_plan(monkeypatch):
    monkeypatch.setattr(research_model, "compile_plan", lambda request, **options: research_model.ResearchPlan(
        goal=REQUEST, scope="Bibliography and abstracts for retrieval benchmark design.", allow_pdf=False,
        questions=[research_model.ResearchQuestion(id="q1", question="What benchmarks are used?",
                                                   expected_evidence="An attributed benchmark description.")],
    ))
    def verify(context):
        results = []
        for question in context["questions"]:
            refs = [ref["id"] for ref in question["references"]
                    if ref["field"] == "abstract" and "describes a retrieval benchmark" in ref["quote"]]
            assert refs
            results.append({"question_id": question["question_id"], "status": "supported", "gap": "",
                            "reason": "The abstract describes a benchmark.", "reference_ids": refs})
        return research_model.CoverageVerification(coverage=results)

    monkeypatch.setattr(research_model, "verify_coverage", verify)


@pytest.mark.parametrize("first_provider", ["crossref", "openalex"])
def test_parallel_fetch_and_screening_merge_doi_in_planned_order(tmp_path, monkeypatch, first_provider):
    fetch_overlap = Barrier(2, timeout=3)
    screen_overlap = Barrier(2, timeout=3)
    first_page_ready = Event()
    fetch_order = []
    local_contexts = []
    aggregate_contexts = []
    dois = {"crossref": "https://doi.org/10.9999/Benchmark", "openalex": "10.9999/benchmark"}

    def fetch(provider, *args):
        fetch_overlap.wait()
        page = _page(provider, dois[provider])
        if provider != first_provider:
            assert first_page_ready.wait(3)
        fetch_order.append(provider)
        if provider == first_provider:
            first_page_ready.set()
        return page

    def assess(context):
        candidate, = context["candidates"]
        local_contexts.append(candidate)
        screen_overlap.wait()
        status = "included" if candidate["title"] == TITLES["crossref"] else "uncertain"
        return _source_assessment(context, status)

    def decide(context):
        if not context["latest"]:
            return _decision_action(context, _batch("crossref", "openalex"))
        aggregate_contexts.append(context)
        return _decision_action(context, {"type": "finish"})

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "screen_source", assess)
    monkeypatch.setattr(research_model, "decide", decide)

    with TestClient(create_app(tmp_path)) as client:
        run_id = _start(client, "crossref", "openalex")
        run = _wait(client, run_id)
        assert run["status"] == "completed", run["stop_reason"]
        assert run["requests_used"] == 2
        assert run["socm"]["frontier"]["model_used"] == 6
        assert fetch_order[0] == first_provider and len(fetch_order) == 2
        assert {candidate["title"] for candidate in local_contexts} == {TITLES["crossref"], TITLES["openalex"]}
        context, = aggregate_contexts
        merged, = context["candidates"]
        assert {item["version_id"] for item in local_contexts} == {merged["version_id"]}
        assert {item["text"] for item in merged["observations"] if item["field"] == "title"} == {
            TITLES["crossref"], TITLES["openalex"],
        }
        assert len(context["latest"]["source_results"]) == 2
        assert context["default_screenings"] == []
        assert context["required_screening_ids"] == [merged["version_id"]]
        work, = run["works"]
        assert work["title"] == TITLES["crossref"]
        details = client.get(f"/api/runs/{run_id}/works/{work['id']}").json()
        version, = details["versions"]
        assert version["doi"] == "10.9999/benchmark"
        assert version["screening_status"] == "included"
        assert [item["provider"] for item in version["provenance"]["title"]] == ["crossref", "openalex"]
        cards = {worker["provider"]: worker for worker in run["source_workers"]}
        crossref, = cards["crossref"]["tasks"]
        openalex, = cards["openalex"]["tasks"]
        assert crossref["status"] == openalex["status"] == "complete"
        assert crossref["count"] == openalex["count"] == 1
        assert [item["status"] for item in crossref["screenings"]] == ["included"]
        assert [item["status"] for item in openalex["screenings"]] == ["uncertain"]


def test_unexpected_adapter_payload_does_not_interrupt_parallel_research(tmp_path, monkeypatch):
    def fetch(provider, *_):
        page = _page(provider)
        if provider == "openalex":
            del page.records[0]["source_id"]
        return page

    def decide(context):
        if not context["latest"]:
            return _decision_action(context, _batch("crossref", "openalex"))
        assert [item["status"] for item in context["latest"]["source_results"]] == ["succeeded", "failed"]
        return _decision_action(context, {"type": "finish"})

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "screen_source", _source_assessment)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        run = _wait(client, _start(client, "crossref", "openalex"))

    assert run["status"] == "completed", run["stop_reason"]
    assert [item["status"] for item in run["trace"]] == ["succeeded", "failed"]
    assert "题录响应无法处理" in run["trace"][1]["detail"]
    assert [item["title"] for item in run["works"]] == [TITLES["crossref"]]


@pytest.mark.parametrize("bad_first_wave", [False, True])
def test_invalid_batch_retries_and_only_recovers_valid_children_after_first_wave(tmp_path, monkeypatch, bad_first_wave):
    fetches = []
    model_calls = []

    def fetch(provider, query, *_):
        fetches.append((provider, query))
        page = _page(provider)
        if query == "different retrieval benchmark":
            page.records[0]["source_id"] = "crossref-43"
            page.records[0]["title"] = "Another benchmark dataset"
        return page

    def post(url, **options):
        context = json.loads(options["json"]["messages"][1]["content"])
        assert "_allow_partial_search_batch" not in context
        model_calls.append(context["feedback"])
        rounds = len(context["recent"])
        if rounds == 0 and not bad_first_wave:
            payload = _decision_action(context, _batch("crossref", "openalex")).model_dump(mode="json")
        elif rounds <= 1:
            payload = {"reason": "Consider complementary source results.", "screenings": _screenings(context),
                       "action": {"type": "search_batch", "tasks": [
                           _search("crossref", "different retrieval benchmark"),
                           {"type": "unsupported", "question_ids": ["q1"]},
                       ]}}
        else:
            payload = _decision_action(context, {"type": "finish"}).model_dump(mode="json")
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}],
        })

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "screen_source", _source_assessment)
    monkeypatch.setattr(research_model, "_model_config", lambda: ModelConfig(
        "deepseek", "test-model", "https://model.example/chat/completions", "test-key",
    ))
    monkeypatch.setattr(research_model.httpx, "post", post)
    with TestClient(create_app(tmp_path)) as client:
        response = client.post("/api/research", json={"request": REQUEST,
                                                     "enabled_sources": ["crossref", "openalex"]})
        assert response.status_code == 202
        run = _wait(client, response.json()["id"])

    feedback = "action.search_batch.tasks.1 (union_tag_invalid)"
    if bad_first_wave:
        assert run["status"] == "interrupted"
        assert run["requests_used"] == 0
        assert len(model_calls) == 2 and not model_calls[0] and feedback in model_calls[1]
        assert fetches == []
    else:
        assert run["status"] == "completed", run["stop_reason"]
        assert run["requests_used"] == 3
        assert set(fetches[:2]) == {("crossref", "benchmark crossref"), ("openalex", "benchmark openalex")}
        assert fetches[2:] == [("crossref", "different retrieval benchmark")]
        assert len(model_calls) == 4 and not model_calls[1] and feedback in model_calls[2]
        assert [turn["action"]["type"] for turn in run["decisions"]] == ["search_batch", "search", "finish"]
        assert run["decisions"][1]["dropped_batch_tasks"] == [2]


def test_all_invalid_late_batch_keeps_existing_records_and_finishes_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(research_model, "compile_plan", lambda request, **options: research_model.ResearchPlan(
        goal=REQUEST, scope="Scoped benchmark evidence.", allow_pdf=False,
        questions=[research_model.ResearchQuestion(id="q1", question="What scores were reported?",
                                                   expected_evidence="An empirical score.",
                                                   criteria=["A measured score."])],
    ))
    monkeypatch.setattr(sources, "fetch_page", lambda provider, *_: _page(provider))
    monkeypatch.setattr(research_model, "screen_source", _source_assessment)
    monkeypatch.setattr(research_model, "_model_config", lambda: ModelConfig(
        "deepseek", "test-model", "https://model.example/chat/completions", "test-key",
    ))

    def post(url, **options):
        context = json.loads(options["json"]["messages"][1]["content"])
        assert "_allow_empty_search_batch" not in context
        action = (_batch("crossref", "openalex") if not context["recent"] else
                  {"type": "search_batch", "tasks": [{"type": "skip", "provider": provider}
                   for provider in ("crossref", "openalex")]})
        payload = {"reason": "Evaluate the remaining gap.", "action": action, "screenings": _screenings(context)}
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}],
        })

    monkeypatch.setattr(research_model.httpx, "post", post)
    with TestClient(create_app(tmp_path)) as client:
        run = _wait(client, _start(client, "crossref", "openalex"))

    assert run["status"] == "partial", run["stop_reason"]
    assert "证据缺口" in run["stop_reason"] and "仍未给出可执行" in run["stop_reason"]
    assert run["requests_used"] == 2 and len(run["works"]) == 2
    assert [turn["action"]["type"] for turn in run["decisions"]] == ["search_batch", "replan", "finish"]
    assert all(turn["dropped_batch_tasks"] == [1, 2] for turn in run["decisions"][1:])


def test_cnki_authentication_pause_preserves_sibling_and_resumes_only_cnki(tmp_path, monkeypatch):
    calls = []
    local_contexts = []
    aggregate_contexts = []

    def fetch(provider, *args):
        calls.append(provider)
        if provider == "cnki" and calls.count("cnki") == 1:
            raise sources.SourceError("Institutional sign-in required.", interaction="cnki_login")
        return _page(provider)

    def assess(context):
        candidate, = context["candidates"]
        local_contexts.append(candidate["title"])
        return _source_assessment(context)

    def decide(context):
        if not context["latest"]:
            return _decision_action(context, _batch("cnki", "crossref"))
        aggregate_contexts.append(context)
        return _decision_action(context, {"type": "finish"})

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "screen_source", assess)
    monkeypatch.setattr(research_model, "decide", decide)

    with TestClient(create_app(tmp_path)) as client:
        run_id = _start(client, "cnki", "crossref")
        paused = _wait(client, run_id)
        assert paused["status"] == "interrupted"
        assert paused["cnki_interaction"] == "cnki_login"
        assert paused["requests_used"] == 2
        assert {attempt["provider"]: attempt["status"] for attempt in paused["trace"]} == {
            "cnki": "cnki_login", "crossref": "succeeded",
        }
        work, = paused["works"]
        assert work["title"] == TITLES["crossref"]
        assert not aggregate_contexts
        assert local_contexts == [TITLES["crossref"]]
        assert {item["provider"]: item["status"] for item in paused["source_workers"]} == {
            "cnki": "paused", "crossref": "complete",
        }

    with TestClient(create_app(tmp_path)) as client:
        resumed = client.post(f"/api/runs/{run_id}/resume")
        assert resumed.status_code == 202
        complete = _wait(client, run_id)
        assert complete["status"] == "completed", complete["stop_reason"]
        assert complete["cnki_interaction"] is None
        assert complete["requests_used"] == 2
        assert [item["id"] for item in complete["trace"]] == [item["id"] for item in paused["trace"]]
        assert calls.count("crossref") == 1 and calls.count("cnki") == 2
        assert local_contexts == [TITLES["crossref"], TITLES["cnki"]]
        context, = aggregate_contexts
        assert {item["title"] for item in context["candidates"]} == {TITLES["crossref"], TITLES["cnki"]}


@pytest.mark.parametrize("shared_doi", [None, "10.9999/shared-benchmark"])
def test_source_screening_failures_still_allow_central_review(tmp_path, monkeypatch, shared_doi):
    aggregate_contexts = []

    def assess(context):
        candidate, = context["candidates"]
        if candidate["title"] == TITLES["openalex"]:
            raise research_model.ModelError("Source screening is unavailable.")
        if shared_doi:
            return _source_assessment(context)
        return research_model.SourceAssessment.model_validate({"screenings": [{
            "version_id": "ver_missing", "status": "included", "reason": "No such candidate in this batch.",
        }]})

    def decide(context):
        if not context["latest"]:
            return _decision_action(context, _batch("crossref", "openalex"))
        aggregate_contexts.append(context)
        return _decision_action(context, {"type": "finish"})

    monkeypatch.setattr(sources, "fetch_page", lambda provider, *args: _page(provider, shared_doi))
    monkeypatch.setattr(research_model, "screen_source", assess)
    monkeypatch.setattr(research_model, "decide", decide)

    with TestClient(create_app(tmp_path)) as client:
        run = _wait(client, _start(client, "crossref", "openalex"))
        assert run["status"] == "completed", run["stop_reason"]
        assert run["requests_used"] == 2
        context, = aggregate_contexts
        expected = {TITLES["crossref"]} if shared_doi else {TITLES["crossref"], TITLES["openalex"]}
        assert {item["title"] for item in context["candidates"]} == expected
        assert context["default_screenings"] == []
        assert set(context["required_screening_ids"]) == {item["version_id"] for item in context["candidates"]}
        assert all(work["screening_status"] == "included" for work in run["works"])
        for worker in run["source_workers"]:
            task, = worker["tasks"]
            assert task["status"] == "complete"
            assert task["count"] == 1
            if shared_doi and worker["provider"] == "crossref":
                assert [item["status"] for item in task["screenings"]] == ["included"]
            else:
                assert not task.get("screenings")
                assert task["judgment_detail"]


@pytest.mark.parametrize("override", [False, True])
def test_controller_reuses_source_screenings_without_repeating_large_batch(tmp_path, monkeypatch, override):
    providers = ("crossref", "openalex", "arxiv", "europepmc")
    shared_doi = "10.9999/shared-screening"
    followup_query = "further comparative benchmarks"
    overridden_doi = "10.9999/crossref-1"
    expected_statuses = {}
    calls = []

    def fetch(provider, query, *_):
        calls.append((provider, query))
        page = _page(provider)
        if query == followup_query:
            return sources.Page([], None, page.request_url, b"{}")
        records = [
            {**page.records[0], "source_id": f"{provider}-{index}", "title": f"{TITLES[provider]} {index}",
             "doi": shared_doi if index == 0 and provider in {"crossref", "openalex"}
             else f"10.9999/{provider}-{index}"}
            for index in range(10)
        ]
        return sources.Page(records, None, page.request_url, json.dumps(records).encode())

    def decide(context):
        if not context["recent"]:
            return _decision_action(context, _batch(*providers))
        if len(context["recent"]) == 1:
            assert len(context["candidates"]) == 39
            assert not context["required_screening_ids"]
            defaults = {item["version_id"]: item for item in context["default_screenings"]}
            assert defaults.keys() == {item["version_id"] for item in context["candidates"]}
            assert all(item["status"] == "included" for item in defaults.values())
            shared, = [item for item in defaults.values() if len(item["source_providers"]) > 1]
            assert set(shared["source_providers"]) == {"crossref", "openalex"}
            expected_statuses.update((version_id, item["status"]) for version_id, item in defaults.items())
            overrides = []
            if override:
                item = next(item for item in context["candidates"] if item["title"] == TITLES["crossref"] + " 1")
                overrides.append({"version_id": item["version_id"], "status": "excluded",
                                  "reason": "The cross-source review found an exclusion criterion."})
                expected_statuses[item["version_id"]] = "excluded"
            shared_candidate = next(item for item in context["candidates"] if item["version_id"] == shared["version_id"])
            abstract = next(item for item in shared_candidate["observations"] if item["field"] == "abstract")
            return research_model.Decision.model_validate({
                "reason": "Find complementary studies while retaining confirmed rows.",
                "action": _search("crossref", followup_query), "screenings": overrides,
                "coverage": [{"question_id": "q1", "status": "supported", "gap": "",
                              "reason": "A screened abstract describes the benchmark.",
                              "evidence": [{"observation_id": abstract["id"], "quote": abstract["text"]}]}],
            })
        assert not context["candidates"]
        assert {item["version_id"]: item["status"] for item in context["known_versions"]} == expected_statuses
        return _decision_action(context, {"type": "finish"})

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "screen_source", _source_assessment)
    monkeypatch.setattr(research_model, "decide", decide)

    with TestClient(create_app(tmp_path)) as client:
        run_id = _start(client, *providers)
        run = _wait(client, run_id)
        assert run["status"] == "completed", run["stop_reason"]
        assert run["requests_used"] == len(providers) + 1
        assert len(calls) == run["requests_used"] and calls[-1] == ("crossref", followup_query)
        assert [turn["action"]["type"] for turn in run["decisions"]] == ["search_batch", "search", "finish"]
        question, = run["socm"]["coverage"]["questions"]
        assert question["status"] == "supported"

    with TestClient(create_app(tmp_path)) as client:
        reloaded = client.get(f"/api/runs/{run_id}").json()
        assert len(reloaded["works"]) == 39
        statuses = {work["doi"]: work["screening_status"] for work in reloaded["works"]}
        assert statuses[shared_doi] == "included"
        assert statuses[overridden_doi] == ("excluded" if override else "included")
        assert set(statuses.values()) == set(expected_statuses.values())
        exported = client.get(f"/api/runs/{run_id}/export/jsonl").text.splitlines()
        assert len(exported) == (38 if override else 39)


@pytest.mark.parametrize(("scenario", "budget", "expected_feedback"), [
    ("repeat-source", 3, "同一个来源"),
    ("remaining-budget", 2, "预算"),
    ("mixed", 3, None),
])
def test_legacy_batch_pagination_validates_resolved_provider_and_shared_budget(
    tmp_path, monkeypatch, scenario, budget, expected_feedback,
):
    calls = []
    feedback = []

    def fetch(provider, query, first, last, cursor):
        calls.append((provider, query, cursor))
        page = _page(provider)
        if provider == "crossref" and cursor is None:
            return sources.Page(page.records, "next", page.request_url, page.raw)
        if cursor == "next":
            followup = {**page.records[0], "source_id": "crossref-43", "title": "A follow-up benchmark"}
            return sources.Page([followup], None, page.request_url, json.dumps(followup).encode())
        return page

    def decide(context):
        if not context["latest"]:
            return _decision_action(context, _search("crossref"))
        if len(context["recent"]) == 1:
            page, = context["available_pages"]
            paginate = {"type": "paginate", "attempt_id": page["attempt_id"], "question_ids": ["q1"]}
            if context["feedback"]:
                feedback.append(context["feedback"])
                return _decision_action(context, paginate)
            other = _search("crossref", "different benchmark") if scenario == "repeat-source" else _search("openalex")
            return _decision_action(context, {"type": "search_batch", "tasks": [paginate, other]})
        if context["recent"][-1]["action"]["type"] == "replan":
            feedback.append(context["feedback"])
            page, = context["available_pages"]
            return _decision_action(context, {"type": "paginate", "attempt_id": page["attempt_id"],
                                               "question_ids": ["q1"]})
        return _decision_action(context, {"type": "finish"})

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "screen_source", _source_assessment)
    monkeypatch.setattr(research_model, "decide", decide)

    store = Store(tmp_path)
    run_id = store.create({
        "workflow": "research", "request": REQUEST, "topic": REQUEST, "mode": "live", "interaction_mode": "normal",
        "enabled_sources": ["crossref", "openalex"], "request_budget": budget, "model_budget": 32, "pdf_budget": 4,
        "model": "fixture",
    })
    store.finish(run_id, "interrupted", "Fixture from before per-source budgets.")
    with TestClient(create_app(tmp_path)) as client:
        assert client.post(f"/api/runs/{run_id}/resume").status_code == 202
        run = _wait(client, run_id)
        assert run["status"] == "completed", run["stop_reason"]
        assert "source_request_usage" not in run
        assert run["requests_used"] == len(calls) <= budget
        expected = {("crossref", "benchmark crossref", None), ("crossref", "benchmark crossref", "next")}
        if scenario == "mixed":
            expected.add(("openalex", "benchmark openalex", None))
            assert not feedback
            assert run["decisions"][1]["action"]["type"] == "search_batch"
        else:
            rejection, = feedback
            assert expected_feedback in rejection
            actions = [turn["action"]["type"] for turn in run["decisions"]]
            assert actions == (["search", "replan", "paginate", "finish"] if scenario == "repeat-source"
                               else ["search", "paginate", "finish"])
        assert set(calls) == expected


def test_source_budget_counts_pagination_batches_and_retries_without_spillover(tmp_path, monkeypatch):
    calls = []
    retry = "retry retrieval benchmark"
    overflow = "exhausted retrieval benchmark"
    feedback = []

    def fetch(provider, query, first, last, cursor):
        calls.append((provider, query, cursor))
        if query == retry and calls.count((provider, query, cursor)) == 1:
            raise sources.SourceError("Temporary metadata error.", retryable=True)
        next_cursor = {None: "next", "next": "another"}.get(cursor) if query == "benchmark crossref" else None
        return sources.Page([], next_cursor, f"https://{provider}.example/search", b"{}")

    def decide(context):
        used = Counter(provider for provider, _, _ in calls)
        remaining = {provider: 10 - used[provider] for provider in ("crossref", "openalex")}
        assert context["remaining"]["metadata_by_source"] == remaining
        assert context["remaining"]["metadata"] == sum(remaining.values())
        if not used:
            action = _search("crossref")
        elif used["crossref"] == 1:
            page, = context["available_pages"]
            pagination = {"type": "paginate", "attempt_id": page["attempt_id"], "question_ids": ["q1"]}
            action = {"type": "search_batch", "tasks": [pagination, _search("openalex")]}
        elif used["crossref"] in (2, 3):
            if used["crossref"] == 2:
                assert any(page["provider"] == "crossref" for page in context["available_pages"])
            else:
                attempt, = (item for item in context["tried_queries"] if item["query"] == retry)
                assert attempt["can_retry"]
            action = _search("crossref", retry)
        elif remaining["crossref"]:
            action = _search("crossref", f"retrieve benchmark set {used['crossref']}")
        else:
            assert context["available_providers"] == ["openalex"]
            assert all(page["provider"] != "crossref" for page in context["available_pages"])
            assert context["max_parallel_sources"] == 1
            if used["openalex"] == 2:
                action = {"type": "finish"}
            elif context["feedback"]:
                feedback.append(context["feedback"])
                action = _search("openalex", "additional openalex benchmark")
            else:
                action = {"type": "search_batch", "tasks": [
                    _search("crossref", overflow), _search("openalex", "additional openalex benchmark"),
                ]}
        return _decision_action(context, action)

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        run = _wait(client, _start(client, "crossref", "openalex"))
        assert run["status"] == "partial", run["stop_reason"]
        assert run["decisions"][-1]["action"]["type"] == "finish"
        assert run["request_budget"] == 20 and run["request_budget_per_source"] == 10
        assert run["model_budget"] == 52
        assert run["source_request_usage"] == {
            "crossref": {"used": 10, "budget": 10}, "openalex": {"used": 2, "budget": 10},
        }
        assert run["requests_used"] == len(calls) == 12
        assert ("crossref", "benchmark crossref", "next") in calls
        assert all(query != overflow for _, query, _ in calls)
        assert calls.count(("crossref", retry, None)) == 2
        assert calls.count(("openalex", "additional openalex benchmark", None)) == 1
        rejection, = feedback
        assert "crossref" in rejection.lower() and ("预算" in rejection or "额度" in rejection)


def test_store_enforces_source_budget_when_reserving_pending_actions(tmp_path):
    store = Store(tmp_path)
    run_id = store.create({"workflow": "research", "model": "fixture"})
    crossref = {**_search("crossref"), "cursor": None, "start_year": None, "end_year": None, "reason": "fixture"}
    openalex = {**crossref, **_search("openalex")}
    assert store.reserve(run_id, crossref, 2, source_budget=1) is not None
    assert store.reserve(run_id, crossref, 2, source_budget=1) is None

    batch = {"action": {"type": "search_batch", "tasks": [crossref, openalex]}}
    round_id = store.save_round(run_id, batch, "searching")
    assert store.reserve_source(run_id, round_id, 0, 2, "fixture", source_budget=1) is None
    assert store.reserve_source(run_id, round_id, 1, 2, "fixture", source_budget=1) is not None
    assert [row["provider"] for row in store.inspect(run_id)[1]] == ["crossref", "openalex"]


def test_same_source_batch_replans_without_fetch_and_preserves_screenings(tmp_path, monkeypatch):
    calls = []
    blocked_queries = ["different benchmark datasets", "different comparative benchmark results"]
    proposed = {"type": "search_batch", "tasks": [_search("crossref", query) for query in blocked_queries]}

    def fetch(provider, query, *_):
        calls.append((provider, query))
        return _page(provider)

    def decide(context):
        recent = context["recent"]
        if not recent:
            assert context["first_wave_sources"] == ["crossref", "openalex", "arxiv", "dblp"]
            return _decision_action(context, _batch(*context["first_wave_sources"]))
        if len(recent) == 1:
            assert not context["first_wave_sources"]
            assert len(context["default_screenings"]) == 4
            crossref = next(item for item in context["candidates"] if item["title"] == TITLES["crossref"])
            return research_model.Decision(
                reason="Assess the initial records and broaden the benchmark search.", action=proposed,
                screenings=[research_model.Screening(version_id=crossref["version_id"], status="excluded",
                                                      reason="This candidate does not match the inclusion criteria.")],
            )
        if len(recent) == 2:
            assert recent[-1]["action"]["type"] == "replan"
            assert "每轮为同一个来源最多提交一个动作" in context["feedback"]
            assert "crossref" in context["feedback"].lower()
            assert {item["title"]: item["status"] for item in context["known_versions"]} == {
                TITLES["crossref"]: "excluded", TITLES["openalex"]: "included",
                TITLES["arxiv"]: "included", TITLES["dblp"]: "included",
            }
            assert len(calls) == 4
            return _decision_action(context, {"type": "search_batch", "tasks": [
                _search("arxiv", "additional arxiv results"), _search("dblp", "additional dblp results"),
            ]})
        return research_model.Decision(reason="End after checking the two alternative sources.",
                                       action={"type": "finish"})

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "screen_source", _source_assessment)
    monkeypatch.setattr(research_model, "decide", decide)

    with TestClient(create_app(tmp_path)) as client:
        providers = ["crossref", "openalex", "arxiv", "dblp"]
        response = client.post("/api/research", json={"request": REQUEST, "enabled_sources": providers})
        assert response.status_code == 202
        run = _wait(client, response.json()["id"])
        assert run["status"] == "partial", run["stop_reason"]
        assert [turn["action"]["type"] for turn in run["decisions"]] == [
            "search_batch", "replan", "search_batch", "finish",
        ]
        blocked = run["decisions"][1]["result"]
        assert blocked["status"] == "unavailable"
        assert blocked["proposed_action"]["type"] == "search_batch"
        assert [(task["provider"], task["query"]) for task in blocked["proposed_action"]["tasks"]] == [
            ("crossref", query) for query in blocked_queries
        ]
        assert run["requests_used"] == len(run["trace"]) == len(calls) == 6
        assert set(calls[:4]) == {(provider, f"benchmark {provider}") for provider in providers}
        assert set(calls[4:]) == {("arxiv", "additional arxiv results"), ("dblp", "additional dblp results")}
        assert next(item for item in run["works"] if item["title"] == TITLES["crossref"])["screening_status"] == "excluded"


@pytest.mark.parametrize("extra", [(), ("arxiv",)])
def test_composer_sources_all_search_and_screen_together_then_follow_up(tmp_path, monkeypatch, extra):
    selected = (*extra, "crossref", "openalex", "europepmc", "cnki", "dblp")
    followup_query = "benchmark comparative evaluation"
    fetch_overlap = Barrier(len(selected), timeout=3)
    screen_overlap = Barrier(len(selected), timeout=3)
    fetches = []
    assessments = []
    initial_feedback = []
    planner_sources = []
    compile_plan = research_model.compile_plan

    def plan(request, **options):
        planner_sources.append(options["enabled_sources"])
        return compile_plan(request, **options)

    def fetch(provider, query, *_):
        fetches.append((provider, query))
        if query == followup_query:
            page = _page(provider)
            record = {**page.records[0], "source_id": "crossref-43", "title": "Comparative retrieval benchmark"}
            return sources.Page([record], None, page.request_url, json.dumps(record).encode())
        fetch_overlap.wait()
        return _page(provider)

    def assess(context):
        assessments.append(context["provider"])
        screen_overlap.wait()
        return _source_assessment(context)

    def decide(context):
        if not context["recent"]:
            initial_feedback.append(context["feedback"])
            assert context["first_wave_sources"] == list(selected)
            assert context["max_parallel_sources"] == len(selected)
            return _decision_action(context, _batch(*(selected if context["feedback"] else selected[:-1])))
        assert context["first_wave_sources"] == []
        if len(context["recent"]) == 1:
            assert set(context["available_providers"]) == set(selected)
            assert {item["provider"] for item in context["latest"]["source_results"]} == set(selected)
            return _decision_action(context, _search("crossref", followup_query))
        return _decision_action(context, {"type": "finish"})

    monkeypatch.setattr(research_model, "compile_plan", plan)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(research_model, "screen_source", assess)
    monkeypatch.setattr(sources, "fetch_page", fetch)

    with TestClient(create_app(tmp_path)) as client:
        defaults = client.get("/api/config").json()
        defaults = client.put("/api/config", json={**defaults["settings"], "revision": defaults["revision"],
                                                   "enabled_sources": ["arxiv"]}).json()
        response = client.post("/api/research", json={"request": REQUEST, "enabled_sources": list(selected)})
        assert response.status_code == 202
        run = _wait(client, response.json()["id"])
        assert run["status"] == "completed", run["stop_reason"]
        assert run["enabled_sources"] == list(selected)
        assert run["request_budget"] == 10 * len(selected)
        assert run["model_budget"] == 12 + 2 * run["request_budget"]
        assert planner_sources == [selected]
        assert client.get("/api/config").json() == defaults
        assert len(initial_feedback) == 2 and not initial_feedback[0] and "dblp" in initial_feedback[1]
        assert set(assessments) == set(selected) and len(assessments) == len(selected)
        assert set(fetches[:-1]) == {(provider, f"benchmark {provider}") for provider in selected}
        assert fetches[-1] == ("crossref", followup_query)
        assert run["requests_used"] == len(selected) + 1
        assert [turn["action"]["type"] for turn in run["decisions"]] == ["search_batch", "search", "finish"]
        assert [worker["provider"] for worker in run["source_workers"]] == list(selected)
        for worker in run["source_workers"]:
            first_task = worker["tasks"][0]
            assert first_task["status"] == "complete" and len(first_task["screenings"]) == 1


def test_composer_source_selection_survives_plan_confirmation(tmp_path, monkeypatch):
    fetches = []

    def fetch(provider, *_):
        fetches.append(provider)
        return _page(provider)

    def decide(context):
        assert context["available_providers"] == ["crossref"]
        action = {"type": "finish"} if context["recent"] else _search("crossref")
        return _decision_action(context, action)

    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", fetch)

    with TestClient(create_app(tmp_path)) as client:
        response = client.post("/api/research", json={"request": REQUEST, "mode": "plan",
                                                     "enabled_sources": ["crossref"]})
        assert response.status_code == 202
        run_id = response.json()["id"]
        plan = _wait(client, run_id)
        assert plan["status"] == "awaiting_plan"
        assert plan["request_budget"] == 10 and plan["model_budget"] == 32
        assert plan["source_request_usage"] == {"crossref": {"used": 0, "budget": 10}}
        assert fetches == []

        defaults = client.get("/api/config").json()
        client.put("/api/config", json={**defaults["settings"], "revision": defaults["revision"],
                                        "enabled_sources": ["openalex"]}).raise_for_status()
        confirmed = client.post(f"/api/research/{run_id}/start", json={"revision": plan["plan_revision"]})
        assert confirmed.status_code == 202
        run = _wait(client, run_id)
        assert run["status"] == "completed", run["stop_reason"]
        assert run["enabled_sources"] == ["crossref"]
        assert run["request_budget"] == plan["request_budget"] and run["model_budget"] == plan["model_budget"]
        assert run["source_request_usage"] == {"crossref": {"used": 1, "budget": 10}}
        assert fetches == ["crossref"]
        worker, = run["source_workers"]
        assert worker["provider"] == "crossref"


@pytest.mark.parametrize("invalid", [[], ["crossref", "crossref"], ["unknown"]])
def test_composer_rejects_invalid_source_selection(tmp_path, invalid):
    with TestClient(create_app(tmp_path)) as client:
        assert client.post("/api/research", json={"request": REQUEST, "enabled_sources": invalid}).status_code == 422
        assert client.get("/api/runs").json()["runs"] == []
