import hashlib
import io
import json
from threading import Barrier
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject

from harvester import demo, pdfs, research, research_demo, research_model, sources
from harvester.app import create_app
from harvester.research_state import ResearchState
from harvester.store import Store


pytestmark = pytest.mark.usefixtures("offline_bibliographic_sources")

REQUEST = "Find comparative benchmarks on splitting documents for retrieval."
INITIAL_QUERY = "document retrieval ranking benchmarks"
FOLLOW_UP_QUERY = "retrieval test set experimental design"
QUOTE = "Recall@10 was 0.72 for semantic chunking and 0.61 for fixed-length chunking."
INCLUDED_TITLES = ("Comparative Document Splitting", "Index Segmentation Results", "Testing Boundary Detection",
                   "Evidence on Passage Retrieval", "Evaluating Chunk Length", "Semantic Indexing Benchmark")
EXCLUDED_TITLE = "Unrelated Query Rewriting"


def _plan(allow_pdf=True):
    return research_model.ResearchPlan(
        goal=REQUEST,
        scope="Comparative studies of retrieval benchmarks.",
        allow_pdf=allow_pdf,
        questions=[research_model.ResearchQuestion(
            id="q1", question="What is the recall of each splitting method?",
            expected_evidence="A per-method numeric result from the article.",
        )],
    )


def _search(provider, query):
    return {"type": "search", "provider": provider, "query": query, "question_ids": ["q1"]}


def _seed_page():
    records = []
    for number, title in enumerate((*INCLUDED_TITLES, EXCLUDED_TITLE), 1):
        arxiv_id = f"2502.{number:05}"
        records.append(demo._preprint(arxiv_id, title, ("Synthetic Author",), "The full results are in the article.",
                                      pdf_url=f"https://arxiv.org/pdf/{arxiv_id}v1"))
    return sources.Page(records, None, "https://export.arxiv.org/api/query", json.dumps(records).encode())


def _empty_page():
    return sources.Page([], None, "https://api.crossref.org/works", b"{}")


def _decision(action, screenings=(), coverage=(), **options):
    return research_model.Decision.model_validate({
        "reason": "Inspect the evidence from the benchmark papers.", "action": action,
        "screenings": list(screenings), "coverage": list(coverage), **options,
    })


def _finish(context):
    observed = [item for item in context["latest"]["observations"] if QUOTE in item["text"]]
    assert len(observed) == len(INCLUDED_TITLES)
    assert {item["page"] for item in observed} == {2}
    assert {item["version_id"] for item in observed} == {item["version_id"] for item in context["pdf_progress"]}
    assert all(item["status"] == "read" and item["read_pages"] == [1, 2] for item in context["pdf_progress"])
    assert {item["title"] for item in context["latest"]["pdf_reads"]} == set(INCLUDED_TITLES)
    assert context["remaining"]["pdfs"] is None
    return _decision({"type": "finish"}, coverage=[{
        "question_id": "q1", "status": "supported", "gap": "", "reason": "The paper gives both recall values.",
        "evidence": [{"observation_id": observed[0]["id"], "quote": QUOTE}],
    }])


def _verify(context):
    question, = context["questions"]
    reference, = question["references"]
    assert reference["field"] == "pdf" and reference["page"] == 2 and reference["quote"] == QUOTE
    return research_model.CoverageVerification(coverage=[{
        "question_id": "q1", "status": "supported", "gap": "", "reason": "Both values are stated.",
        "reference_ids": [reference["id"]],
    }])


def _run_result(client, run_id):
    deadline = monotonic() + 8
    while monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        response.raise_for_status()
        run = response.json()
        if run["status"] not in {"queued", "running"}:
            return run
        sleep(0.01)
    pytest.fail("The early PDF run did not reach a terminal state")


@pytest.mark.parametrize("allow_pdf", [True, False])
def test_early_pdf_reads_overlap_all_eligible_downloads_and_the_next_metadata_request(tmp_path, monkeypatch, allow_pdf):
    barrier = Barrier(len(INCLUDED_TITLES) + 1, timeout=3)
    downloads = []
    content = research_demo._synthetic_pdf()

    def fetch(provider, query, *bounds):
        if provider == "arxiv" and query == INITIAL_QUERY:
            return _seed_page()
        assert provider == "crossref" and query == FOLLOW_UP_QUERY
        if allow_pdf:
            barrier.wait()
        return _empty_page()

    def fetch_pdf(version, email):
        assert allow_pdf and version["title"] in INCLUDED_TITLES
        downloads.append(version["id"])
        barrier.wait()
        return pdfs.PdfResult("downloaded", version["pdf_url"], version["arxiv_version"], demo._CC0_URL, content)

    def decide(context):
        if not context["latest"]:
            return _decision(_search("arxiv", INITIAL_QUERY))
        if context["candidates"]:
            return _decision(_search("crossref", FOLLOW_UP_QUERY), screenings=[
                {"version_id": candidate["version_id"],
                 "status": "excluded" if candidate["title"] == EXCLUDED_TITLE else "included",
                 "reason": "Evaluate the comparative benchmarks only."} for candidate in context["candidates"]
            ])
        if allow_pdf:
            return _finish(context)
        assert not context["latest"].get("observations") and not context["pdf_progress"]
        return _decision({"type": "finish"})

    monkeypatch.setattr(research_model, "compile_plan", lambda *args, **kwargs: _plan(allow_pdf))
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(research_model, "verify_coverage", _verify)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(pdfs, "fetch_pdf", fetch_pdf)

    with TestClient(create_app(tmp_path)) as client:
        configured = client.get("/api/config").json()
        client.put("/api/config", json={**configured["settings"], "revision": configured["revision"],
                                       "enabled_sources": ["arxiv", "crossref"]}).raise_for_status()
        response = client.post("/api/research", json={"request": REQUEST})
        assert response.status_code == 202
        run = _run_result(client, response.json()["id"])
        assert run["status"] == ("completed" if allow_pdf else "partial"), run["stop_reason"]
        assert run["pdf_budget"] is None
        assert run["requests_used"] == 2
        first, follow_up, final = run["decisions"]
        assert not first.get("pdf_reads") and not final.get("pdf_reads")
        if not allow_pdf:
            assert not follow_up.get("pdf_reads") and not downloads
            return

        reads = follow_up["pdf_reads"]
        assert {item["title"] for item in reads} == set(INCLUDED_TITLES)
        assert set(downloads) == {item["version_id"] for item in reads} and len(downloads) == len(INCLUDED_TITLES)
        assert all(item["status"] == "read" and item["read_pages"] == [1, 2] for item in reads)
        question, = run["socm"]["coverage"]["questions"]
        reference, = question["evidence"]
        assert question["status"] == "supported" and reference["quote"] == QUOTE
        assert reference["page"] == 2 and reference["pdf_url"].endswith("#page=2")
        result = client.get(reference["pdf_url"].partition("#")[0])
        assert result.content == content
        assert reference["sha256"] == hashlib.sha256(result.content).hexdigest()


@pytest.mark.parametrize("needs_alternate_scan", [False, True])
def test_early_pdf_search_finds_deep_evidence_and_allows_precise_read_of_same_page(
    tmp_path, monkeypatch, needs_alternate_scan,
):
    target_page = 6
    search_term = "staggered adoption coefficient"
    first_term = "unreported sample size" if needs_alternate_scan else search_term
    quote = "The staggered adoption coefficient was 0.24 for treated municipalities."
    introduction = "Front matter with the author biography and acknowledgments."
    background = "Unrelated material in the results section. "
    target_text = background * (research.research_pdf.MAX_PAGE_CHARS // len(background) + 1) + quote
    initial_query = "broadband adoption municipal innovation"
    follow_up_query = "municipal broadband causal policy estimates"
    prototype = PdfReader(io.BytesIO(research_demo._synthetic_pdf()))
    writer = PdfWriter()
    for number in range(1, 8):
        writer.reset_translation(prototype)
        page = writer.add_page(prototype.pages[0])
        stream = DecodedStreamObject()
        text = target_text if number == target_page else introduction
        stream.set_data(f"BT /F1 12 Tf 58 722 Td ({text}) Tj ET".encode("ascii"))
        page.replace_contents(stream)
    document = io.BytesIO()
    writer.write(document)
    content = document.getvalue()
    anchors = []
    requests = []
    plan = research_model.ResearchPlan(
        goal="Find the reported municipal policy treatment estimate.", scope="City-level policy studies.",
        questions=[research_model.ResearchQuestion(
            id="q1", question="What was the estimated policy effect?",
            expected_evidence="The reported numerical coefficient from the regression results.",
        )],
    )

    def fetch(provider, query, *bounds):
        if provider == "arxiv" and query == initial_query:
            record = demo._preprint("2502.41234", "Municipal Broadband Adoption and Regional Innovation",
                                    ("Synthetic Author",), "A quasi-experiment estimates the municipal policy effect.",
                                    pdf_url="https://arxiv.org/pdf/2502.41234v1")
            return sources.Page([record], None, "https://export.arxiv.org/api/query", json.dumps(record).encode())
        assert provider == "crossref" and query == follow_up_query
        return _empty_page()

    def fetch_pdf(version, email):
        requests.append(version["id"])
        return pdfs.PdfResult("downloaded", version["pdf_url"], version["arxiv_version"], demo._CC0_URL, content)

    def decide(context):
        latest = context["latest"]
        if not latest:
            return _decision(_search("arxiv", initial_query))
        if candidate := next(iter(context["candidates"]), None):
            return _decision(_search("crossref", follow_up_query), screenings=[{
                "version_id": candidate["version_id"], "status": "included", "reason": "Relevant policy study.",
            }], pdf_search_terms={"q1": [first_term]})
        progress, = context["pdf_progress"]
        if needs_alternate_scan and not progress.get("matched_pages"):
            assert progress["read_pages"] == [1, 2, 3]
            assert progress["keyword_scans"] == 1 and progress["search_terms"] == [first_term]
            assert not any(candidate.get("pages") for candidate in context["reading_candidates"])
            return _decision({"type": "read_pdf", "version_id": progress["version_id"], "question_ids": ["q1"],
                              "pages": [4, 5, 6]}, pdf_search_terms={"q1": [search_term]})
        evidence, = [item for item in latest["observations"] if item["page"] == target_page]
        if not anchors:
            assert quote in evidence["text"]
            assert all(introduction not in item["text"] for item in latest["observations"])
            assert progress["matched_pages"] == [target_page]
            assert target_page not in progress["read_pages"]
            anchors.append(evidence["id"])
            return _decision({"type": "read_pdf", "version_id": evidence["version_id"], "question_ids": ["q1"],
                              "pages": [target_page]}, coverage=[{
                "question_id": "q1", "status": "supported", "gap": "", "reason": "The estimate is reported.",
                "evidence": [{"observation_id": evidence["id"], "quote": quote}],
            }])

        assert evidence["id"] != anchors[0] and target_page in progress["read_pages"]
        assert quote not in evidence["text"]
        return _decision({"type": "finish"})

    def verify(context):
        question, = context["questions"]
        reference, = question["references"]
        assert reference["page"] == target_page and reference["quote"] == quote
        return research_model.CoverageVerification(coverage=[{
            "question_id": "q1", "status": "supported", "gap": "", "reason": "The effect is reported.",
            "reference_ids": [reference["id"]],
        }])

    monkeypatch.setattr(research_model, "compile_plan", lambda *args, **kwargs: plan)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(research_model, "verify_coverage", verify)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(pdfs, "fetch_pdf", fetch_pdf)

    with TestClient(create_app(tmp_path)) as client:
        configured = client.get("/api/config").json()
        client.put("/api/config", json={**configured["settings"], "revision": configured["revision"],
                                       "enabled_sources": ["arxiv", "crossref"]}).raise_for_status()
        response = client.post("/api/research", json={"request": plan.goal})
        assert response.status_code == 202
        run = _run_result(client, response.json()["id"])
        assert run["status"] == "completed", run["stop_reason"]
        actions = [turn["action"]["type"] for turn in run["decisions"]]
        assert actions == ["search", "search", *(["read_pdf"] if needs_alternate_scan else []), "read_pdf", "finish"]
        question, = run["socm"]["coverage"]["questions"]
        reference, = question["evidence"]
        assert question["status"] == "supported" and reference["quote"] == quote
        assert reference["observation_id"] == anchors[0]
        assert reference["page"] == target_page and reference["pdf_url"].endswith(f"#page={target_page}")
        assert requests == [reference["version_id"]]
        saved = ResearchState(*client.app.state.store.inspect_research(run["id"]))
        early, = saved.rounds[1]["pdf_tasks"]
        assert first_term in early["task"]["search_terms"]
        if needs_alternate_scan:
            alternate = saved.rounds[2]
            assert alternate["action"]["pages"] is None and search_term in alternate["action"]["search_terms"]
            assert alternate["result"]["search_method"] == "keyword"


def test_resume_keeps_committed_metadata_and_only_retries_the_unfinished_pdf(tmp_path, monkeypatch):
    store = Store(tmp_path)
    run_id = store.create({
        "workflow": "research", "interaction_mode": "normal", "mode": "live", "model": "fixture",
        "request": REQUEST, "enabled_sources": ["arxiv", "crossref"], "request_budget": 4,
        "model_budget": 12, "pdf_budget": 4,
    })
    assert store.transition(run_id, "queued", "running")
    assert store.save_research_plan(run_id, 0, research.identify_plan(_plan(), ("arxiv", "crossref")), initial=True)

    def commit(action, page, extra):
        action = {**action, "start_year": None, "end_year": None, "cursor": None}
        turn_id = store.save_round(run_id, {"action": action, "reason": "Fixture", "screenings": [],
                                           "assessments": [], **extra}, "searching")
        attempt_id = store.reserve(run_id, {**action, "reason": "Fixture"}, 4, round_id=turn_id)
        records = [{**record, "request_url": page.request_url} for record in page.records]
        store.commit(attempt_id, page, records, len(records), round_result=(turn_id, {
            "status": "succeeded", "summary": "Search committed before restart", "candidates": [],
        }))
        return turn_id

    commit(_search("arxiv", INITIAL_QUERY), _seed_page(), {})
    papers = ResearchState(*store.inspect_research(run_id)).papers()
    versions = [item for work in papers for item in work["versions"] if item["title"] in INCLUDED_TITLES[:2]]
    saved, pending = versions
    round_id = commit(_search("crossref", FOLLOW_UP_QUERY), _empty_page(), {
        "screenings": [{"version_id": item["id"], "status": "included", "reason": "Relevant"} for item in versions],
        "pdf_tasks": [{"type": "read_pdf", "version_id": item["id"], "title": item["title"],
                       "question_ids": ["q1"], "pages": None} for item in versions],
    })
    store.save_round_pdf(round_id, 0, {"status": "unavailable", "summary": "No licensed PDF was available."})
    state = ResearchState(*store.inspect_research(run_id))
    assert state.pending["id"] == round_id and state.pending["result"]["status"] == "succeeded"
    store.recover()
    assert store.transition(run_id, "interrupted", "queued")

    def unexpected(*args, **kwargs):
        pytest.fail("Recovery attempted to re-plan or fetch already committed metadata")

    def inspect_pdf(store, run_id, version, **options):
        assert version["id"] == pending["id"] and options["read_start"] is True
        return {"status": "unavailable", "detail": "Open access license missing"}

    def decide(context):
        assert context["latest"]["status"] == "succeeded"
        assert {item["version_id"] for item in context["pdf_progress"]} == {saved["id"], pending["id"]}
        assert context["remaining"]["pdfs"] == 2
        return _decision({"type": "finish"})

    monkeypatch.setattr(sources, "fetch_page", unexpected)
    monkeypatch.setattr(research_model, "compile_plan", unexpected)
    monkeypatch.setattr(research.research_pdf, "inspect_pdf", inspect_pdf)
    research.run_research(store, run_id, decider=decide)
    result = ResearchState(*store.inspect_research(run_id))
    assert result.run["status"] == "partial" and result.pending is None
    assert len(result.attempts) == 2
    first, second = result.rounds[1]["pdf_tasks"]
    assert first["result"]["summary"] == "No licensed PDF was available."
    assert second["result"]["status"] == "unavailable"


def test_early_pdf_scheduler_prefers_less_read_gaps_and_leaves_a_legacy_budget_slot():
    def query_for(question_id, *version_ids):
        return {"action": {"type": "search", "question_ids": [question_id]}, "screenings": [],
                "result": {"status": "succeeded", "candidates": list(version_ids)}}

    rounds = [query_for("q1", "regional", "regional-preprint"), query_for("q2", "methods"), {
        "action": {"type": "read_pdf", "version_id": "methods-old", "question_ids": ["q2"]},
        "screenings": [], "result": {"status": "read"},
    }]
    state = ResearchState({"mode": "live", "pdf_budget": 4}, [], [], {}, {}, 1, {"allow_pdf": True}, rounds)
    works = [{"id": f"work-{versions[0]}", "versions": [
        {"id": name, "title": name, "source_pdf_url": f"https://example.org/{name}.pdf"}
        for name in versions
    ]} for versions in (("regional", "regional-preprint"), ("methods",))]
    turn = {"action": {"type": "search"}, "screenings": [
        {"version_id": version["id"], "status": "included"} for work in works for version in work["versions"]
    ], "coverage": [
        {"id": question_id, "required": True, "status": "insufficient", "evidence": []}
        for question_id in ("q1", "q2")
    ]}

    state.run["pdf_budget"] = 3
    first, = research._early_pdf_tasks(state, turn, works)
    assert first["question_ids"] == ["q1"]
    assert first["version_id"] in {"regional", "regional-preprint"}

    state.run["pdf_budget"] = 4
    assert [task["question_ids"] for task in research._early_pdf_tasks(state, turn, works)] == [["q1"], ["q2"]]

    state.run["pdf_budget"] = None
    assert [task["question_ids"] for task in research._early_pdf_tasks(state, turn, works)] == [["q1"], ["q2"]]


def test_model_can_select_a_fifth_pdf_when_no_legacy_budget_applies():
    rounds = [
        {"action": {"type": "read_pdf", "version_id": f"used-{index}", "question_ids": ["q1"], "pages": None},
         "screenings": [], "result": {"status": "unavailable"}}
        for index in range(4)
    ]
    state = ResearchState({"mode": "live", "pdf_budget": None}, [], [], {}, {}, 1, {"allow_pdf": True}, rounds)
    version = {"id": "next", "title": "Additional PDF", "pdf_link_available": True}
    work = {"id": "work-next", "versions": [version]}
    screenings = {"next": {"status": "included"}}
    unresolved = [{"id": "q1", "evidence": []}]
    action = {"type": "read_pdf", "version_id": "next", "question_ids": ["q1"], "pages": None}
    assert research._reading_candidates(state, [work], screenings, unresolved)[0]["version_id"] == "next"
    assert research._action_for(state, action, {"q1"}, screenings, {"next": (work, version)}, {}) == action

    state.run["pdf_budget"] = 4
    assert not research._reading_candidates(state, [work], screenings, unresolved)
    with pytest.raises(ValueError, match="PDF.*预算"):
        research._action_for(state, action, {"q1"}, screenings, {"next": (work, version)}, {})


def _pdf_scan_state(method, pages):
    action = {"type": "read_pdf", "version_id": "policy", "question_ids": ["q1"], "pages": None,
              "search_terms": ["baseline model"]}
    round_with_pdf = {"action": {"type": "search", "question_ids": ["q1"]}, "screenings": [],
                      "result": {"status": "succeeded", "candidates": ["policy"]}, "pdf_tasks": [{
                          "task": action, "result": {"status": "read", "page_count": 18, "search_method": method,
                                                    "pages": [{"page": page} for page in pages]},
                      }]}
    return ResearchState({"mode": "live", "pdf_budget": None}, [], [], {}, {}, 1, {"allow_pdf": True}, [round_with_pdf])


def test_pdf_does_not_continue_by_page_number_after_an_unsuccessful_keyword_scan():
    state = _pdf_scan_state("opening", [1, 2, 3])
    version = {"id": "policy", "title": "Policy study", "pdf_link_available": True}
    work = {"id": "work-policy", "versions": [version]}
    screenings = {"policy": {"status": "included"}}
    proposal = {"type": "read_pdf", "version_id": "policy", "question_ids": ["q1"], "pages": [4, 5, 6]}

    def resolve(action, terms):
        blocked = {}
        selected = research._action_for(state, action, {"q1"}, screenings, {"policy": (work, version)}, blocked,
                                        pdf_search_terms={"q1": terms})
        return selected, blocked

    assert not any(item.get("pages") for item in research._reading_candidates(
        state, [work], screenings, [{"id": "q1", "evidence": []}],
    ))
    for terms in ([], [" BASELINE  MODEL "]):
        _, blocked = resolve(proposal, terms)
        assert blocked["blocked_pdf"]["pages"] == [4, 5, 6]

    converted, blocked = resolve(proposal, ["treatment-group design"])
    assert not blocked and converted["pages"] is None and converted["search_terms"] == ["treatment-group design"]
    state.rounds.append({"action": converted, "screenings": [], "result": {
        "status": "unavailable", "page_count": 18, "search_method": "no_match", "pages": [],
    }})
    progress = research._pdf_progress(state)["policy"]
    assert progress["keyword_scans"] == 2
    assert set(progress["search_terms"]) == {"baseline model", "treatment-group design"}
    assert progress["read_pages"] == [1, 2, 3]
    _, blocked = resolve({**proposal, "pages": None}, ["another fresh phrase"])
    assert "blocked_pdf" in blocked


def test_pdf_follow_up_uses_only_keyword_anchored_pages_and_their_neighbors():
    state = _pdf_scan_state("keyword", [10])
    version = {"id": "policy", "title": "Policy study", "pdf_link_available": True}
    work = {"id": "work-policy", "versions": [version]}
    screenings = {"policy": {"status": "included"}}
    candidates = research._reading_candidates(state, [work], screenings, [{"id": "q1", "evidence": []}])
    candidate, = [item for item in candidates if item.get("pages")]
    assert candidate["pages"][0] == 10 and set(candidate["pages"]) <= {9, 10, 11}

    action = {"type": "read_pdf", "version_id": "policy", "question_ids": ["q1"], "pages": [9, 10, 11]}
    blocked = {}
    assert research._action_for(state, action, {"q1"}, screenings, {"policy": (work, version)}, blocked) == action
    assert not blocked
    research._action_for(state, {**action, "pages": [10, 12]}, {"q1"}, screenings, {"policy": (work, version)}, blocked)
    assert blocked["blocked_pdf"]["pages"] == [10, 12]


def test_model_context_abbreviates_large_pdf_batches_without_discarding_page_ids():
    reads = [{"version_id": f"paper-{version}", "status": "read", "read_pages": [1, 2, 3]} for version in range(15)]
    pages = [
        {"id": f"{item['version_id']}-page-{page}", "version_id": item["version_id"], "field": "pdf", "page": page,
         "text": f"第{page}页的方法。" + "方法和数据。" * 640 + f"第{page}页的结果。"}
        for item in reads for page in item["read_pages"]
    ]
    publisher = {"id": "publisher-abstract", "version_id": "publisher", "field": "abstract", "text": QUOTE}
    latest = {"status": "succeeded", "observations": [*pages, publisher], "pdf_reads": reads}
    assert sum(len(item["text"]) for item in pages) > research.PDF_CONTEXT_CHAR_BUDGET

    context = research._decision_latest(latest)
    compact_pages = [item for item in context["observations"] if item["field"] == "pdf"]
    assert context["pdf_reads"] == reads and publisher in context["observations"]
    assert [item["id"] for item in compact_pages] == [item["id"] for item in pages]
    assert sum(len(item["text"]) + len(item.get("end_excerpt", "")) for item in compact_pages) <= (
        research.PDF_CONTEXT_CHAR_BUDGET
    )
    assert any(item.get("context_truncated") for item in compact_pages)
    for full, compact in zip(pages, compact_pages, strict=True):
        assert full["page"] == compact["page"] and full["version_id"] == compact["version_id"]
        assert full["text"].startswith(compact["text"]) and full["text"].endswith(compact.get("end_excerpt", ""))
        assert full["text"].endswith(f"第{full['page']}页的结果。") and not full.get("context_truncated")
