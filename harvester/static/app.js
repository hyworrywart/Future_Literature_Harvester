import {
  button, createResearchTrail, createSourceWorkers, element, externalLink, researchDistribution,
  researchPlanView, researchQuestionCards, renderResearchEditor, rankingLabel, sourceLabel as traceSource,
} from "./research.js";
import { createLibraryState, libraryDownloadLink, libraryView } from "./library.js";

const byId = (id) => document.getElementById(id);
const form = byId("run-form");
const sourcePicker = byId("composer-source-picker");
const sourcePickerButton = byId("composer-sources");
const sourcePickerPanel = byId("composer-source-panel");
const dialog = byId("paper-dialog");
const sourceWorkerDialog = byId("source-worker-dialog");
const sessionList = byId("history-list");
const inspectorDesktop = matchMedia("(min-width: 981px)");
const historyDesktop = matchMedia("(min-width: 721px)");
const paperContent = byId("paper-content");
const activeStatuses = new Set(["queued", "running"]);
const expandedDuplicateGroups = new Set();
const SNAPSHOT_TIMEOUT_MS = 10_000;
const runLabels = {
  awaiting_plan: "等待确认计划",
  loading: "读取任务",
  queued: "等待采集",
  running: "正在采集",
  completed: "采集完成",
  partial: "已保存部分结果",
  interrupted: "采集已中断",
  failed: "采集失败",
};

const traceLabels = {
  queued: "排队",
  running: "请求中",
  succeeded: "成功",
  retrying: "等待重试",
  rate_limited: "来源暂停",
  failed: "失败",
  interrupted: "中断",
};

const fieldLabels = {
  title: "标题",
  authors: "作者",
  year: "年份",
  date: "日期",
  publication_dates: "发表日期明细",
  abstract: "摘要",
  doi: "DOI",
  arxiv_id: "arXiv ID",
  arxiv_version: "arXiv 版本",
  related_dois: "关联 DOI",
  venue: "发表位置",
  kind: "类型",
  publication_type: "出版类型",
  pdf_url: "PDF 链接",
  europepmc_pdf_candidates: "Europe PMC 全文候选",
  url: "原始链接",
};

const pdfLabels = {
  downloaded: "PDF 已保存",
  failed: "PDF 下载失败",
  link_only: "可查看来源链接",
};
const screeningLabels = {
  included: "纳入", excluded: "排除", uncertain: "待核验", pending: "待筛选",
};
const bibliographicLabels = {
  verified: "题录已核对", conflict: "题录有冲突", unavailable: "题录核验未完成", source_only: "题录来自检索源",
};
const publicationDateLabels = {
  online_first: "在线发表", issue: "正式刊期", print: "纸刊发表", preprint: "预印本公布",
  issued: "发布或登记日期", unspecified: "来源日期（类型未标明）",
};
const cnkiPrompts = {
  cnki_login: ["知网需要重新登录", "在独立浏览器中选择「中国人民大学」完成认证。看到检索页后，回到这里继续。"],
  cnki_unconfirmed: ["尚未确认人大知网会话", "在独立浏览器中查看知网检索页。若页面已显示「中国人民大学」，可以直接继续。有登录提示时，再按知网指引认证。"],
  cnki_verification: ["知网需要安全验证", "请在知网验证窗口按官网提示操作。窗口未显示时，可以重新打开。看到检索页后，回到这里继续采集。"],
  cnki_browser: ["知网浏览器需要处理", "工作台无法启动或连接专用 Chrome。可手动打开会话，确认能进入人大知网检索页后继续。"],
};

let snapshot = null;
let currentRunId = null;
let selectedWorkId = null;
let generation = 0;
let pollTimer;
let pollController;
let runRefreshFailed = false;
let pendingAction = false;
let modelConfig = null;
let selectedSources = null;
let sourceConfigError = false;
let inspectorOpen = false;
let historyOpen = false;
let selectedRound = "";
let editorKey = "";
let planViewKey = "";
let cnkiInteractionKey = "";

function showMessage(id, message) {
  const target = byId(id);
  if (target.textContent !== (message || "")) target.textContent = message || "";
  target.hidden = !message;
}

const encoded = (value) => encodeURIComponent(String(value));
const runUrl = (id) => "/api/runs/" + encoded(id);
const researchUrl = (id) => "/api/research/" + encoded(id);
const mode = () => form.elements.mode.value;

async function api(path, body, method = body === undefined ? "GET" : "POST", signal) {
  const config = method === "GET" ? { signal } : {
    method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  };
  const response = await fetch(path, config);
  const data = await response.json().catch(() => {
    if (response.ok) throw new Error("服务响应格式异常。");
    return {};
  });
  if (response.ok) return data;
  const details = Array.isArray(data.detail) ? data.detail.map((issue) => {
    const field = Array.isArray(issue.loc) ? issue.loc.at(-1) : "";
    return [field !== "body" ? field : "", issue.msg].filter(Boolean).join(" ");
  }).join(" · ") : data.detail;
  const message = typeof details === "string" ? details : details?.message;
  throw new Error(typeof message === "string" ? message : "请求失败（" + response.status + "）", { cause: details });
}

const library = createLibraryState({ api, onChange: (id) => {
  if (snapshot?.id === id) renderWorks(snapshot);
} });
const renderSourceWorkers = createSourceWorkers(byId("source-workers"), sourceWorkerDialog, showPaper);
const renderResearchTrail = createResearchTrail(byId("decisions"), showRound);

function updateMode() {
  const review = mode() === "plan";
  byId("start-label").textContent = review ? "生成计划" : "发送";
  byId("mode-hint").textContent = review ? "确认计划后开始检索。" : "直接检索，关键范围有歧义时先确认。";
}

function showRunStatus(status, offline, phase) {
  const target = byId("run-status");
  target.dataset.status = status || "";
  target.toggleAttribute("data-reconnecting", runRefreshFailed);
  target.hidden = !status;
  const phases = {
    understanding: "理解需求", planning: "生成计划", searching: "跨源检索", assessing: "评估证据", reading: "读取开放 PDF",
    ranking: "核查影响力指标",
  };
  const current = (activeStatuses.has(status) && phases[phase]) || runLabels[status] || "等待启动";
  const label = (offline ? "离线演示 · " : "")
    + (runRefreshFailed ? (status === "loading" ? "重连中" : current + " · 重连中") : current);
  if (target.textContent !== label) target.textContent = label;
}

function tableHeader(labels) {
  const thead = element("thead");
  const line = element("tr");
  for (const label of labels) {
    const th = element("th", label);
    th.scope = "col";
    line.append(th);
  }
  thead.append(line);
  return thead;
}

function tableYear(year) {
  const th = element("th", year);
  th.scope = "row";
  return th;
}

function renderCoverageRows(rows, nextYear) {
  const target = byId("coverage");
  target.classList.toggle("scroll-coverage", rows.length > 8);
  target.replaceChildren();
  if (!rows.length) return;

  const table = element("table", null, "coverage-table");
  const body = element("tbody");
  table.setAttribute("aria-label", "年度采集配额与缺口");
  table.append(tableHeader(["年份", "已采集 / 配额", "状态"]), body);
  for (const { year, target: quota, count, gap = Math.max(0, quota - count) } of rows) {
    const row = element("tr");
    const yearCell = tableYear(year);
    const collected = element("td");
    const statusCell = element("td");
    const state = quota === 0 ? "unassigned" : gap === 0 ? "complete" : count > 0 ? "partial" : "missing";
    const description = quota === 0 ? "未设配额" : gap ? "缺 " + gap + " 篇" : "达标";
    const label = element("span", description, "coverage-state");
    row.dataset.state = state;
    label.dataset.state = state;
    collected.append(element("span", count + " / " + quota, "coverage-numbers"));
    if (quota > 0) {
      const progress = element("progress");
      progress.max = quota;
      progress.value = Math.min(count, quota);
      progress.setAttribute("aria-label", year + " 年采集进度");
      collected.append(progress);
    }
    statusCell.append(label);
    if (year === nextYear) {
      row.dataset.next = "";
      statusCell.append(element("span", "下一请求", "coverage-next"));
    }
    row.append(yearCell, collected, statusCell);
    body.append(row);
  }
  target.append(table);
}

function coverageDisclosure(title, key, note, columns, rows, open) {
  const disclosure = element("details", null, "coverage-disclosure");
  disclosure.dataset.breakdown = key;
  disclosure.open = open.has(key);
  const table = element("table", null, "breakdown-table");
  const body = element("tbody");
  table.setAttribute("aria-label", title);
  table.append(tableHeader(["年份", ...columns.map(({ label }) => label)]), body);
  for (const row of rows) {
    const line = element("tr");
    line.append(tableYear(row.year));
    for (const column of columns) line.append(element("td", row[key]?.[column.id] ?? 0));
    body.append(line);
  }
  const container = element("div", null, rows.length > 8 ? "scroll-coverage" : "");
  container.append(table);
  disclosure.append(element("summary", title), element("p", note), container);
  return disclosure;
}

function renderCoverageBreakdown(rows, facets) {
  const target = byId("coverage-breakdown");
  const open = new Set(Array.from(target.querySelectorAll("details[open]"), (item) => item.dataset.breakdown));
  const items = [];
  if (rows.some((row) => row.sources)) {
    const columns = [{ id: "arxiv", label: "arXiv" }, { id: "crossref", label: "Crossref" }];
    items.push(coverageDisclosure("按来源查看", "sources", "各来源内按作品去重，同一作品可能来自多个来源。", columns, rows, open));
  }
  if (facets.length) {
    items.push(coverageDisclosure("按子问题查看", "facets", "按子问题的检索词匹配作品，列间可能重叠。补查仍以年度配额为准。", facets, rows, open));
  }
  target.replaceChildren(...items);
  target.hidden = items.length === 0;
}

function renderLegacyCoverage(run) {
  const coverage = run?.socm?.coverage;
  const rows = coverage?.rows || run.coverage || [];
  const next = run?.socm?.frontier?.next;
  const nextYear = next && next.start_year === next.end_year ? next.start_year : null;
  const targetYears = rows.filter((row) => row.target > 0);
  const reached = targetYears.filter((row) => row.count >= row.target).length;
  byId("coverage-mode").textContent = "历史年度调度";
  byId("coverage-subtitle").textContent = "年度覆盖与采集缺口";
  byId("coverage-metric-label").textContent = "年度达标";
  byId("coverage-work-label").textContent = "去重作品组";
  byId("coverage-empty").textContent = "暂无年度覆盖记录。";
  byId("coverage-empty").hidden = rows.length > 0;
  byId("work-count").textContent = (run?.works || []).length;
  byId("target-count").textContent = " / " + rows.reduce((sum, row) => sum + row.target, 0) + " 篇";
  byId("covered-count").textContent = reached;
  byId("years-count").textContent = " / " + targetYears.length + " 年";
  renderCoverageRows(rows, nextYear);
  const note = next ? "下一请求 · " + traceSource(next.provider) + " · " + next.reason : run?.stop_reason;
  showMessage("coverage-note", note);
  renderCoverageBreakdown(rows, coverage?.facets || []);
}

function renderCoverage(run) {
  const map = byId("coverage");
  const breakdown = byId("coverage-breakdown");
  const summary = byId("coverage-summary");
  const workMetric = byId("work-count").closest("div");
  const roundSelect = byId("coverage-round");
  const roundField = byId("coverage-round-field");
  const noCoverage = byId("coverage-empty");
  const rounds = (run?.decisions || []).filter((round) => Array.isArray(round.coverage));
  const selected = rounds.find((round) => String(round.id) === selectedRound);
  roundField.hidden = rounds.length === 0;
  const roundOptions = [new Option("最新覆盖", ""), ...rounds.map((round) =>
    new Option("第 " + round.number + " 轮 · 决策时", round.id))];
  if (roundSelect.options.length !== roundOptions.length || roundOptions.some((option, index) => option.value !== roundSelect.options[index]?.value)) {
    roundSelect.replaceChildren(...roundOptions);
  }
  roundSelect.value = selected ? selectedRound : "";
  workMetric.hidden = false;
  summary.classList.toggle("single-metric", Boolean(selected));
  if (run && run.workflow !== "research") {
    summary.hidden = false;
    renderLegacyCoverage(run);
    return;
  }

  map.classList.remove("scroll-coverage");
  byId("coverage-subtitle").textContent = "子问题、证据及缺口";
  byId("coverage-mode").textContent = selected ? "第 " + selected.number + " 轮快照"
    : run?.status === "awaiting_plan" ? "待确认" : run?.planning ? activeStatuses.has(run.status) ? "实时更新" : "研究快照" : "待构建";
  byId("coverage-metric-label").textContent = "完全满足的必答项";
  byId("coverage-work-label").textContent = "纳入作品组";
  const latestQuestions = run?.socm?.coverage?.questions || [];
  const questions = selected?.coverage || latestQuestions;
  const required = questions.filter((entry) => entry.required);
  byId("work-count").textContent = (run?.works || []).filter((work) => work.screening_status === "included").length;
  byId("target-count").textContent = " 篇";
  byId("covered-count").textContent = required.filter((entry) => entry.status === "supported").length;
  byId("years-count").textContent = " / " + required.length;
  workMetric.hidden = Boolean(selected);
  summary.hidden = !run || (!questions.length && !run.works?.length);
  noCoverage.hidden = questions.length > 0;
  noCoverage.textContent = "研究计划生成后，子问题和待寻找的证据会出现在这里。";
  const open = new Set(Array.from(map.querySelectorAll("details[open]"), (item) => item.dataset.question));
  const questionIds = new Set([...(run?.planning?.questions || []), ...latestQuestions, ...questions].map(({ id }) => id));
  const questionNumbers = new Map(Array.from(questionIds, (id, index) => [id, "E" + (index + 1)]));
  map.replaceChildren(...(questions.length ? [researchQuestionCards(questions, showPaper, open, questionNumbers)] : []));
  const rows = selected ? [] : run?.socm?.coverage?.rows || [];
  const disclosures = [false, true].filter(() => rows.length).map((sources) => researchDistribution(rows, sources));
  for (const disclosure of disclosures) {
    disclosure.open = Boolean(breakdown.querySelector("details[data-breakdown=" + disclosure.dataset.breakdown + "]")?.open);
  }
  breakdown.replaceChildren(...disclosures);
  breakdown.hidden = disclosures.length === 0;
  showMessage("coverage-note", selected ? "显示该轮作出判断时已记录的证据。" : run?.stop_reason);
}

function sourcePdfLink(value, label, className) {
  if (typeof value !== "string" || !value.startsWith("https://")) return null;
  const link = externalLink(value, label);
  if (link) link.className = className;
  return link;
}

function cachedPdfLink(path, className) {
  if (typeof path !== "string" || !path.startsWith("/api/runs/") || !path.endsWith("/pdf")) return null;
  const link = element("a", "下载 PDF", className);
  link.href = path;
  link.download = "";
  return link;
}

const foldedWorkStatuses = ["uncertain", "excluded"];

function hasBibliographicFieldDifferences(verification) {
  return verification?.status === "verified" && Boolean(verification.warnings?.length);
}

function bibliographyDisplayPriority(verification) {
  if (verification?.status === "conflict") return 4;
  if (hasBibliographicFieldDifferences(verification)) return 1;
  if (verification?.failure_reason === "missing_identifier") return 2;
  if (verification?.status === "verified" && !verification.failure_reason) return 0;
  return 3;
}

function bibliographyDisplayOrder(items, verificationFor) {
  const groups = [[], [], [], [], []];
  for (const item of items) groups[bibliographyDisplayPriority(verificationFor(item))].push(item);
  return groups.flat();
}

function rankedBibliographicVerification(item, work) {
  if (item.bibliographic_verification) return item.bibliographic_verification;
  if (item.version_id && work.preferred_version_id && item.version_id !== work.preferred_version_id) return undefined;
  return work.bibliographic_verification;
}

function rankedGoal(run) {
  const goal = run?.final_result || run?.planning?.deliverable;
  return goal?.kind === "ranked_papers" ? goal : null;
}

function workPdfActions(work, run) {
  const actions = element("div", null, "work-pdf-actions");
  const attachment = library.attachmentForWork(run.id, work.id);
  if (attachment) {
    actions.append(libraryDownloadLink(run.id, attachment, "下载馆藏 PDF", "work-pdf-link"));
  } else if (run.mode === "live" && work.cnki_version_id) {
    const acquire = button("获取馆藏 PDF", "work-pdf-link", () =>
      showPaper({ ...work, evidenceVersion: work.cnki_version_id }, false, true));
    acquire.setAttribute("aria-haspopup", "dialog");
    actions.append(acquire);
  }
  const direct = run.mode === "demo" ? null : sourcePdfLink(work.pdf_direct_url, "直达 PDF", "work-pdf-link");
  const download = cachedPdfLink(work.pdf_download_url, "work-pdf-link");
  const pdfEntry = download || direct;
  if (pdfEntry) actions.append(pdfEntry);
  else if (work.pdf_link_available) {
    const acquire = button("获取 PDF", "work-pdf-link", () => showPaper(work, true));
    acquire.setAttribute("aria-haspopup", "dialog");
    actions.append(acquire);
  }
  return actions;
}

function rankedPdfActions(item, work, run) {
  const versionId = item.version_id;
  if (!versionId || work.versions_count === 1) return workPdfActions(work, run);
  const actions = element("div", null, "work-pdf-actions");
  const attachment = library.get(run.id, versionId);
  if (attachment?.status === "imported") {
    actions.append(libraryDownloadLink(run.id, attachment, "下载馆藏 PDF", "work-pdf-link"));
  } else if (run.mode === "live" && work.cnki_version_id === versionId) {
    const acquire = button("获取馆藏 PDF", "work-pdf-link", () => showPaper(work, false, true));
    acquire.setAttribute("aria-haspopup", "dialog");
    actions.append(acquire);
  }
  const path = `${runUrl(run.id)}/versions/${encoded(versionId)}/pdf`;
  const canAcquire = work.pdf_version_id === versionId || Boolean(item.doi);
  if (work.pdf_download_url === path) actions.append(cachedPdfLink(path, "work-pdf-link"));
  else if (canAcquire || !actions.childElementCount) {
    const acquire = button(canAcquire ? "获取本版 PDF" : "查看本版 PDF", "work-pdf-link",
      () => showPaper(work, canAcquire));
    acquire.setAttribute("aria-haspopup", "dialog");
    actions.append(acquire);
  }
  return actions;
}

function rankedPaper(item, work, run, works) {
  const row = element("li", null, "ranked-paper");
  const order = element("span", item.rank, "ranked-order");
  order.setAttribute("aria-hidden", "true");
  const body = element("div", null, "ranked-paper-body");
  body.append(element("span", `第 ${item.rank} 名`, "sr-only"));
  const selected = { ...work, title: item.title || work.title, evidenceVersion: item.version_id };
  const title = button(selected.title || "未命名论文", "paper-link", () => showPaper(selected));
  title.setAttribute("aria-haspopup", "dialog");
  const authors = Array.isArray(item.authors) ? item.authors : work.authors || [];
  const venue = item.venue === undefined ? work.venue : item.venue;
  const summary = element("p", null, "paper-meta");
  const description = [authors.slice(0, 3).join("、") + (authors.length > 3 ? " 等" : ""), venue].filter(Boolean);
  if (description.length) summary.append(description.join(" · "));
  const date = item.publication_date === undefined && item.date === undefined ? work.year : item.publication_date || item.date;
  if (date) {
    const dateLink = externalLink(item.date_source?.url, date);
    if (dateLink) dateLink.title = "查看发表日期出处 · " + traceSource(item.date_source.provider);
    if (description.length) summary.append(" · ");
    summary.append(dateLink || String(date));
  }
  body.append(title);
  if (summary.childNodes.length) body.append(summary);
  const verification = bibliographicBadge(rankedBibliographicVerification(item, work));
  if (verification) body.append(verification);
  const reason = item.screening_reason ?? (item.version_id && work.versions_count > 1 ? "" : work.screening_reason);
  if (reason) body.append(element("p", reason, "paper-meta ranked-screening"));
  const actions = rankedPdfActions(item, selected, run);
  for (const alternate of item.other_rank_candidates || []) {
    const record = works.get(alternate.work_id);
    if (!record) continue;
    const label = alternate.publication_type === "preprint" ? "疑似同篇 · 预印本" : "疑似同篇 · 正式版";
    const openVersion = button(label, "work-pdf-link", () => showPaper({ ...record, evidenceVersion: alternate.version_id }));
    openVersion.setAttribute("aria-haspopup", "dialog");
    actions.append(openVersion);
  }
  if (actions.childElementCount) body.append(actions);

  const metric = element("div", null, "ranked-metric");
  const count = Number.isSafeInteger(item.citation_count) ? item.citation_count.toLocaleString("zh-CN") : "待核实";
  metric.append(element("strong", count), element("span", " 引用"));
  const source = traceSource(item.metric_source);
  const link = externalLink(item.metric_url, source);
  const citation = element("p", null, "paper-meta ranked-metric-source");
  if (link) citation.append(link);
  else if (item.metric_source) citation.append(source);
  if (item.metric_retrieved_at) {
    const date = String(item.metric_retrieved_at).slice(0, 10);
    const time = element("time", date);
    time.dateTime = date;
    if (citation.childNodes.length) citation.append(" · ");
    citation.append(time);
  }
  if (citation.childNodes.length) metric.append(citation);
  row.append(order, body, metric);
  return row;
}

function renderRanked(run, goal, allWorks, groupCount) {
  const summary = byId("ranked-summary");
  const list = byId("ranked-papers");
  const pool = byId("candidate-pool");
  const candidateResults = byId("candidate-results");
  const filter = byId("screening-field");
  const tools = byId("candidate-tools");
  const ranked = Boolean(goal);
  if (ranked && candidateResults.parentNode !== pool) {
    pool.append(candidateResults);
    tools.append(filter);
  } else if (!ranked && candidateResults.parentNode === pool) {
    pool.after(candidateResults);
    byId("work-tools").prepend(filter);
    pool.open = false;
  }
  pool.hidden = !ranked || allWorks.length === 0;
  tools.hidden = !ranked || allWorks.length === 0;
  pool.querySelector(".work-disclosure-count").textContent = groupCount + " 组";
  summary.hidden = !ranked;
  summary.replaceChildren();
  list.hidden = true;
  list.replaceChildren();
  byId("work-heading-label").textContent = ranked ? `Top ${goal.target_count} 文献清单` : "文献结果";
  if (!ranked) return;

  const finalResult = run.final_result;
  const rows = finalResult?.items || [];
  const works = new Map(allWorks.map((work) => [work.id, work]));
  const visible = bibliographyDisplayOrder(rows.filter((item) => works.has(item.work_id)),
    (item) => rankedBibliographicVerification(item, works.get(item.work_id)));
  const papers = visible.map((item) => rankedPaper(item, works.get(item.work_id), run, works));
  list.replaceChildren(...papers);
  list.hidden = papers.length === 0;
  const target = goal.target_count;
  const complete = rows.length >= target;
  const state = finalResult ? complete ? "已交付" : "部分交付"
    : activeStatuses.has(run.status) ? "检索中"
    : run.status === "awaiting_plan" ? "待确认计划" : "尚未生成清单";
  const heading = element("div", null, "ranked-summary-heading");
  const badge = element("span", state, "tag ranked-status");
  badge.dataset.state = finalResult ? complete ? "complete" : "partial" : "pending";
  heading.append(badge, element("span", finalResult ? `已入选 ${rows.length} / ${target} 篇` : `目标 ${target} 篇`));
  summary.append(heading, element("p", finalResult?.method || rankingLabel(goal.ranking_metric) + " · 本次检索范围内", "ranked-method"));
  if (finalResult) {
    const gaps = [
      finalResult.missing_metrics ? `${finalResult.missing_metrics} 篇缺少可核实的引用数据` : "",
      finalResult.date_unverified_count ? `${finalResult.date_unverified_count} 篇的发表日期待核实` : "",
    ].filter(Boolean);
    if (gaps.length || finalResult.gap) summary.append(element("p", gaps.join(" · ") || finalResult.gap, "ranked-gap"));
  }
  if (run.stop_reason && (!finalResult || !complete || run.status === "partial")) {
    summary.append(element("p", run.stop_reason, "ranked-gap"));
  }
}

function candidateGroups(works) {
  const groups = new Map();
  for (const work of works) {
    const key = work.possible_duplicate_group || work.id;
    const group = groups.get(key);
    if (!group) {
      groups.set(key, { key, primary: work, siblings: [] });
    } else if (work.screening_status === group.primary.screening_status && work.kind === "published" && group.primary.kind !== "published") {
      group.siblings.unshift(group.primary);
      group.primary = work;
    } else {
      group.siblings.push(work);
    }
  }
  return [...groups.values()];
}

function workRow(work, run, showKind = false) {
  const tr = element("tr");
  const cell = element("td");
  const title = button(work.title || "未命名论文", "paper-link", () => showPaper(work));
  title.setAttribute("aria-haspopup", "dialog");
  cell.append(title);
  const authors = work.authors || [];
  const kind = showKind ? { preprint: "预印本", published: "正式出版记录" }[work.kind] : "";
  const summary = [kind, authors.slice(0, 3).join("、") + (authors.length > 3 ? " 等" : ""), work.venue].filter(Boolean);
  if (summary.length > 0) cell.append(element("p", summary.join(" · "), "paper-meta"));
  const verification = bibliographicBadge(work.bibliographic_verification);
  if (verification) cell.append(verification);
  const classification = screeningLine(work);
  if (classification) cell.append(classification);
  const pdfCell = element("td", null, "work-pdf");
  const actions = workPdfActions(work, run);
  pdfCell.append(actions.childElementCount ? actions : element("span", "—", "work-pdf-empty"));
  tr.append(
    cell,
    element("td", work.citation_date?.slice(0, 4) || work.year || "—"),
    element("td", (work.versions_count || 1) + " 个"),
    pdfCell,
  );
  return tr;
}

function workRows(groups, run) {
  const ordered = bibliographyDisplayOrder(groups, ({ primary }) => primary.bibliographic_verification);
  return ordered.flatMap(({ key, primary, siblings }) => {
    const row = workRow(primary, run, primary.possible_duplicate);
    if (!siblings.length) return [row];
    const expanded = expandedDuplicateGroups.has(key);
    const relatedRows = bibliographyDisplayOrder(siblings, (work) => work.bibliographic_verification).map((work) => {
      const related = workRow(work, run, true);
      related.id = "candidate-duplicate-" + work.id;
      related.className = "duplicate-work-row";
      related.hidden = !expanded;
      return related;
    });
    const toggle = button(`存在疑似重复（${siblings.length + 1} 条题录）`, "duplicate-toggle", () => {
      const open = !expandedDuplicateGroups.has(key);
      if (open) expandedDuplicateGroups.add(key);
      else expandedDuplicateGroups.delete(key);
      toggle.setAttribute("aria-expanded", String(open));
      for (const related of relatedRows) related.hidden = !open;
    });
    toggle.id = "candidate-duplicate-toggle-" + key;
    toggle.setAttribute("aria-expanded", String(expanded));
    toggle.setAttribute("aria-controls", relatedRows.map((related) => related.id).join(" "));
    row.cells[0].append(toggle);
    return [row, ...relatedRows];
  });
}

function renderWorks(run) {
  const allWorks = run?.works || [];
  const research = run?.workflow === "research";
  const goal = rankedGoal(run);
  const canFilter = research && allWorks.length > 0;
  const category = canFilter ? byId("screening-filter").value : "all";
  const allGroups = candidateGroups(allWorks);
  const visible = category === "all" ? allGroups : candidateGroups(allWorks.filter((work) => work.screening_status === category));
  const works = research ? visible.filter(({ primary }) => !foldedWorkStatuses.includes(primary.screening_status)) : visible;
  const activeToggle = document.activeElement?.matches(".duplicate-toggle") ? document.activeElement.id : null;
  byId("result-count").textContent = !goal && allGroups.length ? "· " + allGroups.length + " 组" : "";
  renderRanked(run, goal, allWorks, allGroups.length);
  byId("screening-field").hidden = !canFilter;
  byId("table-wrap").hidden = works.length === 0;
  byId("works").replaceChildren(...workRows(works, run));

  for (const status of foldedWorkStatuses) {
    const group = byId("work-" + status);
    const papers = research ? visible.filter(({ primary }) => primary.screening_status === status) : [];
    group.hidden = papers.length === 0;
    group.querySelector(".work-disclosure-count").textContent = papers.length + " 组";
    group.querySelector("tbody").replaceChildren(...workRows(papers, run));
  }

  const empty = byId("results-empty");
  empty.hidden = visible.length > 0;
  let emptyMessage = "采集到的作品组会显示在这里。";
  if (category !== "all") emptyMessage = "此筛选条件暂无结果。";
  else if (activeStatuses.has(run?.status)) emptyMessage = "已收到的题录会在这里陆续出现。";
  else if (run) emptyMessage = "本轮没有采集到符合范围的题录。";
  empty.querySelector("p").textContent = emptyMessage;
  if (activeToggle) byId(activeToggle)?.focus({ preventScroll: true });
}

function screeningLine(record) {
  const label = screeningLabels[record.screening_status];
  if (!label) return null;
  const line = element("p", [label, record.screening_reason].filter(Boolean).join(" · "), "paper-meta screening-label");
  line.dataset.status = record.screening_status;
  return line;
}

const yearSpan = ({ start_year, end_year }) => start_year === end_year
  ? start_year : [start_year, end_year].filter(Boolean).join("–");

function renderTrace(run) {
  const trace = run.trace || [];
  const isResearch = run.workflow === "research";
  const hasDecisions = renderResearchTrail(run);
  const details = byId("request-details");
  details.hidden = trace.length === 0;
  const workflow = run.workflow || "legacy";
  if (details.dataset.workflow !== workflow) {
    details.dataset.workflow = workflow;
    details.open = !isResearch;
  }
  details.querySelector("summary").hidden = !isResearch;
  const empty = byId("trace-empty");
  empty.hidden = trace.length > 0 || hasDecisions;
  empty.textContent = run.status === "awaiting_plan" ? "确认研究计划后开始检索。" : "暂无请求记录。";
  byId("resume").hidden = run.status !== "interrupted" || Boolean(cnkiPrompts[run.cnki_interaction]);
  byId("continue-evidence").hidden = !isResearch || run.status !== "partial" || run.mode !== "live" || !!run.evidence_only;
  const frontier = run.socm?.frontier;
  const modelLabel = run.mode === "demo" ? "模拟模型调用" : "模型调用";
  byId("trace-caption").textContent = [
    "题录请求 " + (run.requests_used || 0) + " / " + (run.request_budget || 0) + " 次",
    frontier?.model_budget === undefined ? "" : modelLabel + " " + (frontier.model_used || 0) + " / " + frontier.model_budget + " 次",
    run.stop_reason,
  ].filter(Boolean).join(" · ");
  const items = trace.map((step) => {
    const item = element("li");
    item.dataset.status = step.status || "";
    const header = element("div", null, "trace-top");
    let added = "";
    if (step.status === "succeeded" && Number.isInteger(step.records)) {
      added = "返回 " + step.records + " 条题录";
    } else if (step.status === "succeeded" && Number.isInteger(step.added)) {
      added = step.added < 0 ? "归并后减少 " + -step.added + " 篇" : "净新增 " + step.added + " 篇";
    }
    header.append(
      element("strong", traceSource(step.provider)),
      element("span", [yearSpan(step), traceLabels[step.status] || step.status, added].filter(Boolean).join(" · ")),
    );
    item.append(header);
    if (step.reason) item.append(element("p", step.reason, "trace-reason"));
    if (step.query) item.append(element("p", "检索式 " + step.query, "trace-query"));
    if (step.detail) item.append(element("p", step.detail, "trace-reason trace-detail"));
    if (step.coverage_after?.length) {
      const coverage = element("div", null, "trace-coverage");
      for (const { year, count, target } of step.coverage_after) {
        coverage.append(element("span", year + " · " + count + " / " + target, "trace-coverage-chip"));
      }
      if (step.coverage_after.length <= 8) {
        coverage.prepend(element("span", "请求后覆盖", "trace-coverage-label"));
        item.append(coverage);
      } else {
        const disclosure = element("details", null, "trace-coverage-more");
        disclosure.append(element("summary", "请求后覆盖 · " + step.coverage_after.length + " 年"), coverage);
        item.append(disclosure);
      }
    }
    return item;
  });
  byId("trace").replaceChildren(...items);
}

function renderCnkiInteraction(run) {
  const prompt = run?.status === "interrupted" && cnkiPrompts[run.cnki_interaction];
  const key = prompt ? run.id + ":" + run.cnki_interaction : "";
  byId("cnki-interaction").hidden = !prompt;
  if (key === cnkiInteractionKey) return;
  cnkiInteractionKey = key;
  showMessage("cnki-session-message", "");
  if (prompt) {
    byId("cnki-interaction-title").textContent = prompt[0];
    byId("cnki-interaction-description").textContent = prompt[1];
    byId("cnki-open-session").textContent = run.cnki_interaction === "cnki_verification"
      ? "重新打开验证窗口" : "打开知网会话浏览器";
  }
}

function showRound(id) {
  if (!snapshot) return;
  selectedRound = String(id);
  renderCoverage(snapshot);
  placeInspector(true);
  byId("coverage-round").focus({ preventScroll: true });
}

function setExport(id, path, enabled) {
  const link = byId(id);
  link.setAttribute("aria-disabled", String(!enabled));
  if (enabled) link.href = path;
  else link.removeAttribute("href");
}

function renderRun(run) {
  const firstSnapshot = !snapshot;
  snapshot = run;
  if (firstSnapshot) library.select(run.mode === "demo" ? null : run.id);
  renderWorkspace();
  if (firstSnapshot && location.hash === "#papers") byId("papers").scrollIntoView();
}

function pollLater(id, version, delay = 900) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(() => refreshRun(id, version), delay);
}

function isRunSnapshot(run, id) {
  return run?.id === id && typeof run.status === "string" && run.status !== "loading"
    && Object.hasOwn(runLabels, run.status) && Array.isArray(run.works) && Array.isArray(run.trace)
    && (run.decisions === undefined || Array.isArray(run.decisions));
}

async function refreshRun(id, version) {
  if (version !== generation) return;
  clearTimeout(pollTimer);
  pollController?.abort();
  const controller = new AbortController();
  pollController = controller;
  const deadline = setTimeout(() => controller.abort(), SNAPSHOT_TIMEOUT_MS);
  let previous;
  try {
    const run = await api(runUrl(id), undefined, "GET", controller.signal);
    if (version !== generation || pollController !== controller) return;
    if (!isRunSnapshot(run, id)) throw new Error("运行状态响应缺少必要字段。");
    const wasRecovering = runRefreshFailed;
    previous = snapshot;
    runRefreshFailed = false;
    renderRun(run);
    if (wasRecovering) showMessage("run-error", "");
    if (activeStatuses.has(run.status)) pollLater(id, version);
    else refreshHistory();
  } catch (error) {
    if (version !== generation || pollController !== controller) return;
    const renderFailed = previous !== undefined && snapshot !== previous;
    if (renderFailed) {
      snapshot = previous;
      if (!snapshot) library.select(null);
    }
    runRefreshFailed = true;
    pollLater(id, version, 2500);
    if (!snapshot || renderFailed) renderWorkspace();
    else showRunStatus(snapshot.status, snapshot.mode === "demo", snapshot.phase);
    const detail = controller.signal.aborted ? "读取运行状态超时。"
      : renderFailed ? "暂时无法显示最新进度。" : error.message;
    showMessage("run-error", "正在重新同步。" + (detail ? " " + detail : ""));
  } finally {
    clearTimeout(deadline);
    if (pollController === controller) pollController = undefined;
  }
}

function syncSelection() {
  for (const link of sessionList.querySelectorAll(".session-entry")) {
    if (link.dataset.runId === currentRunId) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function syncSettingsLink() {
  const target = location.pathname + location.search + location.hash;
  const path = target === "/" ? "/settings" : "/settings?" + new URLSearchParams({ return: target });
  byId("settings-link").href = byId("model-status").href = path;
}

function selectRun(id, initial, preserveHash = false) {
  clearTimeout(pollTimer);
  pollController?.abort();
  if (dialog.open) dialog.close();
  generation += 1;
  if (currentRunId !== id) {
    expandedDuplicateGroups.clear();
    for (const status of foldedWorkStatuses) byId("work-" + status).open = false;
    byId("candidate-pool").open = false;
    byId("screening-filter").value = "all";
  }
  currentRunId = id;
  snapshot = null;
  library.select(null);
  selectedRound = "";
  inspectorOpen = inspectorDesktop.matches;
  runRefreshFailed = false;
  byId("chat-scroll").scrollTop = 0;
  showMessage("run-error", "");
  showMessage("plan-save-status", "");
  const url = new URL(location.href);
  url.searchParams.set("run", id);
  if (!preserveHash) url.hash = "";
  history.replaceState(null, "", url);
  syncSettingsLink();
  syncSelection();
  const fromMobileHistory = historyOpen && !historyDesktop.matches;
  placeHistory(false);
  if (fromMobileHistory) byId("main").focus();
  if (isRunSnapshot(initial, id)) {
    renderRun(initial);
    if (activeStatuses.has(initial.status)) pollLater(id, generation);
  } else {
    renderWorkspace();
    refreshRun(id, generation);
  }
}

function resetResearch() {
  clearTimeout(pollTimer);
  pollController?.abort();
  generation += 1;
  currentRunId = snapshot = null;
  expandedDuplicateGroups.clear();
  library.select(null);
  selectedRound = "";
  runRefreshFailed = false;
  inspectorOpen = false;
  byId("topic").value = "";
  resizeComposer();
  showMessage("form-error", "");
  showMessage("run-error", "");
  showMessage("plan-save-status", "");
  const url = new URL(location.href);
  url.searchParams.delete("run");
  url.hash = "";
  history.replaceState(null, "", url);
  syncSelection();
  syncSettingsLink();
  placeHistory(false);
  renderWorkspace();
  byId("topic").focus();
}

async function refreshHistory() {
  const status = byId("history-empty");
  try {
    const { runs = [] } = await api("/api/runs");
    const items = [];
    for (const run of runs.filter(({ mode: runMode }) => runMode !== "demo")) {
      const title = run.request || run.topic || "文献研究";
      const link = element("a", null, "session-entry");
      link.href = "/?" + new URLSearchParams({ run: run.id });
      link.dataset.runId = run.id;
      link.title = title;
      const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      icon.setAttribute("class", "icon");
      icon.setAttribute("aria-hidden", "true");
      const use = document.createElementNS(icon.namespaceURI, "use");
      use.setAttribute("href", "#icon-chat");
      icon.append(use);
      link.append(icon, element("span", title, "session-name"));
      if (run.status === "awaiting_plan") link.append(element("small", "待确认"));
      if (activeStatuses.has(run.status)) link.append(element("small", "检索中"));
      link.addEventListener("click", (event) => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        selectRun(run.id);
      });
      const item = element("li");
      item.append(link);
      items.push(item);
    }
    sessionList.replaceChildren(...items);
    status.textContent = "暂无已保存会话";
    status.hidden = items.length > 0;
    syncSelection();
  } catch {
    if (sessionList.childElementCount) return;
    status.hidden = false;
    status.replaceChildren("无法加载历史会话。", button("重试", "quiet-button", refreshHistory));
  }
}

const originLabels = {
  deepseek: "DeepSeek",
  model: "模型规划",
  demo: "离线样例",
  keywords: "关键词回退",
};

function renderModelStatus() {
  const status = byId("model-status");
  if (!modelConfig) return;
  const { planning, model_configured: configured } = modelConfig;
  const online = configured ?? (planning?.provider === "deepseek" || planning?.provider === "model");
  const model = planning?.model || modelConfig.settings?.deepseek_model;
  status.hidden = false;
  status.dataset.provider = online ? planning?.provider || "deepseek" : "missing";
  status.textContent = online ? model || "DeepSeek 已配置" : "配置 DeepSeek 后可开始研究";
}

async function loadModelConfig() {
  sourceConfigError = false;
  renderComposerSources();
  try {
    const config = await api("/api/config");
    const { sources } = config;
    if (!Array.isArray(sources) || !sources.length) throw new Error("缺少检索来源");
    const defaults = new Set(config.settings?.enabled_sources || []);
    selectedSources = new Set(sources.filter(({ id }) => defaults.has(id)).map(({ id }) => id));
    const options = sources.map(({ id, label }) => {
      const row = element("label");
      const input = element("input");
      input.type = "checkbox";
      input.value = id;
      input.checked = selectedSources.has(id);
      row.append(input, element("span", label));
      return row;
    });
    byId("composer-source-options").replaceChildren(...options);
    modelConfig = config;
    renderModelStatus();
  } catch {
    sourceConfigError = true;
  }
  renderComposerSources();
}

function positionSourcePicker() {
  if (sourcePickerPanel.hidden) return;
  const anchor = sourcePickerButton.getBoundingClientRect();
  const bounds = form.getBoundingClientRect();
  const viewport = window.visualViewport;
  const viewportTop = viewport?.offsetTop || 0;
  const above = anchor.top - viewportTop - 16;
  const below = viewportTop + (viewport?.height || window.innerHeight) - anchor.bottom - 16;
  const openAbove = below < sourcePickerPanel.scrollHeight + 2 && above > below;
  const left = Math.max(10, Math.min(anchor.left - bounds.left, bounds.width - sourcePickerPanel.offsetWidth - 10));
  sourcePickerPanel.style.left = left + "px";
  sourcePickerPanel.style.maxHeight = Math.max(0, openAbove ? above : below) + "px";
  sourcePickerPanel.style.bottom = openAbove ? bounds.bottom - anchor.top + 8 + "px" : "auto";
  sourcePickerPanel.style.top = openAbove ? "auto" : anchor.bottom - bounds.top + 8 + "px";
}

function setSourcePicker(open, focus = false) {
  sourcePickerPanel.hidden = !open;
  sourcePickerButton.setAttribute("aria-expanded", String(open));
  if (open) positionSourcePicker();
  if (focus) sourcePickerButton.focus();
}

function renderComposerSources() {
  const count = byId("composer-source-count");
  count.hidden = selectedSources === null;
  count.textContent = selectedSources?.size ?? "";
  const sourceNames = (modelConfig?.sources || []).filter(({ id }) => selectedSources?.has(id)).map(({ label }) => label);
  for (const input of sourcePickerPanel.querySelectorAll('input[type="checkbox"]')) input.checked = selectedSources?.has(input.value) || false;
  sourcePickerButton.title = sourceNames.join("、");
  sourcePickerButton.disabled = selectedSources === null || pendingAction;
  const empty = selectedSources?.size === 0;
  byId("composer-source-error").hidden = !empty;
  byId("composer-source-load-error").hidden = !sourceConfigError;
  const loading = Boolean(currentRunId && !snapshot && !runRefreshFailed);
  byId("start").disabled = pendingAction || loading || !selectedSources?.size;
  positionSourcePicker();
}

function preparePlanReview(run) {
  if (pendingAction) return;
  const input = byId("topic");
  input.value = run.request || run.topic || "";
  form.querySelector('[name="mode"][value="plan"]').checked = true;
  updateMode();
  const supported = new Set((modelConfig?.sources || []).map(({ id }) => id));
  const sources = (run.enabled_sources || []).filter((id) => supported.has(id));
  if (sources.length) selectedSources = new Set(sources);
  renderComposerSources();
  showMessage("form-error", "");
  resizeComposer();
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
}

function renderPlan(run) {
  const origin = byId("plan-origin");
  const content = byId("plan-body");
  const editor = byId("plan-editor");
  const empty = byId("plan-empty");
  const isResearch = run?.workflow === "research";
  const plan = run?.planning || (run?.queries?.length ? { queries: run.queries } : null);
  const editing = isResearch && run.status === "awaiting_plan" && Boolean(plan);
  const key = editing ? run.id + ":" + run.plan_revision : "";
  if (key !== editorKey) {
    if (editing) renderResearchEditor(editor, run, commitResearchPlan);
    else editor.replaceChildren();
    editorKey = key;
  }
  editor.hidden = !editing;
  const { need = {}, queries = [], model } = plan || {};
  const source = isResearch ? run.mode === "demo" ? "demo" : run.model ? "deepseek" : "" : plan?.origin;
  const badge = plan && (isResearch && source === "demo" ? "离线 · 固定模型响应"
    : originLabels[source] || (isResearch ? "研究计划" : "历史检索式"));
  origin.hidden = !badge;
  origin.textContent = badge || "";
  origin.title = (isResearch ? run.model : model) || "";
  origin.dataset.origin = source || "";
  content.hidden = !plan || editing;
  empty.hidden = Boolean(plan);
  empty.textContent = "正在形成研究目标、范围和子问题…";
  if ((run?.status === "failed" || runRefreshFailed) && !plan) empty.textContent = "计划暂不可用。";
  const review = isResearch && run.mode !== "demo" && Boolean(run.request || run.topic);
  const viewKey = JSON.stringify([run?.id, plan, editing, review]);
  if (viewKey === planViewKey) return;
  planViewKey = viewKey;
  content.replaceChildren();
  if (!plan) return;
  if (isResearch) {
    if (!editing) content.append(...researchPlanView(plan, run.search_all_selected_sources ? run.enabled_sources : null,
      review ? () => preparePlanReview(run) : null));
    return;
  }

  if (need.summary || need.scope?.length) {
    const section = element("div", null, "plan-scope");
    section.append(element("h3", "研究范围", "plan-label"));
    if (need.summary) section.append(element("p", need.summary));
    if (need.scope?.length) {
      const scope = element("ul", null, "plan-scope-list");
      for (const statement of need.scope) scope.append(element("li", statement));
      section.append(scope);
    }
    content.append(section);
  }
  if (need.questions?.length) {
    const section = element("div", null, "plan-scope");
    const questions = element("ul", null, "plan-questions");
    for (const question of need.questions) {
      const item = element("li");
      item.append(element("strong", question.label || question.question));
      if (question.question && question.label) item.append(element("p", question.question));
      if (question.terms?.length) {
        const terms = element("div", null, "plan-terms");
        terms.append(element("span", "匹配词"));
        for (const term of question.terms) terms.append(element("code", term));
        item.append(terms);
      }
      questions.append(item);
    }
    section.append(element("h3", "研究子问题", "plan-label"), questions);
    content.append(section);
  }
  if (queries.length) {
    const section = element("div", null, "plan-scope");
    const list = element("ol", null, "plan-query-list");
    for (const [index, query] of queries.entries()) {
      const item = element("li");
      item.append(element("strong", index === 0 ? "主检索式" : "变体 " + index), element("code", query));
      list.append(item);
    }
    section.append(element("h3", "检索式", "plan-label"), list);
    content.append(section);
  }
}

function renderWorkflow(run) {
  const phases = { understanding: 0, planning: 1, review: 1, searching: 2, assessing: 2, reading: 2, ranking: 2, finished: 3 };
  let phase = 0;
  let halted = false;
  if (run) {
    phase = phases[run.phase] ?? 2;
    halted = ["interrupted", "failed"].includes(run.status);
    if (["completed", "partial"].includes(run.status)) phase = 3;
  }
  for (const [index, step] of Array.from(byId("workflow-steps").children).entries()) {
    step.dataset.state = index < phase ? "done" : index === phase ? (halted ? "halted" : "current") : "pending";
    if (index === phase) step.setAttribute("aria-current", "step");
    else step.removeAttribute("aria-current");
  }
}

function renderDrawers() {
  const sidebar = byId("sidebar");
  const inspector = byId("inspector");
  const visibleInspector = Boolean(snapshot && inspectorOpen);
  const mobileInspector = visibleInspector && !inspectorDesktop.matches;
  const mobileHistory = historyOpen && !historyDesktop.matches;
  sidebar.classList.toggle("drawer-open", mobileHistory);
  inspector.hidden = !visibleInspector;
  byId("drawer-scrim").hidden = !(mobileInspector || mobileHistory);
  byId("history-toggle").setAttribute("aria-expanded", String(mobileHistory));
  byId("history-toggle").setAttribute("aria-label", mobileHistory ? "关闭会话侧栏" : "打开会话侧栏");
  byId("inspector-toggle").setAttribute("aria-expanded", String(visibleInspector));
  byId("main").inert = mobileHistory || mobileInspector;
  byId("app-shell").querySelector(".topbar").inert = mobileHistory || mobileInspector;
  sidebar.inert = mobileInspector;
}

function placeHistory(open, focus = false) {
  historyOpen = open;
  if (open) inspectorOpen = false;
  renderDrawers();
  if (focus) byId(open ? "history-close" : "history-toggle").focus();
}

function placeInspector(open, focus = false) {
  inspectorOpen = open;
  if (open) historyOpen = false;
  renderDrawers();
  if (focus) byId(open ? "inspector-close" : "inspector-toggle").focus();
}

function renderWorkspace() {
  const run = snapshot;
  const loading = Boolean(currentRunId && !run && !runRefreshFailed);
  const hasConversation = Boolean(run || currentRunId || pendingAction);
  const request = run?.request || run?.topic || (pendingAction && byId("topic").value.trim()) || "";
  byId("new-research").disabled = pendingAction;
  byId("topic").readOnly = pendingAction;
  byId("topic").placeholder = hasConversation ? "输入新的研究需求…" : "例如，调研 RAG 中长文档切分策略的对照实验。";
  byId("session-title").textContent = run?.topic || (hasConversation ? "研究会话" : "新研究");
  byId("session-title").title = request;
  byId("home").hidden = hasConversation;
  byId("conversation").hidden = !hasConversation;
  byId("user-turn").hidden = !request;
  byId("user-request").textContent = request;
  byId("assistant-turn").hidden = !run && !runRefreshFailed;
  byId("pending-turn").hidden = !loading && !pendingAction;
  byId("pending-turn").textContent = pendingAction ? "正在创建研究会话…" : "正在读取研究会话…";
  byId("inspector-toggle").hidden = !run;
  byId("trajectory").hidden = !runRefreshFailed && (!run || run.status === "awaiting_plan");
  byId("papers").hidden = !run || (activeStatuses.has(run.status) && !run.works?.length && !rankedGoal(run))
    || run.status === "awaiting_plan";
  byId("result-toggle").hidden = byId("papers").hidden;
  showRunStatus(run?.status || (currentRunId ? "loading" : ""), run?.mode === "demo", run?.phase);
  renderModelStatus();
  renderComposerSources();
  renderDrawers();
  renderWorkflow(run);
  renderPlan(run);
  renderCoverage(run);
  renderRecords(run);
  renderCnkiInteraction(run);
}

function renderRecords(run) {
  renderSourceWorkers(run);
  renderWorks(run);
  if (run) {
    renderTrace(run);
    const research = run.workflow === "research";
    const ranked = rankedGoal(run);
    const canExport = ranked ? Boolean(run.final_result?.items?.length)
      : (run.works || []).some((work) => !research || work.screening_status === "included");
    byId("export-bib").title = byId("export-json").title = ranked ? "导出排序清单"
      : research ? "导出已纳入的文献" : "导出文献";
    setExport("export-bib", runUrl(run.id) + "/export/bibtex", canExport);
    setExport("export-json", runUrl(run.id) + "/export/jsonl", canExport);
    return;
  }

  byId("trace-caption").textContent = "查看请求顺序、补查原因和覆盖变化。";
  byId("trace-empty").hidden = false;
  byId("resume").hidden = true;
  byId("continue-evidence").hidden = true;
  renderResearchTrail(null);
  byId("request-details").hidden = true;
  byId("trace").replaceChildren();
  setExport("export-bib", null, false);
  setExport("export-json", null, false);
}

async function commitResearchPlan(run, plan, launch) {
  const path = researchUrl(run.id);
  const saved = await api(path + "/plan", { revision: run.plan_revision, plan }, "PUT");
  if (!launch) {
    if (currentRunId === run.id) {
      renderRun(saved);
      showMessage("plan-save-status", "计划已保存。");
    }
    return;
  }
  try {
    const started = await api(path + "/start", { revision: saved.plan_revision });
    if (currentRunId === run.id) selectRun(run.id, started);
    refreshHistory();
  } catch (error) {
    if (currentRunId === run.id) {
      renderRun(saved);
      showMessage("plan-save-status", "计划已保存，启动失败。" + error.message);
    }
  }
}

function provenanceView(provenance) {
  const entries = Object.entries(provenance || {}).filter(([, facts]) => Array.isArray(facts) && facts.length);
  if (!entries.length) return null;
  const disclosure = element("details", null, "provenance");
  disclosure.append(element("summary", "字段出处"));
  const list = element("dl");
  for (const [field, facts] of entries) {
    const dd = element("dd");
    const sources = element("ul");
    for (const fact of facts) {
      const item = element("li");
      const source = [traceSource(fact.provider), fact.source_id].filter(Boolean).join(" · ");
      item.append(externalLink(fact.url || fact.request_url, source) || document.createTextNode(source));
      const structured = fact.value && typeof fact.value === "object"
        && (!Array.isArray(fact.value) || fact.value.some((entry) => entry && typeof entry === "object"));
      if (structured) {
        item.append(element("pre", JSON.stringify(fact.value, null, 2), "provenance-data"));
      } else {
        const value = Array.isArray(fact.value) ? fact.value.join("、") : fact.value;
        const preview = typeof value === "string" && value.length > 175 ? value.slice(0, 175) + "…" : value;
        if (preview !== null && preview !== undefined && preview !== "") item.append(element("p", preview));
      }
      sources.append(item);
    }
    dd.append(sources);
    list.append(element("dt", fieldLabels[field] || field), dd);
  }
  disclosure.append(list);
  return disclosure;
}

function bibliographicBadge(verification) {
  const { status, failure_reason: failure } = verification || {};
  if (!bibliographicLabels[status]) return null;
  const pendingLabels = {
    missing_identifier: "缺文章入口", wall_limit: "待核验", request_limit: "待核验",
    request_timeout: "核验超时", source_limited: "核验源暂不可用",
    outside_checked_registries: "待出版方核对", missing_fields: "核验字段缺失",
  };
  const label = status === "conflict" ? bibliographicLabels.conflict
    : hasBibliographicFieldDifferences(verification) ? "题录已核验 · 有字段差异"
    : pendingLabels[failure] || bibliographicLabels[status];
  const badge = element("span", label, "tag bibliographic-status");
  badge.dataset.status = status;
  return badge;
}

function bibliographicValue(value) {
  if (Array.isArray(value)) return value.map(bibliographicValue).join("、");
  if (value && typeof value === "object") {
    return Object.entries(value).map(([type, entry]) => `${publicationDateLabels[type] || type} ${bibliographicValue(entry)}`).join(" · ");
  }
  return value == null || value === "" ? "未提供" : String(value);
}

function bibliographicView(version) {
  const check = version.bibliographic_verification;
  const dates = Object.entries(version.publication_dates || {}).filter(([type, value]) => publicationDateLabels[type] && value);
  const badge = bibliographicBadge(check);
  if (!badge && !dates.length) return null;

  const section = element("section", null, "bibliographic-check");
  const heading = element("header", null, "bibliographic-header");
  heading.append(element("h4", "题录核验"));
  if (badge) heading.append(badge);
  if (version.fulltext_pages?.length) heading.append(element("span", "正文已核读", "tag"));
  section.append(heading);
  if (check?.detail) section.append(element("p", check.detail, "field-hint"));
  const links = element("div", null, "bibliographic-links");
  const authority = traceSource(check?.authority);
  const record = externalLink(check?.url, check?.authority ? `查看 ${authority} 收录记录` : "查看核验记录");
  const publisher = externalLink(check?.publisher_url, "查看出版方页面");
  const response = externalLink(check?.request_url, "查看原始返回");
  if (record) links.append(record);
  if (response && response.href !== record?.href) links.append(response);
  if (publisher && publisher.href !== record?.href && publisher.href !== response?.href) links.append(publisher);
  if (cnkiPrompts[check?.cnki_locator?.interaction]) {
    const settings = element("a", "管理知网会话");
    settings.href = byId("settings-link").href;
    links.append(settings);
  }
  if (check?.checked_at) {
    const checkedAt = element("time", "核对于 " + String(check.checked_at).slice(0, 10));
    checkedAt.dateTime = check.checked_at;
    links.append(checkedAt);
  }
  if (links.childElementCount) section.append(links);
  if (version.fulltext_pages?.length) {
    const pages = element("div", null, "bibliographic-links");
    pages.append(element("span", "已读 PDF 物理页"));
    for (const item of version.fulltext_pages) {
      if (!/^\/api\/runs\/[a-z0-9]+\/versions\/ver_[a-z0-9]+\/pdf\?view=1#page=\d+$/.test(item.url)) continue;
      const page = element("a", `第 ${item.page} 页`);
      page.href = item.url;
      page.target = "_blank";
      page.rel = "noopener";
      pages.append(page);
    }
    section.append(pages);
  }

  if (dates.length) {
    const timeline = element("dl", null, "bibliographic-dates");
    for (const [type, value] of dates) {
      const time = element("time", value);
      time.dateTime = value;
      const cell = element("dd");
      cell.append(time);
      timeline.append(element("dt", publicationDateLabels[type]), cell);
    }
    section.append(timeline);
  }
  for (const [key, differences] of [["conflicts", check?.conflicts], ["warnings", check?.warnings]]) {
    if (!differences?.length) continue;
    const details = element("ul", null, `bibliographic-${key}`);
    const reasons = {
      date_role_unspecified: "检索源未注明日期类型",
      date_within_year: "同年日期差异",
      author_name_order: "同一署名位置的姓名顺序写法不同",
    };
    for (const difference of differences) {
      const row = element("li");
      const role = difference.field?.startsWith("publication_dates.") ? difference.field.split(".")[1] : "";
      const field = publicationDateLabels[role] || fieldLabels[difference.field] || difference.field;
      row.append(element("strong", field),
        element("p", (difference.provider ? traceSource(difference.provider) : "检索源") + " · " + bibliographicValue(difference.observed)),
        element("p", (check.authority ? authority : "核验来源") + " · " + bibliographicValue(difference.authoritative)));
      if (reasons[difference.reason]) row.append(element("p", reasons[difference.reason], "field-hint"));
      details.append(row);
    }
    section.append(details);
  }
  return section;
}

function pdfView(version, runId) {
  const section = element("div");
  const actions = element("div", null, "file-actions");
  const detail = element("p", null, "pdf-meta");
  const statusText = element("p", null, "file-state");
  statusText.setAttribute("role", "status");
  const isDemo = snapshot?.mode === "demo";
  const path = runUrl(runId) + "/versions/" + encoded(version.id);
  const canAcquire = version.pdf_link_available ?? Boolean(version.pdf_url || version.arxiv_id || version.doi);
  let file = version.pdf;
  let message = "";

  function render() {
    actions.replaceChildren();
    const download = cachedPdfLink(file?.download_url, "primary-button");
    const direct = isDemo || download ? null : sourcePdfLink(file?.direct_pdf_url, "直达 PDF", "secondary-button");
    if (download || direct) actions.append(download || direct);
    else if (canAcquire || isDemo) {
      const acquire = button("获取 PDF", "secondary-button", async () => {
        acquire.disabled = true;
        statusText.textContent = "正在核验 PDF 版本、开放许可和直链…";
        message = "";
        try {
          file = await api(path + "/pdf?fallback=true", undefined, "POST");
          if (currentRunId === runId) refreshRun(runId, generation);
        } catch (error) {
          message = error.message;
        } finally {
          render();
        }
      });
      acquire.dataset.pdfAcquire = "";
      actions.append(acquire);
    }
    const source = externalLink(version.url || file?.source, "查看来源");
    if (source && source.href !== direct?.href) actions.append(source);
    statusText.textContent = message || (direct ? "已核验 PDF 直链" : pdfLabels[file?.status] || "");
    detail.textContent = [...new Set([
      direct ? file?.direct_pdf_license : file?.license, direct ? file?.direct_pdf_version : file?.version,
      file?.lookup_detail || file?.detail,
      file?.hash ? "SHA-256 " + file.hash : "",
    ].filter(Boolean))].join(" · ");
  }

  section.append(actions, statusText, detail);
  render();
  return section;
}

function versionView(version, runId) {
  const article = element("article", null, "version");
  const header = element("div", null, "version-header");
  const label = version.kind === "preprint" ? "预印本" : "正式出版记录";
  header.append(element("h3", [label, version.arxiv_version].filter(Boolean).join(" · ")));
  const sourceLink = externalLink(version.url, traceSource(version.provider));
  header.append(sourceLink || element("span", traceSource(version.provider), "version-meta"));
  article.append(header);
  const sourceId = version.doi ? "DOI " + version.doi : version.source_id;
  const meta = [version.citation_date || version.date || version.year, version.venue, sourceId].filter(Boolean).join(" · ");
  if (meta) article.append(element("p", meta, "version-meta"));
  if (version.authors?.length) article.append(element("p", version.authors.join("、"), "version-meta"));
  if (version.related_dois?.length) article.append(element("p", "关联 DOI " + version.related_dois.join("、"), "version-meta"));
  const classification = screeningLine(version);
  if (classification) article.append(classification);
  const bibliographic = bibliographicView(version);
  if (bibliographic) article.append(bibliographic);
  if (version.abstract) article.append(element("p", version.abstract, "abstract"));
  const provenance = provenanceView(version.provenance);
  if (provenance) article.append(provenance);
  article.append(pdfView(version, runId));
  if (snapshot?.mode !== "demo") article.append(renderLibraryView(version, runId));
  return article;
}

function renderLibraryView(version, runId) {
  return libraryView(version, runId, library.get(runId, version.id), api, library.update);
}

async function showPaper(work, acquirePdf = false, findLibrary = false) {
  const runId = currentRunId;
  selectedWorkId = work.id;
  byId("dialog-label").textContent = snapshot?.mode === "demo" ? "离线样例 · 论文详情" : "论文详情";
  byId("paper-title").textContent = work.title || "未命名论文";
  paperContent.replaceChildren(element("p", "正在读取各版本和字段出处…", "version-meta"));
  dialog.showModal();
  try {
    const [data] = await Promise.all([api(runUrl(runId) + "/works/" + encoded(work.id)), library.ready()]);
    if (!dialog.open || selectedWorkId !== work.id || currentRunId !== runId) return;
    const records = data.versions || [];
    const versions = records.map((version) => versionView({ ...version, title: version.title || work.title }, runId));
    paperContent.replaceChildren(...(versions.length ? versions : [element("p", "暂无版本记录。", "version-meta")]));
    const targetVersion = work.evidenceVersion || (acquirePdf ? work.pdf_version_id : undefined);
    if (targetVersion || acquirePdf) {
      const versionIndex = targetVersion ? records.findIndex((version) => version.id === targetVersion) : 0;
      const version = versions[versionIndex];
      if (version) {
        version.classList.add("evidence-version");
        const libraryPanel = findLibrary ? version.querySelector("[data-library-workflow]") : null;
        const target = libraryPanel?.querySelector("summary") || version;
        if (libraryPanel) libraryPanel.open = true;
        else version.tabIndex = -1;
        target.focus({ preventScroll: true });
        target.scrollIntoView({ block: "nearest" });
        if (acquirePdf) version.querySelector("[data-pdf-acquire]")?.click();
      }
    }
  } catch (error) {
    if (selectedWorkId === work.id && currentRunId === runId) {
      paperContent.replaceChildren(element("p", error.message, "error-text dialog-error"));
    }
  }
}

function resizeComposer() {
  const input = byId("topic");
  input.style.removeProperty("height");
  input.style.height = input.scrollHeight + "px";
}

byId("topic").addEventListener("input", resizeComposer);
byId("topic").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
});
form.querySelectorAll("[name=mode]").forEach((control) => control.addEventListener("change", updateMode));
sourcePickerButton.addEventListener("click", () => setSourcePicker(sourcePickerPanel.hidden));
byId("composer-source-retry").addEventListener("click", loadModelConfig);
sourcePickerPanel.addEventListener("change", ({ target }) => {
  if (target.checked) selectedSources.add(target.value);
  else selectedSources.delete(target.value);
  renderComposerSources();
});
function dismissSourcePicker({ target }) {
  if (!sourcePickerPanel.hidden && !sourcePicker.contains(target)) setSourcePicker(false);
}
document.addEventListener("pointerdown", dismissSourcePicker);
document.addEventListener("focusin", dismissSourcePicker);
window.addEventListener("resize", positionSourcePicker);
window.visualViewport?.addEventListener("resize", positionSourcePicker);
window.visualViewport?.addEventListener("scroll", positionSourcePicker);

async function startResearch(body) {
  if (pendingAction) return;
  showMessage("form-error", "");
  setSourcePicker(false);
  pendingAction = true;
  showMessage("plan-note", "正在启动研究…");
  renderWorkspace();
  try {
    const run = await api("/api/research", body);
    byId("topic").value = "";
    resizeComposer();
    selectRun(run.id, run);
    refreshHistory();
  } catch (error) {
    showMessage("form-error", error.message);
  } finally {
    showMessage("plan-note", "");
    pendingAction = false;
    renderWorkspace();
  }
}

byId("coverage-round").addEventListener("change", (event) => {
  selectedRound = event.currentTarget.value;
  renderCoverage(snapshot);
});
byId("screening-filter").addEventListener("change", ({ currentTarget }) => {
  if (!snapshot) return;
  const status = currentTarget.value;
  if (foldedWorkStatuses.includes(status)) byId("work-" + status).open = true;
  renderWorks(snapshot);
});
form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (byId("start").disabled) return;
  const request = byId("topic").value.trim();
  if (!request) return showMessage("form-error", "请输入研究需求。");
  const selection = modelConfig.sources.map(({ id }) => id).filter((id) => selectedSources.has(id));
  startResearch({ request, mode: mode(), enabled_sources: selection });
});
async function resumeResearch(event) {
  const control = event.currentTarget;
  const id = currentRunId;
  if (!id || control.disabled) return;
  control.disabled = true;
  showMessage("run-error", "");
  try {
    const path = control.id === "continue-evidence" ? `/api/research/${id}/continue-evidence` : runUrl(id) + "/resume";
    const run = await api(path, undefined, "POST");
    if (currentRunId === id) selectRun(id, run);
  } catch (error) {
    if (currentRunId === id) showMessage("run-error", error.message);
  } finally {
    control.disabled = false;
  }
}
byId("resume").addEventListener("click", resumeResearch);
byId("cnki-resume").addEventListener("click", resumeResearch);
byId("continue-evidence").addEventListener("click", resumeResearch);
byId("cnki-open-session").addEventListener("click", async (event) => {
  const control = event.currentTarget;
  const key = cnkiInteractionKey;
  control.disabled = true;
  showMessage("cnki-session-message", "正在打开独立浏览器…");
  try {
    const data = await api("/api/cnki/session", undefined, "POST");
    if (cnkiInteractionKey === key) {
      showMessage("cnki-session-message", data.message || "请在独立浏览器中处理知网登录或验证。");
    }
  } catch (error) {
    if (cnkiInteractionKey === key) showMessage("cnki-session-message", error.message);
  } finally {
    control.disabled = false;
  }
});

byId("new-research").addEventListener("click", resetResearch);
byId("history-toggle").addEventListener("click", () => placeHistory(!historyOpen, true));
byId("history-close").addEventListener("click", () => placeHistory(false, true));
byId("inspector-toggle").addEventListener("click", () => placeInspector(!inspectorOpen, true));
byId("inspector-close").addEventListener("click", () => placeInspector(false, true));
function closeMobileDrawer() {
  if (historyOpen && !historyDesktop.matches) placeHistory(false, true);
  else if (inspectorOpen && !inspectorDesktop.matches) placeInspector(false, true);
}
byId("drawer-scrim").addEventListener("click", closeMobileDrawer);
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || dialog.open || sourceWorkerDialog.open) return;
  if (!sourcePickerPanel.hidden) {
    setSourcePicker(false, true);
    return;
  }
  closeMobileDrawer();
});
historyDesktop.addEventListener("change", () => placeHistory(false));
inspectorDesktop.addEventListener("change", () => placeInspector(Boolean(snapshot && inspectorDesktop.matches)));
window.addEventListener("hashchange", syncSettingsLink);

updateMode();
renderWorkspace();
syncSettingsLink();
loadModelConfig();
const initialRun = new URL(location.href).searchParams.get("run");
if (initialRun) selectRun(initialRun, undefined, true);
refreshHistory();
