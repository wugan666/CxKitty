"use strict";

const state = {
  config: null,
  accounts: [],
  courses: [],
  coursesByAccount: {},
  selections: {},
  jobs: [],
  jobsSummary: {},
  limits: {},
  selectedJobId: null,
  selectedJobExplicit: false,
  jobDetails: {},
  jobLogs: {},
  jobsPolling: false,
  jobsRefreshPending: false,
  detailRequestSequence: 0,
  detailInFlight: new Set(),
  jobView: {
    scope: "all",
    account: "all",
    status: "all",
    query: "",
    terminalLimit: 12,
  },
  progress: null,
  externalProgress: null,
  videoSpeed: 1,
  launchFeedback: "",
  logSignature: "",
  pollers: [],
  auth: {
    open: false,
    mode: "add",
    method: "password",
    targetAccount: null,
    trigger: null,
    generation: 0,
    flowId: null,
    qrState: "idle",
    expiresAt: null,
    poller: null,
    countdown: null,
    submitting: false,
  },
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const elements = {
  serviceDot: $("#service-dot"),
  serviceStatus: $("#service-status"),
  jobDot: $("#job-dot"),
  jobStatus: $("#job-status"),
  jobBadge: $("#job-summary-badge"),
  jobMeta: $("#job-summary-meta"),
  accountSelect: $("#account-select"),
  accountHint: $("#account-hint"),
  accountSessionBadge: $("#account-session-badge"),
  openLogin: $("#open-login"),
  reloginAccount: $("#relogin-account"),
  courseList: $("#course-list"),
  courseCount: $("#course-count"),
  selectionQueue: $("#selection-queue"),
  selectionQueueCount: $("#selection-queue-count"),
  startJob: $("#start-job"),
  stopAllJobs: $("#stop-all-jobs"),
  managedJobList: $("#managed-job-list"),
  managedJobsSummary: $("#managed-jobs-summary"),
  concurrencyLimits: $("#concurrency-limits"),
  queueLimitHint: $("#queue-limit-hint"),
  jobFilterAccount: $("#job-filter-account"),
  jobFilterState: $("#job-filter-state"),
  jobSearch: $("#job-search"),
  jobVisibleCount: $("#job-visible-count"),
  jobShowMore: $("#job-show-more"),
  selectedTaskHeading: $("#selected-task-heading"),
  selectedTaskContext: $("#selected-task-context"),
  showExternalProgress: $("#show-external-progress"),
  jobCommand: $("#job-command"),
  jobLog: $("#job-log"),
  logLineCount: $("#log-line-count"),
  progressCard: $("#progress-card"),
  progressStatus: $("#progress-status-badge"),
  progressMessage: $("#progress-message"),
  progressSource: $("#progress-source"),
  progressUpdated: $("#progress-updated"),
  progressExternalNotice: $("#progress-external-notice"),
  progressCourse: $("#progress-course"),
  progressCourseMeta: $("#progress-course-meta"),
  progressChapter: $("#progress-chapter"),
  progressChapterMeta: $("#progress-chapter-meta"),
  progressTaskType: $("#progress-task-type"),
  progressLiveLabel: $("#progress-live-label"),
  progressTaskTitle: $("#progress-task-title"),
  progressTaskValue: $("#progress-task-value"),
  progressTaskHint: $("#progress-task-hint"),
  progressPercent: $("#progress-percent"),
  progressBar: $("#progress-bar"),
  progressChapterPercent: $("#progress-chapter-percent"),
  progressChapterBar: $("#progress-chapter-bar"),
  progressVideos: $("#progress-videos"),
  progressDocuments: $("#progress-documents"),
  progressQuestions: $("#progress-questions"),
  progressBatchPercent: $("#progress-batch-percent"),
  progressBatchLabel: $("#progress-batch-label"),
  progressBatchHint: $("#progress-batch-hint"),
  progressBatchBar: $("#progress-batch-bar"),
  metricTaskValue: $("#metric-task-value"),
  metricTaskMeta: $("#metric-task-meta"),
  metricTaskRing: $("#metric-task-ring"),
  metricTaskRingValue: $("#metric-task-ring-value"),
  metricChapterValue: $("#metric-chapter-value"),
  metricChapterMeta: $("#metric-chapter-meta"),
  metricChapterRing: $("#metric-chapter-ring"),
  metricChapterRingValue: $("#metric-chapter-ring-value"),
  metricBatchValue: $("#metric-batch-value"),
  metricBatchMeta: $("#metric-batch-meta"),
  metricBatchRing: $("#metric-batch-ring"),
  metricBatchRingValue: $("#metric-batch-ring-value"),
  metricProcessedValue: $("#metric-processed-value"),
  configForm: $("#config-form"),
  searcherList: $("#searcher-list"),
  searcherEmpty: $("#searcher-empty"),
  toastRegion: $("#toast-region"),
  loginDialog: $("#login-dialog"),
  loginTitle: $("#login-title"),
  loginError: $("#login-error"),
  passwordForm: $("#password-login-form"),
  loginPhone: $("#login-phone"),
  loginPassword: $("#login-password"),
  rememberPassword: $("#remember-password"),
  passwordStatus: $("#password-login-status"),
  passwordSubmit: $("#password-login-submit"),
  passwordPanel: $("#password-login-panel"),
  qrPanel: $("#qr-login-panel"),
  qrCode: $("#qr-code"),
  qrOverlay: $("#qr-overlay"),
  qrStatusDot: $("#qr-status-dot"),
  qrStatus: $("#qr-status"),
  qrStatusMessage: $("#qr-status-message"),
  qrExpiry: $("#qr-expiry"),
  qrRefresh: $("#qr-refresh"),
};

const searcherTypes = {
  jsonFileSearcher: {
    label: "JSON 本地题库",
    fields: [field("file_path", "题库文件", "text", "questions.json")],
  },
  sqliteSearcher: {
    label: "SQLite 本地题库",
    fields: [
      field("file_path", "数据库文件", "text", "questions.db"),
      field("table", "数据表", "text", "question"),
      field("req_field", "题目字段", "text", "question"),
      field("rsp_field", "答案字段", "text", "answer"),
    ],
  },
  restApiSearcher: {
    label: "REST API",
    fields: restFields(true),
  },
  JsonApiSearcher: {
    label: "JSON API",
    fields: restFields(false),
  },
  EnncySearcher: {
    label: "Enncy 题库",
    fields: [field("token", "Token", "password")],
  },
  CxSearcher: {
    label: "网课小工具（Go题）",
    fields: [field("token", "Token", "password")],
  },
  TiKuHaiSearcher: {
    label: "题库海",
    fields: [field("token", "Token", "password")],
  },
  LyCk6Searcher: {
    label: "冷月题库",
    fields: [field("token", "Token", "password"), field("gpt", "GPT 模式", "number", 0)],
  },
  MukeSearcher: {
    label: "Muke 题库",
    fields: [],
  },
  LemonSearcher: {
    label: "柠檬题库",
    fields: [field("token", "Token", "password")],
  },
  OpenAISearcher: {
    label: "OpenAI 兼容模型",
    fields: [
      field("base_url", "API 地址", "url", "https://api.openai.com/v1/", true),
      field("api_key", "API Key", "password", "", true),
      field("model", "模型", "text", "gpt-4o-mini"),
      field("system_prompt", "系统提示词", "textarea", "", true),
      field("prompt", "提问模板", "textarea", "请回答下这个{type}：\\n{value}\\n{options}", true),
    ],
  },
};

function field(name, label, kind = "text", defaultValue = "", wide = false) {
  return { name, label, kind, defaultValue, wide };
}

function restFields(withMethod) {
  const fields = [field("url", "接口地址", "url", "", true)];
  if (withMethod) fields.push(field("method", "请求方法", "method", "POST"));
  fields.push(
    field("q_field", "题目字段", "text", "question"),
    field("o_field", "选项字段", "text", ""),
    field("a_field", "答案 JSONPath", "text", "$.data", true),
    field("headers", "请求头（JSON）", "json", {}, true),
    field("ext_params", "附加参数（JSON）", "json", {}, true),
  );
  return fields;
}

class APIError extends Error {
  constructor(status, code, message, payload = null) {
    super(message);
    this.name = "APIError";
    this.status = status;
    this.code = code;
    this.payload = payload;
  }
}

async function api(path, options = {}) {
  const {
    timeoutMs = 15000,
    signal: upstreamSignal,
    ...fetchOptions
  } = options;
  const controller = new AbortController();
  let timedOut = false;
  const abortFromUpstream = () => controller.abort();
  if (upstreamSignal) {
    if (upstreamSignal.aborted) controller.abort();
    else upstreamSignal.addEventListener("abort", abortFromUpstream, { once: true });
  }
  const timeout = window.setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, Math.max(1000, Number(timeoutMs) || 15000));
  const request = {
    ...fetchOptions,
    signal: controller.signal,
    headers: { ...(fetchOptions.headers || {}) },
  };
  if (request.body && typeof request.body !== "string") {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(request.body);
  }

  try {
    const response = await fetch(path, request);
    const contentType = response.headers.get("content-type") || "";
    const payload = contentType.includes("application/json")
      ? await response.json().catch(() => null)
      : await response.text().catch(() => "");
    if (!response.ok) {
      const error = payload?.error;
      const code = error?.code || payload?.code || `http_${response.status}`;
      const detail = error?.message || (typeof error === "string" ? error : null) || payload?.message || `HTTP ${response.status}`;
      throw new APIError(response.status, String(code), String(detail), payload);
    }
    return payload;
  } catch (error) {
    if (error instanceof APIError) throw error;
    if (error?.name === "AbortError") {
      const message = timedOut ? `本地服务请求超时（${Math.round(Number(timeoutMs) / 1000)} 秒）` : "请求已取消";
      throw new APIError(0, timedOut ? "request_timeout" : "request_aborted", message);
    }
    throw new APIError(0, "network_error", `无法连接本地服务：${error.message}`);
  } finally {
    window.clearTimeout(timeout);
    upstreamSignal?.removeEventListener?.("abort", abortFromUpstream);
  }
}

function toast(message, type = "error", title = "操作失败") {
  const node = document.createElement("div");
  node.className = `toast toast-${type}`;
  node.innerHTML = `
    <span class="toast-icon" aria-hidden="true">${type === "success" ? "✓" : "!"}</span>
    <span><strong></strong><small></small></span>
    <button type="button" aria-label="关闭通知">×</button>
  `;
  $("strong", node).textContent = title;
  $("small", node).textContent = message;
  const remove = () => node.remove();
  $("button", node).addEventListener("click", remove);
  elements.toastRegion.append(node);
  window.setTimeout(remove, type === "success" ? 3200 : 6000);
}

function setBusy(button, busy, busyText = "处理中…") {
  if (!button) return;
  if (busy) {
    button.dataset.originalText = button.textContent;
    button.textContent = busyText;
    button.disabled = true;
  } else {
    button.textContent = button.dataset.originalText || button.textContent;
    button.disabled = false;
  }
}

function switchView(name) {
  const target = name === "config" ? "config" : "dashboard";
  $$(".view").forEach((view) => {
    view.hidden = view.id !== `view-${target}`;
  });
  $$("[data-view-target]").forEach((button) => {
    const active = button.dataset.viewTarget === target;
    button.classList.toggle("is-active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  document.title = `${target === "config" ? "项目配置" : "任务概览"} · CxKitty`;
  if (location.hash !== `#${target}`) history.replaceState(null, "", `#${target}`);
  if (target === "config" && state.config === null) loadConfig();
}

async function refreshHealth(showError = false) {
  try {
    const health = await api("/api/health");
    const online = health?.ok === true;
    elements.serviceDot.className = `status-dot ${online ? "is-online" : "is-offline"}`;
    elements.serviceStatus.textContent = online ? "在线" : "异常";
  } catch (error) {
    elements.serviceDot.className = "status-dot is-offline";
    elements.serviceStatus.textContent = "离线";
    if (showError) toast(error.message);
  }
}

async function refreshRuntimeSettings() {
  try {
    const config = await api("/api/config", { timeoutMs: 5000 });
    const speed = Number(config?.video?.speed);
    state.videoSpeed = Number.isFinite(speed) && speed > 0 ? speed : 1;
  } catch (_error) {
    state.videoSpeed = 1;
  }
}

async function loadAccounts(showToast = true, preferredAccount = null) {
  const button = $("#refresh-accounts");
  setBusy(button, true);
  try {
    const previous = elements.accountSelect.value;
    state.accounts = (await api("/api/accounts")) || [];
    elements.accountSelect.replaceChildren();
    if (!state.accounts.length) {
      elements.accountSelect.append(new Option("没有可用账号", ""));
      elements.accountHint.textContent = "点击“登录账号”，使用密码或二维码添加第一个账号。";
      updateAccountSessionUI();
      renderCourses([]);
      return;
    }
    for (const account of state.accounts) {
      const label = `${account.index}. ${account.name || "未命名"} · ${account.phone || account.puid || ""}${account.has_password ? " · 已存密码" : ""}`;
      elements.accountSelect.append(new Option(label, String(account.index)));
    }
    const preferred = preferredAccount && state.accounts.find((account) =>
      (preferredAccount.index !== undefined && String(account.index) === String(preferredAccount.index)) ||
      (preferredAccount.puid !== undefined && String(account.puid) === String(preferredAccount.puid))
    );
    const hasPrevious = state.accounts.some((account) => String(account.index) === previous);
    elements.accountSelect.value = preferred
      ? String(preferred.index)
      : hasPrevious
        ? previous
        : String(state.accounts[0].index);
    elements.accountHint.textContent = `已加载 ${state.accounts.length} 个本地账号。`;
    updateAccountSessionUI();
    await loadCourses(false);
    if (showToast) toast("账号与课程列表已刷新。", "success", "刷新完成");
  } catch (error) {
    toast(error.message);
    elements.accountSelect.replaceChildren(new Option("账号加载失败", ""));
    updateAccountSessionUI(true);
  } finally {
    setBusy(button, false);
  }
}

function selectedAccount() {
  return accountByIndex(elements.accountSelect.value);
}

function updateAccountSessionUI(expired = false) {
  const account = selectedAccount();
  elements.reloginAccount.disabled = !account;
  if (!account) {
    elements.accountSessionBadge.className = "account-session-badge is-unknown";
    elements.accountSessionBadge.textContent = "未选择账号";
    return;
  }
  elements.accountSessionBadge.className = `account-session-badge ${expired ? "is-expired" : "is-ready"}`;
  elements.accountSessionBadge.textContent = expired
    ? "会话失效，需重新登录"
    : account.has_password
      ? "会话可用 · 已存密码"
      : "会话可用 · 未存密码";
}

function setLoginError(message = "") {
  elements.loginError.textContent = message;
  elements.loginError.hidden = !message;
}

function clearQrTimers() {
  if (state.auth.poller) window.clearTimeout(state.auth.poller);
  if (state.auth.countdown) window.clearInterval(state.auth.countdown);
  state.auth.poller = null;
  state.auth.countdown = null;
}

function stopQrFlow(cancel = true) {
  clearQrTimers();
  const flowId = state.auth.flowId;
  state.auth.flowId = null;
  state.auth.expiresAt = null;
  state.auth.generation += 1;
  if (cancel && flowId && !["succeeded", "expired", "failed", "cancelled"].includes(state.auth.qrState)) {
    void api(`/api/auth/qr/${encodeURIComponent(flowId)}/cancel`, { method: "POST" }).catch(() => {});
  }
}

function openLogin(mode = "add", account = null, trigger = document.activeElement) {
  state.auth.open = true;
  state.auth.mode = mode;
  state.auth.targetAccount = account;
  state.auth.trigger = trigger instanceof HTMLElement ? trigger : null;
  elements.loginDialog.hidden = false;
  elements.loginDialog.dataset.mode = mode;
  document.body.classList.add("login-modal-open");
  elements.loginTitle.textContent = mode === "relogin"
    ? `重新登录 · ${account?.name || `账号 ${account?.index ?? ""}`}`
    : "登录账号";
  elements.loginPhone.disabled = mode === "relogin";
  elements.loginPhone.value = mode === "relogin" ? String(account?.phone || "") : "";
  elements.loginPassword.type = "password";
  elements.loginPassword.value = "";
  $("#toggle-login-password").textContent = "显示";
  $("#toggle-login-password").setAttribute("aria-label", "显示密码");
  elements.rememberPassword.checked = true;
  elements.passwordStatus.textContent = mode === "relogin" && account?.has_password
    ? "可先使用已保存密码自动重登，也可以在此输入新密码。"
    : "";
  setLoginError();
  switchLoginMethod("password");
  window.setTimeout(() => (mode === "relogin" ? elements.loginPassword : elements.loginPhone).focus(), 0);
}

function closeLogin({ cancelQr = true, restoreFocus = true } = {}) {
  if (!state.auth.open) return;
  stopQrFlow(cancelQr);
  state.auth.open = false;
  state.auth.submitting = false;
  elements.loginDialog.hidden = true;
  elements.loginPassword.value = "";
  document.body.classList.remove("login-modal-open");
  setLoginError();
  if (restoreFocus) state.auth.trigger?.focus();
}

function switchLoginMethod(method) {
  const next = method === "qr" ? "qr" : "password";
  if (state.auth.method === "qr" && next !== "qr") stopQrFlow(true);
  state.auth.method = next;
  elements.loginDialog.dataset.method = next;
  $$('[data-login-method]', elements.loginDialog).forEach((tab) => {
    const selected = tab.dataset.loginMethod === next;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
  });
  elements.passwordPanel.hidden = next !== "password";
  elements.qrPanel.hidden = next !== "qr";
  setLoginError();
  if (next === "qr") void createQrFlow();
}

function renderQrState(snapshot = {}) {
  const qrState = String(snapshot.state || state.auth.qrState || "idle");
  state.auth.qrState = qrState;
  elements.loginDialog.dataset.qrState = qrState;
  const labels = {
    creating: ["is-pending", "生成中", "正在创建本地二维码"],
    waiting: ["is-running", "等待扫码", "请使用学习通扫描二维码"],
    scanned: ["is-running", "已扫码", snapshot.nickname ? `${snapshot.nickname}，请在手机确认` : "请在手机端确认登录"],
    succeeded: ["is-online", "登录成功", "正在刷新本地账号列表"],
    expired: ["is-failed", "二维码已过期", "请刷新二维码后重新扫码"],
    failed: ["is-failed", "登录失败", snapshot.message || "二维码验证失败"],
    cancelled: ["is-idle", "已取消", "二维码登录已取消"],
  };
  const [dot, title, message] = labels[qrState] || labels.creating;
  elements.qrStatusDot.className = `status-dot ${dot}`;
  elements.qrStatus.textContent = title;
  elements.qrStatusMessage.textContent = message;
  elements.qrOverlay.hidden = !["expired", "failed", "cancelled"].includes(qrState);
  elements.qrOverlay.textContent = qrState === "expired" ? "二维码已过期" : title;
  elements.qrRefresh.disabled = ["creating", "succeeded"].includes(qrState);
}

function updateQrCountdown() {
  const deadline = new Date(state.auth.expiresAt || "").getTime();
  if (!Number.isFinite(deadline)) {
    elements.qrExpiry.textContent = "--:--";
    return;
  }
  const seconds = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
  elements.qrExpiry.textContent = `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
  if (seconds === 0 && !["succeeded", "failed", "cancelled"].includes(state.auth.qrState)) {
    renderQrState({ state: "expired", message: "二维码已失效" });
    clearQrTimers();
  }
}

async function createQrFlow() {
  stopQrFlow(true);
  const generation = state.auth.generation;
  elements.qrCode.hidden = true;
  elements.qrCode.removeAttribute("src");
  $(".qr-placeholder", elements.qrPanel).hidden = false;
  renderQrState({ state: "creating" });
  try {
    const snapshot = await api("/api/auth/qr", { method: "POST", body: {} });
    if (!state.auth.open || state.auth.method !== "qr" || generation !== state.auth.generation) {
      if (snapshot?.auth_id) void api(`/api/auth/qr/${encodeURIComponent(snapshot.auth_id)}/cancel`, { method: "POST" }).catch(() => {});
      return;
    }
    state.auth.flowId = snapshot.auth_id;
    state.auth.expiresAt = snapshot.expires_at;
    elements.qrCode.src = snapshot.image_url || `/api/auth/qr/${encodeURIComponent(snapshot.auth_id)}/image.svg`;
    elements.qrCode.hidden = false;
    $(".qr-placeholder", elements.qrPanel).hidden = true;
    renderQrState(snapshot);
    updateQrCountdown();
    state.auth.countdown = window.setInterval(updateQrCountdown, 1000);
    scheduleQrPoll(generation, snapshot.poll_after_ms || 1000);
  } catch (error) {
    if (generation !== state.auth.generation) return;
    renderQrState({ state: "failed", message: error.message });
    setLoginError(error.message);
  }
}

function scheduleQrPoll(generation, delay = 1000) {
  clearTimeout(state.auth.poller);
  state.auth.poller = window.setTimeout(() => void pollQrFlow(generation), Math.max(500, Number(delay) || 1000));
}

async function pollQrFlow(generation) {
  if (generation !== state.auth.generation || !state.auth.flowId || !state.auth.open) return;
  const flowId = state.auth.flowId;
  try {
    const snapshot = await api(`/api/auth/qr/${encodeURIComponent(flowId)}`);
    if (generation !== state.auth.generation) return;
    state.auth.expiresAt = snapshot.expires_at || state.auth.expiresAt;
    renderQrState(snapshot);
    updateQrCountdown();
    if (snapshot.state === "succeeded") {
      state.auth.flowId = null;
      clearQrTimers();
      await completeAuthentication(snapshot);
      return;
    }
    if (["expired", "failed", "cancelled"].includes(snapshot.state)) {
      clearQrTimers();
      return;
    }
    scheduleQrPoll(generation, snapshot.poll_after_ms || 1000);
  } catch (error) {
    if (generation !== state.auth.generation) return;
    if (["expired", "failed", "cancelled", "succeeded"].includes(state.auth.qrState)) return;
    elements.qrStatusMessage.textContent = `${error.message}，正在重试`;
    scheduleQrPoll(generation, 2000);
  }
}

async function completeAuthentication(result) {
  const preferred = result?.account || state.auth.targetAccount;
  closeLogin({ cancelQr: false, restoreFocus: false });
  await loadAccounts(false, preferred);
  toast("账号已登录并保存到本机。", "success", "登录成功");
  elements.accountSelect.focus();
}

async function submitPasswordLogin(event) {
  event.preventDefault();
  if (state.auth.submitting || !elements.passwordForm.reportValidity()) return;
  state.auth.submitting = true;
  setLoginError();
  setBusy(elements.passwordSubmit, true, "正在登录…");
  elements.passwordStatus.textContent = "正在连接学习通并验证账号…";
  const password = elements.loginPassword.value;
  try {
    const rememberPassword = elements.rememberPassword.checked;
    const result = state.auth.mode === "relogin"
      ? await api("/api/auth/relogin", {
          method: "POST",
          body: {
            account: Number(state.auth.targetAccount.index),
            password,
            remember_password: rememberPassword,
          },
        })
      : await api("/api/auth/password", {
          method: "POST",
          body: {
            phone: elements.loginPhone.value.trim(),
            password,
            remember_password: rememberPassword,
          },
        });
    elements.loginPassword.value = "";
    await completeAuthentication(result);
  } catch (error) {
    elements.loginPassword.value = "";
    setLoginError(error.message);
    elements.passwordStatus.textContent = "验证失败，请检查后重试。";
    elements.loginPassword.focus();
  } finally {
    state.auth.submitting = false;
    setBusy(elements.passwordSubmit, false);
  }
}

async function reloginSelectedAccount() {
  const account = selectedAccount();
  if (!account) return;
  if (!account.has_password) {
    openLogin("relogin", account, elements.reloginAccount);
    return;
  }
  setBusy(elements.reloginAccount, true, "自动重登中…");
  try {
    const result = await api("/api/auth/relogin", {
      method: "POST",
      body: { account: Number(account.index) },
    });
    await loadAccounts(false, result?.account || account);
    toast("已使用本机存档密码重新登录。", "success", "重登成功");
  } catch (error) {
    if (error instanceof APIError && error.code === "password_required") {
      openLogin("relogin", account, elements.reloginAccount);
    } else {
      toast(error.message, "error", "自动重登失败");
      openLogin("relogin", account, elements.reloginAccount);
      setLoginError(error.message);
    }
  } finally {
    setBusy(elements.reloginAccount, false);
    updateAccountSessionUI();
  }
}

async function loadCourses(showToast = true) {
  const account = elements.accountSelect.value;
  const button = $("#refresh-courses");
  if (account === "") {
    renderCourses([]);
    return;
  }
  setBusy(button, true, "加载中…");
  elements.courseList.innerHTML = '<div class="empty-state"><span>···</span><p>正在加载课程</p></div>';
  try {
    state.courses = (await api(`/api/courses?account=${encodeURIComponent(account)}`)) || [];
    state.coursesByAccount[account] = state.courses;
    renderCourses(state.courses);
    if (showToast) toast(`已加载 ${state.courses.length} 门课程。`, "success", "课程已刷新");
  } catch (error) {
    state.courses = [];
    renderCourses([]);
    if (error instanceof APIError && (error.status === 401 || ["session_expired", "authentication_required"].includes(error.code))) {
      updateAccountSessionUI(true);
    }
    toast(error.message);
  } finally {
    setBusy(button, false);
  }
}

function renderCourses(courses) {
  const account = elements.accountSelect.value;
  const selected = state.selections[account] || {};
  elements.courseList.replaceChildren();
  elements.courseCount.textContent = `${courses.length} 门课程`;
  if (!courses.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = "<span aria-hidden=\"true\">◇</span><p>没有可选择的课程</p>";
    elements.courseList.append(empty);
    renderSelectionQueue();
    return;
  }

  for (const course of courses) {
    const wrapper = document.createElement("div");
    wrapper.className = "course-card";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.id = `course-${account}-${course.index}`;
    input.value = String(course.index);
    input.checked = Boolean(selected[String(course.index)]);
    input.addEventListener("change", () => updateCourseSelection(account, course, input.checked));

    const label = document.createElement("label");
    label.htmlFor = input.id;
    const check = document.createElement("span");
    check.className = "course-check";
    check.textContent = "✓";
    const meta = document.createElement("span");
    meta.className = "course-meta";
    const name = document.createElement("strong");
    name.textContent = `${course.index}. ${course.name || "未命名课程"}`;
    name.title = course.name || "";
    const id = document.createElement("small");
    id.textContent = `ID ${course.id ?? "—"}`;
    meta.append(name, id);
    label.append(check, meta);
    wrapper.append(input, label);
    elements.courseList.append(wrapper);
  }
  renderSelectionQueue();
}

function accountByIndex(index) {
  return state.accounts.find((account) => String(account.index) === String(index));
}

function accountLabel(index) {
  const account = accountByIndex(index);
  return account?.name || account?.phone || account?.puid || `账号 ${index}`;
}

function updateCourseSelection(account, course, selected) {
  const key = String(account);
  const courseKey = String(course.index);
  if (!state.selections[key]) state.selections[key] = {};
  if (selected) {
    state.selections[key][courseKey] = {
      account: Number(account),
      accountName: accountLabel(account),
      course: courseKey,
      courseName: course.name || `课程 ${courseKey}`,
    };
  } else {
    delete state.selections[key][courseKey];
    if (!Object.keys(state.selections[key]).length) delete state.selections[key];
  }
  renderSelectionQueue();
}

function selectedQueueJobs() {
  return Object.values(state.selections)
    .flatMap((courses) => Object.values(courses))
    .sort((left, right) => left.account - right.account || Number(left.course) - Number(right.course));
}

function removeSelection(account, course = null) {
  const key = String(account);
  if (course === null) {
    delete state.selections[key];
  } else if (state.selections[key]) {
    delete state.selections[key][String(course)];
    if (!Object.keys(state.selections[key]).length) delete state.selections[key];
  }
  if (elements.accountSelect.value === key) renderCourses(state.courses);
  else renderSelectionQueue();
}

function renderSelectionQueue() {
  const jobs = selectedQueueJobs();
  elements.selectionQueueCount.textContent = `${jobs.length} 个独立任务`;
  elements.selectionQueue.replaceChildren();
  if (!jobs.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state queue-empty";
    empty.innerHTML = '<span aria-hidden="true">＋</span><p>在任意账号下勾选课程</p>';
    elements.selectionQueue.append(empty);
    elements.startJob.disabled = true;
    return;
  }

  const grouped = Map.groupBy
    ? Map.groupBy(jobs, (job) => String(job.account))
    : jobs.reduce((map, job) => map.set(String(job.account), [...(map.get(String(job.account)) || []), job]), new Map());
  for (const [account, accountJobs] of grouped) {
    const group = document.createElement("section");
    group.className = "selection-account";
    const head = document.createElement("div");
    head.className = "selection-account-head";
    const title = document.createElement("strong");
    title.textContent = `${accountLabel(account)} · ${accountJobs.length} 门`;
    const removeAccount = document.createElement("button");
    removeAccount.type = "button";
    removeAccount.className = "selection-remove";
    removeAccount.textContent = "移除账号";
    removeAccount.addEventListener("click", () => removeSelection(account));
    head.append(title, removeAccount);
    const items = document.createElement("div");
    items.className = "selection-items";
    for (const job of accountJobs) {
      const row = document.createElement("div");
      row.className = "selection-item";
      const name = document.createElement("span");
      name.textContent = `${job.course}. ${job.courseName}`;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "selection-remove";
      remove.textContent = "移除";
      remove.addEventListener("click", () => removeSelection(account, job.course));
      row.append(name, remove);
      items.append(row);
    }
    group.append(head, items);
    elements.selectionQueue.append(group);
  }
  elements.startJob.disabled = false;
}

function selectAllCourses(selected) {
  const account = elements.accountSelect.value;
  $$(".course-card input", elements.courseList).forEach((input, index) => {
    input.checked = selected;
    const course = state.courses[index];
    if (course) updateCourseSelection(account, course, selected);
  });
  renderCourses(state.courses);
}

function normalizeLines(lines) {
  if (Array.isArray(lines)) {
    return lines.map((line) => String(line && typeof line === "object" ? (line.text ?? "") : line));
  }
  if (typeof lines === "string") return lines.split(/\r?\n/);
  return [];
}

function formatTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", { hour12: false });
}

function clampPercent(value) {
  const number = Number(value);
  return Number.isFinite(number) ? Math.min(100, Math.max(0, number)) : 0;
}

function calculatePercent(current, total, fallback = 0) {
  const currentNumber = Number(current);
  const totalNumber = Number(total);
  if (Number.isFinite(totalNumber) && totalNumber > 0 && Number.isFinite(currentNumber)) {
    return clampPercent((currentNumber / totalNumber) * 100);
  }
  return clampPercent(fallback);
}

function formatDuration(value) {
  const seconds = Math.max(0, Math.floor(Number(value) || 0));
  const minutes = Math.floor(seconds / 60);
  const remainder = seconds % 60;
  return `${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
}

function normalizeProgressState(progress = state.progress) {
  if (progress?.running === true) return "running";
  const value = String(progress?.state || "").toLowerCase();
  if (["completed", "complete", "finished", "success", "done"].includes(value)) return "completed";
  if (["cancelled", "canceled"].includes(value)) return "cancelled";
  if (["failed", "failure", "error", "interrupted"].includes(value)) return "failed";
  return "idle";
}

function formatPosition(index, total, noun) {
  const hasTotal = Number(total) > 0;
  if (index === null || index === undefined) {
    return hasTotal ? `共 ${total} ${noun}` : "进度范围未知";
  }
  return hasTotal ? `第 ${index} / ${total} ${noun}` : `第 ${index} ${noun}`;
}

function formatTaskValue(task) {
  const current = task?.current;
  const total = task?.total;
  if (current === null || current === undefined) return "等待任务进度";
  const isDuration = task?.unit === "seconds" || task?.type === "video";
  const currentText = isDuration ? formatDuration(current) : String(current);
  if (!hasKnownTotal(task)) return currentText;
  const totalText = isDuration ? formatDuration(total) : String(total);
  return `${currentText} / ${totalText}`;
}

function hasKnownTotal(item) {
  return Number.isFinite(Number(item?.total)) && Number(item.total) > 0;
}

function formatPercent(value) {
  if (!Number.isFinite(value)) return "—";
  return Number.isInteger(value) ? String(value) : value.toFixed(1);
}

function updateProgressTrack(bar, percent, known, active, valueText) {
  const track = bar.parentElement;
  const safePercent = known ? clampPercent(percent) : 0;
  bar.style.width = `${safePercent}%`;
  track.classList.toggle("is-indeterminate", !known && active);
  track.setAttribute("aria-valuenow", String(safePercent));
  track.setAttribute("aria-valuetext", known ? valueText || `${formatPercent(safePercent)}%` : "进度范围未知");
}

function updateMetricRing(ring, percent, known) {
  const safePercent = known ? clampPercent(percent) : 0;
  ring.style.setProperty("--metric-value", `${safePercent * 3.6}deg`);
  ring.classList.toggle("is-unknown", !known);
}

function formatTaskHint(task, known) {
  if (!known) return "正在处理 · 总量暂不可用";
  const current = Math.max(0, Number(task.current) || 0);
  const total = Math.max(0, Number(task.total) || 0);
  if (task.type === "video" || task.unit === "seconds") {
    return `已播放 ${formatDuration(current)} · 剩余 ${formatDuration(Math.max(0, total - current))}`;
  }
  return `已处理 ${current} / ${total}`;
}

function progressForDisplay(progress) {
  if (!progress || typeof progress !== "object") return progress;
  const task = progress.task && typeof progress.task === "object" ? { ...progress.task } : {};
  const isRunningVideo = normalizeProgressState(progress) === "running" && task.type === "video";
  const updatedAt = Date.parse(progress.last_update || "");
  const current = Number(task.current);
  const total = Number(task.total);
  if (isRunningVideo && Number.isFinite(updatedAt) && Number.isFinite(current) && Number.isFinite(total) && total > 0) {
    // 平台只按心跳确认视频进度；心跳间按本机倍速做有上限的视觉插值。
    const elapsed = Math.min(65, Math.max(0, (Date.now() - updatedAt) / 1000));
    if (elapsed >= 0.5) {
      task.current = Math.min(total, current + elapsed * state.videoSpeed);
      task.percent = calculatePercent(task.current, total, task.percent);
      task.estimated = true;
    }
  }
  return { ...progress, task };
}

function isActiveManagedJob(job) {
  return job?.running === true || ["queued", "starting", "running", "stopping"].includes(String(job?.state));
}

function syncTaskChrome() {
  const managedRunning = state.jobs.some(isActiveManagedJob);
  const externalRunning = !managedRunning && state.externalProgress?.running === true;
  const running = managedRunning || externalRunning;
  const progressState = externalRunning
    ? normalizeProgressState(state.externalProgress)
    : normalizeProgressState();
  const failedJobs = state.jobs.filter((job) => ["failed", "interrupted"].includes(String(job.state))).length;
  const completedJobs = state.jobs.filter((job) => String(job.state) === "completed").length;
  const failed = !running && (failedJobs > 0 || progressState === "failed");
  const completed = !running && !failed && progressState === "completed";

  elements.jobDot.className = `status-dot ${
    running ? "is-running" : failed ? "is-failed" : completed ? "is-online" : "is-idle"
  }`;
  elements.jobStatus.textContent = running ? "运行中" : failed ? "失败" : completed ? "已完成" : "空闲";
  elements.jobBadge.className = `badge ${
    running ? "badge-running" : failed ? "badge-failed" : completed ? "badge-running" : "badge-idle"
  }`;
  elements.jobBadge.textContent = managedRunning
    ? `并发执行 · ${state.jobs.filter((job) => job.running).length} 运行 / ${state.jobs.filter((job) => job.state === "queued").length} 排队`
    : externalRunning
      ? "运行中 · 外部任务"
      : failed
        ? `${failedJobs || 1} 个任务失败`
        : completed
          ? `${completedJobs || 1} 个任务已完成`
          : "等待任务";
  elements.jobMeta.textContent = managedRunning
    ? formatLimits(state.limits)
    : externalRunning
      ? `外部进程${state.externalProgress?.pid ? ` PID ${state.externalProgress.pid}` : ""} · ${formatTime(state.externalProgress?.last_update)}`
      : failed
        ? state.progress?.message || "任务异常结束"
        : completed
          ? `完成于 ${formatTime(state.progress?.last_update)}`
          : "尚未启动";

  elements.stopAllJobs.disabled = !managedRunning;
  elements.stopAllJobs.title = managedRunning ? "停止全部运行中或排队任务" : "当前没有可停止的托管任务";
  elements.progressExternalNotice.hidden = !externalRunning;
}

function formatLimits(limits = {}) {
  const globalLimit = limits.max_jobs ?? limits.global ?? "—";
  const accountLimit = limits.max_per_account ?? limits.per_account ?? "—";
  return `全局并发 ${globalLimit} · 单账号 ${accountLimit}`;
}

function renderProgress(progress) {
  state.progress = progress || { detected: false, running: false, state: "idle" };
  const displayProgress = progressForDisplay(state.progress);
  const detected = state.progress.detected === true;
  const status = normalizeProgressState(state.progress);
  const statusLabels = {
    idle: detected ? "空闲" : "等待任务",
    running: "运行中",
    completed: "已完成",
    failed: "失败",
    cancelled: "已取消",
  };
  const task = displayProgress?.task || {};
  const course = state.progress.course || {};
  const chapter = state.progress.chapter || {};
  const batch = state.progress.batch || {};
  const taskKnown = hasKnownTotal(task) || (
    task.percent !== null &&
    task.percent !== undefined &&
    Number.isFinite(Number(task.percent))
  );
  const percent = status === "completed"
    ? 100
    : calculatePercent(task.current, task.total, task.percent);
  const chapterKnown = hasKnownTotal(chapter) && Number.isFinite(Number(chapter.index));
  const chapterPercent = chapterKnown
    ? calculatePercent(chapter.index, chapter.total)
    : 0;
  const batchKnown = hasKnownTotal(batch);
  const batchPercent = batchKnown && batch.percent !== null && batch.percent !== undefined && Number.isFinite(Number(batch.percent))
    ? clampPercent(batch.percent)
    : calculatePercent(batch.current, batch.total);
  const typeLabels = { video: "视频任务", document: "文档任务", question: "题目任务" };

  elements.progressCard.dataset.state = status;
  elements.progressStatus.className = `progress-status is-${status}`;
  elements.progressStatus.textContent = statusLabels[status];
  elements.progressMessage.textContent = state.progress.message || (
    status === "running"
      ? "任务正在执行"
      : status === "completed"
        ? "本批任务已经完成"
        : status === "cancelled"
          ? "任务已取消"
        : status === "failed"
          ? "任务执行失败，请查看日志"
          : "暂无正在执行的任务"
  );
  elements.progressSource.textContent = detected
    ? `${task.estimated ? "本机实时估算" : ["runtime", "runtime_status"].includes(state.progress.source) ? "实时状态" : state.progress.source === "log" ? "日志推断" : "任务状态"}${state.progress.pid ? ` · PID ${state.progress.pid}` : ""}`
    : "尚未检测";
  elements.progressUpdated.textContent = `${task.estimated ? "最近平台上报" : "最后更新"} ${formatTime(state.progress.last_update)}`;

  elements.progressCourse.textContent = course.name || "—";
  elements.progressCourse.title = course.name || "";
  elements.progressCourseMeta.textContent = detected
    ? formatPosition(course.index, Number(course.total) > 0 ? course.total : batch.total, "门")
    : "等待课程信息";
  elements.progressChapter.textContent = [chapter.label, chapter.name].filter(Boolean).join(" · ") || "—";
  elements.progressChapter.title = [chapter.label, chapter.name].filter(Boolean).join(" · ");
  elements.progressChapterMeta.textContent = detected
    ? formatPosition(chapter.index, chapter.total, "章")
    : "等待章节信息";
  elements.progressTaskType.textContent = typeLabels[task.type] || "当前任务";
  elements.progressLiveLabel.textContent = task.estimated ? "播放估算" : status === "running" ? "实时跟进" : "最终状态";
  elements.progressTaskTitle.textContent = task.title || "—";
  elements.progressTaskTitle.title = task.title || "";
  elements.progressTaskValue.textContent = detected ? formatTaskValue(task) : "0 / 0";
  elements.progressTaskHint.textContent = detected
    ? formatTaskHint(task, hasKnownTotal(task))
    : "等待进度数据";

  elements.progressPercent.textContent = taskKnown || status === "completed" ? formatPercent(percent) : "—";
  updateProgressTrack(
    elements.progressBar,
    percent,
    taskKnown || status === "completed",
    status === "running",
    formatTaskValue(task),
  );

  elements.progressChapterPercent.textContent = chapterKnown ? `${formatPercent(chapterPercent)}%` : "—";
  updateProgressTrack(
    elements.progressChapterBar,
    chapterPercent,
    chapterKnown,
    status === "running",
    chapterKnown ? formatPosition(chapter.index, chapter.total, "章") : "",
  );

  elements.progressBatchPercent.textContent = batchKnown ? `${formatPercent(batchPercent)}%` : "—";
  elements.progressBatchLabel.textContent = batchKnown
    ? `第 ${batch.current ?? 0} / ${batch.total} 门课程`
    : "批次范围暂不可用";
  elements.progressBatchHint.textContent = batchKnown
    ? `已完成 ${batch.completed ?? 0} 门${batch.failed ? ` · 失败 ${batch.failed} 门` : ""}`
    : state.progress.source === "log"
      ? "旧命令行任务只能推断当前课程"
      : "等待结构化批次进度";
  updateProgressTrack(
    elements.progressBatchBar,
    batchPercent,
    batchKnown,
    status === "running",
    batchKnown ? `${batch.current ?? 0} / ${batch.total}` : "",
  );
  syncTaskChrome();
}

async function refreshExternalProgress(showError = false) {
  try {
    state.externalProgress = await api("/api/progress");
    renderAggregateMetrics();
    if (!state.jobs.some(isActiveManagedJob) && !state.selectedJobExplicit) {
      renderProgress(state.externalProgress);
    }
  } catch (error) {
    if (showError) toast(error.message, "error", "进度加载失败");
  }
}

function normalizeManagedProgress(job) {
  const progress = job?.progress && typeof job.progress === "object" ? { ...job.progress } : {};
  progress.detected = true;
  progress.running = job?.running === true;
  progress.state = String(job?.state) === "cancelled"
    ? "cancelled"
    : progress.state || job?.state || (job?.running ? "running" : "idle");
  progress.source = "managed_jobs";
  progress.pid = progress.pid ?? job?.pid ?? null;
  progress.last_update = progress.last_update || job?.finished_at || job?.started_at || null;
  progress.message = progress.message || managedStateLabel(job?.state);
  progress.selection = progress.selection || String(job?.course ?? "");
  progress.course = progress.course || {
    name: job?.course_name || `课程 ${job?.course ?? "—"}`,
    index: 1,
    total: 1,
  };
  progress.chapter = progress.chapter || { label: null, name: null, index: 0, total: 0 };
  progress.task = progress.task || { type: null, title: null, current: 0, total: 0, percent: 0, unit: null };
  progress.batch = progress.batch || {
    current: job?.state === "completed" ? 1 : 0,
    total: 1,
    completed: job?.state === "completed" ? 1 : 0,
    failed: ["failed", "interrupted", "cancelled"].includes(String(job?.state)) ? 1 : 0,
    percent: job?.state === "completed" ? 100 : 0,
  };
  progress.counters = progress.counters || { videos: 0, documents: 0, questions: 0 };
  return progress;
}

function managedStateLabel(value) {
  const labels = {
    queued: "排队中",
    starting: "启动中",
    running: "运行中",
    stopping: "停止中",
    completed: "已完成",
    failed: "失败",
    interrupted: "已中断",
    cancelled: "已取消",
  };
  return labels[String(value)] || String(value || "等待中");
}

function managedJobPercent(job) {
  if (String(job.state) === "completed") return 100;
  const progress = progressForDisplay(normalizeManagedProgress(job));
  if (hasKnownTotal(progress.task)) return calculatePercent(progress.task.current, progress.task.total, progress.task.percent);
  if (hasKnownTotal(progress.batch)) return calculatePercent(progress.batch.current, progress.batch.total, progress.batch.percent);
  return clampPercent(progress.task?.percent ?? progress.batch?.percent ?? 0);
}

function renderAggregateMetrics() {
  const jobs = state.jobs;
  const active = jobs.filter(isActiveManagedJob);
  const running = jobs.filter((job) => ["starting", "running", "stopping"].includes(String(job.state))).length;
  const queued = jobs.filter((job) => String(job.state) === "queued").length;
  const activeAccounts = new Set(active.map((job) => String(job.account))).size;
  const completed = jobs.filter((job) => String(job.state) === "completed").length;
  const failed = jobs.filter((job) => ["failed", "cancelled", "interrupted"].includes(String(job.state))).length;
  const globalLimit = Number(state.limits.max_jobs) || 0;
  const externalOnly = !active.length && state.externalProgress?.running === true;
  const runningDisplay = running + (externalOnly ? 1 : 0);
  const totalDisplay = jobs.length + (externalOnly && !jobs.length ? 1 : 0);
  const counters = jobs.reduce(
    (sum, job) => {
      const item = job.progress?.counters || {};
      sum.videos += Number(item.videos) || 0;
      sum.documents += Number(item.documents) || 0;
      sum.questions += Number(item.questions) || 0;
      return sum;
    },
    { videos: 0, documents: 0, questions: 0 },
  );
  if (externalOnly) {
    const externalCounters = state.externalProgress?.counters || {};
    counters.videos += Number(externalCounters.videos) || 0;
    counters.documents += Number(externalCounters.documents) || 0;
    counters.questions += Number(externalCounters.questions) || 0;
  }

  elements.metricTaskValue.textContent = String(runningDisplay);
  elements.metricTaskMeta.textContent = globalLimit ? `全局上限 ${globalLimit}` : externalOnly ? "外部 CLI 正在运行" : "并发限制加载中";
  const runningPercent = globalLimit ? calculatePercent(runningDisplay, globalLimit) : 0;
  elements.metricTaskRingValue.textContent = globalLimit ? `${Math.round(runningPercent)}%` : "—";
  updateMetricRing(elements.metricTaskRing, runningPercent, globalLimit > 0);

  elements.metricChapterValue.textContent = String(activeAccounts);
  elements.metricChapterMeta.textContent = activeAccounts ? `${activeAccounts} 个账号存在活动任务` : "暂无账号执行任务";
  const accountTotal = state.accounts.length;
  const accountPercent = accountTotal ? calculatePercent(activeAccounts, accountTotal) : 0;
  elements.metricChapterRingValue.textContent = accountTotal ? `${Math.round(accountPercent)}%` : "—";
  updateMetricRing(elements.metricChapterRing, accountPercent, accountTotal > 0);

  elements.metricBatchValue.textContent = String(queued);
  elements.metricBatchMeta.textContent = queued ? `${queued} 个任务等待调度` : "没有排队任务";
  const activeTotal = running + queued;
  const queuePercent = activeTotal ? calculatePercent(queued, activeTotal) : 0;
  elements.metricBatchRingValue.textContent = activeTotal ? `${Math.round(queuePercent)}%` : "—";
  updateMetricRing(elements.metricBatchRing, queuePercent, activeTotal > 0);

  elements.metricProcessedValue.textContent = String(totalDisplay);
  elements.progressVideos.textContent = String(counters.videos);
  elements.progressDocuments.textContent = String(counters.documents);
  elements.progressQuestions.textContent = String(counters.questions);
  elements.metricProcessedValue.title = `完成 ${completed} · 失败/取消 ${failed}`;
}

function renderManagedJobs() {
  renderAggregateMetrics();
  const jobs = state.jobs;
  const running = jobs.filter((job) => job.running).length;
  const queued = jobs.filter((job) => String(job.state) === "queued").length;
  const completed = jobs.filter((job) => String(job.state) === "completed").length;
  const failed = jobs.filter((job) => ["failed", "interrupted"].includes(String(job.state))).length;
  const cancelled = jobs.filter((job) => String(job.state) === "cancelled").length;
  elements.managedJobsSummary.textContent = jobs.length
    ? `${jobs.length} 个任务 · ${running} 运行 · ${queued} 排队 · ${completed} 完成${failed ? ` · ${failed} 失败` : ""}${cancelled ? ` · ${cancelled} 取消` : ""}`
    : "暂无托管任务";
  elements.concurrencyLimits.textContent = formatLimits(state.limits);
  elements.queueLimitHint.textContent = state.launchFeedback || `${formatLimits(state.limits)}，超出后自动排队`;
  updateJobFilterOptions();
  const scrollTop = elements.managedJobList.scrollTop;
  const focusedJobId = document.activeElement?.closest?.("[data-job-id]")?.dataset.jobId || null;
  const focusedAction = document.activeElement?.classList?.contains("managed-job-stop") ? "managed-job-stop" : "managed-job-details";
  const { visible, totalMatched, hiddenHistory } = visibleManagedJobs();
  elements.jobVisibleCount.textContent = `显示 ${visible.length} / ${totalMatched} 项`;
  elements.jobShowMore.hidden = hiddenHistory <= 0;
  elements.jobShowMore.textContent = hiddenHistory > 0 ? `显示更多历史任务（还有 ${hiddenHistory} 项）` : "显示更多历史任务";
  elements.managedJobList.replaceChildren();

  if (!visible.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state compact-empty";
    empty.innerHTML = `<span aria-hidden="true">◇</span><p>${jobs.length ? "没有符合当前筛选的任务" : "启动任务后将在这里显示独立进度"}</p>`;
    elements.managedJobList.append(empty);
    syncTaskChrome();
    return;
  }

  for (const job of visible) {
    const card = document.createElement("article");
    card.className = `managed-job-card${String(job.job_id) === String(state.selectedJobId) ? " is-selected" : ""}`;
    card.dataset.jobId = String(job.job_id);

    const head = document.createElement("div");
    head.className = "managed-job-head";
    const identity = document.createElement("div");
    identity.className = "managed-job-identity";
    const account = document.createElement("small");
    account.textContent = job.account_name || `账号 ${job.account}`;
    const title = document.createElement("strong");
    title.textContent = job.course_name || `课程 ${job.course}`;
    identity.append(account, title);
    const badge = document.createElement("span");
    badge.className = `job-state is-${String(job.state || "idle")}`;
    badge.textContent = managedStateLabel(job.state);
    head.append(identity, badge);

    const meta = document.createElement("div");
    meta.className = "managed-job-meta";
    const process = document.createElement("code");
    process.textContent = job.pid ? `PID ${job.pid}` : `任务 ${String(job.job_id).slice(0, 8)}`;
    meta.append(process);
    if (Number(job.queue_position) > 0) {
      const position = document.createElement("code");
      position.textContent = `排队 #${job.queue_position}`;
      meta.append(position);
    }
    const progress = progressForDisplay(normalizeManagedProgress(job));
    const chapter = document.createElement("div");
    chapter.className = "managed-job-line";
    chapter.innerHTML = "<span>章节</span><strong></strong>";
    $("strong", chapter).textContent = [progress.chapter?.label, progress.chapter?.name].filter(Boolean).join(" · ") || (job.state === "queued" ? "等待调度" : "尚未进入章节");
    const task = document.createElement("div");
    task.className = "managed-job-line";
    task.innerHTML = "<span>任务</span><strong></strong>";
    $("strong", task).textContent = progress.task?.title || progress.message || managedStateLabel(job.state);
    const percent = managedJobPercent(job);
    const track = document.createElement("div");
    track.className = "progress-track managed-job-track";
    const fill = document.createElement("span");
    fill.style.width = `${percent}%`;
    track.append(fill);
    const caption = document.createElement("div");
    caption.className = "managed-job-progress-caption";
    const message = document.createElement("span");
    message.textContent = formatTaskValue(progress.task);
    const value = document.createElement("strong");
    value.textContent = `${formatPercent(percent)}%`;
    caption.append(message, value);
    const actions = document.createElement("div");
    actions.className = "managed-job-card-actions";
    const details = document.createElement("button");
    details.type = "button";
    details.className = "managed-job-details button button-secondary";
    details.textContent = "查看详情";
    details.addEventListener("click", () => selectManagedJob(job.job_id));
    const stop = document.createElement("button");
    stop.type = "button";
    stop.className = "managed-job-stop";
    stop.textContent = job.state === "queued" ? "取消排队" : "停止";
    stop.disabled = !["queued", "starting", "running"].includes(String(job.state));
    stop.addEventListener("click", () => void stopManagedJob(job.job_id, stop));
    actions.append(details, stop);
    card.append(head, meta, chapter, task, track, caption, actions);
    elements.managedJobList.append(card);
  }
  elements.managedJobList.scrollTop = scrollTop;
  if (focusedJobId) $(`[data-job-id="${focusedJobId}"] .${focusedAction}`, elements.managedJobList)?.focus({ preventScroll: true });
  syncTaskChrome();
}

function updateJobFilterOptions() {
  const accounts = new Map();
  for (const job of state.jobs) accounts.set(String(job.account), job.account_name || `账号 ${job.account}`);
  const signature = JSON.stringify([...accounts]);
  if (elements.jobFilterAccount.dataset.signature !== signature) {
    elements.jobFilterAccount.replaceChildren(new Option("全部账号", "all"));
    for (const [value, label] of accounts) elements.jobFilterAccount.append(new Option(label, value));
    elements.jobFilterAccount.dataset.signature = signature;
  }
  if (!accounts.has(state.jobView.account)) state.jobView.account = "all";
  elements.jobFilterAccount.value = state.jobView.account;
  if (elements.jobFilterState.options.length === 1) {
    for (const [value, label] of Object.entries({ queued:"排队中", starting:"启动中", running:"运行中", stopping:"停止中", completed:"已完成", failed:"失败", cancelled:"已取消" })) {
      elements.jobFilterState.append(new Option(label, value));
    }
  }
  elements.jobFilterState.value = state.jobView.status;
}

function visibleManagedJobs() {
  const activeOrder = { running: 0, starting: 1, queued: 2, stopping: 3 };
  const query = state.jobView.query.trim().toLowerCase();
  const matched = state.jobs.filter((job) => {
    const active = isActiveManagedJob(job);
    if (state.jobView.scope === "active" && !active) return false;
    if (state.jobView.scope === "history" && active) return false;
    if (state.jobView.account !== "all" && String(job.account) !== state.jobView.account) return false;
    if (state.jobView.status !== "all" && String(job.state) !== state.jobView.status) return false;
    return !query || [job.account_name, job.course_name, job.course, job.job_id].some((value) => String(value || "").toLowerCase().includes(query));
  });
  matched.sort((left, right) => {
    const leftActive = isActiveManagedJob(left), rightActive = isActiveManagedJob(right);
    if (leftActive !== rightActive) return leftActive ? -1 : 1;
    if (leftActive) {
      const rank = (activeOrder[left.state] ?? 9) - (activeOrder[right.state] ?? 9);
      if (rank) return rank;
      if (left.state === "queued") return (left.queue_position || 9999) - (right.queue_position || 9999);
    }
    return String(right.finished_at || right.started_at || "").localeCompare(String(left.finished_at || left.started_at || ""));
  });
  const active = matched.filter(isActiveManagedJob);
  const history = matched.filter((job) => !isActiveManagedJob(job));
  const visibleHistory = history.slice(0, state.jobView.terminalLimit);
  return { visible: state.jobView.scope === "active" ? active : [...active, ...visibleHistory], totalMatched: matched.length, hiddenHistory: history.length - visibleHistory.length };
}

function selectManagedJob(jobId) {
  state.selectedJobId = String(jobId);
  state.selectedJobExplicit = true;
  const job = state.jobs.find((item) => String(item.job_id) === state.selectedJobId);
  if (job) {
    renderProgress(normalizeManagedProgress(job));
    elements.selectedTaskHeading.textContent = "选中任务详情";
    elements.selectedTaskContext.textContent = `${job.account_name || `账号 ${job.account}`} · ${job.course_name || job.course}`;
  }
  elements.showExternalProgress.hidden = !(state.externalProgress?.running === true);
  renderManagedJobs();
  void refreshSelectedJobDetails(false);
}

function showExternalProgress() {
  state.selectedJobId = null;
  state.selectedJobExplicit = false;
  state.detailRequestSequence += 1;
  elements.selectedTaskHeading.textContent = "外部 CLI 任务";
  elements.selectedTaskContext.textContent = "当前未托管的命令行任务进度";
  elements.showExternalProgress.hidden = true;
  if (state.externalProgress) renderProgress(state.externalProgress);
  renderManagedJobs();
  renderJobLog({}, { lines: [] });
}

function renderJobLog(detail = {}, logPayload = {}) {
  const command = detail.command || logPayload.command;
  elements.jobCommand.textContent = Array.isArray(command) ? command.join(" ") : command || "—";
  const lines = normalizeLines(logPayload.lines ?? logPayload.logs ?? detail.lines ?? logPayload);
  const signature = `${state.selectedJobId || "external"}:${lines.length}:${lines.at(-1) || ""}`;
  if (signature === state.logSignature) return;
  const nearBottom = elements.jobLog.scrollHeight - elements.jobLog.scrollTop - elements.jobLog.clientHeight < 80;
  $("code", elements.jobLog).textContent = lines.length ? lines.join("\n") : "等待任务输出…";
  elements.logLineCount.textContent = `${lines.length} 行`;
  state.logSignature = signature;
  if (nearBottom || detail.running) elements.jobLog.scrollTop = elements.jobLog.scrollHeight;
}

async function refreshSelectedJobDetails(showError = false) {
  if (!state.selectedJobId) {
    elements.jobCommand.textContent = "—";
    renderJobLog({}, { lines: [] });
    return;
  }
  const requestedJobId = String(state.selectedJobId);
  if (state.detailInFlight.has(requestedJobId)) return;
  state.detailInFlight.add(requestedJobId);
  const requestSequence = ++state.detailRequestSequence;
  const id = encodeURIComponent(requestedJobId);
  const logState = state.jobLogs[requestedJobId] || { after: 0, lines: [] };
  state.jobLogs[requestedJobId] = logState;
  try {
    const isCurrent = () => state.selectedJobId === requestedJobId && requestSequence === state.detailRequestSequence;
    const detailRequest = api(`/api/jobs/${id}`, { timeoutMs: 5000 }).then((payload) => {
      if (!isCurrent()) return;
      const detail = payload?.job || payload || {};
      state.jobDetails[requestedJobId] = detail;
      renderJobLog(detail, { lines: logState.lines });
      if (detail.progress) renderProgress(normalizeManagedProgress(detail));
    });
    const logRequest = api(`/api/jobs/${id}/logs?after=${logState.after}&limit=1000`, { timeoutMs: 5000 }).then((logs) => {
      if (!isCurrent()) return;
      if (logs?.truncated) logState.lines = [];
      const additions = normalizeLines(logs?.lines);
      if (additions.length) logState.lines.push(...additions);
      if (logState.lines.length > 2000) logState.lines.splice(0, logState.lines.length - 2000);
      if (Number.isFinite(Number(logs?.next_seq))) logState.after = Number(logs.next_seq);
      renderJobLog(state.jobDetails[requestedJobId] || {}, { lines: logState.lines });
    });
    const results = await Promise.allSettled([detailRequest, logRequest]);
    if (showError && results.every((result) => result.status === "rejected")) {
      const error = results[0].reason;
      toast(error?.message || "任务详情请求失败", "error", "任务详情加载失败");
    }
  } finally {
    state.detailInFlight.delete(requestedJobId);
  }
}

async function refreshJobs(showError = false, force = false) {
  if (state.jobsPolling) {
    if (force) state.jobsRefreshPending = true;
    return;
  }
  state.jobsPolling = true;
  try {
    const payload = (await api("/api/jobs", { timeoutMs: 5000 })) || {};
    state.jobs = Array.isArray(payload.jobs) ? payload.jobs : [];
    state.jobsSummary = payload.summary || {};
    state.limits = payload.limits || {};
    if (state.selectedJobId && !state.jobs.some((job) => String(job.job_id) === String(state.selectedJobId))) {
      state.selectedJobId = null;
      state.selectedJobExplicit = false;
    }
    const activeJobs = state.jobs.filter(isActiveManagedJob);
    const selected = state.jobs.find((job) => String(job.job_id) === String(state.selectedJobId));
    if (selected && !state.selectedJobExplicit && !isActiveManagedJob(selected)) {
      state.selectedJobId = null;
    }
    if (!state.selectedJobId && activeJobs.length) {
      const preferred = activeJobs.find((job) => job.running) || activeJobs[0];
      state.selectedJobId = String(preferred.job_id);
      state.selectedJobExplicit = false;
    }
    renderManagedJobs();
    if (!activeJobs.length) void refreshExternalProgress(false);
    if (state.selectedJobId) {
      const current = state.jobs.find((job) => String(job.job_id) === String(state.selectedJobId));
      if (current) {
        renderProgress(normalizeManagedProgress(current));
        elements.selectedTaskContext.textContent = `${current.account_name || `账号 ${current.account}`} · ${current.course_name || current.course}`;
      }
      void refreshSelectedJobDetails(false);
    } else if (!activeJobs.length) {
      elements.selectedTaskHeading.textContent = "外部 CLI 任务";
      elements.selectedTaskContext.textContent = "没有活动托管任务时自动显示外部任务";
    }
  } catch (error) {
    if (showError) toast(error.message, "error", "任务列表加载失败");
  } finally {
    state.jobsPolling = false;
    if (state.jobsRefreshPending) {
      state.jobsRefreshPending = false;
      void refreshJobs(showError, false);
    }
  }
}

function setJobScope(scope, render = true) {
  state.jobView.scope = ["active", "all", "history"].includes(scope) ? scope : "active";
  state.jobView.terminalLimit = 12;
  $$('[data-job-scope]').forEach((item) => {
    const active = item.dataset.jobScope === state.jobView.scope;
    item.classList.toggle("is-active", active);
    item.setAttribute("aria-selected", String(active));
  });
  if (render) renderManagedJobs();
}

async function startJob() {
  const jobs = selectedQueueJobs();
  if (!jobs.length) {
    toast("请至少在一个账号下勾选一门课程。", "error", "无法启动");
    return;
  }
  setBusy(elements.startJob, true, "正在加入队列…");
  try {
    const result = await api("/api/jobs/start", {
      method: "POST",
      body: {
        jobs: jobs.map((job) => ({
          account: job.account,
          course: job.course,
          course_name: job.courseName,
        })),
      },
    });
    const accepted = Array.isArray(result?.accepted) ? result.accepted : [];
    const rejected = Array.isArray(result?.rejected) ? result.rejected : [];
    for (const job of accepted) {
      const account = String(job.account);
      if (!state.selections[account]) continue;
      delete state.selections[account][String(job.course)];
      if (!Object.keys(state.selections[account]).length) delete state.selections[account];
    }
    renderCourses(state.courses);
    if (accepted.length) {
      toast(`${accepted.length} 个独立任务已加入并发队列。`, "success", "启动成功");
      const running = accepted.filter((job) => ["starting", "running"].includes(String(job.state))).length;
      const queued = accepted.filter((job) => String(job.state) === "queued").length;
      state.launchFeedback = `本批已接收 ${accepted.length} 个任务 · ${running} 个启动 · ${queued} 个排队`;
      const preferred = accepted.find((job) => ["starting", "running"].includes(String(job.state))) || accepted[0];
      state.selectedJobId = preferred?.job_id ? String(preferred.job_id) : null;
      state.selectedJobExplicit = false;
      setJobScope("all", false);
    }
    if (rejected.length) {
      const detail = rejected.slice(0, 3).map((item) => item.message || item.code).join("；");
      toast(`${rejected.length} 个任务未加入：${detail}`, "error", "部分任务被拒绝");
    }
    await refreshJobs(true, true);
    renderManagedJobs();
    if (accepted.length) {
      $(".managed-jobs-section")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  } catch (error) {
    toast(error.message, "error", "启动失败");
  } finally {
    setBusy(elements.startJob, false);
    renderSelectionQueue();
  }
}

async function stopManagedJob(jobId, button) {
  setBusy(button, true, "停止中…");
  try {
    await api(`/api/jobs/${encodeURIComponent(jobId)}/stop`, { method: "POST" });
    toast("已发送单任务停止请求。", "success", "停止中");
    await refreshJobs(true, true);
  } catch (error) {
    toast(error.message, "error", "停止失败");
  } finally {
    setBusy(button, false);
  }
}

async function stopAllJobs() {
  setBusy(elements.stopAllJobs, true, "停止中…");
  try {
    await api("/api/jobs/stop-all", { method: "POST" });
    toast("已向全部运行中和排队任务发送停止请求。", "success", "停止全部");
    await refreshJobs(true, true);
  } catch (error) {
    toast(error.message, "error", "停止全部失败");
  } finally {
    setBusy(elements.stopAllJobs, false);
    syncTaskChrome();
  }
}

function deepClone(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

function getPath(object, path) {
  return path.split(".").reduce((current, part) => current?.[part], object);
}

function setPath(object, path, value) {
  const parts = path.split(".");
  let current = object;
  for (const part of parts.slice(0, -1)) {
    if (!current[part] || typeof current[part] !== "object" || Array.isArray(current[part])) {
      current[part] = {};
    }
    current = current[part];
  }
  current[parts.at(-1)] = value;
}

function populateConfig(config) {
  $$('[data-config]', elements.configForm).forEach((control) => {
    const value = getPath(config, control.dataset.config);
    if (control.type === "checkbox") {
      control.checked = value === true;
    } else {
      control.value = value === null || value === undefined
        ? (control.dataset.default ?? "")
        : String(value);
    }
  });
  renderSearchers(Array.isArray(config.searchers) ? config.searchers : []);
}

function parseControlValue(control) {
  if (control.type === "checkbox") return control.checked;
  const raw = control.value.trim();
  if (raw === "" && control.dataset.default !== undefined) return Number(control.dataset.default);
  if (raw === "" && control.dataset.nullable === "true") return null;
  if (control.type === "number") return raw === "" ? 0 : Number(raw);
  return raw;
}

async function loadConfig(showToast = false) {
  const button = $("#reload-config");
  setBusy(button, true);
  try {
    state.config = (await api("/api/config")) || {};
    populateConfig(state.config);
    if (showToast) toast("已从磁盘重新加载配置。", "success", "加载完成");
  } catch (error) {
    toast(error.message, "error", "配置加载失败");
  } finally {
    setBusy(button, false);
  }
}

async function saveConfig() {
  if (state.config === null) {
    toast("配置尚未加载，请稍后重试。", "error", "无法保存");
    return;
  }
  if (!elements.configForm.reportValidity()) return;
  const button = $("#save-config");
  setBusy(button, true, "保存中…");
  try {
    const config = deepClone(state.config);
    $$('[data-config]', elements.configForm).forEach((control) => {
      setPath(config, control.dataset.config, parseControlValue(control));
    });
    config.searchers = collectSearchers();
    const result = await api("/api/config", { method: "PUT", body: config });
    state.config = result?.config || config;
    populateConfig(state.config);
    toast("配置已写入本地文件。", "success", "保存成功");
  } catch (error) {
    toast(error.message, "error", "配置保存失败");
  } finally {
    setBusy(button, false);
  }
}

function defaultSearcher(type) {
  const result = { type };
  for (const definition of searcherTypes[type]?.fields || []) {
    result[definition.name] = deepClone(definition.defaultValue);
  }
  return result;
}

function renderSearchers(searchers) {
  elements.searcherList.replaceChildren();
  for (const searcher of searchers) addSearcherCard(searcher);
  updateSearcherEmpty();
  refreshSearcherOrder();
}

function addSearcherCard(searcher = defaultSearcher("jsonFileSearcher")) {
  const card = document.createElement("article");
  card.className = "searcher-card";
  card._data = deepClone(searcher);

  const head = document.createElement("div");
  head.className = "searcher-card-head";
  const order = document.createElement("span");
  order.className = "searcher-order";
  const select = document.createElement("select");
  select.className = "searcher-type";
  select.setAttribute("aria-label", "搜索器类型");
  for (const [value, definition] of Object.entries(searcherTypes)) {
    select.append(new Option(definition.label, value));
  }
  const currentType = String(searcher.type || "jsonFileSearcher");
  if (!searcherTypes[currentType]) {
    select.append(new Option(`未知类型：${currentType}`, currentType));
  }
  select.value = currentType;

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove-searcher";
  remove.textContent = "移除";
  remove.addEventListener("click", () => {
    card.remove();
    refreshSearcherOrder();
    updateSearcherEmpty();
  });
  head.append(order, select, remove);

  const fields = document.createElement("div");
  fields.className = "searcher-fields";
  card.append(head, fields);
  elements.searcherList.append(card);
  renderSearcherFields(card, currentType, searcher);

  select.addEventListener("change", () => {
    card._data = defaultSearcher(select.value);
    renderSearcherFields(card, select.value, card._data);
  });
  refreshSearcherOrder();
  updateSearcherEmpty();
}

function renderSearcherFields(card, type, data) {
  const container = $(".searcher-fields", card);
  container.replaceChildren();
  const definition = searcherTypes[type];
  if (!definition) {
    const note = document.createElement("p");
    note.className = "muted wide";
    note.textContent = "该类型不在当前界面的字段清单中，保存时会保留已有值。";
    container.append(note);
    return;
  }
  if (!definition.fields.length) {
    const note = document.createElement("p");
    note.className = "muted wide";
    note.textContent = "此搜索器无需额外配置。";
    container.append(note);
    return;
  }

  for (const item of definition.fields) {
    const label = document.createElement("label");
    label.className = `input-field${item.wide ? " wide" : ""}`;
    const title = document.createElement("span");
    title.textContent = item.label;
    let control;
    if (item.kind === "textarea" || item.kind === "json") {
      control = document.createElement("textarea");
    } else if (item.kind === "method") {
      control = document.createElement("select");
      control.append(new Option("POST", "POST"), new Option("GET", "GET"));
    } else {
      control = document.createElement("input");
      control.type = item.kind === "url" ? "url" : item.kind;
      if (item.kind === "number") control.step = "1";
    }
    control.dataset.searcherField = item.name;
    control.dataset.fieldKind = item.kind;
    const value = data[item.name] ?? item.defaultValue;
    control.value = item.kind === "json" ? JSON.stringify(value || {}, null, 2) : String(value ?? "");
    label.append(title, control);
    container.append(label);
  }
}

function collectSearchers() {
  return $$(".searcher-card", elements.searcherList).map((card, index) => {
    const type = $(".searcher-type", card).value;
    const result = { ...(card._data || {}), type };
    $$('[data-searcher-field]', card).forEach((control) => {
      const kind = control.dataset.fieldKind;
      const name = control.dataset.searcherField;
      if (kind === "json") {
        const raw = control.value.trim();
        try {
          result[name] = raw ? JSON.parse(raw) : {};
        } catch (error) {
          throw new Error(`第 ${index + 1} 个搜索器的“${name}”不是有效 JSON：${error.message}`);
        }
      } else if (kind === "number") {
        result[name] = Number(control.value);
      } else {
        result[name] = control.value;
      }
    });
    return result;
  });
}

function refreshSearcherOrder() {
  $$(".searcher-card", elements.searcherList).forEach((card, index) => {
    $(".searcher-order", card).textContent = String(index + 1).padStart(2, "0");
  });
}

function updateSearcherEmpty() {
  elements.searcherEmpty.hidden = elements.searcherList.children.length > 0;
}

function handleLoginKeydown(event) {
  if (!state.auth.open) return;
  if (event.key === "Escape") {
    event.preventDefault();
    closeLogin();
    return;
  }
  if (event.key !== "Tab") return;
  const focusable = $$('button:not(:disabled), input:not(:disabled), [tabindex]:not([tabindex="-1"])', elements.loginDialog)
    .filter((node) => !node.hidden && node.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable.at(-1);
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
}

function bindEvents() {
  $$("[data-view-target]").forEach((button) => {
    button.addEventListener("click", () => switchView(button.dataset.viewTarget));
  });
  window.addEventListener("hashchange", () => switchView(location.hash.slice(1)));
  $("#refresh-accounts").addEventListener("click", () => loadAccounts(true));
  $("#refresh-courses").addEventListener("click", () => loadCourses(true));
  elements.accountSelect.addEventListener("change", () => {
    updateAccountSessionUI();
    void loadCourses(false);
  });
  elements.openLogin.addEventListener("click", () => openLogin("add", null, elements.openLogin));
  elements.reloginAccount.addEventListener("click", () => void reloginSelectedAccount());
  $$('[data-login-method]', elements.loginDialog).forEach((tab) => {
    tab.addEventListener("click", () => switchLoginMethod(tab.dataset.loginMethod));
  });
  $$('[data-login-close]', elements.loginDialog).forEach((button) => {
    button.addEventListener("click", () => closeLogin());
  });
  $("#login-close").addEventListener("click", () => closeLogin());
  $("#qr-cancel").addEventListener("click", () => closeLogin());
  elements.qrRefresh.addEventListener("click", () => void createQrFlow());
  elements.passwordForm.addEventListener("submit", submitPasswordLogin);
  $("#toggle-login-password").addEventListener("click", (event) => {
    const visible = elements.loginPassword.type === "text";
    elements.loginPassword.type = visible ? "password" : "text";
    event.currentTarget.textContent = visible ? "显示" : "隐藏";
    event.currentTarget.setAttribute("aria-label", visible ? "显示密码" : "隐藏密码");
    elements.loginPassword.focus();
  });
  document.addEventListener("keydown", handleLoginKeydown);
  $("#select-all-courses").addEventListener("click", () => selectAllCourses(true));
  $("#clear-courses").addEventListener("click", () => selectAllCourses(false));
  $("#clear-selection-queue").addEventListener("click", () => {
    state.selections = {};
    renderCourses(state.courses);
  });
  elements.startJob.addEventListener("click", startJob);
  elements.stopAllJobs.addEventListener("click", stopAllJobs);
  $$('[data-job-scope]').forEach((button) => {
    button.addEventListener("click", () => setJobScope(button.dataset.jobScope));
  });
  elements.jobFilterAccount.addEventListener("change", () => {
    state.jobView.account = elements.jobFilterAccount.value;
    state.jobView.terminalLimit = 12;
    renderManagedJobs();
  });
  elements.jobFilterState.addEventListener("change", () => {
    state.jobView.status = elements.jobFilterState.value;
    state.jobView.terminalLimit = 12;
    renderManagedJobs();
  });
  elements.jobSearch.addEventListener("input", () => {
    state.jobView.query = elements.jobSearch.value;
    state.jobView.terminalLimit = 12;
    renderManagedJobs();
  });
  elements.jobShowMore.addEventListener("click", () => {
    state.jobView.terminalLimit += 12;
    renderManagedJobs();
  });
  elements.showExternalProgress.addEventListener("click", showExternalProgress);
  $("#scroll-log-bottom").addEventListener("click", () => {
    elements.jobLog.scrollTop = elements.jobLog.scrollHeight;
  });
  $("#reload-config").addEventListener("click", () => loadConfig(true));
  $("#save-config").addEventListener("click", saveConfig);
  elements.configForm.addEventListener("submit", (event) => event.preventDefault());
  $("#add-searcher").addEventListener("click", () => addSearcherCard());
  window.addEventListener("focus", () => void refreshJobs(false, true));
  window.addEventListener("online", () => void refreshJobs(false, true));
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void refreshJobs(false, true);
  });
}

async function init() {
  bindEvents();
  switchView(location.hash.slice(1));
  await Promise.allSettled([
    refreshHealth(true),
    refreshRuntimeSettings(),
    loadAccounts(false),
    refreshJobs(true),
  ]);
  state.pollers.push(window.setInterval(() => refreshHealth(false), 10000));
  state.pollers.push(window.setInterval(() => refreshJobs(false), 1000));
}

window.addEventListener("beforeunload", () => {
  state.pollers.forEach((poller) => window.clearInterval(poller));
  stopQrFlow(false);
});

init();
