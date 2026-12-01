"""Read bounded physical pages from the run's open and locally attached PDFs."""

from __future__ import annotations

import hashlib
import io
import re
from collections.abc import Callable
from itertools import islice
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary

from pypdf import PdfReader
from pypdf.constants import UserAccessPermissions

from . import demo, library, pdfs
from .publisher import inspect_publisher, opaj_record, publisher_url
from .store import Store

MAX_INDEX_PAGES = 60
MAX_READ_PAGES = 4
INITIAL_READ_PAGES = 3
MAX_PREVIEW_CHARS = 160
MAX_PAGE_CHARS = 4_000
MAX_PAGE_CONTENT_BYTES = 2 * 1024 * 1024
MAX_SCAN_PAGES = 120
MAX_SCAN_PAGE_CHARS = 30_000
KEYWORD_EXCERPT_CHARS = 1_400
MAX_SEARCH_TERMS = 12
MAX_SEARCH_TERM_CHARS = 100
MAX_TERM_HITS_PER_PAGE = 24

_CJK_RANGES = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U000323af"
_CJK = re.compile(rf"[{_CJK_RANGES}]")
_NON_CJK_WORD = re.compile(rf"[^\W{_CJK_RANGES}]")
_CJK_SPACING = re.compile(rf"(?<={_CJK.pattern}) | (?={_CJK.pattern})")
_REFERENCE_HEADING = re.compile(r"^(?:\d+(?:\.\d+)*[. ]+)?(?:references\b|bibliography\b|参 ?考 ?文 ?献)", re.I)
_EVIDENCE_MARKERS = re.compile(
    r"\b(?:methods?|methodology|data(?:sets?)?|samples?|regressions?|coefficients?|experiments?|"
    r"results?|robustness|estimates?|estimation)\b|方 ?法|数 ?据|样 ?本|回 ?归|系 ?数|实 ?验|结 ?果|稳 ?健 ?性|估 ?计",
    re.I,
)

_cache_locks_guard = Lock()
_cache_locks = WeakValueDictionary()


def _cache_lock(store: Store, run_id: str, version_id: str):
    key = (store.directory.resolve(), run_id, version_id)
    with _cache_locks_guard:
        lock = _cache_locks.get(key)
        if lock is None:
            # Hold and wait for locks normally, then let inactive entries expire.
            lock = _cache_locks[key] = Lock()
        return lock


def pdf_path(store: Store, run_id: str, version_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", run_id) or not re.fullmatch(r"ver_[0-9a-f]{24}", version_id):
        raise ValueError("PDF 的采集任务或版本标识无效")
    return store.directory / "pdfs" / run_id / f"{version_id}.pdf"


def cache_pdf(store: Store, run_id: str, version: dict, *, mode: str, email: str = "",
              fetcher: Callable[[dict, str], pdfs.PdfResult] | None = None) -> dict:
    """Cache a known catalog version through the same resolver used for manual download."""
    version_id = version["id"]
    destination = pdf_path(store, run_id, version_id)
    with _cache_lock(store, run_id, version_id):
        saved = store.pdf_info(run_id, version_id)
        if saved.get("status") == "downloaded" and destination.is_file():
            return saved

        resolver = fetcher or (demo.fetch_pdf if mode == "demo" else pdfs.fetch_pdf)
        result = resolver(version, email)
        info = {**saved, "status": result.status, "source": result.source, "version": result.version,
                "license": result.license, "detail": result.detail, "hash": None, "download_url": None}
        if result.status == "downloaded":
            content = result.content
            if not (content and result.license and result.version and content.startswith(b"%PDF-")
                    and len(content) <= pdfs.MAX_PDF_BYTES):
                info.update(status="failed", detail="无法核对下载文件、开放许可与副本版本")
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                temporary = destination.with_suffix(".part")
                temporary.write_bytes(content)
                temporary.replace(destination)
                info.update(hash=hashlib.sha256(content).hexdigest(),
                            download_url=f"/api/runs/{run_id}/versions/{version_id}/pdf")
                if mode != "demo":
                    info.update(direct_pdf_url=result.source, direct_pdf_version=result.version,
                                direct_pdf_license=result.license)
        store.save_pdf(run_id, version_id, info)
        return info


def resolve_pdf_link(store: Store, run_id: str, version: dict, *, mode: str, email: str = "") -> dict:
    version_id = version["id"]
    with _cache_lock(store, run_id, version_id):
        saved = store.pdf_info(run_id, version_id)
        if mode == "demo":
            return {"status": "link_only", "direct_pdf_url": None, "source": None, "version": "", "license": "",
                    "detail": "离线演示通过「下载 PDF」打开合成文件"}
        result = pdfs.resolve_pdf_link(version, email)
        payload = {"status": result.status, "direct_pdf_url": result.source if result.status == "available" else None,
                   "source": result.source or None, "version": result.version, "license": result.license,
                   "detail": result.detail}
        if payload["direct_pdf_url"]:
            store.save_pdf(run_id, version_id, {**saved, "direct_pdf_url": payload["direct_pdf_url"],
                                                "direct_pdf_version": result.version,
                                                "direct_pdf_license": result.license})
        return payload


def _page_excerpt(reader: PdfReader, index: int, limit: int) -> tuple[str, bool, str]:
    try:
        page = reader.pages[index]
        contents = page.get_contents()
        if contents is None:
            return "", False, "该物理页没有可提取文本"
        if len(contents.get_data()) > MAX_PAGE_CONTENT_BYTES:
            return "", False, "该物理页内容超出提取限制"
        text = " ".join((page.extract_text() or "").split())
    except Exception:
        return "", False, "无法解析该物理页的文本"
    return text[:limit], len(text) > limit, "" if text else "该物理页没有可提取文本"


def _valid_pages(pages: list[int] | None) -> bool:
    return pages is None or (
        isinstance(pages, list) and 1 <= len(pages) <= MAX_READ_PAGES
        and all(type(page) is int and page >= 1 for page in pages) and len(set(pages)) == len(pages)
    )


def _search_patterns(terms: list[str] | None) -> list[tuple[str, re.Pattern[str]]]:
    patterns = []
    seen = set()
    for term in terms or []:
        if not isinstance(term, str):
            continue
        label = " ".join(term.split())
        key = _CJK_SPACING.sub("", label.casefold())
        if key in seen or len(key) > MAX_SEARCH_TERM_CHARS or not any(char.isalnum() for char in key):
            continue
        seen.add(key)
        body = re.escape(key[0])
        for previous, current in zip(key, key[1:]):
            if _CJK.fullmatch(previous) or _CJK.fullmatch(current):
                body += " ?"
            body += re.escape(current)
        if _NON_CJK_WORD.fullmatch(key[0]):
            body = rf"(?<!{_NON_CJK_WORD.pattern})" + body
        if _NON_CJK_WORD.fullmatch(key[-1]):
            body += rf"(?!{_NON_CJK_WORD.pattern})"
        patterns.append((label, re.compile(body)))
        if len(patterns) == MAX_SEARCH_TERMS:
            break
    return patterns


def _keyword_excerpt(text: str, truncated: bool, patterns: list[tuple[str, re.Pattern[str]]]) -> tuple[tuple, dict] | None:
    folded = text.casefold()
    matches = [(m.start(), m.end(), label) for label, pattern in patterns
               for m in islice(pattern.finditer(folded), MAX_TERM_HITS_PER_PAGE)]
    if not matches:
        return None
    # Case folding can expand one character. Map match spans back to the extracted page text.
    if len(folded) != len(text):
        offsets = [index for index, char in enumerate(text) for _ in char.casefold()]
        matches = [(offsets[start], offsets[end - 1] + 1, label) for start, end, label in matches]
    starts = sorted({max(0, start - KEYWORD_EXCERPT_CHARS // 4) for start, _, _ in matches})
    best = None
    for start in starts:
        end = start + KEYWORD_EXCERPT_CHARS
        hit_labels = [label for left, right, label in matches if start <= left and right <= end]
        unique_labels = set(hit_labels)
        excerpt = text[start:end]
        evidence_markers = {m.group().casefold() for m in _EVIDENCE_MARKERS.finditer(excerpt)}
        score = (len(unique_labels), min(len(evidence_markers), 3), min(len(hit_labels), 12))
        if best is None or score > best[0]:
            best = (score, {"text": excerpt, "start": start, "truncated": truncated or start > 0 or end < len(text),
                            "matched_terms": [label for label, _ in patterns if label in unique_labels], "detail": ""})
    score, excerpt = best
    substantive = not bool(_REFERENCE_HEADING.match(text[:120]))
    return (substantive, *score), excerpt


def _scan_pdf(reader: PdfReader, provenance: dict, patterns: list[tuple[str, re.Pattern[str]]]) -> dict:
    page_count = provenance["page_count"]
    scanned_pages = min(page_count, MAX_SCAN_PAGES)
    scan_truncated = scanned_pages < page_count
    matches, opening, unreadable = [], [], []
    for page in range(1, scanned_pages + 1):
        text, truncated, detail = _page_excerpt(reader, page - 1, MAX_SCAN_PAGE_CHARS)
        scan_truncated = scan_truncated or truncated
        fallback = opening if text else unreadable
        if len(fallback) < INITIAL_READ_PAGES:
            fallback.append({"page": page, "text": text[:MAX_PAGE_CHARS], "start": 0, "matched_terms": [],
                             "truncated": truncated or len(text) > MAX_PAGE_CHARS, "detail": detail})
        if match := _keyword_excerpt(text, truncated, patterns):
            score, excerpt = match
            matches.append((score, {"page": page, **excerpt}))
    best = sorted(matches, key=lambda match: match[0], reverse=True)[:INITIAL_READ_PAGES]
    return {**provenance, "status": "read", "index_truncated": False,
            "search_method": "keyword" if best else "opening", "scanned_pages": scanned_pages,
            "scan_truncated": scan_truncated, "pages": [excerpt for _, excerpt in best] if best else opening or unreadable}


def _inspect_bytes(data: bytes, provenance: dict, pages: list[int] | None, *, read_start: bool = False,
                   search_terms: list[str] | None = None) -> dict:
    if not (isinstance(data, bytes) and len(data) <= pdfs.MAX_PDF_BYTES
            and hashlib.sha256(data).hexdigest() == provenance["sha256"]):
        return {**provenance, "status": "unavailable", "detail": "本地 PDF 与保存的文件哈希不一致"}

    try:
        local = provenance.get("local_only")
        reader = library.open_pdf_reader(data) if local else PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not local:
            return {**provenance, "status": "unavailable", "detail": "该 PDF 已加密，无法提取文本"}
        if reader.is_encrypted and not (reader.user_access_permissions or 0) & UserAccessPermissions.EXTRACT:
            return {**provenance, "status": "unavailable", "detail": "馆藏 PDF 不允许提取文本，可在阅读器查看"}
        page_count = len(reader.pages)
    except PermissionError as exc:
        return {**provenance, "status": "unavailable", "detail": str(exc)}
    except Exception:
        return {**provenance, "status": "unavailable", "detail": "无法解析 PDF 的物理页索引"}
    provenance["page_count"] = page_count
    if not page_count:
        return {**provenance, "status": "unavailable", "detail": "PDF 没有可提取的物理页"}
    if pages and any(page > page_count for page in pages):
        return {**provenance, "status": "unavailable", "detail": "请求的物理页码超出了 PDF 总页数"}

    if pages is None and read_start and (patterns := _search_patterns(search_terms)):
        return _scan_pdf(reader, provenance, patterns)

    index_only = pages is None and not read_start
    if index_only:
        selected = range(1, min(page_count, MAX_INDEX_PAGES) + 1)
        field, limit, status = "preview", MAX_PREVIEW_CHARS, "indexed"
    else:
        selected = pages if pages is not None else range(1, min(page_count, INITIAL_READ_PAGES) + 1)
        field, limit, status = "text", MAX_PAGE_CHARS, "read"
    excerpts = []
    for number in selected:
        excerpt, truncated, detail = _page_excerpt(reader, number - 1, limit)
        excerpts.append({"page": number, field: excerpt, "truncated": truncated, "detail": detail})
    return {**provenance, "status": status, "pages": excerpts,
            "index_truncated": index_only and page_count > MAX_INDEX_PAGES}


def inspect_pdf(store: Store, run_id: str, version: dict, *, mode: str, email: str = "",
                pages: list[int] | None = None, read_start: bool = False, search_terms: list[str] | None = None,
                fetcher: Callable[[dict, str], pdfs.PdfResult] | None = None) -> dict:
    """Read chosen pages, index previews, or locate keyword excerpts for an initial read."""
    provenance = {"version_id": version["id"], "source_url": version.get("url", ""),
                  "version": version.get("arxiv_version", ""), "license": "", "sha256": ""}
    if not _valid_pages(pages):
        return {**provenance, "status": "unavailable", "detail": "请输入 1 至 4 个不同的正整数物理页码"}
    try:
        info = cache_pdf(store, run_id, version, mode=mode, email=email, fetcher=fetcher)
        provenance.update(source_url=info.get("source") or provenance["source_url"],
                          version=info.get("version") or provenance["version"],
                          license=info.get("license") or "", sha256=info.get("hash") or "")
        if info["status"] != "downloaded":
            return {**provenance, "status": "unavailable", "pdf_status": info["status"],
                    "detail": info["detail"] or "没有可核对的开放全文"}
        with pdf_path(store, run_id, version["id"]).open("rb") as file:
            data = file.read(pdfs.MAX_PDF_BYTES + 1)
    except OSError:
        return {**provenance, "status": "unavailable", "detail": "无法访问本地 PDF 缓存"}
    return _inspect_bytes(data, provenance, pages, read_start=read_start, search_terms=search_terms)


def inspect_library_pdf(store: Store, run_id: str, version: dict, *, pages: list[int] | None = None) -> dict:
    """Read a version's already imported attachment for local inspection only."""
    version_id = version["id"]
    provenance = {"version_id": version_id, "source_url": version.get("url") or "", "sha256": "",
                  "local_only": True, "version": "", "license": ""}
    if not _valid_pages(pages):
        return {**provenance, "status": "unavailable", "detail": "请输入 1 至 4 个不同的正整数物理页码"}
    if document := store.library_document(run_id, version_id):
        provenance.update(sha256=document["sha256"], provider=document["provider"], filename=document["filename"],
                          pdf_url=f"/api/runs/{run_id}/versions/{version_id}/library/pdf")
        return _inspect_bytes(document["pdf"], provenance, pages)
    return {**provenance, "status": "unavailable", "detail": "该版本尚未导入馆藏 PDF"}
