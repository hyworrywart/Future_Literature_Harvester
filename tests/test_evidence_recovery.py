from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from harvester import research, research_model, sources
from harvester.app import create_app


pytestmark = pytest.mark.usefixtures("offline_bibliographic_sources")


QUERY = "future cognition and cultural change"
VALID_TITLE = "Future Cognition: A Controlled Study"
EARLY_TITLE = "Future Cognition in May"
NONPAPER_TITLE = "Culture and Future Cognition, Chapter 1"
VALID_QUOTE = "The study describes effects on future cognition in a controlled setting."
GAP = "A longitudinal comparison is still missing."


def _wait_for_result(client):
    submitted = client.post("/api/research", json={"request": QUERY, "enabled_sources": ["crossref"]})
    assert submitted.status_code == 202
    path = f"/api/runs/{submitted.json()['id']}"
    deadline = monotonic() + 4
    while monotonic() < deadline:
        response = client.get(path)
        response.raise_for_status()
        run = response.json()
        if run["status"] not in {"queued", "running"}:
            return run
        sleep(0.01)
    pytest.fail("Research did not reach a terminal or resumable state")


def _plan(request, **_):
    return research_model.ResearchPlan(
        goal=request, scope="Studies about future cognition and culture", allow_pdf=False,
        start_date="2025-06-01", end_date="2025-12-31", publication_types=["journal-article"],
        questions=[
            research_model.ResearchQuestion(id="q1", question="What evidence concerns cognition?",
                                            expected_evidence="A controlled study and a longitudinal comparison.",
                                            criteria=["A controlled study", "A longitudinal comparison"]),
            research_model.ResearchQuestion(id="q2", question="What evidence concerns culture?",
                                            expected_evidence="Documented effects on culture.", required=False),
        ],
    )


def _page(query):
    records = []
    if query == QUERY:
        specs = [
            (VALID_TITLE, "2025-06-01", "journal-article", VALID_QUOTE),
            (EARLY_TITLE, "2025-05-31", "journal-article", "Cognition findings from a May journal issue."),
            (NONPAPER_TITLE, "2025-09-01", "book-chapter", "A book chapter proposes a new cultural model."),
        ]
        records = [
            {
                "provider": "crossref", "source_id": f"test-{index}", "doi": f"10.5555/future-{index}",
                "url": f"https://crossref.example/{index}", "title": title, "abstract": abstract, "year": 2025,
                "date": date, "kind": "published", "publication_type": publication_type,
            }
            for index, (title, date, publication_type, abstract) in enumerate(specs, 1)
        ]
    return sources.Page(records, None, "https://crossref.example/search", b"{}")


def _candidate_reference(context, title):
    candidate = next(candidate for candidate in context["candidates"] if candidate["title"] == title)
    abstract = next(datum for datum in candidate["observations"] if datum["field"] == "abstract")
    return {"observation_id": abstract["id"], "quote": abstract["text"]}


def _coverage(question_id, references, *, gap=GAP):
    return {"question_id": question_id, "status": "partial", "reason": "Proposed partial evidence.",
            "gap": gap, "evidence": references}


def _decide(context, *, query=None, coverage=()):
    action = {"type": "finish"}
    if query:
        action = {"type": "search", "provider": "crossref", "query": query, "question_ids": ["q1"]}
    return research_model.Decision.model_validate({
        "reason": "Continue looking for the missing study.", "action": action, "coverage": list(coverage),
        "screenings": [{"version_id": item["version_id"], "status": "included", "reason": "Related topic."}
                       for item in context["candidates"]],
    })


@pytest.fixture
def observed_queries_and_verifications(monkeypatch):
    queries, verifications = [], []

    def fetch(provider, query, *_):
        assert provider == "crossref"
        queries.append(query)
        return _page(query)

    def verify(context):
        verifications.append(context)
        question, = context["questions"]
        assert question["question_id"] == "q1"
        reference, = question["references"]
        assert reference["quote"] == VALID_QUOTE
        return research_model.CoverageVerification(coverage=[{
            "question_id": "q1", "status": "partial", "gap": GAP, "reason": "Study confirmed.",
            "reference_ids": [reference["id"]],
        }])

    monkeypatch.setattr(research_model, "compile_plan", _plan)
    monkeypatch.setattr(research_model, "verify_coverage", verify)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    return queries, verifications


def test_invalid_references_do_not_drop_a_valid_quote_screenings_or_next_search(
    tmp_path, monkeypatch, observed_queries_and_verifications,
):
    queries, verifications = observed_queries_and_verifications
    follow_up = "longitudinal study of future cognition"
    calls = []

    def decide(context):
        calls.append(context)
        if not context["recent"]:
            return _decide(context, query=QUERY)
        if context["candidates"]:
            candidates = {item["title"]: item for item in context["candidates"]}
            assert candidates[EARLY_TITLE]["scope_assessment"]["status"] == "excluded"
            assert candidates[NONPAPER_TITLE]["scope_assessment"]["status"] == "excluded"
            valid = _candidate_reference(context, VALID_TITLE)
            refs = [
                {"observation_id": "invented-id", "quote": VALID_QUOTE},
                {**valid, "quote": "A controlled setting was the location of the experiment."},
                _candidate_reference(context, EARLY_TITLE), _candidate_reference(context, NONPAPER_TITLE), valid,
            ]
            return _decide(context, query=follow_up, coverage=[_coverage("q1", refs)])
        return _decide(context)

    monkeypatch.setattr(research, "REQUESTS_PER_SOURCE", 2)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        run = _wait_for_result(client)

    assert run["status"] == "partial", run["stop_reason"]
    assert queries == [QUERY, follow_up] and len(calls) == 3
    assert len(verifications) == 1
    assert run["decisions"][1]["citation_issues"] == [
        {"question_id": "q1", "outcome": "recheck_remaining", "dropped": 4},
    ]
    row = run["socm"]["coverage"]["questions"][0]
    assert row["status"] == "partial" and row["verification"] == "verified"
    assert [(item["title"], item["quote"]) for item in row["evidence"]] == [(VALID_TITLE, VALID_QUOTE)]
    assert {item["title"]: item["screening_status"] for item in run["works"]} == {
        VALID_TITLE: "included", EARLY_TITLE: "excluded", NONPAPER_TITLE: "excluded",
    }


def test_malformed_only_update_keeps_verified_prior_coverage_and_downgrades_new_claim(
    tmp_path, monkeypatch, observed_queries_and_verifications,
):
    queries, verifications = observed_queries_and_verifications
    follow_up, later_query = "longitudinal future cognition", "future cognition cultural measures"
    calls = []

    def decide(context):
        calls.append(context)
        completed = len(context["recent"])
        if completed == 0:
            return _decide(context, query=QUERY)
        if completed == 1:
            valid = _candidate_reference(context, VALID_TITLE)
            return _decide(context, query=follow_up, coverage=[_coverage("q1", [valid])])
        if completed == 2:
            fake = {"observation_id": "invented-id", "quote": "A longitudinal comparison demonstrates the effect."}
            return _decide(context, query=later_query, coverage=[
                _coverage("q1", [fake], gap="The comparison conditions have to be checked."),
                _coverage("q2", [fake], gap="The cultural mechanisms have to be checked."),
            ])
        return _decide(context)

    monkeypatch.setattr(research, "REQUESTS_PER_SOURCE", 3)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        run = _wait_for_result(client)

    assert run["status"] == "partial", run["stop_reason"]
    assert queries == [QUERY, follow_up, later_query] and len(calls) == 4
    assert len(verifications) == 1
    assert run["decisions"][2]["citation_issues"] == [
        {"question_id": "q1", "outcome": "kept_previous", "dropped": 1},
        {"question_id": "q2", "outcome": "downgraded", "dropped": 1},
    ]
    prior, fresh = run["socm"]["coverage"]["questions"]
    assert prior["status"] == "partial" and prior["gap"] == GAP
    assert [item["quote"] for item in prior["evidence"]] == [VALID_QUOTE]
    assert fresh["status"] == "insufficient" and not fresh["evidence"]


def test_invalid_controller_action_preserves_valid_screening_and_replans_without_fetch(
    tmp_path, monkeypatch, observed_queries_and_verifications,
):
    queries, verifications = observed_queries_and_verifications
    follow_up = "longitudinal evidence about future cognition"
    rejected = []

    def decide(context):
        if not context["recent"]:
            return _decide(context, query=QUERY)
        if context["candidates"]:
            valid = _candidate_reference(context, VALID_TITLE)
            proposal = _decide(context, coverage=[_coverage("q1", [valid])])
            valid_id = next(item["version_id"] for item in context["candidates"] if item["title"] == VALID_TITLE)
            proposal.screenings = [item for item in proposal.screenings if item.version_id == valid_id] + [research_model.Screening(
                version_id="invented-version", status="included", reason="Unobserved paper.")]
            proposal.action = research_model.SearchAction(type="search", provider="openalex", query=follow_up,
                                                          question_ids=["q1"])
            rejected.append(context["feedback"])
            return proposal
        if context["recent"][-1]["action"]["type"] == "replan":
            assert "未启用" in context["feedback"]
            return _decide(context, query=follow_up)
        return _decide(context)

    monkeypatch.setattr(research, "REQUESTS_PER_SOURCE", 2)
    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        run = _wait_for_result(client)

    assert run["status"] == "partial", run["stop_reason"]
    assert queries == [QUERY, follow_up]
    assert not rejected[0] and "最多判断一次" in rejected[1]
    assert len(verifications) == 1
    assert [item["action"]["type"] for item in run["decisions"]] == ["search", "replan", "search", "finish"]
    assert run["decisions"][1]["result"]["invalid_action"]
    works = {item["title"]: item["screening_status"] for item in run["works"]}
    assert works[VALID_TITLE] == "included" and works[NONPAPER_TITLE] == "excluded"
    assert run["socm"]["coverage"]["questions"][0]["status"] == "partial"
