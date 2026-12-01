import json
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from harvester import bibliographic, publisher, research, research_model, sources
from harvester.app import create_app


REQUEST = "核对一项算力枢纽政策是否影响城市创新结构。"
QUERY = "computing hubs city innovation policy"
ARTICLE_URL = "https://opaj.napstic.cn/periodicalArticle/0120261001234567"
TITLE = "算力枢纽政策与城市创新结构"
DOI = "10.1234/test.policy-2026-17"
QUOTE = "以政策实施为准自然实验，研究发现试点城市发明专利占比提高了两个百分点。"


def _wait(client, run_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        response.raise_for_status()
        run = response.json()
        if run["status"] not in {"queued", "running"}:
            return run
        sleep(0.01)
    pytest.fail("Research did not reach a terminal state")


def _begin(client):
    response = client.post("/api/research", json={"request": REQUEST, "enabled_sources": ["crossref"]})
    assert response.status_code == 202, response.text
    run = _wait(client, response.json()["id"])
    assert run["status"] == "partial", run["stop_reason"]
    assert run["stop_code"] == "budget_metadata"
    return run, f"/api/research/{run['id']}/continue-evidence"


@pytest.fixture
def initial_search(monkeypatch):
    searched = []

    def fetch(provider, query, *_):
        searched.append((provider, query))
        return sources.Page([], None, "https://api.crossref.org/works", b"{}")

    monkeypatch.setattr(research, "REQUESTS_PER_SOURCE", 1)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_model, "compile_plan", lambda request, **_: research_model.ResearchPlan(
        goal=request, scope="城市创新结构的政策评估", allow_pdf=False, questions=[
            research_model.ResearchQuestion(question="试点政策如何影响发明专利占比？", expected_evidence="实证论文中的估计结果。"),
        ],
    ))
    return searched


def _search():
    return {"type": "search", "provider": "crossref", "query": QUERY, "question_ids": ["q1"]}


def _decision(action, **values):
    return research_model.Decision.model_validate({"reason": "核对现有研究证据。", "action": action, **values})


def test_partial_run_continues_with_verified_official_article(tmp_path, monkeypatch, initial_search):
    article_requests, verification_refs = [], []

    def article(url):
        article_requests.append(url)
        assert url == ARTICLE_URL
        return ARTICLE_URL, f"""<html><head><meta name="author" content="张甲;李乙">
        <meta name="og:type" content="article"><meta name="description" content="{QUOTE}">
        <meta name="og:description" content="{QUOTE}"></head><body><h1>{TITLE}</h1>
        <span class="doi">{DOI}</span><span class="periodical_name">期刊测试</span>
        <span class="year_volume">2026，Vol.42</span></body></html>"""

    def decide(context):
        if not context["recent"]:
            return _decision(_search())
        if not context["evidence_only"]:
            return _decision({"type": "finish"})
        assert context["remaining"]["metadata"] == 0
        assert context["available_providers"] == []
        study, = context["candidates"]
        assert study["title"] == TITLE
        observation = next(item for item in study["observations"] if item["field"] == "abstract")
        return _decision({"type": "finish"}, screenings=[
            {"version_id": study["version_id"], "status": "included", "reason": "符合政策和结果范围。"},
        ], coverage=[{
            "question_id": "q1", "status": "supported", "reason": "期刊摘要公开报告了估计结果。", "gap": "",
            "evidence": [{"observation_id": observation["id"], "quote": QUOTE}],
        }])

    def verify(context):
        question, = context["questions"]
        reference, = question["references"]
        verification_refs.append(reference)
        return research_model.CoverageVerification(coverage=[{
            "question_id": "q1", "status": "supported", "reason": "所引段落显示了政策估计。", "gap": "",
            "reference_ids": [reference["id"]],
        }])

    def lookup(*args, **kwargs):
        pytest.fail("A captured official article should not require a registry request")

    monkeypatch.setattr(publisher, "_fetch_html", article)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(research_model, "verify_coverage", verify)
    monkeypatch.setattr(bibliographic, "lookup_doi", lookup)
    monkeypatch.setattr(bibliographic, "lookup_datacite_doi", lookup)

    with TestClient(create_app(tmp_path)) as client:
        prior, route = _begin(client)
        invalid = client.post(route, json={"source_urls": ["https://elsewhere.example/article/17"]})
        assert invalid.status_code == 422
        assert client.get(f"/api/runs/{prior['id']}").json()["status"] == "partial"

        response = client.post(route, json={"source_urls": [ARTICLE_URL, ARTICLE_URL]})
        assert response.status_code == 202, response.text
        result = _wait(client, prior["id"])
        assert result["status"] == "completed", result["stop_reason"]
        assert result["source_request_usage"] == prior["source_request_usage"]
        assert result["trace"] == prior["trace"]
        assert [turn["action"]["type"] for turn in result["decisions"]] == [
            "search", "finish", "add_references", "finish",
        ]
        row, = result["socm"]["coverage"]["questions"]
        assert row["status"] == "supported" and row["verification"] == "verified"
        cited, = row["evidence"]
        assert (cited["url"], cited["quote"], cited["field"]) == (ARTICLE_URL, QUOTE, "abstract")

        exported = json.loads(client.get(f"/api/runs/{prior['id']}/export/jsonl").text)
        version, = exported["versions"]
        assert (version["id"], version["doi"], version["authors"]) == (cited["version_id"], DOI, ["张甲", "李乙"])
        receipt = version["bibliographic_verification"]
        assert (receipt["status"], receipt["authority"], receipt["url"]) == ("verified", "opaj", ARTICLE_URL)
        assert client.post(route, json={"source_urls": [ARTICLE_URL]}).status_code == 409

    assert initial_search == [("crossref", QUERY)]
    assert article_requests == [ARTICLE_URL]
    checked, = verification_refs
    assert checked["quote"] == QUOTE


def test_continuation_without_new_sources_cannot_restart_search(tmp_path, monkeypatch, initial_search):
    search_proposals = []

    def decide(context):
        if not context["recent"]:
            return _decision(_search())
        if context["evidence_only"] and not search_proposals:
            search_proposals.append(context["available_providers"])
            return _decision(_search())
        return _decision({"type": "finish"})

    monkeypatch.setattr(research_model, "decide", decide)
    with TestClient(create_app(tmp_path)) as client:
        prior, route = _begin(client)
        assert client.post(route).status_code == 202
        result = _wait(client, prior["id"])
        assert (result["status"], result["stop_code"]) == ("partial", "evidence_paths_exhausted")
        assert prior["source_request_usage"] == result["source_request_usage"]
        assert client.post(route).status_code == 409

    assert search_proposals == [[]]
    assert initial_search == [("crossref", QUERY)]
