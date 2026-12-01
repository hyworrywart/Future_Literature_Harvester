"""Project the research journal into grounded evidence and workbench views."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

from .required_papers import checklist
from .catalog import assemble, identifier
from .settings import CNKI_INTERACTIONS, run_sources


CITABLE_COVERAGE = frozenset({"supported", "partial", "conflict"})
COVERAGE_LEVEL = {"partial": 1, "supported": 2}


def normalized_excerpt(text: str) -> str:
    return " ".join(text.split())


def _pending_round(turn: dict) -> bool:
    return turn["result"] is None or any(child["result"] is None for child in turn.get("pdf_tasks", []))


def _pdf_task_view(child: dict) -> dict:
    task = child["task"]
    result = child["result"] or {}
    return {"version_id": task["version_id"], "title": task["title"], "question_ids": task["question_ids"],
            "status": result.get("status", "pending"), "reason": result.get("summary", "等待开放全文核读"),
            "read_pages": sorted({obs["page"] for obs in result.get("observations", [])}),
            **({"search_method": result["search_method"]} if result.get("search_method") else {})}


@dataclass
class ResearchState:
    run: dict
    attempts: list[dict]
    records: list[dict]
    pdfs: dict
    runtime: dict
    revision: int
    plan: dict | None
    rounds: list[dict]

    @property
    def latest(self) -> dict:
        last = self.rounds[-1] if self.rounds else {}
        result = last.get("result") or {}
        tasks = last.get("pdf_tasks", [])
        if not tasks:
            return result
        return {**result, "pdf_reads": [_pdf_task_view(child) for child in tasks],
                "observations": [*result.get("observations", []),
                                 *(obs for child in tasks for obs in (child["result"] or {}).get("observations", []))]}

    @property
    def pending(self) -> dict | None:
        return self.rounds[-1] if self.rounds and _pending_round(self.rounds[-1]) else None

    def papers(self) -> list[dict]:
        # Preserve the preferred version's actual year when the task has no date restriction.
        return assemble(self.records, self.pdfs, range(1, 10_000),
                        verifications=self.runtime.get("bibliographic_verifications", {}))

    def screenings(self) -> dict:
        return {screen["version_id"]: screen for turn in self.rounds for screen in turn["screenings"]}

    def assessments(self, observations: dict, versions: dict) -> dict:
        assessments, screenings = {}, {}
        for turn in self.rounds:
            screenings.update((item["version_id"], item) for item in turn["screenings"])
            for item in turn["assessments"]:
                qid = item["question_id"]
                if not retain_verified_coverage(assessments.get(qid, {}), item, observations, screenings, versions):
                    assessments[qid] = item
        return assessments

    def source_request_usage(self) -> dict[str, dict[str, int]]:
        budget = self.run.get("request_budget_per_source")
        if budget is None:
            return {}
        used = Counter(attempt["provider"] for attempt in self.attempts)
        return {provider: {"used": used[provider], "budget": budget} for provider in run_sources(self.run)}

    def required_papers(self, works: list[dict]) -> list[dict]:
        return checklist(self.plan or {}, works, self.rounds, terminal=self.run.get("status") in {
            "partial", "completed", "failed",
        })

    def confirmed_clarifications(self) -> list[dict]:
        if self.run.get("status") == "awaiting_plan":
            return []
        return [{"question": item["question"], **option} for item in (self.plan or {}).get("clarifications", [])
                for option in item["options"] if option["id"] == (item["selected_option_id"] or item["default_option_id"])]


def metadata_observations(works: list[dict]) -> dict:
    observations = {}
    for work in works:
        for version in work["versions"]:
            for field in ("title", "abstract"):
                for item in version["provenance"].get(field, []):
                    content = normalized_excerpt(item["value"])
                    key = identifier("obs", repr((version["id"], field, item["provider"], item["source_id"], content)))
                    observations[key] = {
                        "id": key, "version_id": version["id"], "field": field,
                        "text": content, "url": item["url"],
                    }
    return observations


def observed_evidence(state: ResearchState, works: list[dict]) -> dict:
    data = metadata_observations(works)
    for turn in state.rounds:
        for receipt in [turn, *turn.get("pdf_tasks", [])]:
            for item in (receipt["result"] or {}).get("observations", []):
                data[item["id"]] = item
    return data


def version_index(works: list[dict]) -> dict:
    return {version["id"]: (work, version) for work in works for version in work["versions"]}


def grounded_reference(ref: dict, observations: dict, screenings: dict, versions: dict) -> tuple[dict, str] | None:
    datum = observations.get(ref["observation_id"])
    quote = normalized_excerpt(ref["quote"])
    if (not datum or not quote or quote not in datum["text"] or datum["version_id"] not in versions
            or screenings.get(datum["version_id"], {}).get("status") != "included"):
        return None
    return datum, quote


def verified_coverage_is_grounded(assessment: dict, observations: dict, screenings: dict, versions: dict) -> bool:
    refs = assessment.get("evidence")
    return (assessment.get("verification") == "verified" and bool(refs)
            and all(grounded_reference(ref, observations, screenings, versions) for ref in refs))


def retain_verified_coverage(previous: dict, update: dict, observations: dict, screenings: dict, versions: dict) -> bool:
    previous_level = COVERAGE_LEVEL.get(previous.get("status"), 0)
    if not previous_level or not verified_coverage_is_grounded(previous, observations, screenings, versions):
        return False
    if not verified_coverage_is_grounded(update, observations, screenings, versions):
        return True
    if update.get("status") == "conflict":
        return len({ref["observation_id"] for ref in update["evidence"]}) < 2
    return COVERAGE_LEVEL.get(update.get("status"), 0) < previous_level


def coverage_rows(plan: dict | None, assessments: dict, screenings: dict, works: list[dict],
                  observations: dict) -> list[dict]:
    versions = version_index(works)
    rows = []
    for question in (plan or {}).get("questions", []):
        assessment = assessments.get(question["id"], {})
        status = assessment.get("status", "unsearched")
        gap = assessment.get("gap", "")
        verification = assessment.get("verification")
        evidence = []
        refs = assessment.get("evidence", [])
        for ref in refs:
            match = grounded_reference(ref, observations, screenings, versions)
            if not match:
                continue
            datum, quote = match
            work, version = versions[datum["version_id"]]
            entry = {
                "version_id": version["id"], "work_id": work["id"], "title": version["title"],
                "observation_id": datum["id"], "field": datum["field"], "quote": quote, "url": datum["url"],
            }
            if datum.get("section"):
                entry["section"] = datum["section"]
            if datum["field"] == "pdf":
                entry.update(page=datum["page"], pdf_url=datum["pdf_url"], sha256=datum["sha256"],
                             pdf_version=datum.get("pdf_version", ""), license=datum.get("license", ""))
            evidence.append(entry)
        if verification == "verified" and len(evidence) < len(refs):
            verification = "invalidated"
            gap = " ".join(filter(None, (gap, "部分引文无法与当前纳入的论文核对，需要重新核验证据。")))
        if status in CITABLE_COVERAGE and (not evidence or verification == "invalidated"):
            status = "insufficient"
        if status == "partial" and (verification != "verified" or not gap.strip()):
            status = "insufficient"
        rows.append({
            **question, "status": status, "evidence": evidence,
            **({"verification": verification} if verification else {}),
            "reason": assessment.get("reason", ""), "gap": gap or (
                question["expected_evidence"] if status != "supported" else ""
            ), "count": len({item["work_id"] for item in evidence}),
        })
    return rows


def classified_works(state: ResearchState) -> list[dict]:
    works = state.papers()
    screens = state.screenings()
    observations = observed_evidence(state, works)
    assessments = state.assessments(observations, version_index(works))
    rows = coverage_rows(state.plan, assessments, screens, works, observations)
    questions = defaultdict(set)
    read_pages = defaultdict(dict)
    for item in observations.values():
        if item["field"] == "pdf" and item.get("page") and item.get("pdf_url"):
            read_pages[item["version_id"]][item["page"]] = {"page": item["page"], "url": item["pdf_url"]}
    for row in rows:
        for evidence in row["evidence"]:
            questions[evidence["work_id"]].add(row["id"])
    priority = {"included": 3, "uncertain": 2, "pending": 1, "excluded": 0}
    for work in works:
        for version in work["versions"]:
            screen = screens.get(version["id"], {})
            version["screening_status"] = screen.get("status", "pending")
            version["screening_reason"] = screen.get("reason", "")
            version["fulltext_pages"] = sorted(read_pages[version["id"]].values(), key=lambda item: item["page"])
        best = max(work["versions"], key=lambda version: priority[version["screening_status"]])
        work.update(screening_status=best["screening_status"], screening_reason=best["screening_reason"],
                    question_ids=sorted(questions[work["id"]]))
    return sorted(works, key=lambda work: priority[work["screening_status"]], reverse=True)


def distribution(works: list[dict], enabled: tuple[str, ...]) -> list[dict]:
    years = defaultdict(Counter)
    for work in works:
        if work["screening_status"] != "included":
            continue
        providers = {version["provider"] for version in work["versions"]}
        providers.update(entry["provider"] for version in work["versions"]
                         for values in version["provenance"].values() for entry in values)
        year = years[work["year"]]
        year["count"] += 1
        year.update(providers)
    return [{"year": year, "count": counts["count"],
             "sources": {provider: counts[provider] for provider in enabled}}
            for year, counts in sorted(years.items(), key=lambda entry: entry[0] or 0, reverse=True)]


def _source_task_view(turn: dict, child: dict, attempts: dict, versions: dict) -> dict:
    task = {key: value for key, value in child["task"].items() if key != "cursor"}
    attempt = attempts.get(child["attempt_id"], {})
    metadata = child["metadata"] or {}
    assessment = child["assessment"] or {}
    status = attempt.get("status")
    if status in (*CNKI_INTERACTIONS, "interrupted") and not metadata:
        status = "paused"
    elif metadata.get("status") == "succeeded":
        status = "complete" if assessment or "ordinal" not in child else "screening"
    elif metadata:
        status = "skipped" if metadata["status"] == "unavailable" else "failed"
    elif status == "running":
        status = "searching"
    else:
        status = "queued"

    candidates = {version_id: {"version_id": version_id, "work_id": versions[version_id][0]["id"],
                               "title": title}
                  for version_id in metadata.get("candidates", []) if version_id in versions
                  if (title := metadata.get("titles", {}).get(version_id) or versions[version_id][1]["title"])}
    screenings = [{**candidates.get(item["version_id"], {}), **item}
                  for item in assessment.get("screenings", [])]
    return {"round_number": turn["number"], "attempt_id": child["attempt_id"], "task": task, "status": status,
            "count": metadata.get("records"), "detail": metadata.get("summary") or attempt.get("detail"),
            "judgment_detail": assessment.get("detail"), "candidates": list(candidates.values()),
            "screenings": screenings, "judgment_by": "source" if "ordinal" in child else "controller"}


def public_view(state: ResearchState) -> dict:
    works = classified_works(state)
    observations = observed_evidence(state, works)
    versions = version_index(works)
    coverage = coverage_rows(state.plan, state.assessments(observations, versions), state.screenings(), works, observations)
    distribution_rows = distribution(works, run_sources(state.run))
    attempts = [{**item, "start_year": item["start_year"] or None, "end_year": item["end_year"] or None}
                for item in state.attempts]
    pending = state.pending
    run = state.run
    attempts_by_id = {item["id"]: item for item in attempts}
    interaction = None
    if pending and run["status"] == "interrupted":
        held = [child["attempt_id"] for child in pending.get("source_tasks", [])] or [pending["attempt_id"]]
        interaction = next((attempts_by_id[item]["status"] for item in held
                            if item in attempts_by_id and attempts_by_id[item]["status"] in CNKI_INTERACTIONS), None)
    phase = state.runtime["phase"]
    if run["status"] in {"completed", "partial", "failed"}:
        phase = "finished"
    current_work_ids = {key: work["id"] for key, (work, _) in versions.items()}
    source_workers = {provider: {"provider": provider, "status": "waiting", "tasks": []}
                      for provider in run_sources(run)}
    decisions = []
    for index, item in enumerate(state.rounds):
        decision = {key: item[key] for key in ("id", "number", "created_at", "reason", "action")}
        if "observation" in item:
            decision["observation"] = item["observation"]
        decision.update({key: item[key] for key in ("proposed_action", "origin", "citation_issues", "dropped_batch_tasks")
                         if key in item})
        decision["coverage"] = [
            {**row, "evidence": [{**ref, "work_id": current_work_ids.get(ref["version_id"], ref["work_id"])}
                                 for ref in row["evidence"]]}
            for row in item["coverage"]
        ] if "coverage" in item else (decisions[-1]["coverage"] if decisions else [])
        result = item["result"]
        children = item.get("source_tasks", [])
        if item["action"]["type"] in {"search", "paginate"}:
            candidates = set((result or {}).get("candidates", []))
            following = state.rounds[index + 1:index + 2]
            screenings = [entry for step in following for entry in step["screenings"]
                          if entry["version_id"] in candidates]
            children = [{"task": item["action"], "attempt_id": item["attempt_id"], "metadata": result,
                         "assessment": {"screenings": screenings} if screenings else None}]
        if item["action"]["type"] == "search_batch":
            decision["action"] = {"type": "search_batch", "tasks": [
                {key: value for key, value in child["task"].items() if key != "cursor"} for child in children]}
        elif item["action"]["type"] == "check_impact":
            decision["action"] = {"type": "check_impact", "target_count": len(item["action"]["targets"])}
        for child in children:
            provider = child["task"]["provider"]
            view = _source_task_view(item, child, attempts_by_id, versions)
            if provider in source_workers:
                source_workers[provider]["status"] = view["status"]
                source_workers[provider]["tasks"].append(view)
            if child["attempt_id"] in attempts_by_id and "ordinal" in child:
                attempts_by_id[child["attempt_id"]].update(records=view["count"], added=None)
        if pdf_tasks := item.get("pdf_tasks"):
            decision["pdf_reads"] = [_pdf_task_view(child) for child in pdf_tasks]
        decision["status"] = "pending" if _pending_round(item) else "done"
        decision["result"] = ({key: value for key, value in result.items()
                               if key not in {"observations", "candidates", "metrics", "checked_version_ids",
                                              "metric_attempts", "final_result"}} if result is not None else None)
        decisions.append(decision)
    return {
        **run, "planning": state.plan, "plan_revision": state.revision, "phase": phase,
        "required_papers": state.required_papers(works),
        "confirmed_clarifications": state.confirmed_clarifications(),
        **{key: state.latest[key] for key in ("final_result", "stop_code", "bibliographic_verification_summary")
           if key in state.latest},
        **({"source_request_usage": state.source_request_usage()} if "request_budget_per_source" in run else {}),
        "cnki_interaction": interaction,
        "model": state.runtime["model"], "coverage": distribution_rows, "trace": attempts,
        "works": [{key: value for key, value in work.items() if key != "versions"} for work in works],
        "requests_used": len(attempts),
        "decisions": decisions, "source_workers": list(source_workers.values()),
        "socm": {
            "frontier": {"next": decisions[-1]["action"] if pending else None, "used": len(attempts),
                         "budget": run["request_budget"], "model_used": state.runtime["model_used"],
                         "model_budget": run["model_budget"]},
            "evidence": {"works": len(works), "versions": sum(len(work["versions"]) for work in works),
                         "sightings": len(state.records)},
            "coverage": {"questions": coverage, "rows": distribution_rows},
            "failures": [item for item in attempts
                         if item["status"] in {"failed", "rate_limited", "interrupted", *CNKI_INTERACTIONS}],
        },
    }
