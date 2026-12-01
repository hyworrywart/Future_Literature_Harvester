import hashlib
import json
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from harvester import bibliographic, research, research_demo, research_model, sources
from harvester.app import create_app
from harvester.research_state import ResearchState
from harvester.store import Store


pytestmark = pytest.mark.usefixtures("offline_bibliographic_sources")


def wait_for_run(client, run_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        response.raise_for_status()
        result = response.json()
        if result["status"] not in {"queued", "running"}:
            return result
        sleep(0.01)
    pytest.fail("Research did not reach a terminal or review state")


def start(client, mode="normal"):
    response = client.post("/api/research", json={"request": research_demo.DEMO_REQUEST, "mode": mode})
    assert response.status_code == 202
    return wait_for_run(client, response.json()["id"])


def decision(action, *, screenings=(), coverage=()):
    return research_model.Decision.model_validate({
        "reason": "Test decision based on journal observations.",
        "action": action, "screenings": list(screenings), "coverage": list(coverage),
    })


def search(provider="arxiv", query=research_demo.METHOD_QUERY):
    return {"type": "search", "provider": provider, "query": query, "question_ids": ["q1"]}


def screen(context):
    return [{"version_id": item["version_id"], "status": "included", "reason": "Relevant study."}
            for item in context["candidates"]]


@pytest.fixture
def mock_planner(monkeypatch):
    monkeypatch.setattr(research_model, "compile_plan",
                        lambda request, **options: research_demo.compile_plan(request))


def run_fixture(store):
    run_id = store.create({
        "workflow": "research", "request": research_demo.DEMO_REQUEST, "topic": research_demo.DEMO_REQUEST,
        "interaction_mode": "normal", "mode": "demo", "model": "fixture",
        "request_budget": 2, "model_budget": research_demo.DEMO_MODEL_BUDGET, "pdf_budget": 1,
    })
    research.run_research(store, run_id)
    return run_id


def test_historical_research_exposes_pdf_quote_versions_and_exports(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Offline run invoked a live provider.")

    monkeypatch.setattr(research_model, "compile_plan", unexpected)
    monkeypatch.setattr(sources, "fetch_page", unexpected)
    with TestClient(create_app(tmp_path)) as client:
        assert client.post("/api/research/demo").status_code == 404
        run_id = run_fixture(client.app.state.store)
        base = f"/api/runs/{run_id}"
        result = wait_for_run(client, run_id)
        assert result["status"] == "completed"
        assert result["requests_used"] == 2
        assert [turn["action"]["type"] for turn in result["decisions"]] == ["search", "search", "read_pdf", "finish"]
        method, comparison = result["socm"]["coverage"]["questions"]
        assert method["evidence"][0]["field"] == "abstract"
        assert method["status"] == comparison["status"] == "supported"
        quote, = comparison["evidence"]
        assert quote["field"] == "pdf" and quote["page"] == 2
        assert "0.72" in quote["quote"] and "0.61" in quote["quote"]
        assert quote["pdf_url"].endswith("#page=2")
        pdf = client.get(quote["pdf_url"].partition("#")[0])
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
        assert pdf.headers["content-disposition"].startswith("inline;")
        assert hashlib.sha256(pdf.content).hexdigest() == quote["sha256"]

        work, = result["works"]
        versions = client.get(f"{base}/works/{work['id']}").json()["versions"]
        assert [item["kind"] for item in versions] == ["published", "preprint"]
        assert all(item["screening_status"] == "included" for item in versions)
        assert [page for version in versions for page in version["fulltext_pages"]] == [{"page": 2, "url": quote["pdf_url"]}]
        bib = client.get(f"{base}/export/bibtex").text
        assert bib.count("\n@") == 1 and versions[0]["doi"] in bib
        exported = json.loads(client.get(f"{base}/export/jsonl").text)
        assert {item["provenance"]["abstract"][0]["provider"] for item in exported["versions"]} == {
            "arxiv", "crossref",
        }


def test_same_budget_comparison_changes_query_and_evidence():
    fixed, adaptive = research_demo.compare()
    assert fixed["request_budget"] == adaptive["request_budget"] == 2
    assert fixed["requests_used"] == adaptive["requests_used"] == 2
    assert fixed["trace"][0]["query"] == adaptive["trace"][0]["query"]
    assert fixed["trace"][1]["query"] == fixed["trace"][0]["query"]
    assert adaptive["trace"][1]["query"] == research_demo.EVALUATION_QUERY
    assert fixed["pdf_budget"] == adaptive["pdf_budget"]
    assert fixed["pdfs_read"] == 0 and adaptive["pdfs_read"] == 1
    assert fixed["status"] == "partial" and adaptive["status"] == "completed"
    assert adaptive["socm"]["evidence"]["works"] == 1
    assert adaptive["socm"]["evidence"]["versions"] == 2


def test_config_persists_and_pins_source_options_to_each_session(tmp_path, monkeypatch):
    compiled = []

    def compile_plan(request, **options):
        compiled.append(options)
        return research_demo.compile_plan(request)

    monkeypatch.setattr(research_model, "compile_plan", compile_plan)
    monkeypatch.setattr(research_model, "decide", lambda context: decision(search("crossref")))

    with TestClient(create_app(tmp_path)) as client:
        initial = client.get("/api/config").json()
        assert initial["revision"] == 0
        assert {item["id"] for item in initial["sources"]} == {
            "arxiv", "crossref", "openalex", "dblp", "europepmc", "cnki",
        }
        update = {"revision": 0, "enabled_sources": ["openalex"], "deepseek_model": "deepseek-pro",
                  "contact_email": "research@example.org"}
        assert client.put("/api/config", json={**update, "enabled_sources": []}).status_code == 422
        saved = client.put("/api/config", json=update)
        assert saved.status_code == 200 and saved.json()["revision"] == 1
        assert client.put("/api/config", json=update).status_code == 409

        draft = start(client, "plan")
        assert draft["enabled_sources"] == ["openalex"]
        assert compiled == [{"feedback": "", "enabled_sources": ("openalex",), "model": "deepseek-pro"}]
        base = f"/api/research/{draft['id']}"
        assert client.put("/api/config", json={**update, "revision": 1,
                                              "enabled_sources": ["crossref"]}).status_code == 200
        edit = {"revision": draft["plan_revision"], "plan": {**draft["planning"],
                                                               "required_sources": ["crossref"]}}
        assert client.put(base + "/plan", json=edit).status_code == 422
        assert client.post(base + "/start", json={"revision": draft["plan_revision"]}).status_code == 202
        run = wait_for_run(client, draft["id"])
        assert run["status"] == "interrupted" and "未启用" in run["stop_reason"]
        assert run["requests_used"] == 0

    with TestClient(create_app(tmp_path)) as client:
        saved = client.get("/api/config").json()
        assert saved["revision"] == 2
        assert saved["settings"] == {
            "enabled_sources": ["crossref"], "deepseek_model": "deepseek-pro",
            "contact_email": "research@example.org",
        }


def test_swapping_first_evidence_changes_the_fixed_models_next_action(tmp_path, monkeypatch):
    fetch = research_demo.fetch_page

    def replace_first_response(provider, query, first, last, cursor):
        page = fetch(provider, query, first, last, cursor)
        if provider != "arxiv" or query != research_demo.METHOD_QUERY:
            return page
        record, = page.records
        record = {**record, "abstract": research_demo._METRIC}
        return sources.Page([record], page.next_cursor, page.request_url, json.dumps(record).encode())

    with TestClient(create_app(tmp_path)) as client:
        baseline_id = run_fixture(client.app.state.store)
        baseline = wait_for_run(client, baseline_id)
        monkeypatch.setattr(research_demo, "fetch_page", replace_first_response)
        modified_id = run_fixture(client.app.state.store)
        modified = wait_for_run(client, modified_id)
        assert baseline["planning"] == modified["planning"]
        assert baseline["decisions"][0]["action"] == modified["decisions"][0]["action"]
        assert baseline["trace"][1]["query"] == research_demo.EVALUATION_QUERY
        assert modified["trace"][1]["query"] == research_demo.METHOD_FOLLOWUP_QUERY
        assert [row["status"] for row in modified["decisions"][1]["coverage"]] == ["insufficient", "supported"]
        assert "切分边界" in modified["decisions"][1]["reason"]


@pytest.mark.parametrize(
    ("outcome", "provider", "query", "status"),
    [
        ("method", "crossref", research_demo.EVALUATION_QUERY, "succeeded"),
        ("empty", "arxiv", "alternate method", "succeeded"),
        ("limited", "crossref", "alternate source", "rate_limited"),
    ],
)
def test_same_plan_next_action_depends_on_first_response(
    tmp_path, monkeypatch, mock_planner, outcome, provider, query, status,
):
    calls = []

    def fetch(name, expression, first, last, cursor):
        calls.append((name, expression))
        if len(calls) == 1:
            if outcome == "limited":
                raise sources.SourceError("429 Retry-After 60", retryable=True, retry_after=60)
            if outcome == "method":
                return research_demo.fetch_page(name, expression, first, last, cursor)
        return sources.Page([], None, f"fixture://{name}/empty", b"{}")

    def decide(context):
        assert context["plan"]["goal"] == research_demo.compile_plan("").goal
        if not context["latest"]:
            return decision(search())
        if len(context["recent"]) == 2:
            return decision({"type": "finish"}, screenings=screen(context))
        if context["latest"]["status"] == "rate_limited":
            assert context["available_providers"] == ["crossref", "openalex", "europepmc"]
            action = search("crossref", "alternate source")
        elif any("embedding-based semantic boundaries" in item["text"]
                 for candidate in context["candidates"] for item in candidate["observations"]):
            action = search("crossref", research_demo.EVALUATION_QUERY)
        else:
            action = search("arxiv", "alternate method")
        return decision(action, screenings=screen(context))

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        result = start(client)
        assert result["status"] == "partial"
        assert result["trace"][0]["status"] == status
        assert calls == [("arxiv", research_demo.METHOD_QUERY), (provider, query)]


def test_plan_review_edit_and_confirmation_precede_source_access(tmp_path, monkeypatch, mock_planner):
    activity = []

    def decide(context):
        activity.append(("decision", context["plan"]["questions"][0]["question"]))
        return decision({"type": "finish"} if context["latest"] else search())

    def fetch(*args):
        activity.append(("source", args[0]))
        return sources.Page([], None, "fixture://arxiv/empty", b"{}")

    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    with TestClient(create_app(tmp_path)) as client:
        review = start(client, "plan")
        assert review["status"] == "awaiting_plan" and review["plan_revision"] == 1
        assert review["requests_used"] == 0 and not activity
        base = f"/api/research/{review['id']}"
        edited = review["planning"]
        edited["questions"][0]["question"] = "Reviewed scope question"
        response = client.put(f"{base}/plan", json={"revision": 1, "plan": edited})
        assert response.status_code == 200 and response.json()["plan_revision"] == 2
        assert client.put(f"{base}/plan", json={"revision": 1, "plan": edited}).status_code == 409
        assert client.post(f"{base}/start", json={"revision": 1}).status_code == 409
        assert not activity
        assert client.post(f"{base}/start", json={"revision": 2}).status_code == 202
        result = wait_for_run(client, review["id"])
        assert result["status"] == "partial"
        assert result["plan_revision"] == 2 and result["requests_used"] == 1
        assert activity[:2] == [("decision", "Reviewed scope question"), ("source", "arxiv")]
        assert client.put(f"{base}/plan", json={"revision": 2, "plan": edited}).status_code == 409

        normal = start(client)
        assert normal["status"] == "partial"
        assert normal["plan_revision"] == 1 and normal["requests_used"] == 1
        assert normal["planning"]["questions"][0]["question"] != "Reviewed scope question"


def test_research_checks_required_sources_before_finishing(tmp_path, monkeypatch):
    def compile_plan(request, **options):
        plan = research_demo.compile_plan(request)
        plan.required_sources = ["arxiv", "crossref"]
        plan.allow_pdf = False
        return plan

    def decide(context):
        if not context["latest"]:
            return decision(search())
        if context["feedback"]:
            assert "crossref" in context["feedback"]
            assert context["unchecked_required_sources"] == ["crossref"]
            return decision(search("crossref"), screenings=screen(context))
        return decision({"type": "finish"}, screenings=screen(context))

    monkeypatch.setattr(research_model, "compile_plan", compile_plan)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", research_demo.fetch_page)
    with TestClient(create_app(tmp_path)) as client:
        run = start(client)
        assert run["status"] == "partial"
        assert [row["provider"] for row in run["trace"]] == ["arxiv", "crossref"]
        assert run["socm"]["frontier"]["model_used"] == 5


def test_live_research_commits_bibliographic_receipt_before_next_search(tmp_path, monkeypatch):
    first_query, followup_query = "retrieval benchmark design", "retrieval benchmark evaluations"
    doi = "10.9999/retrieval-benchmark"
    record = {
        "provider": "crossref", "source_id": doi, "doi": doi, "url": f"https://doi.org/{doi}",
        "title": "Benchmark design for document retrieval", "authors": ["Jane Lee"],
        "year": 2025, "publication_dates": {"issue": "2025-09"}, "kind": "published",
    }
    events = []
    store = Store(tmp_path)
    run_id = store.create({
        "workflow": "research", "mode": "live", "interaction_mode": "normal",
        "request": "Find studies of document retrieval benchmarks.", "topic": first_query,
        "model": "fixture", "enabled_sources": ["crossref"], "verify_bibliography": True,
        "request_budget": 2, "model_budget": 8, "pdf_budget": 0, "publisher_budget": 0,
    })

    def compile_plan(*args, **kwargs):
        return research_model.ResearchPlan(
            goal="Find document retrieval benchmarks.", scope="Peer-reviewed studies.", allow_pdf=False,
            questions=[research_model.ResearchQuestion(question="What benchmarks are used?",
                                                       expected_evidence="A description of a benchmark.")],
        )

    def decide(context):
        if not events:
            return decision(search("crossref", first_query))
        if events == ["first search"]:
            return decision(search("crossref", followup_query), screenings=screen(context))
        return decision({"type": "finish"})

    def fetch(provider, query, first, last, cursor):
        assert provider == "crossref"
        if query == first_query:
            events.append("first search")
            return sources.Page([record], None, "https://index.example/search", b"{}")
        assert query == followup_query
        receipt, = store.bibliographic_verifications(run_id).values()
        assert receipt["status"] == "verified"
        assert receipt["fields"]["doi"] == doi
        assert receipt["requests_used"] == 1
        events.append("followup search")
        return sources.Page([], None, "https://index.example/search", b"{}")

    def lookup(identifier, **kwargs):
        assert identifier == doi
        events.append("bibliographic lookup")
        return sources.Page([record], None, "https://registry.example/record", b"{}")

    monkeypatch.setattr(research_model, "compile_plan", compile_plan)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(bibliographic, "lookup_doi", lookup)
    research.run_research(store, run_id)

    assert events == ["first search", "bibliographic lookup", "followup search"]
    assert store.inspect(run_id)[0]["status"] == "partial"


def test_duplicate_decision_consumes_no_metadata(tmp_path, monkeypatch, mock_planner):
    feedback = []

    def decide(context):
        if not context["latest"]:
            return decision(search())
        if context["feedback"]:
            feedback.append(context["feedback"])
            assert context["candidates"] == []
            assert context["known_versions"][0]["status"] == "included"
            assert context["coverage"][0]["status"] == "supported"
            return decision({"type": "finish"})
        candidate, = context["candidates"]
        abstract = next(item for item in candidate["observations"] if item["field"] == "abstract")
        proof = {"question_id": "q1", "status": "supported", "reason": "Method described.",
                 "gap": "", "evidence": [{"observation_id": abstract["id"], "quote": abstract["text"]}]}
        return decision(search(query="  RETRIEVAL  AUGMENTED GENERATION DOCUMENT CHUNKING  METHODS  "),
                        screenings=screen(context), coverage=[proof])

    def verify(context):
        question, = context["questions"]
        return research_model.CoverageVerification(coverage=[research_model.CoverageVerdict(
            question_id=question["question_id"], status="supported", gap="",
            reason="Abstract describes the chunking rule.",
            reference_ids=[question["references"][0]["id"]],
        )])

    monkeypatch.setattr(sources, "fetch_page", research_demo.fetch_page)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(research_model, "verify_coverage", verify)
    with TestClient(create_app(tmp_path)) as client:
        result = start(client)
        assert result["status"] == "partial"
        error, = feedback
        assert "已执行" in error
        assert result["requests_used"] == 1
        assert result["socm"]["frontier"]["model_used"] == 5
        actions = [turn["action"]["type"] for turn in result["decisions"]]
        assert actions == ["search", "replan", "finish"]
        blocked = result["decisions"][1]["result"]
        assert blocked["status"] == "unavailable"
        assert blocked["proposed_action"]["type"] == "search"
        assert blocked["blocked_queries"][0]["attempt_id"] == result["trace"][0]["id"]
        assert result["socm"]["coverage"]["questions"][0]["status"] == "supported"


def test_duplicate_batch_preserves_assessments_and_leaves_pagination_available(tmp_path, monkeypatch, mock_planner):
    requests = []
    actions = []

    def fetch(provider, query, first, last, cursor):
        requests.append((provider, query, cursor))
        page = research_demo.fetch_page(provider, query, first, last, cursor)
        return sources.Page(page.records, "10" if cursor is None else None, page.request_url, page.raw)

    def decide(context):
        if not actions:
            action = search()
        elif len(actions) == 1:
            action = {"type": "search_batch", "tasks": [search("crossref"), search()]}
            actions.append(action["type"])
            return decision(action, screenings=screen(context), coverage=[{
                "question_id": "q1", "status": "insufficient", "reason": "Need more detail on boundary selection.",
                "gap": "Look for a passage that quantifies boundary selection.",
            }])
        elif len(actions) == 2:
            assert "已执行" in context["feedback"]
            tried, = context["tried_queries"]
            assert tried == {"provider": "arxiv", "query": research_demo.METHOD_QUERY,
                             "start_year": 2023, "end_year": 2025, "status": "succeeded", "can_retry": False}
            assert context["known_versions"][0]["status"] == "included"
            assert context["coverage"][0]["gap"] == "Look for a passage that quantifies boundary selection."
            next_page, = context["available_pages"]
            action = {"type": "paginate", "attempt_id": next_page["attempt_id"], "question_ids": ["q1"]}
        else:
            action = {"type": "finish"}
        actions.append(action["type"])
        return decision(action, screenings=screen(context))

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        result = start(client)
        assert result["status"] == "partial"
        assert [turn["action"]["type"] for turn in result["decisions"]] == [
            "search", "replan", "paginate", "finish",
        ]
        blocked = result["decisions"][1]["result"]
        assert blocked["status"] == "unavailable"
        assert [task["provider"] for task in blocked["proposed_action"]["tasks"]] == ["crossref", "arxiv"]
        assert [task["provider"] for task in blocked["blocked_queries"]] == ["arxiv"]
        workers = {row["provider"]: row for row in result["source_workers"]}
        assert workers["crossref"]["tasks"] == []
        assert len(workers["arxiv"]["tasks"]) == 2
        assert result["requests_used"] == 2
        assert result["socm"]["frontier"]["model_used"] == 5
        assert requests == [("arxiv", research_demo.METHOD_QUERY, None), ("arxiv", research_demo.METHOD_QUERY, "10")]


def test_repeated_duplicate_at_metadata_limit_preserves_assessments_until_model_limit(
    tmp_path, monkeypatch, mock_planner,
):
    store = Store(tmp_path)
    run_id = store.create({
        "workflow": "research", "request": research_demo.DEMO_REQUEST, "topic": research_demo.DEMO_REQUEST,
        "interaction_mode": "normal", "mode": "live", "model": "fixture",
        "request_budget": 1, "model_budget": 4, "pdf_budget": 0,
    })
    fetches = []

    def fetch(*args):
        fetches.append(args)
        return research_demo.fetch_page(*args)

    def decide(context):
        if context["latest"]:
            assert context["remaining"]["metadata"] == 0
        return decision(search(), screenings=screen(context))

    monkeypatch.setattr(sources, "fetch_page", fetch)
    research.run_research(store, run_id, decider=decide)
    state = ResearchState(*store.inspect_research(run_id))
    assert state.run["status"] == "partial"
    assert "模型调用预算已用完" in state.run["stop_reason"]
    assert "该检索已执行" in state.run["stop_reason"]
    assert len(fetches) == len(state.attempts) == 1
    assert state.runtime["model_used"] == 4
    assert [row["action"]["type"] for row in state.rounds] == ["search", "replan", "replan"]
    assert [row["result"]["status"] for row in state.rounds] == ["succeeded", "unavailable", "unavailable"]
    assert len({row["id"] for row in state.rounds}) == 3
    accepted, = state.screenings().values()
    assert accepted["status"] == "included"


def test_repeated_pdf_index_and_pages_replan_without_io(tmp_path, monkeypatch, mock_planner):
    inspections = []

    def inspect(store, run_id, version, *, mode, pages, **options):
        inspections.append((version["id"], pages))
        if pages is None:
            return {"status": "indexed", "page_count": 2,
                    "pages": [{"page": 1, "preview": "Methods"}, {"page": 2, "preview": "Results"}]}
        return {"status": "read", "page_count": 2, "pages": [
            {"page": page, "text": f"A relevant observation on page {page}."} for page in pages
        ], "source_url": "https://example.invalid/chunking.pdf", "sha256": "fixture-sha256",
            "version": "v1", "license": "cc-by"}

    def decide(context):
        rounds = len(context["recent"])
        if rounds == 0:
            return decision(search())
        version, = context["known_versions"]
        version_id = version["version_id"]
        if rounds >= 2:
            progress, = context["pdf_progress"]
            assert progress["version_id"] == version_id and progress["page_count"] == 2
            read_pages = {2: [], 3: [], 4: [1], 5: [1], 6: [1, 2]}
            assert progress["read_pages"] == read_pages[rounds]
        if rounds in {3, 5}:
            assert context["feedback"]
            blocked = context["latest"]["blocked_pdf"]
            assert blocked["version_id"] == version_id
            assert blocked["pages"] == (None if rounds == 3 else [1])
            assert version["status"] == "uncertain"
        if rounds == 6:
            return decision({"type": "finish"})
        screenings = screen(context) if rounds != 2 else [
            {"version_id": version_id, "status": "uncertain", "reason": "Need to read the results section."},
        ]
        return decision({"type": "read_pdf", "version_id": version_id, "question_ids": ["q1"],
                         "pages": {1: None, 2: None, 3: [1], 4: [1], 5: [2]}[rounds]}, screenings=screenings)

    monkeypatch.setattr(sources, "fetch_page", research_demo.fetch_page)
    monkeypatch.setattr(research.research_pdf, "inspect_pdf", inspect)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        result = start(client)
        assert result["status"] == "partial", result["stop_reason"]
        assert result["requests_used"] == 1
        assert [turn["action"]["type"] for turn in result["decisions"]] == [
            "search", "read_pdf", "replan", "read_pdf", "replan", "read_pdf", "finish",
        ]
        version_id, = {seen_version for seen_version, _ in inspections}
        assert inspections == [(version_id, None), (version_id, [1]), (version_id, [2])]
        assert result["decisions"][2]["result"]["blocked_pdf"] == {"version_id": version_id, "pages": None}
        assert result["decisions"][4]["result"]["blocked_pdf"] == {"version_id": version_id, "pages": [1]}
        assert result["works"][0]["screening_status"] == "uncertain"


def test_model_error_resume_reuses_plan_and_observations(tmp_path, monkeypatch, mock_planner):
    failed = False
    candidate_ids = []
    requests = []

    def fetch(*args):
        requests.append(args)
        return research_demo.fetch_page(*args)

    def decide(context):
        nonlocal failed
        if not context["latest"]:
            return decision(search())
        candidate_ids.append(context["latest"]["candidates"])
        if not failed:
            failed = True
            raise research_model.ModelError("Synthetic model failure", retryable=False)
        return research_model.Decision.model_validate({
            "action": {"type": "finish", "reason": "现有题录已完成筛查，暂缺直接证据。"},
            "screenings": screen(context),
        })

    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        interrupted = start(client)
        assert interrupted["status"] == "interrupted"
        assert "Synthetic model failure" in interrupted["stop_reason"]
        assert interrupted["requests_used"] == 1
        assert client.post(f"/api/runs/{interrupted['id']}/resume").status_code == 202
        result = wait_for_run(client, interrupted["id"])
        assert result["status"] == "partial"
        assert result["plan_revision"] == interrupted["plan_revision"] == 1
        assert result["planning"] == interrupted["planning"]
        assert len(requests) == 1 and candidate_ids[0] == candidate_ids[1]


def test_service_recovery_executes_pending_decision_without_replanning(tmp_path, monkeypatch):
    initial = Store(tmp_path)
    run_id = initial.create({
        "workflow": "research", "request": research_demo.DEMO_REQUEST, "topic": research_demo.DEMO_REQUEST,
        "interaction_mode": "normal", "mode": "demo", "model": "fixture",
        "request_budget": 2, "model_budget": research_demo.DEMO_MODEL_BUDGET, "pdf_budget": 1,
    })
    execute = research._execute

    def stop_before_execution(store, state, turn, fixture, stopping):
        if turn["number"] == 2:
            raise SystemExit("Synthetic shutdown after committing the next action")
        execute(store, state, turn, fixture, stopping)

    monkeypatch.setattr(research, "_execute", stop_before_execution)
    with pytest.raises(SystemExit):
        research.run_research(initial, run_id)
    checkpoint = ResearchState(*initial.inspect_research(run_id))
    assert len(checkpoint.attempts) == 1
    assert checkpoint.pending["number"] == 2

    monkeypatch.setattr(research, "_execute", execute)

    def unexpected_compile(request):
        pytest.fail("Recovery recreated the plan")

    monkeypatch.setattr(research_demo, "compile_plan", unexpected_compile)
    with TestClient(create_app(tmp_path)) as client:
        waiting = client.get(f"/api/runs/{run_id}").json()
        assert waiting["status"] == "interrupted"
        assert client.post(f"/api/runs/{run_id}/resume").status_code == 202
        result = wait_for_run(client, run_id)
        assert result["status"] == "completed"
        assert result["requests_used"] == 2
        assert result["decisions"][1]["id"] == checkpoint.pending["id"]
        assert result["decisions"][1]["action"] == checkpoint.pending["action"]
        assert result["trace"][0]["id"] == checkpoint.attempts[0]["id"]
