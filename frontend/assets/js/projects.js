/* Lightweight Long-Term Tracks: right-rail overview, inline next steps, and Track Drawer/Editor dialogs. */
let projectRecords = [];
let selectedProjectId = null;
let activeTrackTab = "active";
let trackEditorDirty = false;
const inFlightTrackSteps = new Set();

const pEscape = (value) => String(value ?? "")
  .replaceAll("&", "&amp;")
  .replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;")
  .replaceAll('"', "&quot;")
  .replaceAll("'", "&#039;");

function getTracksTodayISO() {
  if (window.customToday) return window.customToday;
  if (typeof window.getShanghaiTodayISO === "function") return window.getShanghaiTodayISO();
  if (typeof workspaceTodayISO === "function") return workspaceTodayISO();
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
}

function setProjectStatus(message, error = false) {
  const status = document.getElementById("project-manager-status");
  if (!status) return;
  status.textContent = message || "";
  const semantic = error
    ? "danger"
    : !message
      ? "neutral"
      : message.startsWith("正在")
        ? "info"
        : "success";
  if (typeof applyFeedbackSemantic === "function") {
    applyFeedbackSemantic(status, semantic);
  }
}

async function trackRequest(url, options = {}) {
  const opts = { ...options };
  if (opts.body && (!opts.headers || !opts.headers["Content-Type"])) {
    opts.headers = { "Content-Type": "application/json", ...opts.headers };
  }
  const response = await fetch(url, opts);
  const data = await response.json().catch(() => ({}));
  if (!response.ok || data.ok === false) {
    const err = new Error(data.error || "操作失败，请稍后重试");
    err.status = response.status;
    throw err;
  }
  return data;
}

async function trackRequestWithFallback(primaryUrl, fallbackUrl, options = {}) {
  try {
    const data = await trackRequest(primaryUrl, options);
    return { data, usedFallback: false };
  } catch (error) {
    if (error.status === 404 && fallbackUrl) {
      const data = await trackRequest(fallbackUrl, options);
      return { data, usedFallback: true };
    }
    throw error;
  }
}

function normalizeTrackStatus(rawStatus) {
  if (rawStatus === "archived" || rawStatus === "paused") return "paused";
  if (rawStatus === "completed") return "completed";
  return "active";
}

function normalizeTrackStep(step, trackId, isLegacy = false) {
  const id = step.id ?? step.task_id;
  const title = step.title ?? step.text ?? step.name ?? "";
  return {
    ...step,
    id,
    title,
    done: Boolean(step.done),
    due_date: step.due_date || null,
    highlighted: Boolean(step.highlighted ?? step.flagged),
    track_id: step.track_id ?? trackId,
    track_order: step.track_order ?? step.sort_order ?? 0,
    ref: step.canonical_ref || step.alt_ref || step.ref || (id != null ? (isLegacy ? `project:${trackId}:${id}` : `custom:${id}`) : ""),
  };
}

function normalizeTrackRecord(track, isLegacy = false) {
  const rawSteps = Array.isArray(track.tasks)
    ? track.tasks
    : (Array.isArray(track.steps) ? track.steps : (Array.isArray(track.next_tasks) ? track.next_tasks : []));
  const tasks = rawSteps.map((step) => normalizeTrackStep(step, track.id, isLegacy));
  const completedCount = track.completed_count ?? tasks.filter((s) => s.done).length;
  const pendingCount = track.pending_count ?? tasks.filter((s) => !s.done).length;
  const totalCount = track.total_count ?? (completedCount + pendingCount);
  return {
    ...track,
    isLegacyTrack: isLegacy,
    status: normalizeTrackStatus(track.status),
    tasks,
    completed_count: completedCount,
    pending_count: pendingCount,
    total_count: totalCount,
  };
}

function trackById(trackId) {
  return projectRecords.find((t) => Number(t.id) === Number(trackId));
}

function projectById(projectId) {
  return trackById(projectId);
}

window.getTrackOptions = () => projectRecords.filter((t) => t.status === "active");

async function confirmTrackAction({ title, message, confirmLabel = "确认", cancelLabel = "取消", tone = "danger" }) {
  if (typeof window.uiConfirm === "function") {
    return await window.uiConfirm({ title, message, confirmLabel, cancelLabel, tone });
  }
  return false;
}

function formatTrackDueBadge(dueDate) {
  if (!dueDate) return "";
  return `目标 ${dueDate.slice(5)}`;
}

function trackOverviewPendingSteps(track) {
  const isLegacy = Boolean(track.isLegacyTrack);
  const candidates = Array.isArray(track.next_tasks) && track.next_tasks.length
    ? track.next_tasks.map((s) => normalizeTrackStep(s, track.id, isLegacy))
    : (track.tasks && track.tasks.length
      ? track.tasks
      : (track.recent_task ? [normalizeTrackStep(track.recent_task, track.id, isLegacy)] : []));
  return candidates.filter((s) => !s.done).slice(0, 2);
}

function renderProjectOverviewState(title, copy, actionLabel = "", action = "", secondaryLabel = "", secondaryAction = "") {
  const container = document.getElementById("project-overview-content");
  if (!container) return;
  container.innerHTML = `
    <div class="ui-empty rail-empty-state">
      <span class="ui-empty__art" aria-hidden="true">
        <svg class="ui-empty-svg" width="72" height="64" viewBox="0 0 72 64" fill="none" xmlns="http://www.w3.org/2000/svg">
          <circle cx="36" cy="32" r="27" fill="var(--color-empty-halo)" stroke="var(--color-empty-halo-ring)" stroke-width="1"/>
          <rect x="21" y="15" width="24" height="30" rx="4" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke-soft)" stroke-width="1.3"/>
          <rect x="27" y="19" width="26" height="30" rx="4.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4" stroke-dasharray="3.5 2.5"/>
          <path d="M33 27H47" stroke="var(--color-empty-accent)" stroke-width="1.6" stroke-linecap="round"/>
          <path d="M33 33H44" stroke="var(--color-empty-accent-soft)" stroke-width="1.5" stroke-linecap="round"/>
          <path d="M33 39H40" stroke="var(--color-empty-stroke-soft)" stroke-width="1.5" stroke-linecap="round"/>
          <circle cx="26" cy="42" r="5.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.5"/>
          <path d="M26 39.4V44.6M23.8 42.4L26 44.6L28.2 42.4" stroke="var(--color-empty-accent)" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/>
          <path d="M54 13L54.9 15.6L57.5 16.5L54.9 17.4L54 20L53.1 17.4L50.5 16.5L53.1 15.6Z" fill="var(--color-qidi-gold, #CCAA65)"/>
        </svg>
      </span>
      <div><strong>${pEscape(title)}</strong><p>${pEscape(copy)}</p></div>
      ${(actionLabel || secondaryLabel) ? `
        <div class="ui-empty__actions">
          ${actionLabel ? `<button type="button" class="ui-button ui-button--primary project-empty-create" onclick="${action}">${pEscape(actionLabel)}</button>` : ""}
          ${secondaryLabel ? `<button type="button" class="ui-button ui-button--secondary" onclick="${secondaryAction}">${pEscape(secondaryLabel)}</button>` : ""}
        </div>` : ""}
    </div>`;
}

function renderProjectOverview(data, isLegacy = false) {
  const container = document.getElementById("project-overview-content");
  if (!container) return;

  const rawActive = data.active_tracks || data.active_projects || [];
  const activeTracks = rawActive.map((t) => normalizeTrackRecord(t, isLegacy));
  const activeCount = Number(data.active_track_count ?? data.active_project_count ?? activeTracks.length);
  const pausedCount = Number(data.paused_count ?? data.archived_count ?? 0);
  const completedCount = Number(data.completed_count ?? 0);

  document.querySelectorAll("#active-project-count").forEach((el) => { el.textContent = String(activeCount); });
  const railSub = document.getElementById("long-term-projects-sub");
  if (railSub) railSub.textContent = activeCount ? `${activeCount} 条进行中` : "暂无主线";

  if (!activeCount) {
    const hasHistory = pausedCount + completedCount > 0;
    renderProjectOverviewState(
      "暂无长期主线",
      "建立一条长期主线，把目标拆成 1–2 个下一步。",
      "新建主线",
      "openTrackEditorModal()",
      hasHistory ? `查看已暂放/已完成 (${pausedCount + completedCount})` : "",
      hasHistory ? "openTrackDrawer(null, 'paused')" : "",
    );
    return;
  }

  container.innerHTML = `
    <div class="proj proj-overview-all">
      <div class="proj-overview-all-list track-rail-list">
        ${activeTracks.map((track) => {
          const total = track.total_count || 0;
          const done = track.completed_count || 0;
          const ratio = total > 0 ? Math.min(1, Math.max(0, done / total)) : 0;
          const dueText = track.due_date ? formatTrackDueBadge(track.due_date) : "";
          const nextSteps = trackOverviewPendingSteps(track);
          return `
            <article class="track-rail-item" data-track-id="${track.id}">
              <div class="track-rail-header">
                <button type="button" class="ui-button ui-button--text ui-button--start track-rail-name-btn" onclick="openTrackDrawer(${track.id})">
                  <span class="track-rail-name">${pEscape(track.name)}</span>
                </button>
                <div class="track-rail-badges">
                  ${dueText ? `<span class="track-rail-due">${pEscape(dueText)}</span>` : ""}
                  <span class="proj-overview-all-progress">${done}/${total}</span>
                  <button type="button" class="ui-icon-button icon-btn track-quick-add-toggle" title="添加下一步" aria-label="为 ${pEscape(track.name)} 添加下一步" aria-expanded="false" aria-controls="track-quick-add-${track.id}" onclick="toggleTrackQuickAdd(${track.id}, this)"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14m-7-7h14"></path></svg></button>
                </div>
              </div>
              ${total > 0 ? `
                <div class="ui-progress-track ui-progress-track--compact proj-overview-track" aria-hidden="true">
                  <div class="ui-progress-fill" style="transform: scaleX(${ratio})"></div>
                </div>` : ""}
              ${nextSteps.length ? `
                <div class="track-step-list">
                  ${nextSteps.map((step) => {
                    const stepRefArg = JSON.stringify(step.ref || "");
                    const stepTitleArg = JSON.stringify(step.title);
                    const stepIdArg = JSON.stringify(step.id);
                    return `
                      <div class="track-step-row" data-step-id="${pEscape(step.id)}">
                        <input type="checkbox" class="ui-checkbox track-step-checkbox" aria-label="完成步骤：${pEscape(step.title)}" onchange='toggleTrackStepDone(${track.id}, ${stepIdArg}, this.checked, ${stepRefArg}, ${stepTitleArg})'>
                        <button type="button" class="ui-button ui-button--text ui-button--start track-step-title-btn" onclick='openTrackStepDetail(${stepRefArg}, ${track.id}, ${stepIdArg})'>${pEscape(step.title)}</button>
                        <button type="button" class="ui-button ui-button--text ui-button--sm track-step-schedule-btn" title="排进日程" aria-label="排进日程：${pEscape(step.title)}" onclick='scheduleTrackStep(${stepTitleArg}, ${track.id}, ${stepIdArg}, ${JSON.stringify(step.due_date || "")}, ${Boolean(step.highlighted)})'>排进日程</button>
                      </div>`;
                  }).join("")}
                </div>` : `<p class="track-rail-no-steps">暂无待办步骤，点击右上角 ＋ 添加下一步</p>`}
              <form class="track-quick-add-form hidden" id="track-quick-add-${track.id}" onsubmit="submitTrackQuickAdd(event, ${track.id})">
                <input type="text" class="ui-control track-quick-add-input" name="step_title" maxlength="40" placeholder="+ 添加下一步…" autocomplete="off" aria-label="为 ${pEscape(track.name)} 添加下一步" onkeydown="handleTrackQuickAddKeydown(event, ${track.id})">
                <button type="submit" class="ui-button ui-button--secondary ui-button--sm track-quick-add-btn">添加</button>
              </form>
            </article>`;
        }).join("")}
      </div>
      <div class="proj-links">
        <button type="button" onclick="openTrackDrawer()" class="ui-button ui-button--text">管理全部主线 →</button>
      </div>
    </div>`;
}

async function loadProjectOverview() {
  const container = document.getElementById("project-overview-content");
  if (container) container.setAttribute("aria-busy", "true");
  try {
    const { data, usedFallback } = await trackRequestWithFallback("/api/tracks/overview", "/api/projects/overview");
    renderProjectOverview(data, usedFallback);
  } catch (error) {
    renderProjectOverviewState("长期主线加载失败", "请稍后重试。");
  } finally {
    if (container) container.setAttribute("aria-busy", "false");
  }
}

let projectTodosRequest = 0;
async function fetchProjectTodos() {
  const requestId = ++projectTodosRequest;
  try {
    const data = await trackRequest("/api/projects/todos");
    if (requestId !== projectTodosRequest) return;
    if (!Array.isArray(data.items)) throw new Error('主线待办读取失败');
    const items = data.items;
    setWorkspaceTodoReadError('project', false);
    if (typeof projectItems !== "undefined") {
      if (JSON.stringify(items) === JSON.stringify(projectItems)) return;
      projectItems = items;
    }
  } catch (error) {
    if (requestId !== projectTodosRequest) return;
    setWorkspaceTodoReadError('project', true);
    console.error("Failed to fetch project todos:", error);
  }
  if (typeof renderUnifiedList === "function") renderUnifiedList();
}

async function loadProjects(preferredId = null, { silentStatus = false } = {}) {
  const list = document.getElementById("track-drawer-list");
  if (list) list.setAttribute("aria-busy", "true");
  if (!silentStatus) setProjectStatus("正在加载长期主线…");
  try {
    const { data, usedFallback } = await trackRequestWithFallback("/api/tracks", "/api/projects");
    const raw = data.tracks || data.projects || [];
    projectRecords = raw.map((t) => normalizeTrackRecord(t, usedFallback));
    if (preferredId !== null && trackById(preferredId)) {
      selectedProjectId = Number(preferredId);
      activeTrackTab = trackById(preferredId).status;
    } else if (!trackById(selectedProjectId) || trackById(selectedProjectId).status !== activeTrackTab) {
      const inTab = projectRecords.find((t) => t.status === activeTrackTab);
      selectedProjectId = inTab?.id ?? projectRecords[0]?.id ?? null;
      if (selectedProjectId && trackById(selectedProjectId)) {
        activeTrackTab = trackById(selectedProjectId).status;
      }
    }
    renderTrackDrawer();
    if (!silentStatus) setProjectStatus("");
    return true;
  } catch (error) {
    setProjectStatus(error.message || "长期主线加载失败，请稍后重试", true);
    return false;
  } finally {
    if (list) list.setAttribute("aria-busy", "false");
  }
}

function syncProjectTabsUI(activeTabName) {
  activeTrackTab = activeTabName === "archived" ? "paused" : activeTabName;
  const tabsEl = document.querySelector(".track-drawer-tabs");
  let activeBtn = null;
  document.querySelectorAll(".track-drawer-tabs .project-tab-btn").forEach((btn) => {
    const isActive = btn.dataset.tab === activeTrackTab;
    btn.classList.toggle("active", isActive);
    btn.setAttribute("aria-selected", String(isActive));
    if (isActive) activeBtn = btn;
  });
  if (tabsEl && activeBtn && window.uiMotion?.glideIndicator) {
    window.uiMotion.glideIndicator(tabsEl, activeBtn);
  }
}

function switchProjectTab(tabName) {
  syncProjectTabsUI(tabName);
  const visible = projectRecords.filter((t) => t.status === activeTrackTab);
  selectedProjectId = visible[0]?.id ?? null;
  renderTrackDrawer();
}

function renderTrackDrawer() {
  const active = projectRecords.filter((t) => t.status === "active");
  const paused = projectRecords.filter((t) => t.status === "paused");
  const completed = projectRecords.filter((t) => t.status === "completed");

  const activeCountEl = document.getElementById("active-project-count");
  if (activeCountEl) activeCountEl.textContent = String(active.length);
  const pausedCountEl = document.getElementById("paused-track-count");
  if (pausedCountEl) pausedCountEl.textContent = String(paused.length);
  const completedCountEl = document.getElementById("completed-project-count");
  if (completedCountEl) completedCountEl.textContent = String(completed.length);

  syncProjectTabsUI(activeTrackTab);
  const listEl = document.getElementById("track-drawer-list");
  const detailEl = document.getElementById("track-drawer-detail");
  if (!listEl || !detailEl) return;

  const visible = projectRecords.filter((t) => t.status === activeTrackTab);
  if (!visible.some((t) => Number(t.id) === Number(selectedProjectId))) {
    selectedProjectId = visible[0]?.id ?? null;
  }

  if (!visible.length) {
    const emptyCopy = activeTrackTab === "active"
      ? "暂无进行中的主线"
      : (activeTrackTab === "paused" ? "暂无已暂放的主线" : "暂无已完成的主线");
    listEl.innerHTML = `<div class="ui-empty ui-empty--compact"><strong>${emptyCopy}</strong></div>`;
  } else {
    listEl.innerHTML = visible.map((track) => {
      const isSelected = Number(track.id) === Number(selectedProjectId);
      const total = track.total_count || 0;
      const done = track.completed_count || 0;
      return `
        <button type="button"
          class="ui-button ui-button--text ui-nav-item track-drawer-item${isSelected ? " is-selected" : ""}"
          data-track-id="${track.id}"
          ${isSelected ? 'aria-current="true"' : ""}
          onclick="selectTrackInDrawer(${track.id})">
          <span class="track-drawer-item-name">${pEscape(track.name)}</span>
          <span class="ui-count-pill">${done}/${total}</span>
        </button>`;
    }).join("");
  }

  const selected = trackById(selectedProjectId);
  if (!selected) {
    detailEl.innerHTML = `
      <div class="ui-empty ui-empty--compact">
        <strong>${activeTrackTab === "active" ? "创建第一条长期主线" : "从左侧选择一条主线查看详情"}</strong>
        <p>${activeTrackTab === "active" ? "用轻量主线承载需要多步推进的长期目标。" : "可随时重新开启或删除历史主线。"}</p>
        ${activeTrackTab === "active" ? '<button type="button" class="ui-button ui-button--primary" onclick="openTrackEditorModal()">新建主线</button>' : ""}
      </div>`;
    return;
  }

  const isActive = selected.status === "active";
  const steps = [...selected.tasks].sort((a, b) => (a.track_order - b.track_order) || (Number(a.id) - Number(b.id)));
  const pendingSteps = steps.filter((s) => !s.done);
  const completedSteps = steps.filter((s) => s.done);
  const total = selected.total_count || steps.length;
  const done = selected.completed_count || completedSteps.length;
  const ratio = total > 0 ? Math.min(1, Math.max(0, done / total)) : 0;
  const statusText = selected.status === "active" ? "进行中" : (selected.status === "paused" ? "已暂放" : "已完成");
  const statusTone = selected.status === "active" ? "success" : (selected.status === "paused" ? "neutral" : "info");

  detailEl.innerHTML = `
    <div class="track-detail-head">
      <div class="track-detail-head-main">
        <div class="track-detail-meta-row">
          <span class="ui-status ui-status--${statusTone}">${statusText}</span>
          ${selected.due_date ? `<span class="ui-tag">目标 ${pEscape(selected.due_date)}</span>` : ""}
          <span class="ui-count-pill">进度 ${done}/${total}</span>
        </div>
        <h3 class="track-detail-title">${pEscape(selected.name)}</h3>
        ${selected.objective ? `<p class="track-detail-objective">${pEscape(selected.objective)}</p>` : ""}
      </div>
      <div class="track-detail-actions">
        <button type="button" class="ui-button ui-button--secondary ui-button--sm" onclick="openTrackEditorModal(${selected.id})">编辑</button>
        ${isActive ? `
          <button type="button" class="ui-button ui-button--secondary ui-button--sm" onclick="pauseTrack(${selected.id})">暂放</button>
          <button type="button" class="ui-button ui-button--primary ui-button--sm" onclick="completeTrack(${selected.id})">完成主线</button>
        ` : `
          <button type="button" class="ui-button ui-button--primary ui-button--sm" onclick="reopenTrack(${selected.id})">重新开启</button>
        `}
        <button type="button" class="ui-button ui-button--danger ui-button--sm" onclick="deleteTrack(${selected.id})">删除</button>
      </div>
    </div>

    <div class="ui-progress-track track-detail-progress" role="progressbar" aria-label="主线完成进度" aria-valuemin="0" aria-valuemax="${total || 1}" aria-valuenow="${done}">
      <div class="ui-progress-fill" style="transform: scaleX(${ratio})"></div>
    </div>

    ${isActive ? `
      <form class="track-drawer-add-form" onsubmit="submitTrackQuickAdd(event, ${selected.id})">
        <input type="text" class="ui-control" name="step_title" maxlength="40" required autocomplete="off" placeholder="+ 添加下一步骤…" aria-label="添加下一步骤">
        <button type="submit" class="ui-button ui-button--primary ui-button--sm">添加步骤</button>
      </form>` : ""}

    <div class="track-drawer-steps">
      ${pendingSteps.length ? pendingSteps.map((step, index) => {
        const stepRefArg = JSON.stringify(step.ref || "");
        const stepTitleArg = JSON.stringify(step.title);
        const stepIdArg = JSON.stringify(step.id);
        return `
          <div class="ui-list-item track-drawer-step-row" data-step-id="${pEscape(step.id)}">
            <input type="checkbox" class="ui-checkbox" ${isActive ? "" : "disabled"} aria-label="完成步骤：${pEscape(step.title)}" onchange='toggleTrackStepDone(${selected.id}, ${stepIdArg}, this.checked, ${stepRefArg}, ${stepTitleArg})'>
            <button type="button" class="ui-button ui-button--text ui-button--start track-drawer-step-title" onclick='openTrackStepDetail(${stepRefArg}, ${selected.id}, ${stepIdArg})'>${pEscape(step.title)}</button>
            ${step.due_date ? `<span class="track-drawer-step-due">${pEscape(step.due_date)}</span>` : ""}
            <div class="track-drawer-step-actions">
              ${isActive ? `
                <button type="button" class="ui-button ui-button--text ui-button--sm" onclick='scheduleTrackStep(${stepTitleArg}, ${selected.id}, ${stepIdArg}, ${JSON.stringify(step.due_date || "")}, ${Boolean(step.highlighted)})' title="排进日程">排进日程</button>
                <button type="button" class="ui-icon-button" ${index === 0 ? "disabled" : ""} onclick='moveTrackStep(${selected.id}, ${stepIdArg}, -1)' title="上移" aria-label="上移 ${pEscape(step.title)}">↑</button>
                <button type="button" class="ui-icon-button" ${index === pendingSteps.length - 1 ? "disabled" : ""} onclick='moveTrackStep(${selected.id}, ${stepIdArg}, 1)' title="下移" aria-label="下移 ${pEscape(step.title)}">↓</button>
                <button type="button" class="ui-icon-button ui-icon-button--danger" onclick='deleteTrackStep(${selected.id}, ${stepIdArg}, ${stepTitleArg}, ${stepRefArg})' title="删除步骤" aria-label="删除步骤 ${pEscape(step.title)}">×</button>
              ` : ""}
            </div>
          </div>`;
      }).join("") : '<p class="muted track-drawer-empty-steps">暂无待办步骤</p>'}
    </div>

    ${completedSteps.length ? `
      <details class="track-drawer-completed">
        <summary>已完成步骤 (${completedSteps.length})</summary>
        <div class="track-drawer-steps is-completed">
          ${completedSteps.map((step) => {
            const stepRefArg = JSON.stringify(step.ref || "");
            const stepTitleArg = JSON.stringify(step.title);
            const stepIdArg = JSON.stringify(step.id);
            return `
              <div class="ui-list-item ui-list-item--muted track-drawer-step-row" data-step-id="${pEscape(step.id)}">
                <input type="checkbox" class="ui-checkbox" checked ${isActive ? "" : "disabled"} aria-label="取消完成：${pEscape(step.title)}" onchange='toggleTrackStepDone(${selected.id}, ${stepIdArg}, this.checked, ${stepRefArg}, ${stepTitleArg})'>
                <button type="button" class="ui-button ui-button--text ui-button--start track-drawer-step-title" onclick='openTrackStepDetail(${stepRefArg}, ${selected.id}, ${stepIdArg})'>${pEscape(step.title)}</button>
                ${isActive ? `<button type="button" class="ui-icon-button ui-icon-button--danger" onclick='deleteTrackStep(${selected.id}, ${stepIdArg}, ${stepTitleArg}, ${stepRefArg})' title="删除步骤" aria-label="删除步骤 ${pEscape(step.title)}">×</button>` : ""}
              </div>`;
          }).join("")}
        </div>
      </details>` : ""}
  `;
  detailEl.querySelectorAll("details.track-drawer-completed").forEach((d) => window.uiMotion?.enhanceDisclosure?.(d));
}

function selectTrackInDrawer(trackId) {
  selectedProjectId = Number(trackId);
  renderTrackDrawer();
}

async function openTrackDrawer(trackId = null, tab = null) {
  const dialog = document.getElementById("track-drawer-dialog");
  if (!dialog) return;
  if (tab) activeTrackTab = normalizeTrackStatus(tab);
  if (trackId !== null && trackId !== undefined) {
    selectedProjectId = Number(trackId);
  }
  if (window.uiDialog?.open) {
    window.uiDialog.open(dialog);
  } else if (!dialog.open) {
    dialog.showModal();
  }
  await loadProjects(trackId, { silentStatus: false });
}
window.openTrackDrawer = openTrackDrawer;

function closeTrackDrawer() {
  const dialog = document.getElementById("track-drawer-dialog");
  if (!dialog) return;
  if (window.uiDialog?.close) {
    window.uiDialog.close(dialog, { force: true });
  } else if (dialog.open) {
    dialog.close();
  }
}
window.closeTrackDrawer = closeTrackDrawer;

function openTrackEditorModal(trackId = null) {
  const dialog = document.getElementById("track-editor-dialog");
  const form = document.getElementById("track-editor-form");
  if (!dialog || !form) return;
  const track = trackId !== null ? trackById(trackId) : null;
  form.reset();
  form.track_id.value = track?.id || "";
  form.name.value = track?.name || "";
  form.objective.value = track?.objective || "";
  form.due_date.value = track?.due_date || "";
  trackEditorDirty = false;
  document.getElementById("track-editor-title").textContent = track ? "编辑主线" : "新建主线";
  document.getElementById("track-editor-error").textContent = "";
  if (window.uiDialog?.open) {
    window.uiDialog.open(dialog, "[name=name]");
  } else {
    if (!dialog.open) dialog.showModal();
    form.name.focus();
  }
}
window.openTrackEditorModal = openTrackEditorModal;

function closeTrackEditorModal({ force = true } = {}) {
  const dialog = document.getElementById("track-editor-dialog");
  if (!dialog) return;
  if (window.uiDialog?.close) {
    window.uiDialog.close(dialog, { force });
  } else if (dialog.open) {
    dialog.close();
  }
  trackEditorDirty = false;
}
window.closeTrackEditorModal = closeTrackEditorModal;

function openProjectModal(projectId = null) {
  openTrackEditorModal(projectId);
}
window.openProjectModal = openProjectModal;

function openProjectsView(projectId = null) {
  return openTrackDrawer(projectId);
}
window.openProjectsView = openProjectsView;

function openProjectDetail(projectId, create = false) {
  if (create) {
    openTrackEditorModal();
    return;
  }
  openTrackDrawer(projectId);
}
window.openProjectDetail = openProjectDetail;

async function refreshProjectSurfaces({ silentStatus = true } = {}) {
  await Promise.all([
    loadProjectOverview(),
    fetchProjectTodos(),
    typeof fetchCustomTodos === "function" ? fetchCustomTodos() : Promise.resolve(),
    typeof loadTodaySchedule === "function" ? loadTodaySchedule() : Promise.resolve(),
  ]);
  if (document.getElementById("track-drawer-dialog")?.open) {
    await loadProjects(selectedProjectId, { silentStatus });
  }
  if (!document.getElementById("dashboard-view-schedule")?.classList.contains("hidden") && typeof loadScheduleManager === "function") {
    await loadScheduleManager({ silentStatus: true });
  }
}
window.refreshProjectSurfaces = refreshProjectSurfaces;

function scheduleTrackStep(title, trackId = null, stepId = null, stepDueDate = "", stepHighlighted = false) {
  if (typeof openScheduleItemModal === "function") {
    const trackStep = (trackId != null && stepId != null)
      ? { trackId, stepId, dueDate: stepDueDate || null, highlighted: Boolean(stepHighlighted) }
      : null;
    openScheduleItemModal("one-off", null, { date: getTracksTodayISO(), title, trackStep });
  }
}
window.scheduleTrackStep = scheduleTrackStep;

function openTrackStepDetail(ref, trackId, stepId) {
  const resolvedRef = ref || `custom:${stepId}`;
  if (typeof openActionDetail === "function") {
    openActionDetail(resolvedRef);
  }
}
window.openTrackStepDetail = openTrackStepDetail;

function toggleTrackQuickAdd(trackId, btn, forceOpen) {
  const form = document.getElementById(`track-quick-add-${trackId}`);
  if (!form) return;
  const toggleBtn = btn || document.querySelector(`[aria-controls="track-quick-add-${trackId}"]`);
  const shouldOpen = typeof forceOpen === "boolean" ? forceOpen : form.classList.contains("hidden");
  form.classList.toggle("hidden", !shouldOpen);
  if (toggleBtn) toggleBtn.setAttribute("aria-expanded", String(shouldOpen));
  if (shouldOpen) {
    const input = form.querySelector(".track-quick-add-input");
    if (input) input.focus();
  }
}
window.toggleTrackQuickAdd = toggleTrackQuickAdd;

function handleTrackQuickAddKeydown(event, trackId) {
  if (event.key !== "Escape") return;
  event.preventDefault();
  event.stopPropagation();
  toggleTrackQuickAdd(trackId, null, false);
  const toggleBtn = document.querySelector(`[aria-controls="track-quick-add-${trackId}"]`);
  if (toggleBtn) toggleBtn.focus();
}
window.handleTrackQuickAddKeydown = handleTrackQuickAddKeydown;

async function submitTrackQuickAdd(event, trackId) {
  event.preventDefault();
  const form = event.currentTarget;
  const input = form.querySelector("[name=step_title]");
  const submit = form.querySelector("[type=submit]");
  const isRailQuickAdd = form.classList.contains("track-quick-add-form");
  const title = input?.value.trim() || "";
  if (!title) return;
  if (submit) submit.disabled = true;
  if (input) input.disabled = true;
  const reqId = (typeof crypto !== "undefined" && crypto.randomUUID)
    ? crypto.randomUUID()
    : `track-step-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  let succeeded = false;
  try {
    const track = trackById(trackId);
    if (track?.isLegacyTrack) {
      await trackRequest(`/api/projects/${trackId}/tasks`, {
        method: "POST",
        body: JSON.stringify({ name: title, request_id: reqId }),
      });
    } else {
      await trackRequest("/api/custom/todos", {
        method: "POST",
        body: JSON.stringify({ text: title, track_id: Number(trackId), request_id: reqId }),
      });
    }
    succeeded = true;
    if (input) input.value = "";
    await refreshProjectSurfaces();
    if (isRailQuickAdd) toggleTrackQuickAdd(trackId, null, false);
    window.uiToast?.show(`已添加步骤「${title}」`, { tone: "success" });
  } catch (error) {
    window.uiToast?.show(error.message || "添加步骤失败", { tone: "danger" });
  } finally {
    if (submit) submit.disabled = false;
    if (input) {
      input.disabled = false;
      if (!isRailQuickAdd || !succeeded) input.focus();
    }
  }
}
window.submitTrackQuickAdd = submitTrackQuickAdd;

async function toggleTrackStepDone(trackId, stepId, done, ref = "", title = "") {
  const lockKey = `${trackId}:${stepId}`;
  if (inFlightTrackSteps.has(lockKey)) return;
  inFlightTrackSteps.add(lockKey);
  try {
    const isLegacyStep = (ref && ref.startsWith("project:")) || Boolean(trackById(trackId)?.isLegacyTrack);
    if (isLegacyStep) {
      await trackRequest(`/api/projects/${trackId}/tasks/${stepId}`, {
        method: "PUT",
        body: JSON.stringify({ done: Boolean(done) }),
      });
    } else {
      await trackRequest(`/api/custom/todos/${stepId}`, {
        method: "PUT",
        body: JSON.stringify({ done: Boolean(done) }),
      });
    }
    await refreshProjectSurfaces();
    if (done) {
      window.uiToast?.show(`已完成「${title || "步骤"}」`, {
        tone: "success",
        actionLabel: "撤销",
        onAction: () => toggleTrackStepDone(trackId, stepId, false, ref, title),
      });
    } else {
      window.uiToast?.show(`已恢复「${title || "步骤"}」`, { tone: "info" });
    }
  } catch (error) {
    window.uiToast?.show(error.message || "更新步骤失败", { tone: "danger" });
    await refreshProjectSurfaces();
  } finally {
    inFlightTrackSteps.delete(lockKey);
  }
}
window.toggleTrackStepDone = toggleTrackStepDone;

async function moveTrackStep(trackId, stepId, delta) {
  const track = trackById(trackId);
  if (!track) return;
  const pending = [...track.tasks]
    .filter((s) => !s.done)
    .sort((a, b) => (a.track_order - b.track_order) || (Number(a.id) - Number(b.id)));
  const idx = pending.findIndex((s) => Number(s.id) === Number(stepId));
  const targetIdx = idx + delta;
  if (idx < 0 || targetIdx < 0 || targetIdx >= pending.length) return;
  const reordered = [...pending];
  const [moved] = reordered.splice(idx, 1);
  reordered.splice(targetIdx, 0, moved);
  try {
    await Promise.all(
      reordered.map((step, orderIndex) =>
        trackRequest(`/api/custom/todos/${step.id}`, {
          method: "PUT",
          body: JSON.stringify({ track_order: orderIndex }),
        }),
      ),
    );
    await refreshProjectSurfaces();
  } catch (error) {
    window.uiToast?.show(error.message || "排序更新失败", { tone: "danger" });
  }
}
window.moveTrackStep = moveTrackStep;

async function deleteTrackStep(trackId, stepId, title = "", ref = "") {
  const confirmed = await confirmTrackAction({
    title: "删除步骤",
    message: `确定永久删除「${title || "该步骤"}」吗？此操作不可撤销。`,
    confirmLabel: "永久删除",
    tone: "danger",
  });
  if (!confirmed) return;
  try {
    const isLegacyStep = (ref && ref.startsWith("project:")) || Boolean(trackById(trackId)?.isLegacyTrack);
    if (isLegacyStep) {
      await trackRequest(`/api/projects/${trackId}/tasks/${stepId}`, { method: "DELETE" });
    } else {
      await trackRequest(`/api/custom/todos/${stepId}`, { method: "DELETE" });
    }
    await refreshProjectSurfaces();
    window.uiToast?.show(`已删除「${title || "步骤"}」`, { tone: "info" });
  } catch (error) {
    window.uiToast?.show(error.message || "删除步骤失败", { tone: "danger" });
  }
}
window.deleteTrackStep = deleteTrackStep;

async function pauseTrack(trackId) {
  const track = trackById(trackId);
  const confirmed = await confirmTrackAction({
    title: "暂放主线",
    message: `确定暂放「${track?.name || "该主线"}」吗？未完成步骤会保留，随时可以重新开启。`,
    confirmLabel: "暂放主线",
    tone: "warning",
  });
  if (!confirmed) return;
  try {
    await trackRequestWithFallback(`/api/tracks/${trackId}/pause`, `/api/projects/${trackId}/archive`, { method: "POST" });
    setProjectStatus("主线已暂放");
    activeTrackTab = "paused";
    await refreshProjectSurfaces();
  } catch (error) {
    setProjectStatus(error.message, true);
  }
}
window.pauseTrack = pauseTrack;

async function completeTrack(trackId) {
  const track = trackById(trackId);
  const pendingCount = track?.pending_count || 0;
  const impact = pendingCount ? `仍有 ${pendingCount} 项未完成步骤，完成主线后它们会保留原状态。` : "该主线的所有步骤均已完成。";
  const confirmed = await confirmTrackAction({
    title: "完成主线",
    message: `${impact} 确认将「${track?.name || "该主线"}」标记为已完成吗？`,
    confirmLabel: "完成主线",
    tone: "primary",
  });
  if (!confirmed) return;
  try {
    await trackRequestWithFallback(`/api/tracks/${trackId}/complete`, `/api/projects/${trackId}/complete`, { method: "POST" });
    setProjectStatus("主线已完成");
    activeTrackTab = "completed";
    await refreshProjectSurfaces();
  } catch (error) {
    setProjectStatus(error.message, true);
  }
}
window.completeTrack = completeTrack;

async function reopenTrack(trackId) {
  try {
    await trackRequestWithFallback(`/api/tracks/${trackId}/reopen`, `/api/projects/${trackId}/reopen`, { method: "POST" });
    selectedProjectId = Number(trackId);
    activeTrackTab = "active";
    setProjectStatus("主线已重新开启");
    await refreshProjectSurfaces();
  } catch (error) {
    setProjectStatus(error.message, true);
  }
}
window.reopenTrack = reopenTrack;

async function deleteTrack(trackId) {
  const track = trackById(trackId);
  const confirmed = await confirmTrackAction({
    title: "删除主线",
    message: `确定永久删除「${track?.name || "该主线"}」吗？此操作不可撤销。`,
    confirmLabel: "永久删除",
    tone: "danger",
  });
  if (!confirmed) return;
  try {
    await trackRequestWithFallback(`/api/tracks/${trackId}`, `/api/projects/${trackId}`, {
      method: "DELETE",
      body: JSON.stringify({ expected_updated_at: track?.updated_at }),
    });
    selectedProjectId = null;
    setProjectStatus("主线已删除");
    await refreshProjectSurfaces();
  } catch (error) {
    setProjectStatus(error.message, true);
  }
}
window.deleteTrack = deleteTrack;

async function saveTrackEditor(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("[type=submit]");
  const errEl = document.getElementById("track-editor-error");
  const id = Number(form.track_id.value) || null;
  const payload = {
    name: form.name.value.trim(),
    objective: form.objective.value.trim(),
    due_date: form.due_date.value || null,
  };
  if (submit) submit.disabled = true;
  if (errEl) errEl.textContent = "";
  try {
    const { data } = await trackRequestWithFallback(
      id ? `/api/tracks/${id}` : "/api/tracks",
      id ? `/api/projects/${id}` : "/api/projects",
      { method: id ? "PUT" : "POST", body: JSON.stringify(payload) },
    );
    const savedTrack = data.track || data.project;
    if (savedTrack?.id) selectedProjectId = savedTrack.id;
    trackEditorDirty = false;
    closeTrackEditorModal({ force: true });
    setProjectStatus(id ? "主线已更新" : "主线已创建");
    await refreshProjectSurfaces();
  } catch (error) {
    if (errEl) errEl.textContent = `${error.message}，当前输入已保留。`;
  } finally {
    if (submit) submit.disabled = false;
  }
}

// Legacy compatibility helpers called from todos.js for project-sourced items
function projectTodoStepUrl(projectId, taskId) {
  const url = `/api/projects/${projectId}/tasks/${taskId}`;
  const canonical = typeof projectItems !== 'undefined' && projectItems.some(item =>
    Number(item.project_id) === Number(projectId) && item.todo_id != null && Number(item.todo_id) === Number(taskId)
  );
  return canonical ? `${url}?by=todo_id` : url;
}

async function toggleProjectTodoFlag(projectId, taskId, kind, current) {
  const url = kind === "project_due" ? `/api/tracks/${projectId}` : projectTodoStepUrl(projectId, taskId);
  const fallback = kind === "project_due" ? `/api/projects/${projectId}` : null;
  const payload = kind === "project_due" ? { due_highlighted: !current } : { highlighted: !current };
  try {
    await trackRequestWithFallback(url, fallback, { method: "PUT", body: JSON.stringify(payload) });
    await refreshProjectSurfaces();
  } catch (error) {
    window.uiToast?.show("标红状态同步失败", { tone: "danger" });
  }
}

async function completeProjectTodo(projectId, taskId, kind, done = true) {
  if (kind === "project_due") {
    await completeTrack(projectId);
    return;
  }
  await toggleTrackStepDone(projectId, taskId, done);
}

async function deleteProjectTodo(projectId, taskId, kind) {
  if (kind === "project_due") {
    const track = trackById(projectId);
    const confirmed = await confirmTrackAction({
      title: "清除目标日期",
      message: `确定要清除「${track?.name || "该主线"}」的目标日期吗？`,
      confirmLabel: "清除日期",
      tone: "warning",
    });
    if (!confirmed) return;
    try {
      await trackRequestWithFallback(`/api/tracks/${projectId}`, `/api/projects/${projectId}`, {
        method: "PUT",
        body: JSON.stringify({ due_date: null }),
      });
      await refreshProjectSurfaces();
    } catch (error) {
      window.uiToast?.show("清除目标日期失败", { tone: "danger" });
    }
    return;
  }
  const step = projectItems.find(item => Number(item.project_id) === Number(projectId) && Number(item.todo_id ?? item.task_id) === Number(taskId));
  await deleteTrackStep(projectId, taskId, "", step?.alt_ref || `project:${projectId}:${taskId}`);
}

function startProjectTodoDueEdit(button) {
  const projectId = Number(button.dataset.projectId);
  const taskId = Number(button.dataset.taskId) || null;
  const kind = button.dataset.projectKind;
  const input = document.createElement("input");
  input.type = "date";
  input.className = "ui-control inline-edit-date-input";
  input.value = button.dataset.dateValue ?? button.textContent.trim();
  const original = input.value;
  let saved = false;
  const finish = async (commit) => {
    if (saved) return;
    saved = true;
    input.replaceWith(button);
    if (typeof renderUnifiedList === "function") renderUnifiedList();
    if (!commit || input.value === original) return;
    try {
      if (kind === "project_due") {
        await trackRequestWithFallback(`/api/tracks/${projectId}`, `/api/projects/${projectId}`, {
          method: "PUT",
          body: JSON.stringify({ due_date: input.value || null }),
        });
      } else {
        await trackRequest(projectTodoStepUrl(projectId, taskId), {
          method: "PUT",
          body: JSON.stringify({ due_date: input.value || null }),
        });
      }
      await refreshProjectSurfaces();
    } catch (error) {
      window.uiToast?.show("日期同步失败，已恢复原日期", { tone: "danger" });
      await fetchProjectTodos();
    }
  };
  button.replaceWith(input);
  input.focus();
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") finish(true);
    if (event.key === "Escape") finish(false);
  });
  input.addEventListener("blur", () => finish(true));
}

document.getElementById("track-editor-form")?.addEventListener("submit", saveTrackEditor);
document.getElementById("track-editor-form")?.addEventListener("input", () => {
  trackEditorDirty = true;
});

const trackDrawerEl = document.getElementById("track-drawer-dialog");
if (trackDrawerEl && window.uiDialog?.bindDialog) {
  window.uiDialog.bindDialog(trackDrawerEl);
}
const trackEditorEl = document.getElementById("track-editor-dialog");
if (trackEditorEl && window.uiDialog?.bindDialog) {
  window.uiDialog.bindDialog(trackEditorEl, {
    isDirty: () => trackEditorDirty,
    onClose: () => { trackEditorDirty = false; },
  });
}

function applyProjectBootstrap(projectsBundle) {
  if (!projectsBundle) return;
  if (projectsBundle.overview) {
    renderProjectOverview(projectsBundle.overview, false);
  }
  if (Array.isArray(projectsBundle.todos) && typeof projectItems !== "undefined") {
    projectItems = projectsBundle.todos;
  }
}
