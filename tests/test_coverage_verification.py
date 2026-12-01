import json
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from harvester import research, research_model, sources
from harvester.app import create_app
from harvester.research_coverage import ground_proposed_coverage


pytestmark = pytest.mark.usefixtures("offline_bibliographic_sources")


REQUEST = "Compare semantic chunking with fixed-length chunking for multi-hop QA."
EXPECTED = "One controlled experiment naming the dataset, metric values, and fixed chunk length."
DESIGN_ONLY = "In 2024 we built otherwise identical pipelines with semantic chunking and a fixed-token baseline."
FULL_RESULT = ("On HotpotQA, with the retriever and generator unchanged, semantic chunking scored 64.3% EM "
               "and fixed 256-token chunking scored 59.0% EM.")
GAP = "Missing the evaluation dataset, measured scores, and fixed chunk length."
TITLE = "A controlled comparison of chunking for QA"
DOI = "10.5555/grounded-chunking"


def test_latest_empty_search_cannot_erase_verified_evidence():
    earlier = {"observation_id": "obs-earlier", "quote": FULL_RESULT}
    latest = {"observation_id": "obs-latest", "quote": DESIGN_ONLY}
    questions = {"q1": {"expected_evidence": EXPECTED}}
    prior = {"q1": {"status": "partial", "gap": GAP, "evidence": [earlier], "verification": "verified"}}
    observations = {
        "obs-earlier": {"id": "obs-earlier", "version_id": "v1", "text": FULL_RESULT},
        "obs-latest": {"id": "obs-latest", "version_id": "v2", "text": DESIGN_ONLY},
    }
    screenings = {"v1": {"status": "included"}, "v2": {"status": "included"}}
    versions = {"v1": {}, "v2": {}}
    empty = {"question_id": "q1", "status": "insufficient", "gap": GAP, "evidence": []}

    updates, issues = ground_proposed_coverage([empty], questions, prior, observations, screenings, versions)
    assert not updates
    assert issues == [{"question_id": "q1", "dropped": 0, "outcome": "kept_previous"}]

    proposal = {**empty, "status": "partial", "evidence": [latest]}
    updates, _ = ground_proposed_coverage([proposal], questions, prior, observations, screenings, versions)
    assert updates[0]["evidence"] == [latest, earlier]

    screenings["v1"]["status"] = "excluded"
    updates, _ = ground_proposed_coverage([empty], questions, prior, observations, screenings, versions)
    assert updates == [empty]


def _wait(client, run_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        response.raise_for_status()
        run = response.json()
        if run["status"] not in {"queued", "running"}:
            return run
        sleep(0.01)
    pytest.fail("Research did not reach a terminal or review state")


def _start(client, mode="normal"):
    submitted = client.post("/api/research", json={"request": REQUEST, "mode": mode,
                                                   "enabled_sources": ["crossref"]})
    assert submitted.status_code == 202
    return _wait(client, submitted.json()["id"])


def _mock_study(monkeypatch, abstract):
    attempts = []
    contexts = []
    reference = None

    def plan(request, **options):
        return research_model.ResearchPlan(goal=request, scope="Original multi-hop QA research; abstracts only.",
                                           allow_pdf=False, questions=[research_model.ResearchQuestion(
                                               id="q1", question=REQUEST, expected_evidence=EXPECTED)])

    def fetch(provider, query, *_):
        attempts.append((provider, query))
        record = {"provider": provider, "source_id": DOI, "doi": DOI, "url": f"https://doi.org/{DOI}",
                  "title": TITLE, "abstract": abstract, "year": 2025, "authors": ["Test Author"],
                  "kind": "published", "venue": "Test Journal", "publication_type": "journal-article"}
        return sources.Page([record], None, "https://crossref.example/search", b"{}")

    def decide(context):
        nonlocal reference
        contexts.append(context.copy())
        payload = {"reason": "Evaluate the proposed evidence."}
        if not context["recent"]:
            payload["action"] = {"type": "search", "provider": "crossref", "query": "chunking baselines",
                                 "question_ids": ["q1"]}
            return research_model.Decision.model_validate(payload)
        if context["candidates"]:
            item, = context["candidates"]
            observation = next(field for field in item["observations"] if field["field"] == "abstract")
            reference = {"observation_id": observation["id"], "quote": observation["text"],
                         "version_id": "untrusted-model-metadata", "page": 777, "url": "https://example.invalid"}
        payload.update(action={"type": "finish"}, screenings=[
            {"version_id": item["version_id"], "status": "included", "reason": "Relevant comparative study."}
            for item in context["candidates"]
        ], coverage=[{"question_id": "q1", "status": "supported", "gap": "",
                       "reason": "Proposed completion.", "evidence": [reference]}])
        return research_model.Decision.model_validate(payload)

    monkeypatch.setattr(research_model, "compile_plan", plan)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    return attempts, contexts


@pytest.mark.parametrize("abstract, expected_status, mode", [
    (FULL_RESULT, "supported", "normal"),
    (DESIGN_ONLY, "insufficient", "plan"),
])
def test_finish_is_checked_against_confirmed_criteria_and_exact_citations(
    tmp_path, monkeypatch, abstract, expected_status, mode,
):
    attempts, controller_calls = _mock_study(monkeypatch, abstract)
    verifier_calls = []
    edited_criteria = EXPECTED + " Include numerical retrieval results for both strategies."
    expected_criteria = edited_criteria if mode == "plan" else EXPECTED

    def verify_response(prompt, context, schema, **options):
        verifier_calls.append(context)
        assert schema is research_model.CoverageVerification
        assert context["request"] == REQUEST
        question, = context["questions"]
        assert question["question_id"] == "q1"
        assert question["expected_evidence"] == expected_criteria
        assert question["proposed_status"] == "supported"
        reference, = question["references"]
        assert reference["quote"] == abstract
        assert reference["title"] == TITLE and reference["field"] == "abstract"
        return schema.model_validate({"coverage": [{
            "question_id": "q1", "status": expected_status,
            "reason": "Checked the experiment against the confirmed criteria.",
            "gap": "" if expected_status == "supported" else GAP,
            "reference_ids": [reference["id"]],
        }]})

    monkeypatch.setattr(research_model, "_request_json", verify_response)

    with TestClient(create_app(tmp_path)) as client:
        run = _start(client, mode)
        base = f"/api/runs/{run['id']}"
        if mode == "plan":
            assert run["status"] == "awaiting_plan" and not attempts
            edit_url = f"/api/research/{run['id']}"
            plan = run["planning"]
            plan["questions"][0]["expected_evidence"] = edited_criteria
            edited = client.put(f"{edit_url}/plan", json={"revision": run["plan_revision"], "plan": plan})
            edited.raise_for_status()
            confirmed = client.post(f"{edit_url}/start", json={"revision": edited.json()["plan_revision"]})
            assert confirmed.status_code == 202
            run = _wait(client, run["id"])

        sufficient = expected_status == "supported"
        assert run["status"] == ("completed" if sufficient else "partial"), run["stop_reason"]
        question, = run["socm"]["coverage"]["questions"]
        assert question["status"] == expected_status
        assert question["expected_evidence"] == expected_criteria
        assert question["gap"] == ("" if sufficient else GAP)
        evidence, = question["evidence"]
        assert evidence["quote"] == abstract
        assert evidence["url"] == f"https://doi.org/{DOI}"
        assert evidence["field"] == "abstract" and "page" not in evidence
        work = client.get(f"{base}/works/{evidence['work_id']}").json()
        assert evidence["version_id"] in {version["id"] for version in work["versions"]}
        assert run["requests_used"] == len(attempts) == 1
        assert len(verifier_calls) == 1
        assert len(controller_calls) == (2 if sufficient else 3)
        assert run["socm"]["frontier"]["model_used"] == 1 + len(controller_calls) + len(verifier_calls)
        if not sufficient:
            assert GAP in json.dumps(controller_calls[-1], ensure_ascii=False)

        exported = [json.loads(row) for row in client.get(f"{base}/export/jsonl").text.splitlines()]
        assert len(exported) == 1 and exported[0]["title"] == TITLE
        assert DOI in client.get(f"{base}/export/bibtex").text


def test_exhausted_model_budget_cannot_complete_with_unverified_proposal(tmp_path, monkeypatch):
    attempts, _ = _mock_study(monkeypatch, FULL_RESULT)
    monkeypatch.setattr(research, "model_budget", lambda request_budget: 3)

    def expect_no_verifier(*args, **kwargs):
        pytest.fail("Verification exceeded the shared model budget")

    monkeypatch.setattr(research_model, "_request_json", expect_no_verifier)
    with TestClient(create_app(tmp_path)) as client:
        run = _start(client)
        assert run["status"] == "partial", run["stop_reason"]
        assert len(attempts) == run["requests_used"] == 1
        assert run["socm"]["frontier"]["model_used"] == 3
        question, = run["socm"]["coverage"]["questions"]
        assert question["status"] != "supported"


def test_verifier_retry_consumes_model_budget_without_refetching_evidence(tmp_path, monkeypatch):
    attempts, controller_calls = _mock_study(monkeypatch, FULL_RESULT)
    responses = []

    def verify_response(prompt, context, schema, **options):
        responses.append(context)
        question, = context["questions"]
        reference, = question["references"]
        if len(responses) == 1:
            reference_id = "outside-the-question"
        else:
            reference_id = reference["id"]
        return schema.model_validate({"coverage": [{
            "question_id": "q1", "status": "supported", "gap": "",
            "reason": "All criteria were met in one controlled comparison.", "reference_ids": [reference_id],
        }]})

    monkeypatch.setattr(research_model, "_request_json", verify_response)
    with TestClient(create_app(tmp_path)) as client:
        run = _start(client)
        assert run["status"] == "completed", run["stop_reason"]
        initial, corrected = responses
        assert initial["questions"] == corrected["questions"]
        assert not initial["feedback"] and corrected["feedback"]
        assert len(attempts) == run["requests_used"] == 1
        assert run["socm"]["frontier"]["model_used"] == 1 + len(controller_calls) + len(responses)
