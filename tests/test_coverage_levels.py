import pytest

from harvester import research_model
from harvester.research_coverage import verify_turn_coverage
from harvester.research_model import CoverageVerification
from harvester.research_state import ResearchState, coverage_rows, version_index


QUESTION = {
    "id": "q1",
    "question": "What is known about the study dataset and measured outcomes?",
    "expected_evidence": "A named dataset and measured outcomes.",
    "criteria": ["A named dataset", "Measured outcomes"],
    "criterion_match": "all",
    "required": True,
}
QUOTE = "We evaluated the systems on HotpotQA."
GAP = "Measured outcomes were not reported."
OBSERVATIONS = {"obs1": {
    "id": "obs1", "version_id": "ver1", "field": "abstract", "text": QUOTE,
    "url": "https://example.org/paper",
}}
WORKS = [{"id": "work1", "versions": [{"id": "ver1", "title": "A study", "year": 2025}]}]
SCREEN = {"version_id": "ver1", "status": "included"}


class Budget:
    def __init__(self, remaining=1):
        self.remaining = remaining
        self.calls = 0

    def begin_research_call(self, *_):
        if not self.remaining:
            return False
        self.remaining -= 1
        self.calls += 1
        return True


def _state():
    return ResearchState({"id": "research", "request": QUESTION["question"], "model_budget": 1},
                         [], [], {}, {}, 1, {"questions": [QUESTION]}, [])


def _turn(status="partial", quote=QUOTE):
    return {
        "action": {"type": "search"},
        "assessments": [{"question_id": "q1", "status": status, "gap": GAP, "reason": "The dataset is named.",
                         "evidence": [{"observation_id": "obs1", "quote": quote}]}],
        "screenings": [SCREEN],
    }


@pytest.mark.parametrize(("defer_finish", "action"), [(False, "replan"), (True, "finish")])
def test_partial_satisfaction_is_verified_against_confirmed_criteria_and_current_sources(defer_finish, action):
    def verify(context):
        question, = context["questions"]
        assert question["criteria"] == QUESTION["criteria"]
        assert question["criterion_match"] == "all"
        assert question["proposed_gap"] == GAP
        ref, = question["references"]
        assert ref["quote"] == QUOTE and ref["work_id"] == "work1"
        return CoverageVerification(coverage=[{
            "question_id": "q1", "status": "partial", "reason": "The abstract confirms the dataset.",
            "gap": GAP, "reference_ids": [ref["id"]],
        }])

    state, budget = _state(), Budget()
    proposed = _turn(quote="We  evaluated the systems on HotpotQA.")
    proposed["action"] = {"type": "finish"}
    turn = verify_turn_coverage(budget, state, proposed, WORKS, OBSERVATIONS, None,
                                verifier=verify, defer_finish=defer_finish)
    row, = turn["coverage"]
    assert budget.calls == 1
    assert turn["action"]["type"] == action
    assert (row["status"], row["verification"], row["gap"]) == ("partial", "verified", GAP)
    assert row["count"] == 1 and row["evidence"][0]["quote"] == QUOTE

    assessment, = turn["assessments"]
    stale, = coverage_rows(state.plan, {"q1": assessment}, {"ver1": {"status": "excluded"}}, WORKS, OBSERVATIONS)
    assert (stale["status"], stale["verification"]) == ("insufficient", "invalidated")
    assert stale["count"] == 0


@pytest.mark.parametrize(("status", "quote", "remaining"), [
    ("partial", "The abstract states numerical results.", 1),
    ("partial", QUOTE, 0),
    ("insufficient", QUOTE, 1),
])
def test_assessments_without_verified_direct_support_stay_insufficient(status, quote, remaining):
    budget = Budget(remaining)

    def verify(_):
        pytest.fail("No qualifying verification should run")

    turn = verify_turn_coverage(budget, _state(), _turn(status, quote), WORKS, OBSERVATIONS, None, verifier=verify)
    row, = turn["coverage"]
    assert budget.calls == 0
    assert row["status"] == "insufficient"


def test_history_replays_grounded_partial_instead_of_an_empty_overwrite():
    state = _state()
    previous = _turn()
    previous["assessments"][0]["verification"] = "verified"
    downgrade = {"screenings": [], "assessments": [
        {"question_id": "q1", "status": "insufficient", "gap": GAP,
         "reason": "The latest search had no new evidence.", "evidence": []}]}
    state.rounds.extend([previous, downgrade])

    assert state.assessments(OBSERVATIONS, version_index(WORKS))["q1"] == previous["assessments"][0]
    assert downgrade["assessments"][0]["status"] == "insufficient"
    downgrade["screenings"] = [{**SCREEN, "status": "excluded"}]
    assert state.assessments(OBSERVATIONS, version_index(WORKS))["q1"] == downgrade["assessments"][0]


@pytest.mark.parametrize(("previous_status", "verdict_status", "final_status"), [
    ("supported", "partial", "supported"),
    ("supported", "conflict", "conflict"),
    ("partial", "supported", "supported"),
])
def test_cumulative_verification_preserves_progress_and_accepts_new_evidence(
    previous_status, verdict_status, final_status,
):
    state = _state()
    previous = _turn(previous_status)
    previous["assessments"][0].update(verification="verified", gap="" if previous_status == "supported" else GAP)
    state.rounds.append(previous)
    new_quote = "The systems reached 62% exact match on HotpotQA."
    observations = {**OBSERVATIONS, "obs2": {**OBSERVATIONS["obs1"], "id": "obs2", "text": new_quote}}
    proposed = _turn()
    proposed["assessments"][0]["evidence"] = [{"observation_id": "obs2", "quote": new_quote}]

    def verify(context):
        question, = context["questions"]
        assert question["previous_verified_status"] == previous_status
        refs = {ref["observation_id"]: ref["id"] for ref in question["references"]}
        assert question["previous_reference_ids"] == [refs["obs1"]]
        return CoverageVerification(coverage=[{
            "question_id": "q1", "status": verdict_status, "reason": "Checked old and new evidence.",
            "gap": "" if verdict_status == "supported" else GAP,
            "reference_ids": list(refs.values()) if verdict_status != "partial" else [refs["obs2"]],
        }])

    turn = verify_turn_coverage(Budget(), state, proposed, WORKS, observations, None, verifier=verify)
    row, = turn["coverage"]
    assert row["status"] == final_status
    expected_quotes = {QUOTE} if verdict_status == "partial" else {QUOTE, new_quote}
    assert {ref["quote"] for ref in row["evidence"]} == expected_quotes


def test_rechecks_surviving_evidence_when_a_cited_version_is_excluded():
    state = _state()
    previous = _turn("supported")
    second_quote = "The reported exact match was 62%."
    observations = {**OBSERVATIONS, "obs2": {**OBSERVATIONS["obs1"], "id": "obs2", "text": second_quote,
                                               "version_id": "ver2"}}
    works = [*WORKS, {"id": "work2", "versions": [{"id": "ver2", "title": "A second study", "year": 2025}]}]
    previous["screenings"] = [SCREEN, {"version_id": "ver2", "status": "included"}]
    previous["assessments"][0].update(verification="verified", gap="")
    previous["assessments"][0]["evidence"].append({"observation_id": "obs2", "quote": second_quote})
    state.rounds.append(previous)
    proposed = {"action": {"type": "search"}, "assessments": [],
                "screenings": [{"version_id": "ver2", "status": "excluded"}]}

    def verify(context):
        ref, = context["questions"][0]["references"]
        assert ref["quote"] == QUOTE
        return CoverageVerification(coverage=[{
            "question_id": "q1", "status": "partial", "reason": "The dataset is still evidenced.", "gap": GAP,
            "reference_ids": [ref["id"]],
        }])

    turn = verify_turn_coverage(Budget(), state, proposed, works, observations, None, verifier=verify)
    row, = turn["coverage"]
    assert row["status"] == "partial"
    assert [ref["quote"] for ref in row["evidence"]] == [QUOTE]


@pytest.mark.parametrize("retry_result", ["repaired", "unavailable", "preserve_prior"])
def test_verifier_keeps_valid_siblings_and_retries_only_missing_questions(monkeypatch, retry_result):
    state, budget = _state(), Budget(remaining=2)
    state.plan["questions"].append({**QUESTION, "id": "q2"})
    old_ref = {"observation_id": "obs1", "quote": QUOTE}
    if retry_result == "preserve_prior":
        previous = {"question_id": "q2", "status": "supported", "gap": "", "reason": "The old quote was checked.",
                    "evidence": [old_ref], "verification": "verified"}
        state.rounds.append({"assessments": [previous], "screenings": [SCREEN]})

    new_quote = "The systems were evaluated on a second dataset."
    observations = {**OBSERVATIONS, "obs2": {**OBSERVATIONS["obs1"], "id": "obs2", "text": new_quote}}
    turn = _turn()
    turn["assessments"].append({**turn["assessments"][0], "question_id": "q2",
                                "evidence": [{"observation_id": "obs2", "quote": new_quote}]})
    attempts = []

    def verify_response(prompt, context, schema, **_):
        qids = [item["question_id"] for item in context["questions"]]
        attempts.append((qids, context["feedback"]))
        assert qids == (["q1", "q2"] if len(attempts) == 1 else ["q2"])
        return schema.model_validate({"coverage": [
            {"question_id": qid, "status": "partial", "reason": "Evidence was checked.", "gap": GAP,
             "reference_ids": [question["references"][0]["id"] if qid == "q1" or (
                 len(attempts) == 2 and retry_result == "repaired") else "invalid-reference"]}
            for qid, question in zip(qids, context["questions"], strict=True)
        ]})

    monkeypatch.setattr(research_model, "_request_json", verify_response)
    result = verify_turn_coverage(budget, state, turn, WORKS, observations, None,
                                  verifier=research_model.verify_coverage)
    assert budget.calls == len(attempts) == 2 and attempts[1][1]
    q1, q2 = result["coverage"]
    assert (q1["status"], q1["verification"], q1["evidence"][0]["quote"]) == ("partial", "verified", QUOTE)
    if retry_result == "repaired":
        assert (q2["status"], q2["verification"], q2["evidence"][0]["quote"]) == ("partial", "verified", new_quote)
    elif retry_result == "preserve_prior":
        assert (q2["status"], q2["verification"], q2["evidence"][0]["quote"]) == ("supported", "verified", QUOTE)
    else:
        assert (q2["status"], q2["verification"]) == ("insufficient", "unavailable")
