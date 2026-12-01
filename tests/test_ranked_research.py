import json
import re
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from harvester import research, research_model, research_ranking, sources
from harvester.app import create_app


pytestmark = pytest.mark.usefixtures("offline_bibliographic_sources")


REQUEST = "Find the 20 most influential studies of future cognition published from June through December 2025."
CRITERIA = ["The study discusses future cognition.", "It reports a longitudinal comparison."]
ABSTRACT = "This study discusses future cognition and changing forms of human attention."
GAP = "No observed abstract describes a longitudinal comparison."
OBSERVED_AT = "2025-12-31T14:30:00+00:00"


def _plan(request, **_):
    return research_model.ResearchPlan(
        goal=request, scope="Future cognition studies", allow_pdf=False,
        start_date="2025-06-01", end_date="2025-12-31",
        deliverable=research_model.RankedPapers(target_count=20),
        questions=[research_model.ResearchQuestion(id="q1", question="What do these studies establish?",
                                                   expected_evidence=" ".join(CRITERIA), criteria=CRITERIA)],
    )


def _doi(index):
    return f"10.9999/cognition-{index}"


def _metric(index, count):
    return {"source": "openalex", "openalex_id": f"W{index}", "count": count, "observed_at": OBSERVED_AT}


def _record(provider, index, *, date="2025-06-01", count=None, abstract=ABSTRACT):
    source_id = f"W{index}" if provider == "openalex" else _doi(index)
    record = {
        "provider": provider, "source_id": source_id, "doi": _doi(index),
        "url": f"https://{provider}.example/{index}", "title": f"Cognition study {index}",
        "year": int(date[:4]), "date": date, "abstract": abstract, "authors": ["A. Researcher"],
        "kind": "published", "venue": "Journal of Cognition", "publication_type": "journal-article",
    }
    if count is not None:
        record["openalex_citation"] = _metric(index, count)
    return record


def _search(provider, query="future cognition"):
    return {"type": "search", "provider": provider, "query": query, "question_ids": ["q1"]}


def _screenings(context):
    return [{"version_id": item["version_id"], "status": "included", "reason": "Scope matches."}
            for item in context["candidates"]]


def _decision(context, action, *, coverage_status=None):
    coverage = []
    if coverage_status:
        candidate = next(item for item in context["candidates"] if item["title"] == "Cognition study 1")
        observed = max((item for item in candidate["observations"] if item["field"] == "abstract"),
                       key=lambda item: len(item["text"]))
        coverage.append({"question_id": "q1", "status": coverage_status, "reason": "Relevant results.",
                         "gap": GAP if coverage_status == "partial" else "",
                         "evidence": [{"observation_id": observed["id"], "quote": observed["text"]}]})
    return research_model.Decision.model_validate(
        {"reason": "Assess available sources.", "action": action, "screenings": _screenings(context),
         "coverage": coverage},
    )


def _verify(context):
    question, = context["questions"]
    assert question["criteria"] == CRITERIA
    reference, = question["references"]
    status = "supported" if "longitudinal" in reference["quote"] else "partial"
    return research_model.CoverageVerification(coverage=[{
        "question_id": "q1", "status": status, "gap": "" if status == "supported" else GAP,
        "reason": "The cited excerpt has been checked.", "reference_ids": [reference["id"]],
    }])


def _wait_for_result(client, *providers, request=REQUEST):
    response = client.post("/api/research", json={"request": request, "enabled_sources": list(providers)})
    assert response.status_code == 202
    path = f"/api/runs/{response.json()['id']}"
    deadline = monotonic() + 4
    while monotonic() < deadline:
        run = client.get(path)
        run.raise_for_status()
        if run.json()["status"] not in {"queued", "running"}:
            return path, run.json()
        sleep(0.01)
    pytest.fail("Ranked research did not finish")


def _jsonl(client, path):
    response = client.get(path)
    response.raise_for_status()
    return list(map(json.loads, response.text.splitlines()))


@pytest.fixture(autouse=True)
def _mock_model(monkeypatch):
    monkeypatch.setattr(research_model, "compile_plan", _plan)
    monkeypatch.setattr(research_model, "verify_coverage", _verify)
    monkeypatch.setattr(research_model, "screen_source", lambda context: research_model.SourceAssessment(
        screenings=_screenings(context),
    ))


def test_final_top_twenty_enforces_date_and_doi_and_drives_both_exports(tmp_path, monkeypatch):
    records = {
        "crossref": [_record("crossref", 1), _record("crossref", 22),
                     _record("crossref", 23, date="2025-05-31"), _record("crossref", 24, date="2025")],
        "openalex": [_record("openalex", index, count=index,
                             abstract=ABSTRACT + " It reports a longitudinal comparison.")
                     for index in range(1, 22)],
    }
    records["crossref"][0]["doi"] = "https://doi.org/10.9999/COGNITION-1"
    lookups = []

    def decide(context):
        if not context["recent"]:
            return _decision(context, {"type": "search_batch", "tasks": [
                _search(provider) for provider in context["first_wave_sources"]
            ]})
        return _decision(context, {"type": "finish"}, coverage_status="supported" if context["candidates"] else None)

    def metrics(targets, *, max_requests):
        target, = targets
        assert target["doi"] == _doi(22) and max_requests > 0
        lookups.extend(targets)
        return {"metrics": {target["version_id"]: _metric(22, 100)}, "attempts": [{"status": "succeeded"}],
                "requests_used": 1, "attempted_version_ids": [target["version_id"]], "detail": ""}

    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", lambda provider, *_: sources.Page(
        records[provider], None, f"https://{provider}.example/search", b"{}",
    ))
    monkeypatch.setattr(sources, "fetch_openalex_citation_metrics", metrics)

    with TestClient(create_app(tmp_path)) as client:
        path, run = _wait_for_result(client, "crossref", "openalex")
        assert (run["status"], run.get("stop_code")) == ("completed", "fulfilled"), run["stop_reason"]
        result = run["final_result"]
        assert (result["eligible_count"], result["rankable_count"], result["date_unverified_count"]) == (22, 22, 1)
        assert len(lookups) == 1
        expected_dois = [_doi(22), *map(_doi, range(21, 2, -1))]
        assert [item["doi"] for item in result["items"]] == expected_dois
        assert [item["rank"] for item in result["items"]] == list(range(1, 21))
        assert result["items"][0]["citation_count"] == 100
        assert all(item["date"] == "2025-06-01" for item in result["items"])

        candidates = _jsonl(client, path + "/export/jsonl?candidates=true")
        assert len(candidates) == 24
        statuses = {item["doi"]: item["screening_status"] for item in candidates}
        assert statuses[_doi(23)] == "excluded" and statuses[_doi(24)] == "uncertain"
        duplicate, = [item for item in candidates if item["doi"] == _doi(1)]
        version, = duplicate["versions"]
        assert {site["provider"] for site in version["provenance"]["title"]} == {"crossref", "openalex"}

        final_jsonl = _jsonl(client, path + "/export/jsonl")
        assert [item["ranking"]["doi"] for item in final_jsonl] == expected_dois
        bibtex = client.get(path + "/export/bibtex")
        bibtex.raise_for_status()
        assert re.findall(r"  doi = \{([^}]+)\}", bibtex.text) == expected_dois


@pytest.mark.parametrize("direct_follow_up", [False, True])
def test_premature_finish_gets_a_follow_up_before_partial_budget_stop(tmp_path, monkeypatch, direct_follow_up):
    first_query, follow_up = "future cognition", "longitudinal comparison of future cognition"
    queries = []

    def decide(context):
        if not context["recent"]:
            return _decision(context, _search("openalex", first_query))
        if len(context["recent"]) == 1:
            finish = {"type": "finish"}
            if direct_follow_up:
                finish["follow_up"] = _search("openalex", follow_up)
            return _decision(context, finish, coverage_status="partial")
        if context["latest"].get("finish_replan"):
            assert GAP == context["coverage"][0]["gap"]
            assert "1/20" in context["feedback"]
            return _decision(context, _search("openalex", follow_up))
        return _decision(context, {"type": "finish"})

    def fetch(provider, query, *_):
        queries.append(query)
        index = 1 if query == first_query else 2
        rows = [_record(provider, index, count=12 if index == 1 else None)]
        return sources.Page(rows, None, f"https://{provider}.example/search", b"{}")

    def metrics(targets, *, max_requests):
        target, = targets
        assert max_requests > 0 and target["doi"] == _doi(2)
        return {"metrics": {}, "attempts": [{"status": "succeeded"}], "requests_used": 1,
                "attempted_version_ids": [target["version_id"]], "detail": "No matching metric."}

    monkeypatch.setattr(research, "REQUESTS_PER_SOURCE", 2)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(sources, "fetch_openalex_citation_metrics", metrics)

    with TestClient(create_app(tmp_path)) as client:
        path, run = _wait_for_result(client, "openalex")
        assert (run["status"], run.get("stop_code")) == ("partial", "budget_metadata"), run["stop_reason"]
        assert queries == [first_query, follow_up]
        actions = [item["action"]["type"] for item in run["decisions"]]
        assert actions == (["search", "search", "check_impact", "finish"] if direct_follow_up else
                           ["search", "replan", "search", "check_impact", "finish"])
        if not direct_follow_up:
            assert run["decisions"][1]["result"]["proposed_action"]["type"] == "finish"
        row, = run["socm"]["coverage"]["questions"]
        assert (row["status"], row["verification"], row["gap"]) == ("partial", "verified", GAP)
        result = run["final_result"]
        assert (result["eligible_count"], result["ranked_count"], result["missing_metrics"]) == (2, 1, 1)
        assert [item["ranking"]["doi"] for item in _jsonl(client, path + "/export/jsonl")] == [_doi(1)]


@pytest.mark.parametrize(("published_count", "preprint_count", "winner"), [(50, 100, 2), (100, 100, 1), (None, 100, 2)])
def test_unlinked_exact_preprint_and_publication_use_one_rank_without_merging_catalog(
    tmp_path, monkeypatch, published_count, preprint_count, winner,
):
    published = _record("openalex", 1, count=published_count,
                        abstract=ABSTRACT + " It reports a longitudinal comparison.")
    published["authors"] = ["A. Researcher", "B. Collaborator"]
    preprint = _record("openalex", 2, count=preprint_count)
    preprint.update(title="COGNITION STUDY 1!", authors=["A Researcher", "B Collaborator"],
                    kind="preprint", publication_type="preprint")
    independent = _record("openalex", 3, count=10)

    def plan(request, **options):
        brief = _plan(request, **options)
        brief.deliverable = research_model.RankedPapers(target_count=2)
        return brief

    def decide(context):
        if not context["recent"]:
            return _decision(context, _search("openalex"))
        return _decision(context, {"type": "finish"}, coverage_status="supported" if context["candidates"] else None)

    def unexpected_lookup(*args, **kwargs):
        pytest.fail("A pair with a verified citation count does not consume citation lookup quota")

    monkeypatch.setattr(research_model, "compile_plan", plan)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", lambda *_: sources.Page(
        [preprint, independent, published], None, "https://openalex.example/search", b"{}",
    ))
    monkeypatch.setattr(sources, "fetch_openalex_citation_metrics", unexpected_lookup)

    with TestClient(create_app(tmp_path)) as client:
        request = REQUEST.replace("the 20 most", "the 2 most")
        path, run = _wait_for_result(client, "openalex", request=request)
        assert run["status"] == "completed", run["stop_reason"]
        result = run["final_result"]
        assert (result["eligible_count"], result["rankable_count"], result["missing_metrics"]) == (2, 2, 0)
        assert result["ranking_duplicate_count"] == 1
        expected = [_doi(winner), _doi(3)]
        assert [item["doi"] for item in result["items"]] == expected
        other, = result["items"][0]["other_rank_candidates"]
        assert other["doi"] == _doi(1 if winner == 2 else 2)
        assert {item["doi"] for item in _jsonl(client, path + "/export/jsonl?candidates=true")} == {
            _doi(1), _doi(2), _doi(3),
        }
        assert [item["ranking"]["doi"] for item in _jsonl(client, path + "/export/jsonl")] == expected
        bibtex = client.get(path + "/export/bibtex")
        bibtex.raise_for_status()
        assert re.findall(r"  doi = \{([^}]+)\}", bibtex.text) == expected
        evidence, = run["socm"]["coverage"]["questions"][0]["evidence"]
        assert evidence["title"] == published["title"]


def _unmeasured_pair():
    published = _record("openalex", 11)
    published.update(id="ver11", screening_status="included", authors=["First Author", "Second Author"])
    preprint = _record("openalex", 12)
    preprint.update(id="ver12", screening_status="included", authors=published["authors"], title=published["title"],
                    kind="preprint", publication_type="preprint")
    return published, preprint


def test_unmeasured_exact_pair_counts_one_metric_gap_and_uses_either_identifier():
    published, preprint = _unmeasured_pair()
    plan = _plan(REQUEST).model_dump(mode="json")
    works = [{"id": f"work-{version['id']}", "versions": [version]} for version in (published, preprint)]
    targets = research_ranking.collect_ranking_targets(plan, works)
    assert {target["openalex_id"] for target in targets} == {"W11", "W12"}
    result = research_ranking.ranked_deliverable(plan, works)
    assert (result["eligible_count"], result["missing_metrics"], result["ranking_duplicate_count"]) == (1, 1, 1)


@pytest.mark.parametrize("variant", [
    {"title": "Cognition study 11, a follow-up"},
    {"authors": ["Second Author", "First Author"]},
    {"date": "2026-01-01", "year": 2026},
    {"kind": "published", "publication_type": "conference-paper"},
])
def test_nonidentical_records_or_two_publications_keep_their_rank_slots(variant):
    published, preprint = _unmeasured_pair()
    preprint.update(variant)
    plan = _plan(REQUEST).model_dump(mode="json")
    plan.update(end_date="2026-12-31", end_year=2026)
    works = [{"id": f"work-{version['id']}", "versions": [version]} for version in (published, preprint)]
    result = research_ranking.ranked_deliverable(plan, works)
    assert (result["eligible_count"], result["ranking_duplicate_count"]) == (2, 0)


@pytest.mark.parametrize(("abstract", "eligible_count"), [(ABSTRACT, 1), ("Unrelated text", 2), ("", 2)])
def test_single_author_rank_alias_requires_a_shared_abstract(abstract, eligible_count):
    published, preprint = _unmeasured_pair()
    published.update(authors=["One Researcher"])
    preprint.update(authors=published["authors"], abstract=abstract)
    plan = _plan(REQUEST).model_dump(mode="json")
    works = [{"id": f"work-{version['id']}", "versions": [version]} for version in (published, preprint)]
    result = research_ranking.ranked_deliverable(plan, works)
    assert result["eligible_count"] == eligible_count
