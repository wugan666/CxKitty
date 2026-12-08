"use strict";

/* ====================================================================== 状态 */

const state = {
  accounts: [],
  accountPuid: localStorage.getItem("cxk.account") || "",
  courses: new Map(), // puid -> 课程列表
  basket: new Map(), // `${puid}|${selector}` -> {puid, accountName, selector, name, kind}
  payload: { jobs: [], cli_runs: [], summary: {}, limits: {}, counters: {} },
  scope: "active",
  drawerJobId: null,
  log: { jobId: null, after: 0, lines: [], timer: null, loading: false },
  config: null,
  configDirty: false,
  events: null,
  pollTimer: null,
  login: { mode: "add", method: "password", puid: null, flowId: null, timer: null, generation: 0 },
};

const STATE_LABEL = {
  queued: "排队中",
  starting: "启动中",
  running: "运行中",
  stopping: "停止中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
  interrupted: "已中断",
};
const ACTIVE = new Set(["queued", "starting", "running", "stopping"]);
const KIND_LABEL = { video: "视频", document: "文档", work: "测验", question: "答题" };

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
}

/* ====================================================================== 网络 */

class APIError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function api(path, { method = "GET", body, timeoutMs = 20000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const init = { method, signal: controller.signal, headers: {} };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  try {
    const response = await fetch(path, init);
    const text = await response.text();
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = null;
      }
    }
    if (!response.ok) {
      throw new APIError(response.status, data?.code || "http_error", data?.error || `请求失败（HTTP ${response.status}）`);
    }
    return data;
  } catch (error) {
    if (error instanceof APIError) throw error;
    if (error.name === "AbortError") throw new APIError(0, "timeout", "请求超时，请检查后端是否仍在运行");
    throw new APIError(0, "network", "无法连接到 CxKitty 后端");
  } finally {
    clearTimeout(timer);
  }
}

function toast(message, type = "error", title) {
  const node = document.createElement("div");
  node.className = `toast ${type}`;
  node.innerHTML = `<strong>${escapeHtml(title || (type === "success" ? "完成" : type === "info" ? "提示" : "操作失败"))}</strong><span>${escapeHtml(message)}</span>`;
  $("#toasts").append(node);
  setTimeout(() => node.remove(), type === "error" ? 6000 : 3200);
}

async function withBusy(button, task) {
  if (!button) return task();
  button.classList.add("busy");
  button.disabled = true;
  try {
    return await task();
  } finally {
    button.classList.remove("busy");
    button.disabled = false;
  }
}

/* ====================================================================== 格式化 */

function parseTime(value) {
  const time = value ? Date.parse(value) : NaN;
  return Number.isFinite(time) ? time : null;
}

function formatDuration(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "—";
  const total = Math.floor(ms / 1000);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h) return `${h} 小时 ${m} 分`;
  if (m) return `${m} 分 ${s} 秒`;
  return `${s} 秒`;
}

function formatClock(value) {
  const time = parseTime(value);
  if (time === null) return "—";
  const date = new Date(time);
  const sameDay = date.toDateString() === new Date().toDateString();
  return date.toLocaleString("zh-CN", sameDay ? { hour: "2-digit", minute: "2-digit", second: "2-digit" } : { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

function elapsed(job) {
  const start = parseTime(job.started_at);
  if (start === null) return null;
  const end = parseTime(job.finished_at) ?? Date.now();
  return end - start;
}

function taskValue(task) {
  if (task.type === "video" && task.total) {
    const fmt = (sec) => `${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;
    return `${fmt(task.current)} / ${fmt(task.total)}`;
  }
  if (task.total) return `${task.current}/${task.total}${task.unit || ""}`;
  return "";
}

/* ====================================================================== 视图切换 */

function switchView(name) {
  $$(".nav-item").forEach((item) => item.classList.toggle("active", item.dataset.view === name));
  $$(".view").forEach((view) => view.classList.toggle("active", view.id === `view-${name}`));
  history.replaceState(null, "", `#${name}`);
  if (name === "settings" && !state.config) loadConfig();
  if (name === "accounts") renderAccounts();
}

/* ====================================================================== 账号 */

function accountByPuid(puid) {
  return state.accounts.find((account) => account.puid === String(puid));
}

function accountLabel(puid) {
  const account = accountByPuid(puid);
  return account ? `${account.name || "未命名"}（${account.phone}）` : `puid ${puid}`;
}

async function loadAccounts({ quiet = false } = {}) {
  try {
    state.accounts = (await api("/api/accounts")) || [];
  } catch (error) {
    if (!quiet) toast(error.message, "error", "读取账号失败");
    return;
  }
  if (!accountByPuid(state.accountPuid)) state.accountPuid = state.accounts[0]?.puid || "";
  renderAccountSelect();
  renderAccounts();
  renderJobAccountFilter();
}

function renderAccountSelect() {
  const select = $("#account-select");
  select.replaceChildren(
    ...(state.accounts.length
      ? state.accounts.map((account) => new Option(`${account.name || "未命名"} · ${account.phone}`, account.puid))
      : [new Option("还没有账号，请先添加", "")]),
  );
  select.value = state.accountPuid;
  select.disabled = !state.accounts.length;
  const hint = $("#account-hint");
  hint.classList.remove("warn");
  if (!state.accounts.length) {
    hint.innerHTML = `<button class="link" type="button" data-action="add-account">添加账号</button> 后即可选择课程`;
  } else {
    const account = accountByPuid(state.accountPuid);
    const busy = account ? account.running + account.queued : 0;
    hint.textContent = busy ? `该账号有 ${account.running} 个任务运行、${account.queued} 个排队` : "";
  }
  if (state.accountPuid && !state.courses.has(state.accountPuid)) loadCourses();
  else renderCourses();
}

function renderAccounts() {
  const grid = $("#account-grid");
  if (!state.accounts.length) {
    grid.innerHTML = `<div class="empty" style="grid-column:1/-1"><strong>还没有账号</strong><span>点击右上角“添加账号”，使用密码或学习通 App 扫码登录。</span></div>`;
    return;
  }
  grid.innerHTML = state.accounts
    .map(
      (account) => `
      <article class="card account-card">
        <div class="account-top">
          <div class="avatar">${escapeHtml((account.name || "?").slice(0, 1))}</div>
          <div>
            <strong>${escapeHtml(account.name || "未命名")}</strong>
            <small>${escapeHtml(account.phone)} · puid ${escapeHtml(account.puid)}</small>
          </div>
        </div>
        <div class="account-tags">
          <span class="badge ${account.has_password ? "completed" : ""}">${account.has_password ? "已保存密码" : "未保存密码"}</span>
          ${account.running ? `<span class="badge running">${account.running} 个运行中</span>` : ""}
          ${account.queued ? `<span class="badge queued">${account.queued} 个排队</span>` : ""}
        </div>
        <div class="account-actions">
          <button class="btn sm primary" type="button" data-action="pick-account" data-puid="${escapeHtml(account.puid)}">选择课程</button>
          <button class="btn sm ghost" type="button" data-action="relogin" data-puid="${escapeHtml(account.puid)}">重新登录</button>
        </div>
      </article>`,
    )
    .join("");
}

/* ====================================================================== 课程 */

async function loadCourses({ refresh = false, button } = {}) {
  const puid = state.accountPuid;
  if (!puid) return renderCourses();
  const list = $("#course-list");
  if (!state.courses.has(puid) || refresh) list.innerHTML = `<div class="empty">正在拉取课程…</div>`;
  await withBusy(button, async () => {
    try {
      const courses = await api(`/api/courses?puid=${encodeURIComponent(puid)}${refresh ? "&refresh=1" : ""}`, { timeoutMs: 45000 });
      state.courses.set(puid, courses || []);
    } catch (error) {
      if (puid !== state.accountPuid) return;
      const expired = error.code === "session_expired";
      list.innerHTML = `<div class="empty"><strong>${expired ? "账号会话已失效" : "拉取课程失败"}</strong><span>${escapeHtml(error.message)}</span>${
        expired ? `<button class="btn sm primary" type="button" data-action="relogin" data-puid="${escapeHtml(puid)}">重新登录</button>` : `<button class="btn sm" type="button" data-action="reload-courses">重试</button>`
      }</div>`;
      return;
    }
    if (puid === state.accountPuid) renderCourses();
  });
}

function activeKeys() {
  const keys = new Set();
  for (const job of state.payload.jobs) if (ACTIVE.has(job.state)) keys.add(`${job.puid}|${job.course}`);
  return keys;
}

function renderCourses() {
  const list = $("#course-list");
  const puid = state.accountPuid;
  if (!puid) {
    list.innerHTML = `<div class="empty">请先选择账号</div>`;
    return;
  }
  const courses = state.courses.get(puid);
  if (!courses) return;
  const query = $("#course-search").value.trim().toLowerCase();
  const hideEnded = $("#hide-ended").checked;
  const running = activeKeys();
  const visible = courses.filter(
    (course) =>
      (!hideEnded || course.state !== "已结课") &&
      (!query || course.name.toLowerCase().includes(query) || String(course.teacher || "").toLowerCase().includes(query)),
  );
  if (!visible.length) {
    list.innerHTML = `<div class="empty">${courses.length ? "没有匹配的课程" : "该账号没有课程"}</div>`;
    return;
  }
  list.innerHTML = visible
    .map((course) => {
      const key = `${puid}|${course.selector}`;
      const selected = state.basket.has(key);
      const busy = running.has(key);
      return `
      <label class="course ${selected ? "selected" : ""} ${busy ? "busy" : ""}" role="listitem">
        <input type="checkbox" data-course="${course.index}" ${selected ? "checked" : ""} ${busy ? "disabled" : ""} />
        <span class="course-name">
          <strong title="${escapeHtml(course.name)}">${escapeHtml(course.name)}</strong>
          <small>${escapeHtml(course.teacher || "")}${course.state === "已结课" ? " · 已结课" : ""}</small>
        </span>
        <span>${busy ? `<span class="tag on">运行中</span>` : `<button class="link" type="button" data-exam="${course.index}">考试</button>`}</span>
      </label>`;
    })
    .join("");
}

function toggleCourse(index, checked) {
  const puid = state.accountPuid;
  const course = state.courses.get(puid)?.[index];
  if (!course) return;
  const key = `${puid}|${course.selector}`;
  if (checked) {
    state.basket.set(key, { puid, selector: course.selector, name: course.name, kind: "course" });
  } else {
    state.basket.delete(key);
  }
  renderCourses();
  renderBasket();
}

function renderBasket() {
  const items = [...state.basket.entries()];
  $("#basket").hidden = !items.length;
  $("#basket-count").textContent = items.length;
  $("#btn-start").disabled = !items.length;
  $("#btn-start").textContent = items.length ? `启动 ${items.length} 个任务` : "启动任务";
  const multiAccount = new Set(items.map(([, item]) => item.puid)).size > 1;
  $("#basket-list").innerHTML = items
    .map(
      ([key, item]) => `
      <li>
        ${item.kind === "exam" ? `<em class="kind-tag">考试</em>` : ""}
        <span title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</span>
        ${multiAccount ? `<small>${escapeHtml(accountByPuid(item.puid)?.name || item.puid)}</small>` : ""}
        <button class="icon-btn" type="button" data-unbasket="${escapeHtml(key)}" aria-label="移除">✕</button>
      </li>`,
    )
    .join("");
  const limits = state.payload.limits || {};
  $("#start-hint").textContent = `全局上限 ${limits.max_jobs ?? "—"}、单账号上限 ${limits.max_per_account ?? "—"}，超出部分自动排队。`;
}

async function startJobs(button) {
  const items = [...state.basket.values()];
  if (!items.length) return;
  await withBusy(button, async () => {
    try {
      const result = await api("/api/jobs/start", {
        method: "POST",
        body: { jobs: items.map((item) => ({ puid: item.puid, course: item.selector, course_name: item.name })) },
      });
      for (const job of result.accepted || []) state.basket.delete(`${job.puid}|${job.course}`);
      const accepted = result.accepted?.length || 0;
      const queued = (result.accepted || []).filter((job) => job.state === "queued").length;
      if (accepted) toast(queued ? `${accepted} 个任务已提交，其中 ${queued} 个排队等待` : `${accepted} 个任务已启动`, "success", "已提交");
      if (result.rejected?.length) toast(result.rejected.map((item) => item.message).join("；"), "error", `${result.rejected.length} 个任务未提交`);
      setScope("active");
      applyPayload(await api("/api/jobs"));
    } catch (error) {
      toast(error.message, "error", "启动失败");
    }
    renderBasket();
    renderCourses();
  });
}

/* ---------------------------------------------------------------- 考试 */

async function openExams(index) {
  const puid = state.accountPuid;
  const course = state.courses.get(puid)?.[index];
  if (!course) return;
  const dialog = $("#exam-dialog");
  $("#exam-title").textContent = `《${course.name}》的考试`;
  $("#exam-list").innerHTML = `<div class="empty">正在拉取考试列表…</div>`;
  const config = state.config || (await api("/api/config").catch(() => null));
  const confirm = config?.exam?.confirm_submit !== false;
  $("#exam-note").textContent = confirm
    ? "当前开启了“交卷前需要确认”：WebUI 中会答完题并保留作答，但不会交卷。需要自动交卷请到设置中关闭。"
    : "将自动作答并交卷，开始后考试即开始计时。";
  dialog.showModal();
  try {
    const exams = await api(`/api/exams?puid=${encodeURIComponent(puid)}&course=${index}`, { timeoutMs: 45000 });
    if (!exams.length) {
      $("#exam-list").innerHTML = `<div class="empty">该课程没有考试</div>`;
      return;
    }
    $("#exam-list").innerHTML = exams
      .map(
        (exam, i) => `
        <div class="exam-item">
          <div><strong>${escapeHtml(exam.name)}</strong><small>${escapeHtml(exam.status)}${exam.expire_time ? ` · ${escapeHtml(exam.expire_time)}` : ""}</small></div>
          <button class="btn sm ${exam.status === "已完成" ? "ghost" : "primary"}" type="button" data-add-exam="${i}" ${exam.status === "已完成" ? "disabled" : ""}>${exam.status === "已完成" ? "已完成" : "加入"}</button>
        </div>`,
      )
      .join("");
    $("#exam-list").onclick = (event) => {
      const button = event.target.closest("[data-add-exam]");
      if (!button) return;
      const exam = exams[Number(button.dataset.addExam)];
      state.basket.set(`${puid}|${exam.selector}`, { puid, selector: exam.selector, name: `${course.name} · ${exam.name}`, kind: "exam" });
      renderBasket();
      button.textContent = "已加入";
      button.disabled = true;
    };
  } catch (error) {
    $("#exam-list").innerHTML = `<div class="empty"><strong>拉取考试失败</strong><span>${escapeHtml(error.message)}</span></div>`;
  }
}

/* ====================================================================== 任务列表 */

function applyPayload(payload) {
  if (!payload) return;
  const previousActive = activeKeys();
  state.payload = payload;
  renderStats();
  renderJobs();
  renderCliRuns();
  renderBasket();
  // 运行状态变化会影响课程列表的“运行中”标记与账号计数
  const nowActive = activeKeys();
  if (previousActive.size !== nowActive.size || [...nowActive].some((key) => !previousActive.has(key))) {
    renderCourses();
    loadAccounts({ quiet: true });
  }
  if (state.drawerJobId) renderDrawerSummary();
}

function renderStats() {
  const { summary = {}, limits = {}, counters = {} } = state.payload;
  const running = (summary.running || 0) + (summary.starting || 0) + (summary.stopping || 0);
  $("#stat-running").textContent = running;
  $("#stat-limit").textContent = `全局上限 ${limits.max_jobs ?? "—"}`;
  $("#stat-queued").textContent = summary.queued || 0;
  $("#stat-per-account").textContent = `单账号上限 ${limits.max_per_account ?? "—"}`;
  $("#stat-completed").textContent = summary.completed || 0;
  $("#stat-failed").textContent = `失败 ${(summary.failed || 0) + (summary.interrupted || 0)} · 取消 ${summary.cancelled || 0}`;
  const items = (counters.videos || 0) + (counters.documents || 0) + (counters.questions || 0);
  $("#stat-items").textContent = items;
  $("#stat-items-detail").textContent = `视频 ${counters.videos || 0} · 文档 ${counters.documents || 0} · 题目 ${counters.questions || 0}`;
  const badge = $("#nav-running");
  badge.hidden = !running;
  badge.textContent = running;
  document.title = running ? `(${running}) CxKitty 控制台` : "CxKitty 控制台";
}

function renderJobAccountFilter() {
  const select = $("#job-account-filter");
  const current = select.value;
  select.replaceChildren(new Option("全部账号", ""), ...state.accounts.map((account) => new Option(account.name || account.phone, account.puid)));
  select.value = accountByPuid(current) ? current : "";
}

function visibleJobs() {
  const query = $("#job-search").value.trim().toLowerCase();
  const account = $("#job-account-filter").value;
  return state.payload.jobs.filter((job) => {
    if (state.scope === "active" && !ACTIVE.has(job.state)) return false;
    if (state.scope === "history" && ACTIVE.has(job.state)) return false;
    if (account && job.puid !== account) return false;
    if (query && !`${job.display_name} ${job.account_name} ${job.course}`.toLowerCase().includes(query)) return false;
    return true;
  });
}

function jobCardHtml(job) {
  const progress = job.progress || {};
  const chapters = progress.chapters || {};
  const active = ACTIVE.has(job.state);
  const tasks = (progress.active_tasks || []).slice(0, 6);
  const meta = [];
  if (job.account_name) meta.push(`账号 ${escapeHtml(job.account_name)}`);
  if (job.kind === "exam") meta.push("考试");
  if (chapters.finished + chapters.pending > 0) meta.push(`章节 ${chapters.finished}/${chapters.finished + chapters.pending}`);
  const counters = progress.counters || {};
  if (counters.videos || counters.documents || counters.questions) meta.push(`视频 ${counters.videos} · 文档 ${counters.documents} · 题目 ${counters.questions}`);
  if (counters.failed_tasks) meta.push(`<span style="color:var(--red)">失败任务 ${counters.failed_tasks}</span>`);
  const duration = elapsed(job);
  if (duration !== null) meta.push(`${active ? "已运行" : "用时"} ${formatDuration(duration)}`);
  if (job.state === "queued" && job.queue_position) meta.push(`队列第 ${job.queue_position} 位`);
  const message = active ? progress.message : job.state === "completed" ? "" : progress.message;
  const actions = active
    ? `<button class="btn sm danger-ghost" type="button" data-stop="${job.job_id}">${job.state === "queued" ? "取消" : "停止"}</button>`
    : `<button class="btn sm ghost" type="button" data-retry="${job.job_id}">重试</button>`;
  return `
    <div class="job-top">
      <div class="job-title">
        <strong title="${escapeHtml(job.display_name)}">${escapeHtml(job.display_name)}</strong>
        <small>${escapeHtml(job.course)} · ${formatClock(job.created_at)}</small>
      </div>
      <div class="job-right">
        <span class="badge ${job.state}">${STATE_LABEL[job.state] || job.state}</span>
        ${actions}
      </div>
    </div>
    ${
      job.state === "queued"
        ? ""
        : `<div class="job-progress"><div class="bar ${active ? "blue" : ""}"><i style="width:${job.percent || 0}%"></i></div><b>${(job.percent || 0).toFixed(1)}%</b></div>`
    }
    ${
      tasks.length && active
        ? `<div class="subtasks">${tasks
            .map(
              (task) => `
          <div class="subtask">
            <span class="kind ${escapeHtml(task.type)}">${KIND_LABEL[task.type] || "任务"}</span>
            <span class="name" title="${escapeHtml(`${task.chapter} ${task.title}`)}">${escapeHtml(task.title || task.chapter)}</span>
            <div class="bar thin blue"><i style="width:${task.percent}%"></i></div>
            <span class="pct">${task.type === "video" ? escapeHtml(taskValue(task)) || `${task.percent}%` : `${task.percent}%`}</span>
          </div>`,
            )
            .join("")}</div>`
        : ""
    }
    ${message ? `<div class="job-message">${escapeHtml(message)}</div>` : ""}
    <div class="job-meta">${meta.map((item) => `<span>${item}</span>`).join("")}</div>`;
}

function renderJobs() {
  const container = $("#job-list");
  const jobs = visibleJobs();
  if (!jobs.length) {
    const text =
      state.scope === "active"
        ? state.payload.jobs.length
          ? "当前没有进行中的任务"
          : "还没有任务，在左侧选择课程后启动"
        : "没有符合条件的任务";
    container.innerHTML = `<div class="empty">${text}</div>`;
    return;
  }
  // 保留已有节点，只在内容变化时更新，避免整列表闪烁、按钮失焦
  const existing = new Map($$(".job", container).map((node) => [node.dataset.id, node]));
  const ordered = [];
  for (const job of jobs) {
    let node = existing.get(job.job_id);
    const html = jobCardHtml(job);
    if (!node) {
      node = document.createElement("article");
      node.className = "job";
      node.dataset.id = job.job_id;
      node.tabIndex = 0;
    }
    if (node._html !== html) {
      node.innerHTML = html;
      node._html = html;
    }
    node.classList.toggle("is-running", job.state === "running");
    node.classList.toggle("is-failed", ["failed", "interrupted"].includes(job.state));
    ordered.push(node);
    existing.delete(job.job_id);
  }
  existing.forEach((node) => node.remove());
  container.querySelector(".empty")?.remove();
  ordered.forEach((node, index) => {
    if (container.children[index] !== node) container.insertBefore(node, container.children[index] || null);
  });
}

function renderCliRuns() {
  const runs = state.payload.cli_runs || [];
  const details = $("#cli-runs");
  details.hidden = !runs.length;
  $("#cli-count").textContent = runs.length;
  if (!runs.length) return;
  if (runs.some((run) => run.active)) details.open = true;
  $("#cli-list").innerHTML = runs
    .map((run) => {
      const tasks = run.progress?.active_tasks || [];
      return `
      <article class="job" style="cursor:default">
        <div class="job-top">
          <div class="job-title"><strong>${escapeHtml(run.display_name)}</strong><small>命令行 · PID ${escapeHtml(run.pid ?? "—")} · ${formatClock(run.started_at)}</small></div>
          <span class="badge ${run.state}">${STATE_LABEL[run.state] || run.state}</span>
        </div>
        <div class="job-progress"><div class="bar ${run.active ? "blue" : ""}"><i style="width:${run.percent || 0}%"></i></div><b>${(run.percent || 0).toFixed(1)}%</b></div>
        ${tasks.length ? `<div class="job-message">${tasks.map((task) => escapeHtml(`${KIND_LABEL[task.type] || "任务"}《${task.title}》${task.percent}%`)).join(" · ")}</div>` : ""}
      </article>`;
    })
    .join("");
}

function setScope(scope) {
  state.scope = scope;
  $$("#job-scope button").forEach((button) => button.classList.toggle("active", button.dataset.scope === scope));
  renderJobs();
}

async function stopJob(jobId, button) {
  await withBusy(button, async () => {
    try {
      await api(`/api/jobs/${jobId}/stop`, { method: "POST", timeoutMs: 30000 });
    } catch (error) {
      toast(error.message, "error", "停止失败");
    }
  });
}

async function retryJob(jobId, button) {
  await withBusy(button, async () => {
    try {
      await api(`/api/jobs/${jobId}/retry`, { method: "POST" });
      toast("已重新加入队列", "success", "重试");
      setScope("active");
    } catch (error) {
      toast(error.message, "error", "重试失败");
    }
  });
}

/* ====================================================================== 实时更新 */

function setConn(stateName, text) {
  const node = $("#conn-state");
  node.dataset.state = stateName;
  $("span", node).textContent = text;
}

function connectEvents() {
  if (!window.EventSource) return startPolling();
  state.events?.close();
  const source = new EventSource("/api/events");
  state.events = source;
  source.addEventListener("jobs", (event) => {
    stopPolling();
    setConn("live", "实时连接");
    try {
      applyPayload(JSON.parse(event.data));
    } catch {
      /* 忽略单条损坏消息 */
    }
  });
  source.onerror = () => {
    setConn("offline", "连接中断，正在重连…");
    startPolling();
  };
}

function startPolling() {
  if (state.pollTimer) return;
  state.pollTimer = setInterval(async () => {
    try {
      applyPayload(await api("/api/jobs", { timeoutMs: 5000 }));
      if (!state.events || state.events.readyState === EventSource.CLOSED) setConn("live", "轮询模式");
    } catch {
      setConn("offline", "后端未响应");
    }
  }, 2000);
}

function stopPolling() {
  clearInterval(state.pollTimer);
  state.pollTimer = null;
}

/* ====================================================================== 任务详情抽屉 */

function openDrawer(jobId) {
  state.drawerJobId = jobId;
  state.log = { jobId, after: 0, lines: [], timer: null, loading: false };
  $("#log-view").textContent = "";
  const drawer = $("#job-drawer");
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
  renderDrawerSummary();
  pollLogs();
}

function closeDrawer() {
  state.drawerJobId = null;
  clearTimeout(state.log.timer);
  state.log.jobId = null;
  const drawer = $("#job-drawer");
  drawer.classList.remove("open");
  drawer.setAttribute("aria-hidden", "true");
}

function renderDrawerSummary() {
  const job = state.payload.jobs.find((item) => item.job_id === state.drawerJobId);
  if (!job) return;
  const progress = job.progress || {};
  const chapters = progress.chapters || {};
  const counters = progress.counters || {};
  $("#drawer-title").textContent = job.display_name;
  $("#drawer-sub").textContent = `${job.account_name || ""} · ${job.course} · 任务 ${job.job_id.slice(0, 8)}`;
  const tasks = progress.active_tasks || [];
  $("#drawer-summary").innerHTML = `
    <div class="job-top" style="margin-bottom:10px">
      <span class="badge ${job.state}">${STATE_LABEL[job.state] || job.state}</span>
      <span class="muted tiny">${escapeHtml(progress.message || "")}</span>
    </div>
    <div class="job-progress" style="margin-bottom:12px"><div class="bar ${ACTIVE.has(job.state) ? "blue" : ""}"><i style="width:${job.percent || 0}%"></i></div><b>${(job.percent || 0).toFixed(1)}%</b></div>
    <div class="summary-grid">
      <div><span>章节</span><strong>${chapters.finished || 0} / ${(chapters.finished || 0) + (chapters.pending || 0)}</strong></div>
      <div><span>视频 / 文档</span><strong>${counters.videos || 0} / ${counters.documents || 0}</strong></div>
      <div><span>题目</span><strong>${counters.questions || 0}</strong></div>
      <div><span>${ACTIVE.has(job.state) ? "已运行" : "用时"}</span><strong>${formatDuration(elapsed(job) ?? NaN)}</strong></div>
    </div>
    ${
      tasks.length && ACTIVE.has(job.state)
        ? `<div class="subtasks" style="margin-top:12px">${tasks
            .map(
              (task) => `<div class="subtask"><span class="kind ${escapeHtml(task.type)}">${KIND_LABEL[task.type] || "任务"}</span><span class="name" title="${escapeHtml(task.title)}">${escapeHtml(task.chapter ? `${task.chapter} · ${task.title}` : task.title)}</span><div class="bar thin blue"><i style="width:${task.percent}%"></i></div><span class="pct">${task.percent}%</span></div>`,
            )
            .join("")}</div>`
        : ""
    }`;
  $("#drawer-actions").innerHTML = ACTIVE.has(job.state)
    ? `<button class="btn danger-ghost" type="button" data-stop="${job.job_id}">${job.state === "queued" ? "取消排队" : "停止任务"}</button>`
    : `<button class="btn primary" type="button" data-retry="${job.job_id}">重新运行</button>`;
}

const LOG_LEVEL_RE = / (DEBUG|INFO|WARNING|ERROR|CRITICAL) -> /;

function logClass(text) {
  const level = text.match(LOG_LEVEL_RE)?.[1];
  if (level === "ERROR" || level === "CRITICAL" || /Traceback|Error:/.test(text)) return "e";
  if (level === "WARNING") return "w";
  if (/成功|完毕|通过|✓/.test(text)) return "ok";
  if (level === "DEBUG") return "dim";
  return "";
}

function levelAllowed(text) {
  const filter = $("#log-level").value;
  if (!filter) return true;
  const level = text.match(LOG_LEVEL_RE)?.[1];
  if (filter === "ERROR") return level === "ERROR" || level === "CRITICAL" || /Traceback/.test(text);
  return level === "WARNING" || level === "ERROR" || level === "CRITICAL" || /Traceback/.test(text);
}

function appendLogLines(lines) {
  const view = $("#log-view");
  const follow = $("#log-follow").checked;
  const fragment = document.createDocumentFragment();
  for (const text of lines) {
    if (!levelAllowed(text)) continue;
    const span = document.createElement("span");
    const cls = logClass(text);
    if (cls) span.className = cls;
    span.textContent = `${text}\n`;
    fragment.append(span);
  }
  view.append(fragment);
  // 只保留最近 4000 行，防止长时间运行后页面卡顿
  while (view.childNodes.length > 4000) view.firstChild.remove();
  if (follow) view.scrollTop = view.scrollHeight;
}

function rerenderLog() {
  $("#log-view").textContent = "";
  appendLogLines(state.log.lines);
}

async function pollLogs() {
  const jobId = state.log.jobId;
  if (!jobId || state.log.loading) return;
  state.log.loading = true;
  let delay = 1000;
  try {
    const result = await api(`/api/jobs/${jobId}/logs?after=${state.log.after}&limit=2000`, { timeoutMs: 8000 });
    if (jobId !== state.log.jobId) return;
    const lines = (result.lines || []).map((line) => line.text);
    if (result.truncated && state.log.after > 0) lines.unshift("…… 较早的日志已截断 ……");
    state.log.after = result.next_seq;
    state.log.lines.push(...lines);
    if (state.log.lines.length > 6000) state.log.lines.splice(0, state.log.lines.length - 6000);
    appendLogLines(lines);
    if (result.next_seq < result.last_seq) delay = 50;
    const job = state.payload.jobs.find((item) => item.job_id === jobId);
    if (job && !ACTIVE.has(job.state) && result.next_seq >= result.last_seq) delay = 5000;
  } catch {
    delay = 3000;
  } finally {
    state.log.loading = false;
  }
  if (jobId === state.log.jobId) state.log.timer = setTimeout(pollLogs, delay);
}

/* ====================================================================== 登录 */

function openLogin(mode = "add", puid = null) {
  const login = state.login;
  login.mode = mode;
  login.puid = puid;
  const account = puid ? accountByPuid(puid) : null;
  $("#login-title").textContent = mode === "relogin" ? `重新登录 ${account?.name || ""}` : "添加账号";
  $("#login-phone").closest(".field").hidden = mode === "relogin";
  $("#login-phone").value = "";
  $("#login-password").value = "";
  $("#login-error").textContent = "";
  switchLoginMethod("password");
  $("#login-dialog").showModal();
  setTimeout(() => (mode === "relogin" ? $("#login-password") : $("#login-phone")).focus(), 30);
}

function switchLoginMethod(method) {
  state.login.method = method;
  $$("#login-tabs button").forEach((button) => button.classList.toggle("active", button.dataset.method === method));
  $$(".login-pane").forEach((pane) => (pane.hidden = pane.dataset.pane !== method));
  $("#btn-login-submit").hidden = method !== "password";
  $("#login-error").textContent = "";
  if (method === "qr") startQr();
  else stopQr();
}

async function submitPassword(button) {
  const login = state.login;
  const password = $("#login-password").value;
  const remember = $("#login-remember").checked;
  $("#login-error").textContent = "";
  if (!password) return ($("#login-error").textContent = "请输入密码");
  await withBusy(button, async () => {
    try {
      if (login.mode === "relogin") {
        await api("/api/auth/relogin", { method: "POST", body: { puid: login.puid, password, remember_password: remember }, timeoutMs: 45000 });
      } else {
        const phone = $("#login-phone").value.trim();
        if (!phone) return ($("#login-error").textContent = "请输入手机号");
        await api("/api/auth/password", { method: "POST", body: { phone, password, remember_password: remember }, timeoutMs: 45000 });
      }
      loginSucceeded();
    } catch (error) {
      $("#login-error").textContent = error.message;
    }
  });
}

async function loginSucceeded(account) {
  stopQr();
  $("#login-dialog").close();
  toast(account?.name ? `${account.name} 登录成功` : "登录成功", "success", "账号已保存");
  const puid = state.login.puid || account?.puid;
  if (puid) {
    state.courses.delete(String(puid));
    state.accountPuid = String(puid);
  }
  await loadAccounts();
}

async function startQr() {
  stopQr();
  const generation = ++state.login.generation;
  $("#qr-image").hidden = true;
  $("#qr-placeholder").hidden = false;
  $("#qr-placeholder").textContent = "正在生成二维码…";
  $("#qr-status").textContent = "使用学习通 App 扫码";
  try {
    const flow = await api("/api/auth/qr", { method: "POST", body: {}, timeoutMs: 30000 });
    if (generation !== state.login.generation) {
      api(`/api/auth/qr/${flow.auth_id}/cancel`, { method: "POST" }).catch(() => {});
      return;
    }
    state.login.flowId = flow.auth_id;
    renderQr(flow);
    schedulePoll(generation, flow.poll_after_ms);
  } catch (error) {
    $("#qr-placeholder").textContent = error.message;
  }
}

function renderQr(flow) {
  if (flow.image_url) {
    const image = $("#qr-image");
    if (image.dataset.flow !== flow.auth_id) {
      image.src = flow.image_url;
      image.dataset.flow = flow.auth_id;
    }
    image.hidden = false;
    $("#qr-placeholder").hidden = true;
  }
  const texts = {
    waiting: "使用学习通 App 扫码",
    scanned: `已扫码${flow.nickname ? `（${flow.nickname}）` : ""}，请在手机上确认`,
    succeeded: "登录成功",
  };
  $("#qr-status").textContent = texts[flow.state] || flow.message || "";
  if (["failed", "expired", "cancelled"].includes(flow.state)) {
    $("#qr-image").hidden = true;
    $("#qr-placeholder").hidden = false;
    $("#qr-placeholder").innerHTML = `${escapeHtml(flow.message || "二维码已失效")}<br /><button class="btn sm" type="button" data-action="qr-refresh" style="margin-top:10px">刷新二维码</button>`;
  }
}

function schedulePoll(generation, delay = 1000) {
  state.login.timer = setTimeout(async () => {
    if (generation !== state.login.generation || !state.login.flowId) return;
    try {
      const flow = await api(`/api/auth/qr/${state.login.flowId}`, { timeoutMs: 15000 });
      if (generation !== state.login.generation) return;
      renderQr(flow);
      if (flow.state === "succeeded") {
        state.login.flowId = null;
        return loginSucceeded(flow.account);
      }
      if (["failed", "expired", "cancelled"].includes(flow.state)) {
        state.login.flowId = null;
        return;
      }
      schedulePoll(generation, flow.poll_after_ms);
    } catch {
      schedulePoll(generation, 2500);
    }
  }, Math.max(500, Number(delay) || 1000));
}

function stopQr() {
  state.login.generation++;
  clearTimeout(state.login.timer);
  if (state.login.flowId) {
    api(`/api/auth/qr/${state.login.flowId}/cancel`, { method: "POST" }).catch(() => {});
    state.login.flowId = null;
  }
}

async function relogin(puid, button) {
  const account = accountByPuid(puid);
  if (!account?.has_password) return openLogin("relogin", puid);
  await withBusy(button, async () => {
    try {
      await api("/api/auth/relogin", { method: "POST", body: { puid }, timeoutMs: 45000 });
      state.courses.delete(String(puid));
      toast(`${account.name} 已重新登录`, "success");
      await loadAccounts();
    } catch (error) {
      if (["invalid_credentials", "password_required"].includes(error.code)) openLogin("relogin", puid);
      toast(error.message, "error", "重新登录失败");
    }
  });
}

/* ====================================================================== 设置 */

const SEARCHERS = {
  jsonFileSearcher: { label: "JSON 本地题库", fields: [f("file_path", "题库文件", "text", "questions.json")] },
  sqliteSearcher: {
    label: "SQLite 本地题库",
    fields: [f("file_path", "数据库文件", "text", "questions.db"), f("table", "数据表", "text", "question"), f("req_field", "题目字段", "text", "question"), f("rsp_field", "答案字段", "text", "answer")],
  },
  restApiSearcher: { label: "REST API", fields: restFields(true) },
  JsonApiSearcher: { label: "JSON API", fields: restFields(false) },
  enncySearcher: { label: "Enncy 题库", fields: [f("token", "Token", "password")] },
  cxSearcher: { label: "网课小工具（Go题）", fields: [f("token", "Token", "password")] },
  TiKuHaiSearcher: { label: "题库海", fields: [f("token", "Token", "password")] },
  LyCk6Searcher: { label: "冷月题库", fields: [f("token", "Token", "password"), f("gpt", "GPT 模式", "number", 0)] },
  MukeSearcher: { label: "Muke 题库", fields: [] },
  LemonSearcher: { label: "柠檬题库", fields: [f("token", "Token", "password")] },
  OpenAISearcher: {
    label: "OpenAI 兼容模型",
    fields: [
      f("base_url", "API 地址", "url", "https://api.openai.com/v1/", true),
      f("api_key", "API Key", "password", "", true),
      f("model", "模型", "text", "gpt-4o-mini"),
      f("concurrency", "并发请求数", "number", 4),
      f("system_prompt", "系统提示词", "textarea", "你是一位乐于回答问题的专家，对于用户提出的每一道问题，你只需要给出答案，不要输出任何其他的内容。\n对于判断题，只需回复对/错。", true),
      f("prompt", "提问模板", "textarea", "请回答下这个{type}：\n{value}\n{options}", true),
    ],
  },
};

function f(name, label, kind = "text", defaultValue = "", wide = false) {
  return { name, label, kind, defaultValue, wide };
}

function restFields(withMethod) {
  return [
    f("url", "接口地址", "url", "", true),
    ...(withMethod ? [f("method", "请求方法", "method", "POST")] : []),
    f("q_field", "题目字段", "text", "question"),
    f("o_field", "选项字段", "text", ""),
    f("a_field", "答案 JSONPath", "text", "$.data", true),
    f("headers", "请求头（JSON）", "json", {}, true),
    f("ext_params", "附加参数（JSON）", "json", {}, true),
  ];
}

function searcherKey(type) {
  // 配置中类型名首字母大小写不敏感（后端会统一首字母大写）
  return Object.keys(SEARCHERS).find((key) => key.toLowerCase() === String(type || "").toLowerCase()) || null;
}

function getPath(object, path) {
  return path.split(".").reduce((value, key) => (value == null ? undefined : value[key]), object);
}

function setPath(object, path, value) {
  const keys = path.split(".");
  let current = object;
  for (const key of keys.slice(0, -1)) {
    if (!current[key] || typeof current[key] !== "object" || Array.isArray(current[key])) current[key] = {};
    current = current[key];
  }
  current[keys.at(-1)] = value;
}

async function loadConfig({ notify = false, button } = {}) {
  await withBusy(button, async () => {
    try {
      state.config = (await api("/api/config")) || {};
    } catch (error) {
      toast(error.message, "error", "读取配置失败");
      return;
    }
    $$("[data-config]").forEach((control) => {
      const value = getPath(state.config, control.dataset.config);
      if (control.type === "checkbox") control.checked = value === true;
      else control.value = value === null || value === undefined ? control.dataset.default ?? "" : String(value);
    });
    $("#searcher-list").replaceChildren();
    (Array.isArray(state.config.searchers) ? state.config.searchers : []).forEach(addSearcher);
    updateSearcherEmpty();
    state.configDirty = false;
    if (notify) toast("已重新读取 config.yml", "success");
  });
}

function controlValue(control) {
  if (control.type === "checkbox") return control.checked;
  const raw = control.value.trim();
  switch (control.dataset.kind) {
    case "int":
      if (raw === "") return control.dataset.default !== undefined ? Number(control.dataset.default) : undefined;
      if (!/^-?\d+$/.test(raw)) throw new Error(`${control.closest(".field")?.querySelector("span")?.textContent || "数值"} 必须是整数`);
      return Number(raw);
    case "int-null":
      if (raw === "") return null;
      if (!/^\d+$/.test(raw)) throw new Error("命令行界面高度必须是正整数或留空");
      return Number(raw);
    case "float":
      if (raw === "" || !Number.isFinite(Number(raw))) throw new Error(`${control.closest(".field")?.querySelector("span")?.textContent || "数值"} 必须是数字`);
      return Number(raw);
    case "proxy":
      return raw === "" ? null : raw;
    default:
      return raw;
  }
}

async function saveConfig(button) {
  if (!state.config) return;
  let next;
  try {
    next = JSON.parse(JSON.stringify(state.config));
    $$("[data-config]").forEach((control) => {
      const value = controlValue(control);
      if (value !== undefined) setPath(next, control.dataset.config, value);
    });
    next.searchers = collectSearchers();
    const c = next.concurrency || {};
    if (c.max_per_account > c.max_jobs) throw new Error("单账号任务上限不能大于全局任务上限");
  } catch (error) {
    return toast(error.message, "error", "设置有误");
  }
  await withBusy(button, async () => {
    try {
      const result = await api("/api/config", { method: "PUT", body: next });
      state.config = result.config;
      state.configDirty = false;
      toast("设置已保存，对之后启动的任务生效", "success", "已保存");
    } catch (error) {
      toast(error.message, "error", "保存失败");
    }
  });
}

function addSearcher(data = { type: "jsonFileSearcher" }) {
  const node = $("#tpl-searcher").content.firstElementChild.cloneNode(true);
  const select = $(".searcher-type", node);
  const key = searcherKey(data.type);
  for (const [type, meta] of Object.entries(SEARCHERS)) select.append(new Option(meta.label, type));
  if (!key) select.append(new Option(`自定义：${data.type}`, data.type));
  select.value = key || data.type;
  node._extra = data; // 保留未在表单中展示的字段
  renderSearcherFields(node, select.value, data);
  select.addEventListener("change", () => {
    renderSearcherFields(node, select.value, {});
    markDirty();
  });
  $("#searcher-list").append(node);
  refreshSearcherIndex();
}

function renderSearcherFields(node, type, data) {
  const container = $(".searcher-fields", node);
  container.replaceChildren();
  const meta = SEARCHERS[type];
  if (!meta) {
    container.innerHTML = `<p class="muted tiny">该题库类型没有可视化表单，原有参数会原样保留。</p>`;
    return;
  }
  if (!meta.fields.length) container.innerHTML = `<p class="muted tiny">无需额外参数。</p>`;
  for (const item of meta.fields) {
    const label = document.createElement("label");
    label.className = `field${item.wide ? " wide" : ""}`;
    const title = document.createElement("span");
    title.textContent = item.label;
    let input;
    const value = data[item.name] ?? item.defaultValue;
    if (item.kind === "textarea" || item.kind === "json") {
      input = document.createElement("textarea");
      input.rows = item.kind === "json" ? 3 : 4;
      input.value = item.kind === "json" ? JSON.stringify(value ?? {}, null, 2) : String(value ?? "");
    } else if (item.kind === "method") {
      input = document.createElement("select");
      input.append(new Option("POST", "POST"), new Option("GET", "GET"));
      input.value = String(value || "POST").toUpperCase();
    } else {
      input = document.createElement("input");
      input.type = item.kind === "number" ? "number" : item.kind === "password" ? "password" : item.kind === "url" ? "url" : "text";
      input.value = value ?? "";
      if (item.kind === "password") input.autocomplete = "off";
    }
    input.dataset.field = item.name;
    input.dataset.kind = item.kind;
    label.append(title, input);
    container.append(label);
  }
}

function collectSearchers() {
  return $$("#searcher-list .searcher").map((node, index) => {
    const type = $(".searcher-type", node).value;
    const meta = SEARCHERS[type];
    if (!meta) return { ...node._extra };
    const result = { type };
    for (const input of $$("[data-field]", node)) {
      const name = input.dataset.field;
      const raw = input.value;
      if (input.dataset.kind === "json") {
        try {
          result[name] = raw.trim() ? JSON.parse(raw) : {};
        } catch {
          throw new Error(`题库 #${index + 1} 的“${input.previousElementSibling.textContent}”不是合法 JSON`);
        }
      } else if (input.dataset.kind === "number") {
        if (raw.trim() !== "") result[name] = Number(raw);
      } else if (name === "o_field") {
        result[name] = raw.trim() || null;
      } else {
        result[name] = raw;
      }
    }
    return result;
  });
}

function refreshSearcherIndex() {
  $$("#searcher-list .searcher").forEach((node, index) => ($(".drag-index", node).textContent = index + 1));
  updateSearcherEmpty();
}

function updateSearcherEmpty() {
  const list = $("#searcher-list");
  const empty = list.querySelector(".empty");
  if (!list.querySelector(".searcher")) {
    if (!empty) list.insertAdjacentHTML("beforeend", `<div class="empty">尚未配置题库；未配置时无法完成章节测验和考试。</div>`);
  } else {
    empty?.remove();
  }
}

function markDirty() {
  state.configDirty = true;
}

/* ====================================================================== 事件绑定 */

function bindEvents() {
  $$(".nav-item").forEach((item) => item.addEventListener("click", () => switchView(item.dataset.view)));

  document.addEventListener("click", (event) => {
    const target = event.target.closest("[data-action],[data-stop],[data-retry],[data-unbasket],[data-exam],[data-close-drawer]");
    if (!target) return;
    if (target.dataset.stop) {
      event.stopPropagation();
      return stopJob(target.dataset.stop, target);
    }
    if (target.dataset.retry) {
      event.stopPropagation();
      return retryJob(target.dataset.retry, target);
    }
    if (target.dataset.unbasket) {
      state.basket.delete(target.dataset.unbasket);
      renderBasket();
      return renderCourses();
    }
    if (target.dataset.exam !== undefined) {
      event.preventDefault();
      return openExams(Number(target.dataset.exam));
    }
    if (target.hasAttribute("data-close-drawer")) return closeDrawer();
    switch (target.dataset.action) {
      case "add-account":
        return openLogin("add");
      case "relogin":
        return relogin(target.dataset.puid, target);
      case "pick-account":
        state.accountPuid = target.dataset.puid;
        localStorage.setItem("cxk.account", state.accountPuid);
        renderAccountSelect();
        return switchView("tasks");
      case "reload-courses":
        return loadCourses({ refresh: true });
      case "qr-refresh":
        return startQr();
    }
  });

  $("#account-select").addEventListener("change", (event) => {
    state.accountPuid = event.target.value;
    localStorage.setItem("cxk.account", state.accountPuid);
    $("#course-search").value = "";
    renderAccountSelect();
  });
  $("#btn-refresh-courses").addEventListener("click", (event) => loadCourses({ refresh: true, button: event.currentTarget }));
  $("#course-search").addEventListener("input", renderCourses);
  $("#hide-ended").addEventListener("change", renderCourses);
  $("#course-list").addEventListener("change", (event) => {
    if (event.target.matches("input[data-course]")) toggleCourse(Number(event.target.dataset.course), event.target.checked);
  });
  $("#btn-basket-clear").addEventListener("click", () => {
    state.basket.clear();
    renderBasket();
    renderCourses();
  });
  $("#btn-start").addEventListener("click", (event) => startJobs(event.currentTarget));

  $("#job-scope").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-scope]");
    if (button) setScope(button.dataset.scope);
  });
  $("#job-search").addEventListener("input", renderJobs);
  $("#job-account-filter").addEventListener("change", renderJobs);
  $("#job-list").addEventListener("click", (event) => {
    const card = event.target.closest(".job");
    if (card && !event.target.closest("button")) openDrawer(card.dataset.id);
  });
  $("#job-list").addEventListener("keydown", (event) => {
    const card = event.target.closest(".job");
    if (card && event.key === "Enter") openDrawer(card.dataset.id);
  });
  $("#btn-stop-all").addEventListener("click", async (event) => {
    const running = state.payload.jobs.filter((job) => ACTIVE.has(job.state)).length;
    if (!running) return toast("当前没有进行中的任务", "info");
    if (!confirm(`确定停止全部 ${running} 个进行中的任务吗？`)) return;
    await withBusy(event.currentTarget, async () => {
      try {
        const result = await api("/api/jobs/stop-all", { method: "POST", timeoutMs: 60000 });
        toast(`已停止 ${result.stopped.length} 个，取消排队 ${result.cancelled_queued.length} 个`, "success");
      } catch (error) {
        toast(error.message, "error", "停止失败");
      }
    });
  });
  $("#btn-clear-history").addEventListener("click", async (event) => {
    if (!confirm("清除全部已结束任务的记录？（日志文件仍保留在 logs/jobs 目录）")) return;
    await withBusy(event.currentTarget, async () => {
      try {
        const result = await api("/api/jobs/clear", { method: "POST" });
        toast(`已清除 ${result.removed} 条记录`, "success");
      } catch (error) {
        toast(error.message, "error", "清除失败");
      }
    });
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.drawerJobId && !$("dialog[open]")) closeDrawer();
  });
  $("#log-level").addEventListener("change", rerenderLog);
  $("#log-follow").addEventListener("change", (event) => {
    if (event.target.checked) $("#log-view").scrollTop = $("#log-view").scrollHeight;
  });
  $("#log-view").addEventListener("scroll", (event) => {
    const view = event.currentTarget;
    const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 24;
    $("#log-follow").checked = atBottom;
  });
  $("#btn-copy-log").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(state.log.lines.join("\n"));
      toast("日志已复制", "success");
    } catch {
      toast("浏览器不允许访问剪贴板", "error");
    }
  });

  $("#btn-add-account").addEventListener("click", () => openLogin("add"));
  $("#btn-reload-accounts").addEventListener("click", () => loadAccounts());
  $("#login-tabs").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-method]");
    if (button) switchLoginMethod(button.dataset.method);
  });
  $("#login-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (state.login.method === "password") submitPassword($("#btn-login-submit"));
  });
  $$("[data-close-dialog]").forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));
  $("#login-dialog").addEventListener("close", stopQr);

  $("#btn-reload-config").addEventListener("click", (event) => {
    if (state.configDirty && !confirm("放弃未保存的修改并重新读取？")) return;
    loadConfig({ notify: true, button: event.currentTarget });
  });
  $("#btn-save-config").addEventListener("click", (event) => saveConfig(event.currentTarget));
  $("#config-form").addEventListener("input", markDirty);
  $("#config-form").addEventListener("submit", (event) => event.preventDefault());
  $("#btn-add-searcher").addEventListener("click", () => {
    addSearcher({ type: "jsonFileSearcher" });
    markDirty();
  });
  $("#searcher-list").addEventListener("click", (event) => {
    const node = event.target.closest(".searcher");
    if (!node) return;
    if (event.target.closest("[data-remove]")) {
      node.remove();
      markDirty();
      refreshSearcherIndex();
    } else if (event.target.closest("[data-move]")) {
      const step = Number(event.target.closest("[data-move]").dataset.move);
      const sibling = step < 0 ? node.previousElementSibling : node.nextElementSibling;
      if (sibling?.classList.contains("searcher")) {
        step < 0 ? sibling.before(node) : sibling.after(node);
        markDirty();
        refreshSearcherIndex();
      }
    }
  });
  window.addEventListener("beforeunload", (event) => {
    if (state.configDirty) event.preventDefault();
  });

  // 运行时长等相对时间每秒刷新
  setInterval(() => {
    if (state.payload.jobs.some((job) => ACTIVE.has(job.state))) renderJobs();
  }, 1000);
}

async function init() {
  bindEvents();
  const initial = location.hash.replace("#", "");
  switchView(["tasks", "accounts", "settings"].includes(initial) ? initial : "tasks");
  try {
    const health = await api("/api/health", { timeoutMs: 5000 });
    $("#app-version").textContent = `v${health.version}`;
  } catch (error) {
    setConn("offline", "后端未响应");
  }
  await Promise.all([loadAccounts(), api("/api/jobs").then(applyPayload).catch(() => {}), loadConfig()]);
  connectEvents();
}

init();
