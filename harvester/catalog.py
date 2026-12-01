"""Normalize document identities without merging on title similarity."""

from __future__ import annotations

from collections import defaultdict
from difflib import SequenceMatcher
import hashlib
import re
import unicodedata

from .sources import _safe_arxiv_pdf, arxiv_identifier, normalize_doi


def identity(record: dict) -> str:
    if record.get("arxiv_id"):
        return f"arxiv:{record['arxiv_id']}{record.get('arxiv_version', '')}"
    if doi := normalize_doi(record.get("doi") or ""):
        return f"doi:{doi}"
    return f"{record['provider']}:{record['source_id']}"


def identifier(prefix: str, value: str) -> str:
    return f"{prefix}_{hashlib.sha256(value.encode()).hexdigest()[:24]}"


def version_rank(version: dict) -> tuple:
    revision = version.get("arxiv_version", "").lstrip("v")
    return (
        version.get("kind") == "published",
        int(revision) if revision.isnumeric() else 0,
        version.get("date") or "",
        version.get("title") or "",
        version["id"],
    )


def normalized_title(title: str) -> str:
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", title).lower()))


def arxiv_source_pdf(record: dict) -> str:
    base, revision = record.get("arxiv_id") or "", record.get("arxiv_version") or ""
    if not base or not revision or arxiv_identifier(base + revision) != (base, revision):
        return ""
    return _safe_arxiv_pdf(record.get("pdf_url") or "", base + revision)


def assemble(sightings: list[dict], pdfs: dict[str, dict], years: range, *,
             verifications: dict[str, dict] | None = None) -> list[dict]:
    from .bibliographic import review_receipt

    versions = {}
    affiliations = defaultdict(list)
    relations = []
    for record in sightings:
        key = identity(record)
        if not record.get("publication_dates"):
            value = record.get("date") or (str(record["year"]) if record.get("year") else "")
            if value:
                role = "preprint" if record.get("provider") == "arxiv" else "unspecified"
                record = {**record, "publication_dates": {role: value}}
        fields = record.keys() - {"provider", "source_id", "request_url", "url"}
        if key not in versions:
            versions[key] = {
                **{field: value for field, value in record.items() if field != "request_url"},
                "id": identifier("ver", key),
                "provenance": defaultdict(list),
            }
        version = versions[key]
        for field in sorted(fields):
            value = record[field]
            if value in (None, "", [], {}):
                continue
            entry = {
                "provider": record["provider"],
                "source_id": record["source_id"],
                "url": record["url"],
                "request_url": record["request_url"],
                "value": value,
            }
            if entry not in version["provenance"][field]:
                version["provenance"][field].append(entry)
            if not version.get(field):
                version[field] = value

        if doi := normalize_doi(record.get("doi") or ""):
            affiliations[f"doi:{doi}"].append(key)
        if arxiv_id := record.get("arxiv_id"):
            affiliations[f"arxiv:{arxiv_id}"].append(key)
        for related in record.get("related_dois") or []:
            if doi := normalize_doi(related):
                relations.append((key, f"doi:{doi}"))

    roots = {key: key for key in versions}
    position = {key: index for index, key in enumerate(versions)}

    def find(parents: dict[str, str], key: str) -> str:
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    def join(parents: dict[str, str], order: dict[str, int], left: str, right: str) -> None:
        first, second = sorted((find(parents, left), find(parents, right)), key=order.__getitem__)
        parents[second] = first

    for keys in affiliations.values():
        for key in keys[1:]:
            join(roots, position, keys[0], key)
    for key, related in relations:
        for match in affiliations.get(related, ()):
            join(roots, position, key, match)

    groups = defaultdict(list)
    for key, version in versions.items():
        version["doi"] = normalize_doi(version.get("doi"))
        dates = {}
        for observation in version["provenance"].get("publication_dates", []):
            for role, published in observation["value"].items():
                dates.setdefault(role, published)
        if verifications is not None:
            receipt = review_receipt(version, verifications.get(version["id"]))
            version["bibliographic_verification"] = receipt
            if citation_date := receipt.get("citation_date"):
                version["citation_date"] = citation_date
                dates.update(receipt["fields"].get("publication_dates", {}))
        version["publication_dates"] = dates
        version["pdf"] = pdfs.get(version["id"])
        version["source_pdf_url"] = arxiv_source_pdf(version)
        version["pdf_link_available"] = bool(version["source_pdf_url"] or version["doi"]
                                             or version.get("europepmc_pdf_candidates"))
        groups[find(roots, key)].append(version)

    works = []
    for key, members in groups.items():
        members.sort(key=version_rank, reverse=True)
        preferred = members[0]
        eligible = next((version for version in members if version.get("year") in years), preferred)
        downloaded = next(((item["pdf"] or {}).get("download_url") for item in members
                           if (item["pdf"] or {}).get("status") == "downloaded"), None)
        direct = next((item for item in members if item["source_pdf_url"] or (item["pdf"] or {}).get("direct_pdf_url")), None)
        verified_direct = next((url for item in members if (url := (item["pdf"] or {}).get("direct_pdf_url"))), None)
        resolvable = direct or next((item for item in members if item["pdf_link_available"]), None)
        cnki_version_id = next((member["id"] for member in members if any(
            entry["provider"] == "cnki" for entry in member["provenance"].get("title", [])
        )), None)
        work = {
            field: preferred.get(field)
            for field in ("title", "authors", "venue", "doi", "abstract", "kind", "arxiv_id")
        }
        work.update(
            id=identifier("work", key), year=eligible.get("year"),
            preferred_version_id=preferred["id"], publication_dates=preferred["publication_dates"],
            versions_count=len(members),
            arxiv_id=next((member["arxiv_id"] for member in members if member.get("arxiv_id")), ""),
            possible_duplicate=False,
            source_pdf_url=(direct["source_pdf_url"] or (direct["pdf"] or {}).get("direct_pdf_url")) if direct else "",
            pdf_version_id=resolvable["id"] if resolvable else None,
            pdf_link_available=resolvable is not None,
            pdf_download_url=downloaded,
            pdf_direct_url=verified_direct,
            cnki_version_id=cnki_version_id,
            pdf_status=next(
                (status for status in ("downloaded", "link_only", "failed")
                 if any((member["pdf"] or {}).get("status") == status for member in members)),
                None,
            ),
            versions=members,
        )
        if verifications is not None:
            work.update(bibliographic_verification=preferred["bibliographic_verification"],
                        citation_date=preferred.get("citation_date"))
        works.append(work)

    # Keep title matches separate from the work identities used for evidence and export.
    title_order = {work["id"]: index for index, work in enumerate(works)}
    title_groups = {key: key for key in title_order}
    compared_titles = []
    for work in works:
        title = normalized_title(work["title"] or "")
        if title:
            for previous_title, previous in compared_titles:
                similarity = SequenceMatcher(None, title, previous_title)
                if similarity.real_quick_ratio() >= 0.9 and similarity.ratio() >= 0.9:
                    join(title_groups, title_order, work["id"], previous["id"])
                    work["possible_duplicate"] = previous["possible_duplicate"] = True
            compared_titles.append((title, work))
    for work in works:
        if work["possible_duplicate"]:
            work["possible_duplicate_group"] = find(title_groups, work["id"])
    return sorted(works, key=lambda work: (-(work["year"] or 0), work["title"] or ""))
