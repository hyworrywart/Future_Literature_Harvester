import hashlib
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from harvester import library as library_module, research, research_demo
from harvester.app import create_app
from harvester.store import Store


@pytest.fixture
def library_run(tmp_path):
    store = Store(tmp_path)
    run_id = store.create({
        "workflow": "research", "request": research_demo.DEMO_REQUEST, "topic": research_demo.DEMO_REQUEST,
        "interaction_mode": "normal", "mode": "demo", "model": "fixture",
        "request_budget": 2, "model_budget": 6, "pdf_budget": 1,
    })
    research.run_research(store, run_id)
    base = f"/api/runs/{run_id}"
    with TestClient(create_app(tmp_path)) as client:
        work, = client.get(base).json()["works"]
        versions = client.get(f"{base}/works/{work['id']}").json()["versions"]
        published, preprint = versions
        assert published["kind"] == "published" and preprint["kind"] == "preprint"
    return run_id, published, preprint


def paper_item(base, version):
    return f"{base}/versions/{version['id']}/library"


def test_cnki_detail_finds_stable_record_url_from_merged_sources():
    detail = "https://kns.cnki.net/kcms/detail/detail.aspx?dbcode=CJFD&dbname=CJFD2025&filename=XDTQ202506002"
    version = {"url": "https://doi.org/10.11925/infotech.2096-3467.2024.0628",
               "provenance": {"title": [{"url": detail + "&session=private#section"}]}}
    assert library_module.cnki_detail_url(version) == detail

    for invalid in (detail.replace("kns.cnki.net", "kns.cnki.net.other.example"),
                    detail.replace("kns.cnki.net", "user@kns.cnki.net"),
                    detail.replace("dbcode=CJFD", "dbcode=CJFD&dbcode=CMFD"),
                    "https://kns.cnki.net/kcms2/article/abstract?v=opaque"):
        assert library_module.cnki_detail_url({"url": invalid}) is None


def test_library_queue_persists_paper_version_and_status(tmp_path, library_run):
    run_id, published, preprint = library_run
    base = f"/api/runs/{run_id}"
    library = f"{base}/library"
    source = paper_item(base, published)
    other = paper_item(base, preprint)

    with TestClient(create_app(tmp_path)) as client:
        assert client.get(library).json() == {"items": []}
        assert client.get("/api/runs/nonexistent/library").status_code == 404
        assert client.get(f"{source}/pdf").status_code == 404
        assert client.put(f"{base}/versions/nonexistent/library",
                          json={"provider": "cnki", "status": "pending"}).status_code == 404
        for invalid in ({"provider": "another_site", "status": "pending"},
                        {"provider": "cnki", "status": "imported"}):
            assert client.put(source, json=invalid).status_code == 422

        response = client.put(source, json={"provider": "cnki", "status": "pending"})
        assert response.status_code == 200
        saved = response.json()
        assert saved["title"] == published["title"] and saved["doi"] == published["doi"]
        assert saved["status"] == "pending" and saved["download_url"] is None
        response = client.put(other, json={"provider": "wanfang", "status": "needs_login"})
        assert response.status_code == 200
        needs_login = response.json()

    with TestClient(create_app(tmp_path)) as client:
        by_status = {item["status"]: item for item in client.get(library).json()["items"]}
        assert by_status == {"pending": saved, "needs_login": needs_login}
        response = client.put(source, json={"provider": "wanfang", "status": "unavailable"})
        assert response.status_code == 200
        unavailable = response.json()
        assert unavailable["version_id"] == published["id"]
        assert unavailable["provider"] == "wanfang" and unavailable["status"] == "unavailable"

    with TestClient(create_app(tmp_path)) as client:
        by_status = {item["status"]: item for item in client.get(library).json()["items"]}
        assert by_status == {"unavailable": unavailable, "needs_login": needs_login}


def test_library_pdf_is_validated_and_stays_outside_open_cache_and_exports(tmp_path, library_run):
    run_id, published, _ = library_run
    base = f"/api/runs/{run_id}"
    source = paper_item(base, published)
    pdf_url = f"{source}/pdf"
    mime_pdf = {"Content-Type": "application/pdf"}
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    pdf_stream = BytesIO()
    writer.write(pdf_stream)
    pdf_bytes = pdf_stream.getvalue()

    with TestClient(create_app(tmp_path)) as client:
        exports = {kind: client.get(f"{base}/export/{kind}").text for kind in ("jsonl", "bibtex")}
        oa_pdfs_before = client.app.state.store.inspect(run_id)[3]
        pending = client.put(source, json={"provider": "cnki", "status": "pending"}).json()
        params = {"provider": "cnki", "filename": "馆藏论文.pdf"}
        html = b"<html><body>Log in first</body></html>"
        response = client.post(pdf_url, params=params, content=html, headers={"Content-Type": "text/html"})
        assert response.status_code == 415
        for invalid_pdf in (html, b"%PDF-1.7\ntruncated data"):
            assert client.post(pdf_url, params=params, content=invalid_pdf, headers=mime_pdf).status_code == 422
        assert client.get(f"{base}/library").json() == {"items": [pending]}

        response = client.post(pdf_url, params=params, content=pdf_bytes, headers=mime_pdf)
        assert response.status_code == 200
        saved = response.json()
        assert saved["status"] == "imported" and saved["download_url"] == pdf_url
        assert saved["filename"] == params["filename"] and saved["page_count"] == 1
        assert saved["sha256"] == hashlib.sha256(pdf_bytes).hexdigest()
        assert client.put(source, json={"provider": "wanfang", "status": "needs_login"}).status_code == 409
        assert client.post(pdf_url, params=params, content=html, headers=mime_pdf).status_code == 422

    with TestClient(create_app(tmp_path)) as client:
        assert client.get(f"{base}/library").json() == {"items": [saved]}
        viewed = client.get(pdf_url)
        assert viewed.status_code == 200 and viewed.content == pdf_bytes
        assert viewed.headers["content-type"] == "application/pdf"
        assert viewed.headers["content-disposition"].startswith("inline;")
        assert viewed.headers["cache-control"] == "no-store"
        assert client.get(pdf_url, params={"view": False}).headers["content-disposition"].startswith("attachment;")
        assert client.app.state.store.inspect(run_id)[3] == oa_pdfs_before
        assert {kind: client.get(f"{base}/export/{kind}").text for kind in exports} == exports
