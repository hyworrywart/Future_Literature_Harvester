from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from threading import Barrier

import httpx
import pytest

from harvester import catalog, pdfs, sources


@pytest.fixture(autouse=True)
def no_host_openalex_keychain(monkeypatch):
    monkeypatch.setattr(sources.settings, "_keychain_openalex_key", lambda: "")


def set_search_response(monkeypatch, payload):
    calls = []
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)

    def read(url, params):
        calls.append((url, params))
        return url, raw

    monkeypatch.setattr(sources, "_read_metadata", read)
    return calls, raw


def test_openalex_open_abstract_basic_paging_and_canonical_doi(monkeypatch):
    item = {
        "id": "https://openalex.org/W42", "doi": "https://doi.org/10.9999/Final",
        "display_name": "Evaluating retrieval", "publication_year": 2024, "publication_date": "2024-01-15",
        "type": "conference-paper", "authorships": [{"author": {"display_name": "Ada Scholar"}}],
        "primary_location": {"source": {"display_name": "ACL"}},
        "abstract_inverted_index": {"works": [2], "Retrieval": [0], "also": [1]},
        "locations": [{"landing_page_url": "https://arxiv.org/abs/2401.01234v2"}],
        "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/123/"},
        "cited_by_count": 0,
    }
    calls, raw = set_search_response(monkeypatch, {"meta": {"count": 31}, "results": [item] * sources.PAGE_SIZE})

    page = sources.fetch_page("openalex", "retrieval", 2023, 2024, "2")

    assert calls[0][0] == sources.OPENALEX_API
    assert calls[0][1]["page"] == 2
    assert calls[0][1]["filter"] == "from_publication_date:2023-01-01,to_publication_date:2024-12-31"
    assert page.next_cursor == "3"
    assert page.raw == raw
    assert page.records[0]["abstract"] == "Retrieval also works"
    assert page.records[0]["authors"] == ["Ada Scholar"]
    assert page.records[0]["pmid"] == "123"
    assert page.records[0]["arxiv_id"] == ""
    assert catalog.identity(page.records[0]) == "doi:10.9999/final"
    assert page.records[0]["openalex_citation"]["count"] == 0


def test_openalex_citation_lookup_matches_identifiers_and_preserves_missing_values(monkeypatch):
    calls, _ = set_search_response(monkeypatch, {"meta": {"count": 4}, "results": [
        {"id": "W1", "doi": "https://doi.org/10.9999/known", "cited_by_count": 0},
        {"id": "W2", "doi": "https://doi.org/10.9999/ambiguous", "cited_by_count": 50},
        {"id": "W3", "doi": "https://doi.org/10.9999/ambiguous", "cited_by_count": 50},
        {"id": "W4", "doi": "https://doi.org/10.9999/another", "cited_by_count": 100},
    ]})
    targets = [{"version_id": key, "doi": f"10.9999/{key}"} for key in ("known", "ambiguous", "missing")]
    result = sources.fetch_openalex_citation_metrics(targets, max_requests=1)

    assert calls[0][1]["filter"] == "doi:10.9999/known|10.9999/ambiguous|10.9999/missing"
    assert result["requests_used"] == 1
    assert result["attempted_version_ids"] == ["known", "ambiguous", "missing"]
    assert set(result["metrics"]) == {"known"}
    assert result["metrics"]["known"]["count"] == 0


@pytest.fixture
def openalex_clock(monkeypatch):
    class Clock:
        now = 1_000.0

        def monotonic(self):
            return self.now

        def sleep(self, delay):
            self.now += delay

    clock = Clock()
    monkeypatch.setattr(sources, "time", clock)
    monkeypatch.setattr(sources, "_openalex_cooldown_until", 0.0)
    monkeypatch.setattr(sources, "_openalex_pause_reason", "")
    monkeypatch.setattr(sources, "_openalex_credential_id", b"")
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    return clock


def _mock_metadata_transport(monkeypatch, handle):
    @contextmanager
    def stream(method, url, **options):
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            with client.stream(method, url, **options) as response:
                yield response

    monkeypatch.setattr(sources.httpx, "stream", stream)


def test_openalex_allows_concurrent_healthy_search_citations_and_pdf_resolution(monkeypatch, openalex_clock):
    calls = []
    requests_in_flight = Barrier(3, timeout=3)
    doi = "10.9999/openalex-pacing"
    pdf_url = "https://publisher.example/paper.pdf"
    paper = {"id": "W42", "doi": doi, "display_name": "Concurrent test paper", "cited_by_count": 10}
    key = "test-authenticated-openalex-key"

    def respond(request):
        assert request.url.host == "api.openalex.org" and request.headers["Authorization"] == f"Bearer {key}"
        if request.url.path != "/works":
            call = "pdf"
            payload = {**paper, "best_oa_location": {"pdf_url": pdf_url, "license": "cc-by",
                                                      "version": "publishedVersion"}}
        else:
            call = "search" if request.url.params.get("search") else "citation"
            payload = {"results": [paper]}
        calls.append((call, openalex_clock.monotonic()))
        requests_in_flight.wait()
        return httpx.Response(200, json=payload)

    monkeypatch.setenv("OPENALEX_API_KEY", key)
    _mock_metadata_transport(monkeypatch, respond)
    with ThreadPoolExecutor(max_workers=3) as workers:
        search = workers.submit(sources.fetch_page, "openalex", "concurrent search", None, None)
        metrics = workers.submit(sources.fetch_openalex_citation_metrics, [{"version_id": "v1", "doi": doi}])
        locations = workers.submit(pdfs._openalex_locations, doi)
        assert search.result(timeout=4).records[0]["title"] == paper["display_name"]
        assert metrics.result(timeout=4)["metrics"]["v1"]["count"] == 10
        assert locations.result(timeout=4)[0].url == pdf_url

    assert sorted(calls) == [("citation", 1_000.0), ("pdf", 1_000.0), ("search", 1_000.0)]


@pytest.mark.parametrize(("retry_after", "expected_seconds"), [("0", 0.0), ("4", 4.0), (None, 8.0)])
def test_openalex_429_propagates_without_retry_and_cools_down_the_next_call(
    monkeypatch, openalex_clock, retry_after, expected_seconds,
):
    calls = []

    def respond(request):
        calls.append(openalex_clock.monotonic())
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": retry_after} if retry_after is not None else {})
        return httpx.Response(200, json={"results": []})

    _mock_metadata_transport(monkeypatch, respond)
    with pytest.raises(sources.SourceError) as first:
        sources.fetch_page("openalex", "first query", None, None)
    assert first.value.status_code == 429 and first.value.retry_after == expected_seconds
    assert calls == [1_000.0] and openalex_clock.monotonic() == 1_000.0

    assert sources.fetch_page("openalex", "follow-up query", None, None).records == []
    assert calls == [1_000.0, 1_000.0 + expected_seconds]


def test_openalex_long_cooldown_fails_fast_without_blocking_other_sources(monkeypatch, openalex_clock):
    calls = []

    def respond(request):
        host = request.url.host
        calls.append((host, openalex_clock.monotonic()))
        if len(calls) == 1:
            assert host == "api.openalex.org"
            return httpx.Response(429, headers={"Retry-After": "120"})
        if host == "api.crossref.org":
            return httpx.Response(200, json={"status": "ok", "message": {"items": []}})
        return httpx.Response(200, json={"results": []})

    _mock_metadata_transport(monkeypatch, respond)
    with pytest.raises(sources.SourceError) as first:
        sources.fetch_page("openalex", "first query", None, None)
    assert first.value.status_code == 429 and first.value.retry_after == 120

    with pytest.raises(sources.SourceError) as skipped:
        pdfs._openalex_locations("10.9999/openalex-pacing")
    assert skipped.value.status_code == 429 and skipped.value.rate_limited
    assert calls == [("api.openalex.org", 1_000.0)] and openalex_clock.monotonic() == 1_000.0

    assert sources.fetch_page("crossref", "different index", None, None).records == []
    assert calls[-1] == ("api.crossref.org", 1_000.0)
    openalex_clock.now += 120
    assert sources.fetch_page("openalex", "after cooldown", None, None).records == []
    assert calls[-1] == ("api.openalex.org", 1_120.0)


def test_openalex_daily_budget_uses_explicit_reason_even_when_credits_remain(monkeypatch, openalex_clock):
    calls = []

    def respond(request):
        calls.append(request.url)
        return httpx.Response(429, headers={
            "Retry-After": "56632", "X-RateLimit-Reset": "56632", "X-RateLimit-Remaining": "5",
        }, json={"reason": "daily_budget", "error": "Rate limit exceeded"})

    _mock_metadata_transport(monkeypatch, respond)
    with pytest.raises(sources.SourceError, match="OpenAlex 当日额度已用完") as returned:
        sources.fetch_page("openalex", "first query", None, None)
    assert returned.value.rate_limited and returned.value.status_code == 429
    assert returned.value.retry_after == 56_632

    with pytest.raises(sources.SourceError, match="OpenAlex 当日额度已用完") as skipped:
        pdfs._openalex_locations("10.9999/openalex-pacing")
    assert skipped.value.rate_limited and len(calls) == 1 and openalex_clock.monotonic() == 1_000.0


def test_openalex_authenticated_request_gets_its_own_budget_after_anonymous_exhaustion(monkeypatch, openalex_clock):
    calls = []
    key = "test-openalex-credential"

    def respond(request):
        assert key not in str(request.url)
        authorization = request.headers.get("Authorization")
        calls.append((authorization, openalex_clock.monotonic()))
        if authorization is None:
            return httpx.Response(429, headers={"Retry-After": "3600"}, json={"reason": "daily_budget"})
        assert authorization == f"Bearer {key}"
        return httpx.Response(200, json={"results": []})

    _mock_metadata_transport(monkeypatch, respond)
    with pytest.raises(sources.SourceError, match="OpenAlex 当日额度已用完"):
        sources.fetch_page("openalex", "before sign-in", None, None)
    monkeypatch.setenv("OPENALEX_API_KEY", key)
    page = sources.fetch_page("openalex", "authenticated search", None, None)
    assert page.records == [] and key not in page.request_url
    assert calls == [(None, 1_000.0), (f"Bearer {key}", 1_000.0)]


def test_europepmc_version_evidence_uses_supplied_cursor_and_year_filter(monkeypatch):
    item = {"source": "PPR", "id": "PPR42", "doi": "10.48550/arxiv.2401.01234v2",
            "title": "New method", "pubYear": "2024", "firstPublicationDate": "2024-01-01",
            "abstractText": "<p>We tested the method.</p><p>Results follow.</p>",
            "authorList": {"author": [{"fullName": "Researcher A"}]}, "pubTypeList": {"pubType": ["preprint"]}}
    calls, _ = set_search_response(monkeypatch, {"hitCount": 51, "nextCursorMark": "plus/+==",
                                                "resultList": {"result": [item] * sources.PAGE_SIZE}})

    page = sources.fetch_page("europepmc", "clinical retrieval", 2024, None, "previous/+==")

    assert calls[0][0] == sources.EUROPEPMC_API
    assert calls[0][1]["query"] == "(clinical retrieval) AND PUB_YEAR:[2024 TO *]"
    assert calls[0][1]["cursorMark"] == "previous/+=="
    assert page.next_cursor == "plus/+=="
    assert catalog.identity(page.records[0]) == "arxiv:2401.01234v2"
    assert page.records[0]["url"] == "https://europepmc.org/article/PPR/PPR42"
    assert page.records[0]["abstract"] == "We tested the method. Results follow."
    assert page.records[0]["kind"] == "preprint"


def test_europepmc_keeps_the_reported_licensed_pdf_bound_to_its_version(monkeypatch):
    pdf = "https://europepmc.org/articles/PMC13801249?pdf=render"
    preprint = ("https://europepmc.org/api/fulltextRepo?pprId=PPR42&type=FILE"
                "&fileName=EMS42-pdf.pdf&mimeType=application/pdf")
    match = {"availabilityCode": "OA", "documentStyle": "pdf", "site": "Europe_PMC", "url": pdf}
    item = {"source": "MED", "id": "43088384", "title": "Published paper", "pmcid": "PMC13801249",
            "authMan": "N", "license": "cc by", "fullTextUrlList": {"fullTextUrl": [
                match, {**match, "documentStyle": "html"}, {**match, "availabilityCode": "F"},
                {**match, "url": "https://europepmc.org/articles/PMC987654?pdf=render"},
            ]}}
    preprint_item = {"source": "PPR", "id": "PPR42", "title": "Preprint with a distinct PDF", "license": "cc by-sa",
                     "fullTextUrlList": {"fullTextUrl": [{**match, "url": preprint}]}}
    set_search_response(monkeypatch, {"hitCount": 4, "resultList": {"result": [
        item, {**item, "authMan": "Y"}, {**item, "license": ""}, preprint_item,
    ]}})

    published, accepted, unlicensed, submitted = sources.fetch_page("europepmc", "paper", None, None).records

    assert published["europepmc_pdf_candidates"] == [{"url": pdf, "license": "cc by", "version": "publishedVersion"}]
    assert accepted["europepmc_pdf_candidates"][0]["version"] == "acceptedVersion"
    assert "europepmc_pdf_candidates" not in unlicensed
    assert submitted["europepmc_pdf_candidates"] == [
        {"url": preprint, "license": "cc by-sa", "version": "submittedVersion"},
    ]


def test_dblp_offset_survives_filters_and_reports_publication_metadata(monkeypatch):
    item = {"key": "conf/acl/Paper23", "title": "A paper &amp; its benchmark", "year": "2023", "venue": "ACL",
            "ee": ["https://example.com/other", "https://doi.org/10.9999/Paper"],
            "authors": {"author": {"text": "Ada Scholar"}}, "type": "Conference and Workshop Papers"}
    next_item = {**item, "year": "2024", "key": "conf/acl/Paper24"}
    monkeypatch.setattr(sources, "_dblp_available_at", 0.0)
    calls, _ = set_search_response(monkeypatch, {"result": {"hits": {
        "@total": "30", "hit": [{"info": item}, {"info": next_item}],
    }}})

    page = sources.fetch_page("dblp", "benchmark", 2024, 2024, "10")

    assert calls[0][0] == sources.DBLP_API
    assert calls[0][1]["f"] == 10
    assert page.next_cursor == "12"
    assert len(page.records) == 1
    assert page.records[0]["title"] == "A paper & its benchmark"
    assert page.records[0]["authors"] == ["Ada Scholar"]
    assert catalog.identity(page.records[0]) == "doi:10.9999/paper"


def test_dblp_html_response_is_non_retryable(monkeypatch):
    monkeypatch.setattr(sources, "_dblp_available_at", 0.0)
    set_search_response(monkeypatch, b"<!doctype html><title>Unexpected verification</title>")

    with pytest.raises(sources.SourceError, match="DBLP 返回了 HTML 页面") as caught:
        sources.fetch_page("dblp", "benchmark", None, None)

    assert not caught.value.retryable
    assert caught.value.request_url == sources.DBLP_API
