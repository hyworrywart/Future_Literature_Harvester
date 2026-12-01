export function element(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined && content !== null) node.textContent = content;
  if (className) node.className = className;
  return node;
}

export function button(label, className, handler) {
  const control = element("button", label, className);
  control.type = "button";
  control.addEventListener("click", handler);
  return control;
}

export function externalLink(value, label, page) {
  if (!value) return null;
  try {
    const url = value.startsWith("/api/runs/") ? new URL(value, location.origin) : new URL(value);
    if (!["http:", "https:"].includes(url.protocol) || url.hostname.endsWith(".invalid")) return null;
    if (page) url.hash = "page=" + page;
    const link = element("a", label);
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch {
    return null;
  }
}

export const sourceLabel = (name) => ({
  arxiv: "arXiv", crossref: "Crossref", openalex: "OpenAlex", dblp: "DBLP",
  europepmc: "Europe PMC", cnki: "中国知网", unpaywall: "Unpaywall", datacite: "DataCite", opaj: "国家科技期刊平台",
})[name] || name || "—";

const priorities = { high: "高优先级", normal: "普通优先级", low: "低优先级" };
const coverageLabels = {
  supported: "完全满足",
  partial: "部分满足",
  insufficient: "不满足",
};
export const rankingLabel = (metric) => ({ openalex_citations: "按 OpenAlex 引用次数排序" })[metric] || "按可核查影响力指标排序";
const fieldLabels = { title: "标题", abstract: "摘要", pdf: "PDF 正文", publisher: "出版方正文" };
const MAX_QUESTIONS = 8;
const MAX_CRITERIA = 8;
const MAX_EVIDENCE_CRITERIA = 6;
const MAX_PLAN_TEXT = 500;
const MAX_RANKED_PAPERS = 100;
const MAX_REQUIRED_PAPERS = 12;
const legacySources = ["arxiv", "crossref"];
const publicationTypes = {
  "journal-article": "期刊论文", "conference-paper": "会议论文", preprint: "预印本", review: "综述",
  "book-chapter": "图书章节", dissertation: "学位论文", book: "图书", report: "报告",
};

function labelled(label, control) {
  const group = element("label", null, "field");
  group.append(element("span", label), control);
  return group;
}

function checkbox(label, checked) {
  const group = element("label", null, "required-field");
  const control = element("input");
  control.type = "checkbox";
  control.checked = checked;
  group.append(control, element("span", label));
  return { group, control };
}

function textArea(value, { required = false, rows = 5 } = {}) {
  const control = element("textarea");
  control.rows = rows;
  control.value = value || "";
  control.required = required;
  control.maxLength = MAX_PLAN_TEXT;
  return control;
}

function planItemEditor(label, items, limit) {
  const group = element("div", null, "editor-item-list");
  const list = element("ul", null, "editor-item-rows");
  const entries = [];
  const add = button("添加" + label, "secondary-button compact-button", () => createEntry("").focus());

  function updateLabels() {
    entries.forEach(({ control, remove }, index) => {
      const name = label + " " + (index + 1);
      control.setAttribute("aria-label", name);
      remove.setAttribute("aria-label", "删除" + name);
    });
    add.disabled = entries.length >= limit;
    list.hidden = entries.length === 0;
  }

  function createEntry(value) {
    const row = element("li", null, "field editor-item-row");
    const control = textArea(value, { rows: 2 });
    const remove = button("删除", "secondary-button compact-button", () => {
      const index = entries.findIndex((entry) => entry.control === control);
      entries.splice(index, 1);
      row.remove();
      updateLabels();
      (entries[index]?.control || entries[index - 1]?.control || add).focus();
    });
    row.append(control, remove);
    list.append(row);
    entries.push({ control, remove });
    updateLabels();
    return control;
  }

  items.forEach(createEntry);
  updateLabels();
  group.append(list, add);
  return { group, values: () => entries.map(({ control }) => control.value.trim()).filter(Boolean) };
}

function criteriaList(label, items) {
  const group = element("div", null, "plan-scope");
  const list = element("ul", null, "plan-scope-list");
  for (const item of items) list.append(element("li", item));
  group.append(element("h3", label, "plan-label"), list);
  return group;
}

function dataLine(label, value) {
  const group = element("div", null, "plan-scope");
  group.append(element("h3", label, "plan-label"), element("p", value));
  return group;
}

function yearRange(first, last) {
  if (first && last) return first === last ? first + " 年" : first + "–" + last + " 年";
  if (first) return first + " 年起";
  if (last) return "截至 " + last + " 年";
  return "";
}

function planTimeRange(plan) {
  const { start_date: startDate, end_date: endDate, start_year: startYear, end_year: endYear } = plan;
  if (!startDate && !endDate) return yearRange(startYear, endYear);
  const start = startDate || (startYear ? `${startYear} 年` : "");
  const end = endDate || (endYear ? `${endYear} 年` : "");
  if (start && end) return `${start} 至 ${end}`;
  return start ? `${start} 起` : `截至 ${end}`;
}

function evidenceCriteria(question) {
  if (!question.criteria?.length) return null;
  const label = question.criterion_match === "any" ? "满足任意一项" : "满足全部条件";
  return criteriaList(label, question.criteria);
}

function tags(question) {
  const items = element("div", null, "question-tags");
  items.append(
    element("span", question.required ? "必答" : "补充", "tag"),
    element("span", priorities[question.priority] || priorities.normal, "tag"),
  );
  return items;
}

function clarificationRows(plan, editing) {
  const controls = [];
  const content = element("div", null, "clarification-list");
  for (const [index, item] of (plan.clarifications || []).entries()) {
    const selected = item.selected_option_id || item.default_option_id;
    if (!editing) {
      const option = item.options.find(({ id }) => id === selected);
      if (option) {
        const answer = dataLine(item.question, option.label);
        if (option.assumption && option.assumption !== option.label) {
          answer.append(element("p", option.assumption, "field-hint"));
        }
        content.append(answer);
      }
      continue;
    }
    const group = element("fieldset", null, "clarification-item");
    group.append(element("legend", item.question));
    const inputs = item.options.map((option) => {
      const control = element("input");
      control.type = "radio";
      control.name = "clarification-" + index;
      control.value = option.id;
      control.checked = option.id === selected;
      const copy = element("span", null, "clarification-copy");
      copy.append(element("strong", option.label));
      if (item.default_option_id === option.id) copy.append(element("span", "建议", "tag"));
      if (option.assumption && option.assumption !== option.label) {
        copy.append(element("span", option.assumption, "field-hint"));
      }
      const label = element("label", null, "clarification-option");
      label.append(control, copy);
      group.append(label);
      return control;
    });
    if (inputs.length) {
      controls.push({ item, inputs });
      content.append(group);
    }
  }
  return { content, controls };
}

function confirmationCard(plan, editing = false, review) {
  const card = element("section", null, "research-confirmation");
  card.append(element("h3", editing ? "确认研究范围" : "Agent 对这次需求的理解"));
  const { content, controls } = clarificationRows(plan, editing);
  if (editing) {
    card.append(element("p", controls.length ? "这些选择会影响后续检索，请按你的研究需要选择。"
      : "确认研究范围和指定文献后，就可以开始检索。", "field-hint"));
  } else {
    if (plan.goal) card.append(dataLine("要回答什么", plan.goal));
    if (plan.scope) card.append(dataLine("检索范围", plan.scope));
    const bounds = [planTimeRange(plan), ...(plan.publication_types || []).map((type) => publicationTypes[type] || type)];
    if (plan.deliverable?.kind === "ranked_papers") {
      bounds.push(`Top ${plan.deliverable.target_count} · ${rankingLabel(plan.deliverable.ranking_metric)}`);
    }
    if (plan.allow_pdf === false) bounds.push("仅题录与摘要");
    const markers = element("div", null, "confirmation-markers");
    for (const bound of bounds.filter(Boolean)) markers.append(element("span", bound, "tag"));
    if (markers.childElementCount) card.append(markers);
    if (plan.assumptions?.length) card.append(criteriaList("检索采用的假设", plan.assumptions));
  }
  if (content.childElementCount) card.append(content);
  if (review) {
    const actions = element("div", null, "confirmation-actions");
    actions.append(button("修改需求并使用计划模式", "secondary-button compact-button", review));
    card.append(actions);
  }
  return { card, controls };
}

function discoveryLanesView(lanes) {
  if (!lanes?.length) return null;
  const group = element("div", null, "plan-scope");
  const list = element("ul", null, "plan-query-list discovery-lanes");
  const languages = { zh: "中文", en: "英文" };
  for (const lane of lanes) {
    const row = element("li");
    row.append(element("strong", [lane.label, languages[lane.language]].filter(Boolean).join(" · ")));
    if (lane.query) row.append(element("code", lane.query));
    list.append(row);
  }
  group.append(element("h3", "分方向检索", "plan-label"), list);
  return group;
}

export function researchPlanView(plan, firstRoundSources, review) {
  const items = [confirmationCard(plan, false, review).card];
  const details = element("details", null, "plan-disclosure");
  const criteria = element("div", null, "plan-criteria");
  if (firstRoundSources?.length) criteria.append(dataLine("首轮检索来源", firstRoundSources.map(sourceLabel).join("、")));
  else if (plan.required_sources?.length) criteria.append(dataLine("必检来源", plan.required_sources.map(sourceLabel).join("、")));
  for (const [key, label] of [
    ["inclusion", "纳入条件"], ["exclusion", "排除条件"],
  ]) {
    if (plan[key]?.length) criteria.append(criteriaList(label, plan[key]));
  }
  if (plan.questions?.length) {
    const group = element("div", null, "plan-scope");
    const questions = element("ol", null, "plan-questions");
    for (const question of plan.questions) {
      const row = element("li");
      row.append(
        element("strong", question.question),
        tags(question),
        element("p", "预期证据 · " + question.expected_evidence),
      );
      const checks = evidenceCriteria(question);
      if (checks) row.append(checks);
      questions.append(row);
    }
    group.append(element("h3", "研究子问题", "plan-label"), questions);
    criteria.append(group);
  }
  const lanes = discoveryLanesView(plan.discovery_lanes);
  if (lanes) criteria.append(lanes);
  if (criteria.childElementCount) {
    details.append(element("summary", "筛选条件与研究子问题"), criteria);
    items.push(details);
  }
  return items;
}

function requiredPaperEditor(papers, yearField) {
  const panel = element("section", null, "required-paper-editor");
  const heading = element("header", null, "required-paper-heading");
  const rows = element("div", null, "editor-questions");
  const entries = [];
  const add = button("添加文献", "secondary-button compact-button", () => {
    const entry = createEntry();
    entry.row.open = true;
    entry.title.focus();
  });
  function textInput(value, placeholder) {
    const input = element("input");
    input.type = "text";
    input.maxLength = MAX_PLAN_TEXT;
    input.value = value || "";
    input.placeholder = placeholder;
    return input;
  }
  function createEntry(paper = {}) {
    const row = element("details", null, "required-paper-fields");
    const summary = element("summary");
    const fields = element("div", null, "required-paper-fields-body");
    const label = textInput(paper.label, "例如 Goodman-Bacon (2021)");
    const title = textInput(paper.title);
    const authors = textInput((paper.authors || []).join("；"), "多位作者用分号分隔");
    const year = yearField(paper.year);
    year.placeholder = "未知可留空";
    const doi = textInput(paper.doi, "可粘贴 DOI 或 doi.org 链接");
    const identity = element("div", null, "editor-grid");
    const actions = element("div", null, "editor-question-actions");
    const entry = { id: paper.id, row, label, title, authors, year, doi };
    const rename = () => {
      summary.textContent = label.value.trim() || title.value.trim() || authors.value.trim() || doi.value.trim() || "新指定文献";
    };
    for (const input of [label, title, authors, doi]) input.addEventListener("input", rename);
    rename();
    identity.append(labelled("作者", authors), labelled("年份", year));
    actions.append(button("移除", "secondary-button compact-button", () => {
      entries.splice(entries.indexOf(entry), 1);
      row.remove();
      add.disabled = false;
      add.focus();
    }));
    fields.append(labelled("文献题名", title), identity, labelled("DOI", doi), labelled("显示名称", label), actions);
    row.append(summary, fields);
    rows.append(row);
    entries.push(entry);
    add.disabled = entries.length >= MAX_REQUIRED_PAPERS;
    return entry;
  }
  heading.append(element("h3", "必查文献"), add);
  panel.append(heading, element("p", "可以填写题名、作者和年份，也可以直接填写已知 DOI。", "field-hint"), rows);
  papers.forEach(createEntry);
  return { panel, entries };
}

export function renderResearchEditor(form, run, commit) {
  const { planning } = run;
  const { card, controls: clarifications } = confirmationCard(planning, true);
  const goal = textArea(planning.goal, { required: true });
  const scope = textArea(planning.scope, { required: true });
  const notes = [
    ["inclusion", "纳入条件"], ["exclusion", "排除条件"], ["assumptions", "研究假设"],
  ].map(([key, label]) => {
    const section = element("section", null, "editor-item-section");
    const items = planItemEditor(label, planning[key] || [], MAX_CRITERIA);
    section.append(element("h4", label, "plan-label"), items.group);
    return { key, section, values: items.values };
  });
  const years = element("div", null, "editor-grid");
  const year = (value) => {
    const control = element("input");
    control.type = "number";
    control.min = "1900";
    control.max = String(new Date().getFullYear());
    control.value = value ?? "";
    control.placeholder = "不限";
    return control;
  };
  const start = year(planning.start_year);
  const end = year(planning.end_year);
  const { panel: requiredPapers, entries: paperEntries } = requiredPaperEditor(planning.required_papers || [], year);
  const date = (value, yearField) => {
    const control = element("input");
    control.type = "date";
    control.min = "1900-01-01";
    control.value = value || "";
    const syncYear = () => {
      yearField.disabled = Boolean(control.value);
      if (control.value) yearField.value = control.value.slice(0, 4);
    };
    syncYear();
    control.addEventListener("input", syncYear);
    return control;
  };
  const startDate = date(planning.start_date, start);
  const endDate = date(planning.end_date, end);
  years.append(labelled("起始日期", startDate), labelled("结束日期", endDate),
    labelled("起始年份", start), labelled("结束年份", end));
  const yearDetails = element("details", null, "editor-range");
  yearDetails.open = Boolean(planning.start_year || planning.end_year || planning.start_date || planning.end_date);
  yearDetails.append(element("summary", "发表时间范围（可选）"), years);

  const ranked = checkbox("生成按影响力排序的文献清单", planning.deliverable?.kind === "ranked_papers");
  const target = element("input");
  target.type = "number";
  target.min = "1";
  target.max = String(MAX_RANKED_PAPERS);
  target.value = planning.deliverable?.target_count ?? "";
  target.required = true;
  const targetField = labelled("清单篇数", target);
  const rankingDetails = element("details", null, "editor-range");
  const rankingFields = element("div", null, "editor-grid");
  const syncGoal = () => {
    target.disabled = targetField.hidden = !ranked.control.checked;
  };
  syncGoal();
  ranked.control.addEventListener("change", syncGoal);
  rankingDetails.open = ranked.control.checked;
  rankingFields.append(ranked.group, targetField);
  rankingDetails.append(element("summary", "排序清单（可选）"), rankingFields,
    element("p", rankingLabel("openalex_citations"), "field-hint editor-ranking-note"));

  const typesDetails = element("details", null, "editor-range");
  const typesFields = element("div", null, "editor-grid editor-types");
  const selectedTypes = new Set(planning.publication_types || []);
  const types = Array.from(new Set([...Object.keys(publicationTypes), ...selectedTypes]), (value) => ({
    value, ...checkbox(publicationTypes[value] || value, selectedTypes.has(value)),
  }));
  typesFields.append(...types.map(({ group }) => group));
  typesDetails.open = Boolean(selectedTypes.size);
  typesDetails.append(element("summary", "文献类型（可选）"), typesFields);
  const limits = element("fieldset", null, "editor-constraints");
  const sources = run.enabled_sources?.length ? run.enabled_sources : legacySources;
  const fixedFirstRound = Boolean(run.search_all_selected_sources);
  const requiredSources = fixedFirstRound ? [] : sources.map((id) => {
    const fixed = id === "cnki";
    const label = "必检 " + sourceLabel(id) + (fixed ? " · 来自设置" : "");
    const { group, control } = checkbox(label, fixed || (planning.required_sources || []).includes(id));
    control.disabled = fixed;
    return { id, group, control };
  });
  const pdfAccess = checkbox("允许读取开放 PDF", planning.allow_pdf !== false);
  limits.append(element("legend", "检索约束", "plan-label"));
  if (fixedFirstRound) {
    limits.append(element("p", "首轮检索来源 · " + sources.map(sourceLabel).join("、"), "field-hint editor-source-summary"));
  }
  limits.append(...requiredSources.map(({ group }) => group), pdfAccess.group);

  const head = element("div", null, "editor-question-heading");
  const wrapper = element("div", null, "editor-questions");
  const entries = [];
  const makeEntry = (value = {}) => {
    const question = textArea(value.question, { required: true });
    const expected = textArea(value.expected_evidence, { required: true });
    const criteria = planItemEditor("证据条件", value.criteria || [], MAX_EVIDENCE_CRITERIA);
    const matching = element("select");
    matching.add(new Option("满足全部条件", "all"));
    matching.add(new Option("满足任意一项", "any"));
    matching.value = value.criterion_match || "all";
    const priority = element("select");
    for (const [key, label] of Object.entries(priorities)) priority.add(new Option(label, key));
    priority.value = value.priority || "normal";
    const { group: flag, control: required } = checkbox("必答", value.required ?? true);

    const entry = { id: value.id, question, expected, criteria, matching, priority, required };
    const panel = element("fieldset", null, "editor-question");
    entry.panel = panel;
    entry.legend = element("legend");
    const controls = element("div", null, "editor-grid");
    controls.append(labelled("优先级", priority), flag);
    const actions = element("div", null, "editor-question-actions");
    function move(change) {
      const position = entries.indexOf(entry);
      const [moved] = entries.splice(position, 1);
      entries.splice(position + change, 0, moved);
      redraw(entry.question);
    }
    entry.up = button("上移", "secondary-button compact-button", () => move(-1));
    entry.down = button("下移", "secondary-button compact-button", () => move(1));
    actions.append(entry.up, entry.down, button("删除", "secondary-button compact-button", () => {
      const index = entries.indexOf(entry);
      entries.splice(index, 1);
      redraw(entries[Math.min(index, entries.length - 1)]?.question || add);
    }));
    const checks = element("details", null, "editor-range");
    checks.open = Boolean(value.criteria?.length);
    checks.append(element("summary", "证据条件（可选）"), criteria.group, labelled("判断方式", matching));
    panel.append(entry.legend, labelled("研究问题", question), labelled("预期证据", expected), checks, controls, actions);
    return entry;
  };
  const redraw = (focus) => {
    const panels = entries.map((entry, index) => {
      entry.legend.textContent = "子问题 " + (index + 1);
      entry.up.disabled = index === 0;
      entry.down.disabled = index === entries.length - 1;
      return entry.panel;
    });
    wrapper.replaceChildren(...panels);
    add.disabled = entries.length >= MAX_QUESTIONS;
    focus?.focus();
  };
  for (const question of planning.questions || []) entries.push(makeEntry(question));
  const add = button("添加子问题", "secondary-button", () => {
    const entry = makeEntry();
    entries.push(entry);
    redraw(entry.question);
  });
  head.append(element("h3", "研究子问题", "plan-label"), add);
  redraw();

  const status = element("p", "", "field-hint");
  status.setAttribute("role", "status");
  const error = element("p", "", "error-text");
  error.setAttribute("role", "alert");
  error.hidden = true;
  const actions = element("div", null, "form-actions");
  const save = button("保存计划", "secondary-button", () => send(false));
  const confirm = element("button", "确认并开始研究", "primary-button");
  confirm.type = "submit";
  actions.append(status, save, confirm);
  const lock = element("fieldset", null, "editor-state");
  const advanced = element("details", null, "plan-disclosure editor-advanced");
  const constraints = element("div", null, "plan-criteria");
  constraints.append(yearDetails, rankingDetails, typesDetails, limits,
    ...notes.map(({ section }) => section),
    head, wrapper);
  const lanes = discoveryLanesView(planning.discovery_lanes);
  if (lanes) constraints.append(lanes);
  advanced.append(element("summary", "编辑筛选条件和研究子问题"), constraints);
  lock.append(card, labelled("研究目标", goal), labelled("研究范围", scope), requiredPapers, advanced, actions, error);
  lock.addEventListener("invalid", ({ target }) => {
    for (let details = target.closest("details"); details; details = details.parentElement?.closest("details")) details.open = true;
  }, true);
  form.replaceChildren(lock);
  let busy = false;

  async function send(launch) {
    if (busy || !form.reportValidity()) return;
    error.hidden = true;
    const startYear = start.valueAsNumber || null;
    const endYear = end.valueAsNumber || null;
    const earliest = startDate.value || (startYear && `${startYear}-01-01`);
    const latest = endDate.value || (endYear && `${endYear}-12-31`);
    if (earliest && latest && earliest > latest) {
      error.textContent = "结束时间须大于等于起始时间。";
      error.hidden = false;
      return;
    }
    if (!entries.length) {
      error.textContent = "请添加至少一个子问题。";
      error.hidden = false;
      advanced.open = true;
      return;
    }
    const plan = {
      goal: goal.value.trim(), scope: scope.value.trim(), start_year: startYear, end_year: endYear,
      start_date: startDate.value || null, end_date: endDate.value || null,
      deliverable: ranked.control.checked ? {
        kind: "ranked_papers", target_count: target.valueAsNumber, ranking_metric: "openalex_citations",
      } : null,
      publication_types: types.filter(({ control }) => control.checked).map(({ value }) => value),
      required_sources: fixedFirstRound ? planning.required_sources || [] : requiredSources.filter(({ control }) => control.checked).map(({ id }) => id),
      allow_pdf: pdfAccess.control.checked,
    };
    if (planning.discovery_lanes) plan.discovery_lanes = planning.discovery_lanes;
    if (planning.clarifications) {
      plan.clarifications = clarifications.map(({ item, inputs }) => ({ ...item,
        selected_option_id: inputs.find(({ checked }) => checked)?.value || null }));
      const unresolved = clarifications.find(({ inputs }) => !inputs.some(({ checked }) => checked));
      if (launch && unresolved) {
        error.textContent = "请选择每个研究范围问题的一个选项。";
        error.hidden = false;
        unresolved.inputs[0].focus();
        return;
      }
    }
    if (planning.required_papers || paperEntries.length) {
      plan.required_papers = paperEntries.map(({ id, label, title, authors, year, doi }) => {
        const names = authors.value.split(/[；;、]/).map((name) => name.trim()).filter(Boolean);
        const publicationYear = year.valueAsNumber || null;
        const fallback = title.value.trim() || [names[0], publicationYear].filter(Boolean).join(" · ") || doi.value.trim();
        return { id, label: label.value.trim() || fallback, title: title.value.trim() || null,
          authors: names, year: publicationYear, doi: doi.value.trim() || null };
      });
      const badPaper = plan.required_papers.findIndex(({ title, authors, doi }) => !title && !authors.length && !doi);
      if (badPaper !== -1) {
        error.textContent = "请填写必查文献的题名、作者或 DOI。";
        error.hidden = false;
        paperEntries[badPaper].row.open = true;
        paperEntries[badPaper].title.focus();
        return;
      }
    }
    if (plan.publication_types.length > MAX_CRITERIA) {
      error.textContent = "最多可选 8 类文献。";
      error.hidden = false;
      return;
    }
    for (const { key, values } of notes) {
      plan[key] = values();
      if (plan[key].length > MAX_CRITERIA || plan[key].some((value) => value.length > MAX_PLAN_TEXT)) {
        error.textContent = "每类条件或假设最多 8 条，每条最多 500 字。";
        error.hidden = false;
        return;
      }
    }
    plan.questions = entries.map(({ id, question, expected, criteria, matching, priority, required }) => ({
      id, question: question.value.trim(), expected_evidence: expected.value.trim(),
      criteria: criteria.values(), criterion_match: matching.value,
      priority: priority.value, required: required.checked,
    }));
    if (plan.questions.some(({ criteria }) => criteria.length > MAX_EVIDENCE_CRITERIA || criteria.some((value) => value.length > MAX_PLAN_TEXT))) {
      error.textContent = "每个子问题最多 6 项证据条件，每项最多 500 字。";
      error.hidden = false;
      return;
    }
    if (!plan.goal || !plan.scope || plan.questions.some((item) => !item.question || !item.expected_evidence)) {
      error.textContent = "请填写研究目标、研究范围及各子问题的预期证据。";
      error.hidden = false;
      return;
    }
    lock.disabled = true;
    busy = true;
    status.textContent = launch ? "正在确认计划…" : "正在保存…";
    try {
      await commit(run, plan, launch);
    } catch (problem) {
      error.textContent = problem.message;
      error.hidden = false;
    } finally {
      status.textContent = "";
      lock.disabled = false;
      busy = false;
    }
  }
  form.onsubmit = (event) => {
    event.preventDefault();
    send(true);
  };
}

function evidenceItem(fact, openPaper) {
  const item = element("li");
  const heading = element("div", null, "evidence-heading");
  const title = fact.title || "文献题录";
  if (fact.work_id) {
    const link = button(title, "paper-link", () => openPaper({ id: fact.work_id, title, evidenceVersion: fact.version_id }));
    link.setAttribute("aria-haspopup", "dialog");
    heading.append(link);
  } else {
    heading.append(element("strong", title));
  }
  const from = [fieldLabels[fact.field], fact.section, fact.page ? "第 " + fact.page + " 页" : ""].filter(Boolean).join(" · ");
  if (from) heading.append(element("span", from));
  item.append(heading);
  if (fact.quote) item.append(element("blockquote", fact.quote));
  const links = element("div", null, "evidence-links");
  const source = externalLink(fact.url, "来源");
  const pdf = externalLink(fact.viewer_url || fact.pdf_url, fact.page ? "查看 PDF 第 " + fact.page + " 页" : "查看 PDF", fact.page);
  if (source) links.append(source);
  if (pdf) links.append(pdf);
  if (links.childElementCount) item.append(links);
  return item;
}

export function researchQuestionCards(questions, openPaper, openQuestions, questionNumbers) {
  const list = element("ol", null, "question-map");
  list.setAttribute("role", "list");
  for (const [index, question] of questions.entries()) {
    const row = element("li");
    row.dataset.status = question.status || "";
    const top = element("div", null, "question-map-top");
    const title = element("h3");
    const number = questionNumbers?.get(question.id) ?? "E" + (index + 1);
    title.append(element("span", number, "question-index"), element("span", question.question));
    top.append(title);
    if (coverageLabels[question.status]) top.append(element("span", coverageLabels[question.status], "tag question-status"));
    const flags = tags(question);
    if (question.status === "conflict") flags.append(element("span", "证据冲突", "tag question-conflict"));
    if (!coverageLabels[question.status] && question.status !== "conflict") flags.append(element("span", "尚未检索", "tag"));
    if (["unavailable", "invalidated"].includes(question.verification)) flags.append(element("span", "证据待核验", "tag"));
    row.append(top, flags);
    if (question.expected_evidence) row.append(element("p", "预期证据 · " + question.expected_evidence, "question-expected"));
    const checks = evidenceCriteria(question);
    if (checks) row.append(checks);
    if (question.gap) row.append(element("p", "缺口 · " + question.gap, "question-gap"));
    if (question.reason) row.append(element("p", "判断依据 · " + question.reason, "question-reason"));

    const evidence = question.evidence || [];
    if (evidence.length) {
      const disclosure = element("details", null, "question-evidence");
      const records = element("ul");
      disclosure.open = openQuestions.has(question.id);
      disclosure.dataset.question = question.id;
      const label = question.status === "insufficient" ? "查看相关引文" : "查看证据";
      disclosure.append(element("summary", label + " · " + (question.count ?? evidence.length) + " 篇作品"));
      for (const fact of evidence) records.append(evidenceItem(fact, openPaper));
      disclosure.append(records);
      row.append(disclosure);
    }
    list.append(row);
  }
  return list;
}

export function researchDistribution(rows, sources = false) {
  const details = element("details", null, "coverage-disclosure");
  details.dataset.breakdown = sources ? "sources" : "years";
  details.append(element("summary", sources ? "来源分布" : "年份分布"));
  if (sources) details.append(element("p", "各来源内按作品去重，同一作品可以计入不同来源。"));

  const table = element("table", null, "breakdown-table");
  const head = element("thead");
  const columns = element("tr");
  for (const label of [sources ? "来源" : "年份", "作品数"]) {
    const cell = element("th", label);
    cell.scope = "col";
    columns.append(cell);
  }
  head.append(columns);
  const body = element("tbody");
  const totals = new Map();
  if (sources) {
    for (const row of rows) {
      for (const [provider, count] of Object.entries(row.sources || {})) {
        totals.set(provider, (totals.get(provider) || 0) + count);
      }
    }
  }
  const records = sources
    ? Array.from(totals, ([provider, count]) => [sourceLabel(provider), count])
    : rows.map(({ year, count }) => [year ?? "年份未知", count]);
  for (const [label, count] of records) {
    const line = element("tr");
    const title = element("th", label);
    title.scope = "row";
    line.append(title, element("td", count));
    body.append(line);
  }
  table.append(head, body);
  details.append(table);
  return details;
}

export function actionLabel(action) {
  const labels = { search: "检索题录", search_batch: "并行检索与初筛", paginate: "继续翻页", read_pdf: "读取开放 PDF",
    read_publisher: "核读出版方页面", add_references: "补录论文出处",
    check_impact: "核查影响力指标", replan: "调整检索计划", finish: "结束研究" };
  return labels[action?.type] || "";
}

function lookupPurpose(action, lanes = []) {
  if (action.required_paper_label) return `查找必查文献 · ${action.required_paper_label}`;
  if (action.citation_direction === "references" || action.citation_direction === "citing") {
    const direction = action.citation_direction === "references" ? "追查参考文献" : "追查引用它的论文";
    return [direction, action.citation_seed_title].filter(Boolean).join(" · ");
  }
  if (action.lane_id) {
    const lane = lanes.find(({ id }) => id === action.lane_id);
    return lane?.label ? `按方向补查 · ${lane.label}` : "按方向补查";
  }
  return "";
}

const workerStatuses = {
  waiting: "待调度", queued: "排队中", searching: "检索中", screening: "初筛中",
  complete: "已完成", failed: "检索失败", paused: "已暂停", skipped: "未执行",
};
const workerScreening = { included: "纳入", excluded: "排除", uncertain: "待核实" };

function workerStatusLabel(status, active) {
  return status === "waiting" && !active ? "未调度" : workerStatuses[status] || "等待更新";
}

function workerTask(entry, active, openPaper) {
  const { round_number: round, task = {}, status, count, detail, candidates = [], screenings = [] } = entry;
  const row = element("li");
  const meta = [
    round ? "第 " + round + " 轮" : "",
    task.type === "paginate" ? "翻页" : "",
    workerStatusLabel(status, active),
    Number.isInteger(count) ? count + " 条题录" : "",
  ].filter(Boolean).join(" · ");
  row.append(element("p", meta, "source-worker-task-title"));
  const purpose = lookupPurpose(task);
  if (purpose) row.append(element("p", purpose, "source-worker-task-note"));
  const years = yearRange(task.start_year ?? task.start, task.end_year ?? task.end);
  if (years) row.append(element("p", years, "source-worker-task-note"));
  if (task.query) row.append(element("code", task.query, "source-worker-query"));
  for (const note of new Set([detail, entry.judgment_detail].filter(Boolean))) {
    row.append(element("p", note, "source-worker-task-note"));
  }
  const papers = new Map(candidates.map((candidate) => [candidate.version_id, candidate]));
  for (const screening of screenings) {
    const id = screening.version_id;
    papers.set(id, { ...papers.get(id), ...screening });
  }
  if (papers.size) {
    const judgments = element("ul", null, "source-worker-judgments");
    for (const { version_id, work_id, title, decision, status: screeningStatus, reason } of papers.values()) {
      const item = element("li");
      const head = element("div", null, "source-worker-judgment-title");
      const classification = decision || screeningStatus;
      if (work_id) {
        const link = button(title || "查看论文", "paper-link", () => openPaper({ id: work_id, title, evidenceVersion: version_id }));
        link.setAttribute("aria-haspopup", "dialog");
        head.append(link);
      } else {
        head.append(element("strong", title || "文献题录"));
      }
      const label = workerScreening[classification] || (status === "screening" ? "待初筛" : "");
      if (label) {
        const badge = element("span", label, "tag screening-label");
        badge.dataset.status = classification || "";
        head.append(badge);
      }
      item.append(head);
      if (reason) item.append(element("p", reason, "source-worker-task-note"));
      judgments.append(item);
    }
    const label = entry.judgment_by === "controller" ? "主 Agent 筛选" : "来源初筛";
    row.append(element("p", screenings.length ? label : "候选题录", "source-worker-task-title"), judgments);
  }
  return row;
}

export function createSourceWorkers(panel, dialog, openPaper) {
  const list = panel.querySelector(".source-worker-list");
  const title = dialog.querySelector("h2");
  const body = dialog.querySelector(".source-worker-body");
  const dialogStatus = dialog.querySelector(".source-worker-status");
  const dialogCount = dialog.querySelector(".source-worker-count");
  const rows = new Map();
  function countLabel({ usage, tasks }) {
    if (usage) return usage.used + " / " + usage.budget + " 次题录请求";
    return tasks.length ? tasks.length + " 项检索任务" : "暂无检索任务";
  }
  let runId;
  let selectedProvider;
  let detailSnapshot;
  let pressOnBackdrop = false;

  function isBackdrop(event) {
    if (event.target !== dialog) return false;
    const bounds = dialog.getBoundingClientRect();
    return event.clientX < bounds.left || event.clientX >= bounds.right
      || event.clientY < bounds.top || event.clientY >= bounds.bottom;
  }

  dialog.addEventListener("pointerdown", (event) => { pressOnBackdrop = isBackdrop(event); });
  dialog.addEventListener("click", (event) => {
    if (pressOnBackdrop && isBackdrop(event)) dialog.close();
    pressOnBackdrop = false;
  });

  function renderDetail(worker, active) {
    const { provider, status, tasks, usage } = worker;
    const changed = JSON.stringify([provider, status, active, tasks, usage]);
    if (detailSnapshot === changed) return;
    detailSnapshot = changed;
    title.textContent = sourceLabel(provider);
    dialogStatus.dataset.status = status || "";
    dialogStatus.textContent = workerStatusLabel(status, active);
    dialogCount.textContent = countLabel(worker);
    if (!tasks.length) {
      body.replaceChildren(element("p", active ? "等待主 Agent 调度此来源。" : "本次研究未检索此来源。"));
      return;
    }
    const taskList = element("ol", null, "source-worker-tasks");
    taskList.append(...[...tasks].reverse().map((entry) => workerTask(entry, active, openPaper)));
    body.replaceChildren(taskList);
  }

  return (run) => {
    if (runId !== run?.id) {
      if (dialog.open) dialog.close();
      runId = run?.id;
      selectedProvider = undefined;
      rows.clear();
      list.replaceChildren();
    }
    const workers = run?.source_workers || [];
    const active = ["queued", "running", "interrupted"].includes(run?.status);
    panel.hidden = !workers.length;
    for (const worker of workers) {
      const { provider, status } = worker;
      let row = rows.get(provider);
      if (!row) {
        const item = element("li");
        const control = button(null, "source-worker", () => {
          selectedProvider = provider;
          renderDetail(row.worker, row.active);
          dialog.showModal();
          body.scrollTop = 0;
        });
        control.setAttribute("aria-haspopup", "dialog");
        control.setAttribute("aria-controls", dialog.id);
        const mark = element("span", null, "source-worker-mark");
        mark.setAttribute("aria-hidden", "true");
        const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        icon.setAttribute("class", "icon");
        const use = document.createElementNS(icon.namespaceURI, "use");
        use.setAttribute("href", "#icon-sources");
        icon.append(use);
        mark.append(icon);
        const statusLabel = element("span", null, "source-worker-status");
        const taskCount = element("span", null, "source-worker-count");
        control.append(mark, element("strong", sourceLabel(provider), "source-worker-name"), statusLabel, taskCount);
        item.append(control);
        list.append(item);
        row = { item, statusLabel, taskCount };
        rows.set(provider, row);
      }
      const statusText = workerStatusLabel(status, active);
      row.worker = { ...worker, tasks: worker.tasks || [], usage: run.source_request_usage?.[provider] };
      const countText = countLabel(row.worker);
      row.active = active;
      row.statusLabel.dataset.status = status || "";
      if (row.statusLabel.textContent !== statusText) row.statusLabel.textContent = statusText;
      if (row.taskCount.textContent !== countText) row.taskCount.textContent = countText;
      if (dialog.open && selectedProvider === provider) renderDetail(row.worker, active);
    }
    const providers = new Set(workers.map(({ provider }) => provider));
    for (const [provider, row] of rows) {
      if (providers.has(provider)) continue;
      if (dialog.open && selectedProvider === provider) dialog.close();
      row.item.remove();
      rows.delete(provider);
    }
  };
}

const pdfReadLabels = {
  pending: "核读中", indexed: "已建立页索引", read: "已核读", unavailable: "正文不可用", failed: "核读失败",
};

function renderParallelPdfReads(reads, questionNumbers) {
  const section = element("div", null, "trace-pdf-reads");
  section.append(element("strong", "并行核读开放 PDF", "trace-pdf-heading"));
  for (const read of reads) {
    const entry = element("div", null, "trace-pdf-entry");
    const line = element("div", null, "trace-pdf-line");
    const statusLabel = read.status === "read" && read.search_method === "keyword"
      ? "关键词命中" : pdfReadLabels[read.status] || "等待更新";
    const status = element("span", statusLabel, "tag trace-pdf-status");
    status.dataset.status = read.status || "";
    const questions = (read.question_ids || []).map((id) => questionNumbers.get(id)).filter(Boolean);
    const pages = read.read_pages?.length ? "第 " + read.read_pages.join("、") + " 页" : "";
    line.append(element("span", read.title || "论文 " + read.version_id), status);
    if (questions.length) line.append(element("span", questions.join("、"), "trace-coverage-chip"));
    if (pages) line.append(element("span", pages, "trace-pdf-pages"));
    entry.append(line);
    if (read.reason) entry.append(element("p", read.reason, "trace-reason"));
    section.append(entry);
  }
  return section;
}

function renderResearchRound(item, run, decision, showRound, questionNumbers) {
  item.replaceChildren();
  item.dataset.status = decision.result?.status || decision.status || "";
  const heading = element("div", null, "trace-top");
  const action = decision.action || {};
  heading.append(
    element("strong", "第 " + decision.number + " 轮"),
    element("span", lookupPurpose(action, run.planning?.discovery_lanes) || actionLabel(action)),
    element("span", decision.status === "pending" ? "处理中" : ""),
  );
  if (Array.isArray(decision.coverage)) heading.append(button("查看覆盖快照", "quiet-button", () => showRound(decision.id)));
  item.append(heading);
  if (decision.observation?.summary) item.append(element("p", "观测 · " + decision.observation.summary, "trace-reason"));
  if (decision.reason) {
    const origin = decision.origin || (run.mode === "demo" ? "demo" : run.model ? "deepseek" : "");
    const judge = origin === "deepseek" ? "DeepSeek 判断" : origin === "demo" ? "演示判断"
      : origin === "system" || origin === "fallback" ? "系统判断" : "判断";
    item.append(element("p", judge + " · " + decision.reason, "trace-reason trace-judgment"));
  }
  const dropped = (decision.citation_issues || []).reduce((total, issue) => total + issue.dropped, 0);
  if (dropped > 0) item.append(element("p", `证据核查 · 已略过 ${dropped} 条无法核实的引文`, "trace-reason"));
  const rejectedTasks = decision.dropped_batch_tasks || [];
  if (rejectedTasks.length) {
    item.append(element("p", `动作校验 · 批量检索的第 ${rejectedTasks.join("、")} 项格式无效，未发送请求`, "trace-reason"));
  }
  const years = yearRange(action.start_year, action.end_year);
  const query = action.type === "search_batch" ? (action.tasks || []).map((step) => sourceLabel(step.provider)).join("、")
    : [action.provider ? sourceLabel(action.provider) : "", years, action.query].filter(Boolean).join(" · ");
  if (decision.proposed_action?.type === "finish" && action.type !== "finish") {
    item.append(element("p", "原拟收尾 · 补做核查或检索后再定", "trace-query"));
  }
  if (query) item.append(element("p", "执行 · " + query, "trace-query"));
  if (["read_pdf", "read_publisher"].includes(action.type) && action.version_id) {
    const detail = action.search_terms?.length ? "全文关键词定位 · " + action.search_terms.join("、")
      : action.pages?.length ? `按页补读 · 第 ${action.pages.join("、")} 页` : "";
    item.append(element("p", `执行 · 读取版本 ${action.version_id}${detail ? " · " + detail : ""}`, "trace-query"));
  }
  if (action.type === "check_impact" && action.target_count) {
    item.append(element("p", `执行 · 核查 ${action.target_count} 篇候选的影响力数据`, "trace-query"));
  }
  for (const blocked of decision.result?.blocked_queries || []) {
    item.append(element("p", "已拦截 · " + sourceLabel(blocked.provider) + " · " + blocked.query, "trace-query"));
  }
  const blockedPdf = decision.result?.blocked_pdf;
  if (blockedPdf) {
    const pages = blockedPdf.pages?.length ? " · 第 " + blockedPdf.pages.join("、") + " 页" : " · 全文定位";
    item.append(element("p", "已拦截 · PDF 版本 " + blockedPdf.version_id + pages, "trace-query"));
  }
  if (decision.result?.summary) item.append(element("p", "结果 · " + decision.result.summary, "trace-reason"));
  if (decision.pdf_reads?.length) item.append(renderParallelPdfReads(decision.pdf_reads, questionNumbers));
}

export function createResearchTrail(list, showRound) {
  const first = element("li", null, "research-round");
  const latest = element("li", null, "research-round");
  const history = element("li", null, "trace-round-history");
  const disclosure = element("details");
  const summary = element("summary");
  const middle = element("ol");
  disclosure.append(summary, middle);
  history.append(disclosure);
  list.append(first, history, latest);

  let runId;
  const snapshots = new WeakMap();
  function updateRound(item, run, round, questionNumbers) {
    const revision = JSON.stringify([run.id, round.id, round.status, round.result?.status, round.result?.summary, round.pdf_reads]);
    if (snapshots.get(item) === revision) return;
    snapshots.set(item, revision);
    renderResearchRound(item, run, round, showRound, questionNumbers);
  }

  return (run) => {
    if (runId !== run?.id) {
      runId = run?.id;
      disclosure.open = false;
      middle.replaceChildren();
    }
    const rounds = run?.workflow === "research" ? run.decisions || [] : [];
    list.hidden = !rounds.length;
    if (!rounds.length) return false;

    const questionIds = new Set([...(run.planning?.questions || []), ...(run.socm?.coverage?.questions || [])].map(({ id }) => id));
    const questionNumbers = new Map(Array.from(questionIds, (id, index) => [id, "E" + (index + 1)]));
    updateRound(first, run, rounds[0], questionNumbers);
    latest.hidden = rounds.length === 1;
    if (!latest.hidden) updateRound(latest, run, rounds.at(-1), questionNumbers);

    const middleCount = Math.max(0, rounds.length - 2);
    history.hidden = !middleCount;
    if (middleCount !== middle.childElementCount) {
      summary.textContent = "中间 " + middleCount + " 轮";
      while (middle.childElementCount > middleCount) middle.lastElementChild.remove();
      for (let index = middle.childElementCount; index < middleCount; index += 1) {
        middle.append(element("li", null, "research-round"));
      }
    }
    for (let index = 0; index < middleCount; index += 1) {
      updateRound(middle.children[index], run, rounds[index + 1], questionNumbers);
    }
    return true;
  };
}
