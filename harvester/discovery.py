"""Schedule independent search lanes and discover papers around known citations."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable
from datetime import datetime, timezone
import re
import unicodedata

from . import sources

_GRAPH_FILTERS = {"references": "cited_by", "citing": "cites"}
_GRAPH_QUERY = re.compile(r"citation:(references|citing):(W[0-9]{1,31})")
_METADATA_FIELDS = (
    "id,doi,display_name,publication_year,publication_date,type,authorships,"
    "primary_location,abstract_inverted_index,ids,cited_by_count"
)
_FALLBACK_SOURCES = ("arxiv", "dblp", "europepmc")


def _query_key(query: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", query).casefold().split())


def unsearched_lanes(lanes: list[dict], attempts: list[dict]) -> list[dict]:
    """Return plan lanes whose query has not yet been sent or attempted."""
    attempted = {
        _query_key(row["query"]) for row in attempts
        if row.get("cursor") is None and row.get("status") != "interrupted"
    }
    return [lane for lane in lanes if _query_key(lane["query"]) not in attempted]


def next_lane_action(
    lanes: list[dict], attempts: list[dict], available_sources: Collection[str], plan: dict,
) -> dict | None:
    """Give independent lanes a first pass before an existing lane is deepened."""
    lane_queries = {_query_key(lane["query"]) for lane in lanes}
    workload = Counter(
        row["provider"] for row in attempts
        if row.get("cursor") is None and row.get("status") != "interrupted"
        and _query_key(row["query"]) in lane_queries
    )
    question_ids = [item["id"] for item in plan["questions"] if item.get("id")]
    general = [name for name in ("openalex", "crossref") if name in available_sources]
    fallback = [name for name in _FALLBACK_SOURCES if name in available_sources]
    candidates = general or fallback
    for lane in unsearched_lanes(lanes, attempts):
        if lane["language"] == "zh" and "cnki" in available_sources:
            provider = "cnki"
        elif candidates:
            provider = min(candidates, key=workload.__getitem__)
        else:
            continue
        linked = lane.get("question_ids") or question_ids
        if linked:
            return {
                "type": "search", "provider": provider, "query": lane["query"], "lane_id": lane["id"],
                "start_year": plan.get("start_year"), "end_year": plan.get("end_year"), "cursor": None,
                "question_ids": list(linked),
            }
    return None


def _observed_openalex_id(version: dict) -> str:
    ids = {
        identifier for record in version.get("provenance", {}).get("title", [])
        if record.get("provider") == "openalex"
        and (identifier := sources.openalex_work_id(record.get("source_id")))
    }
    if version.get("provider") == "openalex":
        if identifier := sources.openalex_work_id(version.get("source_id")):
            ids.add(identifier)
    return next(iter(ids)) if len(ids) == 1 else ""


def seed_candidates(
    works: list[dict], screenings: dict, *, prioritized_version_ids: Iterable[str] = (),
) -> list[dict]:
    """Use unambiguous OpenAlex identities observed in included or prioritized papers."""
    priority = {version_id: index for index, version_id in enumerate(dict.fromkeys(prioritized_version_ids))}
    missing = len(priority)
    ordered = []
    for work in works:
        versions = work["versions"]
        work_rank = min((priority.get(version["id"], missing) for version in versions), default=missing)
        for version in versions:
            version_id = version["id"]
            status = screenings.get(version_id, {}).get("status")
            if status == "excluded" or (status != "included" and work_rank == missing):
                continue
            if identifier := _observed_openalex_id(version):
                seed = {"version_id": version_id, "work_id": work["id"], "openalex_id": identifier,
                        "title": version.get("title") or work.get("title") or ""}
                rank = (work_rank, priority.get(version_id, missing), status != "included",
                        _query_key(seed["title"]), version_id)
                ordered.append((rank, seed))
    unique = {}
    for _, seed in sorted(ordered, key=lambda item: item[0]):
        unique.setdefault(seed["openalex_id"], seed)
    return list(unique.values())


def citation_query(direction: str, openalex_id: str) -> str:
    """Encode a validated graph request in the existing persisted query field."""
    identifier = sources.openalex_work_id(openalex_id)
    if direction not in _GRAPH_FILTERS or not identifier:
        raise ValueError("引文发现需要有效的 OpenAlex 作品标识和检索方向")
    return f"citation:{direction}:{identifier}"


def _read_discovery_page(filter_expression: str) -> tuple[str, bytes, dict, list[dict]]:
    request_url, raw = sources._read_openalex({
        "filter": filter_expression, "page": 1, "per_page": sources.PAGE_SIZE, "select": _METADATA_FIELDS,
    })
    payload, items = sources._openalex_results(request_url, raw)
    observed_at = datetime.now(timezone.utc).isoformat()
    records = [
        record for item in items[:sources.PAGE_SIZE] if isinstance(item, dict)
        and (record := sources._openalex_item(item, observed_at)) is not None
    ]
    return request_url, raw, payload, records


def fetch_seed_page(doi: str, *, enabled_sources: Collection[str]) -> sources.Page:
    """Resolve a known DOI to exact OpenAlex sightings within one metadata request."""
    if "openalex" not in enabled_sources:
        raise ValueError("本次任务未启用 OpenAlex")
    expected = sources.normalize_doi(doi)
    if not expected or len(expected) > 250 or any(delimiter in expected for delimiter in '|,+"'):
        raise ValueError("OpenAlex 种子核对需要可安全过滤的 DOI")
    request_url, raw, payload, records = _read_discovery_page(f"doi:{expected}")
    total = sources._nested(payload, "meta", "count")
    if type(total) is int and total > min(len(payload["results"]), sources.PAGE_SIZE):
        raise sources.SourceError("OpenAlex DOI 核对超出单页范围", request_url=request_url)
    exact = {record["source_id"]: record for record in records if record["doi"] == expected}
    return sources.Page(list(exact.values()), None, request_url, raw)


def fetch_citation_page(
    query: str,
    start_year: int | None,
    end_year: int | None,
    cursor: str | None = None,
    *,
    enabled_sources: Collection[str],
) -> sources.Page:
    """Fetch one bounded OpenAlex citation sample as normal normalized sightings."""
    if "openalex" not in enabled_sources:
        raise ValueError("本次任务未启用 OpenAlex")
    match = _GRAPH_QUERY.fullmatch(query)
    if not match or cursor is not None:
        raise ValueError("引文发现请求无效或超出单页范围")
    direction, seed_id = match.groups()
    filters = [f"{_GRAPH_FILTERS[direction]}:{seed_id}"]
    if start_year is not None:
        filters.append(f"from_publication_date:{start_year:04d}-01-01")
    if end_year is not None:
        filters.append(f"to_publication_date:{end_year:04d}-12-31")
    request_url, raw, _, records = _read_discovery_page(",".join(filters))
    relation = {"direction": direction, "seed_openalex_id": seed_id, "seed_url": f"https://openalex.org/{seed_id}"}
    connected = {
        record["source_id"]: {**record, "citation_discovery": relation}
        for record in records if record["source_id"] != seed_id
    }
    # The controller can use one metadata request per direction without exposing
    # graph continuation through the generic text-search pagination path.
    return sources.Page(list(connected.values()), None, request_url, raw)
