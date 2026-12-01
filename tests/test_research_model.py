from datetime import date
import json as jsonlib

import httpx
import pytest
from pydantic import ValidationError

from harvester import research_model
from harvester.planner import ModelConfig


@pytest.fixture
def deepseek(monkeypatch):
    config = ModelConfig("deepseek", "test-model", "https://model.example/chat/completions", "test-key")
    monkeypatch.setattr(research_model, "_model_config", lambda: config)
    return config


def test_compile_natural_language_request_as_validated_plan(deepseek, monkeypatch):
    request = "请比较 2022–2024 年使用检索增强生成的语义切分实验。"
    brief = {
        "goal": "比较语义切分实验", "scope": "检索增强生成",
        "start_year": 2022, "end_year": 2024,
        "questions": [{"question": "语义切分的效果如何？", "expected_evidence": "报告的检索指标"}],
    }

    def post(url, *, json, timeout, headers):
        assert url == deepseek.url
        assert headers["Authorization"] == "Bearer test-key"
        assert timeout > 0
        assert json["thinking"] == {"type": "disabled"}
        assert json["response_format"] == {"type": "json_object"}
        content = jsonlib.loads(json["messages"][1]["content"])
        assert content == {"request": request, "today": date.today().isoformat()}
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": jsonlib.dumps(brief)}}],
        })

    monkeypatch.setattr(research_model.httpx, "post", post)
    plan = research_model.compile_plan(request)
    assert (plan.start_year, plan.end_year) == (2022, 2024)
    assert plan.inclusion == []
    assert plan.questions[0].required is True
    assert plan.questions[0].id is None


def test_ranked_plan_keeps_topic_questions_and_omits_delivery_bookkeeping(monkeypatch):
    topic = "哪些论文讨论未来人类认知和艺术文化的演变？"
    generated = research_model.ResearchPlan.model_validate({
        "goal": "交付影响力 Top 20", "scope": "未来心智与文化",
        "start_date": "2025-06-01", "end_date": "2025-12-31",
        "deliverable": {"kind": "ranked_papers", "target_count": 20},
        "questions": [
            {"question": topic, "expected_evidence": "摘要或正文直接涉及所问主题"},
            {"question": "如何按公开计量信号形成top20？", "expected_evidence": "影响力指标"},
            {"question": "按 OpenAlex 被引次数排序的前 20 篇是哪些？", "expected_evidence": "论文引文数"},
        ],
    })
    monkeypatch.setattr(research_model, "_request_json", lambda *args, **kwargs: generated)

    plan = research_model.compile_plan("2025 年 6 月以来最具影响力的未来心智论文 Top 20")

    assert [item.question for item in plan.questions] == [topic]
    assert plan.deliverable.target_count == 20
    assert (plan.start_year, plan.start_date) == (2025, "2025-06-01")


def test_ranked_plan_requests_revision_when_citation_counts_enter_evidence_criteria(monkeypatch):
    generated = research_model.ResearchPlan.model_validate({
        "goal": "按引用数交付两篇指定论文", "scope": "外部检索如何参与生成",
        "deliverable": {"target_count": 2},
        "questions": [{"question": "摘要如何说明外部检索参与生成？",
                       "expected_evidence": "摘要中有关检索的引文", "criteria": ["本次 OpenAlex 引用量"]}],
    })
    monkeypatch.setattr(research_model, "_request_json", lambda *args, **kwargs: generated)

    with pytest.raises(research_model.ModelError, match="从子问题和证据条件中移除") as caught:
        research_model.compile_plan("按 OpenAlex 引用量排列，并用摘要说明外部检索如何参与生成。")

    assert caught.value.retryable


@pytest.mark.parametrize("action", [
    {"type": "search", "provider": "arxiv", "query": "chunking", "question_ids": []},
    {"type": "search", "provider": "web", "query": "chunking", "question_ids": ["q1"]},
    {"type": "paginate", "attempt_id": "3", "question_ids": ["q1"]},
    {"type": "paginate", "attempt_id": 3, "cursor": "raw", "question_ids": ["q1"]},
    {"type": "read_pdf", "version_id": "v1", "pages": [1, 2, 3, 4, 5], "question_ids": ["q1"]},
    {"type": "read_pdf", "version_id": "v1", "url": "https://example.org", "question_ids": ["q1"]},
])
def test_model_decision_cannot_escape_action_contract(action):
    with pytest.raises(ValidationError):
        research_model.Decision.model_validate({"reason": "补查证据", "action": action})


@pytest.mark.parametrize("use_follow_up", [False, True])
def test_model_recovers_unambiguous_batch_child_tags(deepseek, monkeypatch, use_follow_up):
    batch = {"type": "search_batch", "tasks": [
        {"type": "cnki", "query": "东数西算 城市创新", "question_ids": ["q1"], "start_year": 2025},
        {"type": "search_batch", "provider": "openalex", "query": "city innovation", "question_ids": ["q1"]},
        {"attempt_id": 42, "question_ids": ["q2"]},
    ]}
    action = {"type": "finish", "follow_up": batch} if use_follow_up else batch
    response = {"reason": "补查不同来源的实证论文。", "action": action}
    monkeypatch.setattr(research_model.httpx, "post", lambda url, **_: httpx.Response(
        200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": jsonlib.dumps(response)}}],
        },
    ))

    selected = research_model.decide({}).action
    tasks = selected.follow_up.tasks if use_follow_up else selected.tasks
    assert [task.model_dump(exclude_none=True) for task in tasks] == [
        {"type": "search", "provider": "cnki", "query": "东数西算 城市创新", "question_ids": ["q1"], "start_year": 2025},
        {"type": "search", "provider": "openalex", "query": "city innovation", "question_ids": ["q1"]},
        {"type": "paginate", "attempt_id": 42, "question_ids": ["q2"]},
    ]


@pytest.mark.parametrize("task", [
    {"type": "cnki", "provider": "openalex", "query": "mixed providers", "question_ids": ["q1"]},
    {"type": "read_pdf", "provider": "crossref", "query": "not metadata", "question_ids": ["q1"]},
    {"type": "index query", "provider": "web", "query": "unknown provider", "question_ids": ["q1"]},
    {"type": "index query", "provider": "crossref", "query": "unbound", "question_ids": []},
    {"type": "next_page", "attempt_id": 6, "cursor": "raw", "question_ids": ["q1"]},
    {"type": "next_page", "attempt_id": "6", "question_ids": ["q1"]},
])
def test_batch_tag_recovery_cannot_bypass_task_fields(task):
    with pytest.raises(ValidationError):
        research_model.Decision.model_validate({"reason": "核对检索动作。", "action": {"type": "search_batch", "tasks": [
            task, {"type": "search", "provider": "arxiv", "query": "valid", "question_ids": ["q1"]},
        ]}})


def test_irrecoverable_batch_child_returns_precise_safe_retry_feedback(deepseek, monkeypatch):
    response = {"reason": "核对检索动作。", "action": {"type": "search_batch", "tasks": [
        {"type": "private-model-tag", "question_ids": ["q1"]},
        {"type": "search", "provider": "crossref", "query": "city innovation", "question_ids": ["q1"]},
    ]}}
    monkeypatch.setattr(research_model.httpx, "post", lambda url, **_: httpx.Response(
        200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": jsonlib.dumps(response)}}],
        },
    ))

    with pytest.raises(research_model.ModelError, match=r"action\.search_batch\.tasks\.0") as caught:
        research_model.decide({})
    feedback = str(caught.value)
    assert caught.value.retryable
    assert "type=search" in feedback and "type=paginate" in feedback
    assert "private-model-tag" not in feedback


@pytest.mark.parametrize("use_follow_up", [False, True])
@pytest.mark.parametrize("valid_count", [1, 2])
def test_salvages_only_valid_batch_children_after_retry(deepseek, monkeypatch, use_follow_up, valid_count):
    valid = [
        {"type": "search", "provider": "crossref", "query": "city innovation", "question_ids": ["q1"]},
        {"type": "next_page", "attempt_id": 3, "question_ids": ["q1"]},
    ][:valid_count]
    batch = {"type": "search_batch", "tasks": [
        {"type": "read_pdf", "version_id": "v1", "question_ids": ["q1"]},
        *valid,
        {"type": "paginate", "attempt_id": 8, "cursor": "raw", "question_ids": ["q1"]},
    ]}
    action = {"type": "finish", "follow_up": batch} if use_follow_up else batch
    response = {"reason": "继续查找城市创新证据。", "action": action}

    def post(url, **kwargs):
        context = jsonlib.loads(kwargs["json"]["messages"][1]["content"])
        assert context == {"feedback": "请修正批量检索格式。"}
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": jsonlib.dumps(response)}}],
        })

    monkeypatch.setattr(research_model.httpx, "post", post)
    decision = research_model.decide({"feedback": "请修正批量检索格式。", "_allow_partial_search_batch": True})
    selected = decision.action.follow_up if use_follow_up else decision.action
    assert decision.dropped_batch_tasks == (1, valid_count + 2)
    assert "dropped_batch_tasks" not in decision.model_dump()
    if valid_count == 1:
        assert selected.model_dump(exclude_none=True) == valid[0]
    else:
        assert [task.model_dump(exclude_none=True) for task in selected.tasks] == [
            valid[0], {**valid[1], "type": "paginate"},
        ]


@pytest.mark.parametrize("mutation", ["no_valid_child", "extra_batch_field", "invalid_screenings", "fake_diagnostic"])
def test_batch_salvage_keeps_whole_decision_contract(mutation):
    action = {"type": "search_batch", "tasks": [
        {"type": "unsupported", "question_ids": ["q1"]},
        {"type": "search", "provider": "crossref", "query": "city innovation", "question_ids": ["q1"]},
    ]}
    response = {"reason": "核对检索动作。", "action": action}
    if mutation == "no_valid_child":
        action["tasks"][1]["provider"] = "web"
    elif mutation == "extra_batch_field":
        action["cursor"] = "untrusted"
    elif mutation == "invalid_screenings":
        response["screenings"] = [{"version_id": "v1", "status": "pretended", "reason": "invalid"}]
    else:
        response["dropped_batch_tasks"] = [1]
    assert research_model._salvage_search_batch(jsonlib.dumps(response)) is None


@pytest.mark.parametrize("root_reason", [None, "共识尚待核验，保留已收集证据。"])
def test_finish_reason_can_be_recovered_from_action(deepseek, monkeypatch, root_reason):
    nested = "可用路径已用尽。"
    response = {"action": {"type": "finish", "reason": nested}}
    if root_reason is not None:
        response["reason"] = root_reason

    def post(url, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": jsonlib.dumps(response)}}],
        })

    monkeypatch.setattr(research_model.httpx, "post", post)
    decision = research_model.decide({})
    assert decision.reason == (root_reason or nested)
    assert decision.action.model_dump(exclude_none=True) == {"type": "finish"}


def test_decide_reads_observation_context_and_accepts_grounded_coverage(deepseek, monkeypatch):
    response = {
        "reason": "观察已给出同组对比指标。",
        "screenings": [{"version_id": "v1", "status": "included", "reason": "提供定量结果。"}],
        "coverage": [{"question_id": "q1", "status": "supported", "gap": "", "reason": "包含对比。",
                      "evidence": [{"observation_id": "obs1", "quote": "recall improved by 4%"}]}],
        "action": {"type": "finish"},
    }
    context = {"latest": {"kind": "pdf"}, "candidates": [{"version_id": "v1", "observations": [
        {"id": "obs1", "field": "page_2", "text": "Recall was tested and recall improved by 4%."},
    ]}], "remaining": {"model_turns": 3}}

    def post(url, **kwargs):
        assert jsonlib.loads(kwargs["json"]["messages"][1]["content"]) == context
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": jsonlib.dumps(response)}}],
        })

    monkeypatch.setattr(research_model.httpx, "post", post)
    decision = research_model.decide(context)
    assert decision.action.type == "finish"
    assert decision.coverage[0].evidence[0].observation_id == "obs1"


def test_verify_coverage_sends_plan_and_preserves_exact_references(deepseek, monkeypatch):
    context = {
        "request": "比较语义切分和固定长度切分在同一数据集上的表现。",
        "plan": {"scope": "语义切分对比实验"},
        "questions": [{
            "question_id": "q1", "question": "哪种切分的效果更好？",
            "expected_evidence": "同一数据集上的对照、指标和设置", "proposed_status": "supported",
            "references": [{"id": "r1", "observation_id": "obs1", "field": "abstract",
                            "quote": "Semantic chunking improved retrieval performance."}],
        }],
        "_model": "selected-model",
    }
    output = {"coverage": [{"question_id": "q1", "status": "insufficient", "reference_ids": ["r1"],
                            "gap": "缺少同一数据集上的基线指标和对照设置。", "reason": "仅报告方向性提升。"}]}

    def post(url, *, json, **kwargs):
        assert url == deepseek.url
        assert json["model"] == "selected-model"
        assert json["messages"][0]["content"] == research_model.COVERAGE_VERIFICATION_PROMPT
        assert jsonlib.loads(json["messages"][1]["content"]) == {
            key: value for key, value in context.items() if key != "_model"
        }
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"finish_reason": "stop", "message": {"content": jsonlib.dumps(output)}}],
        })

    monkeypatch.setattr(research_model.httpx, "post", post)
    verdict = research_model.verify_coverage(context).coverage[0]
    assert verdict.status == "insufficient"
    assert verdict.reference_ids == ["r1"]


@pytest.mark.parametrize("first, second, accepted", [
    ({"question_id": "q3"}, {}, ["q2"]),
    ({}, {"question_id": "q1"}, []),
    ({"reference_ids": ["r2"]}, {}, ["q2"]),
    ({"reference_ids": ["r1", "r1b"], "status": "conflict", "gap": "需要核对冲突"}, {}, ["q2"]),
    ({"status": "unsupported"}, {}, ["q2"]),
])
def test_verify_coverage_isolates_malformed_questions_and_unbound_references(monkeypatch, first, second, accepted):
    context = {
        "questions": [
            {"question_id": "q1", "references": [
                {"id": "r1", "observation_id": "obs1"}, {"id": "r1b", "observation_id": "obs1"},
            ]},
            {"question_id": "q2", "references": [{"id": "r2", "observation_id": "obs2"}]},
        ],
    }
    response = research_model.CoverageVerification.model_validate({"coverage": [
        {"question_id": "q1", "status": "supported", "reason": "符合要求", "gap": "", "reference_ids": ["r1"], **first},
        {"question_id": "q2", "status": "supported", "reason": "符合要求", "gap": "", "reference_ids": ["r2"], **second},
    ]})
    monkeypatch.setattr(research_model, "_request_json", lambda *args, **kwargs: response)

    if accepted:
        result = research_model.verify_coverage(context)
        assert [outcome.question_id for outcome in result.coverage] == accepted
    else:
        with pytest.raises(research_model.ModelError) as caught:
            research_model.verify_coverage(context)
        assert caught.value.retryable


@pytest.mark.parametrize("changes", [
    {"reference_ids": []},
    {"reference_ids": ["r1", "r1"]},
    {"gap": "待核对基线"},
    {"status": "insufficient"},
    {"status": "conflict", "gap": "待核对基线"},
])
def test_coverage_verdict_requires_consistent_status_references_and_gap(changes):
    with pytest.raises(ValidationError):
        research_model.CoverageVerdict.model_validate({
            "question_id": "q1", "status": "supported", "reason": "直接证据清楚", "gap": "",
            "reference_ids": ["r1"], **changes,
        })


def test_research_does_not_substitute_unconfigured_or_generic_model(monkeypatch):
    generic = ModelConfig("model", "test-model", "https://model.example/chat/completions", "test-key")
    monkeypatch.setattr(research_model, "_model_config", lambda: generic)
    monkeypatch.setattr(research_model.httpx, "post", lambda *args, **kwargs: pytest.fail("must not call generic model"))
    with pytest.raises(research_model.ModelError) as caught:
        research_model.compile_plan("看看语义切分")
    assert caught.value.code == "unconfigured"


@pytest.mark.parametrize(("status", "data", "code"), [
    (429, {"error": "private upstream body"}, "service_error"),
    (200, {"choices": [{"finish_reason": "stop", "message": {"content": "  "}}]}, "invalid_response"),
])
def test_failure_reports_safe_retryable_error(deepseek, monkeypatch, status, data, code):
    monkeypatch.setattr(research_model.httpx, "post", lambda url, **kwargs: httpx.Response(
        status, request=httpx.Request("POST", url), json=data,
    ))
    with pytest.raises(research_model.ModelError) as caught:
        research_model.decide({})
    assert caught.value.code == code
    assert caught.value.retryable
    assert "private" not in str(caught.value)
