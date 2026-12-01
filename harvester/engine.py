"""A bounded scheduler whose next query follows the observed yearly coverage."""

from __future__ import annotations

from collections import Counter, defaultdict
import logging
from math import ceil
import re
from threading import Event
from time import sleep
import unicodedata

from . import demo, socm, sources
from .catalog import assemble

REQUEST_BUDGET = 20
PROVIDERS = ("arxiv", "crossref")
QUERY_STOP_WORDS = {"a", "an", "and", "for", "in", "not", "of", "on", "or", "the", "to", "with"}
logger = logging.getLogger(__name__)


def run_years(run: dict) -> range:
    return range(run["start_year"], run["end_year"] + 1)


def coverage(run: dict, works: list[dict]) -> list[dict]:
    years = run_years(run)
    base, extra = divmod(run["target"], len(years))
    counts = Counter(work["year"] for work in works)
    return [
        {"year": year, "target": base + int(index < extra), "count": counts[year]}
        for index, year in enumerate(reversed(years))
    ]


def view(run: dict, attempts: list[dict], records: list[dict], pdfs: dict) -> dict:
    works = assemble(records, pdfs, run_years(run))
    yearly = coverage(run, works)
    candidate = None
    if (run.get("status") in {"queued", "running", "interrupted"}
            and len(attempts) < run["request_budget"]
            and not _reached_target(attempts, yearly)):
        candidate = next_task(run, attempts, yearly)
    return {
        **run,
        "coverage": yearly,
        "works": [{key: value for key, value in work.items() if key != "versions"} for work in works],
        "trace": attempts,
        "request_budget": run["request_budget"],
        "requests_used": len(attempts),
        "planning": run.get("planning"),
        "socm": socm.snapshot(run, works, attempts, len(records), yearly, PROVIDERS, candidate),
    }


def _reached_target(attempts: list[dict], yearly: list[dict]) -> bool:
    return (len({row["provider"] for row in attempts}) == len(PROVIDERS)
            and all(row["count"] >= row["target"] for row in yearly))


def task_key(task: dict) -> tuple:
    return task["provider"], task["query"], task["start_year"], task["end_year"], task["cursor"]


def _crossref_relevant(record: dict, query: str) -> bool:
    # Crossref ranks candidates by relevance but also returns loose token matches.
    # Treat Chinese characters as individual tokens so Chinese phrases can match compounds.
    query = re.sub(r"\b(?:ti|au|abs|co|jr|cat|rn|all):", "", query, flags=re.I)
    terms = set(re.findall(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+",
                           unicodedata.normalize("NFKC", query).casefold())) - QUERY_STOP_WORDS
    text = " ".join(record.get(field) or "" for field in ("title", "abstract"))
    found = set(re.findall(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+",
                           unicodedata.normalize("NFKC", text).casefold()))
    return len(terms & found) >= ceil(0.75 * len(terms))


def next_task(run: dict, attempts: list[dict], gaps: list[dict]) -> dict | None:
    history = defaultdict(list)
    paused_providers = {attempt["provider"] for attempt in attempts if attempt["status"] == "rate_limited"}
    for attempt in attempts:
        history[task_key(attempt)].append(attempt)

    def task(provider, query, first, last, reason, cursor=None):
        return dict(provider=provider, query=query, start_year=first, end_year=last,
                    reason=reason, cursor=cursor)

    def available(candidate):
        prior = history[task_key(candidate)]
        return candidate["provider"] not in paused_providers and not any(
            row["status"] in {"succeeded", "failed", "running"} for row in prior
        )

    first, last = run["start_year"], run["end_year"]
    main = run["queries"][0]
    for provider in PROVIDERS:
        candidate = task(provider, main, first, last, "首轮 · 获取两个来源的候选论文")
        if available(candidate):
            return candidate

    deficits = sorted(
        (row for row in gaps if row["count"] < row["target"]),
        key=lambda row: (row["target"] - row["count"], row["year"]),
        reverse=True,
    )
    if not deficits:
        return None

    if run["strategy"] == "adaptive":
        ranges = [(row["year"], row["year"],
                   f"{row['year']} 年缺 {row['target'] - row['count']} 篇 · 定向补查")
                  for row in deficits]
    else:
        ranges = [(first, last, "固定顺序 · 在完整年份范围扩展检索")]

    for start, end, reason in ranges:
        for query in run["queries"]:
            for provider in PROVIDERS:
                candidate = task(provider, query, start, end, reason)
                if available(candidate):
                    return candidate
        for attempt in attempts:
            if attempt["status"] != "succeeded" or not attempt["next_cursor"]:
                continue
            if (attempt["start_year"], attempt["end_year"]) != (start, end):
                continue
            if attempt["next_cursor"] == attempt["cursor"]:
                continue
            candidate = task(attempt["provider"], attempt["query"], start, end,
                             reason + " · 翻页", attempt["next_cursor"])
            if available(candidate):
                return candidate
    return None


def run_search(store, run_id: str, stopping: Event | None = None) -> None:
    if not store.transition(run_id, "queued", "running"):
        return
    try:
        while True:
            if stopping is not None and stopping.is_set():
                store.finish(run_id, "interrupted", "服务停止，已保存检索进度，可恢复")
                return
            run, attempts, records, pdfs = store.inspect(run_id)
            works = assemble(records, pdfs, run_years(run))
            gaps = coverage(run, works)
            if _reached_target(attempts, gaps):
                store.finish(run_id, "completed", "达到各年份采集目标")
                return
            if len(attempts) >= run["request_budget"]:
                store.finish(run_id, "partial", "题录请求预算已用完")
                return
            task = next_task(run, attempts, gaps)
            if task is None:
                status = "partial" if any(row["status"] == "succeeded" for row in attempts) else "failed"
                store.finish(run_id, status, "可用检索候选已用完")
                return
            attempt_id = store.reserve(run_id, task, run["request_budget"])
            if attempt_id is None:
                store.finish(run_id, "partial", "题录请求预算已用完")
                return
            fetch = demo.fetch_page if run["mode"] == "demo" else sources.fetch_page
            try:
                page = fetch(task["provider"], task["query"], task["start_year"],
                             task["end_year"], task["cursor"])
            except sources.SourceError as exc:
                prior_failures = sum(row["status"] == "retrying" and task_key(row) == task_key(task)
                                     for row in attempts)
                delay = exc.retry_after if exc.retry_after is not None else 1
                retry = exc.retryable and prior_failures == 0 and delay <= 15
                if exc.retryable and delay > 15:
                    status, detail = "rate_limited", f"{exc} · 来源要求等待 {ceil(delay)} 秒，本次暂停该来源"
                else:
                    status, detail = ("retrying" if retry else "failed"), str(exc)
                store.attempt_failed(attempt_id, detail, exc.request_url, status)
                if retry and len(attempts) + 1 < run["request_budget"]:
                    if stopping is None:
                        sleep(max(0, delay))
                    else:
                        stopping.wait(max(0, delay))
                continue
            page_records = [
                {**record, "request_url": page.request_url}
                for record in page.records
                if (record.get("title") and record.get("year") in run_years(run)
                    and task["start_year"] <= record["year"] <= task["end_year"])
            ]
            detail = ""
            if run["mode"] == "live" and task["provider"] == "crossref":
                qualified = [record for record in page_records if _crossref_relevant(record, task["query"])]
                filtered = len(page_records) - len(qualified)
                if filtered:
                    detail = f"{filtered} 条题录的标题及摘要与检索词匹配不足"
                page_records = qualified
            updated = assemble(records + page_records, pdfs, run_years(run))
            added = len(updated) - len(works)
            store.commit(attempt_id, page, page_records, added, detail, coverage_after=coverage(run, updated))
    except Exception:
        logger.exception("Search run %s interrupted", run_id)
        store.finish(run_id, "interrupted", "内部处理异常，已保存检索进度，可恢复")
