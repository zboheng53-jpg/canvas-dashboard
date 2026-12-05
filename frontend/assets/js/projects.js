/* Long-term projects V2: overview, project workspace, and todo linkage. */
let projectRecords = [];
let selectedProjectId = null;
let lastViewedProjectId = null;
let projectModalOpener = null;
let activeProjectModal = null;
let projectConfirmAction = null;
let projectDragId = null;
let projectGroupDragId = null;
let projectTaskDragId = null;
let lastProjectProgress = {};
const inFlightProjectTasks = new Set();

function getProjectsTodayISO() {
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

const pEscape = (value) => String(value ?? "")
  .replaceAll("&", "&amp;")
  .replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;")
  .replaceAll('"', "&quot;")
  .replaceAll("'", "&#039;");

function setProjectStatus(message, error = false) {
  const status = document.getElementById("project-manager-status");
  if (!status) return;
  status.textContent = message;
  const semantic = error
    ? "danger"
    : !message
      ? "neutral"
      : message.startsWith("正在")
        ? "info"
        : "success";
  applyFeedbackSemantic(status, semantic);
}

async function projectRequest(url, options = {}) {
  if (options.body) options.headers = {"Content-Type": "application/json", ...options.headers};
  const response = await fetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.ok) {
    throw new Error(data.error || "操作失败，请稍后重试");
  }
  return data;
}

function projectById(projectId) {
  return projectRecords.find((project) => project.id === Number(projectId));
}

function projectDueText(project) {
  if (!project.due_date) return "";
  if (project.due_state === "overdue") return `已逾期 ${project.due_days} 天`;
  if (project.due_state === "today") return "今天截止";
  return `距离截止 ${project.due_days} 天`;
}

function projectTimestamp(value) {
  return value ? value.slice(0, 10) : "";
}

function projectGroupName(project, groupId) {
  if (groupId === null || groupId === undefined) return "未分组";
  return project.groups.find((group) => group.id === groupId)?.name || "未分组";
}

function taskMeta(project, task) {
  const parts = [];
  if (task.group_id !== null) parts.push(projectGroupName(project, task.group_id));
  if (task.due_date) parts.push(task.due_date);
  return parts.join(" · ");
}

function openTrackedModal(modalId, focusSelector) {
  const modal = document.getElementById(modalId);
  if (!modal) return;
  modal.dataset.dirty = "false";
  if (window.uiDialog && typeof window.uiDialog.open === "function") {
    activeProjectModal = modal;
    window.uiDialog.open(modal, focusSelector);
    return;
  }
  projectModalOpener = document.activeElement;
  activeProjectModal = modal;
  modal.classList.remove("hidden");
  requestAnimationFrame(() => modal.querySelector(focusSelector)?.focus());
}

function closeTrackedModal(modalId, force = true) {
  const modal = document.getElementById(modalId);
  if (!modal) return;
  if (window.uiDialog && typeof window.uiDialog.close === "function") {
    if (!force && modal.dataset.dirty === "true") {
      const error = modal.querySelector(".project-modal-error");
      if (error) {
        error.textContent = "有未保存的输入，请使用“取消”明确关闭。";
        window.uiMotion?.nudgeError?.(error);
      }
      return;
    }
    window.uiDialog.close(modal, { force });
    modal.dataset.dirty = "false";
    if (activeProjectModal === modal) activeProjectModal = null;
    return;
  }
  if (!force && modal.dataset.dirty === "true") {
    const error = modal.querySelector(".project-modal-error");
    if (error) error.textContent = "有未保存的输入，请使用“取消”明确关闭。";
    return;
  }
  modal.classList.add("hidden");
  modal.dataset.dirty = "false";
  if (activeProjectModal === modal) activeProjectModal = null;
  const opener = projectModalOpener;
  projectModalOpener = null;
  if (opener && document.contains(opener)) opener.focus();
}

function markProjectModalClean(modalId) {
  const modal = document.getElementById(modalId);
  if (modal) modal.dataset.dirty = "false";
}

function openProjectModal(projectId = null) {
  const form = document.getElementById("project-editor-form");
  const project = projectId === null ? null : projectById(projectId);
  form.reset();
  form.project_id.value = project?.id || "";
  form.name.value = project?.name || "";
  form.objective.value = project?.objective || "";
  form.due_date.value = project?.due_date || "";
  document.getElementById("project-editor-title").textContent = project ? "编辑项目" : "新建项目";
  document.getElementById("project-editor-error").textContent = "";
  openTrackedModal("project-editor-modal", "[name=name]");
}

function closeProjectModal() {
  closeTrackedModal("project-editor-modal");
}

function populateProjectGroupOptions(select, project, selectedGroupId) {
  select.replaceChildren();
  const ungrouped = document.createElement("option");
  ungrouped.value = "";
  ungrouped.textContent = "未分组";
  select.append(ungrouped);
  [...project.groups]
    .sort((a, b) => a.sort_order - b.sort_order)
    .forEach((group) => {
      const option = document.createElement("option");
      option.value = String(group.id);
      option.textContent = group.name;
      select.append(option);
    });
  select.value = selectedGroupId === null || selectedGroupId === undefined ? "" : String(selectedGroupId);
}

function openProjectTaskModal(projectId, taskId = null, groupId = null) {
  const project = projectById(projectId);
  if (!project) return;
  const task = taskId === null ? null : project.tasks.find((item) => item.id === Number(taskId));
  const form = document.getElementById("project-task-form");
  form.reset();
  form.project_id.value = project.id;
  form.task_id.value = task?.id || "";
  form.name.value = task?.name || "";
  form.details.value = task?.details || "";
  form.estimate_minutes.value = task?.estimate_minutes || "";
  form.dataset.updatedAt = task?.updated_at || "";
  form.dataset.originalName = task?.name || "";
  form.dataset.requestId = crypto.randomUUID();
  form.due_date.value = task?.due_date || "";
  form.highlighted.checked = Boolean(task?.highlighted);
  populateProjectGroupOptions(form.group_id, project, task ? task.group_id : groupId);
  document.getElementById("project-task-title").textContent = task ? "编辑任务" : "添加任务";
  document.getElementById("project-task-error").textContent = "";
  const deleteBtn = document.getElementById("project-task-delete-btn");
  if (deleteBtn) {
    if (task) {
      deleteBtn.classList.remove("hidden");
      deleteBtn.onclick = () => {
        closeProjectTaskModal();
        confirmDeleteProjectTask(project.id, task.id);
      };
    } else {
      deleteBtn.classList.add("hidden");
      deleteBtn.onclick = null;
    }
  }
  openTrackedModal("project-task-modal", "[name=name]");
}

function closeProjectTaskModal() {
  const deleteBtn = document.getElementById("project-task-delete-btn");
  if (deleteBtn) {
    deleteBtn.classList.add("hidden");
    deleteBtn.onclick = null;
  }
  closeTrackedModal("project-task-modal");
}

function openProjectGroupModal(projectId, groupId = null) {
  const project = projectById(projectId);
  if (!project) return;
  const group = groupId === null ? null : project.groups.find((item) => item.id === Number(groupId));
  const form = document.getElementById("project-group-form");
  form.reset();
  form.project_id.value = project.id;
  form.group_id.value = group?.id || "";
  form.name.value = group?.name || "";
  document.getElementById("project-group-title").textContent = group ? "重命名分组" : "新建分组";
  document.getElementById("project-group-error").textContent = "";
  openTrackedModal("project-group-modal", "[name=name]");
}

function closeProjectGroupModal() {
  closeTrackedModal("project-group-modal");
}

function showProjectConfirm(title, copy, label, action) {
  document.getElementById("project-confirm-title").textContent = title;
  document.getElementById("project-confirm-copy").textContent = copy;
  document.getElementById("project-confirm-submit").textContent = label;
  projectConfirmAction = action;
  openTrackedModal("project-confirm-modal", "#project-confirm-submit");
}

function closeProjectConfirmModal(confirmed) {
  const action = projectConfirmAction;
  projectConfirmAction = null;
  closeTrackedModal("project-confirm-modal", true);
  if (confirmed && action) action();
}

async function refreshProjectSurfaces({ silentStatus = true } = {}) {
  await Promise.all([
    loadProjects(selectedProjectId, { silentStatus }),
    loadProjectOverview(),
    fetchProjectTodos(),
    loadTodaySchedule(),
  ]);
  if (!document.getElementById("dashboard-view-schedule")?.classList.contains("hidden")) {
    await loadScheduleManager({ silentStatus: true });
  }
}

function syncProjectTabsUI(activeTabName) {
  const tabsEl = document.querySelector(".project-tabs");
  let activeBtn = null;
  document.querySelectorAll(".project-tab-btn").forEach((btn) => {
    const isActive = btn.dataset.tab === activeTabName;
    btn.classList.toggle("active", isActive);
    btn.setAttribute("aria-selected", String(isActive));
    if (isActive) activeBtn = btn;
  });
  if (tabsEl && activeBtn) {
    window.uiMotion?.glideIndicator?.(tabsEl, activeBtn);
  }
}

function selectProjectIdFromContext(preferredId = null) {
  const urlId = Number(new URLSearchParams(window.location.search).get("project"));
  const candidates = [preferredId, urlId, selectedProjectId, lastViewedProjectId]
    .map(Number)
    .filter(Number.isInteger);
  for (const id of candidates) {
    if (projectById(id)) return id;
  }
  return projectRecords.find((project) => project.status === "active")?.id || null;
}

async function loadProjects(preferredId = null, { silentStatus = false } = {}) {
  const list = document.getElementById("project-manager-list");
  if (list) list.setAttribute("aria-busy", "true");
  if (!silentStatus) setProjectStatus("正在加载项目…");
  try {
    const data = await projectRequest("/api/projects");
    projectRecords = data.projects || [];
    lastViewedProjectId = data.last_viewed_project_id;
    selectedProjectId = selectProjectIdFromContext(preferredId);
    if (preferredId && projectById(preferredId)) {
      syncProjectTabsUI(projectById(preferredId).status);
    }
    renderProjectWorkspace();
    if (!silentStatus) setProjectStatus("");
    return true;
  } catch (error) {
    setProjectStatus(error.message || "项目加载失败，请稍后重试", true);
    const detail = document.getElementById("project-detail");
    if (detail) {
      detail.innerHTML = `<div class="ui-empty ui-empty--danger project-detail-empty is-error"><span class="ui-empty__art" aria-hidden="true"></span><strong>项目加载失败</strong><p>请稍后重试。</p></div>`;
    }
    return false;
  } finally {
    if (list) list.setAttribute("aria-busy", "false");
  }
}

function renderProjectWorkspace() {
  const active = projectRecords.filter((project) => project.status === "active");
  const completed = projectRecords.filter((project) => project.status === "completed");
  const archived = projectRecords.filter((project) => project.status === "archived");

  const activeCountEl = document.getElementById("active-project-count");
  if (activeCountEl) activeCountEl.textContent = active.length;
  const completedCountEl = document.getElementById("completed-project-count");
  if (completedCountEl) completedCountEl.textContent = completed.length;
  const archivedCountEl = document.getElementById("archived-project-count");
  if (archivedCountEl) archivedCountEl.textContent = archived.length;

  const activeTabBtn = document.querySelector(".project-tab-btn.active");
  const activeTab = (activeTabBtn && ["active", "completed", "archived"].includes(activeTabBtn.dataset.tab)) ? activeTabBtn.dataset.tab : "active";
  syncProjectTabsUI(activeTab);
  const visible = projectRecords.filter((p) => p.status === activeTab);
  if (!visible.some((p) => p.id === selectedProjectId)) selectedProjectId = visible[0]?.id || null;

  if (activeTab === "active") {
    renderProjectList("project-manager-list", active, false);
  } else if (activeTab === "completed") {
    renderProjectList("project-manager-list", completed, true);
  } else if (activeTab === "archived") {
    renderProjectList("project-manager-list", archived, true);
  }

  renderProjectDetail();
}

function switchProjectTab(tabName) {
  syncProjectTabsUI(tabName);
  renderProjectWorkspace();
}

function renderProjectList(containerId, values, history) {
  const container = document.getElementById(containerId);
  if (!container) return;
  if (!values.length) {
    container.innerHTML = `<div class="ui-empty ui-empty--compact project-list-empty"><strong>${history ? "暂无记录" : "还没有进行中的项目"}</strong></div>`;
    return;
  }
  container.innerHTML = values.map((project) => {
    const isSelected = project.id === selectedProjectId;
    const historyDate = project.status === "completed"
      ? `完成于 ${projectTimestamp(project.completed_at)}`
      : project.status === "archived"
        ? `暂放于 ${projectTimestamp(project.archived_at)}`
        : projectDueText(project);

    const totalTasks = (project.completed_count || 0) + (project.pending_count || 0);
    const progressRatio = totalTasks > 0 ? Math.min(1, Math.max(0, (project.completed_count || 0) / totalTasks)) : 0;
    return `
      <button type="button"
        class="ui-nav-item project-browser-item${isSelected ? " is-selected" : ""}"
        data-project-id="${project.id}"
        ${isSelected ? 'aria-current="true"' : ""}
        draggable="${!history}"
        onclick="selectProject(${project.id})"
        ondragstart="startProjectDrag(event, ${project.id})"
        ondragover="allowProjectDrop(event)"
        ondrop="dropProjectBefore(event, ${project.id})">
        <span class="project-list-name">${pEscape(project.name)}</span>
        ${(historyDate || totalTasks > 0) ? `
          <span class="project-list-meta">
            <span class="project-list-date">${pEscape(historyDate || "无截止日期")}</span>
            ${totalTasks > 0 ? `<span class="ui-count-pill project-list-progress-pill">${project.completed_count || 0}/${totalTasks}</span>` : ""}
          </span>` : ""}
        ${totalTasks > 0 ? `
          <span class="ui-progress-track ui-progress-track--compact" aria-hidden="true">
            <span class="ui-progress-fill" style="transform: scaleX(${progressRatio})"></span>
          </span>` : ""}
      </button>
    `;
  }).join("");
}

function selectProject(projectId) {
  selectedProjectId = Number(projectId);
  const selected = projectById(selectedProjectId);
  const url = new URL(window.location.href);
  url.searchParams.set("project", selectedProjectId);
  history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);

  const activeTabBtn = document.querySelector(".project-tab-btn.active");
  const activeTab = activeTabBtn?.dataset.tab || "active";
  const listContainer = document.getElementById("project-manager-list");
  const targetRow = listContainer?.querySelector(`.project-browser-item[data-project-id="${selectedProjectId}"]`);

  if (selected && selected.status !== activeTab) {
    switchProjectTab(selected.status);
  } else if (targetRow && listContainer) {
    listContainer.querySelectorAll(".project-browser-item").forEach((row) => {
      const isMatch = row === targetRow;
      row.classList.toggle("is-selected", isMatch);
      if (isMatch) {
        row.setAttribute("aria-current", "true");
      } else {
        row.removeAttribute("aria-current");
      }
    });
    renderProjectDetail();
  } else {
    renderProjectWorkspace();
  }
  fetch(`/api/projects/${selectedProjectId}/viewed`, {method: "POST"}).catch(() => {});
}

function openProjectsView(projectId = null) {
  if (projectId !== null) {
    selectedProjectId = Number(projectId);
    const url = new URL(window.location.href);
    url.searchParams.set("project", selectedProjectId);
    history.replaceState({}, "", `${url.pathname}${url.search}${url.hash}`);
  }
  return switchDashboardView("projects").then(() => {
    if (projectId !== null) selectProject(projectId);
  });
}

function openProjectDetail(projectId, create = false) {
  if (create) {
    openProjectsView().then(() => openProjectModal());
    return;
  }
  openProjectsView(projectId);
}

function renderProjectDetail() {
  const detail = document.getElementById("project-detail");
  const project = projectById(selectedProjectId);
  if (!detail) return;
  if (!project) {
    delete detail.dataset.renderedProjectId;
    detail.innerHTML = `
      <div class="ui-empty project-detail-empty">
        <span class="ui-empty__art" aria-hidden="true">
          <svg class="ui-empty-svg" width="72" height="64" viewBox="0 0 72 64" fill="none" xmlns="http://www.w3.org/2000/svg">
            <circle cx="36" cy="32" r="27" fill="var(--color-empty-halo)" stroke="var(--color-empty-halo-ring)" stroke-width="1"/>
            <path d="M22 18V15.5C22 14.3954 22.8954 13.5 24 13.5H30.5C31.6046 13.5 32.5 14.3954 32.5 15.5V18" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4"/>
            <rect x="18" y="18" width="36" height="30" rx="6" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4" stroke-dasharray="3.5 3"/>
            <path d="M26 33H46" stroke="var(--color-empty-stroke-soft)" stroke-width="1.5" stroke-linecap="round"/>
            <circle cx="26" cy="33" r="3.2" fill="var(--color-empty-accent)" stroke="var(--color-empty-accent)" stroke-width="1.4"/>
            <circle cx="36" cy="33" r="3.2" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.5"/>
            <circle cx="46" cy="33" r="3.2" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent-soft)" stroke-width="1.5"/>
            <path d="M52.5 13.5L53.2 15.8L55.5 16.5L53.2 17.2L52.5 19.5L51.8 17.2L49.5 16.5L51.8 15.8L52.5 13.5Z" fill="var(--color-empty-accent-soft)"/>
          </svg>
        </span>
        <strong>${projectRecords.some((item) => item.status === "active") ? "选择一个项目查看详情" : "暂无长期项目"}</strong>
        <p>${projectRecords.length ? "从左侧项目列表中选择。" : "新建一个项目，开始组织长期目标。"}</p>
        ${projectRecords.length ? "" : '<button type="button" class="ui-button ui-button--primary project-button-primary" onclick="openProjectModal()">新建项目</button>'}
      </div>`;
    return;
  }

  const isSameProject = detail.dataset.renderedProjectId === String(project.id);
  const prevScrollTop = isSameProject ? detail.scrollTop : 0;
  const isMoreMenuOpen = isSameProject && detail.querySelector(".project-more-menu[open]") !== null;
  const openDisclosureIds = isSameProject
    ? new Set(
        [...detail.querySelectorAll("details[open][data-disclosure-id]")].map(
          (el) => el.dataset.disclosureId,
        ),
      )
    : new Set();
  const existingTrack = isSameProject
    ? detail.querySelector(".project-detail-progress-track")
    : null;

  const active = project.status === "active";
  const allDone = project.tasks.length > 0 && project.pending_count === 0;
  const statusLabel = project.status === "active" ? "进行中的项目" : project.status === "completed" ? "已完成的项目" : "暂放的项目";

  const doneCount = project.completed_count || 0;
  const totalTasksCount = doneCount + (project.pending_count || 0);
  const progressRatio = totalTasksCount > 0 ? Math.min(1, Math.max(0, doneCount / totalTasksCount)) : 0;
  const prevProgress = lastProjectProgress[project.id];

  const completeProjectBtnHtml = allDone
    ? `<button type="button" class="ui-button ui-button--primary project-button-primary" onclick="confirmCompleteProject(${project.id})">完成项目</button>`
    : `<button type="button" class="ui-button ui-button--secondary project-button-secondary" onclick="confirmCompleteProject(${project.id})">完成项目</button>`;

  detail.innerHTML = `
    <header class="project-detail-header">
      <div class="project-detail-title-row">
        <div>
          <span class="project-detail-kicker">${statusLabel}</span>
          <div class="project-title-line">
            <h2>${pEscape(project.name)}</h2>
          </div>
          <p class="project-objective">${pEscape(project.objective || "尚未填写一句话目标")}</p>
          <div class="project-tags-row">
            <span class="ui-status ui-status--${project.status === "active" ? "success" : project.status === "completed" ? "info" : "neutral"} project-tag-pill status-tag">${project.status === "active" ? "进行中" : project.status === "completed" ? "已完成" : "暂放"}</span>
            ${project.due_date ? `<span class="ui-tag project-tag-pill due-tag">截止 ${project.due_date}</span>` : ""}
            <span class="ui-count-pill project-progress-pill">进度 <span class="project-progress-done">${doneCount}</span>/${totalTasksCount}</span>
          </div>
        </div>
        <div class="project-detail-actions">
          ${active ? completeProjectBtnHtml : `<button type="button" class="ui-button ui-button--primary project-button-primary" onclick="reopenProject(${project.id})">重新开启</button>`}
          <details class="project-more-menu"${isMoreMenuOpen ? " open" : ""}>
            <summary aria-label="更多项目操作">•••</summary>
            <div>
              <button type="button" onclick="openProjectModal(${project.id})" class="ui-button ui-button--secondary"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="project-menu-icon" aria-hidden="true"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path></svg> 编辑项目信息</button>
              ${active ? `<button type="button" class="ui-button ui-button--secondary" onclick="confirmArchiveProject(${project.id})"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="project-menu-icon" aria-hidden="true"><polyline points="21 8 21 21 3 21 3 8"></polyline><rect x="1" y="3" width="22" height="5"></rect><line x1="10" y1="12" x2="14" y2="12"></line></svg> 暂放项目</button>` : ""}
              <hr class="ui-menu-divider project-menu-divider">
              <button type="button" class="ui-button ui-button--danger is-danger" onclick="deleteProjectPermanently(${project.id})">删除项目</button>
            </div>
          </details>
        </div>
      </div>
    </header>
    ${allDone && active ? `
      <div class="ui-alert ui-alert--success project-all-done" role="status">
        <div>
          <strong>所有任务已完成</strong>
          <p>项目不会自动完成；你可以继续添加任务或手动完成项目。</p>
          <div class="project-all-done-actions">
            <button type="button" onclick="openProjectTaskModal(${project.id})" class="ui-button ui-button--secondary">添加新任务</button>
            <button type="button" onclick="confirmCompleteProject(${project.id})" class="ui-button ui-button--primary">完成项目</button>
          </div>
        </div>
      </div>` : ""}

    <div data-progress-slot></div>

    <hr class="project-detail-divider">

    <div class="project-task-toolbar">
      <div>
        <h3 class="project-task-heading">项目任务</h3>
        <p class="muted">桌面端可拖拽调整分组与顺序；点击任务右侧编辑图标可修改所属分组。</p>
      </div>
      ${active ? `
        <div>
          <button type="button" class="ui-button ui-button--secondary project-button-secondary" onclick="openProjectGroupModal(${project.id})">＋ 新建分组</button>
          <button type="button" class="ui-button ui-button--primary project-button-primary" onclick="openProjectTaskModal(${project.id})">＋ 添加任务</button>
        </div>` : ""}
    </div>

    <div class="project-groups">
      ${renderProjectGroups(project)}
    </div>
  `;

  detail.dataset.renderedProjectId = String(project.id);

  // Mount persistent progress track and animate ratio/number cleanly
  const slot = detail.querySelector("[data-progress-slot]");
  if (slot) {
    let track = existingTrack;
    if (!track) {
      track = document.createElement("div");
      track.className = "ui-progress-track project-detail-progress-track";
      track.setAttribute("role", "progressbar");
      track.setAttribute("aria-label", "项目完成进度");
      track.setAttribute("aria-valuemin", "0");
      const fill = document.createElement("div");
      fill.className = "ui-progress-fill";
      fill.style.transform = `scaleX(${progressRatio})`;
      track.append(fill);
    }
    track.setAttribute("aria-valuemax", String(totalTasksCount || 1));
    track.setAttribute("aria-valuenow", String(doneCount));
    slot.replaceWith(track);
    const fill = track.querySelector(".ui-progress-fill");
    if (fill) {
      if (existingTrack) {
        requestAnimationFrame(() => {
          fill.style.transform = `scaleX(${progressRatio})`;
        });
      } else {
        fill.style.transform = `scaleX(${progressRatio})`;
      }
    }
  }

  const doneEl = detail.querySelector(".project-progress-done");
  if (doneEl && isSameProject && prevProgress && prevProgress.done !== doneCount && window.uiMotion?.animateNumber) {
    doneEl.textContent = String(prevProgress.done);
    window.uiMotion.animateNumber(doneEl, doneCount);
  }
  lastProjectProgress[project.id] = { done: doneCount, ratio: progressRatio };

  // Restore open disclosure IDs and enhance disclosures
  detail.querySelectorAll("details[data-disclosure-id]").forEach((el) => {
    if (openDisclosureIds.has(el.dataset.disclosureId)) {
      el.open = true;
    }
    window.uiMotion?.enhanceDisclosure?.(el);
  });

  if (isSameProject) {
    detail.scrollTop = prevScrollTop;
  } else {
    detail.scrollTop = 0;
  }
}

function renderProjectGroups(project) {
  const groups = [...project.groups].sort((a, b) => a.sort_order - b.sort_order);
  const current = [], finished = [];
  for (const group of [...groups, null]) {
    const tasks = project.tasks.filter((t) => t.group_id === (group?.id ?? null));
    if (!group && !tasks.length) continue;
    const html = renderProjectGroup(project, group);
    (tasks.length && tasks.every((t) => t.done) ? finished : current).push(html);
  }
  if (finished.length) {
    current.push(
      `<details class="project-finished-groups" data-disclosure-id="finished-groups"><summary>已完成分组 · ${finished.length}</summary><div class="project-finished-groups-body">${finished.join("")}</div></details>`,
    );
  }
  return current.join("").replaceAll('class="project-group-card"', 'class="ui-card ui-card--subtle project-task-group"');
}

function renderProjectGroup(project, group) {
  const groupId = group?.id ?? null;
  const tasks = project.tasks
    .filter((task) => task.group_id === groupId)
    .sort((a, b) => a.sort_order - b.sort_order);
  const pending = tasks.filter((task) => !task.done);
  const completed = tasks.filter((task) => task.done);
  const active = project.status === "active";
  const groupAttr = groupId === null ? "" : String(groupId);
  const disclosureId = `completed-${groupAttr || "ungrouped"}`;
  return `
    <section class="project-group-card"
      data-group-id="${groupAttr}"
      draggable="${active && group !== null}"
      ondragstart="startProjectGroupDrag(event, ${groupId === null ? "null" : groupId})"
      ondragover="allowProjectTaskDrop(event)"
      ondrop="dropProjectTaskAtEnd(event, ${groupId === null ? "null" : groupId})">
      <header class="project-group-heading">
        <h4>${pEscape(group?.name || "未分组")}</h4>
        ${active ? `
          <div class="project-group-actions">
            ${group !== null ? `
              <button type="button" class="ui-icon-button project-task-action-btn" title="重命名分组" aria-label="重命名分组 ${pEscape(group.name)}" onclick="openProjectGroupModal(${project.id}, ${group.id})">
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path></svg>
              </button>
              <button type="button" class="ui-icon-button ui-icon-button--danger project-task-action-btn is-danger" title="删除分组" aria-label="删除分组 ${pEscape(group.name)}" onclick="deleteProjectGroup(${project.id}, ${group.id})">
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>
              </button>
            ` : ""}
            <button type="button" class="ui-button ui-button--primary project-group-add-task-btn" onclick="openProjectTaskModal(${project.id}, null, ${groupId === null ? "null" : groupId})">＋ 添加任务</button>
          </div>` : ""}
      </header>
      <div class="project-task-list">
        ${pending.length ? pending.map((task) => renderProjectTask(project, task, active)).join("") : ""}
      </div>
      ${completed.length ? `
        <details class="project-completed-tasks" data-disclosure-id="${disclosureId}">
          <summary>
            <span class="project-completed-summary-main">
              <svg class="project-disclosure-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"></polyline></svg>
              <span>已完成 ${completed.length} 项</span>
            </span>
          </summary>
          <div class="project-completed-body">
            <div class="project-task-list">${completed.map((task) => renderProjectTask(project, task, active)).join("")}</div>
            ${active ? `
              <div class="project-completed-actions">
                <button type="button" class="ui-button ui-button--danger ui-button--sm project-completed-clear-btn" onclick="confirmClearCompletedTasks(${project.id}, ${groupId === null ? "null" : groupId})" title="清空该分组所有已完成任务">清空已完成</button>
              </div>` : ""}
          </div>
        </details>` : ""}
    </section>
  `;
}

function renderProjectTask(project, task, active) {
  const groupArg = task.group_id === null ? "null" : task.group_id;
  const dateText = task.due_date ? task.due_date.slice(5) : ""; // MM-DD
  return `
    <article class="ui-list-item ui-list-item--interactive ui-list-item--contained project-task-item${task.done ? " ui-list-item--muted is-done" : ""}"
      data-task-id="${task.id}"
      draggable="${active}"
      ondragstart="startProjectTaskDrag(event, ${task.id})"
      ondragover="allowProjectTaskDrop(event)"
      ondrop="dropProjectTaskBefore(event, ${task.id}, ${groupArg})">
      <input type="checkbox" ${task.done ? "checked" : ""} ${active ? "" : "disabled"}
        aria-label="${task.done ? "取消完成" : "完成"}${pEscape(task.name)}"
        onchange="toggleProjectTask(${project.id}, ${task.id}, this.checked)" class="ui-checkbox">
      <button type="button" class="ui-button ui-button--text ui-button--start project-task-name-btn" onclick="openActionDetail('project:${project.id}:${task.id}')">
        <span class="ui-list-item__title">${pEscape(task.name)}</span>
      </button>
      ${dateText ? `<span class="ui-list-item__meta project-task-date">${pEscape(dateText)}</span>` : ""}
      ${active ? `
        <div class="project-task-actions">
          <button type="button" class="ui-icon-button project-task-action-btn" title="编辑" onclick="openProjectTaskModal(${project.id}, ${task.id})">
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path></svg>
          </button>
          <button type="button" class="ui-icon-button project-task-action-btn${task.highlighted ? " is-active-next" : ""}" title="${task.highlighted ? "取消星标" : "加星标"}" aria-pressed="${Boolean(task.highlighted)}" onclick="toggleProjectTodoFlag(${project.id}, ${task.id}, 'project_task', ${Boolean(task.highlighted)})">★</button>
          <button type="button" class="ui-icon-button ui-icon-button--danger project-task-action-btn is-danger" title="删除任务" onclick="confirmDeleteProjectTask(${project.id}, ${task.id})">
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>
          </button>
        </div>` : ""}
    </article>
  `;
}

async function saveProjectEditor(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("[type=submit]");
  const id = Number(form.project_id.value) || null;
  const payload = {
    name: form.name.value.trim(),
    objective: form.objective.value.trim(),
    due_date: form.due_date.value || null,
  };
  submit.disabled = true;
  document.getElementById("project-editor-error").textContent = "";
  try {
    const data = await projectRequest(id ? `/api/projects/${id}` : "/api/projects", {
      method: id ? "PUT" : "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    selectedProjectId = data.project.id;
    markProjectModalClean("project-editor-modal");
    closeProjectModal();
    setProjectStatus(id ? "项目已更新" : "项目已创建");
    await refreshProjectSurfaces();
  } catch (error) {
    document.getElementById("project-editor-error").textContent = `${error.message}，当前输入已保留。`;
  } finally {
    submit.disabled = false;
  }
}

async function saveProjectTaskEditor(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("[type=submit]");
  const projectId = Number(form.project_id.value);
  const taskId = Number(form.task_id.value) || null;
  const payload = {
    name: form.name.value.trim(),
    details: form.details.value,
    estimate_minutes: form.estimate_minutes.value ? Number(form.estimate_minutes.value) : null,
    ...(taskId ? {expected_updated_at: form.dataset.updatedAt} : {request_id: form.dataset.requestId}),
    group_id: form.group_id.value ? Number(form.group_id.value) : null,
    due_date: form.due_date.value || null,
    highlighted: form.highlighted.checked,
  };
  if (taskId && payload.name === form.dataset.originalName) delete payload.name;
  submit.disabled = true;
  document.getElementById("project-task-error").textContent = "";
  try {
    await projectRequest(
      taskId ? `/api/projects/${projectId}/tasks/${taskId}` : `/api/projects/${projectId}/tasks`,
      {
        method: taskId ? "PUT" : "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload),
      },
    );
    markProjectModalClean("project-task-modal");
    closeProjectTaskModal();
    setProjectStatus(taskId ? "任务已更新" : "任务已添加");
    await refreshProjectSurfaces();
  } catch (error) {
    document.getElementById("project-task-error").textContent = `${error.message}，当前输入已保留。`;
  } finally {
    submit.disabled = false;
  }
}

async function saveProjectGroupEditor(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("[type=submit]");
  const projectId = Number(form.project_id.value);
  const groupId = Number(form.group_id.value) || null;
  submit.disabled = true;
  document.getElementById("project-group-error").textContent = "";
  try {
    await projectRequest(
      groupId ? `/api/projects/${projectId}/groups/${groupId}` : `/api/projects/${projectId}/groups`,
      {
        method: groupId ? "PUT" : "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({name: form.name.value.trim()}),
      },
    );
    markProjectModalClean("project-group-modal");
    closeProjectGroupModal();
    await refreshProjectSurfaces();
  } catch (error) {
    document.getElementById("project-group-error").textContent = `${error.message}，当前输入已保留。`;
  } finally {
    submit.disabled = false;
  }
}

function confirmCompleteProject(projectId) {
  const project = projectById(projectId);
  if (!project) return;
  const impact = project.pending_count
    ? `仍有 ${project.pending_count} 项未完成任务；它们会保留原状态，但会从待办清单和日历订阅移除。`
    : "项目中的任务都已完成。";
  showProjectConfirm("完成项目", `${impact} 确认将“${project.name}”标记为已完成吗？`, "完成项目", async () => {
    try {
      await projectRequest(`/api/projects/${projectId}/complete`, {method: "POST"});
      setProjectStatus("项目已完成");
      await refreshProjectSurfaces();
    } catch (error) {
      setProjectStatus(error.message, true);
    }
  });
}

function confirmArchiveProject(projectId) {
  const project = projectById(projectId);
  if (!project) return;
  showProjectConfirm(
    "暂放项目",
    `暂放表示现在不推进，以后可以继续；完成表示目标已经达成。“${project.name}”的任务状态会保留，但项目会从总览、待办清单和日历订阅移除。`,
    "暂放项目",
    async () => {
      try {
        await projectRequest(`/api/projects/${projectId}/archive`, {method: "POST"});
        setProjectStatus("项目已暂放");
        await refreshProjectSurfaces();
      } catch (error) {
        setProjectStatus(error.message, true);
      }
    },
  );
}

async function reopenProject(projectId) {
  try {
    await projectRequest(`/api/projects/${projectId}/reopen`, {method: "POST"});
    selectedProjectId = projectId;
    setProjectStatus("项目已重新开启");
    await refreshProjectSurfaces();
  } catch (error) {
    setProjectStatus(error.message, true);
  }
}

async function toggleProjectTask(projectId, taskId, done, { silentUndo = false } = {}) {
  const key = `${projectId}:${taskId}`;
  if (inFlightProjectTasks.has(key)) return;
  inFlightProjectTasks.add(key);

  const project = projectById(projectId);
  const task = project?.tasks.find((t) => t.id === taskId);
  const heroCard = document.querySelector(`.project-current-step-card[data-step-task-id="${taskId}"]`);
  const taskCheckbox = document.querySelector(`.project-task-item[data-task-id="${taskId}"] input[type="checkbox"]`);
  const reducedMotion = Boolean(window.uiMotion?.prefersReducedMotion?.());
  const isHeroCompletion = Boolean(done && heroCard);

  if (taskCheckbox) {
    taskCheckbox.checked = Boolean(done);
    taskCheckbox.disabled = true;
  }
  if (isHeroCompletion) {
    if (!reducedMotion) heroCard.classList.add("ui-step-exit");
    const completeBtn = heroCard.querySelector(".project-next-action-btn-complete");
    if (completeBtn) completeBtn.disabled = true;
  }

  try {
    const requestPromise = projectRequest(`/api/projects/${projectId}/tasks/${taskId}`, {
      method: "PUT",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({done}),
    });
    if (isHeroCompletion && !reducedMotion) {
      await Promise.all([requestPromise, new Promise((resolve) => setTimeout(resolve, 160))]);
    } else {
      await requestPromise;
    }
    await refreshProjectSurfaces({ silentStatus: true });
    if (done && !silentUndo && task) {
      window.uiToast?.show(`已完成「${task.name}」`, {
        tone: "success",
        actionLabel: "撤销",
        onAction: () => toggleProjectTask(projectId, taskId, false, { silentUndo: true }),
      });
    } else if (!done && !silentUndo && task) {
      window.uiToast?.show(`已恢复「${task.name}」`, { tone: "info" });
    }
  } catch (error) {
    if (heroCard) {
      heroCard.classList.remove("ui-step-exit");
      const completeBtn = heroCard.querySelector(".project-next-action-btn-complete");
      if (completeBtn) completeBtn.disabled = false;
    }
    if (taskCheckbox) {
      taskCheckbox.checked = !done;
      taskCheckbox.disabled = false;
    }
    setProjectStatus("任务状态同步失败，界面已恢复", true);
    window.uiToast?.show("任务状态同步失败，界面已恢复", { tone: "danger" });
    await loadProjects(projectId, { silentStatus: true });
  } finally {
    inFlightProjectTasks.delete(key);
  }
}

function confirmDeleteProjectTask(projectId, taskId) {
  const project = projectById(projectId);
  const task = project?.tasks.find((item) => item.id === taskId);
  if (!task) return;
  showProjectConfirm(
    "删除任务",
    `确定要永久删除“${task.name}”吗？此操作不可撤销，删除后将彻底消失。`,
    "永久删除",
    async () => {
      try {
        await projectRequest(`/api/projects/${projectId}/tasks/${taskId}`, {method: "DELETE", body: JSON.stringify({expected_updated_at: task.updated_at})});
        setProjectStatus("任务已永久删除");
        await refreshProjectSurfaces();
        if (typeof refreshWorkspaceSurfaces === "function") await refreshWorkspaceSurfaces();
      } catch (error) {
        setProjectStatus(error.message, true);
      }
    },
  );
}

function confirmClearCompletedTasks(projectId, groupId) {
  const project = projectById(projectId);
  if (!project) return;
  const tasks = project.tasks.filter((t) => t.group_id === groupId && t.done);
  if (!tasks.length) return;
  const groupName = groupId === null ? "未分组" : (project.groups.find((g) => g.id === groupId)?.name || "当前分组");
  showProjectConfirm(
    "清空已完成任务",
    `确定要永久删除“${groupName}”中的全部 ${tasks.length} 项已完成任务吗？此操作不可撤销。`,
    "永久删除",
    async () => {
      try {
        for (const task of tasks) {
          await projectRequest(`/api/projects/${projectId}/tasks/${task.id}`, {method: "DELETE", body: JSON.stringify({expected_updated_at: task.updated_at})});
        }
        await refreshProjectSurfaces();
        if (typeof refreshWorkspaceSurfaces === "function") await refreshWorkspaceSurfaces();
        setProjectStatus(`已永久删除 ${tasks.length} 项已完成任务`);
      } catch (error) {
        setProjectStatus(error.message, true);
      }
    },
  );
}

function deleteProjectGroup(projectId, groupId) {
  const project = projectById(projectId);
  const group = project?.groups.find((item) => item.id === groupId);
  if (!project || !group) return;
  const taskCount = project.tasks.filter((task) => task.group_id === groupId).length;
  const remove = async () => {
    try {
      await projectRequest(`/api/projects/${projectId}/groups/${groupId}`, {method: "DELETE"});
      await refreshProjectSurfaces();
    } catch (error) {
      setProjectStatus(error.message, true);
    }
  };
  if (!taskCount) {
    remove();
    return;
  }
  showProjectConfirm(
    "删除非空分组",
    `“${group.name}”包含 ${taskCount} 项任务。删除分组后，任务会移动到“未分组”，名称、状态、日期和下一步标记均保持不变。`,
    "删除并移动任务",
    remove,
  );
}

function startProjectDrag(event, projectId) {
  projectDragId = projectId;
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", `project:${projectId}`);
}

function allowProjectDrop(event) {
  if (projectDragId !== null) event.preventDefault();
}

async function dropProjectBefore(event, targetId) {
  if (projectDragId === null || projectDragId === targetId) return;
  event.preventDefault();
  const active = projectRecords.filter((project) => project.status === "active").map((project) => project.id);
  const from = active.indexOf(projectDragId);
  const to = active.indexOf(targetId);
  if (from < 0 || to < 0) return;
  active.splice(from, 1);
  active.splice(to, 0, projectDragId);
  projectDragId = null;
  try {
    await projectRequest("/api/projects/reorder", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({project_ids: active}),
    });
    await loadProjects(selectedProjectId);
  } catch (error) {
    setProjectStatus("项目排序保存失败，已恢复原顺序", true);
    await loadProjects(selectedProjectId);
  }
}

function startProjectGroupDrag(event, groupId) {
  if (groupId === null) return;
  projectGroupDragId = groupId;
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", `group:${groupId}`);
}

async function dropProjectGroupBefore(event, targetGroupId) {
  if (projectGroupDragId === null || projectGroupDragId === targetGroupId) return;
  event.preventDefault();
  event.stopPropagation();
  const project = projectById(selectedProjectId);
  const ids = [...project.groups].sort((a, b) => a.sort_order - b.sort_order).map((group) => group.id);
  const from = ids.indexOf(projectGroupDragId);
  const to = ids.indexOf(targetGroupId);
  ids.splice(from, 1);
  ids.splice(to, 0, projectGroupDragId);
  projectGroupDragId = null;
  try {
    await projectRequest(`/api/projects/${project.id}/groups/reorder`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({group_ids: ids}),
    });
    await loadProjects(project.id);
  } catch (error) {
    setProjectStatus("分组排序保存失败，已恢复原顺序", true);
    await loadProjects(project.id);
  }
}

function startProjectTaskDrag(event, taskId) {
  projectTaskDragId = taskId;
  event.stopPropagation();
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", `task:${taskId}`);
}

function allowProjectTaskDrop(event) {
  if (projectTaskDragId !== null || projectGroupDragId !== null) event.preventDefault();
}

function projectTaskPlacements(project, draggedId, targetId, targetGroupId) {
  const groups = [...project.groups].sort((a, b) => a.sort_order - b.sort_order).map((group) => group.id);
  groups.push(null);
  const buckets = new Map(groups.map((groupId) => [
    groupId,
    project.tasks
      .filter((task) => task.group_id === groupId && task.id !== draggedId)
      .sort((a, b) => a.sort_order - b.sort_order),
  ]));
  const dragged = project.tasks.find((task) => task.id === draggedId);
  if (!dragged) return null;
  const target = buckets.get(targetGroupId);
  if (!target) return null;
  const index = targetId === null ? target.length : Math.max(0, target.findIndex((task) => task.id === targetId));
  target.splice(index < 0 ? target.length : index, 0, dragged);
  return groups.flatMap((groupId) => buckets.get(groupId).map((task) => ({id: task.id, group_id: groupId})));
}

async function persistProjectTaskDrop(targetId, targetGroupId) {
  const project = projectById(selectedProjectId);
  if (!project || projectTaskDragId === null) return;
  const placements = projectTaskPlacements(project, projectTaskDragId, targetId, targetGroupId);
  projectTaskDragId = null;
  if (!placements) return;
  try {
    await projectRequest(`/api/projects/${project.id}/tasks/reorder`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({tasks: placements}),
    });
    await loadProjects(project.id);
  } catch (error) {
    setProjectStatus("任务排序保存失败，已恢复原顺序", true);
    await loadProjects(project.id);
  }
}

function dropProjectTaskBefore(event, targetId, targetGroupId) {
  if (projectTaskDragId === null || projectTaskDragId === targetId) return;
  event.preventDefault();
  event.stopPropagation();
  persistProjectTaskDrop(targetId, targetGroupId);
}

function dropProjectTaskAtEnd(event, targetGroupId) {
  if (projectGroupDragId !== null && targetGroupId !== null) {
    dropProjectGroupBefore(event, targetGroupId);
    return;
  }
  if (projectTaskDragId === null) return;
  event.preventDefault();
  persistProjectTaskDrop(null, targetGroupId);
}

function renderProjectOverviewState(title, copy, actionLabel = "", action = "") {
  const container = document.getElementById("project-overview-content");
  if (!container) return;
  container.innerHTML = `
    <div class="ui-empty rail-empty-state">
      <span class="ui-empty__art" aria-hidden="true">
        <svg class="ui-empty-svg" width="72" height="64" viewBox="0 0 72 64" fill="none" xmlns="http://www.w3.org/2000/svg">
          <circle cx="36" cy="32" r="27" fill="var(--color-empty-halo)" stroke="var(--color-empty-halo-ring)" stroke-width="1"/>
          <path d="M22 18V15.5C22 14.3954 22.8954 13.5 24 13.5H30.5C31.6046 13.5 32.5 14.3954 32.5 15.5V18" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4"/>
          <rect x="18" y="18" width="36" height="30" rx="6" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4" stroke-dasharray="3.5 3"/>
          <path d="M26 33H46" stroke="var(--color-empty-stroke-soft)" stroke-width="1.5" stroke-linecap="round"/>
          <circle cx="26" cy="33" r="3.2" fill="var(--color-empty-accent)" stroke="var(--color-empty-accent)" stroke-width="1.4"/>
          <circle cx="36" cy="33" r="3.2" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.5"/>
          <circle cx="46" cy="33" r="3.2" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent-soft)" stroke-width="1.5"/>
          <path d="M52.5 13.5L53.2 15.8L55.5 16.5L53.2 17.2L52.5 19.5L51.8 17.2L49.5 16.5L51.8 15.8L52.5 13.5Z" fill="var(--color-empty-accent-soft)"/>
        </svg>
      </span>
      <div><strong>${pEscape(title)}</strong><p>${pEscape(copy)}</p></div>
      ${actionLabel ? `<button type="button" class="ui-button ui-button--primary project-empty-create" onclick="${action}">${pEscape(actionLabel)}</button>` : ""}
    </div>`;
}

function renderProjectOverview(data) {
  const container = document.getElementById("project-overview-content");
  if (!container) return;
  const activeCount = Number(data.active_project_count || 0);
  document.querySelectorAll("#active-project-count").forEach((el) => { el.textContent = activeCount; });
  const railSub = document.getElementById("long-term-projects-sub");
  if (railSub) railSub.textContent = activeCount ? `${activeCount} 个进行中` : "暂无项目";

  if (!activeCount) {
    renderProjectOverviewState("暂无长期项目", "创建一个长期项目，开始组织接下来的行动。", "新建项目", "openProjectsView().then(() => openProjectModal())");
    return;
  }

  container.innerHTML = `
    <div class="proj proj-overview-all">
      <div class="proj-overview-all-list">
        ${(data.active_projects || []).map((p) => {
          const total = (p.completed_count || 0) + (p.pending_count || 0);
          const ratio = total > 0 ? Math.min(1, Math.max(0, (p.completed_count || 0) / total)) : 0;
          const titleId = `project-overview-name-${p.id}`;
          const step = p.recent_task;
          const stepId = `project-overview-step-${p.id}`;
          return `
            <button type="button" class="proj-overview-all-card proj-summary-row"
                    aria-labelledby="${titleId}" ${step ? `aria-describedby="${stepId}"` : ""}
                    onclick="openProjectsView(${p.id})">
              <span class="proj-overview-all-header">
                <strong class="proj-overview-all-title" id="${titleId}">${pEscape(p.name)}</strong>
                ${total ? `<span class="proj-overview-all-progress">${p.completed_count || 0}/${total}</span>` : ""}
              </span>
              ${step ? `<span class="proj-overview-step" id="${stepId}">${pEscape(step.name)}</span>` : ""}
              ${total ? `<span class="ui-progress-track ui-progress-track--compact proj-overview-track" aria-hidden="true"><span class="ui-progress-fill" style="transform: scaleX(${ratio})"></span></span>` : ""}
            </button>`;
        }).join("")}
      </div>
      <div class="proj-links">
        <button type="button" onclick="openProjectsView()" class="ui-button ui-button--text">查看所有项目 →</button>
      </div>
    </div>`;
}

async function loadProjectOverview() {
  const container = document.getElementById("project-overview-content");
  if (container) container.setAttribute("aria-busy", "true");
  try {
    const data = await projectRequest("/api/projects/overview");
    renderProjectOverview(data);
  } catch (error) {
    renderProjectOverviewState("长期项目加载失败", "请稍后重试。");
  } finally {
    if (container) container.setAttribute("aria-busy", "false");
  }
}

let projectTodosRequest = 0;
async function fetchProjectTodos() {
  const requestId = ++projectTodosRequest;
  try {
    const data = await projectRequest("/api/projects/todos");
    if (requestId !== projectTodosRequest) return;
    const items = data.items || [];
    // Schedule refreshes also fetch project actions. Keep an open row/menu intact
    // when the underlying project entries have not changed.
    if (JSON.stringify(items) === JSON.stringify(projectItems)) return;
    projectItems = items;
  } catch (error) {
    if (requestId !== projectTodosRequest) return;
    projectItems = [];
    console.error("Failed to fetch project todos:", error);
  }
  renderUnifiedList();
}

async function toggleProjectTodoFlag(projectId, taskId, kind, current) {
  const url = kind === "project_due"
    ? `/api/projects/${projectId}`
    : `/api/projects/${projectId}/tasks/${taskId}`;
  const payload = kind === "project_due"
    ? {due_highlighted: !current}
    : {highlighted: !current};
  try {
    await projectRequest(url, {
      method: "PUT",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    await refreshProjectSurfaces();
  } catch (error) {
    setProjectStatus("标红状态同步失败", true);
  }
}

async function completeProjectTodo(projectId, taskId, kind, done = true) {
  if (kind === "project_due") {
    if (!projectById(projectId)) await loadProjects(projectId);
    confirmCompleteProject(projectId);
    return;
  }
  try {
    await projectRequest(`/api/projects/${projectId}/tasks/${taskId}`, {
      method: "PUT",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({done}),
    });
    await refreshProjectSurfaces();
  } catch (error) {
    setProjectStatus("任务完成状态同步失败", true);
  }
}

async function deleteProjectTodo(projectId, taskId, kind) {
  if (kind === "project_due") {
    if (!projectById(projectId)) await loadProjects(projectId);
    const project = projectById(projectId);
    const name = project?.name || "该项目";
    showProjectConfirm(
      "清除截止日期",
      `确定要清除“${name}”的项目截止日期吗？清除后此项将不再显示在待办列表中。`,
      "清除截止日期",
      async () => {
        try {
          await projectRequest(`/api/projects/${projectId}`, {
            method: "PUT",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({due_date: null}),
          });
          await refreshProjectSurfaces();
        } catch (error) {
          setProjectStatus("清除项目截止日期失败", true);
        }
      }
    );
    return;
  }
  if (!projectById(projectId)) await loadProjects(projectId);
  confirmDeleteProjectTask(projectId, taskId);
}

function startProjectTodoDueEdit(button) {
  const projectId = Number(button.dataset.projectId);
  const taskId = Number(button.dataset.taskId) || null;
  const kind = button.dataset.projectKind;
  const field = 'due_date';
  const input = document.createElement("input");
  input.type = "date";
  input.className = "inline-edit-date-input";
  input.value = button.dataset.dateValue ?? button.textContent.trim();
  const original = input.value;
  let saved = false;
  const finish = async (commit) => {
    if (saved) return;
    saved = true;
    input.replaceWith(button);
    renderUnifiedList();
    if (!commit || input.value === original) return;
    const url = kind === "project_due"
      ? `/api/projects/${projectId}`
      : `/api/projects/${projectId}/tasks/${taskId}`;
    try {
      await projectRequest(url, {
        method: "PUT",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({[field]: input.value || null}),
      });
      await refreshProjectSurfaces();
    } catch (error) {
      setProjectStatus("日期同步失败，已恢复原日期", true);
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

document.getElementById("project-editor-form")?.addEventListener("submit", saveProjectEditor);
document.getElementById("project-task-form")?.addEventListener("submit", saveProjectTaskEditor);
document.getElementById("project-group-form")?.addEventListener("submit", saveProjectGroupEditor);
document.getElementById("project-confirm-submit")?.addEventListener("click", () => closeProjectConfirmModal(true));

document.querySelectorAll(".project-modal-form").forEach((form) => {
  form.addEventListener("input", () => {
    const modal = form.closest(".project-modal-backdrop");
    if (modal) modal.dataset.dirty = "true";
  });
});

document.querySelectorAll(".project-modal-backdrop").forEach((modal) => {
  if (window.uiDialog && typeof window.uiDialog.bindDialog === "function") {
    window.uiDialog.bindDialog(modal, {
      isDirty: () => modal.dataset.dirty === "true",
      onClose: () => {
        if (modal.id === "project-confirm-modal") {
          projectConfirmAction = null;
        }
        if (activeProjectModal === modal) activeProjectModal = null;
      },
    });
  } else {
    modal.addEventListener("keydown", (event) => {
      if (event.key !== "Tab") return;
      const focusable = [...modal.querySelectorAll("button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled])")]
        .filter((element) => element.offsetParent !== null);
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    });
  }
});

if (!(window.uiDialog && typeof window.uiDialog.bindDialog === "function")) {
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !activeProjectModal) return;
    const modal = activeProjectModal;
    if (modal.dataset.dirty === "true") {
      const error = modal.querySelector(".project-modal-error");
      if (error) error.textContent = "有未保存的输入，请使用“取消”明确关闭。";
      return;
    }
    closeTrackedModal(modal.id);
  });
}

document.addEventListener("click", (event) => {
  document.querySelectorAll(".project-more-menu[open]").forEach((menu) => {
    if (!menu.contains(event.target)) menu.open = false;
  });
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  document.querySelectorAll(".project-more-menu[open]").forEach((menu) => {
    menu.open = false;
    menu.querySelector("summary")?.focus();
  });
});

if (!(window.location.protocol === 'file:' || window.location.hostname === '') || window.__OPEN_DESIGN_PREVIEW__) {
  loadProjectOverview();
  fetchProjectTodos();
}


async function deleteProjectPermanently(projectId) {
  const p = projectById(projectId);
  if (!p) return;
  showProjectConfirm('删除项目', `确定要永久删除“${p.name}”吗？此操作不可撤销，该项目及其所有任务将彻底消失。`, '永久删除', async () => {
    try {
      await projectRequest(`/api/projects/${projectId}`, {method:'DELETE', body:JSON.stringify({expected_updated_at:p.updated_at})});
      selectedProjectId = null;
      setProjectStatus("项目已永久删除");
      await refreshProjectSurfaces();
    } catch (error) { setProjectStatus(error.message, true); }
  });
}
async function renderProjectTrash() {
  const detail = document.getElementById('project-detail');
  if (detail) detail.innerHTML = '<p class="muted">项目与任务删除后为永久删除，不设回收站。</p>';
}
