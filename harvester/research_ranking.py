"""Build a reproducible, citation-ranked list from screened paper versions."""

from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from datetime import date
import re

from .catalog import normalized_title, version_rank
from .sources import normalize_doi, openalex_work_id


_TYPE_ALIASES = {
    "article": "journal-article", "periodical-article": "journal-article",
    "journal-articles": "journal-article", "articles": "journal-article",
    "proceedings-article": "conference-paper", "conference-article": "conference-paper",
    "conference-and-workshop-papers": "conference-paper", "conference-papers": "conference-paper",
    "posted-content": "preprint", "pre-print": "preprint", "preprints": "preprint",
    "review-article": "review", "systematic-review": "review", "meta-analysis": "review",
    "chapter": "book-chapter", "book-or-book-chapter": "book-chapter",
    "books-and-theses": "book", "parts-in-books-or-collections": "book-chapter",
    "thesis": "dissertation", "doctoral-thesis": "dissertation", "tech-report": "report",
}
_PAPER_TYPES = {"journal-article", "conference-paper", "preprint", "review"}
_PUBLISHED_PAPER_TYPES = _PAPER_TYPES - {"preprint"}
_NONPAPER_TYPES = {
    "book", "book-chapter", "book-part", "book-review", "book-section", "dataset", "dissertation",
    "editorial", "letter", "other", "paratext", "peer-review", "proceedings", "reference-entry",
    "report", "retraction", "software", "standard",
}
_PRECISION = {"year": 0, "month": 1, "day": 2}


def _date_bounds(value: object) -> tuple[date, date, str] | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?", value):
        return None
    try:
        parts = [int(part) for part in value.split("-")]
        if len(parts) == 1:
            return date(parts[0], 1, 1), date(parts[0], 12, 31), "year"
        if len(parts) == 2:
            return date(*parts, 1), date(*parts, monthrange(*parts)[1]), "month"
        day = date(*parts)
        return day, day, "day"
    except ValueError:
        return None


def _publication_dates(version: dict) -> list[tuple[dict, tuple[date, date, str]]]:
    provenance = version.get("provenance") or {}
    recorded = [(entry, bounds) for entry in provenance.get("date", [])
                if (bounds := _date_bounds(entry.get("value")))]
    if not recorded and (bounds := _date_bounds(version.get("date"))):
        recorded.append(({
            "provider": version.get("provider"), "source_id": version.get("source_id"),
            "url": version.get("url"), "value": version["date"],
        }, bounds))
    if not recorded and type(version.get("year")) is int:
        year = f"{version['year']:04d}"
        if bounds := _date_bounds(year):
            source = next((entry for entry in provenance.get("year", [])
                           if entry.get("value") == version["year"]), version)
            recorded.append(({
                "provider": source.get("provider"), "source_id": source.get("source_id"),
                "url": source.get("url"), "value": year,
            }, bounds))
    return sorted(recorded, key=lambda entry: (-_PRECISION[entry[1][2]], entry[1][0],
                                              entry[0].get("provider") or "", entry[0].get("url") or ""))


def _scope_boundary(plan: dict, is_start: bool) -> date | None:
    side, index = ("start", 0) if is_start else ("end", 1)
    if bounds := _date_bounds(plan.get(f"{side}_date")):
        return bounds[index]
    year = plan.get(f"{side}_year")
    if type(year) is int and (bounds := _date_bounds(f"{year:04d}")):
        return bounds[index]
    return None


def date_eligibility(plan: dict, version: dict) -> str:
    """Use only saved dates whose known precision establishes scope membership."""
    start = _scope_boundary(plan, True)
    end = _scope_boundary(plan, False)
    if start is None and end is None:
        return "eligible"
    recorded = _publication_dates(version)
    if not recorded:
        return "unverified"
    statuses = set()
    for _, (first, last, precision) in recorded:
        if _PRECISION[precision] < _PRECISION[recorded[0][1][2]]:
            continue
        if (start is not None and last < start) or (end is not None and first > end):
            statuses.add("outside")
        elif (start is not None and first < start) or (end is not None and last > end):
            statuses.add("unverified")
        else:
            statuses.add("eligible")
    return statuses.pop() if len(statuses) == 1 else "unverified"


def _publication_types(value: object) -> set[str]:
    if not isinstance(value, str):
        return set()
    types = {re.sub(r"[\s_]+", "-", part.strip().lower()) for part in value.split(";") if part.strip()}
    return {_TYPE_ALIASES.get(kind, kind) for kind in types}


def publication_type_eligible(plan: dict, version: dict) -> bool:
    raw_types = (version.get("provenance") or {}).get("publication_type", [])
    types = _publication_types(version.get("publication_type"))
    for entry in raw_types:
        types.update(_publication_types(entry.get("value")))
    if version.get("kind") == "preprint":
        types.add("preprint")
        types.discard("journal-article")
    allowed = {kind for label in (plan.get("publication_types") or []) for kind in _publication_types(label)}
    if allowed:
        return bool(types & allowed)
    if (plan.get("deliverable") or {}).get("kind") == "ranked_papers":
        return bool(types & _PAPER_TYPES) or not bool(types & _NONPAPER_TYPES)
    return True


def _rank_spec(plan: dict) -> dict | None:
    spec = plan.get("deliverable")
    if isinstance(spec, dict) and spec.get("kind") == "ranked_papers" and spec.get("ranking_metric") == "openalex_citations":
        count = spec.get("target_count")
        if type(count) is int and count > 0:
            return spec
    return None


def _candidates(plan: dict, works: list[dict]) -> tuple[list[tuple[dict, dict]], int]:
    candidates = []
    date_unverified_count = 0
    for work in sorted(works, key=lambda item: item["id"]):
        date_unverified = False
        for version in sorted(work["versions"], key=version_rank, reverse=True):
            if not publication_type_eligible(plan, version):
                continue
            # Exact-date screening can downgrade a relevant record to uncertain.
            # Count its unresolved date without making it a ranking candidate.
            status = version.get("screening_status")
            date_status = date_eligibility(plan, version)
            if status in {"included", "uncertain"} and date_status == "unverified":
                date_unverified = True
            if status == "included" and date_status == "eligible":
                candidates.append((work, version))
                break
        else:
            date_unverified_count += int(date_unverified)
    return candidates, date_unverified_count


def _rank_duplicate_key(version: dict) -> tuple[str, tuple[str, ...], int] | None:
    kind = version.get("kind")
    if kind not in {"preprint", "published"}:
        return None
    if kind == "published" and not _publication_types(version.get("publication_type")) & _PUBLISHED_PAPER_TYPES:
        return None
    title = normalized_title(version.get("title") or "")
    authors = tuple(normalized_title(author) for author in version.get("authors") or [])
    year = version.get("year")
    return (title, authors, year) if title and authors and all(authors) and type(year) is int else None


def _ranking_groups(candidates: list[tuple[dict, dict]]) -> list[list[tuple[dict, dict]]]:
    """Reduce obvious unlinked versions to one ranking slot without merging the catalog."""
    possible_pairs = defaultdict(list)
    groups = []
    for work, version in candidates:
        if key := _rank_duplicate_key(version):
            possible_pairs[key].append((work, version))
        else:
            groups.append([(work, version)])

    for key, matches in possible_pairs.items():
        if len(matches) == 2 and {version["kind"] for _, version in matches} == {"preprint", "published"}:
            authors = key[1]
            abstracts = {normalized_title(version.get("abstract") or "") for _, version in matches}
            if len(authors) > 1 or (len(abstracts) == 1 and "" not in abstracts):
                groups.append(matches)
                continue
        groups.extend([candidate] for candidate in matches)
    return sorted(groups, key=lambda group: group[0][0]["id"])


def _known_openalex_id(version: dict) -> str:
    title_sources = (version.get("provenance") or {}).get("title", [])
    identifiers = {work_id for entry in [version, *title_sources] if entry.get("provider") == "openalex"
                   if (work_id := openalex_work_id(entry.get("source_id")))}
    return next(iter(identifiers)) if len(identifiers) == 1 else ""


def _citation_metric(version: dict, metrics: dict) -> dict | None:
    entries = (version.get("provenance") or {}).get("openalex_citation", [])
    choices = [metrics.get(version["id"]), version.get("openalex_citation"),
               *(entry.get("value") for entry in entries if entry.get("provider") == "openalex")]
    known_id = _known_openalex_id(version)
    valid = [item for item in choices if isinstance(item, dict) and item.get("source") == "openalex"
             and type(item.get("count")) is int and item["count"] >= 0 and item.get("observed_at")
             and (work_id := openalex_work_id(item.get("openalex_id"))) and (not known_id or work_id == known_id)]
    if not valid or len({item["openalex_id"] for item in valid}) > 1:
        return None
    return max(valid, key=lambda item: item["observed_at"])


def collect_ranking_targets(plan: dict, works: list[dict], metrics: dict | None = None) -> list[dict]:
    """Return identifiers for eligible representative versions with no citation observation."""
    if not _rank_spec(plan):
        return []
    candidates, _ = _candidates(plan, works)
    metrics = metrics or {}
    targets = []
    for group in _ranking_groups(candidates):
        if any(_citation_metric(version, metrics) for _, version in group):
            continue
        for _, version in group:
            doi = normalize_doi(version.get("doi"))
            openalex_id = _known_openalex_id(version)
            if doi or openalex_id:
                targets.append({"version_id": version["id"], "doi": doi, "openalex_id": openalex_id})
    return targets


def ranked_deliverable(plan: dict, works: list[dict], metrics: dict | None = None) -> dict | None:
    """Order one screened version per work by a single comparable metric."""
    if not (spec := _rank_spec(plan)):
        return None
    target_count = spec["target_count"]
    candidates, date_unverified_count = _candidates(plan, works)
    groups = _ranking_groups(candidates)
    metrics = metrics or {}
    items = []
    for group in groups:
        measured = [(work, version, metric) for work, version in group
                    if (metric := _citation_metric(version, metrics))]
        if not measured:
            continue
        work, version, metric = max(measured, key=lambda item: (item[2]["count"], item[1].get("kind") == "published"))
        dates = _publication_dates(version)
        recorded_date, bounds = dates[0] if dates else (None, None)
        date_source = ({field: recorded_date.get(field) for field in ("provider", "source_id", "url", "value")}
                       if recorded_date else None)
        publication_date = date_source["value"] if date_source else None
        item = {
            "work_id": work["id"], "version_id": version["id"], "title": version.get("title") or work.get("title"),
            "authors": version.get("authors") or [], "venue": version.get("venue"),
            "date": publication_date, "publication_date": publication_date,
            "date_precision": bounds[2] if bounds else None, "date_source": date_source,
            "publication_type": version.get("publication_type"), "doi": version.get("doi"),
            "citation_count": metric["count"], "metric_source": metric["source"],
            "metric_url": f"https://openalex.org/{openalex_work_id(metric['openalex_id'])}",
            "metric_retrieved_at": metric["observed_at"], "metric": metric,
        }
        if len(group) > 1:
            item["other_rank_candidates"] = [
                {"work_id": other["id"], "version_id": variant["id"], "title": variant.get("title"),
                 "publication_type": variant.get("publication_type"), "doi": variant.get("doi")}
                for other, variant in group if other["id"] != work["id"]
            ]
        items.append(item)
    items.sort(key=lambda item: (
        -item["citation_count"],
        -_date_bounds(item["date"])[0].toordinal() if item["date"] else 0,
        (item["title"] or "").casefold(), item["work_id"],
    ))
    rankable_count = len(items)
    ranked = [{**item, "rank": rank} for rank, item in enumerate(items[:target_count], start=1)]
    missing_metrics = len(groups) - rankable_count
    suppressed = len(candidates) - len(groups)
    gaps = []
    if len(ranked) < target_count:
        gaps.append(f"目标 {target_count} 篇，已排名 {len(ranked)} 篇。")
    if missing_metrics:
        gaps.append(f"{missing_metrics} 篇符合范围的论文缺少可核对的 OpenAlex 引用数。")
    if date_unverified_count:
        gaps.append(f"{date_unverified_count} 篇候选论文的日期尚不足以确认符合范围。")
    return {
        **spec, "status": "complete" if len(ranked) == target_count else "partial",
        "eligible_count": len(groups), "rankable_count": rankable_count, "ranked_count": len(ranked),
        "missing_metrics": missing_metrics, "missing_metric_count": missing_metrics,
        "date_unverified_count": date_unverified_count, "ranking_duplicate_count": suppressed,
        "items": ranked, "gap": "".join(gaps),
        "method": "在本次纳入且有可核对引用数的论文中，按 OpenAlex 引用数降序排列。"
                  "题名、作者名单与顺序及年份一致的一对预印本和正式论文共用一个名次，选择引用数较高且可核实的记录。"
                  "单作者记录还须有相同摘要。成对记录引用数相同时优先正式论文，各自的题录和证据独立保存。"
                  + (f"本次有 {suppressed} 条版本记录未另占名次。" if suppressed else "")
                  + "引用数相同的榜单条目按记录日期、题名和作品 ID 排序。引用数受发表时间、学科和数据库收录范围影响。",
    }
