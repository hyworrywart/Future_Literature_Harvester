"""Coordinate source workers and make one global decision from committed observations."""

from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import logging
import re
from threading import Event
from time import sleep, time
from urllib.parse import urlsplit

from . import bibliographic, discovery, required_papers, research_model, research_pdf, research_ranking, settings, sources
from .catalog import assemble, identifier
from .research_coverage import ground_proposed_coverage, verify_turn_coverage
from .research_state import (ResearchState, coverage_rows, metadata_observations,
                             normalized_excerpt, observed_evidence, version_index)

REQUESTS_PER_SOURCE = 10
PDF_CONTEXT_CHAR_BUDGET = 120_000
MAX_KEYWORD_SCANS_PER_PDF = 2
PUBLISHER_BUDGET = 6
IMPACT_BUDGET = 4
READ_ACTIONS = {"read_pdf", "read_publisher"}
METADATA_ACTIONS = {"search", "search_batch", "paginate"}
ARTICLE_INDEX_HOSTS = {"doi.org", "openalex.org", "europepmc.org", "dblp.org", "opaj.napstic.cn",
                       "pubmed.ncbi.nlm.nih.gov", "www.semanticscholar.org"}
logger = logging.getLogger(__name__)


def model_budget(request_budget: int) -> int:
    # Allow source screening and a controller decision per request, plus planning, verification and retries.
    return 12 + 2 * request_budget


def identify_plan(plan: research_model.ResearchPlan, allowed_sources: tuple[str, ...]) -> dict:
    payload = plan.model_dump(mode="json")
    if set(payload["required_sources"]) - set(allowed_sources):
        raise ValueError("必检来源必须在本次任务启用的来源中")
    if "cnki" in allowed_sources and "cnki" not in payload["required_sources"]:
        payload["required_sources"].append("cnki")
    for key, prefix in (("questions", "q"), ("required_papers", "paper"), ("discovery_lanes", "lane"),
                        ("clarifications", "choice")):
        items = payload[key]
        reserved = {item["id"] for item in items if item["id"] is not None}
        if len(reserved) != sum(item["id"] is not None for item in items):
            raise ValueError(f"{key} 的 ID 不能重复")
        next_id = 1
        for item in items:
            if item["id"] is None:
                while f"{prefix}{next_id}" in reserved:
                    next_id += 1
                item["id"] = f"{prefix}{next_id}"
                next_id += 1
    questions = {item["id"] for item in payload["questions"]}
    for lane in payload["discovery_lanes"]:
        lane["question_ids"] = list(dict.fromkeys(qid for qid in lane["question_ids"] if qid in questions))
    return payload


def _scope_years(plan: dict) -> tuple[int | None, int | None]:
    return plan["start_year"], plan["end_year"]


def _within_year(year: int | None, first: int | None, last: int | None) -> bool:
    return (first is None and last is None) or (
        year is not None and (first is None or year >= first) and (last is None or year <= last)
    )


def _task_key(step: dict) -> tuple:
    return (step["provider"], " ".join(step["query"].casefold().split()), step["start_year"] or None,
            step["end_year"] or None, step.get("cursor"))


def _pdf_rounds(state: ResearchState) -> list[dict]:
    reads = []
    for turn in state.rounds:
        if turn["action"]["type"] == "read_pdf":
            reads.append(turn)
        reads.extend({"action": child["task"], "result": child["result"], "early": True}
                     for child in turn.get("pdf_tasks", []))
    return reads


def _pdf_progress(state: ResearchState) -> dict:
    progress = {}
    for turn in _pdf_rounds(state):
        result = turn["result"]
        if result is None:
            continue
        version_id = turn["action"]["version_id"]
        item = progress.setdefault(version_id, {"version_id": version_id, "page_count": 0, "read_pages": []})
        item["page_count"] = max(item["page_count"], result.get("page_count", 0))
        if item.get("status") not in {"read", "indexed"} or result["status"] in {"read", "indexed"}:
            item["status"] = result["status"]
        method = result.get("search_method")
        if method in {"keyword", "opening", "no_match"}:
            item["keyword_scans"] = item.get("keyword_scans", 0) + 1
            item["search_terms"] = list(dict.fromkeys([*item.get("search_terms", []), *turn["action"].get("search_terms", [])]))
        if method == "keyword":
            item["matched_pages"] = sorted(set(item.get("matched_pages", [])) | {page["page"] for page in result.get("pages", [])})
        elif method == "opening" or turn.get("early") or turn["action"].get("pages"):
            item["read_pages"] = sorted(set(item["read_pages"]) | {page["page"] for page in result.get("pages", [])})
        if result["status"] == "indexed":
            item["indexed_pages"] = [page["page"] for page in result.get("pages", []) if page.get("preview")]
    return progress


def _publisher_progress(state: ResearchState) -> set[str]:
    return {turn["action"]["version_id"] for turn in state.rounds
            if turn["action"]["type"] == "read_publisher" and turn["result"] is not None}


def _has_article_entry(version: dict) -> bool:
    sightings = version.get("provenance", {}).get("title", [])
    return any(urlsplit(item.get("url") or "").netloc.casefold() in ARTICLE_INDEX_HOSTS for item in sightings)


def _reading_attempts(state: ResearchState) -> Counter:
    publisher_reads = [turn for turn in state.rounds if turn["action"]["type"] == "read_publisher"]
    return Counter(qid for turn in [*_pdf_rounds(state), *publisher_reads] if turn.get("result")
                   for qid in turn["action"].get("question_ids", []))


def _retrieval_question_links(state: ResearchState) -> tuple[dict, dict]:
    linked = defaultdict(set)
    targeted = defaultdict(set)
    for turn in state.rounds:
        action, result = turn["action"], turn.get("result") or {}
        if action["type"] in {"search", "paginate"}:
            retrievals = [(action, result)]
        elif action["type"] == "search_batch":
            retrievals = [(child["task"], child.get("metadata") or {}) for child in turn.get("source_tasks", [])]
        else:
            continue
        for task, metadata in retrievals:
            ids = set(task.get("question_ids", []))
            for version_id in metadata.get("candidates", []):
                linked[version_id].update(ids)
                if len(ids) == 1:
                    targeted[version_id].update(ids)
    return linked, targeted


def _pdf_search_terms(suggested: list[str], question: dict) -> list[str]:
    if not suggested:
        # Older model replies can still supply short evidence phrases through the plan.
        descriptions = [*question.get("criteria", []), question.get("expected_evidence", "")]
        suggested = [phrase.strip() for description in descriptions
                     for phrase in re.split(r"[，、。；？！:：,;?\n()（）]+", description)
                     if 2 <= len(phrase.strip()) <= 64 and len(phrase.split()) <= 6]
    terms = {}
    for phrase in suggested:
        term = normalized_excerpt(phrase)
        terms.setdefault(term.casefold(), term)
    return list(terms.values())[:8]


def _new_pdf_terms(suggestions: dict, question_ids: list[str], prior: dict | None) -> list[str]:
    if prior and (prior["status"] not in {"indexed", "read"}
                  or prior.get("keyword_scans", 0) >= MAX_KEYWORD_SCANS_PER_PDF):
        return []
    used = {term.casefold() for term in (prior or {}).get("search_terms", [])}
    fresh = [term for qid in question_ids for term in suggestions.get(qid, [])
             if normalized_excerpt(term).casefold() not in used]
    return _pdf_search_terms(fresh, {})


def _pdf_anchored_pages(prior: dict) -> set[int]:
    # A keyword excerpt anchors its page and the pages immediately around it.
    return set(prior.get("indexed_pages", ())) | {
        page + offset for page in prior.get("matched_pages", ()) for offset in (-1, 0, 1)
        if 1 <= page + offset <= prior["page_count"]
    }


def _early_pdf_tasks(state: ResearchState, turn: dict, works: list[dict]) -> list[dict]:
    action = turn["action"]
    if (state.run["mode"] != "live" or not state.plan.get("allow_pdf", True)
            or action["type"] not in METADATA_ACTIONS | READ_ACTIONS | {"replan"}):
        return []
    attempted = {item["action"]["version_id"] for item in _pdf_rounds(state)}
    explicit = action["type"] == "read_pdf"
    if explicit:
        attempted.add(action["version_id"])
    budget = state.run.get("pdf_budget")
    # Tasks created with a finite budget retain a slot for a later model decision.
    slots = budget - len(attempted) - 1 if budget is not None else None
    unresolved = {row["id"]: row for row in turn["coverage"] if row["required"] and row["status"] != "supported"}
    if not unresolved or (slots is not None and slots <= 0):
        return []

    screens = state.screenings() | {item["version_id"]: item for item in turn["screenings"]}
    linked, targeted = _retrieval_question_links(state)
    evidence_links = defaultdict(set)
    for qid, row in unresolved.items():
        for evidence in row["evidence"]:
            evidence_links[evidence["version_id"]].add(qid)
    versions = version_index(works)
    already_read = {versions[version_id][0]["id"] for version_id, progress in _pdf_progress(state).items()
                    if version_id in versions and progress["status"] == "read"}
    if explicit and action["version_id"] in versions:
        already_read.add(versions[action["version_id"]][0]["id"])
    attempts = _reading_attempts(state)
    candidates = []
    for version_id, (work, version) in versions.items():
        if (version_id in attempted or work["id"] in already_read
                or screens.get(version_id, {}).get("status") != "included"):
            continue
        cache = version.get("pdf") or {}
        known_pdf = bool(version.get("source_pdf_url") or version.get("europepmc_pdf_candidates")
                         or cache.get("status") == "downloaded" or cache.get("direct_pdf_license"))
        linked_gaps = (targeted[version_id] | evidence_links[version_id]) & unresolved.keys()
        if known_pdf:
            linked_gaps = linked_gaps or (linked[version_id] & unresolved.keys())
        if linked_gaps and (known_pdf or version.get("doi")):
            candidates.append((work["id"], version, linked_gaps, known_pdf))

    priority = {qid: {"high": 0, "low": 2}.get(row.get("priority"), 1) for qid, row in unresolved.items()}
    tasks, scheduled_works = [], set()
    for _ in range(len(candidates) if slots is None else slots):
        options = [(attempts[qid], not known_pdf, priority[qid], qid, work_id, version["id"], version["title"])
                   for work_id, version, qids, known_pdf in candidates if work_id not in scheduled_works
                   for qid in qids]
        if not options:
            break
        _, _, _, qid, work_id, version_id, title = min(options)
        scheduled_works.add(work_id)
        attempts[qid] += 1
        task = {"type": "read_pdf", "version_id": version_id, "title": title,
                "question_ids": [qid], "pages": None}
        terms = _pdf_search_terms(turn.get("pdf_search_terms", {}).get(qid, []), unresolved[qid])
        if terms:
            task["search_terms"] = terms
        tasks.append(task)
    return tasks


def _reading_candidates(state: ResearchState, works: list[dict], screenings: dict, unresolved: list,
                        pdf_search_terms: dict | None = None) -> list[dict]:
    if not unresolved:
        return []
    questions = {row["id"] for row in unresolved}
    required = {row["version_id"] for row in state.required_papers(works) if row.get("identity_match")}
    linked, targeted = _retrieval_question_links(state)
    direct = defaultdict(set)
    read_counts = _reading_attempts(state)
    for row in unresolved:
        for evidence in row["evidence"]:
            direct[evidence["version_id"]].add(row["id"])
    publisher_checked = _publisher_progress(state)
    publisher_available = len(publisher_checked) < state.run.get("publisher_budget", 0)
    pdf_progress = _pdf_progress(state)
    pdf_budget = state.run.get("pdf_budget")
    pdf_available = pdf_budget is None or len(pdf_progress) < pdf_budget
    ranked = []
    for version_id, (_, version) in version_index(works).items():
        status = screenings.get(version_id, {}).get("status")
        if status not in {"included", "uncertain"}:
            continue
        focused = direct[version_id] or (targeted[version_id] & questions)
        related = linked[version_id] & questions
        question_ids = sorted(focused or related or questions)
        actions = []
        if (publisher_available and version_id not in publisher_checked and _has_article_entry(version)
                and research_pdf.publisher_url(version)):
            actions.append({"type": "read_publisher"})
        if state.plan.get("allow_pdf", True):
            prior = pdf_progress.get(version_id)
            terms = _new_pdf_terms(pdf_search_terms or {}, question_ids, prior)
            if not prior:
                if pdf_available and (version.get("pdf_link_available") or (version.get("pdf") or {}).get("status") == "downloaded"):
                    actions.append({"type": "read_pdf", "pages": None, **({"search_terms": terms} if terms else {})})
            elif prior["status"] in {"indexed", "read"}:
                can_scan = prior.get("keyword_scans", 0) < MAX_KEYWORD_SCANS_PER_PDF
                if terms or (can_scan and pdf_search_terms is None):
                    actions.append({"type": "read_pdf", "pages": None, **({"search_terms": terms} if terms else {})})
                unread_matches = sorted(set(prior.get("matched_pages", ())) - set(prior["read_pages"]))
                if unread_matches:
                    actions.append({"type": "read_pdf", "pages": unread_matches[:research_pdf.MAX_READ_PAGES]})
        for action in actions:
            priority = (not focused, min(read_counts[qid] for qid in question_ids), not direct[version_id],
                        not related, status != "included", version_id not in required,
                        action["type"] != "read_publisher")
            ranked.append((priority, {**action, "version_id": version_id, "question_ids": question_ids,
                                      "focused_question_ids": sorted(focused), "title": version["title"],
                                      "doi": version.get("doi") or ""}))
    return [candidate for _, candidate in sorted(ranked, key=lambda item: item[0])]


def _reading_candidate_action(candidate: dict) -> dict:
    return {key: value for key, value in candidate.items() if key not in {"title", "doi", "focused_question_ids"}}


def _balance_reading_action(state: ResearchState, turn: dict, works: list[dict], screens: dict,
                            unresolved: list[dict]) -> dict:
    action = turn["action"]
    if action["type"] not in READ_ACTIONS or len(unresolved) < 2:
        return turn
    attempts = _reading_attempts(state)
    if max((attempts[row["id"]] for row in unresolved), default=0) < 2:
        return turn
    questions = {row["id"]: row["question"] for row in unresolved}
    candidates = _reading_candidates(state, works, screens, unresolved, turn.get("pdf_search_terms", {}))
    current_focus = next((item["focused_question_ids"] for item in candidates
                          if item["version_id"] == action["version_id"] and item["focused_question_ids"]), [])
    current_ids = questions.keys() & set(current_focus or action["question_ids"])
    current_attempts = min((attempts[qid] for qid in current_ids), default=0)
    for candidate in candidates:
        ids = candidate["focused_question_ids"]
        if (candidate["version_id"] == action["version_id"] or not ids
                or screens[candidate["version_id"]]["status"] != "included"
                or min(attempts[qid] for qid in ids) + 2 > current_attempts):
            continue
        gap = questions[min(ids, key=lambda qid: attempts[qid])]
        return {**turn, "proposed_action": turn.get("proposed_action", _describe_action(action)),
                "action": _reading_candidate_action(candidate), "origin": "system",
                "reason": f"优先核读《{candidate['title']}》，为尝试较少的必查问题「{gap}」补证据。"}
    return turn


def _prior_evidence_observations(state: ResearchState, works: list[dict], observations: dict,
                                 screens: dict, unresolved: list[dict]) -> dict:
    if not unresolved:
        return {}
    _, targeted = _retrieval_question_links(state)
    cited = {item["observation_id"] for row in unresolved for item in row["evidence"]}
    recent = {item["id"] for item in state.latest.get("observations", [])}
    known = version_index(works)
    old_versions = known.keys() - set(state.latest.get("candidates", []))
    omitted = cited | recent
    named_works = {row["work_id"] for row in state.required_papers(works) if row.get("identity_match")}
    named_groups = {work["possible_duplicate_group"] for work in works
                    if work["id"] in named_works and work.get("possible_duplicate_group")}
    available = [
        item for item in reversed(list(observations.values()))
        if item["field"] != "title" and item["id"] not in omitted and item["version_id"] in old_versions
        and screens.get(item["version_id"], {}).get("status") in {"included", "uncertain"}
    ]
    priority_versions = {key for key, (work, _) in known.items()
                         if work["id"] in named_works or work.get("possible_duplicate_group") in named_groups}
    available.sort(key=lambda item: item["version_id"] not in priority_versions)
    limit = min(3, max(1, 12 // len(unresolved)))
    result = {}
    for row in unresolved:
        works_with_evidence = {item["work_id"] for item in row["evidence"]}
        matches, seen = [], set()
        for item in available:
            work, version = known[item["version_id"]]
            if work["id"] in seen or not (row["id"] in targeted[item["version_id"]] or work["id"] in works_with_evidence):
                continue
            matches.append({key: value for key, value in item.items() if key in {
                "id", "version_id", "field", "url", "page", "section",
            }} | {"title": version["title"], "text": item["text"][:2200]})
            seen.add(work["id"])
            if len(matches) == limit:
                break
        if matches:
            result[row["id"]] = matches
    return result


def _paused_sources(state: ResearchState) -> set:
    paused = {row["provider"] for row in state.attempts if row["status"] == "rate_limited"}
    if "request_budget_per_source" not in state.run and any(
        row["provider"] == "cnki" and row["status"] in {"succeeded", "failed"} for row in state.attempts
    ):
        paused.add("cnki")
    return paused


def _exhausted_sources(state: ResearchState) -> set[str]:
    return {provider for provider, usage in state.source_request_usage().items() if usage["used"] >= usage["budget"]}


def _available_sources(state: ResearchState) -> list[str]:
    if state.run.get("evidence_only"):
        return []
    unavailable = _paused_sources(state) | _exhausted_sources(state)
    return [provider for provider in settings.run_sources(state.run) if provider not in unavailable]


def _unchecked_sources(state: ResearchState) -> list[str]:
    tried = {row["provider"] for row in state.attempts if row["status"] != "interrupted"}
    return [source for source in state.plan.get("required_sources", []) if source not in tried]


def _first_wave_sources(state: ResearchState) -> tuple[str, ...]:
    if state.run.get("search_all_selected_sources") and not state.rounds:
        return settings.run_sources(state.run)
    return ()


def _planned_action(state: ResearchState, works: list[dict]) -> dict | None:
    available = _available_sources(state)
    if (not available or _first_wave_sources(state) or len(state.attempts) >= state.run["request_budget"]
            or state.run["model_budget"] - state.runtime["model_used"] < 4):
        return None
    checklist = state.required_papers(works)
    if action := required_papers.next_action(state.plan, checklist, available, state.attempts):
        return action
    lanes = state.plan.get("discovery_lanes", [])
    if action := discovery.next_lane_action(lanes, state.attempts, available, state.plan):
        return action
    if "openalex" not in available or not (lanes or checklist):
        return None
    directions = {turn["action"]["citation_direction"] for turn in state.rounds if "citation_direction" in turn["action"]}
    direction = next((kind for kind in ("references", "citing") if kind not in directions), None)
    if not direction:
        return None
    mandatory = [row for row in checklist if row.get("identity_match")]
    priority = [row["version_id"] for row in mandatory]
    seeds = discovery.seed_candidates(works, state.screenings(), prioritized_version_ids=priority)
    if (not any(seed["work_id"] in {row["work_id"] for row in mandatory} for seed in seeds)
            and not any(turn["action"].get("discovery_seed_doi") for turn in state.rounds)):
        if seed := next((row for row in mandatory if row["matched_doi"]), None):
            return {"type": "search", "provider": "openalex", "query": seed["matched_doi"],
                    "start_year": None, "end_year": None, "cursor": None,
                    "question_ids": [question["id"] for question in state.plan["questions"]],
                    "discovery_seed_doi": seed["matched_doi"], "citation_seed_title": seed["matched_title"]}
    if seeds:
        seed = seeds[0]
        first, last = _scope_years(state.plan)
        return {"type": "search", "provider": "openalex", "query": discovery.citation_query(direction, seed["openalex_id"]),
                "start_year": first, "end_year": last, "cursor": None,
                "question_ids": [question["id"] for question in state.plan["questions"]],
                "citation_direction": direction, "citation_seed_title": seed["title"]}
    return None


def _planned_reason(state: ResearchState, action: dict) -> str:
    if label := action.get("required_paper_label"):
        return f"独立查找必纳文献《{label}》，按题名、作者、年份或 DOI 与专题结果交叉核对。"
    if label := action.get("citation_seed_title"):
        if action.get("discovery_seed_doi"):
            return f"按已采集的 DOI 为《{label}》建立引文追踪入口。"
        direction = "参考文献" if action["citation_direction"] == "references" else "后续引文"
        return f"沿《{label}》的{direction}补查，发现主题词搜索可能漏掉的相关研究。"
    label = next(lane["label"] for lane in state.plan["discovery_lanes"] if lane["id"] == action["lane_id"])
    return f"补查计划中的独立检索方向「{label}」。"


def _validate_first_wave(action: dict, selected: tuple[str, ...]) -> None:
    tasks = action["tasks"] if action["type"] == "search_batch" else [action]
    searched = {task["provider"] for task in tasks if task["type"] == "search"}
    if searched != set(selected) or len(tasks) != len(selected):
        kind = "search_batch" if len(selected) > 1 else "search"
        raise ValueError(f"首轮需要用 {kind} 分别检索所有已选来源，每个来源一次：{', '.join(selected)}")


def _page_options(state: ResearchState) -> dict:
    used = {_task_key(row) for row in state.attempts if row["status"] != "interrupted"}
    available = _available_sources(state)
    pages = {}
    for row in state.attempts:
        cursor = row["next_cursor"]
        if (row["status"] != "succeeded" or row["provider"] not in available or not cursor
                or cursor == row["cursor"]):
            continue
        task = {field: row[field] for field in ("provider", "query", "start_year", "end_year")}
        task.update(start_year=task["start_year"] or None, end_year=task["end_year"] or None, cursor=cursor)
        if _task_key(task) not in used:
            pages[row["id"]] = task
    return pages


def _search_history(state: ResearchState) -> dict:
    history = defaultdict(list)
    for row in state.attempts:
        if row["cursor"] is None and row["status"] != "interrupted":
            history[_task_key(row)].append(row)
    return history


def _can_retry_search(attempts: list[dict]) -> bool:
    return len(attempts) == 1 and attempts[0]["status"] == "retrying"


def _tried_queries(state: ResearchState) -> list[dict]:
    available = _available_sources(state)
    return [
        {"provider": provider, "query": attempts[-1]["query"],
         "start_year": first, "end_year": last, "status": attempts[-1]["status"],
         "can_retry": provider in available and _can_retry_search(attempts),
         **({"detail": attempts[-1]["detail"]} if provider == "cnki" and attempts[-1].get("detail") else {})}
        for (provider, _, first, last, _), attempts in _search_history(state).items()
    ]


def _action_for(state: ResearchState, action: dict, questions: set, screenings: dict, versions: dict,
                blocked: dict, *, pdf_search_terms: dict | None = None) -> dict:
    kind = action["type"]
    if state.run.get("evidence_only") and kind in {"search", "search_batch", "paginate"}:
        raise ValueError("本轮继续核读已采集题录和补充出处，保留之前的检索记录")
    if kind == "finish":
        unchecked = [provider for provider in _unchecked_sources(state) if provider in _available_sources(state)]
        if unchecked and len(state.attempts) < state.run["request_budget"]:
            raise ValueError(f"已确认的计划仍要求检查来源：{', '.join(unchecked)}")
        return {key: value for key, value in action.items() if value is not None}
    if kind == "search_batch":
        tasks = [_action_for(state, task, questions, screenings, versions, blocked)
                 for task in action["tasks"]]
        duplicates = [provider for provider, count in Counter(task["provider"] for task in tasks).items() if count > 1]
        if duplicates:
            blocked["replan_reason"] = (
                f"并行批次重复分派了来源 {'、'.join(duplicates)}。本轮请求未发送。"
                "每轮为同一个来源最多提交一个动作，请选择优先的检索式或分页。"
            )
        return {**action, "tasks": tasks}
    ids = action["question_ids"]
    if len(set(ids)) != len(ids) or not set(ids) <= questions:
        raise ValueError("动作引用了无效的子问题")
    if kind == "read_publisher":
        version_id = action["version_id"]
        checked = _publisher_progress(state)
        if version_id in checked or len(checked) >= state.run.get("publisher_budget", 0):
            raise ValueError("该出版方页面已尝试读取或出版方页面读取额度已用完")
        if (version_id not in versions or screenings.get(version_id, {}).get("status") not in {"included", "uncertain"}
                or not research_pdf.publisher_url(versions[version_id][1])):
            raise ValueError("请选择本任务中可核对出版方入口的纳入或待核实版本")
        return action
    if kind == "read_pdf":
        if not state.plan.get("allow_pdf", True):
            raise ValueError("已确认的计划仅使用题录与摘要，请选择检索或收尾")
        version_id = action["version_id"]
        if version_id not in versions or screenings.get(version_id, {}).get("status") not in {"included", "uncertain"}:
            raise ValueError("PDF 动作需要本任务已判断为纳入或待核实的论文版本")
        progress = _pdf_progress(state)
        prior = progress.get(version_id)
        budget = state.run.get("pdf_budget")
        if prior is None and budget is not None and len(progress) >= budget:
            raise ValueError("自动获取 PDF 的预算已用完")
        pages = action["pages"]
        unanchored = bool(pages and state.run.get("mode") == "live"
                          and (not prior or not set(pages) <= _pdf_anchored_pages(prior)))
        if pages:
            if len(set(pages)) != len(pages):
                raise ValueError("PDF 页码不能重复")
            if prior and max(pages) > prior["page_count"]:
                raise ValueError("PDF 页码不可用")
        if (not pages or unanchored) and (terms := _new_pdf_terms(pdf_search_terms or {}, ids, prior)):
            return {**action, "pages": None, "search_terms": terms}
        if unanchored or (prior and (not pages or set(pages) & set(prior["read_pages"]))):
            blocked["blocked_pdf"] = {"version_id": version_id, "pages": pages}
            if unanchored:
                reason = "拟议页码没有关键词命中或索引预览作为定位依据。请用论文所用语言提供新关键词，或核查其他论文。"
            elif pages:
                reason = "拟议的 PDF 页码包含已读取的页。请核对已有片段，或改查其他论文。"
            else:
                reason = "此 PDF 已尝试索引或读取，本轮没有可用的新关键词。请核对已有片段，或改查其他论文。"
            blocked["replan_reason"] = reason
        return action
    if kind == "paginate":
        parent = _page_options(state).get(action["attempt_id"])
        if parent is None:
            raise ValueError("分页引用必须来自仍有下一页且来源额度可用的本任务成功请求")
        return {**action, **parent}
    provider = action["provider"]
    if provider not in settings.run_sources(state.run):
        raise ValueError("该检索来源在本次任务中未启用")
    if provider in _exhausted_sources(state):
        raise ValueError(f"{provider} 的题录请求额度已用完，请选择其他来源或收尾")
    first_scope, last_scope = _scope_years(state.plan)
    first = action["start_year"] if action["start_year"] is not None else first_scope
    last = action["end_year"] if action["end_year"] is not None else last_scope
    if (first is not None and last is not None and first > last
            or first_scope is not None and first < first_scope
            or last_scope is not None and last > last_scope):
        raise ValueError("检索年份超出已确认的研究范围")
    task = {**action, "start_year": first, "end_year": last, "cursor": None}
    past = _search_history(state).get(_task_key(task), [])
    paused = provider in _paused_sources(state)
    if past and (paused or not _can_retry_search(past)):
        blocked.setdefault("blocked_queries", []).append({
            "provider": action["provider"], "query": action["query"], "start_year": first, "end_year": last,
            "attempt_id": past[-1]["id"], "status": past[-1]["status"],
        })
        return task
    if paused:
        if provider == "cnki" and "request_budget_per_source" not in state.run:
            raise ValueError("本次研究已用过一次知网题录检索，请使用现有结果、其他来源或收尾")
        raise ValueError("来源本轮已限流，请选择其他来源或收尾")
    return task


def _scope_assessment(plan: dict, version: dict) -> dict:
    if plan.get("start_date") or plan.get("end_date") or plan.get("deliverable") or plan.get("publication_types"):
        date_status = research_ranking.date_eligibility(plan, version)
        if date_status == "outside":
            return {"status": "excluded", "reason": "来源记录的发表日期在已确认的研究范围之外。"}
        if date_status == "unverified":
            return {"status": "uncertain", "reason": "来源日期精度不足，尚无法核实是否在研究范围内。"}
        if not research_ranking.publication_type_eligible(plan, version):
            return {"status": "excluded" if version.get("publication_type") else "uncertain",
                    "reason": "来源记录的文献类型无法满足已确认的研究范围。"}
    return {}


def _source_screening_defaults(state: ResearchState, versions: dict) -> dict:
    if not state.rounds:
        return {}
    candidates = set(state.latest.get("candidates", [])) & versions.keys()
    proposals = defaultdict(list)
    unassessed = set()
    for child in state.rounds[-1].get("source_tasks", []):
        metadata = child["metadata"] or {}
        if metadata.get("status") != "succeeded":
            continue
        source_ids = set(metadata.get("candidates", [])) & candidates
        assessment = child["assessment"] or {}
        screens = {item["version_id"]: item for item in assessment["screenings"]} if assessment.get("status") == "complete" else {}
        unassessed.update(source_ids - screens.keys())
        for version_id in source_ids & screens.keys():
            proposals[version_id].append((child["task"]["provider"], screens[version_id]))

    previous = state.screenings()
    first, last = _scope_years(state.plan)
    defaults = {}
    for version_id, entries in proposals.items():
        screen = entries[0][1]
        status = screen["status"]
        if (version_id in unassessed or any(item["status"] != status for _, item in entries)
                or (version_id in previous and previous[version_id]["status"] != status)
                or (status == "included" and not _within_year(versions[version_id][1]["year"], first, last))):
            continue
        scope = _scope_assessment(state.plan, versions[version_id][1]) if status == "included" else {}
        defaults[version_id] = {**screen, **scope, "source_providers": [provider for provider, _ in entries]}
    return defaults


def _decision_screenings(state: ResearchState, proposed: list[dict], versions: dict, defaults: dict,
                         previous: dict, recover: bool, pinned: dict) -> dict:
    counts = Counter(item["version_id"] for item in proposed)
    if not recover and (any(count > 1 for count in counts.values()) or not counts.keys() <= versions.keys()):
        raise ValueError("只可评估本任务已有版本，每个版本最多判断一次")
    screens = defaults | {item["version_id"]: item for item in proposed
                          if item["version_id"] in versions and counts[item["version_id"]] == 1} | pinned
    missing = sorted((set(state.latest.get("candidates", [])) & versions.keys()) - screens.keys())
    if missing and not recover:
        ids = "、".join(missing[:8])
        raise ValueError(f"还有 {len(missing)} 个候选版本需要明确判断（{ids}）。请逐项填写 required_screening_ids。")
    for key in missing:
        screens[key] = previous.get(key, {"version_id": key, "status": "uncertain",
                                          "reason": "主 Agent 未能完成该版本的筛选，暂待核实。",
                                          **_scope_assessment(state.plan, versions[key][1])})
    first, last = _scope_years(state.plan)
    exact_dates = state.plan.get("start_date") or state.plan.get("end_date")
    for key, item in screens.items():
        if key in pinned:
            continue
        version = versions[key][1]
        if item["status"] == "included":
            if not exact_dates and not _within_year(version["year"], first, last):
                if not recover:
                    raise ValueError("纳入的版本需要有符合研究范围的来源年份")
                screens[key] = {**item, "status": "uncertain" if version["year"] is None else "excluded",
                                "reason": "来源年份待核实或超出研究范围。"}
            else:
                screens[key] = {**item, **_scope_assessment(state.plan, version)}
    return screens


def _validate(state: ResearchState, decision: research_model.Decision, works: list[dict],
              observations: dict, defaults: dict, *, recover: bool = False, planned_action: dict | None = None) -> dict:
    payload = decision.model_dump(mode="json")
    versions = version_index(works)
    screenings = state.screenings()
    new_screens = _decision_screenings(state, payload["screenings"], versions, defaults, screenings, recover,
                                      _pinned_screenings(state, works))
    screenings.update(new_screens)
    questions = {item["id"]: item for item in state.plan["questions"]}
    assessments, citation_issues = ground_proposed_coverage(
        payload["coverage"], questions, state.assessments(observations, versions), observations, screenings, versions
    )
    selected = _first_wave_sources(state)
    if selected:
        _validate_first_wave(payload["action"], selected)
    search_terms = {qid: terms for qid, terms in payload["pdf_search_terms"].items() if qid in questions and terms}
    blocked = {}
    try:
        action = planned_action or _action_for(state, payload["action"], set(questions), screenings, versions, blocked,
                                              pdf_search_terms=search_terms)
        if not blocked:
            remaining = state.run["request_budget"] - len(state.attempts)
            if action["type"] == "search_batch" and len(action["tasks"]) > remaining:
                raise ValueError("并行批次的来源数超过剩余题录请求预算")
            if action["type"] in {"search", "paginate"} and remaining <= 0:
                raise ValueError("题录请求预算已用完，请审阅现有证据并选择其他动作或收尾")
    except ValueError as error:
        if not recover or state.latest.get("invalid_action"):
            raise
        action = payload["action"]
        blocked = {"invalid_action": True, "replan_reason": f"{error}。已保留本轮筛选与可核实证据，拟议动作未执行，请重新选择。"}
    summary = state.latest.get("summary", "需求已拆解，尚未向来源发出请求")
    turn = {"reason": payload["reason"], "action": action, "screenings": list(new_screens.values()),
            "assessments": assessments,
            "observation": {"summary": summary, "candidate_count": len(state.latest.get("candidates", [])),
                            "previous_round": state.rounds[-1]["number"] if state.rounds else None}}
    if search_terms:
        turn["pdf_search_terms"] = search_terms
    if planned_action:
        turn.update(reason=_planned_reason(state, planned_action), origin="system",
                    proposed_action=_describe_action(payload["action"]))
    elif action["type"] == "read_pdf" and payload["action"].get("pages") and action.get("search_terms"):
        turn["proposed_action"] = _describe_action(payload["action"])
    if citation_issues:
        turn["citation_issues"] = citation_issues
    if decision.dropped_batch_tasks:
        turn["dropped_batch_tasks"] = list(decision.dropped_batch_tasks)
    if blocked:
        if blocked_queries := blocked.get("blocked_queries"):
            duplicates = "、".join(f"{task['provider']}「{task['query']}」" for task in blocked_queries)
            blocked["replan_reason"] = (
                blocked.get("replan_reason", "") +
                f"该检索已执行：{duplicates}。本轮拟议检索未发送，请修改检索式、切换来源或使用已有分页。"
            )
        turn.update(action={"type": "replan"}, proposed_action=_describe_action(action), **blocked)
    elif action["type"] == "search_batch":
        turn["baseline_metadata"] = list(metadata_observations(works))
        turn["baseline_works"] = len(works)
    return turn


def _candidate_details(works: list[dict], observations: dict, wanted: set, screenings: dict, plan: dict) -> tuple[list, list]:
    candidates, known = [], []
    candidate_fields = defaultdict(list)
    for item in observations.values():
        if item["version_id"] in wanted and item["field"] in {"title", "abstract"}:
            candidate_fields[item["version_id"], item["field"]].append(item)
    for version_id, (_, version) in version_index(works).items():
        detail = {field: version.get(field) for field in ("title", "year", "date", "venue", "kind", "publication_type")}
        detail.update(version_id=version_id, status=screenings.get(version_id, {}).get("status", "pending"))
        if scope := _scope_assessment(plan, version):
            detail["scope_assessment"] = scope
        known.append({**detail, "title": detail["title"][:180]})
        if version_id in wanted:
            facts = [item for field in ("title", "abstract")
                     for item in candidate_fields[version_id, field][-len(settings.SOURCE_IDS):]]
            candidates.append({**detail, "authors": version.get("authors", [])[:5],
                               "observations": [{"id": item["id"], "field": item["field"],
                                                 "text": item["text"][:2200]} for item in facts]})
    return candidates, known


def _describe_action(action: dict) -> dict:
    if action["type"] == "search_batch":
        return {"type": "search_batch", "tasks": [_describe_action(task) for task in action["tasks"]]}
    return {key: value for key, value in action.items() if key != "cursor"}


def _pinned_screenings(state: ResearchState, works: list[dict]) -> dict:
    return {item["version_id"]: {"version_id": item["version_id"], "status": "included",
                                 "reason": f"对应用户点名的必纳文献：{item['label']}。"}
            for item in state.required_papers(works) if item.get("identity_match")}


def _decision_latest(latest: dict) -> dict:
    result = {key: value for key, value in latest.items() if key not in {"metrics", "metric_attempts", "checked_version_ids"}}
    versions = {item["version_id"] for item in result.get("pdf_reads", [])}
    observations = result.get("observations", [])
    excerpts = {item["id"]: item["text"] for item in observations
                if item["field"] == "pdf" and item["version_id"] in versions}
    if sum(map(len, excerpts.values())) <= PDF_CONTEXT_CHAR_BUDGET:
        return result

    # Keep every physical page addressable even when a batch exceeds the model's excerpt budget.
    limit = max(1, PDF_CONTEXT_CHAR_BUDGET // len(excerpts))
    tail = limit // 3
    clipped = {key: {"text": text[:limit - tail], "context_truncated": True,
                     **({"end_excerpt": text[-tail:]} if tail else {})}
               for key, text in excerpts.items() if len(text) > limit}
    result["observations"] = [{**item, **clipped[item["id"]]} if item["id"] in clipped else item
                              for item in observations]
    return result


def _context(state: ResearchState, works: list[dict], observations: dict, defaults: dict,
             planned_action: dict | None = None) -> dict:
    screens = state.screenings()
    candidates, known = _candidate_details(works, observations, set(state.latest.get("candidates", [])), screens, state.plan)
    coverage = coverage_rows(state.plan, state.assessments(observations, version_index(works)),
                             screens, works, observations)
    unresolved = [row for row in coverage if row["required"] and row["status"] != "supported"]
    pdf_budget = state.run.get("pdf_budget")
    remaining = {
        "metadata": 0 if state.run.get("evidence_only") else state.run["request_budget"] - len(state.attempts),
        "model": state.run["model_budget"] - state.runtime["model_used"],
        "pdfs": (None if pdf_budget is None else
                 pdf_budget - len({turn["action"]["version_id"] for turn in _pdf_rounds(state)})),
        "publisher_reads": state.run.get("publisher_budget", 0) - len(_publisher_progress(state)),
    }
    if usage := state.source_request_usage():
        remaining["metadata_by_source"] = {provider: counts["budget"] - counts["used"]
                                           for provider, counts in usage.items()}
    enabled = settings.run_sources(state.run)
    available = _available_sources(state)
    ranking = _ranking(state, works, screens)
    required_papers_context = state.required_papers(works)
    pinned_ids = {paper["version_id"] for paper in required_papers_context if paper.get("identity_match")}
    read_attempts = _reading_attempts(state)
    method_observations = [
        {key: item[key] for key in ("id", "version_id", "field", "url")} | {"text": item["text"][:1800]}
        for item in observations.values() if item["version_id"] in pinned_ids and item["field"] == "abstract"
    ][:12]
    return {
        "request": state.run["request"], "plan": state.plan,
        "evidence_only": bool(state.run.get("evidence_only")),
        "confirmed_clarifications": state.confirmed_clarifications(),
        "required_papers": required_papers_context,
        "required_paper_abstracts": method_observations,
        **({"scheduled_retrieval": _describe_action(planned_action)} if planned_action else {}),
        "latest": _decision_latest(state.latest),
        "candidates": candidates, "known_versions": known,
        "default_screenings": [defaults[key] for key in sorted(defaults)],
        "required_screening_ids": sorted({item["version_id"] for item in candidates} - defaults.keys()),
        "coverage": coverage,
        "reading_candidates": _reading_candidates(state, works, screens | defaults, unresolved)[:16],
        "reading_attempts_by_question": {row["id"]: read_attempts[row["id"]] for row in unresolved},
        "prior_evidence_observations": _prior_evidence_observations(state, works, observations, screens | defaults,
                                                                    unresolved),
        **({"ranking_progress": {key: value for key, value in ranking.items() if key != "items"}}
           if ranking else {}),
        "recent": [{"action": _describe_action(item["action"]),
                    "status": item["result"]["status"], "summary": item["result"]["summary"],
                    **({"citation_issues": item["citation_issues"]} if item.get("citation_issues") else {}),
                    "sources": {child["provider"]: child["status"]
                                for child in item["result"].get("source_results", [])}}
                   for item in state.rounds[-6:] if item["result"]],
        "available_providers": available,
        "max_parallel_sources": min(len(available), remaining["metadata"]),
        "first_wave_sources": list(_first_wave_sources(state)),
        "source_catalog": settings.catalog(enabled),
        "_model": state.run.get("model"),
        "unchecked_required_sources": _unchecked_sources(state),
        "tried_queries": _tried_queries(state),
        "pdf_progress": list(_pdf_progress(state).values()),
        "available_pages": [{"attempt_id": attempt_id, **{k: v for k, v in task.items() if k != "cursor"}}
                            for attempt_id, task in _page_options(state).items()],
        "remaining": remaining,
    }


def _structured_finish(state: ResearchState) -> bool:
    plan = state.plan or {}
    return bool(plan.get("deliverable") or plan.get("required_papers")
                or any(question.get("criteria") for question in plan.get("questions", [])))


def _impact_history(state: ResearchState) -> tuple[dict, set[str], int]:
    metrics, checked, used = {}, set(), 0
    for turn in state.rounds:
        if turn["action"]["type"] != "check_impact" or turn["result"] is None:
            continue
        result = turn["result"]
        metrics.update(result["metrics"])
        checked.update(result["checked_version_ids"])
        used += result["requests_used"]
    return metrics, checked, used


def _ranking_works(works: list[dict], screens: dict) -> list[dict]:
    return [{**work, "versions": [{**version, "screening_status": screens.get(version["id"], {}).get("status")}
                                  for version in work["versions"]]} for work in works]


def _ranking(state: ResearchState, works: list[dict], screens: dict) -> dict | None:
    if not (state.plan or {}).get("deliverable"):
        return None
    return research_ranking.ranked_deliverable(state.plan, _ranking_works(works, screens), _impact_history(state)[0])


def _impact_capacity(state: ResearchState, used: int) -> int:
    if (state.run["mode"] != "live" or "openalex" not in settings.run_sources(state.run)
            or "openalex" in _paused_sources(state)
            or any((turn.get("result") or {}).get("impact_blocked") for turn in state.rounds)):
        return 0
    return max(0, IMPACT_BUDGET - used)


def _check_impact_action(state: ResearchState, works: list[dict], screens: dict) -> dict | None:
    if not state.plan.get("deliverable"):
        return None
    metrics, checked, used = _impact_history(state)
    if not (limit := _impact_capacity(state, used)):
        return None
    targets = research_ranking.collect_ranking_targets(state.plan, _ranking_works(works, screens), metrics)
    targets = [item for item in targets if item["version_id"] not in checked]
    if targets:
        return {"type": "check_impact", "targets": targets, "request_limit": limit}
    return None


def _stop_code(state: ResearchState, unresolved: list, unchecked: list, ranking: dict | None,
               turn: dict) -> str:
    if not (unresolved or unchecked or ranking and len(ranking["items"]) < ranking["target_count"]):
        return "fulfilled"
    if turn.get("stop_code") == "budget_model":
        return "budget_model"
    if state.run.get("evidence_only"):
        return "evidence_paths_exhausted"
    if len(state.attempts) >= state.run["request_budget"] or (
        state.source_request_usage() and all(
            counts["used"] >= counts["budget"] for counts in state.source_request_usage().values()
        )
    ):
        return "budget_metadata"
    if not _available_sources(state):
        return "sources_blocked"
    if turn.get("search_saturated"):
        return "saturated"
    return "no_useful_path"


def _gate_finish(state: ResearchState, turn: dict, works: list[dict]) -> dict:
    if not _structured_finish(state):
        return turn
    action = turn["action"]
    screens = state.screenings() | {item["version_id"]: item for item in turn["screenings"]}
    ranking = _ranking(state, works, screens)
    unresolved = [row for row in turn["coverage"] if row["required"] and row["status"] != "supported"]
    short = ranking and len(ranking["items"]) < ranking["target_count"]
    eligible = ranking["eligible_count"] if ranking else sum(
        any(screens.get(version["id"], {}).get("status") == "included" for version in work["versions"])
        for work in works
    )
    headline = {"eligible": eligible,
                "coverage": {row["id"]: [row["status"], row["count"]] for row in turn["coverage"]}}
    previous = state.rounds[-1] if state.rounds else {}
    measured = (previous.get("action", {}).get("type") in {"search", "search_batch", "paginate"}
                and state.latest.get("status") in {"succeeded", "partial"})
    turn["search_progress"] = headline
    turn["search_progress_measured"] = measured
    recent = [past["search_progress"] for past in state.rounds if past.get("search_progress_measured")][-3:]
    if measured:
        recent = [*recent[-2:], headline]
    saturated = len(recent) == 3 and all(item == headline for item in recent)
    capacity = state.run["model_budget"] - state.runtime["model_used"]

    if action["type"] in {"search", "search_batch", "paginate"} | READ_ACTIONS and capacity < 3:
        turn.update(proposed_action=_describe_action(action), action={"type": "finish"}, stop_code="budget_model",
                    reason="保留现有筛选与证据，剩余模型额度不足以核验另一轮结果。")
        action = turn["action"]
    if action["type"] != "finish":
        return _balance_reading_action(state, turn, works, screens, unresolved)

    impact = _check_impact_action(state, works, screens)
    can_rank_more = short and ("openalex" in _available_sources(state)
                               or _impact_capacity(state, _impact_history(state)[2]) > 0)
    follow_up = action.get("follow_up") if unresolved or (can_rank_more and not impact) else None
    invalid_follow_up = ""
    if follow_up:
        try:
            blocked = {}
            next_action = _action_for(state, follow_up, {row["id"] for row in turn["coverage"]},
                                      screens, version_index(works), blocked,
                                      pdf_search_terms=turn.get("pdf_search_terms", {}))
            tasks = next_action.get("tasks", [next_action])
            needed = 0 if next_action["type"] in READ_ACTIONS else len(tasks)
            if blocked or len(state.attempts) + needed > state.run["request_budget"]:
                raise ValueError("建议的补查已执行过或可用额度不足")
            if not can_rank_more and not ({row["id"] for row in unresolved}
                                          & {qid for task in tasks for qid in task["question_ids"]}):
                raise ValueError("建议的补查没有对应尚待核实的必查问题")
            if capacity >= 3:
                turn.update(action=next_action, proposed_action={"type": "finish"})
                if next_action["type"] == "search_batch":
                    turn.update(baseline_metadata=list(metadata_observations(works)), baseline_works=len(works))
                return _balance_reading_action(state, turn, works, screens, unresolved)
        except ValueError as error:
            invalid_follow_up = str(error)
    if impact:
        return {**turn, "proposed_action": turn.get("proposed_action", {"type": "finish"}), "action": impact,
                "origin": "system", "reason": "按入选候选的 DOI 或 OpenAlex ID 核对引用计数。"}
    if unresolved or can_rank_more:
        can_search = not saturated and bool(_available_sources(state) and len(state.attempts) < state.run["request_budget"])
        reading = _reading_candidates(state, works, screens, unresolved, turn.get("pdf_search_terms", {}))
        if capacity >= 3 and reading and (not can_search or state.latest.get("finish_replan")):
            candidate = reading[0]
            next_action = _reading_candidate_action(candidate)
            return {**turn, "proposed_action": {"type": "finish"}, "action": next_action, "origin": "system",
                    "reason": f"必查问题仍缺可引用的原文，继续核读《{candidate['title']}》。"}
        if capacity >= 3 and (can_search or reading) and not state.latest.get("finish_replan"):
            gaps = "、".join(row["question"] for row in unresolved)
            summary = f"必查证据尚有缺口（{gaps}）。" if gaps else ""
            if short:
                summary += f"已核实的榜单仅 {len(ranking['items'])}/{ranking['target_count']}。"
            if invalid_follow_up:
                summary += f"{invalid_follow_up}。"
            return {**turn, "action": {"type": "replan"}, "proposed_action": {"type": "finish"},
                    "finish_replan": True, "replan_reason": summary + "请针对缺口执行下一步；若无法推进，说明具体原因。"}
    return {**turn, "action": {"type": "finish"}, "search_saturated": saturated}


def _call(store, state: ResearchState, phase: str, invoke, stopping: Event | None):
    feedback = ""
    for _ in range(2):
        if stopping is not None and stopping.is_set():
            store.finish(state.run["id"], "interrupted", "服务停止，已保存研究进度，可恢复")
            return None
        if not store.begin_research_call(state.run["id"], phase, state.run["model_budget"]):
            reason = "模型调用预算已用完，已保存证据与待查问题"
            if state.latest.get("replan_reason"):
                reason = f"{reason}。{state.latest['replan_reason']}"
            if state.plan and _structured_finish(state):
                works = state.papers()
                observations = observed_evidence(state, works)
                coverage = coverage_rows(state.plan, state.assessments(observations, version_index(works)),
                                         state.screenings(), works, observations)
                turn = {"action": {"type": "finish"}, "stop_code": "budget_model", "reason": reason,
                        "screenings": [], "assessments": [], "coverage": coverage,
                        "observation": {"summary": reason, "candidate_count": 0, "previous_round": None}}
                run_id = state.run["id"]
                if impact := _check_impact_action(state, works, state.screenings()):
                    impact_id = store.save_round(run_id, {**turn, "action": impact,
                                                "reason": "收尾前按论文标识符核查引用计数。"}, "ranking")
                    _fetch_impact(store, impact_id, impact)
                store.save_round(run_id, turn, "assessing")
                saved = ResearchState(*store.inspect_research(run_id))
                _execute(store, saved, saved.pending, None, stopping)
            else:
                store.finish(state.run["id"], "partial", reason)
            return None
        try:
            return invoke(feedback)
        except research_model.ModelError as error:
            feedback = str(error)
            if not error.retryable:
                break
        except ValueError as error:
            feedback = str(error)
    store.finish(state.run["id"], "interrupted", f"{feedback} 已保存进度，可继续研究。")
    return None


def _wait_for_source(state: ResearchState, provider: str, stopping: Event | None) -> bool:
    ready_at = 0
    for turn in state.rounds:
        result = turn["result"] or {}
        if turn["action"].get("provider") == provider:
            ready_at = max(ready_at, result.get("retry_not_before", 0))
        for child in result.get("source_results", []):
            if child["provider"] == provider:
                ready_at = max(ready_at, child.get("retry_not_before", 0))
    delay = ready_at - time()
    if stopping is not None:
        return not stopping.wait(max(0, delay))
    if delay > 0:
        sleep(delay)
    return True


def _failed_source(provider: str, attempt_id: int, error: sources.SourceError) -> dict:
    limited = error.rate_limited or (error.retry_after is not None and error.retry_after > 15)
    retry = error.retryable and provider != "cnki"
    status = "rate_limited" if limited else "retrying" if retry else "failed"
    summary = str(error)[:400]
    if limited:
        summary = f"{summary}，本次暂停该来源" if provider == "openalex" else "来源限流，本次暂停该来源"
    result = {"status": status, "summary": summary, "attempt_id": attempt_id}
    if status == "retrying" and error.retry_after:
        result["retry_not_before"] = time() + error.retry_after
    return result


def _load_source_page(action: dict, fetch, previous_records=(), pdfs=None) -> tuple[sources.Page, list[dict], list[dict]]:
    provider, first, last = action["provider"], action["start_year"], action["end_year"]
    try:
        page = fetch(provider, action["query"], first, last, action["cursor"])
        if (not isinstance(page.request_url, str) or not isinstance(page.raw, bytes)
                or page.next_cursor is not None and not isinstance(page.next_cursor, str)):
            raise TypeError("Invalid metadata page envelope")
        records = [{**record, "request_url": page.request_url} for record in page.records if record.get("title")
                   and (record.get("year") is None or _within_year(record["year"], first, last))]
        if any(not isinstance(record.get("abstract") or "", str) for record in records):
            raise TypeError("Invalid metadata abstract")
        works = assemble([*previous_records, *records], pdfs or {}, range(1, 10_000))
    except sources.SourceError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as error:
        logger.warning("Invalid metadata response from %s (%s)", provider, type(error).__name__)
        raise sources.SourceError(f"{provider} 题录响应无法处理，请换检索式或使用其他来源。") from error
    return page, records, works


def _fetch_metadata(store, state: ResearchState, turn: dict, fetch, stopping: Event | None) -> None:
    action = turn["action"]
    run_id = state.run["id"]
    if not _wait_for_source(state, action["provider"], stopping):
        return
    attempt_id = store.reserve(run_id, {**action, "reason": turn["reason"]}, state.run["request_budget"],
                               round_id=turn["id"], source_budget=state.run.get("request_budget_per_source"))
    if attempt_id is None:
        summary = "题录请求预算已用完"
        store.settle_round(turn["id"], {"status": "unavailable", "summary": summary})
        return
    try:
        page, records, new_works = _load_source_page(action, fetch, state.records, state.pdfs)
    except sources.SourceError as error:
        detail = str(error)[:400]
        if action["provider"] == "cnki" and error.interaction in settings.CNKI_INTERACTIONS:
            store.attempt_failed(attempt_id, detail, error.request_url, error.interaction, pause_run=True)
            return
        result = _failed_source(action["provider"], attempt_id, error)
        store.attempt_failed(attempt_id, detail, error.request_url, result["status"],
                             round_result=(turn["id"], result))
        return
    old_works = state.papers()
    old_observations = metadata_observations(old_works)
    new_observations = metadata_observations(new_works)
    ids = sorted({item["version_id"] for key, item in new_observations.items() if key not in old_observations})
    added = len(new_works) - len(old_works)
    summary = f"来源返回 {len(records)} 条候选题录，{len(ids)} 个版本新增题名或摘要待判断"
    result = {"status": "succeeded", "summary": summary, "candidates": ids, "attempt_id": attempt_id,
              "records": len(records), "new_works": added, "candidate_count": len(ids)}
    store.commit(attempt_id, page, records, added, round_result=(turn["id"], result))


def _screen_source(store, state: ResearchState, task: dict, candidates: list[dict], stopping: Event | None) -> dict | None:
    if not candidates:
        return {"status": "complete", "screenings": []}
    wanted = {item["version_id"] for item in candidates}
    context = {"request": state.run["request"], "plan": state.plan, "provider": task["provider"],
               "confirmed_clarifications": state.confirmed_clarifications(),
               "task": _describe_action(task), "candidates": candidates, "_model": state.run.get("model")}
    feedback = ""
    for _ in range(2):
        if stopping is not None and stopping.is_set():
            return None
        # Structured tasks leave room for both the global decision and its evidence verifier.
        reserve = 4 if _structured_finish(state) else 2
        if not store.begin_research_call(state.run["id"], "searching", state.run["model_budget"] - reserve,
                                         update_phase=False):
            return {"status": "skipped", "detail": "剩余模型调用供主 Agent 汇总，候选交由主 Agent 判断",
                    "screenings": []}
        try:
            verdict = research_model.screen_source({**context, "feedback": feedback})
            screenings = [item.model_dump(mode="json") for item in verdict.screenings]
            if len(screenings) != len(wanted) or {item["version_id"] for item in screenings} != wanted:
                raise ValueError("来源初筛需要且只能判断该来源的所有候选版本")
            return {"status": "complete", "screenings": screenings}
        except research_model.ModelError as error:
            feedback = str(error)
            if not error.retryable:
                break
        except ValueError as error:
            feedback = str(error)
    return {"status": "failed", "detail": f"{feedback} 候选交由主 Agent 判断。", "screenings": []}


def _source_worker(store, state: ResearchState, turn: dict, child: dict, attempt_id: int, fetch,
                   stopping: Event | None) -> None:
    task = child["task"]
    provider = task["provider"]
    slot = turn["id"], child["ordinal"]
    if child["metadata"] is None:
        if not _wait_for_source(state, provider, stopping):
            return
        try:
            page, records, works = _load_source_page(task, fetch)
        except sources.SourceError as error:
            detail = str(error)[:400]
            if provider == "cnki" and error.interaction in settings.CNKI_INTERACTIONS:
                store.attempt_failed(attempt_id, detail, error.request_url, error.interaction)
            else:
                result = _failed_source(provider, attempt_id, error)
                store.attempt_failed(attempt_id, detail, error.request_url, result["status"],
                                     source_result=(*slot, result))
            return
        titles = {version_id: version["title"] for version_id, (_, version) in version_index(works).items()}
        metadata = {"status": "succeeded", "summary": f"来源返回 {len(records)} 条候选题录",
                    "attempt_id": attempt_id, "records": len(records), "candidates": list(titles), "titles": titles}
        store.commit(attempt_id, page, records, 0, source_result=(*slot, metadata))
    else:
        works = assemble(store.source_records(attempt_id), {}, range(1, 10_000))
    candidates, _ = _candidate_details(works, metadata_observations(works), set(version_index(works)), {}, state.plan)
    assessment = _screen_source(store, state, task, candidates, stopping)
    if assessment is not None:
        store.save_source_assessment(*slot, assessment)


def _fetch_parallel(store, state: ResearchState, turn: dict, fetch, stopping: Event | None) -> None:
    run_id = state.run["id"]
    jobs = []
    # Stable attempt ordering makes merging independent of which provider finishes first.
    for child in turn["source_tasks"]:
        if stopping is not None and stopping.is_set():
            return
        metadata = child["metadata"]
        if child["assessment"] is not None or metadata and metadata["status"] != "succeeded":
            continue
        attempt_id = child["attempt_id"]
        if metadata is None:
            attempt_id = store.reserve_source(run_id, turn["id"], child["ordinal"], state.run["request_budget"],
                                              turn["reason"], source_budget=state.run.get("request_budget_per_source"))
            if attempt_id is None:
                store.save_source_metadata(turn["id"], child["ordinal"],
                                           {"status": "unavailable", "summary": "题录请求预算已用完"})
                continue
        jobs.append((child, attempt_id))
    if jobs:
        with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="literature-source") as workers:
            results = [workers.submit(_source_worker, store, state, turn, child, attempt_id, fetch, stopping)
                       for child, attempt_id in jobs]
            for result in results:
                result.result()
    if stopping is not None and stopping.is_set():
        return

    updated = ResearchState(*store.inspect_research(run_id))
    attempts = {attempt["id"]: attempt for attempt in updated.attempts}
    source_results = []
    for child in updated.pending["source_tasks"]:
        metadata = child["metadata"]
        if metadata is None:
            attempt = attempts[child["attempt_id"]]
            store.finish(run_id, "interrupted", attempt["detail"])
            return
        assessment = child["assessment"] or {}
        source_results.append({"provider": child["task"]["provider"], "query": child["task"]["query"],
                               **{key: value for key, value in metadata.items() if key not in {"candidates", "titles"}},
                               "screenings": assessment.get("screenings", []),
                               "screening_status": assessment.get("status"), "screening_detail": assessment.get("detail")})
    works = updated.papers()
    before = set(turn["baseline_metadata"])
    candidates = sorted({item["version_id"] for key, item in metadata_observations(works).items() if key not in before})
    count = sum(item.get("records", 0) for item in source_results)
    succeeded = sum(item["status"] == "succeeded" for item in source_results)
    summary = (f"{succeeded}/{len(source_results)} 个来源返回结果，共 {count} 条题录，"
               f"合并后 {len(candidates)} 个版本新增题名或摘要待复核")
    status = "succeeded" if succeeded == len(source_results) else "partial" if succeeded else "failed"
    store.settle_round(turn["id"], {"status": status, "summary": summary, "candidates": candidates,
                                   "records": count, "new_works": len(works) - turn["baseline_works"],
                                   "candidate_count": len(candidates), "source_results": source_results})


def _read_pdf_result(store, state: ResearchState, action: dict, version: dict, fixture,
                     *, read_start: bool = False) -> dict:
    version_id = action["version_id"]
    run_id = state.run["id"]
    terms = action.get("search_terms")
    result = research_pdf.inspect_pdf(store, run_id, version, mode=state.run["mode"], pages=action["pages"],
                                      email=store.settings(settings.defaults())[1]["contact_email"],
                                      fetcher=fixture.fetch_pdf if fixture else None, read_start=read_start or bool(terms),
                                      search_terms=terms)
    if (result.get("search_method") == "opening" and not read_start
            and _pdf_progress(state).get(version_id, {}).get("keyword_scans", 0)):
        result.update(search_method="no_match", status="unavailable", pages=[], detail="更换关键词后仍未命中相关片段")
    status = result["status"]
    pages = result.get("pages", [])
    readable = [page["page"] for page in pages if page.get("text")]
    search_method = result.get("search_method")
    if status == "indexed":
        summary = f"开放 PDF 可读，已生成 {len(pages)} 页索引"
    elif status == "read" and readable:
        page_list = "、".join(map(str, sorted(set(readable))))
        label = {"keyword": "关键词命中物理页 ", "opening": "关键词未命中，已读开头物理页 "}
        summary = label.get(search_method, "按页补读物理页 " if action["pages"] else "已读开头物理页 ") + page_list
    elif status == "read":
        result["status"] = "unavailable"
        summary = "所选物理页没有提取到正文"
    else:
        summary = result.get("detail") or "未能获取可读的开放 PDF"
    if result.get("scan_truncated"):
        summary += f"（扫描了 {result['scanned_pages']} 个物理页，部分内容超出扫描范围）"
    result["summary"] = summary
    observations = []
    for page in pages:
        if not (excerpt := normalized_excerpt(page.get("text", ""))):
            continue
        anchor = (version_id, result["sha256"], page["page"])
        if search_method == "keyword":
            anchor += ("keyword", page["start"], len(excerpt))
        observations.append({
            "id": identifier("obs", repr(anchor)), "version_id": version_id, "field": "pdf", "text": excerpt,
            "page": page["page"], "url": result["source_url"], "sha256": result["sha256"],
            "pdf_version": result["version"], "license": result["license"],
            "pdf_url": f"/api/runs/{run_id}/versions/{version_id}/pdf?view=1#page={page['page']}",
            **({"matched_terms": page["matched_terms"]} if search_method == "keyword" else {}),
        })
    result["observations"] = observations
    # The index keeps previews. For a full read, the observed text has a single authoritative copy.
    for page in pages:
        page.pop("text", None)
    return result


def _read_pdf(store, state: ResearchState, turn: dict, fixture) -> None:
    action = turn["action"]
    _, version = version_index(state.papers())[action["version_id"]]
    store.settle_round(turn["id"], _read_pdf_result(store, state, action, version, fixture))


def _early_pdf_worker(store, state: ResearchState, round_id: int, child: dict, version: dict | None, fixture,
                      stopping: Event | None) -> None:
    if stopping is not None and stopping.is_set():
        return
    try:
        result = (_read_pdf_result(store, state, child["task"], version, fixture, read_start=True)
                  if version else {"status": "unavailable", "summary": "无法匹配已安排的论文版本"})
    except Exception:
        logger.exception("Early PDF reading failed for %s", child["task"]["version_id"])
        result = {"status": "failed", "summary": "开放全文核读失败，可查阅来源入口或改读其他论文"}
    store.save_round_pdf(round_id, child["ordinal"], result)


def _read_publisher(store, state: ResearchState, turn: dict) -> None:
    version_id = turn["action"]["version_id"]
    _, version = version_index(state.papers())[version_id]
    result = research_pdf.inspect_publisher(version)
    passages = result.pop("passages", [])
    result["observations"] = [
        {"id": identifier("obs", repr((version_id, passage["url"], passage["section"], passage["text"]))),
         "version_id": version_id, "field": passage["field"], "section": passage["section"],
         "url": passage["url"], "text": normalized_excerpt(passage["text"])}
        for passage in passages if passage["text"].strip()
    ]
    result["summary"] = (f"已读取 {len(result['observations'])} 段可核对的出版方摘要或正文"
                         if result["observations"] else result.get("detail") or "出版方未返回可核对的正文或摘要")
    store.settle_round(turn["id"], result)


def _fetch_impact(store, round_id: int, action: dict) -> None:
    data = sources.fetch_openalex_citation_metrics(action["targets"], max_requests=action["request_limit"])
    failed = any(attempt["status"] == "failed" for attempt in data["attempts"])
    checked = data["attempted_version_ids"] if data["requests_used"] else [
        target["version_id"] for target in action["targets"]
    ]
    result = {
        "status": "unavailable" if failed and not data["metrics"] else "succeeded",
        "summary": (f"用 {data['requests_used']} 次请求核实了 {len(data['metrics'])} 篇论文的 OpenAlex 引用数。"
                    f"{data['detail']}"),
        "metrics": data["metrics"], "requests_used": data["requests_used"], "impact_blocked": failed,
        "checked_version_ids": checked,
        "metric_attempts": data["attempts"],
    }
    store.settle_round(round_id, result)


def _bibliographic_versions(state: ResearchState, works: list[dict], screens: dict, coverage: list[dict],
                            ranking: dict | None, *, include_candidates: bool = False) -> list[dict]:
    by_id = version_index(works)
    version_ids = [item["version_id"] for item in state.required_papers(works) if item.get("version_id")]
    version_ids.extend(item["version_id"] for row in coverage for item in row["evidence"])
    if ranking:
        version_ids.extend(item["version_id"] for item in ranking["items"])
    if ranking is None or include_candidates:
        for work in works:
            preferred = next((item for item in work["versions"]
                              if screens.get(item["id"], {}).get("status") == "included"), None)
            if preferred:
                version_ids.append(preferred["id"])
    return [by_id[key][1] for key in dict.fromkeys(version_ids) if key in by_id]


def _bibliographic_enabled(state: ResearchState) -> bool:
    return state.run["mode"] == "live" and bool(state.run.get("verify_bibliography"))


def _finish(store, state: ResearchState, turn: dict, stopping: Event | None) -> None:
    unresolved = [row for row in turn["coverage"] if row["required"] and row["status"] != "supported"]
    unchecked = _unchecked_sources(state)
    works = state.papers()
    screens = state.screenings()
    ranking = _ranking(state, works, screens)
    verification_summary = None
    if _bibliographic_enabled(state):
        versions = _bibliographic_versions(state, works, screens, turn["coverage"], ranking)
        verification_summary = bibliographic.verify_deliverables(
            store, state.run["id"], versions, stopping=stopping, retry_pending=True,
            cnki_lookup="cnki" in settings.run_sources(state.run),
        )
        if stopping is not None and stopping.is_set():
            store.finish(state.run["id"], "interrupted", "服务停止，已保存题录核验进度，可恢复")
            return
        state = ResearchState(*store.inspect_research(state.run["id"]))
        works = state.papers()
        if ranking is not None:
            by_id = version_index(works)
            for item in ranking["items"]:
                verified_version = by_id[item["version_id"]][1]
                for field in ("bibliographic_verification", "publication_dates"):
                    if field in verified_version:
                        item[field] = verified_version[field]
    required = [row for row in state.required_papers(works) if row["status"] != "located"]
    code = _stop_code(state, unresolved, unchecked, ranking, turn)
    if required and code == "fulfilled":
        code = "required_papers_unresolved"
    labels = {"fulfilled": "已完成计划要求", "budget_metadata": "题录请求额度已用完",
              "evidence_paths_exhausted": "已核读现阶段可用的原文，仍有证据缺口",
              "budget_model": "模型调用额度不足以完成下一轮核验", "sources_blocked": "可选来源受限",
              "saturated": "后续检索未新增符合范围的论文或提升证据覆盖",
              "required_papers_unresolved": "部分必纳文献尚待定位或核验",
              "no_useful_path": "本轮未识别出可推进的补查路径"}
    parts = [labels[code]]
    if ranking:
        parts.append(f"榜单已交付 {len(ranking['items'])}/{ranking['target_count']} 篇")
        if len(ranking["items"]) < ranking["target_count"] and "openalex" not in settings.run_sources(state.run):
            parts.append("本次未启用 OpenAlex，无法按标识符核查引用数")
        elif ranking["missing_metrics"] and ("openalex" in _paused_sources(state) or any(
                (item.get("result") or {}).get("impact_blocked") for item in state.rounds)):
            parts.append("OpenAlex 引用数据核查受限")
    if unchecked:
        parts.append(f"必检来源尚未查询：{', '.join(unchecked)}")
    if unresolved:
        parts.append(f"{len(unresolved)} 项必查问题仍有证据缺口")
    if required:
        parts.append(f"{len(required)} 篇必纳文献待核验或未找到")
    label = "，".join(parts)
    status = "completed" if code == "fulfilled" else "partial"
    receipt = {"status": "finished", "summary": label, "stop_code": code}
    if verification_summary:
        receipt["bibliographic_verification_summary"] = verification_summary
    if ranking:
        receipt["final_result"] = ranking
    store.settle_round(turn["id"], receipt, run_end=(status, f"{label}。{turn['reason']}"))


def _execute_primary(store, state: ResearchState, turn: dict, fixture, stopping: Event | None) -> None:
    action = turn["action"]["type"]
    if _bibliographic_enabled(state) and action in METADATA_ACTIONS | READ_ACTIONS | {"check_impact"} and state.records:
        works, screens = state.papers(), state.screenings()
        versions = _bibliographic_versions(state, works, screens, turn["coverage"], _ranking(state, works, screens),
                                          include_candidates=True)
        if versions:
            bibliographic.verify_deliverables(store, state.run["id"], versions, stopping=stopping,
                                             retry_pending=True, batch=True)
        if stopping is not None and stopping.is_set():
            return
    if action == "read_pdf":
        _read_pdf(store, state, turn, fixture)
    elif action == "read_publisher":
        _read_publisher(store, state, turn)
    elif action == "search_batch":
        _fetch_parallel(store, state, turn, fixture.fetch_page if fixture else sources.fetch_page, stopping)
    elif action in {"search", "paginate"}:
        fetch = fixture.fetch_page if fixture else sources.fetch_page
        if fixture is None and turn["action"].get("citation_direction"):
            def fetch(provider, query, first, last, cursor):
                return discovery.fetch_citation_page(query, first, last, cursor, enabled_sources=settings.run_sources(state.run))
        elif fixture is None and turn["action"].get("discovery_seed_doi"):
            def fetch(provider, query, first, last, cursor):
                return discovery.fetch_seed_page(query, enabled_sources=settings.run_sources(state.run))
        elif fixture is None and turn["action"].get("exact_doi"):
            def fetch(provider, query, first, last, cursor):
                return bibliographic.lookup_doi(turn["action"]["exact_doi"])
        _fetch_metadata(store, state, turn, fetch, stopping)
    elif action == "check_impact":
        _fetch_impact(store, turn["id"], turn["action"])
    elif action == "replan":
        reason = turn["replan_reason"]
        receipt = {"status": "unavailable", "summary": reason, "replan_reason": reason}
        receipt.update({key: turn[key] for key in ("proposed_action", "blocked_queries", "blocked_pdf", "coverage_replan", "finish_replan", "invalid_action")
                        if key in turn})
        store.settle_round(turn["id"], receipt)
    else:
        _finish(store, state, turn, stopping)


def _execute(store, state: ResearchState, turn: dict, fixture, stopping: Event | None) -> None:
    pending_reads = [child for child in turn.get("pdf_tasks", []) if child["result"] is None]
    if not pending_reads:
        if turn["result"] is None:
            _execute_primary(store, state, turn, fixture, stopping)
        return
    versions = version_index(state.papers())
    with ThreadPoolExecutor(max_workers=len(pending_reads), thread_name_prefix="literature-pdf") as workers:
        jobs = [workers.submit(_early_pdf_worker, store, state, turn["id"], child,
                               versions.get(child["task"]["version_id"], (None, None))[1], fixture, stopping)
                for child in pending_reads]
        if turn["result"] is None:
            _execute_primary(store, state, turn, fixture, stopping)
        for job in jobs:
            job.result()


def run_research(store, run_id: str, stopping: Event | None = None, *, decider=None) -> None:
    if not store.transition(run_id, "queued", "running"):
        return
    try:
        state = ResearchState(*store.inspect_research(run_id))
        fixture = None
        if state.run["mode"] == "demo":
            from . import research_demo

            fixture = research_demo
        model = fixture or research_model
        if state.plan is None:
            def compile_brief(feedback):
                request = state.run["request"]
                enabled = settings.run_sources(state.run)
                if fixture:
                    plan = fixture.compile_plan(request)
                else:
                    plan = research_model.compile_plan(request, feedback=feedback, enabled_sources=enabled,
                                                       model=state.run.get("model"))
                return identify_plan(plan, enabled)

            plan = _call(store, state, "understanding", compile_brief, stopping)
            if plan is None:
                return
            needs_review = state.run["interaction_mode"] == "plan" or bool(plan["clarifications"])
            if not store.save_research_plan(run_id, 0, plan, initial=True, needs_review=needs_review) or needs_review:
                return
        while True:
            if stopping is not None and stopping.is_set():
                store.finish(run_id, "interrupted", "服务停止，已保存研究进度，可恢复")
                return
            state = ResearchState(*store.inspect_research(run_id))
            if state.run["status"] != "running":
                return
            if state.pending:
                _execute(store, state, state.pending, fixture, stopping)
                continue
            works = state.papers()
            observations = observed_evidence(state, works)
            defaults = _source_screening_defaults(state, version_index(works))
            defaults.update(_pinned_screenings(state, works))
            scheduled = _planned_action(state, works)
            context = _context(state, works, observations, defaults, scheduled)

            def choose(feedback):
                context["feedback"] = feedback or context["latest"].get("replan_reason", "")
                if feedback and state.rounds:
                    context["_allow_partial_search_batch"] = True
                    context["_allow_empty_search_batch"] = _structured_finish(state)
                return _validate(state, (decider or model.decide)(context), works, observations, defaults,
                                 recover=bool(feedback and state.rounds and _structured_finish(state)),
                                 planned_action=scheduled)

            phase = "assessing" if state.rounds else "planning"
            turn = _call(store, state, phase, choose, stopping)
            if turn is None:
                return
            turn = verify_turn_coverage(store, state, turn, works, observations, stopping,
                                        verifier=fixture.verify_coverage if fixture else research_model.verify_coverage,
                                        defer_finish=_structured_finish(state))
            if _structured_finish(state):
                state.runtime["model_used"] = store.research_model_used(run_id)
                turn = _gate_finish(state, turn, works)
            if pdf_tasks := _early_pdf_tasks(state, turn, works):
                turn["pdf_tasks"] = pdf_tasks
            phase = {"read_pdf": "reading", "read_publisher": "reading", "finish": "assessing",
                     "replan": "assessing", "check_impact": "ranking"}.get(turn["action"]["type"], "searching")
            store.save_round(run_id, turn, phase)
    except Exception:
        logger.exception("Research run %s interrupted", run_id)
        store.finish(run_id, "interrupted", "研究处理中断，已保存观测和决策，可恢复")
