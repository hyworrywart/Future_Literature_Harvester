"""Track explicitly requested references independently of topical screening."""

from __future__ import annotations

from difflib import SequenceMatcher
import unicodedata

from .catalog import normalized_title
from .sources import normalize_doi


SOURCE_ORDER = ("crossref", "openalex", "cnki", "europepmc", "arxiv", "dblp")
LOOKUP_LIMIT = 2


def _text(value: str) -> str:
    value = value.casefold().replace("œ", "oe").replace("æ", "ae")
    text = "".join(char for char in unicodedata.normalize("NFKD", value) if not unicodedata.combining(char))
    return normalized_title(text)


def _authors_match(expected: list[str], actual: list[str]) -> bool:
    names = [f" {_text(name)} " for name in actual]
    return all(any(f" {part} " in name for name in names) for author in expected if (part := _text(author)))


def _identity_match(paper: dict, version: dict) -> bool:
    if paper.get("doi") and paper["doi"] != normalize_doi(version.get("doi")):
        return False
    if paper.get("title"):
        expected, actual = _text(paper["title"]), _text(version["title"])
        if expected != actual:
            # Allow an index to omit a subtitle or small punctuation variants, but not a different topic.
            if (min(len(expected), len(actual)) < 30
                    or SequenceMatcher(None, expected, actual, autojunk=False).ratio() < 0.93):
                return False
    return _authors_match(paper.get("authors", []), version.get("authors", []))


def _years(version: dict) -> set[int]:
    years = {entry["value"] for entry in version["provenance"].get("year", [])
             if isinstance(entry["value"], int)}
    if version.get("year"):
        years.add(version["year"])
    for values in version.get("publication_dates", {}).values():
        for value in values if isinstance(values, list) else [values]:
            if isinstance(value, dict):
                value = value.get("value") or value.get("date")
            if isinstance(value, str) and value[:4].isdigit():
                years.add(int(value[:4]))
    return years


def _match(paper: dict, works: list[dict]) -> tuple[dict, dict, bool] | None:
    strong = bool(paper.get("title") or paper.get("doi"))
    matches = []
    for work in works:
        versions = []
        for version in work["versions"]:
            if not _identity_match(paper, version):
                continue
            year_matches = not paper.get("year") or paper["year"] in _years(version)
            if strong or year_matches and paper.get("year"):
                versions.append((version, year_matches))
        if versions:
            version, year_matches = max(versions, key=lambda match: (match[1], match[0].get("kind") == "published"))
            matches.append((work, version, year_matches))
    if len(matches) == 1:
        work, version, year_matches = matches[0]
        return work, version, bool(strong and year_matches)
    # A related preprint may have its own source identity. It must not obscure one unambiguous formal version.
    published = [entry for entry in matches if entry[1].get("kind") == "published" and entry[2]]
    if strong and len(published) == 1:
        return published[0]
    return None


def checklist(plan: dict, works: list[dict], rounds: list[dict], *, terminal: bool = False) -> list[dict]:
    rows = []
    for paper in plan.get("required_papers", []):
        attempts = [turn["action"]["provider"] for turn in rounds
                    if turn["action"].get("required_paper_id") == paper["id"] and turn.get("result")]
        row = {**paper, "status": "not_found" if terminal else "pending", "attempted_sources": attempts}
        if matched := _match(paper, works):
            work, version, strong = matched
            receipt = version.get("bibliographic_verification") or {}
            verification = receipt.get("status") or "source_only"
            identified = strong and receipt.get("identity_match") is not False
            confirmed = identified and verification not in {"conflict", "unavailable"}
            row.update(status="located" if confirmed else "needs_verification", work_id=work["id"],
                       version_id=version["id"], matched_title=version["title"], matched_doi=version["doi"],
                       url=receipt.get("url") if receipt else version.get("url"), identity_match=identified,
                       verification_status=verification)
            if receipt.get("warnings") or receipt.get("failure_reason") or not confirmed and verification != "source_only":
                row["note"] = receipt.get("detail", "")
        elif terminal:
            row["note"] = "本次没有找到可唯一对应的题录。"
        rows.append(row)
    return rows


def next_action(plan: dict, rows: list[dict], available: list[str], attempts: list[dict]) -> dict | None:
    for paper in rows:
        prior = paper["attempted_sources"]
        if paper["status"] == "located" or len(prior) >= LOOKUP_LIMIT:
            continue
        query = (paper.get("doi") or paper.get("title") or " ".join(
            [*paper["authors"], *([str(paper["year"])] if paper.get("year") else [])]))[:180]
        used = {row["provider"] for row in attempts if row["status"] != "interrupted"
                and row["query"].casefold() == query.casefold() and not (row["start_year"] or row["end_year"])}
        order = SOURCE_ORDER
        if not paper.get("doi") and any("\u3400" <= char <= "\u9fff"
                                        for char in (paper.get("title") or " ".join(paper["authors"]))):
            order = ("cnki", *[source for source in SOURCE_ORDER if source != "cnki"])
        provider = next((source for source in order if source in available and source not in {*prior, *used}), None)
        if provider:
            return {"type": "search", "provider": provider, "query": query, "start_year": None,
                    "end_year": None, "cursor": None, "question_ids": [question["id"] for question in plan["questions"]],
                    "required_paper_id": paper["id"], "required_paper_label": paper["label"],
                    **({"exact_doi": paper["doi"]} if paper.get("doi") and provider == "crossref" else {})}
    return None
