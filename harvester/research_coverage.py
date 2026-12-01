"""Verify that cited excerpts satisfy the confirmed question's evidence criteria."""

from .catalog import identifier
from .research_model import ModelError, bound_coverage_verdicts
from .research_state import (CITABLE_COVERAGE, coverage_rows, grounded_reference, normalized_excerpt,
                             retain_verified_coverage, verified_coverage_is_grounded, version_index)

MAX_SAVED_REFERENCES = 8
MAX_REVIEW_REFERENCES = 2 * MAX_SAVED_REFERENCES


def _grounded_references(refs, observations, screenings, versions):
    grounded = []
    for ref in refs:
        if match := grounded_reference(ref, observations, screenings, versions):
            datum, quote = match
            grounded.append({"observation_id": datum["id"], "quote": quote})
    return grounded


def _merge_references(first, second, limit):
    unique = {}
    for ref in [*first, *second]:
        unique.setdefault((ref["observation_id"], normalized_excerpt(ref["quote"])), ref)
    return list(unique.values())[:limit]


def ground_proposed_coverage(proposals, questions, prior, observations, screenings, versions):
    updates, issues = [], []
    ids = [item["question_id"] for item in proposals]
    if len(set(ids)) != len(ids) or not set(ids) <= questions.keys():
        raise ValueError("覆盖更新只能引用本次计划中的子问题，每项更新至多一次")

    for proposal in proposals:
        qid = proposal["question_id"]
        evidence = _grounded_references(proposal["evidence"], observations, screenings, versions)
        dropped = len(proposal["evidence"]) - len(evidence)
        update = {**proposal, "evidence": evidence}
        issue = {"question_id": qid, "dropped": dropped}
        gap = questions[qid]["expected_evidence"]
        previous = prior.get(qid, {})
        has_prior_support = verified_coverage_is_grounded(previous, observations, screenings, versions)
        if has_prior_support and (not evidence or update["status"] not in CITABLE_COVERAGE):
            issues.append({**issue, "outcome": "kept_previous"})
            continue
        if not evidence and (dropped or update["status"] in CITABLE_COVERAGE):
            update.update(status="insufficient", gap=gap,
                          reason="本轮未取得可逐字核实且符合纳入范围的引文。")
            issues.append({**issue, "outcome": "downgraded"})
        elif update["status"] == "conflict" and len({ref["observation_id"] for ref in evidence}) < 2:
            update.update(status="partial", gap=update["gap"] or gap)
            issues.append({**issue, "outcome": "recheck_remaining"})
        elif dropped:
            issues.append({**issue, "outcome": "recheck_remaining"})
        if previous.get("verification") == "verified" and update["status"] in CITABLE_COVERAGE:
            surviving = _grounded_references(previous["evidence"], observations, screenings, versions)
            update["evidence"] = _merge_references(evidence, surviving, MAX_REVIEW_REFERENCES)
        if update["status"] == "partial" and not update["gap"]:
            update["gap"] = gap
        updates.append(update)
    return updates, issues


def _claim_key(assessment: dict) -> str:
    refs = sorted({(ref["observation_id"], normalized_excerpt(ref["quote"])) for ref in assessment["evidence"]})
    return identifier("claim", repr((assessment["status"], bool(assessment["gap"].strip()), refs)))


def _opinion(store, state, questions, stopping, verifier):
    base_context = {"request": state.run["request"], "plan": state.plan,
                    "confirmed_clarifications": state.confirmed_clarifications(), "_model": state.run.get("model")}
    verdicts = {}
    feedback = ""
    for _ in range(2):
        if stopping is not None and stopping.is_set():
            break
        if not store.begin_research_call(state.run["id"], "assessing", state.run["model_budget"]):
            break
        try:
            response = verifier({**base_context, "questions": questions, "feedback": feedback})
        except ModelError as error:
            if not error.retryable:
                break
            feedback = str(error)
            continue
        verdicts.update(bound_coverage_verdicts(response.coverage, questions))
        questions = [question for question in questions if question["question_id"] not in verdicts]
        if not questions:
            break
        feedback = "请仅核验本次列出的子问题，每项返回一条判断，并使用该问题提供的原文片段编号。"
    return verdicts


def verify_turn_coverage(store, state, turn, works, observations, stopping, *, verifier, defer_finish=False):
    versions = version_index(works)
    prior = state.assessments(observations, versions)
    updates = {item["question_id"]: item for item in turn["assessments"]}
    screenings = state.screenings() | {item["version_id"]: item for item in turn["screenings"]}
    prepared = {}
    questions = []
    rejected_required = []

    for question in state.plan["questions"]:
        qid = question["id"]
        previous = prior.get(qid, {})
        item = updates.get(qid, previous)
        if not item:
            continue
        previous_verified = previous.get("verification") == "verified"
        prior_grounded = verified_coverage_is_grounded(previous, observations, screenings, versions)
        if prior_grounded and (not item.get("evidence") or item["status"] not in CITABLE_COVERAGE):
            updates.pop(qid, None)
            continue
        if qid not in updates and prior_grounded:
            continue
        surviving = (_grounded_references(previous["evidence"], observations, screenings, versions)
                     if previous_verified else [])
        if item["status"] not in CITABLE_COVERAGE:
            if not surviving:
                continue
            item = previous
        effective_refs = _merge_references(_grounded_references(item["evidence"], observations, screenings, versions),
                                           surviving, MAX_REVIEW_REFERENCES)
        claim = _claim_key({**item, "evidence": effective_refs})
        if (previous.get("verification") in {"verified", "insufficient"}
                and (prior_grounded or previous.get("verification") == "insufficient")
                and (previous.get("reviewed_claim") == claim or _claim_key(previous) == claim)):
            updates[qid] = previous
            continue

        supplied = {}
        references = []
        for ref in effective_refs:
            datum = observations[ref["observation_id"]]
            work, version = versions[datum["version_id"]]
            ref_id = f"ref{len(references) + 1}"
            supplied[ref_id] = ref
            references.append({"id": ref_id, **supplied[ref_id], "field": datum["field"], "page": datum.get("page"),
                               "section": datum.get("section"), "work_id": work["id"], "version_id": datum["version_id"],
                               "title": version["title"], "year": version.get("year"),
                               "publication_date": version.get("date"), "publication_type": version.get("publication_type")})
        gap = item["gap"].strip()
        if (not supplied or (item["status"] == "supported" and gap)
                or (item["status"] == "partial" and not gap)):
            if prior_grounded:
                updates.pop(qid, None)
                continue
            updates[qid] = {**item, "status": "insufficient", "evidence": list(supplied.values()),
                            "reason": "引文尚未满足计划中的证据要求。", "gap": gap or question["expected_evidence"],
                            "reviewed_claim": claim, "verification": "insufficient"}
            if question["required"]:
                rejected_required.append(qid)
            continue

        prepared[qid] = (question, item, claim, supplied)
        questions.append({"question_id": qid, "question": question["question"],
                          "expected_evidence": question["expected_evidence"],
                          "criteria": question.get("criteria", []), "criterion_match": question.get("criterion_match", "all"),
                          **({"previous_verified_status": previous["status"], "previous_gap": previous["gap"],
                              "previous_reference_ids": [ref_id for ref_id, ref in supplied.items() if ref in surviving]}
                             if surviving else {}),
                          "proposed_status": item["status"], "proposed_gap": gap, "references": references})

    verdicts = _opinion(store, state, questions, stopping, verifier) if questions else {}
    for qid, (question, item, claim, supplied) in prepared.items():
        verdict = verdicts.get(qid)
        previous = prior.get(qid, {})
        if verdict is None:
            result = {"status": "insufficient", "reason": "本轮未完成证据核验，已保留相关引文。",
                      "gap": item["gap"] or question["expected_evidence"], "evidence": list(supplied.values())}
            verification = "unavailable"
        else:
            result = {"status": verdict.status, "reason": verdict.reason, "gap": verdict.gap,
                      "evidence": [supplied[ref_id] for ref_id in verdict.reference_ids]}
            verification = "verified" if verdict.status in CITABLE_COVERAGE else "insufficient"
        update = {"question_id": qid, **result, "reviewed_claim": claim, "verification": verification}
        if retain_verified_coverage(previous, update, observations, screenings, versions):
            updates.pop(qid, None)
            continue
        if (result["status"] in {"partial", "supported"} and result["status"] == previous.get("status")
                and verified_coverage_is_grounded(previous, observations, screenings, versions)):
            update["evidence"] = _merge_references(previous["evidence"], result["evidence"], MAX_SAVED_REFERENCES)
        updates[qid] = update
        if question["required"] and result["status"] != "supported":
            rejected_required.append(qid)

    turn["assessments"] = list(updates.values())
    turn["coverage"] = coverage_rows(state.plan, prior | updates, screenings, works, observations)
    if rejected_required and turn["action"]["type"] == "finish" and not defer_finish:
        # Give the controller a chance to search the confirmed gaps, then accept an honest partial finish.
        if state.latest.get("coverage_replan"):
            turn["reason"] = "证据复核后仍有必查问题缺少直接支持，保留现有结果和缺口。"
        else:
            turn["proposed_action"] = turn["action"]
            turn["action"] = {"type": "replan"}
            turn["coverage_replan"] = True
            turn["replan_reason"] = "证据复核发现必查问题仍有缺口，请根据复核结果调整检索或收尾。"
    return turn
