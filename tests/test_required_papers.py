import json
from time import monotonic, sleep

from fastapi.testclient import TestClient

from harvester import bibliographic, research_model, research_pdf, sources
from harvester.app import create_app


def _wait(client, task_id):
    deadline = monotonic() + 4
    while monotonic() < deadline:
        state = client.get(f"/api/runs/{task_id}").json()
        if state["status"] not in {"running", "queued"}:
            return state
        sleep(0.01)
    raise AssertionError("Research did not finish or pause for review")


def test_clarification_applies_after_confirmation_and_required_match_survives_topic_filters(tmp_path, monkeypatch):
    title = "Estimating changes with heterogeneous policy timing"
    doi = "10.9999/policy-timing"
    calls = []
    observed = []
    plan = research_model.ResearchPlan.model_validate({
        "goal": "Gather studies about a policy", "scope": "Contemporary applied studies",
        "start_year": 2022, "end_year": 2025,
        "questions": [{"question": "What is the measured effect?", "expected_evidence": "An estimated result"}],
        "required_papers": [{"label": "Lee 2019", "title": title, "authors": ["Lee"], "year": 2019}],
        "clarifications": [{"question": "Which units?", "default_option_id": "cities", "options": [
            {"id": "cities", "label": "Cities only", "assumption": "Include city-level evidence."},
            {"id": "both", "label": "Cities and firms", "assumption": "Include both city and firm evidence."},
        ]}],
    })
    item = {"provider": "crossref", "source_id": doi, "url": f"https://doi.org/{doi}", "title": title,
            "authors": ["Ada Lee"], "year": 2019, "date": "2019-07", "publication_dates": {"issue": "2019-07"},
            "kind": "published", "doi": doi}

    def fetch(provider, query, start_year, end_year, cursor):
        calls.append((provider, query, start_year, end_year, cursor))
        return sources.Page([item] if query == title else [], None, "https://index.example/search", b"{}")

    def decide(context):
        observed.append(context)
        return research_model.Decision.model_validate({
            "reason": "Checked the available evidence.",
            "action": {"type": "search", "provider": "crossref", "query": "policy effects", "question_ids": ["q1"]}
            if context["first_wave_sources"] else {"type": "finish"},
            "screenings": [{"version_id": candidate["version_id"], "status": "excluded", "reason": "Outside empirical scope."}
                           for candidate in context["candidates"]],
        })

    monkeypatch.setattr(research_model, "compile_plan", lambda *args, **kwargs: plan)
    monkeypatch.setattr(research_model, "decide", decide)
    monkeypatch.setattr(sources, "fetch_page", fetch)
    monkeypatch.setattr(research_pdf, "inspect_publisher", lambda version: {"status": "unavailable", "passages": []})
    monkeypatch.setattr(research_pdf, "inspect_pdf", lambda *args, **kwargs: {"status": "unavailable"})
    monkeypatch.setattr(bibliographic, "lookup_doi", lambda doi, **_: sources.Page(
        [item], None, "https://registry.example/works/policy-timing", b"{}"
    ))
    with TestClient(create_app(tmp_path)) as client:
        response = client.post("/api/research", json={"request": "Study policy. Include Lee 2019.", "mode": "normal",
                                                      "enabled_sources": ["crossref"]})
        task_id = response.json()["id"]
        draft = _wait(client, task_id)
        assert draft["status"] == "awaiting_plan" and calls == []
        assert draft["planning"]["clarifications"][0]["id"] == "choice1"
        draft["planning"]["clarifications"][0]["selected_option_id"] = "both"
        route = f"/api/research/{task_id}"
        saved = client.put(route + "/plan", json={"revision": draft["plan_revision"], "plan": draft["planning"]})
        assert saved.status_code == 200
        revision = saved.json()["plan_revision"]
        assert client.post(route + "/start", json={"revision": revision}).status_code == 202
        result = _wait(client, task_id)
        assert result["status"] == "partial"
        assert calls == [("crossref", "policy effects", 2022, 2025, None), ("crossref", title, None, None, None)]
        assert all(turn["confirmed_clarifications"][0]["id"] == "both" for turn in observed)
        row, = result["required_papers"]
        assert row["status"] == "located" and row["matched_doi"] == doi
        work, = result["works"]
        assert work["screening_status"] == "included"
        assert work["bibliographic_verification"]["status"] == "verified"
        exported = json.loads(client.get(f"/api/runs/{task_id}/export/jsonl").text)
        assert exported["versions"][0]["bibliographic_verification"]["status"] == "verified"


def test_model_proposed_doi_without_request_grounding_cannot_be_used_as_known_identity(monkeypatch):
    plan = research_model.ResearchPlan.model_validate({
        "goal": "Find a paper", "scope": "Named references", "questions": [{"question": "What was found?",
                                                                         "expected_evidence": "Tracked evidence"}],
        "required_papers": [{"label": "Lee 2019", "authors": ["Lee"], "doi": "10.9999/guessed"},
                            {"label": "Unknown", "doi": "10.9999/also-guessed"},
                            {"label": "Cited DOI", "doi": "10.9999/real"}],
    })
    monkeypatch.setattr(research_model, "_request_json", lambda *_args, **_kwargs: plan)
    checked = research_model.compile_plan("Find Lee 2019 and 10.9999/real. The appendix mentions 10.9999/guessed-v2.")
    assert [(paper.label, paper.doi) for paper in checked.required_papers] == [("Lee 2019", None),
                                                                              ("Cited DOI", "10.9999/real")]
