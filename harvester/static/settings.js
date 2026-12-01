const form = document.getElementById("settings-form");
const fields = document.getElementById("settings-fields");
const sources = document.getElementById("settings-sources");
const model = document.getElementById("settings-model");
const email = document.getElementById("settings-email");
const credential = document.getElementById("settings-credential");
const save = document.getElementById("settings-save");
const reload = document.getElementById("settings-reload");
const status = document.getElementById("settings-status");
const error = document.getElementById("settings-error");
const loading = document.getElementById("settings-load");
const loadError = document.getElementById("settings-load-error");
const loadMessage = document.getElementById("settings-load-message");
const openalexForm = document.getElementById("settings-openalex-form");
const openalexKey = document.getElementById("settings-openalex-key");
const openalexSave = document.getElementById("settings-openalex-save");
const openalexStatus = document.getElementById("settings-openalex-status");
const openalexError = document.getElementById("settings-openalex-error");

let saved = null;
let busy = false;
let conflict = false;
let savingOpenalex = false;

function setReturnTarget() {
  const previous = new URLSearchParams(location.search).get("return");
  if (!previous) return;
  try {
    const url = new URL(previous, location.origin);
    if (url.origin === location.origin && url.pathname === "/") {
      const target = url.pathname + url.search + url.hash;
      document.querySelectorAll("[data-return]").forEach((link) => { link.href = target; });
    }
  } catch {
    // A missing or malformed return target falls back to the workspace.
  }
}

async function request(path, options) {
  const response = await fetch(path, { cache: "no-store", ...options });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const failure = new Error(typeof body.detail === "string" ? body.detail : "暂时无法完成请求。");
    failure.status = response.status;
    throw failure;
  }
  return response.json();
}

const configRequest = (options) => request("/api/config", options);

function selectedValues() {
  return {
    enabled_sources: Array.from(sources.querySelectorAll("input:checked"), (input) => input.value),
    contact_email: email.value.trim(),
    deepseek_model: model.value.trim(),
  };
}

function sameSettings(next) {
  return next.deepseek_model === saved.deepseek_model && next.contact_email === saved.contact_email &&
    next.enabled_sources.length === saved.enabled_sources.length &&
    next.enabled_sources.every((source) => saved.enabled_sources.includes(source));
}

function setSaveState() {
  fields.disabled = busy;
  reload.hidden = !conflict;
  reload.disabled = busy;
  if (!saved) return;
  const values = selectedValues();
  save.disabled = busy || conflict || !values.enabled_sources.length || !values.deepseek_model || sameSettings(values);
  save.textContent = busy ? "正在保存…" : "保存设置";
}

function sourceRow(source, selected) {
  const row = document.createElement("label");
  row.className = "settings-row settings-source";
  const copy = document.createElement("span");
  copy.className = "settings-row-copy";
  const title = document.createElement("span");
  title.className = "settings-field-title";
  title.textContent = source.label;
  const description = document.createElement("span");
  description.className = "settings-source-description";
  description.id = "settings-source-description-" + source.id;
  description.textContent = source.description;
  copy.append(title, description);
  const control = document.createElement("span");
  control.className = "settings-toggle";
  const input = document.createElement("input");
  input.type = "checkbox";
  input.value = source.id;
  input.checked = selected;
  input.setAttribute("role", "switch");
  input.setAttribute("aria-label", source.label);
  input.setAttribute("aria-describedby", description.id);
  const track = document.createElement("span");
  track.className = "settings-toggle-track";
  track.setAttribute("aria-hidden", "true");
  control.append(input, track);
  row.append(copy, control);
  return row;
}

function renderOpenalexConfig(data) {
  const credential = document.getElementById("settings-openalex-credential");
  const mode = document.getElementById("settings-openalex-mode");
  const editable = Boolean(data.openalex_key_editable);
  credential.dataset.configured = String(Boolean(data.openalex_configured));
  if (data.openalex_credential_source === "environment") {
    credential.textContent = "已配置 · 环境变量";
    mode.textContent = "当前优先使用 OPENALEX_API_KEY 环境变量。钥匙串中的密钥在未设置该变量时生效。";
  } else if (data.openalex_credential_source === "keychain") {
    credential.textContent = "已配置 · macOS 钥匙串";
    mode.textContent = "后续的 OpenAlex 请求会使用已保存的账号密钥。";
  } else {
    credential.textContent = "匿名访问";
    mode.textContent = editable ? "保存账号密钥后，后续请求会使用该账号的额度。"
      : "通过 OPENALEX_API_KEY 环境变量配置账号密钥。";
  }
  document.getElementById("settings-openalex-input-row").hidden = !editable;
  document.getElementById("settings-openalex-footer").hidden = !editable;
  document.getElementById("settings-openalex").hidden = false;
}

function setOpenalexSaveState() {
  openalexKey.disabled = savingOpenalex;
  openalexSave.disabled = savingOpenalex || !openalexKey.value.trim();
  openalexSave.textContent = savingOpenalex ? "正在保存…" : "保存 OpenAlex 密钥";
}

function renderConfig(data) {
  const settings = data.settings;
  if (!settings || !Array.isArray(data.sources)) throw new Error("无法读取配置内容。");
  saved = { ...settings, revision: data.revision };
  conflict = false;
  model.value = settings.deepseek_model;
  email.value = settings.contact_email;
  credential.textContent = data.model_configured ? "已配置" : "待配置";
  credential.dataset.configured = String(Boolean(data.model_configured));
  renderOpenalexConfig(data);
  sources.replaceChildren(...data.sources.map((source) => sourceRow(source, settings.enabled_sources.includes(source.id))));
  error.hidden = true;
  form.hidden = false;
}

async function loadConfig() {
  form.hidden = true;
  loading.hidden = false;
  loadError.hidden = true;
  status.textContent = "";
  try {
    renderConfig(await configRequest());
  } catch (failure) {
    loadMessage.textContent = failure.message;
    loadError.hidden = false;
  } finally {
    loading.hidden = true;
    setSaveState();
  }
}

form.addEventListener("input", () => {
  status.textContent = selectedValues().enabled_sources.length ? "" : "请至少选择一个默认检索来源。";
  if (!conflict) error.hidden = true;
  setSaveState();
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!saved || save.disabled) return;
  const payload = { ...selectedValues(), revision: saved.revision };
  busy = true;
  status.textContent = "";
  error.hidden = true;
  setSaveState();
  try {
    const data = await configRequest({
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    renderConfig(data);
    status.textContent = "已保存设置。";
  } catch (failure) {
    conflict = failure.status === 409;
    error.textContent = conflict ? "配置已在其他窗口更新。读取最新配置后再编辑。" : failure.message;
    error.hidden = false;
  } finally {
    busy = false;
    setSaveState();
  }
});

openalexKey.addEventListener("input", () => {
  openalexStatus.textContent = "";
  openalexError.hidden = true;
  setOpenalexSaveState();
});

openalexForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (openalexSave.disabled) return;
  savingOpenalex = true;
  openalexStatus.textContent = "";
  openalexError.hidden = true;
  setOpenalexSaveState();
  try {
    const data = await request("/api/config/openalex-key", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key: openalexKey.value }),
    });
    renderOpenalexConfig(data);
    openalexKey.value = "";
    openalexStatus.textContent = data.openalex_credential_source === "environment"
      ? "已保存到钥匙串。当前仍使用环境变量。" : "已保存 OpenAlex 密钥。";
  } catch (failure) {
    openalexError.textContent = failure.message;
    openalexError.hidden = false;
  } finally {
    savingOpenalex = false;
    setOpenalexSaveState();
  }
});

document.getElementById("settings-retry").addEventListener("click", loadConfig);
reload.addEventListener("click", loadConfig);
document.getElementById("settings-cnki-session").addEventListener("click", async (event) => {
  const control = event.currentTarget;
  const feedback = document.getElementById("settings-cnki-status");
  control.disabled = true;
  feedback.hidden = false;
  delete feedback.dataset.error;
  feedback.textContent = "正在打开独立浏览器…";
  try {
    const data = await request("/api/cnki/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
    });
    feedback.textContent = data.message || "请在独立浏览器中处理知网登录或验证。";
  } catch (failure) {
    feedback.dataset.error = "true";
    feedback.textContent = failure.message;
  } finally {
    control.disabled = false;
  }
});
setReturnTarget();
loadConfig();
