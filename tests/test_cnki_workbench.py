import json
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from harvester import cnki, research_model, sources
from harvester.app import create_app


TITLE = "基于大语言模型的文献综述智能生成与循证研究"
GRID = "https://kns.cnki.net/kns8s/brief/grid"
DETAIL = "https://kns.cnki.net/kcms/detail/detail.aspx?dbcode=CJFD&dbname=CJFD2025&filename=XDTQ202506002"


def _set_sources(client, enabled):
    config = client.get("/api/config").json()
    update = {**config["settings"], "revision": config["revision"], "enabled_sources": enabled}
    assert client.put("/api/config", json=update).status_code == 200


def _wait(client, run_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        response.raise_for_status()
        run = response.json()
        if run["status"] not in {"queued", "running"}:
            return run
        sleep(0.01)
    pytest.fail("研究未到达可验证的状态")


@pytest.fixture
def plan(monkeypatch):
    monkeypatch.setattr(research_model, "compile_plan", lambda request, **options: research_model.ResearchPlan(
        goal="核对指定论文题录", scope="题录核对", allow_pdf=False,
        questions=[research_model.ResearchQuestion(id="q1", question="能否找到指定论文？", expected_evidence="题名")],
    ))

    def verify(context):
        question, = context["questions"]
        reference, = question["references"]
        assert question["expected_evidence"] == "题名"
        assert reference["field"] == "title" and reference["quote"] == TITLE
        return research_model.CoverageVerification(coverage=[{
            "question_id": question["question_id"], "status": "supported", "gap": "", "reason": "题名一致。",
            "reference_ids": [reference["id"]],
        }])

    monkeypatch.setattr(research_model, "verify_coverage", verify)


def test_cnki_availability_for_new_research_follows_saved_sources(tmp_path, monkeypatch, plan):
    def unexpected_fetch(*args):
        pytest.fail("待确认计划访问了知网")

    monkeypatch.setattr(cnki, "fetch_page", unexpected_fetch)
    with TestClient(create_app(tmp_path)) as client:
        def create_draft(**legacy_fields):
            response = client.post("/api/research", json={"request": TITLE, "mode": "plan", **legacy_fields})
            assert response.status_code == 202
            run = _wait(client, response.json()["id"])
            assert run["status"] == "awaiting_plan"
            return run

        config = client.get("/api/config").json()
        assert "cnki" in {source["id"] for source in config["sources"]}
        default_draft = create_draft()
        assert "cnki" not in default_draft["enabled_sources"]
        assert "cnki" not in default_draft["planning"]["required_sources"]

        _set_sources(client, ["cnki"])
        cnki_draft = create_draft()
        assert cnki_draft["enabled_sources"] == ["cnki"]
        assert cnki_draft["planning"]["required_sources"] == ["cnki"]
        assert create_draft(use_cnki=False)["enabled_sources"] == ["cnki"]

        _set_sources(client, ["crossref"])
        disabled_draft = create_draft(use_cnki=True)
        assert disabled_draft["enabled_sources"] == ["crossref"]
        assert "cnki" not in disabled_draft["planning"]["required_sources"]

        response = client.put(f"/api/research/{cnki_draft['id']}/plan", json={
            "revision": cnki_draft["plan_revision"],
            "plan": {**cnki_draft["planning"], "required_sources": []},
        })
        assert response.status_code == 200
        assert response.json()["enabled_sources"] == ["cnki"]
        assert response.json()["planning"]["required_sources"] == ["cnki"]


@pytest.mark.parametrize("interaction", ["cnki_login", "cnki_unconfirmed", "cnki_verification", "cnki_browser"])
def test_cnki_resume_commits_same_query_and_exposes_its_bibliography(tmp_path, monkeypatch, plan, interaction):
    calls, opened = [], []
    refinement = "不同的知网检索词"

    def fetch(query, start_year, end_year, cursor):
        calls.append((query, start_year, end_year, cursor))
        if len(calls) == 1:
            raise sources.SourceError("请在专用 Chrome 处理知网会话。", request_url=GRID, interaction=interaction)
        if query == refinement:
            return sources.Page([], None, GRID, b"{}")
        record = {"provider": "cnki", "source_id": "XDTQ202506002", "url": DETAIL,
                  "title": TITLE, "authors": ["宋梦鹏", "白海燕"], "year": 2025,
                  "venue": "数据分析与知识发现", "kind": "published", "publication_type": "journal-article"}
        return sources.Page([record], None, GRID, b"{}")

    def decide(context):
        screenings, coverage = [], []
        action = {"type": "search", "provider": "cnki", "query": TITLE, "question_ids": ["q1"]}
        if context["candidates"]:
            assert "cnki" in context["available_providers"]
            assert context["remaining"]["metadata_by_source"]["cnki"] == 9
            paper, = context["candidates"]
            assert paper["title"] == TITLE
            observation, = paper["observations"]
            assert observation["field"] == "title" and observation["text"] == TITLE
            screenings.append({"version_id": paper["version_id"], "status": "included", "reason": "题名一致"})
            coverage.append({"question_id": "q1", "status": "supported", "reason": "核对题名", "gap": "",
                             "evidence": [{"observation_id": observation["id"], "quote": TITLE}]})
            action["query"] = refinement
        elif context["latest"]:
            action = {"type": "finish"}
        return research_model.Decision.model_validate({
            "reason": "验证知网题录", "action": action, "screenings": screenings, "coverage": coverage,
        })

    monkeypatch.setattr(cnki, "fetch_page", fetch)
    def open_session():
        opened.append(True)
        return {"status": "active"}

    monkeypatch.setattr(cnki, "open_session", open_session)
    monkeypatch.setattr(research_model, "decide", decide)

    with TestClient(create_app(tmp_path)) as client:
        _set_sources(client, ["crossref", "cnki"])
        response = client.post("/api/research", json={"request": TITLE})
        assert response.status_code == 202
        paused = _wait(client, response.json()["id"])
        run_id = paused["id"]
        assert paused["status"] == "interrupted"
        assert paused["cnki_interaction"] == interaction
        assert paused["requests_used"] == 1
        assert paused["source_request_usage"]["cnki"] == {"used": 1, "budget": 10}
        assert paused["trace"][0]["status"] == interaction
        assert paused["decisions"][0]["status"] == "pending"
        assert calls == [(TITLE, None, None, None)]

    with TestClient(create_app(tmp_path)) as client:
        base = f"/api/runs/{run_id}"
        assert client.get(base).json()["cnki_interaction"] == interaction
        session = client.post("/api/cnki/session")
        assert session.status_code == 200 and opened == [True]
        assert session.json()["status"] == "active"
        assert "中国人民大学" in session.json()["message"]
        assert client.post(f"{base}/resume").status_code == 202
        completed = _wait(client, run_id)
        assert completed["status"] == "completed"
        assert completed["cnki_interaction"] is None
        assert completed["requests_used"] == 2
        assert completed["source_request_usage"]["cnki"] == {"used": 2, "budget": 10}
        assert completed["trace"][0]["id"] == paused["trace"][0]["id"]
        assert completed["trace"][0]["status"] == "succeeded"
        assert completed["trace"][0]["next_cursor"] is None
        assert completed["decisions"][0]["id"] == paused["decisions"][0]["id"]
        assert completed["socm"]["coverage"]["questions"][0]["evidence"][0]["url"] == DETAIL
        assert calls == [(TITLE, None, None, None)] * 2 + [(refinement, None, None, None)]

        work, = completed["works"]
        version, = client.get(f"{base}/works/{work['id']}").json()["versions"]
        assert version["cnki_url"] == DETAIL
        assert version["provenance"]["title"][0]["request_url"] == GRID
        exported = json.loads(client.get(f"{base}/export/jsonl").text)
        assert exported["versions"][0]["provenance"]["title"][0]["provider"] == "cnki"
