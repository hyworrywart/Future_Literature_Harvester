import hashlib
import io
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject

from harvester import demo, library, pdfs, research, research_pdf
from harvester.catalog import assemble
from harvester.research_state import ResearchState
from harvester.store import Store


@pytest.mark.parametrize("evidence_query,prior_reads,rotated", [
    (["q2"], 2, True),
    (["q1", "q2"], 2, False),
    (["q2"], 1, False),
])
def test_reading_action_balances_only_concretely_linked_evidence_gaps(evidence_query, prior_reads, rotated):
    rows = [
        {"id": "q1", "question": "Which methods apply?", "criteria": ["Bias and correction"],
         "required": True, "status": "partial", "evidence": [
             {"observation_id": "obs-methods", "version_id": "methods", "work_id": "work-methods"}], "count": 1},
        {"id": "q2", "question": "What empirical results exist?", "criteria": ["Effect size"],
         "required": True, "status": "insufficient", "evidence": [], "count": 0},
    ]
    work_ids = ("methods", "empirical", "broad")
    works = [{"id": f"work-{name}", "versions": [
        {"id": name, "title": name.title(), "pdf_link_available": True},
    ]} for name in work_ids]
    screens = [{"version_id": name, "status": "included"} for name in work_ids]
    rounds = [
        {"action": {"type": "search", "question_ids": ids}, "screenings": [],
         "result": {"status": "succeeded", "candidates": [version_id]}}
        for version_id, ids in (("empirical", evidence_query), ("broad", ["q1", "q2"]))
    ]
    rounds.extend(
        {"action": {"type": "read_pdf", "version_id": f"previous-{index}", "question_ids": ["q1"]},
         "result": {"status": "unavailable"}, "screenings": []}
        for index in range(prior_reads)
    )
    state = ResearchState({"pdf_budget": 4, "model_budget": 20}, [], [], {}, {"model_used": 10}, 1,
                          {"questions": rows}, rounds)
    proposed = {"type": "read_pdf", "version_id": "methods", "question_ids": ["q1"], "pages": None}
    decision = research._gate_finish(state, {"action": proposed, "coverage": rows, "screenings": screens}, works)
    if rotated:
        assert decision["action"] == {"type": "read_pdf", "version_id": "empirical", "question_ids": ["q2"],
                                      "pages": None}
        assert decision["proposed_action"] == proposed
        assert "What empirical results exist?" in decision["reason"]
    else:
        assert decision["action"] == proposed

    observations = {
        f"obs-{name}": {"id": f"obs-{name}", "text": f"{name} abstract", "version_id": name, "field": "abstract"}
        for name in work_ids
    }
    prior = research._prior_evidence_observations(state, works, observations,
                                                 {item["version_id"]: item for item in screens}, rows)
    if evidence_query == ["q2"]:
        excerpt, = prior["q2"]
        assert excerpt["id"] == "obs-empirical"
    else:
        assert prior == {}


def _known_versions(tmp_path):
    store = Store(tmp_path)
    run_id = store.create({"mode": "demo"})
    query = demo.DEMO_QUERIES[0]
    page = demo.fetch_page("arxiv", query, 2023, 2025)
    attempt = store.reserve(run_id, {"provider": "arxiv", "query": query, "start_year": 2023,
                                    "end_year": 2025, "cursor": None, "reason": "fixture"}, 4)
    records = [{**record, "request_url": page.request_url} for record in page.records]
    store.commit(attempt, page, records, len(records))
    versions = [version for work in assemble(records, {}, range(2023, 2026)) for version in work["versions"]]
    return store, run_id, versions


def test_pdf_index_and_page_read_share_manual_download_cache(tmp_path, monkeypatch):
    store, run_id, versions = _known_versions(tmp_path)
    version = next(version for version in versions if version.get("pdf_url"))

    index = research_pdf.inspect_pdf(store, run_id, version, mode="demo")
    assert index["status"] == "indexed" and index["page_count"] == 1
    assert index["pages"][0]["page"] == 1 and index["pages"][0]["preview"]
    assert index["source_url"] == version["pdf_url"]
    assert index["version_id"] == version["id"] and index["version"] == "v2"

    def unexpected_fetch(*args):
        raise AssertionError("the cached copy should be reused")

    monkeypatch.setattr(demo, "fetch_pdf", unexpected_fetch)
    result = research_pdf.inspect_pdf(store, run_id, version, mode="demo", pages=[1])
    assert result["status"] == "read"
    assert result["pages"][0]["text"].startswith(index["pages"][0]["preview"])
    assert research_pdf.inspect_pdf(store, run_id, version, mode="demo", read_start=True) == result
    cached = research_pdf.cache_pdf(store, run_id, version, mode="demo")
    destination = research_pdf.pdf_path(store, run_id, version["id"])
    assert result["sha256"] == cached["hash"] == hashlib.sha256(destination.read_bytes()).hexdigest()
    assert store.inspect(run_id)[3][version["id"]] == cached
    assert cached["download_url"] == f"/api/runs/{run_id}/versions/{version['id']}/pdf"

    destination.write_bytes(b"%PDF-altered")
    assert research_pdf.inspect_pdf(store, run_id, version, mode="demo", pages=[1])["status"] == "unavailable"


def test_pdf_rejects_unlicensed_copy_and_invalid_page_arrays(tmp_path, monkeypatch):
    store, run_id, versions = _known_versions(tmp_path)
    version = next(version for version in versions if not version.get("pdf_url"))
    result = research_pdf.inspect_pdf(store, run_id, version, mode="demo")
    assert result["status"] == "unavailable" and result["pdf_status"] == "link_only"
    assert result["source_url"] == version["url"]
    assert not research_pdf.pdf_path(store, run_id, version["id"]).exists()

    def unexpected_fetch(*args):
        raise AssertionError("invalid requests should not fetch anything")

    monkeypatch.setattr(demo, "fetch_pdf", unexpected_fetch)
    for pages in ([], "1", [True], [0], [1, 1], [1, 2, 3, 4, 5]):
        assert research_pdf.inspect_pdf(store, run_id, version, mode="demo", pages=pages)["status"] == "unavailable"


def test_pdf_index_and_excerpts_are_bounded(tmp_path):
    store, run_id, versions = _known_versions(tmp_path)
    version = next(version for version in versions if version.get("pdf_url"))
    original = demo.fetch_pdf(version)
    reader = PdfReader(io.BytesIO(original.content))
    writer = PdfWriter()
    page = writer.add_page(reader.pages[0])
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 700 Td (" + b"sample " * 720 + b") Tj ET")
    page.replace_contents(stream)
    for _ in range(61):
        writer.add_blank_page(width=612, height=792)
    data = io.BytesIO()
    writer.write(data)
    def fetcher(record, email):
        assert record["id"] == version["id"]
        return pdfs.PdfResult("downloaded", original.source, original.version, original.license, data.getvalue())

    index = research_pdf.inspect_pdf(store, run_id, version, mode="demo", fetcher=fetcher)
    assert index["index_truncated"] is True and index["page_count"] == 62
    assert [page["page"] for page in index["pages"]] == list(range(1, 61))
    assert len(index["pages"][0]["preview"]) == research_pdf.MAX_PREVIEW_CHARS
    pages = research_pdf.inspect_pdf(store, run_id, version, mode="demo", pages=[62, 1])["pages"]
    assert [page["page"] for page in pages] == [62, 1]
    assert pages[0]["text"] == "" and pages[0]["detail"]
    assert pages[1]["truncated"] is True and len(pages[1]["text"]) == research_pdf.MAX_PAGE_CHARS
    assert research_pdf.inspect_pdf(store, run_id, version, mode="demo", pages=[63])["status"] == "unavailable"

    initial = research_pdf.inspect_pdf(store, run_id, version, mode="demo", read_start=True)
    assert initial["status"] == "read" and initial["index_truncated"] is False
    assert [page["page"] for page in initial["pages"]] == [1, 2, 3]
    assert initial["pages"][0] == pages[1]


def test_pdf_keyword_read_finds_later_evidence_keeps_exact_excerpts_and_ranks_references_last(tmp_path):
    store, run_id, versions = _known_versions(tmp_path)
    version = next(version for version in versions if version.get("pdf_url"))
    original = demo.fetch_pdf(version)
    writer = PdfWriter()
    evidence = "Figure 3. Regression results use a DIFFERENCE IN DIFFERENCES design with 145 cities."
    body = "Before the results. " * 240 + evidence
    for text in ("Opening introduction", "References Difference in Differences; 145 cities.", "", body,
                 "Sample composition covers 145 cities.", "A nondifference in differences phrase"):
        page = writer.add_page(PdfReader(io.BytesIO(original.content)).pages[0])
        if text:
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 20 700 Td ({text}) Tj ET".encode())
            page.replace_contents(stream)
        else:
            page.replace_contents(None)
    data = io.BytesIO()
    writer.write(data)

    def fetcher(record, email):
        return pdfs.PdfResult("downloaded", original.source, original.version, original.license, data.getvalue())

    terms = ["difference in differences", "145 cities"]
    result = research_pdf.inspect_pdf(store, run_id, version, mode="demo", read_start=True, search_terms=terms,
                                      fetcher=fetcher)
    assert result["status"] == "read" and result["search_method"] == "keyword"
    assert result["scanned_pages"] == 6 and result["scan_truncated"] is False
    assert [page["page"] for page in result["pages"]] == [4, 5, 2]
    best = result["pages"][0]
    assert best["matched_terms"] == terms and evidence in best["text"]
    assert best["start"] > research_pdf.MAX_PAGE_CHARS
    assert best["text"] == body[best["start"]:best["start"] + len(best["text"])]
    assert result["sha256"] == hashlib.sha256(data.getvalue()).hexdigest()

    explicit = research_pdf.inspect_pdf(store, run_id, version, mode="demo", pages=[4], read_start=True,
                                        search_terms=terms)
    assert "search_method" not in explicit and "start" not in explicit["pages"][0]
    assert explicit["pages"][0]["text"] == body[:research_pdf.MAX_PAGE_CHARS]

    fallback = research_pdf.inspect_pdf(store, run_id, version, mode="demo", read_start=True,
                                        search_terms=["does not exist"])
    assert fallback["search_method"] == "opening"
    assert [page["page"] for page in fallback["pages"]] == [1, 2, 4]
    assert all(page["start"] == 0 and not page["matched_terms"] for page in fallback["pages"])


def test_pdf_keyword_matches_cjk_spacing_and_casefold_without_changing_text():
    terms = ["区域创新", "区 域 创 新", "STRASSE", "DID", "difference in differences"]
    patterns = research_pdf._search_patterns(terms)
    text = "Straße前 " + "段落。" * 600 + "数 据 显示区 域 创 新采用 Straße 和 DID。无関 nondifference in differences。"
    _, excerpt = research_pdf._keyword_excerpt(text, False, patterns)
    assert excerpt["matched_terms"] == ["区域创新", "STRASSE", "DID"]
    assert excerpt["start"] > 0 and "区 域 创 新" in excerpt["text"]
    assert excerpt["text"] == text[excerpt["start"]:excerpt["start"] + len(excerpt["text"])]
    assert research_pdf._keyword_excerpt("A candidate study, DIDactics and nondifference in differences.",
                                         False, patterns) is None


def test_pdf_keyword_scan_stops_at_physical_page_limit_and_preserves_unreadable_status(tmp_path):
    store, run_id, versions = _known_versions(tmp_path)
    version = next(version for version in versions if version.get("pdf_url"))
    original = demo.fetch_pdf(version)
    template = PdfReader(io.BytesIO(original.content)).pages[0]
    writer = PdfWriter()
    for _ in range(research_pdf.MAX_SCAN_PAGES):
        writer.add_blank_page(width=612, height=792)
    writer.add_page(template)
    data = io.BytesIO()
    writer.write(data)

    def fetcher(record, email):
        return pdfs.PdfResult("downloaded", original.source, original.version, original.license, data.getvalue())

    result = research_pdf.inspect_pdf(store, run_id, version, mode="demo", read_start=True, search_terms=["paper"],
                                      fetcher=fetcher)
    assert result["status"] == "read" and result["search_method"] == "opening"
    assert result["scanned_pages"] == research_pdf.MAX_SCAN_PAGES and result["scan_truncated"] is True
    assert [page["page"] for page in result["pages"]] == [1, 2, 3]
    assert all(not page["text"] and page["detail"] for page in result["pages"])


def test_distinct_pdf_versions_can_cache_and_resolve_in_parallel(tmp_path, monkeypatch):
    store, run_id, versions = _known_versions(tmp_path)
    downloaded_version = next(version for version in versions if version.get("pdf_url"))
    linked_version = next(version for version in versions if version["id"] != downloaded_version["id"])
    both_resolving = Barrier(2, timeout=5)
    direct_url = "https://repo.example/linked.pdf"

    def download(version, email):
        both_resolving.wait()
        return demo.fetch_pdf(version, email)

    def resolve(version, email):
        both_resolving.wait()
        return pdfs.PdfResult("available", direct_url, "publishedVersion", "cc-by")

    monkeypatch.setattr(pdfs, "resolve_pdf_link", resolve)
    with ThreadPoolExecutor(max_workers=2) as pool:
        cached = pool.submit(research_pdf.cache_pdf, store, run_id, downloaded_version, mode="demo", fetcher=download)
        linked = pool.submit(research_pdf.resolve_pdf_link, store, run_id, linked_version, mode="federated")
        assert cached.result()["status"] == "downloaded"
        assert linked.result()["direct_pdf_url"] == direct_url

    state = store.inspect(run_id)[3]
    assert state[downloaded_version["id"]]["hash"]
    assert state[linked_version["id"]]["direct_pdf_url"] == direct_url


def test_local_attachment_excerpts_use_version_hash_without_open_pdf_requests(tmp_path, monkeypatch):
    store, run_id, versions = _known_versions(tmp_path)
    version = next(item for item in versions if item.get("pdf_url"))
    data = demo.fetch_pdf(version).content
    info = library.attachment_info(data, "publisher.pdf")

    def unexpected_fetch(*args, **kwargs):
        raise AssertionError("a local library read must not trigger an open PDF lookup")

    monkeypatch.setattr(research_pdf, "cache_pdf", unexpected_fetch)
    assert research_pdf.inspect_library_pdf(store, run_id, version)["status"] == "unavailable"
    item = {"version_id": version["id"], "title": version["title"], "doi": "", "provider": "cnki",
            "status": "imported", **info}
    store.save_library_item(run_id, item, data)
    result = research_pdf.inspect_library_pdf(store, run_id, version, pages=[1])
    assert result["local_only"] and result["status"] == "read" and result["pages"][0]["text"]
    assert result["sha256"] == info["sha256"] and result["license"] == ""
    assert result["pdf_url"] == f"/api/runs/{run_id}/versions/{version['id']}/library/pdf"
    assert research_pdf.inspect_library_pdf(store, run_id, version, pages=[100])["status"] == "unavailable"
    store.save_library_item(run_id, item, b"%PDF-altered")
    assert "哈希" in research_pdf.inspect_library_pdf(store, run_id, version)["detail"]
