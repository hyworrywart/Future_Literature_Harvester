"""Bounded requests and normalization for public bibliographic indexes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx

from . import settings

ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_OAI = "https://oaipmh.arxiv.org/oai"
CROSSREF_API = "https://api.crossref.org/v1/works"
OPENALEX_API = "https://api.openalex.org/works"
DBLP_API = "https://dblp.org/search/publ/api"
EUROPEPMC_API = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
PAGE_SIZE = 10
MAX_METADATA_BYTES = 2_000_000
OPENALEX_RETRY_DELAY = 8.0
OPENALEX_MAX_INLINE_WAIT = 15.0
OPENALEX_METRIC_MAX_REQUESTS = 4
OPENALEX_METRIC_BATCH_SIZE = 40
OPENALEX_METRIC_MAX_QUERY_LENGTH = 6000
USER_AGENT = "LiteratureHarvester/0.1 (local research tool)"
ATOM = {
    "a": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "open": "http://a9.com/-/spec/opensearch/1.1/",
}
ARXIV_IDENTIFIER = re.compile(r"(?P<base>\d{4}\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})(?P<version>v[1-9]\d*)?", re.I)
DOI_PATTERN = re.compile(r"10\.\d{4,}/\S+", re.I)
ARXIV_DOI_PREFIX = "10.48550/arxiv."
CROSSREF_VERSION_RELATIONS = ("is-preprint-of", "has-preprint")
CROSSREF_SCHOLARLY_TYPES = {"book-chapter", "dissertation", "journal-article", "posted-content",
                            "proceedings-article", "report"}
_arxiv_lock = threading.Lock()
_arxiv_available_at = 0.0
_openalex_lock = threading.Lock()
_openalex_cooldown_until = 0.0
_openalex_pause_reason = ""
_openalex_credential_id = b""
_dblp_lock = threading.Lock()
_dblp_available_at = 0.0


@dataclass(frozen=True)
class Page:
    records: list[dict]
    next_cursor: str | None
    request_url: str
    raw: bytes


class SourceError(Exception):
    def __init__(self, message: str, *, request_url: str = "", retryable: bool = False,
                 retry_after: float | None = None, interaction: str | None = None, rate_limited: bool = False,
                 status_code: int | None = None):
        super().__init__(message)
        self.request_url = request_url
        self.retryable = retryable
        self.retry_after = retry_after
        self.interaction = interaction
        self.rate_limited = rate_limited
        self.status_code = status_code


def normalize_doi(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip(), flags=re.I)
    value = unquote(value).strip().lower()
    return value if DOI_PATTERN.fullmatch(value) else ""


def arxiv_identifier(value: str) -> tuple[str, str]:
    match = ARXIV_IDENTIFIER.fullmatch(value)
    if not match:
        return "", ""
    return match["base"].lower(), (match["version"] or "").lower()


def _space(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _first_text(value: object) -> str:
    if not isinstance(value, list):
        return ""
    return next((item.strip() for item in value if isinstance(item, str) and item.strip()), "")


class _Abstract(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.rsplit(":", 1)[-1] in {"p", "title", "sec", "br"}:
            self.parts.append(" ")


def _clean_abstract(value: object) -> str:
    if not isinstance(value, str):
        return ""
    parser = _Abstract()
    parser.feed(value)
    parser.close()
    return _space("".join(parser.parts))


def _safe_arxiv_pdf(value: str, expected_id: str) -> str:
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or url.netloc.lower() not in {"arxiv.org", "www.arxiv.org"}
                or url.path.removeprefix("/pdf/").removesuffix(".pdf").lower() != expected_id.lower()
                or not url.path.startswith("/pdf/")):
            return ""
    except ValueError:
        return ""
    return f"https://arxiv.org/pdf/{expected_id}"


def _parse_atom(content: bytes) -> tuple[list[dict], int, int | None]:
    # Adapted from SearchOS at 0aa92ba, arxiv-search/scripts/search.py.
    # Copyright (c) 2026 SearchOS contributors. MIT License (see LICENSE-SearchOS).
    root = ET.fromstring(content)
    if root.tag != f"{{{ATOM['a']}}}feed":
        raise ValueError("arXiv returned an invalid Atom feed")
    records = []
    entries = root.findall("a:entry", ATOM)
    for entry in entries:
        source = entry.findtext("a:id", default="", namespaces=ATOM).strip()
        if "api/errors" in source:
            raise ValueError(_space(entry.findtext("a:summary", namespaces=ATOM)) or "arXiv API error")
        base, version = arxiv_identifier(urlsplit(source).path.removeprefix("/abs/"))
        title = _space(entry.findtext("a:title", namespaces=ATOM))
        if not base or not title:
            continue
        source_id = base + version
        summary = _space(entry.findtext("a:summary", namespaces=ATOM))
        date = _space(entry.findtext("a:published", namespaces=ATOM)).split("T", 1)[0]
        authors = [_space(author.findtext("a:name", namespaces=ATOM))
                   for author in entry.findall("a:author", ATOM)]
        doi = normalize_doi(entry.findtext("arxiv:doi", namespaces=ATOM))
        if doi == ARXIV_DOI_PREFIX + base:
            own_doi, related = doi, []
        else:
            own_doi, related = "", [doi] if doi else []
        pdf = next((url for link in entry.findall("a:link", ATOM)
                    if link.get("title") == "pdf"
                    if (url := _safe_arxiv_pdf(link.get("href", ""), source_id))), "")
        records.append({
            "provider": "arxiv", "source_id": source_id, "url": f"https://arxiv.org/abs/{source_id}",
            "title": title, "authors": [author for author in authors if author],
            "year": int(date[:4]) if len(date) >= 4 and date[:4].isascii() and date[:4].isdigit() else None,
            "date": date, "publication_dates": {"preprint": date} if date else {},
            "abstract": summary, "doi": own_doi, "arxiv_id": base,
            "arxiv_version": version, "related_dois": related,
            "venue": _space(entry.findtext("arxiv:journal_ref", namespaces=ATOM)),
            "kind": "preprint", "publication_type": "posted-content", "pdf_url": pdf,
        })
    value = root.findtext("open:totalResults", default="", namespaces=ATOM)
    total = int(value) if value.isascii() and value.isdigit() else None
    return records, len(entries), total


def parse_atom(content: bytes) -> list[dict]:
    return _parse_atom(content)[0]


def _crossref_partial_date(value: object) -> str:
    date_parts = value.get("date-parts") if isinstance(value, dict) else None
    parts = date_parts[0] if isinstance(date_parts, list) and date_parts else None
    if not isinstance(parts, list) or not parts or type(parts[0]) is not int or not 1 <= parts[0] <= 9999:
        return ""
    year = parts[0]
    if len(parts) < 2 or type(parts[1]) is not int or not 1 <= parts[1] <= 12:
        return f"{year:04d}"
    month = parts[1]
    if len(parts) > 2 and type(parts[2]) is int:
        try:
            return date(year, month, parts[2]).isoformat()
        except ValueError:
            pass
    return f"{year:04d}-{month:02d}"


def _crossref_dates(item: dict) -> dict[str, str]:
    issue = item.get("journal-issue")
    return {role: day for role, value in (
        ("online_first", item.get("published-online")), ("print", item.get("published-print")),
        ("issue", (issue.get("published-print") or issue.get("published-online")) if isinstance(issue, dict) else None),
        ("preprint", item.get("posted")), ("issued", item.get("issued")),
        ("unspecified", item.get("published")),
    ) if (day := _crossref_partial_date(value))}


def _crossref_date(item: dict) -> tuple[int | None, str]:
    dates = _crossref_dates(item)
    value = next((dates[key] for key in ("unspecified", "online_first", "print", "issued", "preprint", "issue")
                  if key in dates), "")
    return (int(value[:4]), value) if value else (None, "")


def crossref_pdf_candidates(item: dict) -> list[dict]:
    links = item.get("link")
    if not isinstance(links, list):
        return []
    versions = {"vor": "publishedVersion", "am": "acceptedVersion", "smur": "submittedVersion"}
    candidates = []
    for link in links:
        if not isinstance(link, dict) or _space(link.get("content-type")).lower() != "application/pdf":
            continue
        url = _space(link.get("URL"))
        if url.startswith("https://") and link.get("intended-application") != "similarity-checking":
            entry = {"url": url, "version": versions.get(_space(link.get("content-version")), "")}
            if entry not in candidates:
                candidates.append(entry)
    return candidates


def _crossref_item(item: dict) -> dict | None:
    publication_type = _space(item.get("type"))
    doi = normalize_doi(item.get("DOI"))
    title = _space(_first_text(item.get("title")))
    if publication_type not in CROSSREF_SCHOLARLY_TYPES or not doi or not title:
        return None
    related = []
    relations = item.get("relation")
    if isinstance(relations, dict):
        for key in CROSSREF_VERSION_RELATIONS:
            for entry in relations.get(key) or []:
                if isinstance(entry, dict) and entry.get("id-type") == "doi":
                    related_doi = normalize_doi(entry.get("id"))
                    if related_doi and related_doi != doi and related_doi not in related:
                        related.append(related_doi)
    authors = []
    for author in _list(item.get("author")):
        if not isinstance(author, dict):
            continue
        name = _space(author.get("name")) or _space(f"{author.get('given') or ''} {author.get('family') or ''}")
        if name:
            authors.append(name)
    year, date = _crossref_date(item)
    base, version = arxiv_identifier(doi.removeprefix(ARXIV_DOI_PREFIX)) if doi.startswith(ARXIV_DOI_PREFIX) else ("", "")
    kind = "preprint" if base or publication_type == "posted-content" else "published"
    return {
        "provider": "crossref", "source_id": doi, "url": f"https://doi.org/{quote(doi, safe='/')}",
        "title": title, "authors": authors, "year": year, "date": date,
        "publication_dates": _crossref_dates(item),
        "abstract": _clean_abstract(item.get("abstract")), "doi": doi, "arxiv_id": base,
        "arxiv_version": version, "related_dois": related,
        "venue": _space(_first_text(item.get("container-title"))), "kind": kind,
        "publication_type": publication_type, "pdf_url": "", "pdf_candidates": crossref_pdf_candidates(item),
    }


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(int(value)))
    except ValueError:
        try:
            return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def _openalex_rate_error(response: httpx.Response, request_url: str) -> SourceError:
    body = bytearray()
    payload = {}
    try:
        for chunk in response.iter_bytes(chunk_size=4096):
            body.extend(chunk)
            if len(body) > 8192:
                break
        else:
            payload = json.loads(body)
    except (ValueError, httpx.HTTPError):
        pass
    reason = payload.get("reason") if isinstance(payload, dict) else None
    delay = _retry_after(response.headers.get("Retry-After"))
    reset = _retry_after(response.headers.get("X-RateLimit-Reset"))
    daily = reason == "daily_budget" or (not reason and response.headers.get("X-RateLimit-Remaining") == "0")
    if daily:
        if delay is None and reset is None:
            reset = 86_400 - datetime.now(timezone.utc).timestamp() % 86_400
        return SourceError("OpenAlex 当日额度已用完", request_url=request_url, status_code=429,
                           retry_after=max(delay or 0, reset or 0), rate_limited=True)
    return SourceError("OpenAlex 请求限流（HTTP 429）", request_url=request_url, status_code=429,
                       retryable=True, retry_after=delay)


def _read_metadata(url: str, params: dict, *, contact: str = "", max_bytes: int = MAX_METADATA_BYTES,
                   bearer_token: str = "", timeout: float = 20.0, deadline: float | None = None) -> tuple[str, bytes]:
    headers = {"User-Agent": f"{USER_AGENT} (mailto:{contact})" if contact else USER_AGENT}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    request_url = str(httpx.URL(url, params=params))
    try:
        with httpx.stream("GET", request_url, headers=headers, timeout=timeout) as response:
            if not response.is_success:
                status = response.status_code
                if status == 429 and (url == OPENALEX_API or url.startswith(OPENALEX_API + "/")):
                    raise _openalex_rate_error(response, request_url)
                raise SourceError(
                    f"HTTP {status}", request_url=request_url,
                    retryable=status in {408, 429} or status >= 500,
                    retry_after=_retry_after(response.headers.get("Retry-After")),
                    status_code=status,
                )
            data = bytearray()
            for chunk in response.iter_bytes():
                if deadline is not None and time.monotonic() >= deadline:
                    raise SourceError("来源响应未在核验时限内完成", request_url=request_url, retryable=True)
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise SourceError("来源响应超过大小限制", request_url=request_url)
            return request_url, bytes(data)
    except httpx.RequestError as error:
        raise SourceError(f"网络请求失败（{type(error).__name__}）", request_url=request_url, retryable=True) from error
    except ImportError as error:
        raise SourceError(f"代理依赖不可用：{error}", request_url=request_url) from error


def read_arxiv_metadata(url: str, params: dict) -> tuple[str, bytes]:
    """Serialize requests to arXiv's legacy search and OAI interfaces."""
    global _arxiv_available_at
    with _arxiv_lock:
        time.sleep(max(0.0, _arxiv_available_at - time.monotonic()))
        _arxiv_available_at = time.monotonic() + 3.0
        try:
            return _read_metadata(url, params)
        except SourceError as error:
            if error.retry_after is not None:
                _arxiv_available_at = max(_arxiv_available_at, time.monotonic() + error.retry_after)
            raise


def _arxiv_query(query: str, start_year: int | None, end_year: int | None) -> str:
    # Accept edited arXiv field syntax as well as plain phrases shared with Crossref.
    if not re.search(r"\b(?:ti|au|abs|co|jr|cat|rn|all):", query, re.I):
        terms = [phrase or word for phrase, word in re.findall(r'"([^"]+)"|([^"\s]+)', query.replace("\\", " "))]
        query = " AND ".join(f'all:"{term}"' for term in terms) or 'all:""'
    if start_year is None and end_year is None:
        return query
    first = f"{start_year or 1900:04d}01010000"
    last = f"{end_year or 9999:04d}12312359"
    return f"({query}) AND submittedDate:[{first} TO {last}]"


def _fetch_arxiv(query: str, start_year: int | None, end_year: int | None, cursor: str | None) -> Page:
    start = int(cursor or 0)
    params = {
        "search_query": _arxiv_query(query, start_year, end_year),
        "start": start, "max_results": PAGE_SIZE, "sortBy": "relevance",
    }
    request_url, raw = read_arxiv_metadata(ARXIV_API, params)
    try:
        records, count, total = _parse_atom(raw)
    except (ValueError, ET.ParseError, OverflowError) as error:
        raise SourceError(f"arXiv 响应无法解析：{error}", request_url=request_url) from error
    next_position = start + count
    next_cursor = str(next_position) if count >= PAGE_SIZE and (total is None or next_position < total) else None
    return Page(records, next_cursor, request_url, raw)


def _fetch_crossref(query: str, start_year: int | None, end_year: int | None, cursor: str | None) -> Page:
    # Small runs stay well inside the offset limit. Offsets survive pauses
    # longer than Crossref's five-minute cursor expiry.
    offset = int(cursor or 0)
    params = {"query.bibliographic": query, "rows": PAGE_SIZE, "offset": offset}
    filters = []
    if start_year is not None:
        filters.append(f"from-pub-date:{start_year:04d}-01-01")
    if end_year is not None:
        filters.append(f"until-pub-date:{end_year:04d}-12-31")
    if filters:
        params["filter"] = ",".join(filters)
    contact = os.environ.get("HARVESTER_CONTACT_EMAIL", "").strip()
    if not re.fullmatch(r"[\x21-\x7e]+@[\x21-\x7e]+", contact):
        contact = ""
    request_url, raw = _read_metadata(CROSSREF_API, params, contact=contact)
    try:
        payload = json.loads(raw)
        message = payload["message"]
        items = message["items"]
        if payload.get("status") != "ok" or not isinstance(items, list):
            raise ValueError("expected a successful works response")
        records = [record for item in items if isinstance(item, dict)
                   if (record := _crossref_item(item)) is not None]
        total = message.get("total-results")
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise SourceError("Crossref 响应无法解析", request_url=request_url) from error
    next_offset = offset + len(items)
    more_rows = len(items) >= PAGE_SIZE and (type(total) is not int or next_offset < total)
    next_cursor = str(next_offset) if more_rows and next_offset + PAGE_SIZE <= 10_000 else None
    return Page(records, next_cursor, request_url, raw)


def _nested(item: object, *keys: str) -> object:
    for key in keys:
        if not isinstance(item, dict):
            return None
        item = item.get(key)
    return item


def _year(value: object) -> int | None:
    if type(value) is int and 1 <= value <= 9999:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}", value):
        return int(value) or None
    return None


def _arxiv_from_doi(doi: str) -> tuple[str, str]:
    if doi.startswith(ARXIV_DOI_PREFIX):
        return arxiv_identifier(doi.removeprefix(ARXIV_DOI_PREFIX))
    return "", ""


def _index_record(provider: str, source_id: str, url: str, title: str, *,
                  authors: list[str], year: int | None, date: str, abstract: str, doi: str,
                  venue: str, publication_type: str, preprint: bool) -> dict:
    base, version = _arxiv_from_doi(doi)
    return {
        "provider": provider, "source_id": source_id, "url": url, "title": title,
        "authors": [author for author in authors if author], "year": year, "date": date,
        "abstract": abstract, "doi": doi, "arxiv_id": base, "arxiv_version": version,
        "related_dois": [], "venue": venue, "kind": "preprint" if preprint or base else "published",
        "publication_type": publication_type, "pdf_url": "",
    }


def _list(value: object) -> list:
    return value if isinstance(value, list) else []


def _inverted_abstract(value: object) -> str:
    if not isinstance(value, dict):
        return ""
    # Sort provided positions without allocating memory based on their maximum value.
    positions = {
        position: word
        for word, offsets in value.items()
        for position in _list(offsets)
        if type(position) is int and position >= 0
    }
    return _space(" ".join(positions[position] for position in sorted(positions)))


def openalex_work_id(value: object) -> str:
    identifier = _space(value).removeprefix("https://openalex.org/").removeprefix("works/")
    return identifier if re.fullmatch(r"W[0-9]{1,31}", identifier) else ""


def _openalex_citation(item: dict, observed_at: str) -> dict | None:
    identifier = openalex_work_id(item.get("id"))
    count = item.get("cited_by_count")
    if not identifier or type(count) is not int or count < 0:
        return None
    return {"source": "openalex", "count": count, "openalex_id": identifier,
            "url": f"https://openalex.org/{identifier}", "observed_at": observed_at}


def _openalex_item(item: dict, observed_at: str) -> dict | None:
    source_id = openalex_work_id(item.get("id"))
    title = _space(item.get("display_name"))
    if not source_id or not title:
        return None
    publication_type = _space(item.get("type"))
    # A published Work may also list a preprint among its locations. Its own DOI
    # identifies the record, and secondary location URLs do not bind versions.
    record = _index_record(
        "openalex", source_id, f"https://openalex.org/{source_id}", title,
        authors=[_space(_nested(entry, "author", "display_name")) or _space(_nested(entry, "raw_author_name"))
                 for entry in _list(item.get("authorships"))],
        year=_year(item.get("publication_year")), date=_space(item.get("publication_date")),
        abstract=_inverted_abstract(item.get("abstract_inverted_index")), doi=normalize_doi(item.get("doi")),
        venue=_space(_nested(item, "primary_location", "source", "display_name")),
        publication_type=publication_type, preprint=publication_type == "preprint",
    )
    pmid = _space(_nested(item, "ids", "pmid")).rstrip("/").rsplit("/", 1)[-1]
    pmcid = _space(_nested(item, "ids", "pmcid")).rstrip("/").rsplit("/", 1)[-1]
    if re.fullmatch(r"[0-9]+", pmid):
        record["pmid"] = pmid
    if re.fullmatch(r"PMC[0-9]+", pmcid):
        record["pmcid"] = pmcid
    if metric := _openalex_citation(item, observed_at):
        record["openalex_citation"] = metric
    return record


def _read_openalex(params: dict, *, doi: str = "") -> tuple[str, bytes]:
    """Share OpenAlex cooldowns across search, metrics and OA lookups."""
    global _openalex_cooldown_until, _openalex_pause_reason, _openalex_credential_id
    url = f"{OPENALEX_API}/https://doi.org/{quote(doi, safe='/')}" if doi else OPENALEX_API
    while True:
        with _openalex_lock:
            key = settings.openalex_api_key()
            credential_id = hashlib.sha256(key.encode()).digest() if key else b""
            if credential_id != _openalex_credential_id:
                _openalex_credential_id = credential_id
                _openalex_cooldown_until = 0.0
                _openalex_pause_reason = ""
            wait = _openalex_cooldown_until - time.monotonic()
            if wait <= 0:
                break
            if _openalex_pause_reason:
                request_url = str(httpx.URL(url, params=params))
                raise SourceError(_openalex_pause_reason, request_url=request_url, status_code=429,
                                  retry_after=wait, rate_limited=True)
        time.sleep(wait)

    try:
        if key:
            return _read_metadata(url, params, bearer_token=key)
        return _read_metadata(url, params)
    except SourceError as error:
        if error.status_code == 429:
            if error.retry_after is None:
                error.retry_after = OPENALEX_RETRY_DELAY
            error.rate_limited = error.rate_limited or error.retry_after > OPENALEX_MAX_INLINE_WAIT
            cooldown_until = time.monotonic() + error.retry_after
            with _openalex_lock:
                if credential_id == _openalex_credential_id and cooldown_until > _openalex_cooldown_until:
                    _openalex_cooldown_until = cooldown_until
                    _openalex_pause_reason = str(error) if error.rate_limited else ""
        raise


def _openalex_results(request_url: str, raw: bytes) -> tuple[dict, list]:
    try:
        payload = json.loads(raw)
        items = payload["results"]
        if not isinstance(items, list):
            raise ValueError("expected a works result list")
    except (ValueError, TypeError, KeyError) as error:
        raise SourceError("OpenAlex 响应无法解析", request_url=request_url) from error
    return payload, items


def _fetch_openalex(query: str, start_year: int | None, end_year: int | None, cursor: str | None) -> Page:
    page = int(cursor or 1)
    params = {
        "search": query, "page": page, "per_page": PAGE_SIZE,
        "select": ("id,doi,display_name,publication_year,publication_date,type,authorships,"
                   "primary_location,abstract_inverted_index,ids,cited_by_count"),
    }
    filters = []
    if start_year is not None:
        filters.append(f"from_publication_date:{start_year:04d}-01-01")
    if end_year is not None:
        filters.append(f"to_publication_date:{end_year:04d}-12-31")
    if filters:
        params["filter"] = ",".join(filters)
    request_url, raw = _read_openalex(params)
    payload, items = _openalex_results(request_url, raw)
    observed_at = datetime.now(timezone.utc).isoformat()
    records = [record for item in items if isinstance(item, dict)
               if (record := _openalex_item(item, observed_at)) is not None]
    total = _nested(payload, "meta", "count")
    more = len(items) >= PAGE_SIZE and (type(total) is not int or page * PAGE_SIZE < total)
    next_cursor = str(page + 1) if more and (page + 1) * PAGE_SIZE <= 10_000 else None
    return Page(records, next_cursor, request_url, raw)


def _openalex_metric_params(field: str, identifiers: list[str]) -> dict:
    return {"filter": f"{field}:{'|'.join(identifiers)}", "select": "id,doi,cited_by_count", "per_page": 100}


def _openalex_metric_batches(field: str, targets: dict[str, list[str]]):
    identifiers: list[str] = []
    for identifier in targets:
        proposed = _openalex_metric_params(field, [*identifiers, identifier])
        too_long = len(str(httpx.URL(OPENALEX_API, params=proposed))) > OPENALEX_METRIC_MAX_QUERY_LENGTH
        if len(identifiers) == OPENALEX_METRIC_BATCH_SIZE or too_long:
            yield identifiers
            identifiers = []
        identifiers.append(identifier)
    if identifiers:
        yield identifiers


def _openalex_batch_citations(field: str, identifiers: list[str], payload: dict, items: list) -> dict:
    total = _nested(payload, "meta", "count")
    if field == "doi" and type(total) is int and total > len(items):
        raise SourceError("OpenAlex DOI 对照超出单页限制，无法确认唯一匹配")
    observed_at = datetime.now(timezone.utc).isoformat()
    matches: dict[str, dict] = {}
    ambiguous = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        key = normalize_doi(item.get("doi")) if field == "doi" else openalex_work_id(item.get("id"))
        if key not in identifiers:
            continue
        if key in matches and matches[key] != item:
            ambiguous.add(key)
        matches[key] = item
    return {key: metric for key, item in matches.items() if key not in ambiguous
            if (metric := _openalex_citation(item, observed_at)) is not None}


def fetch_openalex_citation_metrics(targets: list[dict], *, max_requests: int = OPENALEX_METRIC_MAX_REQUESTS) -> dict:
    """Batch exact DOI or known OpenAlex ID matches without changing the candidate set."""
    by_identifier: dict[str, dict[str, list[str]]] = {"doi": {}, "openalex": {}}
    for target in targets:
        if work_id := openalex_work_id(target.get("openalex_id")):
            by_identifier["openalex"].setdefault(work_id, []).append(target["version_id"])
        elif (doi := normalize_doi(target.get("doi"))) and len(doi) <= 250 and not any(c in doi for c in '|,+"'):
            by_identifier["doi"].setdefault(doi, []).append(target["version_id"])
    limit = min(OPENALEX_METRIC_MAX_REQUESTS, max(0, max_requests))
    metrics = {}
    attempts = []
    detail = ""
    for field, targets_by_key in by_identifier.items():
        for identifiers in _openalex_metric_batches(field, targets_by_key):
            if len(attempts) >= limit:
                detail = "OpenAlex 引用数查询额度已用完。"
                break
            versions = [version for identifier in identifiers for version in targets_by_key[identifier]]
            attempt = {"version_ids": versions, "request_url": ""}
            attempts.append(attempt)
            try:
                request_url, raw = _read_openalex(_openalex_metric_params(field, identifiers))
                attempt["request_url"] = request_url
                payload, items = _openalex_results(request_url, raw)
                matched = _openalex_batch_citations(field, identifiers, payload, items)
            except SourceError as error:
                detail = f"OpenAlex 引用数查询失败（{error}）。"
                attempt.update(status="failed", detail=detail, request_url=error.request_url or attempt["request_url"])
                break
            count = 0
            for identifier, metric in matched.items():
                for version_id in targets_by_key[identifier]:
                    metrics[version_id] = metric
                    count += 1
            attempt.update(status="success", matched_count=count)
        if detail:
            break
    return {"metrics": metrics, "requests_used": len(attempts), "detail": detail, "attempts": attempts,
            "attempted_version_ids": [version_id for attempt in attempts for version_id in attempt["version_ids"]]}


def _dblp_item(item: dict) -> dict | None:
    key = _space(item.get("key"))
    title = _clean_abstract(item.get("title"))
    if not key or not title:
        return None
    publication_type = _space(item.get("type"))
    authors = _nested(item, "authors", "author")
    authors = authors if isinstance(authors, list) else [authors]
    year = _year(item.get("year"))
    doi = normalize_doi(item.get("doi"))
    links = item.get("ee")
    for link in links if isinstance(links, list) else [links]:
        if not doi and isinstance(link, str) and re.match(r"^https?://(?:dx\.)?doi\.org/", link, re.I):
            doi = normalize_doi(link)
    return _index_record(
        "dblp", key, f"https://dblp.org/rec/{quote(key, safe='/')}", title,
        authors=[_space(_nested(author, "text")) or _space(author) for author in authors],
        doi=doi, year=year, date=f"{year:04d}" if year else "", abstract="", venue=_space(item.get("venue")),
        publication_type=publication_type, preprint=key.startswith("journals/corr/"),
    )


def _fetch_dblp(query: str, start_year: int | None, end_year: int | None, cursor: str | None) -> Page:
    global _dblp_available_at
    offset = int(cursor or 0)
    params = {"q": query, "format": "json", "h": PAGE_SIZE, "f": offset, "c": 0}
    with _dblp_lock:
        time.sleep(max(0.0, _dblp_available_at - time.monotonic()))
        _dblp_available_at = time.monotonic() + 2.0
        try:
            request_url, raw = _read_metadata(DBLP_API, params)
        except SourceError as error:
            if error.retry_after is not None:
                _dblp_available_at = max(_dblp_available_at, time.monotonic() + error.retry_after)
            raise
    if raw.lstrip().startswith(b"<"):
        raise SourceError("DBLP 返回了 HTML 页面，暂时无法使用其检索 API", request_url=request_url)
    try:
        payload = json.loads(raw)
        hits = payload["result"]["hits"]
        total = int(hits["@total"])
        items = hits.get("hit", [])
        if not isinstance(items, list):
            raise ValueError("expected a publication hit list")
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise SourceError("DBLP 响应无法解析", request_url=request_url) from error
    records = []
    for item in items:
        info = _nested(item, "info")
        if not isinstance(info, dict) or not (record := _dblp_item(info)):
            continue
        year = record["year"]
        if start_year is not None and (year is None or year < start_year):
            continue
        if end_year is not None and (year is None or year > end_year):
            continue
        records.append(record)
    next_offset = offset + len(items)
    next_cursor = str(next_offset) if items and next_offset < total else None
    return Page(records, next_cursor, request_url, raw)


def _europepmc_pdf_candidates(item: dict, source: str, identifier: str) -> list[dict]:
    license_name = _space(item.get("license"))
    if not license_name:
        return []
    pmcid = _space(item.get("pmcid")) or (identifier if source == "PMC" else "")
    manuscript_flags = [item.get(field) for field in ("authMan", "epmcAuthMan", "nihAuthMan")]
    if source == "PPR":
        version = "submittedVersion"
    elif source in {"MED", "PMC"} and re.fullmatch(r"PMC[0-9]+", pmcid):
        if "Y" in manuscript_flags:
            version = "acceptedVersion"
        elif item.get("authMan") == "N":
            version = "publishedVersion"
        else:
            return []
    else:
        return []

    candidates = []
    for entry in _list(_nested(item, "fullTextUrlList", "fullTextUrl")):
        if (_nested(entry, "site") != "Europe_PMC" or _nested(entry, "availabilityCode") != "OA"
                or _space(_nested(entry, "documentStyle")).lower() != "pdf"):
            continue
        link = _space(_nested(entry, "url"))
        try:
            url = urlsplit(link)
        except ValueError:
            continue
        if url.scheme != "https" or url.netloc.lower() not in {"europepmc.org", "www.europepmc.org"}:
            continue
        if source == "PPR":
            if url.path != "/api/fulltextRepo" or parse_qs(url.query).get("pprId") != [identifier]:
                continue
        elif url.path.split("/")[:3] != ["", "articles", pmcid]:
            continue
        candidate = {"url": link, "license": license_name, "version": version}
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _europepmc_item(item: dict) -> dict | None:
    source = _space(item.get("source"))
    identifier = _space(item.get("id"))
    title = _clean_abstract(item.get("title"))
    if not source or not identifier or not title:
        return None
    pub_types = [_space(value) for value in _list(_nested(item, "pubTypeList", "pubType"))]
    publication_type = "; ".join(value for value in pub_types if value) or _space(item.get("pubType"))
    authors = [_space(_nested(author, "fullName")) for author in _list(_nested(item, "authorList", "author"))]
    if not any(authors):
        authors = [_space(name) for name in _space(item.get("authorString")).split(",")]
    record = _index_record(
        "europepmc", f"{source}:{identifier}",
        f"https://europepmc.org/article/{quote(source, safe='')}/{quote(identifier, safe='')}", title,
        authors=authors, doi=normalize_doi(item.get("doi")), year=_year(item.get("pubYear")),
        date=_space(item.get("firstPublicationDate")), abstract=_clean_abstract(item.get("abstractText")),
        venue=_space(_nested(item, "journalInfo", "journal", "title")) or _space(item.get("journalTitle")),
        publication_type=publication_type, preprint=source == "PPR" or "preprint" in publication_type.lower(),
    )
    for id_field in ("pmid", "pmcid"):
        if value := _space(item.get(id_field)):
            record[id_field] = value
    if candidates := _europepmc_pdf_candidates(item, source, identifier):
        record["europepmc_pdf_candidates"] = candidates
    return record


def _fetch_europepmc(query: str, start_year: int | None, end_year: int | None, cursor: str | None) -> Page:
    if start_year is not None or end_year is not None:
        lower = f"{start_year:04d}" if start_year is not None else "*"
        upper = f"{end_year:04d}" if end_year is not None else "*"
        query = f"({query}) AND PUB_YEAR:[{lower} TO {upper}]"
    cursor_mark = cursor or "*"
    params = {"query": query, "format": "json", "resultType": "core", "pageSize": PAGE_SIZE,
              "cursorMark": cursor_mark}
    request_url, raw = _read_metadata(EUROPEPMC_API, params)
    try:
        payload = json.loads(raw)
        items = payload["resultList"]["result"]
        if not isinstance(items, list):
            raise ValueError("expected a publication result list")
    except (ValueError, TypeError, KeyError) as error:
        raise SourceError("Europe PMC 响应无法解析", request_url=request_url) from error
    records = [record for item in items if isinstance(item, dict)
               if (record := _europepmc_item(item)) is not None]
    next_mark = payload.get("nextCursorMark")
    total = payload.get("hitCount")
    more = len(items) >= PAGE_SIZE and (type(total) is not int or len(items) < total)
    next_cursor = next_mark if more and isinstance(next_mark, str) and next_mark not in {"", cursor_mark} else None
    return Page(records, next_cursor, request_url, raw)


def fetch_page(provider: str, query: str, start_year: int | None, end_year: int | None,
               cursor: str | None = None) -> Page:
    if provider == "arxiv":
        return _fetch_arxiv(query, start_year, end_year, cursor)
    if provider == "crossref":
        return _fetch_crossref(query, start_year, end_year, cursor)
    if provider == "openalex":
        return _fetch_openalex(query, start_year, end_year, cursor)
    if provider == "dblp":
        return _fetch_dblp(query, start_year, end_year, cursor)
    if provider == "europepmc":
        return _fetch_europepmc(query, start_year, end_year, cursor)
    if provider == "cnki":
        from . import cnki

        return cnki.fetch_page(query, start_year, end_year, cursor)
    raise ValueError(f"unsupported provider: {provider}")
