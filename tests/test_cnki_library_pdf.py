import hashlib
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.constants import UserAccessPermissions

from harvester import catalog, cnki, sources
from harvester.app import create_app
from harvester.store import Store


TITLE = "文献摘要筛选应用研究"
UNRELATED_TITLE = "Example record from Crossref"


@pytest.fixture
def papers(tmp_path):
    store = Store(tmp_path)
    run_id = store.create({
        "workflow": "research", "request": TITLE, "topic": TITLE, "interaction_mode": "normal",
        "mode": "live", "use_cnki": True, "enabled_sources": ["cnki", "crossref"], "model": "fixture",
        "request_budget": 2, "model_budget": 6, "pdf_budget": 1,
    })
    for provider, source_id, url, title in (
        ("cnki", "bibliography:fixture", cnki.SEARCH_URL, TITLE),
        ("crossref", "10.1234/fixture", "https://doi.org/10.1234/fixture", UNRELATED_TITLE),
    ):
        attempt = store.reserve(run_id, {"provider": provider, "query": title, "start_year": None,
                                         "end_year": None, "cursor": None, "reason": "fixture"}, 2)
        record = {"provider": provider, "source_id": source_id, "url": url, "request_url": url,
                  "title": title, "authors": ["张三"], "venue": "测试期刊", "year": 2026, "kind": "published"}
        store.commit(attempt, sources.Page([record], None, url, b"{}"), [record], 1)
    store.finish(run_id, "completed", "fixture")

    base = f"/api/runs/{run_id}"
    with TestClient(create_app(tmp_path)) as client:
        versions = {}
        for work in client.get(base).json()["works"]:
            version, = client.get(f"{base}/works/{work['id']}").json()["versions"]
            versions[version["title"]] = f"{base}/versions/{version['id']}/library"
    return base, versions[TITLE], versions[UNRELATED_TITLE]


@pytest.fixture
def pdf_bytes():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    pdf = BytesIO()
    writer.write(pdf)
    return pdf.getvalue()


def test_work_identifies_cnki_version_even_if_crossref_is_primary():
    crossref = {"provider": "crossref", "source_id": "10.1234/fixture", "doi": "10.1234/fixture",
                "url": "https://doi.org/10.1234/fixture", "request_url": "https://api.crossref.org/works",
                "title": UNRELATED_TITLE, "year": 2026}
    cnki_record = {**crossref, "provider": "cnki", "source_id": "bibliography:fixture", "title": TITLE,
                   "url": cnki.SEARCH_URL, "request_url": cnki.GRID_URL}
    open_only, = catalog.assemble([crossref], {}, range(2026, 2027))
    assert open_only["cnki_version_id"] is None
    work, = catalog.assemble([crossref, cnki_record], {}, range(2026, 2027))
    version, = work["versions"]
    assert version["provider"] == "crossref"
    assert work["cnki_version_id"] == version["id"]


def test_cnki_pdf_saved_with_version_and_reused(tmp_path, papers, pdf_bytes, monkeypatch):
    base, paper, _ = papers
    calls = []

    def download(version):
        assert version["provider"] == "cnki" and version["title"] == TITLE
        calls.append(version["id"])
        return pdf_bytes, "馆藏论文.pdf"

    monkeypatch.setattr(cnki, "download_pdf", download)
    with TestClient(create_app(tmp_path)) as client:
        response = client.post(f"{paper}/cnki-pdf")
        assert response.status_code == 200, response.text
        saved = response.json()
        assert saved["version_id"] == calls[0]
        assert saved["provider"] == "cnki" and saved["status"] == "imported"
        assert saved["filename"] == "馆藏论文.pdf" and saved["page_count"] == 1
        assert saved["sha256"] == hashlib.sha256(pdf_bytes).hexdigest()
        assert saved["download_url"] == f"{paper}/pdf"

    with TestClient(create_app(tmp_path)) as client:
        assert client.get(f"{base}/library").json() == {"items": [saved]}
        repeated = client.post(f"{paper}/cnki-pdf")
        assert repeated.status_code == 200 and repeated.json() == saved
        assert calls == [saved["version_id"]]
        download_response = client.get(saved["download_url"], params={"view": "false"})
        assert download_response.status_code == 200 and download_response.content == pdf_bytes
        assert download_response.headers["content-type"] == "application/pdf"
        assert download_response.headers["content-disposition"].startswith("attachment;")
        run_id = base.rsplit("/", 1)[-1]
        assert client.app.state.store.inspect(run_id)[3] == {}


@pytest.mark.parametrize("interaction", ["cnki_login", "cnki_verification"])
def test_cnki_pdf_reports_required_user_action_and_allows_retry(tmp_path, papers, pdf_bytes, monkeypatch, interaction):
    base, paper, _ = papers
    attempts = []

    def download(version):
        attempts.append(version["title"])
        if len(attempts) == 1:
            raise sources.SourceError("请处理人大知网会话。", interaction=interaction)
        return pdf_bytes, "馆藏论文.pdf"

    monkeypatch.setattr(cnki, "download_pdf", download)
    with TestClient(create_app(tmp_path)) as client:
        failed = client.post(f"{paper}/cnki-pdf")
        assert failed.status_code == 409, failed.text
        assert failed.json()["detail"] == {"message": "请处理人大知网会话。", "interaction": interaction}
        assert attempts == [TITLE]
        assert client.get(f"{paper}/pdf").status_code == 404
        assert all(item["status"] != "imported" for item in client.get(f"{base}/library").json()["items"])
        retried = client.post(f"{paper}/cnki-pdf")
        assert retried.status_code == 200 and retried.json()["status"] == "imported"
        assert attempts == [TITLE, TITLE]


def test_cnki_pdf_rejects_record_without_cnki_source_and_reports_unavailable(tmp_path, papers, monkeypatch):
    _, paper, crossref_paper = papers
    attempted = []

    def download(version):
        attempted.append(version["title"])
        raise sources.SourceError("此篇未提供 PDF 下载。")

    monkeypatch.setattr(cnki, "download_pdf", download)
    with TestClient(create_app(tmp_path)) as client:
        assert client.post(f"{crossref_paper}/cnki-pdf").status_code == 422
        assert attempted == []
        missing = client.post(f"{paper}/cnki-pdf")
        assert missing.status_code == 404, missing.text
        assert missing.json()["detail"]["message"] == "此篇未提供 PDF 下载。"
        assert attempted == [TITLE]
        assert client.get(f"{paper}/pdf").status_code == 404


def test_cnki_pdf_rejects_non_pdf_payload(tmp_path, papers, monkeypatch):
    _, paper, _ = papers
    monkeypatch.setattr(cnki, "download_pdf", lambda version: (b"<html>Example page</html>", "论文.pdf"))

    with TestClient(create_app(tmp_path)) as client:
        rejected = client.post(f"{paper}/cnki-pdf")
        assert rejected.status_code == 422, rejected.text
        assert client.get(f"{paper}/pdf").status_code == 404


@pytest.mark.parametrize("password, allow_copy, status", [
    ("", True, 200),
    ("", False, 200),
    ("required", True, 422),
])
def test_cnki_preserves_aes_pdf_and_honors_open_and_copy_permissions(
    tmp_path, papers, monkeypatch, password, allow_copy, status,
):
    _, paper, _ = papers
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    permissions = UserAccessPermissions.PRINT
    if allow_copy:
        permissions |= UserAccessPermissions.EXTRACT
    writer.encrypt(user_password=password, owner_password="fixture-only-owner", algorithm="AES-128",
                   permissions_flag=permissions)
    pdf = BytesIO()
    writer.write(pdf)
    data = pdf.getvalue()
    monkeypatch.setattr(cnki, "download_pdf", lambda version: (data, "期刊论文.pdf"))

    with TestClient(create_app(tmp_path)) as client:
        response = client.post(f"{paper}/cnki-pdf")
        assert response.status_code == status, response.text
        if password:
            assert "打开口令" in response.json()["detail"]["message"]
            assert client.get(f"{paper}/pdf").status_code == 404
            return
        assert response.json()["page_count"] == 1
        assert client.get(f"{paper}/pdf").content == data
        excerpts = client.get(f"{paper}/excerpts", params={"pages": 1}).json()
        assert excerpts["local_only"]
        if allow_copy:
            assert excerpts["status"] == "read"
        else:
            assert excerpts["status"] == "unavailable" and "不允许提取" in excerpts["detail"]
