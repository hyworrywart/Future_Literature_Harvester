import json
import sqlite3

import httpx
from fastapi.testclient import TestClient

from harvester import demo, planner, sources
from harvester.app import create_app
from harvester.store import Store


def test_deepseek_plan_is_validated_and_reused_at_start(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    requests = []

    def respond(url, **kwargs):
        requests.append(json.loads(kwargs["json"]["messages"][-1]["content"]))
        assert url == "https://api.deepseek.com/chat/completions"
        assert kwargs["headers"] == {"Authorization": "Bearer test-key"}
        assert kwargs["json"]["response_format"] == {"type": "json_object"}
        assert kwargs["json"]["model"] == "deepseek-flash"
        payload = {
            "need": {
                "summary": "研究文献分块", "scope": ["文献题录"],
                "questions": [{"label": "语义边界", "question": "如何识别边界？", "terms": ["semantic boundaries"]}],
            },
            "queries": list(demo.DEMO_QUERIES),
        }
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": json.dumps(payload)}}],
        })

    monkeypatch.setattr(planner.httpx, "post", respond)
    monkeypatch.setattr(sources, "fetch_page", demo.fetch_page)
    context = {"topic": "文献分块", "mode": "live", "start_year": 2023, "end_year": 2025, "target": 6}
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/api/config").json()["planning"] == {"provider": "deepseek", "model": "deepseek-flash"}
        preview = client.post("/api/plan", json=context).json()
        assert preview["origin"] == "deepseek" and len(preview["id"]) == 32
        assert preview["need"]["questions"][0]["id"] == "q1"
        assert "test-key" not in json.dumps(preview)
        assert client.post("/api/runs", json={**context, "target": 5, "plan_id": preview["id"]}).status_code == 409
        queries = [demo.DEMO_QUERIES[0], "semantic document segmentation"]
        response = client.post("/api/runs", json={**context, "plan_id": preview["id"], "queries": queries})
        assert response.status_code == 202
        run = response.json()
        assert run["planning"]["id"] == preview["id"]
        assert run["planning"]["need"] == preview["need"]
        assert run["planning"]["queries"] == queries == run["queries"]
        assert run["socm"]["coverage"]["facets"] == preview["need"]["questions"]
    assert requests == [{"topic": "文献分块", "start_year": 2023, "end_year": 2025, "target": 6}]


def test_older_db_keeps_attempts_when_coverage_snapshots_are_added(tmp_path):
    with sqlite3.connect(tmp_path / "harvest.sqlite3") as connection:
        connection.executescript("""
            CREATE TABLE attempts (
                id INTEGER PRIMARY KEY, run_id TEXT, provider TEXT, query TEXT,
                start_year INTEGER, end_year INTEGER, cursor TEXT, reason TEXT,
                status TEXT, detail TEXT, request_url TEXT, next_cursor TEXT,
                raw BLOB, added INTEGER
            );
            INSERT INTO attempts VALUES (1, 'old-run', 'arxiv', 'topic', 2024, 2025,
                NULL, 'old reason', 'succeeded', '', '', '10', NULL, 2);
        """)
    store = Store(tmp_path)
    with store.connection() as connection:
        row = connection.execute("SELECT reason,next_cursor,coverage_after FROM attempts WHERE id=1").fetchone()
    assert tuple(row) == ("old reason", "10", None)


def test_arxiv_matches_model_keywords_without_requiring_one_contiguous_phrase():
    query = sources._arxiv_query('chunking "retrieval augmented generation"', 2024, 2025)
    assert query == ('(all:"chunking" AND all:"retrieval augmented generation") '
                     'AND submittedDate:[202401010000 TO 202512312359]')
