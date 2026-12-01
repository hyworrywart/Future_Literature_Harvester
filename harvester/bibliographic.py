"""Check catalogued versions against exact records from bibliographic authorities."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from html.parser import HTMLParser
import json
import os
import re
from threading import Lock
from time import monotonic, sleep, time
import unicodedata
from urllib.parse import quote, urlsplit

from . import sources
from .library import cnki_detail_url


DATACITE_API = "https://api.datacite.org/dois"
REQUEST_LIMIT = 96
WALL_SECONDS = 75
REQUEST_TIMEOUT = 10
BATCH_WALL_SECONDS = 15
BATCH_VERSION_LIMIT = 4
CNKI_LOCATOR_WALL_SECONDS = 60
CNKI_LOCATOR_MAX_PER_RUN = 3
_crossref_lock = Lock()
_crossref_next = 0.0


class _VerificationDeferred(sources.SourceError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _doi_url(doi: str) -> str:
    return f"https://doi.org/{quote(doi, safe='/')}" if doi else ""


def _safe_publisher_url(value: object) -> str:
    try:
        url = urlsplit(value) if isinstance(value, str) else None
        if url and url.scheme in {"http", "https"} and url.hostname and not (url.username or url.password):
            return value
    except ValueError:
        pass
    return ""


def _time_limit(deadline: float | None) -> float:
    if deadline is None:
        return REQUEST_TIMEOUT
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _VerificationDeferred("wall_limit", "已达到题录核验时限")
    return min(remaining, REQUEST_TIMEOUT)


def lookup_doi(doi: str, *, deadline: float | None = None) -> sources.Page:
    """Read one exact Crossref DOI; usable as a narrowly scoped retrieval step."""
    global _crossref_next
    doi = sources.normalize_doi(doi)
    if not doi or len(doi) > 512:
        raise sources.SourceError("无有效 DOI 可核验")
    url = f"{sources.CROSSREF_API}/{quote(doi, safe='')}"
    contact = os.getenv("HARVESTER_CONTACT_EMAIL", "").strip()
    if not re.fullmatch(r"[\x21-\x7e]+@[\x21-\x7e]+", contact):
        contact = ""
    # Crossref's public DOI endpoint permits five requests/s and one concurrent request.
    with _crossref_lock:
        wait = _crossref_next - monotonic()
        if wait > 0:
            sleep(min(wait, _time_limit(deadline)))
        timeout = _time_limit(deadline)
        _crossref_next = monotonic() + 0.21
        request_url, raw = sources._read_metadata(url, {}, contact=contact, timeout=timeout, deadline=deadline)
    try:
        payload = json.loads(raw)
        item = payload["message"]
        if payload["status"] != "ok" or sources.normalize_doi(item.get("DOI")) != doi:
            raise ValueError("unexpected DOI")
        record = sources._crossref_item(item)
        if not record:
            raise ValueError("no scholarly bibliography")
    except (ValueError, AttributeError, KeyError, TypeError) as error:
        raise sources.SourceError("Crossref 未返回与该 DOI 一致的学术题录", request_url=request_url) from error
    record["publisher_url"] = _safe_publisher_url(sources._nested(item, "resource", "primary", "URL"))
    return sources.Page([record], None, request_url, raw)


def _iso_date(value: object) -> str:
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?", value):
        return ""
    try:
        date.fromisoformat(value + {4: "-01-01", 7: "-01", 10: ""}[len(value)])
    except ValueError:
        return ""
    return value


def lookup_datacite_doi(doi: str, *, deadline: float | None = None) -> sources.Page:
    doi = sources.normalize_doi(doi)
    if not doi or len(doi) > 512:
        raise sources.SourceError("无有效 DOI 可核验")
    url = f"{DATACITE_API}/{quote(doi, safe='')}"
    request_url, raw = sources._read_metadata(url, {}, timeout=_time_limit(deadline), deadline=deadline)
    try:
        payload = json.loads(raw)["data"]["attributes"]
        title = next((name for item in sources._list(payload.get("titles"))
                      if (name := sources._space(sources._nested(item, "title")))), "")
        if not title or sources.normalize_doi(payload.get("doi")) != doi:
            raise ValueError("unexpected DOI or missing title")
        authors = []
        for creator in sources._list(payload.get("creators")):
            if isinstance(creator, dict):
                first = sources._space(creator.get("givenName"))
                last = sources._space(creator.get("familyName"))
                name = f"{first} {last}".strip() or sources._space(creator.get("name"))
                if name:
                    authors.append(name)
        publication_date = _iso_date(payload.get("publicationYear"))
        kind = sources._nested(payload, "types", "resourceTypeGeneral")
        publication_type = {"JournalArticle": "journal-article", "ConferencePaper": "proceedings-article",
                            "Dissertation": "dissertation", "BookChapter": "book-chapter",
                            "Report": "report", "Preprint": "posted-content"}.get(kind, "")
        base, _ = sources._arxiv_from_doi(doi)
        if not publication_type and not base and kind not in {"Text", None}:
            raise ValueError("not a bibliographic work")
        preprint = bool(base or kind == "Preprint")
        record = sources._index_record("datacite", doi, _doi_url(doi), title, authors=authors, abstract="", venue="",
                                       date=publication_date, year=int(publication_date) if publication_date else None,
                                       preprint=preprint, doi=doi, publication_type=publication_type)
        if publication_date:
            record["publication_dates"] = {"preprint" if preprint else "unspecified": publication_date}
        record["publisher_url"] = _safe_publisher_url(payload.get("url"))
    except (ValueError, AttributeError, KeyError, TypeError) as error:
        raise sources.SourceError("DataCite 未返回与该 DOI 一致的学术题录", request_url=request_url) from error
    return sources.Page([record], None, request_url, raw)


class _CitationMetadata(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, list] = {}

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        meta = dict(attrs)
        name = (meta.get("name") or "").lower()
        content = sources._space(meta.get("content"))
        if name.startswith("citation_") and content:
            self.fields.setdefault(name, []).append(content)

    def value(self, suffix: str) -> str:
        return next(iter(self.fields.get("citation_" + suffix, [])), "")


def _read_cnki(url: str, *, deadline: float) -> tuple[dict, str]:
    request_url, raw = sources._read_metadata(url, {}, timeout=_time_limit(deadline), deadline=deadline)
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            html = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise sources.SourceError("知网详情页编码无法识别", request_url=request_url)
    parser = _CitationMetadata()
    parser.feed(html)
    parser.close()
    title = parser.value("title")
    if not title:
        raise sources.SourceError("知网详情页未提供可核对的题录，可能需要馆藏访问", request_url=request_url)
    marked_date = (parser.value("publication_date") or parser.value("date")).replace("/", "-")
    recorded_date = _iso_date(marked_date)
    return {"provider": "cnki", "url": url, "title": title,
            "authors": parser.fields.get("citation_author", []), "venue": parser.value("journal_title"),
            "doi": sources.normalize_doi(parser.value("doi")), "kind": "published",
            "publication_dates": {"unspecified": recorded_date} if recorded_date else {}}, request_url


def _source_fields(version: dict, provider: str, source_id: str, url: str, names: tuple[str, ...]) -> dict:
    provenance = version.get("provenance", {})
    return {name: entry["value"] for name in names
            if (entry := next((item for item in provenance.get(name, [])
                               if (item.get("provider"), item.get("source_id"), item.get("url"))
                               == (provider, source_id, url)), None)) is not None}


def _stored_arxiv(version: dict) -> dict | None:
    base, revision = version.get("arxiv_id") or "", version.get("arxiv_version") or ""
    source_id = base + revision
    if not base or not revision or sources.arxiv_identifier(source_id) != (base, revision):
        return None
    url = f"https://arxiv.org/abs/{source_id}"
    fields = _source_fields(version, "arxiv", source_id, url, ("title", "authors", "doi", "date", "publication_dates"))
    if "title" not in fields:
        return None
    if not fields.get("publication_dates") and fields.get("date"):
        fields["publication_dates"] = {"preprint": fields["date"]}
    return {**fields, "provider": "arxiv", "url": url, "arxiv_id": base,
            "arxiv_version": revision, "kind": "preprint"}


def _stored_opaj(version: dict) -> dict | None:
    doi = sources.normalize_doi(version.get("doi"))
    titles = [item for item in version.get("provenance", {}).get("title", [])
              if item.get("provider") == "opaj" and item.get("source_id") == doi]
    if not doi or not titles:
        return None
    from .publisher import _opaj_url

    for item in titles:
        if not (url := _opaj_url(item.get("url"))) or url != item.get("request_url"):
            continue
        fields = _source_fields(version, "opaj", doi, url, ("title", "authors", "venue", "doi", "publication_dates"))
        if all(fields.get(name) for name in ("title", "authors", "venue", "publication_dates")) and fields.get("doi") == doi:
            return {**fields, "provider": "opaj", "url": url, "publisher_url": url, "kind": "published"}
    return None


def source_only(version: dict) -> dict:
    doi = sources.normalize_doi(version.get("doi"))
    detail = cnki_detail_url(version)
    source_url = version.get("url") or ""
    if version.get("provider") == "cnki":
        source_url = detail or "https://kns.cnki.net/kns8s/search"
        article_url = detail or _doi_url(doi)
    else:
        article_url = detail or _doi_url(doi) or source_url
    return {"status": "source_only", "authority": "", "url": article_url, "source_url": source_url,
            "request_url": "", "checked_at": None, "fields": {}, "conflicts": [], "warnings": [],
            "detail": "已保留来源题录，等待按文章标识核对。"}


def _unavailable(version: dict, detail: str, reason: str, authority: str = "", request_url: str = "") -> dict:
    return {**source_only(version), "status": "unavailable", "authority": authority,
            "request_url": request_url, "detail": detail, "failure_reason": reason,
            "checked_at": datetime.now(timezone.utc).isoformat()}


def _key(value: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum())


def _title_key(value: str) -> str:
    return " ".join(re.findall(r"[\w+#]+", unicodedata.normalize("NFKC", value).casefold()))


def _author_key(name: str) -> str:
    return _key(" ".join(reversed(name.split(",", 1)))) if "," in name else _key(name)


def _author_keys(value: list[str]) -> tuple[str, ...]:
    return tuple(map(_author_key, value))


def _author_name_order_variant(observed: list[str], authority: list[str]) -> bool:
    if len(observed) != len(authority):
        return False
    # Keep author positions fixed. Only a full two-part name in either display order qualifies.
    for left, right in zip(observed, authority):
        if _author_key(left) == _author_key(right):
            continue
        parts = tuple(_key(part) for part in left.replace(",", " ").split())
        expected = tuple(_key(part) for part in right.replace(",", " ").split())
        if len(parts) != 2 or not all(len(part) > 1 for part in parts) or parts != expected[::-1]:
            return False
    return True


def _compatible_date(left: str, right: str) -> bool:
    return left == right or left.startswith(right + "-") or right.startswith(left + "-")


def _citation_date(dates: dict, kind: str) -> str:
    roles = ("preprint", "issued", "unspecified", "online_first") if kind == "preprint" else (
        "issue", "print", "online_first", "issued", "unspecified",
    )
    return next((dates[role] for role in roles if dates.get(role)), "")


def _date_differences(version: dict, dates: dict) -> list[dict]:
    differences = []
    observed_dates = version.get("provenance", {}).get("publication_dates", [])
    if not observed_dates and version.get("publication_dates"):
        observed_dates = [{"value": version["publication_dates"], "provider": version.get("provider", "")}]
    for item in observed_dates:
        for role, observed in item["value"].items():
            targets = list(dates.values()) if role == "unspecified" else [dates[role]] if role in dates else []
            if targets and not any(_compatible_date(observed, target) for target in targets):
                difference = {"field": "publication_dates." + role, "observed": observed,
                              "authoritative": targets[0] if len(targets) == 1 else dates,
                              "provider": item.get("provider", "")}
                if role == "unspecified":
                    difference["reason"] = "date_role_unspecified"
                elif observed[:4] == targets[0][:4]:
                    difference["reason"] = "date_within_year"
                if difference not in differences:
                    differences.append(difference)
    date_sightings = version.get("provenance", {}).get("date", [])
    if not date_sightings and version.get("date") and not observed_dates:
        date_sightings = [{"value": version["date"], "provider": version.get("provider", "")}]
    known_dates = {item.get("provider", "") for item in observed_dates}
    for item in date_sightings:
        observed = _iso_date(item["value"])
        if (dates and observed and item.get("provider", "") not in known_dates
                and not any(_compatible_date(observed, day) for day in dates.values())):
            difference = {"field": "publication_dates.unspecified", "observed": observed,
                          "authoritative": dates, "provider": item.get("provider", ""),
                          "reason": "date_role_unspecified"}
            if difference not in differences:
                differences.append(difference)
    return differences


def compare(version: dict, authority: dict, request_url: str) -> dict:
    """Retain sightings and supply the authoritative values separately."""
    fields = {name: authority[name] for name in (
        "title", "authors", "doi", "kind", "venue", "arxiv_id", "arxiv_version", "publication_dates",
    ) if authority.get(name)}
    conflicts, warnings, omitted = [], [], []
    anchored = (fields.get("doi") and sources.normalize_doi(version.get("doi")) == fields["doi"]
                or fields.get("arxiv_version") and fields.get("arxiv_id") == version.get("arxiv_id")
                and fields["arxiv_version"] == version.get("arxiv_version"))
    for name, normalizer in (("title", _title_key), ("doi", sources.normalize_doi), ("kind", str),
                             ("arxiv_id", str), ("arxiv_version", str), ("authors", _author_keys)):
        actual = fields.get(name)
        if not actual:
            if name in {"title", "authors"} or (name == "doi" and version.get(name)):
                omitted.append(name)
            continue
        sightings = version.get("provenance", {}).get(name, [])
        observations = [(item["value"], item.get("provider", "")) for item in sightings]
        if version.get(name) and not sightings:
            observations = [(version[name], version.get("provider", ""))]
        for observed, provider in observations:
            difference = {"field": name, "observed": observed, "authoritative": actual, "provider": provider}
            if normalizer(observed) == normalizer(actual):
                continue
            if (name == "authors" and anchored and not conflicts
                    and _author_name_order_variant(observed, actual)):
                warning = {**difference, "reason": "author_name_order"}
                if warning not in warnings:
                    warnings.append(warning)
            elif difference not in conflicts:
                conflicts.append(difference)
    dates = fields.get("publication_dates", {})
    if not dates:
        omitted.append("publication_dates")
    identity_match = not conflicts and "title" not in omitted
    citation_date = _citation_date(dates, authority.get("kind", "")) if identity_match and not omitted else ""
    for difference in _date_differences(version, dates):
        (warnings if difference.get("reason") else conflicts).append(difference)
    status = "conflict" if conflicts else ("unavailable" if omitted else "verified")
    detail = {"conflict": "来源题录与核验记录存在实质差异。", "unavailable": "核验来源缺少必要字段。",
              "verified": "已按文章标识核对题名、作者与发表日期。"}[status]
    if status == "verified" and warnings:
        detail += "另有字段差异，已保留双方记录。"
    return {"status": status, "authority": authority["provider"], "url": authority["url"],
            "publisher_url": authority.get("publisher_url", ""), "request_url": request_url,
            "source_url": source_only(version)["source_url"],
            "checked_at": datetime.now(timezone.utc).isoformat(), "fields": fields,
            "conflicts": conflicts, "warnings": warnings, "citation_date": citation_date, "detail": detail,
            "identity_match": identity_match, **({"failure_reason": "missing_fields"} if omitted else {})}


def review_receipt(version: dict, receipt: dict | None) -> dict:
    """Apply the current distinction to existing receipts with the authority fields on file."""
    if not receipt or receipt.get("status") in {"unavailable", "source_only"}:
        if record := _stored_opaj(version):
            checked = compare(version, record, record["url"])
            return {**checked, "checked_at": None, "requests_used": (receipt or {}).get("requests_used", 0)}
    if not receipt:
        return source_only(version)
    if receipt.get("status") == "source_only" and "可用于独立核验" in receipt.get("detail", ""):
        return {"failure_reason": "missing_identifier", **receipt}
    if receipt.get("status") == "unavailable" and "failure_reason" not in receipt:
        detail = receipt.get("detail", "")
        reasons = {"已达到题录核验时限": "wall_limit", "已达到本次题录核验请求上限": "request_limit",
                   "Timeout": "request_timeout", "限流": "source_limited",
                   "来源未收录该标识": "outside_checked_registries", "缺少必要字段": "missing_fields"}
        if reason := next((reason for mark, reason in reasons.items() if mark in detail), None):
            return {**receipt, "failure_reason": reason}
    if not receipt.get("fields"):
        return receipt
    authority = {**receipt["fields"], "provider": receipt["authority"], "url": receipt["url"],
                 "publisher_url": receipt.get("publisher_url", "")}
    checked = compare(version, authority, receipt["request_url"])
    if outcome := receipt.get("cnki_locator", {}).get("detail"):
        checked["detail"] += " " + outcome
    reviewed = {**receipt, **checked, "checked_at": receipt["checked_at"]}
    if "failure_reason" not in checked:
        reviewed.pop("failure_reason", None)
    return reviewed


@dataclass
class _Budget:
    deadline: float
    remaining: int
    cooldowns: dict[str, float] = field(default_factory=dict)

    def call(self, authority: str, fetch, identifier: str):
        _time_limit(self.deadline)
        if self.remaining <= 0:
            raise _VerificationDeferred("request_limit", "已达到本次题录核验请求上限")
        if self.cooldowns.get(authority, 0) > time():
            raise _VerificationDeferred("source_limited", "核验来源暂不可用，已延后核对")
        self.remaining -= 1
        try:
            return fetch(identifier, deadline=self.deadline)
        except sources.SourceError as error:
            if error.status_code in {401, 403}:
                self.cooldowns[authority] = time() + max(300, error.retry_after or 0)
            elif error.rate_limited or error.status_code == 429 or error.retry_after is not None:
                self.cooldowns[authority] = time() + max(1, error.retry_after if error.retry_after is not None else 30)
            raise


def _failure_reason(error: sources.SourceError) -> str:
    if isinstance(error, _VerificationDeferred):
        return error.reason
    if error.status_code == 404:
        return "outside_checked_registries"
    if error.status_code in {401, 403, 429} or error.rate_limited or error.retry_after is not None:
        return "source_limited"
    if error.status_code == 408 or "Timeout" in str(error) or "时限" in str(error):
        return "request_timeout"
    return "request_failed"


def _verify_version(version: dict, budget: _Budget) -> dict:
    if record := _stored_arxiv(version) or _stored_opaj(version):
        return compare(version, record, record["url"])
    doi, detail_url = sources.normalize_doi(version.get("doi")), cnki_detail_url(version)
    attempted, last_error = "", None
    if doi:
        for attempted, fetch in (("crossref", lookup_doi), ("datacite", lookup_datacite_doi)):
            try:
                page = budget.call(attempted, fetch, doi)
                return compare(version, page.records[0], page.request_url)
            except sources.SourceError as error:
                last_error = error
                if error.status_code != 404:
                    break
    if detail_url:
        attempted = "cnki"
        try:
            authority, request_url = budget.call(attempted, _read_cnki, detail_url)
            return compare(version, authority, request_url)
        except sources.SourceError as error:
            last_error = error
    if last_error:
        detail = ("已查询的核验来源未返回该标识，可到出版方页面复核。" if last_error.status_code == 404
                  else str(last_error))
        reason = _failure_reason(last_error)
        retryable = last_error.status_code not in {401, 403, 404} and (
            last_error.retryable or reason in {"request_timeout", "source_limited"})
        return {**_unavailable(version, detail, reason, attempted, last_error.request_url),
                "retryable": retryable}
    return {**source_only(version), "failure_reason": "missing_identifier",
            "detail": "来源未提供可用于独立核验的 DOI 或稳定文章标识。"}


def locate_missing_cnki(store, run_id: str, versions: list[dict], stopping=None) -> dict:
    """Keep one title lookup outcome per version, separately from topical searches."""
    from . import cnki

    deadline = monotonic() + CNKI_LOCATOR_WALL_SECONDS
    receipts = store.bibliographic_verifications(run_id)
    used = sum(bool(receipt.get("cnki_locator")) for receipt in receipts.values())
    blocked = False
    for version in versions:
        version_id = version["id"]
        prior = receipts.get(version_id)
        if not prior or prior.get("cnki_locator"):
            continue
        current = review_receipt(version, prior)
        if current.get("failure_reason") != "missing_identifier":
            continue
        if (blocked or used >= CNKI_LOCATOR_MAX_PER_RUN or monotonic() >= deadline
                or stopping is not None and stopping.is_set()):
            break
        started_at = datetime.now(timezone.utc).isoformat()
        started = {**current, "cnki_locator": {"status": "unconfirmed", "started_at": started_at}}
        if not store.save_bibliographic_verification(run_id, version_id, started, replace=prior):
            continue
        receipts[version_id] = started
        used += 1
        try:
            authority, _ = cnki.locate_article(version, deadline=deadline)
        except sources.SourceError as error:
            blocked = bool(error.interaction or error.rate_limited or error.retry_after is not None
                           or error.status_code in {401, 403, 429})
            outcome = {"status": "blocked" if blocked else "unresolved", "detail": str(error)}
            if error.interaction:
                outcome["interaction"] = error.interaction
        else:
            url = cnki_detail_url({"url": authority.get("url")}) or _doi_url(authority.get("doi"))
            catalogue_id = authority.get("source_id") or ""
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}:[A-Za-z0-9_-]{1,80}:[A-Za-z0-9_.-]{1,100}", catalogue_id):
                catalogue_id = ""
            if url or catalogue_id:
                current = {**current, **compare(version, {**authority, "url": url}, "")}
                if current["status"] != "unavailable":
                    current.pop("failure_reason", None)
                if url:
                    message = "已通过知网按完整题名找到可核对的文章入口。"
                else:
                    message = f"已通过人大知网核对到文章条目（{catalogue_id}）。打开全文时需复用机构会话。"
                outcome = {"status": "located", "detail": message, "catalogue_id": catalogue_id}
            else:
                outcome = {"status": "unresolved", "detail": "知网已匹配题名，但详情页未提供可重复打开的文章入口。"}
        detail = current["detail"] + " " + outcome["detail"]
        receipt = {**current, "detail": detail,
                   "cnki_locator": {**outcome, "started_at": started_at,
                                    "checked_at": datetime.now(timezone.utc).isoformat()}}
        store.save_bibliographic_verification(run_id, version_id, receipt, replace=started)
        receipts[version_id] = receipt
    return dict(Counter(receipt["cnki_locator"]["status"] for receipt in receipts.values()
                        if receipt.get("cnki_locator")))


def verify_deliverables(store, run_id: str, versions: list[dict], stopping=None, *, retry_pending: bool = False,
                        cnki_lookup: bool = False, batch: bool = False) -> dict:
    """Store each result before moving on, so a stopped run can resume the checks."""
    receipts = store.bibliographic_verifications(run_id)
    used = sum(item.get("requests_used", 0) for item in receipts.values())
    limit = REQUEST_LIMIT // 2 if batch else REQUEST_LIMIT
    wall_seconds = BATCH_WALL_SECONDS if batch else WALL_SECONDS
    budget = _Budget(monotonic() + wall_seconds, max(0, limit - used))
    for item in receipts.values():
        for authority, until in item.get("source_cooldowns", {}).items():
            budget.cooldowns[authority] = max(until, budget.cooldowns.get(authority, 0))

    selected = {version["id"]: version for version in versions}
    def sweep(candidates):
        processed = 0
        for version_id in candidates:
            if stopping is not None and stopping.is_set():
                return
            if batch and (processed >= BATCH_VERSION_LIMIT or monotonic() + REQUEST_TIMEOUT > budget.deadline):
                return
            version = selected[version_id]
            prior = receipts.get(version_id)
            reviewed = review_receipt(version, prior) if prior else {}
            new_authority = prior and reviewed.get("authority") != prior.get("authority")
            new_identifier = reviewed.get("failure_reason") == "missing_identifier" and (
                sources.normalize_doi(version.get("doi")) or cnki_detail_url(version))
            retry = retry_pending and budget.remaining and _retryable_receipt(reviewed)
            if prior and not (new_authority or new_identifier or retry):
                continue

            before, previous_cooldowns = budget.remaining, budget.cooldowns.copy()
            receipt = _verify_version(version, budget)
            requests = before - budget.remaining
            deferred = not requests and receipt.get("failure_reason") in {"wall_limit", "request_limit", "source_limited"}
            if deferred and (batch or prior):
                continue
            receipt["requests_used"] = requests + reviewed.get("requests_used", 0)
            receipt["retry_count"] = reviewed.get("retry_count", 0) + int(
                bool(requests and retry and reviewed.get("failure_reason") not in {"wall_limit", "request_limit"}
                     and reviewed.get("requests_used", 0)))
            cooldowns = {**reviewed.get("source_cooldowns", {}), **{
                authority: until for authority, until in budget.cooldowns.items()
                if until != previous_cooldowns.get(authority)
            }}
            if cooldowns:
                receipt["source_cooldowns"] = cooldowns
            if store.save_bibliographic_verification(run_id, version_id, receipt, replace=prior):
                receipts[version_id] = receipt
            processed += 1

    sweep(selected)
    if retry_pending and not batch and budget.remaining and monotonic() < budget.deadline:
        sweep(selected)
    locator = locate_missing_cnki(store, run_id, list(selected.values()), stopping) if cnki_lookup else None
    saved = store.bibliographic_verifications(run_id)
    counts = Counter(review_receipt(selected[key], receipt)["status"] for key, receipt in saved.items()
                     if key in selected)
    return {"statuses": dict(counts), "request_limit": REQUEST_LIMIT, "wall_seconds": wall_seconds,
            "requests_used": sum(item.get("requests_used", 0) for item in saved.values()),
            **({"cnki_locator": locator} if locator is not None else {})}


def _retryable_receipt(receipt: dict) -> bool:
    if receipt.get("cnki_locator") or receipt.get("status") != "unavailable":
        return False
    reason = receipt.get("failure_reason")
    if reason in {"wall_limit", "request_limit"}:
        return True
    return receipt.get("retry_count", 0) < 1 and receipt.get(
        "retryable", reason in {"request_timeout", "source_limited"})
