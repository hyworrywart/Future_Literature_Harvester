"""Bibliographic exports for a completed or partial collection."""

from __future__ import annotations

import json


_BIBTEX_SPECIAL = {
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "&": r"\&",
    "#": r"\#", "%": r"\%", "$": r"\$", "_": r"\_",
}


def _escape(value: object) -> str:
    return "".join(_BIBTEX_SPECIAL.get(char, char) for char in " ".join(str(value).split()))


def bibtex(works: list[dict], *, demo: bool = False) -> str:
    entries = ["% Synthetic offline demonstration data."] if demo else []
    for work in works:
        selected = work["versions"][0]
        verification = selected.get("bibliographic_verification") or {}
        authority = verification.get("fields", {}) if verification.get("identity_match") is True else {}
        identifier_conflict = verification.get("identity_match") is False
        if selected.get("kind") != "published":
            kind = "misc"
        elif selected.get("publication_type") == "proceedings-article":
            kind = "inproceedings"
        else:
            kind = "article" if selected.get("venue") else "misc"
        fields = {
            "title": selected.get("title"),
            "author": " and ".join(authority.get("authors") or selected.get("authors") or []),
            "year": (selected.get("citation_date") or "")[:4] or selected.get("year"),
            ("booktitle" if kind == "inproceedings" else "journal"): selected.get("venue"),
            "doi": None if identifier_conflict else selected.get("doi"),
            "url": None if identifier_conflict else verification.get("url") or selected.get("url"),
        }
        if selected.get("arxiv_id") and not identifier_conflict:
            fields["archivePrefix"] = "arXiv"
            fields["eprint"] = selected["arxiv_id"] + selected["arxiv_version"]
        rendered = ",\n".join(f"  {key} = {{{_escape(value)}}}" for key, value in fields.items() if value)
        entry = f"@{kind}{{{work['id']},\n{rendered}\n}}"
        if verification.get("status") in {"conflict", "unavailable"}:
            entry = f"% 题录核验：{verification['detail']}\n{entry}"
        entries.append(entry)
    return "\n\n".join(entries) + ("\n" if entries else "")


def jsonl(run: dict, works: list[dict]) -> str:
    return "".join(
        json.dumps({"run_id": run["id"], "mode": run["mode"], **work}, ensure_ascii=False) + "\n"
        for work in works
    )
