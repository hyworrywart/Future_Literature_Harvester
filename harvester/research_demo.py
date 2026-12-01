"""Deterministic research-loop inputs. Every record and metric here is synthetic."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from .demo import _CC0_URL, _preprint, _publication
from .pdfs import PdfResult
from .research_model import (
    CoverageUpdate,
    CoverageVerification,
    Decision,
    FinishAction,
    QuotedEvidence,
    ReadPDFAction,
    ResearchPlan,
    ResearchQuestion,
    Screening,
    SearchAction,
)
from .sources import Page, SourceError, normalize_doi

DEMO_REQUEST = (
    "请调研 2023 至 2025 年检索增强生成中的文档切分。"
    "说明语义切分的方法，并找出与固定长度切分直接比较的检索效果和具体数值。"
)
METHOD_QUERY = "retrieval augmented generation document chunking methods"
METHOD_FOLLOWUP_QUERY = "embedding based semantic boundary detection for RAG"
EVALUATION_QUERY = "rag semantic fixed length chunking recall benchmark"
EVALUATION_VARIANT = "semantic segmentation retrieval comparative evaluation"
REQUEST_BUDGET = 2
DEMO_MODEL_BUDGET = 8
DEMO_PDF_BUDGET = 1
_DOI = "10.5555/demo-iterative-semantic-chunking"
_TITLE = "Semantic Chunking for Retrieval-Augmented Generation [Synthetic]"
_AUTHORS = ("Jun Demo", "Lea Example")
_PDF_URL = "https://crossref.example.invalid/papers/iterative-semantic-chunking.pdf"
_METHOD = "We split documents at embedding-based semantic boundaries before indexing."
_EVALUATION = "A controlled retrieval benchmark compares semantic and fixed-length chunking."
_METRIC = "Recall@10 was 0.72 for semantic chunking and 0.61 for fixed-length chunking."
_GAP = "需要同一检索基准上语义切分与固定长度切分的直接比较数值。"


def compile_plan(request: str) -> ResearchPlan:
    """Provide a typed deterministic plan for the fixed demonstration request."""
    return ResearchPlan(
        goal="梳理检索增强生成中的语义切分方法及其检索效果",
        scope="2023 至 2025 年的文档检索与 RAG，关注语义切分和固定长度切分。",
        inclusion=["题录或正文直接描述语义切分，或对比两种切分策略的检索效果。"],
        exclusion=["只讨论查询改写或生成质量的工作。"],
        assumptions=["离线演示使用合成题录和论文，数值仅用于展示证据流程。"],
        start_year=2023,
        end_year=2025,
        questions=[
            ResearchQuestion(id="q1", question="如何确定语义切分边界？",
                             expected_evidence="论文摘要或正文对切分规则的直接描述。"),
            ResearchQuestion(id="q2", question="语义切分和固定长度切分的检索效果如何比较？",
                             expected_evidence=_GAP, priority="high"),
        ],
    )


def _evaluation_record() -> dict:
    record = _publication(
        _DOI, _TITLE, _AUTHORS, 2025, date="2025-06-20",
        abstract=f"{_EVALUATION} Numeric results are on physical PDF page 2. Synthetic fixture.",
        venue="Synthetic Retrieval Demo Proceedings",
    )
    record["pdf_url"] = _PDF_URL
    return record


def fetch_page(
    provider: str, query: str, start_year: int | None, end_year: int | None, cursor: str | None = None,
) -> Page:
    """Return the same synthetic page for a given source, query, and date filter."""
    request_url = f"fixture://research/{provider}/search?" + urlencode({
        "query": query, "from": start_year or "", "to": end_year or "", "cursor": cursor or "",
    })
    if provider not in {"arxiv", "crossref"}:
        raise SourceError("此离线演示没有该来源", request_url=request_url)

    query = " ".join(query.casefold().split())
    records = []
    if cursor in (None, "", "0"):
        if provider == "arxiv" and query == METHOD_QUERY:
            records = [_preprint(
                "2502.99001", _TITLE, _AUTHORS, f"{_METHOD} Synthetic method-only abstract.",
                version="v2", related_doi=_DOI,
            )]
        elif provider == "crossref" and query in {EVALUATION_QUERY, EVALUATION_VARIANT}:
            records = [_evaluation_record()]
        elif provider == "crossref" and query == METHOD_QUERY:
            records = [_publication(
                "10.5555/demo-iterative-paragraph-indexing",
                "Paragraph Indexing and Document Retrieval [Synthetic]", ("Mika Demo",), 2024,
                abstract="Synthetic overview of paragraph indexing without a comparative benchmark.",
            )]

    records = [
        item for item in records if (start_year or 1) <= item["year"] <= (end_year or 9999)
    ]
    raw = json.dumps({
        "mode": "synthetic_fixture", "provider": provider, "records": records, "next_cursor": None,
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return Page(records, None, request_url, raw)


def _synthetic_pdf() -> bytes:
    streams = (
        b"BT /F1 19 Tf 58 722 Td (Synthetic literature fixture) Tj "
        b"/F1 12 Tf 0 -27 Td (CC0 1.0. All findings and records are fictional.) Tj "
        b"0 -18 Td (Physical page 2 contains the retrieval comparison.) Tj ET\n",
        (f"BT /F1 19 Tf 58 722 Td (Synthetic benchmark results) Tj "
         f"/F1 11 Tf 0 -27 Td ({_METRIC}) Tj "
         f"0 -18 Td (Illustrative data for a local demonstration.) Tj ET\n").encode("ascii"),
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
    ]
    for content_id in (6, 7):
        objects.append(
            (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
             f"/Resources << /Font << /F1 5 0 R >> >> /Contents {content_id} 0 R >>").encode("ascii")
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for stream in streams:
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream")

    document = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(document))
        document += f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    xref_start = len(document)
    object_count = len(objects) + 1
    document += f"xref\n0 {object_count}\n0000000000 65535 f \n".encode("ascii")
    for offset in offsets:
        document += f"{offset:010d} 00000 n \n".encode("ascii")
    document += (
        f"trailer\n<< /Size {object_count} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF\n"
    ).encode("ascii")
    return bytes(document)


def fetch_pdf(record: dict, email: str = "") -> PdfResult:
    """Return the CC0 PDF for the exact synthetic formal version."""
    version = record.get("arxiv_version") or ""
    if (record.get("kind") == "published" and normalize_doi(record.get("doi")) == _DOI
            and record.get("pdf_url") == _PDF_URL):
        return PdfResult("downloaded", _PDF_URL, "publishedVersion", _CC0_URL, _synthetic_pdf(),
                         "离线合成研究全文 · CC0 1.0")
    return PdfResult("link_only", record.get("url", ""), version, "",
                     detail="该合成版本只提供题录链接。")


def _decide(context: dict, *, fixed: bool) -> Decision:
    plan = context["plan"]
    method_id, evaluation_id = (item["id"] for item in plan["questions"])
    candidates = context.get("candidates", [])
    latest = context.get("latest", {})
    observations = [
        (candidate["version_id"], item)
        for candidate in candidates for item in candidate["observations"]
    ]
    method = next((item for _, item in observations if _METHOD in item["text"]), None)
    evaluation = next(((version, item) for version, item in observations if _EVALUATION in item["text"]), None)
    abstract_metric = next((item for _, item in observations if _METRIC in item["text"]), None)
    metric = next((
        item for item in latest.get("observations", [])
        if item.get("field") == "pdf" and item.get("page") == 2 and _METRIC in item["text"]
    ), None)
    matched = {version for version, item in observations
               if any(excerpt in item["text"] for excerpt in (_METHOD, _EVALUATION, _METRIC))}
    screenings = [
        Screening(
            version_id=item["version_id"],
            status="included" if item["version_id"] in matched else "excluded",
            reason=("摘要直接描述切分方法或比较实验。" if item["version_id"] in matched
                    else "题录讨论索引，未涉及指定的切分方法或比较实验。"),
        ) for item in candidates
    ]
    current = {row["id"]: row["status"] for row in context.get("coverage", [])}
    coverage = []
    if method and current.get(method_id) != "supported":
        coverage.append(CoverageUpdate(
            question_id=method_id, status="supported", reason="预印本摘要说明了语义边界的确定方法。", gap="",
            evidence=[QuotedEvidence(observation_id=method["id"], quote=_METHOD)],
        ))
    if abstract_metric:
        coverage.append(CoverageUpdate(
            question_id=evaluation_id, status="supported", reason="摘要已给出同一指标的两个数值。", gap="",
            evidence=[QuotedEvidence(observation_id=abstract_metric["id"], quote=_METRIC)],
        ))
    if metric:
        coverage.append(CoverageUpdate(
            question_id=evaluation_id, status="supported", reason="正式版 PDF 第 2 页报告了同一指标的两个数值。",
            gap="", evidence=[QuotedEvidence(observation_id=metric["id"], quote=_METRIC)],
        ))
        reason = (
            "方法和比较数值均已有逐字出处，结束检索。" if method or current.get(method_id) == "supported"
            else "已核对比较数值，切分方法仍缺乏出处，保留该缺口。"
        )
        return Decision(reason=reason, screenings=screenings, coverage=coverage, action=FinishAction(type="finish"))
    if latest and not abstract_metric and current.get(evaluation_id) in {"unsearched", None}:
        coverage.append(CoverageUpdate(question_id=evaluation_id, status="insufficient", gap=_GAP,
                                       reason="当前响应没有两种切分策略的直接检索比较数值。"))

    recent_actions = [row.get("action") or {} for row in context.get("recent", [])]
    queried = {(action.get("provider"), action.get("query")) for action in recent_actions}
    remaining = context.get("remaining", {})
    if abstract_metric and not method and current.get(method_id) != "supported" and not fixed and remaining.get("metadata"):
        coverage.append(CoverageUpdate(
            question_id=method_id, status="insufficient", reason="摘要给出比较数值，未说明切分边界。",
            gap="缺少切分规则的直接描述。",
        ))
        reason = "摘要给出了比较数值，仍需核对切分边界的实现。补查嵌入和边界检测术语。"
        action = SearchAction(type="search", provider="arxiv", query=METHOD_FOLLOWUP_QUERY,
                              question_ids=[method_id])
    elif evaluation and not abstract_metric and remaining.get("pdfs", DEMO_PDF_BUDGET):
        reason = "正式版摘要指出结果位于 PDF 第 2 页，读取该页核对比较数值。"
        action = ReadPDFAction(type="read_pdf", version_id=evaluation[0], pages=[2], question_ids=[evaluation_id])
    elif not latest and remaining.get("metadata", REQUEST_BUDGET):
        reason = "从 arXiv 的广义方法检索开始，寻找切分边界的直接描述。"
        action = SearchAction(type="search", provider="arxiv", query=METHOD_QUERY, question_ids=[method_id],
                              start_year=plan["start_year"], end_year=plan["end_year"])
    elif remaining.get("metadata", REQUEST_BUDGET) and latest.get("attempt_id"):
        if fixed:
            query = METHOD_QUERY
            reason = "沿固定查询顺序切换到 Crossref，保留原来的方法检索词。"
        elif method:
            query = EVALUATION_QUERY
            reason = "预印本提供了切分方法，仍缺少比较数值。改用包含对照策略和指标的检索式查询 Crossref。"
        else:
            query = EVALUATION_VARIANT
            reason = "当前返回内容缺少直接比较证据，改用带评估约束的变体查询 Crossref。"
        if ("crossref", query) in queried:
            reason = "已执行当前检索式，仍缺少可核对的比较数值。"
            action = FinishAction(type="finish")
        else:
            action = SearchAction(type="search", provider="crossref", query=query, question_ids=[evaluation_id],
                                  start_year=plan["start_year"], end_year=plan["end_year"])
    else:
        reason = "已用完当前可执行的演示动作，保留尚无充分比较证据的问题。"
        action = FinishAction(type="finish")
    return Decision(reason=reason, screenings=screenings, coverage=coverage, action=action)


def decide(context: dict) -> Decision:
    """Use the same typed model contract as live runs with deterministic outputs."""
    return _decide(context, fixed=False)


def fixed_decide(context: dict) -> Decision:
    """Keep the initial query across sources while using identical evidence rules."""
    return _decide(context, fixed=True)


def verify_coverage(context: dict) -> CoverageVerification:
    results = []
    for question in context["questions"]:
        criterion = question["expected_evidence"]
        quote = _METRIC if criterion == _GAP else _METHOD
        refs = [ref["id"] for ref in question["references"] if ref["quote"] == quote]
        results.append({"question_id": question["question_id"], "status": "supported" if refs else "insufficient",
                        "reason": "按合成样例的证据要求核对引文。", "gap": "" if refs else criterion,
                        "reference_ids": refs})
    return CoverageVerification(coverage=results)


def compare() -> list[dict]:
    """Replay the same fixture and budgets through the normal research controller."""
    from .research import run_research
    from .research_state import ResearchState, public_view
    from .store import Store

    results = []
    with TemporaryDirectory() as directory:
        store = Store(Path(directory))
        for strategy, decider in (("fixed", fixed_decide), ("adaptive", decide)):
            run_id = store.create({
                "workflow": "research", "request": DEMO_REQUEST, "topic": DEMO_REQUEST,
                "interaction_mode": "normal", "mode": "demo", "model": "offline fixture",
                "request_budget": REQUEST_BUDGET, "model_budget": DEMO_MODEL_BUDGET,
                "pdf_budget": DEMO_PDF_BUDGET,
            })
            run_research(store, run_id, decider=decider)
            state = ResearchState(*store.inspect_research(run_id))
            result = public_view(state)
            result["strategy"] = strategy
            result["pdfs_read"] = sum(turn["action"]["type"] == "read_pdf" and turn["result"]["status"] == "read"
                                      for turn in state.rounds if turn["result"])
            results.append(result)
    return results
