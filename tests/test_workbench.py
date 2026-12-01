from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import re
from threading import Event
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient

from harvester import demo, pdfs, sources
from harvester.app import create_app
from harvester.compare_demo import compare
from harvester.engine import run_search, view
from harvester.planner import plan
from harvester.store import Store


def config(**overrides):
    return {
        "topic": demo.DEMO_TOPIC, "mode": "demo", "start_year": 2023, "end_year": 2025,
        "target": 6, "queries": list(demo.DEMO_QUERIES), "strategy": "adaptive",
        "request_budget": 20, **overrides,
    }


def wait_until_done(client, location):
    deadline = monotonic() + 6
    while monotonic() < deadline:
        result = client.get(location).json()
        if result["status"] not in {"running", "queued"}:
            return result
        sleep(0.03)
    raise AssertionError("run did not complete")


def test_workbench_pages_and_relative_imports_use_the_same_asset_revision(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        prefixes = set()
        for page_url in ("/", "/settings"):
            page = client.get(page_url)
            assert page.status_code == 200
            assert page.headers["cache-control"] == "no-cache"
            assets = re.findall(r'"(/static/[0-9a-f]{16}/[^"/]+)"', page.text)
            assert len(assets) >= 2
            prefixes.update(asset.rsplit("/", 1)[0] for asset in assets)
            for asset in assets:
                response = client.get(asset)
                assert response.status_code == 200
                assert response.headers["cache-control"] == "no-cache"

        revision, = prefixes
        module = client.get(f"{revision}/research.js")
        assert module.status_code == 200
        revalidated = client.get(f"{revision}/research.js", headers={"If-None-Match": module.headers["etag"]})
        assert revalidated.status_code == 304
        assert revalidated.headers["cache-control"] == "no-cache"


def test_legacy_run_retains_versions_and_pdf_exports(tmp_path):
    store = Store(tmp_path)
    run_id = store.create(config())
    run_search(store, run_id)
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        assert client.post("/api/plan", json={"topic": demo.DEMO_TOPIC, "mode": "demo"}).status_code == 422
        assert client.post("/api/runs", json=config()).status_code == 422
        assert client.get("/api/runs").json() == {"runs": []}
        run_url = f"/api/runs/{run_id}"
        result = client.get(run_url).json()
        assert result["status"] == "completed"
        assert result["requests_used"] == 4
        assert [(row["year"], row["count"]) for row in result["coverage"]] == [(2025, 2), (2024, 2), (2023, 2)]
        assert [row["start_year"] for row in result["trace"]] == [2023, 2023, 2024, 2023]
        duplicates = [work for work in result["works"] if work["possible_duplicate"]]
        assert len(duplicates) == 2
        assert duplicates[0]["id"] != duplicates[1]["id"]
        assert duplicates[0]["possible_duplicate_group"] == duplicates[1]["possible_duplicate_group"]
        assert {work["id"] for work in result["works"] if "possible_duplicate_group" in work} == {
            work["id"] for work in duplicates
        }
        for duplicate in duplicates:
            entry = client.get(f"{run_url}/works/{duplicate['id']}").json()
            assert entry["work"]["id"] == duplicate["id"]
            assert entry["versions"][0]["title"] == duplicate["title"]
        work_id = next(work["id"] for work in result["works"] if work["versions_count"] == 2)
        detail = client.get(f"{run_url}/works/{work_id}").json()
        published, preprint = detail["versions"]
        assert [published["kind"], preprint["kind"]] == ["published", "preprint"]
        assert len(published["provenance"]["doi"]) == 2
        assert published["doi"] == "10.5555/demo-semantic-boundaries"
        assert preprint["provenance"]["abstract"][0]["request_url"].startswith("fixture:")
        pdf_endpoint = f"{run_url}/versions/{preprint['id']}/pdf"
        assert client.get(pdf_endpoint).status_code == 404
        downloaded = client.post(pdf_endpoint).json()
        assert downloaded["status"] == "downloaded"
        response = client.get(downloaded["download_url"])
        assert response.content.startswith(b"%PDF-")
        assert downloaded["hash"] == hashlib.sha256(response.content).hexdigest()
        assert client.post(pdf_endpoint).json() == downloaded
        rows = [json.loads(line) for line in client.get(f"{run_url}/export/jsonl").text.splitlines()]
        assert all(row["mode"] == "demo" for row in rows)
        assert {work["id"] for work in duplicates} <= {row["id"] for row in rows}
        assert len(next(row for row in rows if row["id"] == work_id)["versions"]) == 2
        bib = client.get(f"{run_url}/export/bibtex")
        assert bib.text.startswith("% Synthetic offline demonstration data.")
        assert bib.text.count("\n@") == 6
        assert "demo-semantic-boundaries" in bib.text.lower()


@pytest.fixture
def live_pdf_work(tmp_path):
    store = Store(tmp_path)
    title = "Evaluation of public retrieval benchmarks"
    doi = "10.5555/pdf-workbench"
    landing = f"https://doi.org/{doi}"
    run_id = store.create({
        "workflow": "research", "mode": "live", "interaction_mode": "normal", "request": title, "topic": title,
        "enabled_sources": ["crossref"], "model": "fixture", "request_budget": 1, "model_budget": 2, "pdf_budget": 1,
    })
    attempt = store.reserve(run_id, {"provider": "crossref", "query": title, "start_year": None, "end_year": None,
                                     "cursor": None, "reason": "fixture"}, 1)
    record = {"provider": "crossref", "source_id": doi, "doi": doi, "url": landing, "request_url": landing,
              "title": title, "year": 2025, "kind": "published"}
    store.commit(attempt, sources.Page([record], None, landing, b"{}"), [record], 1)
    store.finish(run_id, "completed", "fixture")

    run_url = f"/api/runs/{run_id}"
    with TestClient(create_app(tmp_path)) as client:
        work, = client.get(run_url).json()["works"]
        work_url = f"{run_url}/works/{work['id']}"
        version, = client.get(work_url).json()["versions"]
    return f"{run_url}/versions/{version['id']}/pdf", work_url, record


def test_pdf_with_fallback_prefers_a_cached_licensed_copy(tmp_path, monkeypatch, live_pdf_work):
    endpoint, work_url, record = live_pdf_work
    url = "https://repo.example/licensed.pdf"
    content = b"%PDF-1.4\nlicensed fixture"
    calls = []

    def fetch(version, email):
        calls.append(version["doi"])
        return pdfs.PdfResult("downloaded", url, "publishedVersion", "cc-by", content=content)

    def lookup(*_):
        pytest.fail("A cached licensed PDF must not require direct-link probing")

    monkeypatch.setattr(pdfs, "fetch_pdf", fetch)
    monkeypatch.setattr(pdfs, "resolve_pdf_link", lookup)

    with TestClient(create_app(tmp_path)) as client:
        response = client.post(endpoint, params={"fallback": "true"})
        assert response.status_code == 200, response.text
        saved = response.json()
        assert saved["status"] == "downloaded"
        assert saved["download_url"] == endpoint
        assert saved["hash"] == hashlib.sha256(content).hexdigest()
        assert (saved["direct_pdf_url"], saved["direct_pdf_version"], saved["direct_pdf_license"]) == (
            url, "publishedVersion", "cc-by",
        )
        downloaded = client.get(endpoint)
        assert downloaded.status_code == 200 and downloaded.content == content
        assert downloaded.headers["content-type"] == "application/pdf"
        assert client.post(endpoint, params={"fallback": "true"}).json() == saved
        version, = client.get(work_url).json()["versions"]
        assert version["pdf"] == saved
        assert calls == [record["doi"]]


def test_pdf_with_fallback_persists_verified_direct_link_without_caching(tmp_path, monkeypatch, live_pdf_work):
    endpoint, work_url, record = live_pdf_work
    direct_url = "https://repo.example/accepted.pdf"
    attempts = []

    def fetch(version, email):
        attempts.append(("cache", version["doi"]))
        return pdfs.PdfResult("link_only", record["url"], "", "", detail="Open license unconfirmed")

    def lookup(version, email):
        attempts.append(("direct", version["doi"]))
        return pdfs.PdfResult("available", direct_url, "acceptedVersion", "", detail="Verified PDF header")

    monkeypatch.setattr(pdfs, "fetch_pdf", fetch)
    monkeypatch.setattr(pdfs, "resolve_pdf_link", lookup)

    with TestClient(create_app(tmp_path)) as client:
        response = client.post(endpoint, params={"fallback": "true"})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "link_only" and result["source"] == record["url"]
        assert result["detail"] == "Open license unconfirmed" and result["lookup_detail"] == "Verified PDF header"
        assert (result["direct_pdf_url"], result["direct_pdf_version"], result["direct_pdf_license"]) == (
            direct_url, "acceptedVersion", "",
        )
        assert result["download_url"] is None and result["hash"] is None
        assert attempts == [("cache", record["doi"]), ("direct", record["doi"])]

    with TestClient(create_app(tmp_path)) as client:
        version, = client.get(work_url).json()["versions"]
        assert version["pdf"]["direct_pdf_url"] == direct_url
        assert version["pdf"]["direct_pdf_version"] == "acceptedVersion"
        assert version["pdf"]["direct_pdf_license"] == ""
        assert client.get(endpoint).status_code == 404
        assert not list((tmp_path / "pdfs").rglob("*.pdf"))
        assert client.post(endpoint, params={"fallback": "true"}).json()["direct_pdf_url"] == direct_url
        assert [attempt[0] for attempt in attempts].count("direct") == 1


@pytest.mark.parametrize("fallback", [False, True])
def test_pdf_unavailable_preserves_landing_page_and_cache_only_behavior(
    tmp_path, monkeypatch, live_pdf_work, fallback,
):
    endpoint, work_url, record = live_pdf_work
    lookups = []

    def lookup(version, email):
        lookups.append(version["doi"])
        return pdfs.PdfResult("failed", "", "", "", detail="Candidate responded with HTML")

    monkeypatch.setattr(pdfs, "fetch_pdf", lambda *_: pdfs.PdfResult(
        "link_only", record["url"], "", "", detail="Open license unconfirmed",
    ))
    monkeypatch.setattr(pdfs, "resolve_pdf_link", lookup)

    with TestClient(create_app(tmp_path)) as client:
        response = client.post(endpoint, params={"fallback": "true"} if fallback else {})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "link_only"
        assert result["source"] == record["url"]
        assert result["detail"] == "Open license unconfirmed"
        assert result["download_url"] is None and not result.get("direct_pdf_url")
        if fallback:
            assert lookups == [record["doi"]]
            assert result["lookup_detail"] == "Candidate responded with HTML"
        else:
            assert not lookups and not result.get("lookup_detail")
        assert client.get(endpoint).status_code == 404
        version, = client.get(work_url).json()["versions"]
        assert version["pdf"]["source"] == record["url"]
        assert not version["pdf"].get("direct_pdf_url")


def test_comparison_uses_identical_budget():
    fixed, adaptive = compare()
    assert fixed["requests_used"] == adaptive["requests_used"] == 4
    assert [year["count"] for year in fixed["coverage"]] == [4, 0, 0]
    assert [year["count"] for year in adaptive["coverage"]] == [2, 2, 2]


def test_resume_keeps_completed_page(tmp_path):
    store = Store(tmp_path)
    run_id = store.create(config())
    request = dict(provider="arxiv", query=demo.DEMO_QUERIES[0], start_year=2023,
                   end_year=2025, cursor=None, reason="first")
    attempt = store.reserve(run_id, request, 20)
    page = demo.fetch_page("arxiv", demo.DEMO_QUERIES[0], 2023, 2025)
    rows = [{**row, "request_url": page.request_url} for row in page.records]
    store.commit(attempt, page, rows, 2)
    store.transition(run_id, "queued", "running")
    with TestClient(create_app(tmp_path)) as client:
        endpoint = f"/api/runs/{run_id}"
        assert client.get(endpoint).json()["status"] == "interrupted"
        assert client.post(endpoint + "/resume").status_code == 202
        result = wait_until_done(client, endpoint)
        assert result["status"] == "completed"
        assert result["requests_used"] == 4
        assert result["trace"][0]["reason"] == "first"


def test_shutdown_preserves_offset_and_arxiv_revisions(tmp_path, monkeypatch):
    stopping = Event()
    real_fetch = demo.fetch_page

    def stop_after_page(provider, query, start, end, cursor):
        page = real_fetch(provider, query, start, end, cursor)
        if provider == "crossref" and cursor is None:
            stopping.set()
        return page

    monkeypatch.setattr(demo, "fetch_page", stop_after_page)
    store = Store(tmp_path)
    run_id = store.create(config(strategy="fixed", queries=list(demo.DEMO_QUERIES[:1])))
    run_search(store, run_id, stopping)
    run, attempts, *_ = store.inspect(run_id)
    assert run["status"] == "interrupted"
    assert [row["next_cursor"] for row in attempts] == ["1", "1"]
    assert store.transition(run_id, "interrupted", "queued")
    run_search(store, run_id)
    result = view(*store.inspect(run_id))
    assert [(step["provider"], step["cursor"]) for step in result["trace"]] == [
        ("arxiv", None), ("crossref", None), ("arxiv", "1"), ("crossref", "1"),
    ]
    work = next(work for work in result["works"] if work["arxiv_id"] == "2502.99991")
    assert work["versions_count"] == 3


def test_retry_and_failed_source_keep_other_results(tmp_path, monkeypatch):
    monkeypatch.setattr("harvester.engine.sleep", lambda seconds: None)
    calls = Counter()

    def fetch(provider, query, start, end, cursor):
        calls[provider] += 1
        if provider == "crossref":
            raise sources.SourceError("HTTP 429", retryable=True, retry_after=0)
        return demo.fetch_page(provider, query, start, end, cursor)

    monkeypatch.setattr(sources, "fetch_page", fetch)
    store = Store(tmp_path)
    run_id = store.create(config(mode="live", request_budget=6))
    run_search(store, run_id)
    result = view(*store.inspect(run_id))
    assert [attempt["status"] for attempt in result["trace"]][:4] == [
        "succeeded", "retrying", "failed", "succeeded",
    ]
    assert result["works"]
    assert calls["crossref"] == 2


def test_unknown_license_and_non_pdf(monkeypatch):
    record = {
        "provider": "arxiv", "arxiv_id": "2502.99991", "arxiv_version": "v2",
        "pdf_url": "https://arxiv.org/pdf/2502.99991v2",
    }
    monkeypatch.setattr(pdfs, "_arxiv_license", lambda *args: "")
    result = pdfs.fetch_pdf(record)
    assert result.status == "link_only" and result.content is None
    monkeypatch.setattr(pdfs, "_arxiv_license", lambda *args: "cc-by")
    monkeypatch.setattr(pdfs, "_public_ip", lambda host: "93.184.215.14")

    def handler(request):
        return httpx.Response(200, content=b"<html>landing page</html>")

    original_client = httpx.Client
    monkeypatch.setattr(pdfs.httpx, "Client", lambda **kwargs: original_client(transport=httpx.MockTransport(handler), **kwargs))
    result = pdfs.fetch_pdf(record)
    assert result.status == "failed" and "不是 PDF" in result.detail
    assert result.content is None


def test_arxiv_pdf_redirect_cannot_change_version(monkeypatch):
    record = {
        "provider": "arxiv", "arxiv_id": "2502.99991", "arxiv_version": "v2",
        "pdf_url": "https://arxiv.org/pdf/2502.99991v2",
    }
    monkeypatch.setattr(pdfs, "_arxiv_license", lambda *args: "cc-by")
    monkeypatch.setattr(pdfs, "_public_ip", lambda host: "93.184.215.14")
    original_client = httpx.Client
    requests = []

    def redirect(request):
        requests.append(request.url.path)
        return httpx.Response(302, headers={"Location": "/pdf/2502.99991v3"})

    monkeypatch.setattr(pdfs.httpx, "Client", lambda **kwargs: original_client(transport=httpx.MockTransport(redirect), **kwargs))
    result = pdfs.fetch_pdf(record)
    assert result.status == "failed" and "版本" in result.detail
    assert result.content is None
    assert requests == ["/pdf/2502.99991v2"]


def test_unpaywall_requires_document_version(monkeypatch):
    record = {"provider": "crossref", "doi": "10.5555/example", "url": "https://doi.org/10.5555/example"}
    location = {"url_for_pdf": "https://papers.example.org/article.pdf", "license": "cc-by"}
    payload = {"doi": record["doi"], "is_oa": True, "best_oa_location": location}
    monkeypatch.setattr(pdfs, "_read_metadata", lambda *args: ("", json.dumps(payload).encode()))
    monkeypatch.setattr(pdfs, "_read_openalex", lambda *_args, **_kwargs: ("", b'{"doi":"10.5555/example"}'))
    monkeypatch.setattr(pdfs, "_read_public_pdf", lambda url, arxiv_id: (url, b"%PDF-sample"))
    result = pdfs.fetch_pdf(record, "contact@example.org")
    assert result.status == "link_only" and result.content is None
    location["version"] = "acceptedVersion"
    result = pdfs.fetch_pdf(record, "contact@example.org")
    assert result.status == "downloaded" and result.version == "acceptedVersion"


def test_arxiv_public_direct_link_does_not_require_cache_license(monkeypatch):
    url = "https://arxiv.org/pdf/2502.99991v2"
    record = {"provider": "arxiv", "arxiv_id": "2502.99991", "arxiv_version": "v2", "pdf_url": url}
    monkeypatch.setattr(pdfs, "_arxiv_license", lambda *args: "")
    monkeypatch.setattr(pdfs, "_public_ip", lambda host: "93.184.215.14")
    original_client = httpx.Client

    def pdf_header(request):
        assert request.headers["range"] == "bytes=0-4"
        return httpx.Response(206, content=b"%PDF-")

    monkeypatch.setattr(pdfs.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(pdf_header), **kwargs))
    result = pdfs.resolve_pdf_link(record)
    assert (result.status, result.source, result.version, result.content) == ("available", url, "v2", None)
    assert pdfs.fetch_pdf(record).status == "link_only"


def test_public_doi_link_skips_html_and_uses_authenticated_openalex_pdf_candidate(monkeypatch):
    doi = "10.5555/example"
    record = {"provider": "crossref", "doi": doi, "url": "https://doi.org/" + doi,
              "pdf_candidates": [{"url": "https://publisher.example/landing.pdf", "version": "publishedVersion"}]}
    url = "https://repo.example/paper"
    body = {"doi": "https://doi.org/" + doi, "best_oa_location": {"pdf_url": url, "version": "acceptedVersion",
                                                                "license": "cc-by"}}
    monkeypatch.setattr(pdfs, "_public_ip", lambda host: "93.184.215.14")
    key = "fake-openalex-key"
    monkeypatch.setenv("OPENALEX_API_KEY", key)
    original_client = httpx.Client
    scanned = []
    openalex_calls = []
    metadata_status = 200

    def serve_metadata(request):
        assert request.url.host == "api.openalex.org"
        assert request.url.path == "/works/https://doi.org/" + doi
        assert request.url.params["select"] == "doi,best_oa_location,locations"
        assert request.headers["authorization"] == f"Bearer {key}"
        assert key not in str(request.url)
        openalex_calls.append(request.url)
        return httpx.Response(metadata_status, json=body)

    @contextmanager
    def metadata_stream(method, url, **options):
        with original_client(transport=httpx.MockTransport(serve_metadata)) as client:
            with client.stream(method, url, **options) as response:
                yield response

    def serve(request):
        assert "authorization" not in request.headers
        scanned.append(request.headers["host"])
        return httpx.Response(200, content=b"%PDF-test" if request.headers["host"] == "repo.example"
                              else b"<html>Access required</html>")

    monkeypatch.setattr(sources.httpx, "stream", metadata_stream)
    monkeypatch.setattr(pdfs.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(serve), **kwargs))
    result = pdfs.resolve_pdf_link(record)
    assert (result.status, result.source, result.version, result.license) == ("available", url, "acceptedVersion", "cc-by")
    assert scanned == ["publisher.example", "repo.example"]
    cached = pdfs.fetch_pdf(record)
    assert cached.status == "downloaded" and cached.content == b"%PDF-test"
    assert len(openalex_calls) == 2 and key not in repr(cached)
    metadata_status = 401
    with pytest.raises(sources.SourceError, match="HTTP 401") as caught:
        pdfs._openalex_locations(doi)
    assert key not in caught.value.request_url and key not in str(caught.value)


def test_europe_pmc_pdf_does_not_require_a_doi(monkeypatch):
    url = "https://europepmc.org/articles/PMC1234567?pdf=render"
    field = "europepmc_pdf_candidates"
    location = {"url": url, "version": "acceptedVersion", "license": "cc by"}
    record = {"provider": "europepmc", "url": "https://europepmc.org/article/PMC/PMC1234567",
              "provenance": {field: [{"provider": "europepmc", "value": [location]}]}}
    monkeypatch.setattr(pdfs, "_read_public_pdf", lambda url, arxiv_id="", *, probe=False: (
        url, b"%PDF-" if probe else b"%PDF-test",
    ))
    link = pdfs.resolve_pdf_link(record)
    assert (link.status, link.source, link.version, link.license) == ("available", url, "acceptedVersion", "cc-by")
    cached = pdfs.fetch_pdf(record)
    assert cached.status == "downloaded" and cached.content == b"%PDF-test"
    location["license"] = "cc by nc"
    assert pdfs.resolve_pdf_link(record).status == "available"
    assert pdfs.fetch_pdf(record).status == "link_only"


def test_crossref_filters_loose_match_and_honors_long_cooldown(tmp_path, monkeypatch):
    calls = Counter()

    def fetch(provider, query, start, end, cursor):
        calls[provider] += 1
        page = demo.fetch_page(provider, query, start, end, cursor)
        if provider != "crossref":
            return page
        if calls[provider] == 1:
            record = {**page.records[0], "title": "A study of particle flow", "abstract": ""}
            return sources.Page([record], page.next_cursor, page.request_url, page.raw)
        raise sources.SourceError("HTTP 429", retryable=True, retry_after=45)

    monkeypatch.setattr(sources, "fetch_page", fetch)
    store = Store(tmp_path)
    run_id = store.create(config(mode="live", target=12))
    run_search(store, run_id)
    result = view(*store.inspect(run_id))
    assert result["trace"][1]["added"] == 0
    assert "匹配不足" in result["trace"][1]["detail"]
    assert any(row["status"] == "rate_limited" for row in result["trace"])
    assert calls["crossref"] == 2
    assert calls["arxiv"] > 2


def test_model_invalid_json_falls_back(monkeypatch):
    monkeypatch.setenv("HARVESTER_MODEL", "test-model")
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(
        200, request=httpx.Request("POST", "https://example.invalid"), json={
            "choices": [{"message": {"content": "not JSON"}}],
        },
    ))
    assert plan("检索增强生成", "live")["queries"] == ["检索增强生成"]
