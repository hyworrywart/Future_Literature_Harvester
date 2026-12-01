"""Deterministic, synthetic source responses for the offline walkthrough."""

from __future__ import annotations

import json
from urllib.parse import urlencode

from .pdfs import PdfResult
from .sources import Page, SourceError


DEMO_TOPIC = "检索增强生成的文档切分"
DEMO_QUERIES = (
    "retrieval augmented generation chunking",
    "document segmentation retrieval",
    "chunk size retrieval augmented generation",
)
DEMO_START_YEAR = 2023
DEMO_END_YEAR = 2025
DEMO_TARGET = 6
DEMO_REQUEST_BUDGET = 4

_SEMANTIC_DOI = "10.5555/demo-semantic-boundaries"
_DEMO_PDF_URL = "https://arxiv.example.invalid/pdf/2502.99991v2"
_CC0_URL = "https://creativecommons.org/publicdomain/zero/1.0/"


def _preprint(
    item_id: str,
    title: str,
    authors: tuple[str, ...],
    abstract: str,
    *,
    version: str = "v1",
    related_doi: str = "",
    pdf_url: str = "",
) -> dict:
    return {
        "provider": "arxiv",
        "source_id": item_id + version,
        "url": f"https://arxiv.example.invalid/abs/{item_id}{version}",
        "title": title,
        "authors": list(authors),
        "year": 2000 + int(item_id[:2]),
        "date": f"20{item_id[:2]}-{item_id[2:4]}-14",
        "abstract": abstract,
        "doi": "",
        "arxiv_id": item_id,
        "arxiv_version": version,
        "related_dois": [related_doi] if related_doi else [],
        "venue": "",
        "kind": "preprint",
        "pdf_url": pdf_url,
    }


def _publication(
    doi: str,
    title: str,
    authors: tuple[str, ...],
    year: int,
    *,
    date: str = "",
    abstract: str = "",
    venue: str = "Document Retrieval Demo Proceedings",
) -> dict:
    canonical_doi = doi.lower().removeprefix("https://doi.org/")
    return {
        "provider": "crossref",
        "source_id": canonical_doi,
        "url": f"https://crossref.example.invalid/works/{canonical_doi}",
        "title": title,
        "authors": list(authors),
        "year": year,
        "date": date or str(year),
        "abstract": abstract,
        "doi": doi,
        "arxiv_id": "",
        "arxiv_version": "",
        "related_dois": [],
        "venue": venue,
        "kind": "published",
        "pdf_url": "",
    }


def _semantic_preprint(version: str) -> dict:
    return _preprint(
        "2502.99991",
        "Semantic Boundaries for Retrieval-Augmented Generation",
        ("Lin Demo", "Mina Example"),
        "A synthetic comparison of semantic and fixed-length boundaries in a retrieval pipeline.",
        version=version,
        related_doi=_SEMANTIC_DOI,
        pdf_url=_DEMO_PDF_URL if version == "v2" else "",
    )


def _broad_page(provider: str, query_index: int, offset: int) -> tuple[list[dict], str | None]:
    if query_index == 0 and offset == 0:
        if provider == "arxiv":
            return [
                _semantic_preprint("v2"),
                _preprint(
                    "2504.99992",
                    "Context Windows for Chunk-Level Document Retrieval",
                    ("Eli Example", "Rui Demo"),
                    "A synthetic study of window overlap and chunk-level retrieval precision.",
                ),
            ], "1"

        title = "Semantic Boundaries for Retrieval-Augmented Generation"
        authors = ("Lin Demo", "Mina Example")
        return [
            _publication(f"https://doi.org/{_SEMANTIC_DOI.upper()}", title, authors, 2025),
            _publication(_SEMANTIC_DOI, title, authors, 2025, date="2025-09-09", abstract=(
                "The synthetic proceedings record adds a publication date and an abstract."
            )),
        ], "1"

    if query_index == 0 and offset == 1:
        if provider == "arxiv":
            return [_semantic_preprint("v1"), _preprint(
                "2506.99993", "Hierarchical Chunks for Multi-Section Retrieval", ("Tao Demo",),
                "A synthetic evaluation of paragraph and section retrieval.",
            )], None
        return [_publication(
            "10.5555/demo-chunk-boundary-metrics", "Measuring Chunk Boundaries in RAG",
            ("Ana Example",), 2025,
        )], None

    if offset == 0 and query_index == 1:
        if provider == "arxiv":
            return [_preprint(
                "2507.99994", "Segment-First Retrieval for Long Documents", ("Noor Demo",),
                "A synthetic example of retrieval over document regions.",
            )], None
        return [_publication(
            "10.5555/demo-paragraph-indexing", "Paragraph Indexing for Long Document Retrieval",
            ("Nora Example",), 2025,
        )], None

    if offset == 0 and query_index == 2:
        if provider == "arxiv":
            return [_preprint(
                "2508.99995", "Chunk Size Trade-offs in Multi-Passage RAG", ("Nils Demo",),
                "A synthetic study of chunk size and passage overlap.",
            )], None
        return [_publication(
            "10.5555/demo-passage-overlap", "Passage Overlap and Retrieval Precision",
            ("Lena Demo",), 2025,
        )], None

    return [], None


_OLDER_WORKS = {
    2023: (
        ("2303.99991", "10.5555/demo-fixed-chunks", "Fixed-Length Chunks in Retrieval Pipelines",
         ("Mei Demo",), "A synthetic baseline for fixed-length document segmentation."),
        ("2307.99992", "10.5555/demo-paragraph-split", "Paragraph Splitting for Document Search",
         ("Inez Example",), "A synthetic experiment on paragraph-level indexing."),
    ),
    2024: (
        ("2403.99991", "10.5555/demo-adaptive-chunking", "Adaptive Chunking for Document Retrieval",
         ("Pia Demo",), "A synthetic comparison of chunk boundaries on policy documents."),
        ("2408.99992", "10.5555/demo-adaptive-chunking-long",
         "Adaptive Chunking for Long Document Retrieval", ("Pia Demo",),
         "A separate synthetic experiment on long manuals with a distinct identifier."),
    ),
}


def _year_page(provider: str, year: int) -> list[dict]:
    if provider == "arxiv":
        return [
            _preprint(item_id, title, authors, abstract, related_doi=doi)
            for item_id, doi, title, authors, abstract in _OLDER_WORKS[year]
        ]
    return [
        _publication(doi, title, authors, year, abstract=abstract)
        for _, doi, title, authors, abstract in _OLDER_WORKS[year]
    ]


def fetch_page(
    provider: str, query: str, start_year: int, end_year: int, cursor: str | None = None,
) -> Page:
    """Return the same fixture page for each query, year range, and cursor."""
    request_url = f"fixture://{provider}/search?" + urlencode({
        "query": query, "from": start_year, "to": end_year, "cursor": cursor or "0",
    })
    if provider not in {"arxiv", "crossref"}:
        raise SourceError(f"Unknown fixture provider {provider!r}", request_url=request_url)

    normalized_query = " ".join(query.casefold().split())
    records: list[dict] = []
    next_cursor = None
    if normalized_query in DEMO_QUERIES:
        offset = int(cursor or "0")
        query_index = DEMO_QUERIES.index(normalized_query)
        if start_year == end_year and start_year in _OLDER_WORKS and offset == 0:
            records = _year_page(provider, start_year)
        elif start_year <= DEMO_END_YEAR <= end_year:
            records, next_cursor = _broad_page(provider, query_index, offset)

    raw = json.dumps({
        "mode": "fixture", "provider": provider, "records": records, "next_cursor": next_cursor,
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return Page(records, next_cursor, request_url, raw)


def _synthetic_pdf() -> bytes:
    """Encode a one-page PDF with a correct cross-reference table."""
    stream = (
        b"BT /F1 22 Tf 64 728 Td (Literature Harvester fixture) Tj "
        b"/F1 13 Tf 0 -30 Td (Synthetic sample. This is not a published paper.) Tj "
        b"0 -20 Td (CC0 1.0. Offline download test.) Tj ET\n"
    )
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream",
    )
    document = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(document))
        document += f"{index} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    xref_start = len(document)
    document += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii")
    for offset in offsets:
        document += f"{offset:010d} 00000 n \n".encode("ascii")
    document += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF\n"
    ).encode("ascii")
    return bytes(document)


def fetch_pdf(record: dict, email: str = "") -> PdfResult:
    """Provide the sole licensed offline PDF from its exact version only."""
    version = record.get("arxiv_version", "")
    if record.get("pdf_url") == _DEMO_PDF_URL and version == "v2":
        return PdfResult(
            "downloaded", _DEMO_PDF_URL, version, _CC0_URL, _synthetic_pdf(),
            "离线演示 PDF · CC0 1.0",
        )
    return PdfResult(
        "link_only", record.get("url", ""), version, "", None,
        "此演示版本只有题录链接。可在同一作品的预印本 v2 下载示例 PDF。",
    )
