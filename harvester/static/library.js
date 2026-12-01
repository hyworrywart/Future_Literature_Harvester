import { button, element, externalLink } from "./research.js";

const providers = {
  cnki: { label: "中国知网", destination: "知网校外入口", url: "https://fsso.cnki.net/" },
  wanfang: { label: "万方数据", destination: "人大万方馆藏", url: "https://libproxy.ruc.edu.cn/ermsClient/eresourceInfo.do?rid=84" },
};
const rucCnki = "https://libproxy.ruc.edu.cn/ermsClient/eresourceInfo.do?rid=114";
const statuses = {
  pending: "待下载",
  needs_login: "需重新登录",
  unavailable: "馆藏未取得",
  imported: "已导入",
};
const cnkiInteractions = new Set(["cnki_login", "cnki_unconfirmed", "cnki_verification", "cnki_browser"]);
const runPath = (id) => "/api/runs/" + encodeURIComponent(id);
const recordPath = (runId, versionId) => runPath(runId) + "/versions/" + encodeURIComponent(versionId) + "/library";

function statusLabel(status) {
  const tag = element("span", statuses[status] || "未加入", "library-status");
  tag.dataset.status = status || "";
  return tag;
}

const attachmentPath = (runId, item) => item.download_url || recordPath(runId, item.version_id) + "/pdf";

export function libraryDownloadLink(runId, item, label, className) {
  const download = element("a", label, className);
  download.href = attachmentPath(runId, item) + "?view=false";
  download.download = item.filename || "";
  return download;
}

function attachmentLinks(runId, item) {
  const view = externalLink(attachmentPath(runId, item), "打开本地 PDF");
  view.className = "secondary-button compact-button";
  return [view, libraryDownloadLink(runId, item, "下载 PDF", "secondary-button compact-button")];
}

export function createLibraryState({ api, onChange }) {
  let runId = null;
  let selection = 0;
  let items = new Map();
  let loading = Promise.resolve();

  function select(id) {
    runId = id;
    const revision = ++selection;
    items = new Map();
    loading = id ? api(runPath(id) + "/library").then((data) => {
      if (revision !== selection) return;
      items = new Map((data.items || []).map((item) => [item.version_id, item]));
      onChange?.(id);
    }).catch(() => {
      if (revision === selection) loading = null;
    }) : Promise.resolve();
    return loading;
  }

  return {
    select,
    ready: () => loading ?? select(runId),
    get: (id, versionId) => id === runId ? items.get(versionId) : undefined,
    attachmentForWork: (id, workId) => id === runId ? Array.from(items.values()).find((item) =>
      item.work_id === workId && item.status === "imported") : undefined,
    update: (id, item) => {
      if (id !== runId) return;
      items.set(item.version_id, item);
      onChange?.(id);
    },
  };
}

export function libraryView(version, runId, initialItem, api, onSave) {
  const path = recordPath(runId, version.id);
  const hasCnkiRecord = version.provider === "cnki" || version.provenance?.title?.some(({ provider }) => provider === "cnki");
  const panel = element("details", null, "library-workflow");
  panel.dataset.libraryWorkflow = "";
  const summary = element("summary", hasCnkiRecord ? "人大馆藏 PDF" : "在人大馆藏查找");
  const body = element("div", null, "library-workflow-body");
  const paperTitle = element("p", version.title || "未命名论文", "library-paper-title");
  const identifiers = element("p", version.doi ? "DOI " + version.doi : null, "version-meta");
  identifiers.hidden = !version.doi;
  const copyActions = element("div", null, "library-actions");
  const state = element("div", null, "library-actions");
  const message = element("p", null, "file-state");
  message.setAttribute("role", "status");
  const controls = element("div", null, "library-actions");
  const provider = element("select");
  provider.replaceChildren(...Object.entries(providers).map(([key, value]) => new Option(value.label, key)));
  provider.value = initialItem?.provider || "cnki";
  const providerField = element("label", "馆藏数据库", "field");
  providerField.append(provider);
  const status = element("select");
  status.replaceChildren(...["pending", "needs_login", "unavailable"].map((key) => new Option(statuses[key], key)));
  status.value = initialItem?.status === "imported" ? "pending" : initialItem?.status || "pending";
  const statusField = element("label", "待取状态", "field");
  statusField.append(status);
  const hint = element("p", null, "version-meta");

  function copy(value, label) {
    return button("复制" + label, "secondary-button compact-button", async () => {
      try {
        await navigator.clipboard.writeText(value);
        message.textContent = "已复制" + label + "。";
      } catch {
        message.textContent = "无法写入剪贴板，请选中上方的" + label + "手动复制。";
      }
    });
  }

  if (version.title) copyActions.append(copy(version.title, "题名"));
  if (version.doi) copyActions.append(copy(version.doi, " DOI"));
  let item = initialItem;
  let busy = false;
  let cnkiInteraction = item?.provider === "cnki" && item.status === "needs_login" ? "cnki_login" : null;
  const saveState = () => api(path, { provider: provider.value, status: status.value }, "PUT");
  const save = button("保存待取状态", "secondary-button compact-button", () =>
    request("正在保存…", saveState, "待取状态已保存。"));
  const saveAndBrowse = button(null, "primary-button compact-button", async () => {
    const destination = providers[provider.value];
    // Reserve the tab in the click event so popup protection allows navigation after the save.
    const tab = window.open("", "_blank");
    if (tab) tab.opener = null;
    const saved = await request("正在保存…", saveState, "待取状态已保存。");
    if (!saved) {
      tab?.close();
    } else if (tab && !tab.closed) {
      tab.location.replace(destination.url);
    } else {
      message.textContent = `待取状态已保存，请点击「打开${destination.destination}」。`;
    }
  });
  const browse = externalLink(providers[provider.value].url, "打开知网校外入口");
  browse.className = "primary-button compact-button";
  const proxy = externalLink(rucCnki, "人大图书馆备用入口");
  proxy.className = "secondary-button compact-button";
  const article = externalLink(version.cnki_url, "打开知网论文详情");
  if (article) article.className = "secondary-button compact-button";
  const entrances = element("div", null, "library-actions");
  entrances.append(saveAndBrowse, browse);
  if (article) entrances.append(article);
  entrances.append(proxy);

  const cnkiActions = element("div", null, "library-actions");
  const acquire = button("获取本篇馆藏 PDF", "primary-button compact-button", () => {
    cnkiInteraction = null;
    return request("正在使用人大知网会话获取本篇 PDF…", () => api(path + "/cnki-pdf", undefined, "POST"),
      "已获取人大馆藏 PDF，可直接打开或下载。", async (error) => {
        const interaction = error.cause?.interaction;
        if (!cnkiInteractions.has(interaction)) return;
        cnkiInteraction = interaction;
        const queue = await api(runPath(runId) + "/library").catch(() => null);
        const saved = queue?.items?.find((entry) => entry.version_id === version.id);
        if (saved) {
          item = saved;
          if (saved.status !== "imported") status.value = saved.status;
          onSave(runId, saved);
        }
      });
  });
  const openSession = button("打开知网会话窗口", "secondary-button compact-button", () =>
    withProgress("正在打开知网会话窗口…", async () => {
      const session = await api("/api/cnki/session", undefined, "POST");
      const guidance = session.message || "请在知网窗口检查登录或处理安全验证。";
      message.textContent = `${guidance} 处理完成后，点击「重试获取馆藏 PDF」。`;
    }));
  cnkiActions.append(acquire, openSession);

  const uploadField = element("label", "选择已下载的 PDF", "field");
  const file = element("input");
  file.type = "file";
  file.accept = ".pdf,application/pdf";
  uploadField.append(file);
  const upload = button("导入 PDF", "secondary-button compact-button", () => {
    const pdf = file.files[0];
    if (!pdf) return;
    const query = new URLSearchParams({ provider: provider.value, filename: pdf.name });
    request("正在核验并导入 PDF…", async () => {
      const response = await fetch(path + "/pdf?" + query, {
        method: "POST", headers: { "Content-Type": "application/pdf" }, body: pdf,
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `导入失败（${response.status}）`);
      file.value = "";
      return data;
    }, "PDF 已作为此版本的本地附件保存。");
  });
  const attachment = element("div", null, "library-attachment");
  const uploadActions = element("div", null, "library-actions");
  uploadActions.append(uploadField, upload);

  async function withProgress(pending, action, onError) {
    if (busy) return;
    busy = true;
    message.textContent = pending;
    render();
    try {
      return await action();
    } catch (error) {
      message.textContent = error.message;
      await onError?.(error);
    } finally {
      busy = false;
      render();
    }
  }

  function request(pending, submit, success, onError) {
    return withProgress(pending, async () => {
      item = await submit();
      onSave(runId, item);
      message.textContent = success;
      return true;
    }, onError);
  }

  function render() {
    const imported = item?.status === "imported";
    const usingCnki = provider.value === "cnki";
    const destination = providers[provider.value];
    const needsSave = !imported && (item?.provider !== provider.value || item?.status !== status.value);
    state.replaceChildren(statusLabel(item?.status));
    statusField.hidden = save.hidden = imported;
    provider.disabled = status.disabled = save.disabled = saveAndBrowse.disabled = file.disabled = busy;
    acquire.disabled = openSession.disabled = busy;
    cnkiActions.hidden = !hasCnkiRecord || !usingCnki || imported;
    openSession.hidden = !cnkiInteraction;
    acquire.textContent = cnkiInteraction ? "重试获取馆藏 PDF" : "获取本篇馆藏 PDF";
    upload.disabled = busy || !file.files.length;
    upload.textContent = imported ? "替换本地 PDF" : "导入 PDF";
    browse.href = destination.url;
    browse.textContent = "打开" + destination.destination;
    browse.hidden = needsSave;
    saveAndBrowse.textContent = "保存并打开" + destination.destination;
    saveAndBrowse.hidden = !needsSave;
    saveAndBrowse.classList.toggle("primary-button", cnkiActions.hidden);
    saveAndBrowse.classList.toggle("secondary-button", !cnkiActions.hidden);
    hint.textContent = usingCnki
      ? "手动下载时，在知网校外入口选择「中国人民大学」。完成认证后，按题名或 DOI 查找本篇。"
      : "在人大万方馆藏选择校外访问，用常用浏览器完成认证后查找并下载单篇 PDF。";
    proxy.hidden = !usingCnki;
    if (article) article.hidden = !usingCnki;
    attachment.replaceChildren();
    if (imported) {
      const meta = ["机构订阅 · 本地附件", item.filename, item.page_count ? `${item.page_count} 页` : ""].filter(Boolean);
      attachment.append(...attachmentLinks(runId, item), element("p", meta.join(" · "), "version-meta"));
    }
  }

  provider.addEventListener("change", render);
  status.addEventListener("change", render);
  file.addEventListener("change", render);
  controls.append(providerField, statusField, save);
  body.append(paperTitle, identifiers, copyActions, state, controls, cnkiActions, message, attachment, entrances, hint,
    element("p", "核对上方题录后，将浏览器下载的 PDF 导入到此版本。", "version-meta"), uploadActions);
  panel.append(summary, body);
  panel.open = Boolean(hasCnkiRecord && provider.value === "cnki" && initialItem?.status !== "imported");
  render();
  return panel;
}
