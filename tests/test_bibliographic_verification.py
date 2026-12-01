import json
from threading import Event

import pytest

from harvester import bibliographic, catalog, cnki, export, sources
from harvester.research_state import ResearchState
from harvester.store import Store


DOI = "10.1016/j.jeconom.2020.09.006"
TITLE = "Estimating dynamic treatment effects in event studies with heterogeneous treatment effects"
AUTHORS = ["Liyang Sun", "Sarah Abraham"]


def registry_item():
    return {"DOI": DOI, "title": [TITLE], "type": "journal-article",
            "author": [{"given": given, "family": family} for given, family in
                       (name.split() for name in AUTHORS)],
            "published-print": {"date-parts": [[2021, 12]]},
            "journal-issue": {"published-print": {"date-parts": [[2021, 12]]}},
            "created": {"date-parts": [[2020, 12, 16]]},
            "resource": {"primary": {"URL": "https://journal.example/article/42"}}}


def sighting(**changes):
    return {"provider": "openalex", "source_id": "W42", "url": "https://openalex.org/W42",
            "request_url": "https://api.openalex.org/works", "title": TITLE, "authors": AUTHORS,
            "date": "2020-12-16", "year": 2020, "doi": DOI, "kind": "published", **changes}


def mock_registry(monkeypatch, item=None):
    calls = []

    def response(url, _params, **kwargs):
        calls.append(url)
        assert 4 < kwargs["timeout"] <= bibliographic.REQUEST_TIMEOUT
        return url, json.dumps({"status": "ok", "message": item or registry_item()}).encode()

    monkeypatch.setattr(bibliographic, "_crossref_next", 0)
    monkeypatch.setattr(sources, "_read_metadata", response)
    return calls


def test_exact_doi_response_and_roles_exclude_the_registry_created_date(monkeypatch):
    item = registry_item() | {"published-online": {"date-parts": [[2020, 10, 5]]}}
    calls = mock_registry(monkeypatch, item)
    page = bibliographic.lookup_doi(DOI)
    record, = page.records
    assert calls == [f"{sources.CROSSREF_API}/10.1016%2Fj.jeconom.2020.09.006"]
    assert record["url"] == f"https://doi.org/{DOI}"
    assert record["publisher_url"] == "https://journal.example/article/42"
    assert record["publication_dates"] == {"online_first": "2020-10-05", "print": "2021-12", "issue": "2021-12"}
    with pytest.raises(sources.SourceError, match="一致"):
        bibliographic.lookup_doi("10.9999/other")


def test_untyped_index_date_keeps_both_values_and_uses_the_issue_year_in_bibtex(monkeypatch, tmp_path):
    mock_registry(monkeypatch)
    store = Store(tmp_path)
    run_id = store.create({"workflow": "research", "model": "deepseek", "mode": "live"})
    record = sighting()
    attempt = store.reserve(run_id, {"provider": "openalex", "query": "did", "start_year": None, "end_year": None,
                                    "cursor": None, "reason": "test"}, 10)
    store.commit(attempt, sources.Page([record], None, record["request_url"], b"{}"), [record], 1, "")
    original, = ResearchState(*store.inspect_research(run_id)).papers()
    assert original["bibliographic_verification"]["status"] == "source_only"
    receipt = bibliographic.verify_deliverables(store, run_id, original["versions"])
    assert receipt["statuses"] == {"verified": 1}
    work, = ResearchState(*Store(tmp_path).inspect_research(run_id)).papers()
    verification = work["bibliographic_verification"]
    assert verification["authority"] == "crossref"
    assert verification["conflicts"] == []
    warning, = verification["warnings"]
    assert warning["provider"] == "openalex"
    assert warning["observed"] == "2020-12-16"
    assert warning["reason"] == "date_role_unspecified"
    assert verification["identity_match"] is True
    assert work["publication_dates"] == {"unspecified": "2020-12-16", "print": "2021-12", "issue": "2021-12"}
    assert work["citation_date"] == "2021-12"
    bibtex = export.bibtex([work])
    assert "year = {2021}" in bibtex
    assert "题录核验" not in bibtex
    assert json.loads(export.jsonl({"id": run_id, "mode": "live"}, [work]))["versions"][0][
        "bibliographic_verification"] == verification


def test_legacy_conflict_receipt_is_reclassified_without_repeating_request():
    record = sighting()
    original, = catalog.assemble([record], {}, range(2015, 2027))
    version, = original["versions"]
    authority = sources._crossref_item(registry_item())
    receipt = bibliographic.compare(version, authority, "https://registry.example/works")
    receipt.update(status="conflict", conflicts=receipt.pop("warnings"), checked_at="2026-01-02", requests_used=1)
    [checked] = catalog.assemble([record], {}, range(2015, 2027), verifications={version["id"]: receipt})
    verification = checked["bibliographic_verification"]
    assert verification["status"] == "verified"
    assert verification["checked_at"] == "2026-01-02"
    assert verification["requests_used"] == 1
    assert verification["warnings"][0]["reason"] == "date_role_unspecified"


def test_explicit_citation_year_conflict_keeps_identity_match():
    authority = sources._crossref_item(registry_item())
    receipt = bibliographic.compare(sighting(publication_dates={"issue": "2020-12"}), authority, "registry")
    assert receipt["status"] == "conflict"
    assert receipt["identity_match"] is True
    assert receipt["citation_date"] == "2021-12"
    assert receipt["conflicts"][0]["field"] == "publication_dates.issue"


def test_author_name_display_order_is_distinct_from_swapped_people():
    authority = sources._crossref_item(registry_item())
    display = sighting(authors=["Sun Liyang", "Sarah Abraham"], date="2021-12")
    receipt = bibliographic.compare(display, authority, "registry")
    assert receipt["status"] == "verified"
    assert receipt["warnings"][0]["reason"] == "author_name_order"
    reversed_authors = bibliographic.compare(display | {"authors": list(reversed(AUTHORS))}, authority, "registry")
    assert reversed_authors["status"] == "conflict"
    assert reversed_authors["identity_match"] is False
    no_anchor = bibliographic.compare(display | {"doi": ""}, authority, "registry")
    assert no_anchor["status"] == "conflict"


def test_same_doi_wrong_title_and_author_order_produces_conflict(monkeypatch, tmp_path):
    mock_registry(monkeypatch)
    store = Store(tmp_path)
    run_id = store.create({})
    records = [sighting(title="Unrelated title", authors=list(reversed(AUTHORS)), date="2021-12")]
    initial, = catalog.assemble(records, {}, range(1, 10_000))
    bibliographic.verify_deliverables(store, run_id, initial["versions"])
    checked, = catalog.assemble(records, {}, range(1, 10_000), verifications=store.bibliographic_verifications(run_id))
    receipt = checked["bibliographic_verification"]
    assert {conflict["field"] for conflict in receipt["conflicts"]} == {"title", "authors"}
    assert receipt["identity_match"] is False
    assert "doi =" not in export.bibtex([checked])
    assert "url =" not in export.bibtex([checked])


def test_verification_recovery_and_request_budget(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    stopping = Event()
    calls = []
    monkeypatch.setattr(bibliographic, "REQUEST_LIMIT", 1)

    def response(doi, *, deadline=None):
        calls.append(doi)
        stopping.set()
        return sources.Page([sources._crossref_item(registry_item())], None, "registry", b"{}")

    monkeypatch.setattr(bibliographic, "lookup_doi", response)
    first = sighting(id="one", date="2021-12")
    second = sighting(id="two", doi="10.9999/other")
    assert bibliographic.verify_deliverables(store, run_id, [first, second], stopping)["statuses"] == {"verified": 1}
    assert list(store.bibliographic_verifications(run_id)) == ["one"]
    stopping.clear()
    receipt = bibliographic.verify_deliverables(store, run_id, [first, second], stopping)
    assert receipt["statuses"] == {"verified": 1, "unavailable": 1}
    assert receipt["requests_used"] == receipt["request_limit"] == 1
    assert store.bibliographic_verifications(run_id)["two"]["failure_reason"] == "request_limit"
    assert calls == [DOI]


def test_retry_pending_updates_receipt_and_preserves_prior_request_cost(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    routes = []

    def response(doi, *, deadline=None):
        routes.append(doi)
        if len(routes) == 1:
            raise sources.SourceError("网络请求失败（ConnectTimeout）", request_url="registry", retryable=True)
        return sources.Page([sources._crossref_item(registry_item())], None, "registry", b"{}")

    monkeypatch.setattr(bibliographic, "lookup_doi", response)
    version = sighting(id="one", date="2021-12")
    assert bibliographic.verify_deliverables(store, run_id, [version])["requests_used"] == 1
    assert store.bibliographic_verifications(run_id)["one"]["failure_reason"] == "request_timeout"
    summary = bibliographic.verify_deliverables(store, run_id, [version], retry_pending=True)
    assert summary["requests_used"] == 2
    assert summary["statuses"] == {"verified": 1}
    assert store.bibliographic_verifications(run_id)["one"]["status"] == "verified"


def test_transient_failure_retries_once_across_batches_and_resume(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    calls = []

    def unavailable(doi, *, deadline):
        calls.append(doi)
        raise sources.SourceError("HTTP 503", status_code=503, retryable=True)

    monkeypatch.setattr(bibliographic, "lookup_doi", unavailable)
    version = sighting(id="one")
    bibliographic.verify_deliverables(store, run_id, [version], batch=True, retry_pending=True)
    assert calls == [DOI]
    reopened = Store(tmp_path)
    summary = bibliographic.verify_deliverables(reopened, run_id, [version], retry_pending=True)
    assert calls == [DOI, DOI]
    assert summary["requests_used"] == 2
    assert reopened.bibliographic_verifications(run_id)["one"]["retry_count"] == 1
    bibliographic.verify_deliverables(reopened, run_id, [version], retry_pending=True)
    assert calls == [DOI, DOI]


def test_registry_cooldown_is_shared_by_later_batches_and_versions(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    calls = []
    now = 1_000

    def response(doi, *, deadline):
        calls.append(doi)
        if len(calls) == 1:
            raise sources.SourceError("HTTP 429", status_code=429, retry_after=10, retryable=True)
        authority = sources._crossref_item(registry_item() | {"DOI": doi})
        return sources.Page([authority], None, "registry", b"{}")

    monkeypatch.setattr(bibliographic, "time", lambda: now)
    monkeypatch.setattr(bibliographic, "lookup_doi", response)
    other_doi = "10.9999/other"
    versions = [sighting(id="one", date="2021-12"), sighting(id="two", doi=other_doi, date="2021-12")]
    bibliographic.verify_deliverables(store, run_id, versions, batch=True, retry_pending=True)
    reopened = Store(tmp_path)
    bibliographic.verify_deliverables(reopened, run_id, versions, retry_pending=True)
    assert calls == [DOI]
    assert reopened.bibliographic_verifications(run_id)["two"]["failure_reason"] == "source_limited"

    now += 10
    summary = bibliographic.verify_deliverables(reopened, run_id, versions, retry_pending=True)
    assert calls == [DOI, DOI, other_doi]
    assert summary["requests_used"] == 3
    assert summary["statuses"] == {"verified": 2}


def test_later_sightings_are_checked_against_saved_authority_without_a_new_request():
    authority = sources._crossref_item(registry_item())
    original = sighting(date="2021-12", publication_dates={"issue": "2021-12"})
    receipt = bibliographic.compare(original, authority, "registry")
    assert receipt["status"] == "verified"
    later_source = sighting(provider="crossref", source_id="W43", title="A different paper",
                            date="2021-12", publication_dates={"issue": "2021-12"})
    [initial] = catalog.assemble([original], {}, range(2015, 2027))
    version_id = initial["versions"][0]["id"]
    [work] = catalog.assemble([original, later_source], {}, range(2015, 2027),
                              verifications={version_id: receipt})
    checked = work["bibliographic_verification"]
    assert checked["status"] == "conflict"
    assert checked["conflicts"][0]["field"] == "title"
    assert checked["checked_at"] == receipt["checked_at"]


def test_cnki_detail_retains_public_article_fields_and_keeps_private_grid_link_out(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    stable = ("https://kns.cnki.net/kcms2/article/abstract?dbcode=CJFD&dbname=CJFD2025&filename=P123")
    raw_detail = b'<meta name="citation_title" content="A paper"><meta name="citation_author" content="Ada">' \
                 b'<meta name="citation_publication_date" content="2025/03/01">'
    calls = []

    def response(url, _params, **kwargs):
        calls.append(url)
        return url, raw_detail

    monkeypatch.setattr(sources, "_read_metadata", response)
    first = sighting(id="one", url=stable + "&v=private-session", provider="cnki", doi="", title="A paper",
                     authors=["Ada"], date="2025-03-01")
    second = sighting(id="two", provider="cnki", doi="", url=cnki.SEARCH_URL)
    result = bibliographic.verify_deliverables(store, run_id, [first, second])
    assert result["statuses"] == {"verified": 1, "source_only": 1}
    one, two = (store.bibliographic_verifications(run_id)[item] for item in ("one", "two"))
    assert one["url"] == stable
    assert one["source_url"] == stable
    assert two["url"] == ""
    assert two["source_url"] == cnki.SEARCH_URL
    assert two["failure_reason"] == "missing_identifier"
    assert calls == [stable]


def test_cnki_title_lookup_runs_once_and_saves_catalogue_id_without_session_url(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    version = sighting(id="one", provider="cnki", doi="", url=cnki.SEARCH_URL, title="研究题名",
                       authors=["张三"], date="2025-03-01")
    calls = []

    def locate(item, *, deadline):
        calls.append(item["title"])
        assert deadline > 0
        return {"provider": "cnki", "url": cnki.SEARCH_URL + "?v=transient",
                "source_id": "CMFD:CMFDTEMP:direct-paper.nh", "title": item["title"],
                "authors": item["authors"], "kind": item["kind"], "publication_dates": {"unspecified": "2025"}}, cnki.GRID_URL

    monkeypatch.setattr(cnki, "locate_article", locate)
    summary = bibliographic.verify_deliverables(store, run_id, [version])
    assert summary["statuses"] == {"source_only": 1} and not calls
    summary = bibliographic.verify_deliverables(store, run_id, [version, version], cnki_lookup=True)
    assert summary["statuses"] == {"verified": 1}
    assert summary["cnki_locator"] == {"located": 1}
    assert summary["requests_used"] == 0
    result = store.bibliographic_verifications(run_id)["one"]
    assert result["cnki_locator"]["catalogue_id"] == "CMFD:CMFDTEMP:direct-paper.nh"
    assert "failure_reason" not in result and not result["url"]
    assert "transient" not in json.dumps(result)
    assert bibliographic.verify_deliverables(store, run_id, [version], cnki_lookup=True) == summary
    assert calls == ["研究题名"]


def test_cnki_title_lookup_keeps_missing_status_and_stops_when_session_needs_attention(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    versions = [sighting(id=key, title=key, provider="cnki", doi="", url=cnki.SEARCH_URL)
                for key in ("no exact entry", "expired session", "skip until session is repaired")]
    calls = []

    def locate(item, *, deadline):
        calls.append(item["id"])
        if len(calls) == 1:
            raise sources.SourceError("未能核对到唯一条目")
        raise sources.SourceError("请重新登录", interaction="cnki_login")

    monkeypatch.setattr(cnki, "locate_article", locate)
    summary = bibliographic.verify_deliverables(store, run_id, versions, cnki_lookup=True)
    assert summary["statuses"] == {"source_only": 3}
    assert summary["cnki_locator"] == {"unresolved": 1, "blocked": 1}
    result = store.bibliographic_verifications(run_id)
    assert result[versions[0]["id"]]["failure_reason"] == "missing_identifier"
    assert result[versions[1]["id"]]["cnki_locator"]["interaction"] == "cnki_login"
    assert "cnki_locator" not in result[versions[2]["id"]]
    assert calls == [item["id"] for item in versions[:2]]


def test_cnki_title_lookup_keeps_its_per_run_limit_after_reopening_store(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    versions = [sighting(id=str(index), title=f"研究题名{index}", provider="cnki", doi="",
                         url=cnki.SEARCH_URL) for index in range(4)]
    calls = []
    url = "https://kns.cnki.net/kcms/detail/detail.aspx?dbcode=CMFD&dbname=CMFDTEMP&filename=direct.nh"

    def locate(item, *, deadline):
        calls.append(item["id"])
        claim = store.bibliographic_verifications(run_id)[item["id"]]["cnki_locator"]
        assert claim["status"] == "unconfirmed"
        return {"provider": "cnki", "url": url, "title": item["title"], "authors": item["authors"],
                "publication_dates": {"unspecified": "2025"}}, cnki.GRID_URL

    monkeypatch.setattr(cnki, "locate_article", locate)
    summary = bibliographic.verify_deliverables(store, run_id, versions, cnki_lookup=True)
    assert summary["cnki_locator"] == {"located": 3}
    reopened = Store(tmp_path)
    assert bibliographic.locate_missing_cnki(reopened, run_id, versions) == {"located": 3}
    receipts = reopened.bibliographic_verifications(run_id)
    assert receipts["0"]["url"] == url
    assert receipts["3"]["failure_reason"] == "missing_identifier"
    assert calls == ["0", "1", "2"]


def test_crossref_missing_identifier_falls_back_to_exact_datacite_record(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    doi = "10.5281/zenodo.5606267"
    calls = []

    def response(url, _params, **kwargs):
        calls.append(url)
        if url.startswith(sources.CROSSREF_API):
            raise sources.SourceError("HTTP 404", request_url=url, status_code=404)
        attrs = {"doi": doi, "titles": [{"title": "A report"}], "creators": [{"name": "Author"}],
                 "types": {"resourceTypeGeneral": "Report"}, "publicationYear": 2021,
                 "url": "https://zenodo.org/records/5606267"}
        return url, json.dumps({"data": {"attributes": attrs}}).encode()

    monkeypatch.setattr(sources, "_read_metadata", response)
    version = sighting(id="report", doi=doi, title="A report", authors=["Author"], date="2021")
    assert bibliographic.verify_deliverables(store, run_id, [version])["requests_used"] == 2
    result = store.bibliographic_verifications(run_id)["report"]
    assert result["status"] == "verified"
    assert result["authority"] == "datacite"
    assert result["publisher_url"] == "https://zenodo.org/records/5606267"
    assert len(calls) == 2


def test_absence_from_supported_registries_leaves_doi_open_for_publisher_review(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})

    def missing(doi, *, deadline=None):
        raise sources.SourceError("HTTP 404", status_code=404)

    monkeypatch.setattr(bibliographic, "lookup_doi", missing)
    monkeypatch.setattr(bibliographic, "lookup_datacite_doi", missing)
    bibliographic.verify_deliverables(store, run_id, [sighting(id="outside")])
    receipt = store.bibliographic_verifications(run_id)["outside"]
    assert receipt["status"] == "unavailable"
    assert receipt["failure_reason"] == "outside_checked_registries"
    assert receipt["url"] == f"https://doi.org/{DOI}"
    assert receipt["requests_used"] == 2


def test_stored_opaj_record_supplies_article_authority_without_registry_lookup(monkeypatch, tmp_path):
    store = Store(tmp_path)
    run_id = store.create({})
    doi = "10.1100/research.2026.123"
    url = "https://opaj.napstic.cn/periodicalArticle/0120261001302264"
    record = sighting(doi=doi, provider="opaj", source_id=doi, url=url, request_url=url, title="算力与创新",
                      authors=["甲乙", "丙丁"], venue="经济研究示例", date="2026", year=2026,
                      publication_dates={"issue": "2026"})
    work, = catalog.assemble([record], {}, range(2015, 2027), verifications={})
    version, = work["versions"]
    assert version["bibliographic_verification"]["authority"] == "opaj"
    stale = bibliographic.source_only(version) | {"status": "unavailable", "authority": "datacite",
                                                 "failure_reason": "outside_checked_registries", "requests_used": 2}
    store.save_bibliographic_verification(run_id, version["id"], stale)

    def unexpected(*args, **kwargs):
        raise AssertionError("The article already has a trusted stored record")

    monkeypatch.setattr(bibliographic, "lookup_doi", unexpected)
    assert bibliographic.verify_deliverables(store, run_id, [version])["requests_used"] == 2
    receipt = store.bibliographic_verifications(run_id)[version["id"]]
    assert receipt["status"] == "verified"
    assert receipt["authority"] == "opaj"
    assert receipt["url"] == url
    assert receipt["citation_date"] == "2026"
    assert "failure_reason" not in receipt
