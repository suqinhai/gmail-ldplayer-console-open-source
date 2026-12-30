const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const state = {
  page: "dashboard",
  dashboard: null,
  instances: [],
  settings: null,
  task: { state: "idle" },
  logOffset: 0,
  logTaskId: null,
  taskStartedAt: null,
  busy: false,
  cleaningIndex: null,
  selectedAccount: null,
  totpRemaining: 0,
  totpTimer: null,
  accountSearchTimer: null,
};

const pageMeta = {
  dashboard: ["CONTROL ROOM / 01", "运营总览"],
  tasks: ["RUN CONTROL / 02", "任务中心"],
  accounts: ["ENCRYPTED VAULT / 03", "账号库"],
  devices: ["LDPLAYER FLEET / 04", "设备管理"],
  settings: ["PARAMETERS / 05", "参数设置"],
};

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const contentType = response.headers.get("content-type") || "";
  const body = contentType.includes("application/json") ? await response.json() : {};
  if (!response.ok || body.ok === false) throw new Error(body.error || `HTTP ${response.status}`);
  return body;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    "'": "&#39;",
    '"': "&quot;",
  })[char]);
}

function toast(message, error = false) {
  const node = $("#toast");
  node.textContent = message;
  node.className = `toast show${error ? " error" : ""}`;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { node.className = "toast"; }, 3800);
}

function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

function accountStatusText(value) {
  return { active: "正常", pending: "待处理", disabled: "停用" }[value] || value || "未知";
}

function twofaText(value) {
  return {
    enabled: "TOTP",
    phone_enabled: "手机 2FA",
    pending: "待绑定",
    off: "未配置",
  }[value] || "未配置";
}

// An already running server can serve this JS before its Python code is reloaded.
function normalizeTaskResult(task) {
  if (task.state !== "finished") return task;
  if (task.exitCode === 20) {
    return { ...task, state: "play_store_manual", failed: Math.max(0, task.failed - 1) };
  }
  if (task.failed || task.exitCode) {
    return { ...task, state: task.completed ? "partial" : "failed" };
  }
  return task;
}

function taskStateText(value) {
  return {
    idle: "空闲",
    queued: "排队",
    running: "运行中",
    stopping: "停止中",
    stopped: "已停止",
    finished: "已完成",
    play_store_manual: "商店需人工处理",
    partial: "部分失败",
    failed: "失败",
  }[value] || value;
}

function showPage(page) {
  if (!pageMeta[page]) return;
  state.page = page;
  $$(".nav-item").forEach((node) => node.classList.toggle("active", node.dataset.page === page));
  $$(".page").forEach((node) => node.classList.toggle("active", node.id === `page-${page}`));
  $("#pageEyebrow").textContent = pageMeta[page][0];
  $("#pageTitle").textContent = pageMeta[page][1];
  $("#sidebar").classList.remove("open");
  if (page === "accounts") refreshAccounts();
  if (page === "devices") refreshInstances();
  if (page === "settings" && state.settings) fillSettingsForm(state.settings);
  if (page === "tasks") refreshHistory();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function setHealth(id, online, detail) {
  const node = $(id);
  node.classList.toggle("online", online);
  node.classList.toggle("warn", !online);
  $("b", node).textContent = detail;
}

function renderStatus(status) {
  setHealth("#healthLd", status.ldplayer.ok, status.ldplayer.ok ? "已连接" : "未安装");
  setHealth("#healthAdb", status.adb.ok, status.adb.ok ? "可用" : "离线");
  setHealth("#healthAppium", status.appium.ok, status.appium.ok ? `v${status.appium.version || "ready"}` : "离线");
  $("#vaultIndicator").classList.toggle("online", Boolean(status.database?.ok));
  renderRuntime(status);
  renderTask(status.task || { state: "idle" });
}

function renderStats(stats) {
  $("#metricTotal").textContent = stats.total ?? 0;
  $("#metricActive").textContent = stats.active ?? 0;
  $("#metricPending").textContent = stats.pending ?? 0;
  $("#metricTwofa").textContent = stats.twofa ?? 0;
  $("#metricEnv").textContent = stats.withEnvironment ?? 0;
  $("#metricToday").textContent = stats.today ?? 0;
}

function recentAccountRow(account) {
  return `
    <tr>
      <td><strong>${escapeHtml(account.email)}</strong></td>
      <td><span class="state-badge ${escapeHtml(account.status)}">${escapeHtml(accountStatusText(account.status))}</span></td>
      <td><span class="twofa-badge ${escapeHtml(account.twofaStatus)}">${escapeHtml(twofaText(account.twofaStatus))}</span></td>
      <td>${escapeHtml(account.source || "manual")}</td>
      <td>${escapeHtml(formatDate(account.updatedAt))}</td>
      <td><button class="table-action" data-account="${account.id}" type="button">管理</button></td>
    </tr>`;
}

function renderRecentAccounts(accounts) {
  $("#recentAccounts").innerHTML = accounts.length
    ? accounts.map(recentAccountRow).join("")
    : '<tr class="empty-row"><td colspan="6">账号库还是空的，启动任务或手动添加账号。</td></tr>';
}

function renderDashboardDevices(instances) {
  const target = $("#dashboardDevices");
  target.innerHTML = instances.length
    ? instances.slice(0, 4).map((item) => `
      <div class="pulse-row">
        <i class="${item.device ? "online" : ""}"></i>
        <div><b>${escapeHtml(item.name)}</b><span>INDEX ${item.index} · PORT ${item.adb_port}</span></div>
        <small>${item.device ? "ADB ONLINE" : item.android_started ? "BOOTING" : "STOPPED"}</small>
      </div>`).join("")
    : '<div class="pulse-row"><i></i><div><b>没有实例</b><span>检查雷电多开器</span></div></div>';
}

function renderDashboard(data) {
  state.dashboard = data;
  state.instances = data.instances || [];
  renderStatus(data.status);
  renderStats(data.stats);
  renderRecentAccounts(data.accounts || []);
  renderDashboardDevices(state.instances);
  renderLoginSessions(data.logins || []);
  populateInstanceSelects(state.instances);
  renderHistory(data.history || []);
}

function renderLoginSessions(items) {
  const target = $("#loginSessions");
  if (!target) return;
  target.innerHTML = items.length
    ? items.map((item) => `
      <div class="login-session-row">
        <i class="${item.state === "ready" ? "online" : ""}"></i>
        <div><b>${escapeHtml(item.email || item.accountId)}</b><span>${escapeHtml(item.id)} · ${escapeHtml(item.state)}</span></div>
        <div class="login-session-actions">
          ${item.state === "ready" ? `<button class="table-action" data-login-stop="${item.id}" type="button">停止会话</button>` : ""}
          <small>${escapeHtml(item.detail || "")}</small>
        </div>
      </div>`).join("")
    : '<div class="login-session-row empty"><span>没有正在恢复的登录环境。</span></div>';
}

async function refreshLogins() {
  try {
    const body = await api("/api/account/sessions");
    renderLoginSessions(body.items || []);
  } catch (error) {
    toast(error.message, true);
  }
}

async function startAccountLogin(accountId) {
  if (!accountId) return;
  toast("正在恢复该账号的原始 LDPlayer 环境...");
  try {
    const body = await api("/api/account/login", {
      method: "POST",
      body: JSON.stringify({ accountId }),
    });
    toast(`登录会话 #${body.session.id} 已创建`);
    setTimeout(refreshLogins, 1500);
  } catch (error) {
    toast(error.message, true);
  }
}

async function stopAccountLogin(sessionId) {
  try {
    const body = await api("/api/account/login/stop", {
      method: "POST",
      body: JSON.stringify({ sessionId }),
    });
    toast(`会话 ${body.session.id} 已停止`);
    refreshLogins();
  } catch (error) {
    toast(error.message, true);
  }
}

async function refreshDashboard(silent = false) {
  try {
    const body = await api("/api/dashboard");
    renderDashboard(body);
  } catch (error) {
    if (!silent) toast(error.message, true);
  }
}

function populateInstanceSelects(instances) {
  ["#quickInstance", "#taskInstance"].forEach((selector) => {
    const select = $(selector);
    const previous = select.value;
    select.innerHTML = instances.map((item) =>
      `<option value="${item.index}">${item.index} / ${escapeHtml(item.name)} · ${item.device ? "ADB 在线" : item.android_started ? "启动中" : "已停止"}</option>`
    ).join("");
    if ([...select.options].some((option) => option.value === previous)) select.value = previous;
  });
}

function renderTask(task) {
  state.task = normalizeTaskResult(task || { state: "idle" });
  const active = ["queued", "running", "stopping"].includes(state.task.state);
  const total = Number(state.task.total || 0);
  const completed = Number(state.task.completed || 0);
  const failed = Number(state.task.failed || 0);
  const percent = total ? Math.min(100, Math.round(((completed + failed) / total) * 100)) : 0;

  $("#quickTaskState").textContent = taskStateText(state.task.state);
  const needsAttention = ["failed", "partial", "play_store_manual"].includes(state.task.state);
  $("#quickTaskState").className = `status-tag ${active ? "online" : needsAttention ? "warn" : ""}`;
  $("#runPercent").textContent = `${percent}%`;
  $("#runProgress").style.width = `${percent}%`;
  $("#runCompleted").textContent = completed;
  $("#runFailed").textContent = failed;
  $("#runTotal").textContent = total;
  $("#runHeadline").textContent = active
    ? `实例 ${state.task.instance} · 第 ${state.task.currentItem || 1}/${total} 个账号`
    : state.task.state === "idle"
      ? "没有运行中的任务"
      : `批次${state.task.id ? ` #${state.task.id}` : ""} ${taskStateText(state.task.state)}`;
  $("#runDetail").textContent = active
    ? `批次 #${state.task.id} · PID ${state.task.pid || "准备中"}`
    : state.task.finishedAt ? `结束于 ${formatDate(new Date(state.task.finishedAt * 1000).toISOString())}` : "从快速发起或任务中心创建批次";
  if (state.task.state === "play_store_manual") {
    $("#runDetail").textContent = `批次已结束，请在实例 ${state.task.instance} 的 Google Play 首页核对当前账号。`;
  }

  $("#taskSectionBadge").textContent = String(taskStateText(state.task.state)).toUpperCase();
  $("#startTask").disabled = active || state.busy;
  $("#stopTask").disabled = !active || state.busy;
  $("#logBatchId").textContent = state.task.id ? `BATCH #${state.task.id}` : "NO BATCH";
  if (state.task.startedAt) state.taskStartedAt = state.task.startedAt;
}

function selectedCleanup() {
  return new FormData($("#startupForm")).getAll("cleanup").filter(Boolean);
}

async function chooseStartupCleanup(index, batch = false) {
  const dialog = $("#startupDialog");
  const instance = state.instances.find((item) => item.index === index);
  const online = Boolean(instance?.device);
  $("#startupInstance").textContent = `INSTANCE ${index} · ${instance?.name || "LDPLAYER"}`;
  $("#startupEntry").closest("label").hidden = !batch;
  $("#startupScope").textContent = batch
    ? "注册入口仅对本批次生效。若选择清理，只在批次开始时清理一次。"
    : online ? "此实例已在线，确认后会立即清理所选数据。" : "模拟器启动并连接 ADB 后，将清理所选数据。";
  $('button[value="skip"]', dialog).textContent = !batch && online ? "仅连接" : "直接启动";
  $("#confirmCleanup").textContent = batch ? "清理并启动批次" : online ? "连接并清理" : "启动并清理";
  $("#confirmCleanup").disabled = !selectedCleanup().length;
  dialog.returnValue = "cancel";
  const closed = new Promise((resolve) => dialog.addEventListener("close", resolve, { once: true }));
  dialog.showModal();
  await closed;
  if (dialog.returnValue === "skip") return [];
  if (dialog.returnValue !== "clean") return null;
  if (state.dashboard?.status.ldplayer.autoPrepare === undefined) {
    toast("当前控制台尚未加载清理功能，请重启 start.bat 后刷新页面。", true);
    return null;
  }
  return selectedCleanup();
}

async function startBatch(payload) {
  if (state.busy) return;
  if (payload.mode === "new" && state.dashboard?.status.ldplayer.autoPrepare !== false) {
    const entry = $("#startupEntry");
    const viaPlayStore = payload.viaPlayStore ?? state.settings?.registration?.viaPlayStore ?? true;
    entry.value = viaPlayStore ? "playStore" : "gmail";
    const cleanup = await chooseStartupCleanup(payload.instance, true);
    if (!cleanup) return;
    payload.viaPlayStore = entry.value === "playStore";
    payload.startupCleanup = cleanup;
  }
  state.busy = true;
  try {
    const body = await api("/api/task/start", { method: "POST", body: JSON.stringify(payload) });
    state.logOffset = 0;
    state.logTaskId = body.task.id;
    state.taskStartedAt = body.task.startedAt;
    $("#logOutput").textContent = "";
    renderTask(body.task);
    toast(`批次 #${body.task.id} 已创建`);
    showPage("tasks");
  } catch (error) {
    toast(error.message, true);
  } finally {
    state.busy = false;
    renderTask(state.task);
  }
}

function fullTaskPayload() {
  return {
    instance: Number($("#taskInstance").value),
    mode: $("#taskMode").value,
    prefix: $("#taskPrefix").value.trim(),
    quantity: Number($("#taskQuantity").value),
    passwordLength: Number($("#taskPasswordLength").value),
    autoPhone: $("#taskAutoPhone").checked,
    waitPhone: $("#taskWaitPhone").checked,
    acceptTerms: $("#taskTerms").checked,
    secondLogin: $("#taskSecondLogin").checked,
    enable2fa: $("#taskTwofa").checked,
    keepEmulator: $("#taskKeep").checked,
    viaPlayStore: $("#taskPlayStore").checked,
    snapshotAfter: $("#taskSnapshot").checked,
  };
}

async function stopBatch() {
  state.busy = true;
  try {
    const body = await api("/api/task/stop", { method: "POST", body: "{}" });
    renderTask(body.task);
    toast("停止指令已发送");
  } catch (error) {
    toast(error.message, true);
  } finally {
    state.busy = false;
  }
}

async function pollLog() {
  try {
    const body = await api(`/api/task/log?offset=${state.logOffset}`);
    if (body.task.id && body.task.id !== state.logTaskId) {
      state.logTaskId = body.task.id;
      state.logOffset = 0;
      $("#logOutput").textContent = "";
      renderTask(body.task);
      return;
    }
    if (body.text) {
      const output = $("#logOutput");
      output.textContent += body.text;
      output.scrollTop = output.scrollHeight;
    }
    state.logOffset = body.offset;
    renderTask(body.task);
  } catch (_) {
  }
}

function historyRow(raw) {
  const item = normalizeTaskResult(raw);
  const progress = `${item.completed}/${item.total}${item.failed ? ` · 失败 ${item.failed}` : ""}`;
  return `
    <tr>
      <td><strong>#${escapeHtml(item.id)}</strong></td>
      <td>INDEX ${item.instance}</td>
      <td><span class="state-badge ${escapeHtml(item.state)}">${escapeHtml(taskStateText(item.state))}</span></td>
      <td>${escapeHtml(progress)}</td>
      <td>${escapeHtml(formatDate(item.startedAt))}</td>
      <td>${item.exitCode ?? "—"}</td>
    </tr>`;
}

function renderHistory(items) {
  $("#taskHistory").innerHTML = items.length
    ? items.map(historyRow).join("")
    : '<tr class="empty-row"><td colspan="6">还没有任务历史。</td></tr>';
}

async function refreshHistory() {
  try {
    const body = await api("/api/task/history");
    renderHistory(body.items || []);
  } catch (error) {
    toast(error.message, true);
  }
}

function deviceCard(item, order) {
  const online = Boolean(item.device);
  const cleaning = state.cleaningIndex === item.index;
  return `
    <article class="card device-card" data-index="${item.index}" style="animation-delay:${order * 60}ms">
      <div class="device-top">
        <div><span class="device-number">INSTANCE ${item.index}</span><h3 class="device-name">${escapeHtml(item.name)}</h3></div>
        <span class="device-state ${online ? "online" : ""}">${online ? "ADB ONLINE" : item.android_started ? "BOOTING" : "STOPPED"}</span>
      </div>
      <div class="device-meta">
        <div><span>ADB PORT</span><b>${item.adb_port}</b></div>
        <div><span>PLAYER PID</span><b>${item.pid > 0 ? item.pid : "—"}</b></div>
        <div><span>DEVICE</span><b>${escapeHtml(item.device || "—")}</b></div>
      </div>
      <div class="device-actions">
        <button class="outline-button" data-device-action="launch" data-index="${item.index}" type="button" ${cleaning ? "disabled" : ""}>${cleaning ? "正在连接并清理…" : online ? "重新连接" : "启动实例"}</button>
        <button class="danger-button" data-device-action="stop" data-index="${item.index}" type="button" ${item.android_started && !cleaning ? "" : "disabled"}>停止</button>
      </div>
    </article>`;
}

async function refreshInstances() {
  try {
    const body = await api("/api/instances");
    state.instances = body.instances || [];
    $("#deviceGrid").innerHTML = state.instances.length
      ? state.instances.map(deviceCard).join("")
      : '<article class="card device-card">没有找到雷电实例。</article>';
    populateInstanceSelects(state.instances);
    renderDashboardDevices(state.instances);
  } catch (error) {
    $("#deviceGrid").innerHTML = `<article class="card device-card">${escapeHtml(error.message)}</article>`;
  }
}

async function deviceAction(action, index) {
  if (state.busy) return;
  const payload = { index: Number(index) };
  if (action === "launch") {
    const cleanup = await chooseStartupCleanup(payload.index);
    if (!cleanup) return;
    payload.startupCleanup = cleanup;
    if (cleanup.length) {
      state.cleaningIndex = payload.index;
      $("#deviceGrid").innerHTML = state.instances.map(deviceCard).join("");
    }
  }
  state.busy = true;
  toast(action === "launch" ? `正在连接实例 ${index}…` : `正在停止实例 ${index}…`);
  try {
    const result = await api(`/api/instance/${action}`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (result.warnings?.length) {
      toast(`实例 ${index} 已连接。${result.warnings.join("。")}`, true);
    } else if (result.warnings && payload.startupCleanup?.length) {
      toast(`实例 ${index} 已连接，所选数据已清理`);
    } else {
      toast(action === "launch" ? `实例 ${index} 已连接` : `实例 ${index} 已停止`);
    }
  } catch (error) {
    toast(error.message, true);
  } finally {
    state.cleaningIndex = null;
    state.busy = false;
    await Promise.all([refreshInstances(), refreshDashboard(true)]);
  }
}

function renderRuntime(status) {
  if (!status) return;
  const values = [
    ["LDPlayer", status.ldplayer?.path || "未找到"],
    ["ADB", status.adb?.path || "不可用"],
    ["Appium", status.appium?.ok ? `v${status.appium.version || "ready"}` : "未启动"],
    ["Python", status.python?.version || "—"],
    ["数据库", status.database?.path || "—"],
    ["加密", status.database?.encryption || "—"],
    ["环境文件", status.envFile ? "已加载" : "未创建"],
    ["SMS 服务", status.sms?.provider ? `${status.sms.provider}${status.sms.configured ? " ✓" : ""}` : "未配置"],
    ["代理", status.proxy?.ok ? `${status.proxy.region || ""} 已接入` : "未配置"],
    ["当前任务", taskStateText(status.task?.state || "idle")],
    ["登录会话", status.logins?.length ? `${status.logins.length} 个在线` : "无"],
  ];
  $("#runtimeGrid").innerHTML = values.map(([label, value]) =>
    `<div class="runtime-item"><span>${escapeHtml(label)}</span><b title="${escapeHtml(value)}">${escapeHtml(value)}</b></div>`
  ).join("");
}

function accountRow(account) {
  const tags = (account.tags || []).slice(0, 3).map((tag) => `<span class="tag">${escapeHtml(tag)}</span>`).join("") || "—";
  const creds = [account.hasPassword ? "P" : "", account.hasRecoveryEmail ? "R" : "", account.hasPhone ? "T" : ""].filter(Boolean).join(" · ") || "—";
  const env = account.environmentPath ? "ENV" : "";
  return `
    <tr>
      <td><strong>${escapeHtml(account.email)}</strong><span>#${escapeHtml(account.id)} · ${escapeHtml(account.source)} · ${escapeHtml(env || "NO ENV")}</span></td>
      <td><span class="state-badge ${escapeHtml(account.status)}">${escapeHtml(accountStatusText(account.status))}</span></td>
      <td><span class="twofa-badge ${escapeHtml(account.twofaStatus)}">${escapeHtml(twofaText(account.twofaStatus))}</span></td>
      <td><span class="credential-dots">${escapeHtml(creds)}</span></td>
      <td>${tags}</td>
      <td>${escapeHtml(formatDate(account.updatedAt))}</td>
      <td><div class="row-actions">
        <button class="table-action" data-account-copy="${account.id}" data-email="${escapeHtml(account.email)}" type="button">复制账号</button>
        <button class="table-action" data-account-login="${account.id}" type="button">登录环境</button>
        <button class="table-action" data-account="${account.id}" type="button">管理</button>
      </div></td>
    </tr>`;
}

async function refreshAccounts() {
  const query = new URLSearchParams({
    q: $("#accountSearch").value.trim(),
    status: $("#accountStatusFilter").value,
    twofa: $("#accountTwofaFilter").value,
  });
  try {
    const body = await api(`/api/accounts?${query}`);
    $("#accountRows").innerHTML = body.items.length
      ? body.items.map(accountRow).join("")
      : '<tr class="empty-row"><td colspan="7">没有匹配的账号。</td></tr>';
    $("#accountCount").textContent = `${body.total} 个账号`;
  } catch (error) {
    toast(error.message, true);
  }
}

function clearTotpTimer() {
  clearInterval(state.totpTimer);
  state.totpTimer = null;
  state.totpRemaining = 0;
}

function renderTotpDisplay(code = "", remaining = 0) {
  const formatted = code ? `${code.slice(0, 3)} ${code.slice(3)}` : "—— ——";
  $("#totpCode").textContent = formatted;
  $("#totpRemaining").textContent = code ? `${remaining} 秒后刷新` : "等待密钥";
  $("#totpDial").style.setProperty("--progress", `${Math.max(0, Math.min(30, remaining)) * 12}deg`);
}

async function refreshTotpCode() {
  const id = $("#accountId").value;
  if (!id || !$("#accountTotp").value) {
    renderTotpDisplay();
    return;
  }
  try {
    const body = await api(`/api/accounts/${id}/totp`);
    state.totpRemaining = body.totp.remaining;
    renderTotpDisplay(body.totp.code, state.totpRemaining);
    clearInterval(state.totpTimer);
    state.totpTimer = setInterval(async () => {
      state.totpRemaining -= 1;
      if (state.totpRemaining <= 0) {
        await refreshTotpCode();
      } else {
        renderTotpDisplay(body.totp.code, state.totpRemaining);
      }
    }, 1000);
  } catch (_) {
    renderTotpDisplay();
  }
}

function fillAccountForm(account = {}) {
  state.selectedAccount = account;
  $("#accountId").value = account.id || "";
  $("#accountEmail").value = account.email || "";
  $("#accountPassword").value = account.password || "";
  $("#accountRecovery").value = account.recoveryEmail || "";
  $("#accountPhone").value = account.phone || "";
  $("#accountStatus").value = account.status || "active";
  $("#accountTags").value = (account.tags || []).join(", ");
  $("#accountNotes").value = account.notes || "";
  $("#accountProxy").value = account.proxyUrl || "";
  $("#accountEnvironment").value = account.environmentPath || "";
  $("#accountAndroidId").value = account.androidId || account.environmentFingerprint?.android_id || "";
  $("#accountSmsProvider").value = account.smsProvider || "";
  $("#accountTotp").value = account.totpSecret || "";
  $("#accountTwofa").value = account.twofaStatus || "off";
  $("#accountDialogTitle").textContent = account.id ? account.email : "添加账号";
  $("#deleteAccount").hidden = !account.id;
  $("#totpStatusBadge").textContent = twofaText(account.twofaStatus || "off");
  $("#totpStatusBadge").className = `status-tag ${account.twofaStatus === "off" ? "" : "online"}`;
  renderTotpDisplay();
  clearTotpTimer();
}

async function openAccount(accountId = "") {
  try {
    let account = {};
    if (accountId) {
      const body = await api(`/api/accounts/${accountId}?secrets=1`);
      account = body.account;
    }
    fillAccountForm(account);
    $("#accountDialog").showModal();
    if (account.totpSecret) refreshTotpCode();
  } catch (error) {
    toast(error.message, true);
  }
}

function accountPayload() {
  return {
    email: $("#accountEmail").value.trim(),
    password: $("#accountPassword").value,
    recoveryEmail: $("#accountRecovery").value.trim(),
    phone: $("#accountPhone").value.trim(),
    status: $("#accountStatus").value,
    tags: $("#accountTags").value.split(",").map((item) => item.trim()).filter(Boolean),
    notes: $("#accountNotes").value.trim(),
    proxyUrl: $("#accountProxy").value.trim(),
    environmentPath: $("#accountEnvironment").value.trim(),
    androidId: $("#accountAndroidId").value.trim(),
    smsProvider: $("#accountSmsProvider").value.trim(),
    totpSecret: $("#accountTotp").value.trim(),
    twofaStatus: $("#accountTwofa").value,
    twofaMethod: $("#accountTwofa").value === "phone_enabled" ? "phone" : $("#accountTotp").value ? "totp" : "",
  };
}

async function persistAccount(showMessage = true) {
  const id = $("#accountId").value;
  const path = id ? `/api/accounts/${id}` : "/api/accounts";
  const body = await api(path, { method: "POST", body: JSON.stringify(accountPayload()) });
  fillAccountForm(body.account);
  if (showMessage) toast(id ? "账号已更新" : "账号已添加");
  return body.account;
}

async function saveAccount() {
  if (!$("#accountEmail").reportValidity()) return;
  try {
    await persistAccount();
    $("#accountDialog").close();
    clearTotpTimer();
    await Promise.all([refreshAccounts(), refreshDashboard(true)]);
  } catch (error) {
    toast(error.message, true);
  }
}

async function deleteAccount() {
  const id = $("#accountId").value;
  if (!id || !window.confirm("确定删除这个账号记录？此操作不会删除 Google 账号。")) return;
  try {
    await api(`/api/accounts/${id}/delete`, { method: "POST", body: "{}" });
    $("#accountDialog").close();
    clearTotpTimer();
    toast("账号记录已删除");
    await Promise.all([refreshAccounts(), refreshDashboard(true)]);
  } catch (error) {
    toast(error.message, true);
  }
}

async function generateTotp() {
  if (!$("#accountEmail").reportValidity()) return;
  try {
    const account = await persistAccount(false);
    const body = await api(`/api/accounts/${account.id}/totp`, {
      method: "POST",
      body: JSON.stringify({ generate: true, status: "pending" }),
    });
    fillAccountForm(body.account);
    $("#accountTwofa").value = "pending";
    toast("已生成 TOTP 密钥，绑定 Google 后再标记为已启用");
    refreshTotpCode();
  } catch (error) {
    toast(error.message, true);
  }
}

async function copyText(value, label = "内容") {
  if (!value) {
    toast(`${label}为空`, true);
    return;
  }
  try {
    await navigator.clipboard.writeText(value);
    toast(`${label}已复制`);
    const seconds = Number(state.settings?.security?.clipboardClearSeconds || 0);
    if (seconds > 0) {
      setTimeout(() => navigator.clipboard.writeText("").catch(() => {}), seconds * 1000);
    }
  } catch (error) {
    toast(`复制失败：${error.message}`, true);
  }
}

async function copyAccountCredentials(id, email) {
  try {
    const body = await api(`/api/accounts/${id}?secrets=1`);
    const text = body.account.password ? `${email}\t${body.account.password}` : email;
    await copyText(text, "账号凭据");
  } catch (error) {
    toast(error.message, true);
  }
}

function getNested(object, path) {
  return path.split(".").reduce((value, key) => value?.[key], object);
}

function setNested(object, path, value) {
  const keys = path.split(".");
  let target = object;
  keys.slice(0, -1).forEach((key) => {
    target[key] ||= {};
    target = target[key];
  });
  target[keys.at(-1)] = value;
}

function fillSettingsForm(settings) {
  $$("[data-setting]").forEach((input) => {
    const value = getNested(settings, input.dataset.setting);
    if (input.type === "checkbox") input.checked = Boolean(value);
    else input.value = value ?? "";
  });
  applySettingsToTask(settings);
}

function collectSettings() {
  const value = {};
  $$("[data-setting]").forEach((input) => {
    let item;
    if (input.type === "checkbox") item = input.checked;
    else if (input.type === "number") item = Number(input.value);
    else item = input.value;
    setNested(value, input.dataset.setting, item);
  });
  return value;
}

function applySettingsToTask(settings) {
  const registration = settings.registration || {};
  $("#quickPrefix").value = registration.prefix || "";
  $("#quickQuantity").value = registration.quantity || 1;
  $("#taskPrefix").value = registration.prefix || "";
  $("#taskQuantity").value = registration.quantity || 1;
  $("#taskPasswordLength").value = registration.passwordLength || 12;
  $("#taskAutoPhone").checked = Boolean(registration.autoPhone);
  $("#taskWaitPhone").checked = Boolean(registration.waitPhone);
  $("#taskTerms").checked = Boolean(registration.acceptTerms);
  $("#taskSecondLogin").checked = Boolean(registration.secondLogin);
  $("#taskTwofa").checked = Boolean(registration.enable2fa);
  $("#taskKeep").checked = Boolean(registration.keepEmulator);
  $("#taskPlayStore").checked = registration.viaPlayStore !== false;
  $("#taskSnapshot").checked = registration.snapshotAfter !== false;
}

async function loadSettings() {
  try {
    const body = await api("/api/settings");
    state.settings = body.settings;
    fillSettingsForm(state.settings);
  } catch (error) {
    toast(error.message, true);
  }
}

async function saveSettings() {
  try {
    const body = await api("/api/settings", {
      method: "POST",
      body: JSON.stringify(collectSettings()),
    });
    state.settings = body.settings;
    fillSettingsForm(state.settings);
    toast("参数已加密保存");
  } catch (error) {
    toast(error.message, true);
  }
}

function bindEvents() {
  $$(".nav-item").forEach((node) => node.addEventListener("click", () => showPage(node.dataset.page)));
  $$("[data-goto]").forEach((node) => node.addEventListener("click", () => showPage(node.dataset.goto)));
  $("#mobileMenu").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
  $("#globalRefresh").addEventListener("click", () => Promise.all([refreshDashboard(), refreshAccounts(), refreshInstances()]));

  $("#quickRunForm").addEventListener("submit", (event) => {
    event.preventDefault();
    startBatch({
      instance: Number($("#quickInstance").value),
      prefix: $("#quickPrefix").value.trim(),
      quantity: Number($("#quickQuantity").value),
      mode: "new",
    });
  });
  $("#taskForm").addEventListener("submit", (event) => {
    event.preventDefault();
    startBatch(fullTaskPayload());
  });
  $("#stopTask").addEventListener("click", stopBatch);
  $("#clearLog").addEventListener("click", () => { $("#logOutput").textContent = ""; });
  $("#refreshHistory").addEventListener("click", refreshHistory);
  $("#taskMode").addEventListener("change", () => {
    const resume = $("#taskMode").value !== "new";
    $("#taskQuantity").disabled = resume;
    if (resume) $("#taskQuantity").value = 1;
  });

  $("#startupForm").addEventListener("change", () => {
    $("#confirmCleanup").disabled = !selectedCleanup().length;
  });
  $("#deviceGrid").addEventListener("click", (event) => {
    const button = event.target.closest("[data-device-action]");
    if (button) deviceAction(button.dataset.deviceAction, button.dataset.index);
  });
  $("#refreshDevices").addEventListener("click", refreshInstances);

  $("#recentAccounts").addEventListener("click", (event) => {
    const button = event.target.closest("[data-account]");
    if (button) openAccount(button.dataset.account);
  });
  $("#accountRows").addEventListener("click", (event) => {
    const manage = event.target.closest("[data-account]");
    const copy = event.target.closest("[data-account-copy]");
    const login = event.target.closest("[data-account-login]");
    if (manage) openAccount(manage.dataset.account);
    if (copy) copyAccountCredentials(copy.dataset.accountCopy, copy.dataset.email);
    if (login) startAccountLogin(login.dataset.accountLogin);
  });
  $("#loginSessions").addEventListener("click", (event) => {
    const stop = event.target.closest("[data-login-stop]");
    if (stop) stopAccountLogin(stop.dataset.loginStop);
  });
  $("#refreshLogins").addEventListener("click", refreshLogins);
  $("#loginEnvironment").addEventListener("click", async () => {
    const accountId = $("#accountId").value;
    if (!accountId) {
      toast("请先保存账号", true);
      return;
    }
    await startAccountLogin(accountId);
  });
  $("#newAccount").addEventListener("click", () => openAccount());
  $("#saveAccount").addEventListener("click", saveAccount);
  $("#deleteAccount").addEventListener("click", deleteAccount);
  $("#generateTotp").addEventListener("click", generateTotp);
  $("#copyTotpCode").addEventListener("click", () => copyText($("#totpCode").textContent.replace(/\s/g, ""), "TOTP 验证码"));
  $("#accountDialog").addEventListener("close", clearTotpTimer);

  $$("[data-reveal]").forEach((button) => button.addEventListener("click", () => {
    const input = document.getElementById(button.dataset.reveal);
    input.type = input.type === "password" ? "text" : "password";
    button.textContent = input.type === "password" ? "显示" : "隐藏";
  }));
  $$("[data-copy]").forEach((button) => button.addEventListener("click", () => {
    const input = document.getElementById(button.dataset.copy);
    copyText(input.value, input.id === "accountPassword" ? "密码" : "TOTP 密钥");
  }));

  $("#accountSearch").addEventListener("input", () => {
    clearTimeout(state.accountSearchTimer);
    state.accountSearchTimer = setTimeout(refreshAccounts, 240);
  });
  $("#accountStatusFilter").addEventListener("change", refreshAccounts);
  $("#accountTwofaFilter").addEventListener("change", refreshAccounts);
  $("#syncAccounts").addEventListener("click", async () => {
    try {
      const body = await api("/api/accounts/sync", { method: "POST", body: "{}" });
      toast(`已同步 ${body.imported} 条结果`);
      await Promise.all([refreshAccounts(), refreshDashboard(true)]);
    } catch (error) {
      toast(error.message, true);
    }
  });

  $("#settingsForm").addEventListener("submit", (event) => { event.preventDefault(); saveSettings(); });
  $("#saveSettingsTop").addEventListener("click", saveSettings);
}

function startClocks() {
  setInterval(() => {
    $("#sidebarClock").textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    const end = state.task.finishedAt || Date.now() / 1000;
    const seconds = state.taskStartedAt ? Math.max(0, Math.floor(end - state.taskStartedAt)) : 0;
    const h = String(Math.floor(seconds / 3600)).padStart(2, "0");
    const m = String(Math.floor((seconds % 3600) / 60)).padStart(2, "0");
    const s = String(seconds % 60).padStart(2, "0");
    $("#logClock").textContent = `${h}:${m}:${s}`;
  }, 1000);
  setInterval(pollLog, 1200);
  setInterval(() => {
    const seconds = Number(state.settings?.runtime?.refreshSeconds || 5);
    if (Date.now() - (startClocks.lastRefresh || 0) >= seconds * 1000) {
      startClocks.lastRefresh = Date.now();
      refreshDashboard(true);
    }
  }, 1000);
}

async function init() {
  bindEvents();
  startClocks();
  await Promise.all([loadSettings(), refreshDashboard(), pollLog()]);
}

init();
