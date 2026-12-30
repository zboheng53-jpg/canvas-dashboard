/* Shared action details and date-range views. The dashboard shell stays in place. */
let workspaceDetail = null;
let workspaceDetailOpener = null;
let workspacePeriodOpener = null;
let workspaceWeekDay = null;
let workspaceWeekRequest = 0;
let lastScheduleWeekOffset = null;
let workspaceTodayData = null;
let workspaceTodayRequest = 0;

const wEscape = (value) => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
const wNode = (tag, css, text) => {
  const node = document.createElement(tag);
  if (css) node.className = css;
  if (text !== undefined) node.textContent = text;
  return node;
};
function showWorkspaceToast(message, options = {}) {
  if (window.uiToast?.show) {
    return window.uiToast.show(message, options);
  }
  return { dismiss() {} };
}
async function confirmWorkspaceAction({ title, message, confirmLabel = '确认', cancelLabel = '取消', tone = 'danger' }) {
  if (typeof window.uiConfirm === 'function') {
    return await window.uiConfirm({ title, message, confirmLabel, cancelLabel, tone });
  }
  return false;
}
async function workspaceRequest(url, options = {}) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok || !data.ok) throw new Error(data.error || '加载失败，请重试');
  return data;
}
function workspaceWrite(url, data, method = 'PUT') {
  return workspaceRequest(url, {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
}
function workspaceTodayISO() {
  if (typeof window.getShanghaiTodayISO === 'function') {
    return window.getShanghaiTodayISO();
  }
  if (window.customToday) return window.customToday;
  return new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'}).format(new Date());
}
function workspaceDateLabel(day) {
  const today = workspaceTodayISO();
  const delta = Math.round((Date.parse(day) - Date.parse(today)) / 86400000);
  const prefix = delta === 0 ? '今天' : delta === 1 ? '明天' : new Date(`${day}T12:00:00+08:00`).toLocaleDateString('zh-CN', {weekday: 'long', timeZone: 'Asia/Shanghai'});
  return `${prefix} · ${Number(day.slice(5, 7))}月${Number(day.slice(8))}日`;
}

function workspaceTomorrowISO() {
  const start = workspaceTodayISO();
  const next = new Date(`${start}T12:00:00+08:00`);
  next.setUTCDate(next.getUTCDate() + 1);
  return new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'}).format(next);
}

async function refreshWorkspaceSurfaces() {
  await Promise.all([
    typeof loadProjectOverview === 'function' ? loadProjectOverview() : Promise.resolve(),
    typeof fetchProjectTodos === 'function' ? fetchProjectTodos() : Promise.resolve(),
    typeof fetchCustomTags === 'function' ? fetchCustomTags() : Promise.resolve(),
    typeof fetchCustomTodos === 'function' ? fetchCustomTodos() : Promise.resolve(),
    typeof loadTodaySchedule === 'function' ? loadTodaySchedule() : Promise.resolve(),
  ]);
  if (document.getElementById('track-drawer-dialog')?.open && typeof loadProjects === 'function') {
    await loadProjects(selectedProjectId, { silentStatus: true });
  }
  if (!document.getElementById('dashboard-view-schedule')?.classList.contains('hidden') && typeof loadScheduleManager === 'function') {
    await loadScheduleManager();
  }
}
window.refreshWorkspaceSurfaces = refreshWorkspaceSurfaces;
window.refreshAllSurfaces = refreshWorkspaceSurfaces;

function isActionEditorDirty() {
  const form = document.getElementById('action-edit-form');
  const initial = workspaceDetail?.editorInitial;
  if (!form || !initial) return false;
  return (
    form.elements.title.value !== initial.title ||
    form.elements.details.value !== initial.details ||
    Boolean(form.elements.highlighted?.checked) !== initial.highlighted ||
    form.elements.due_date.value !== initial.due_date ||
    form.elements.estimate_minutes.value !== initial.estimate_minutes ||
    (form.elements.tag_id ? form.elements.tag_id.value !== initial.tag_id : false) ||
    (form.elements.track_id ? form.elements.track_id.value !== initial.track_id : false) ||
    (form.elements.tracking_state ? form.elements.tracking_state.value !== initial.tracking_state : false) ||
    (form.elements.snooze_until ? form.elements.snooze_until.value !== initial.snooze_until : false)
  );
}

async function cancelActionEditor() {
  if (!document.getElementById('action-edit-form')) return;
  if (isActionEditorDirty()) {
    const discard = await confirmWorkspaceAction({
      title: '放弃未保存的修改？',
      message: '当前事项编辑内容尚未保存，确定放弃修改并返回详情吗？',
      confirmLabel: '放弃修改',
      cancelLabel: '继续编辑',
      tone: 'warning',
    });
    if (!discard) return;
  }
  renderActionDetail();
}

async function openActionDetail(ref) {
  const dialog = document.getElementById('action-detail-dialog');
  if (!dialog) return;
  const body = document.getElementById('action-detail-body');
  const wasOpen = dialog.open;
  if (!wasOpen) {
    workspaceDetailOpener = document.activeElement;
    body.innerHTML = '<p class="muted" role="status">正在加载事项…</p>';
    document.getElementById('action-detail-title').textContent = '事项详情';
    if (window.uiDialog?.open) {
      window.uiDialog.open(dialog);
    } else {
      dialog.showModal();
    }
  } else {
    body.setAttribute('aria-busy', 'true');
  }
  const requestToken = {};
  workspaceDetail = { ...(workspaceDetail || {}), requestToken };
  try {
    const [data] = await Promise.all([
      workspaceRequest(`/api/actions/${encodeURIComponent(ref)}`),
      (typeof projectRecords !== 'undefined' && projectRecords.length === 0 && typeof loadProjects === 'function')
        ? loadProjects(null, { silentStatus: true }).catch(() => {})
        : Promise.resolve(),
      (typeof window.getCustomTags === 'function' && window.getCustomTags().length === 0 && typeof fetchCustomTags === 'function')
        ? fetchCustomTags().catch(() => {})
        : Promise.resolve(),
    ]);
    if (workspaceDetail?.requestToken !== requestToken || !dialog.open) return;
    workspaceDetail = data;
    body.removeAttribute('aria-busy');
    renderActionDetail();
  } catch (error) {
    if (workspaceDetail?.requestToken !== requestToken) return;
    body.removeAttribute('aria-busy');
    if (wasOpen && workspaceDetail?.action) {
      showWorkspaceToast(error.message || '刷新事项失败', { tone: 'danger' });
    } else {
      body.textContent = error.message;
    }
  }
}

async function closeActionDetail({ force = false } = {}) {
  const dialog = document.getElementById('action-detail-dialog');
  if (!dialog) return;
  if (!force && isActionEditorDirty()) {
    const discard = await confirmWorkspaceAction({
      title: '放弃未保存的修改？',
      message: '当前事项编辑内容尚未保存，确定放弃修改并关闭窗口吗？',
      confirmLabel: '放弃修改',
      cancelLabel: '继续编辑',
      tone: 'warning',
    });
    if (!discard) return;
  }
  if (window.uiDialog?.close) {
    window.uiDialog.close(dialog, { force: true });
  } else if (dialog.open) {
    dialog.close();
  }
  workspaceDetail = null;
  if (!window.uiDialog?.close && workspaceDetailOpener?.isConnected) {
    workspaceDetailOpener.focus();
  }
}

function buildActionTagSelectHtml(a) {
  const currentTagId = a.tag_id != null ? String(a.tag_id) : '';
  return `<div class="ui-field ui-label action-tag-picker" data-action-tag-picker>
    <span>所属标签</span>
    <input type="hidden" name="tag_id" value="${wEscape(currentTagId)}">
    <div class="action-tag-picker-chips" role="group" aria-label="选择所属标签"></div>
    <div class="action-tag-inline-create hidden"></div>
  </div>`;
}

function bindActionTagPicker(form) {
  const host = form?.querySelector('[data-action-tag-picker]');
  const hiddenInput = form?.elements?.tag_id;
  if (!host || !hiddenInput) return;
  const chipsEl = host.querySelector('.action-tag-picker-chips');
  const createEl = host.querySelector('.action-tag-inline-create');
  let createOpen = false;
  let draftColor = typeof window.pickNextAutoTagColor === 'function' ? window.pickNextAutoTagColor() : 'indigo';
  let draftName = '';

  const renderCreateBox = () => {
    if (!createEl) return;
    createEl.classList.toggle('hidden', !createOpen);
    if (!createOpen) {
      createEl.replaceChildren();
      return;
    }
    createEl.replaceChildren();
    const row = document.createElement('div');
    row.className = 'todo-tag-create-input-row';
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'ui-control todo-tag-popover-input';
    input.maxLength = 24;
    input.placeholder = '输入新标签名，如 英语、健身…';
    input.setAttribute('aria-label', '新标签名称');
    input.value = draftName;

    const addBtn = document.createElement('button');
    addBtn.type = 'button';
    addBtn.className = 'ui-button ui-button--primary todo-tag-create-submit';
    addBtn.textContent = '创建';
    addBtn.disabled = !draftName.trim();

    const err = document.createElement('p');
    err.className = 'todo-tag-popover-error';
    err.setAttribute('role', 'alert');

    const submit = async () => {
      const name = input.value.trim();
      if (!name) return;
      addBtn.disabled = true;
      err.textContent = '';
      try {
        const resp = await fetch('/api/tags', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, color: draftColor }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok === false) throw new Error(data.error || '创建标签失败');
        if (typeof fetchCustomTags === 'function') await fetchCustomTags();
        if (data.tag?.id != null) hiddenInput.value = String(data.tag.id);
        draftName = '';
        draftColor = typeof window.pickNextAutoTagColor === 'function' ? window.pickNextAutoTagColor() : 'indigo';
        createOpen = false;
        renderChips();
        renderCreateBox();
      } catch (e) {
        err.textContent = e.message || '创建标签失败';
        addBtn.disabled = false;
      }
    };

    input.addEventListener('input', () => {
      draftName = input.value;
      err.textContent = '';
      addBtn.disabled = !draftName.trim();
    });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) {
        e.preventDefault();
        submit();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        createOpen = false;
        renderChips();
        renderCreateBox();
      }
    });
    addBtn.addEventListener('click', submit);
    row.append(input, addBtn);

    const swatchMount = document.createElement('div');
    const renderSwatches = () => {
      if (typeof window.createTagColorSwatchRow === 'function') {
        swatchMount.replaceChildren(window.createTagColorSwatchRow(draftColor, (colorKey) => {
          draftColor = colorKey;
          renderSwatches();
        }));
      }
    };
    renderSwatches();
    createEl.append(row, swatchMount, err);
    input.focus({ preventScroll: true });
  };

  const renderChips = () => {
    if (!chipsEl) return;
    const tags = typeof window.getCustomTags === 'function' ? window.getCustomTags() : [];
    const selectedId = hiddenInput.value || '';
    chipsEl.replaceChildren();

    const noneBtn = document.createElement('button');
    noneBtn.type = 'button';
    noneBtn.className = `ui-button action-tag-chip${selectedId === '' ? ' is-active' : ''}`;
    noneBtn.dataset.actionTagValue = '';
    noneBtn.setAttribute('aria-pressed', String(selectedId === ''));
    noneBtn.textContent = '无标签';
    noneBtn.addEventListener('click', () => {
      hiddenInput.value = '';
      renderChips();
    });
    chipsEl.append(noneBtn);

    tags.forEach((tag) => {
      const isActive = String(tag.id) === selectedId;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `ui-button action-tag-chip${isActive ? ' is-active' : ''}`;
      btn.dataset.actionTagValue = String(tag.id);
      btn.dataset.tagColor = tag.color || 'indigo';
      btn.setAttribute('aria-pressed', String(isActive));
      const dot = document.createElement('span');
      dot.className = 'todo-tag-dot';
      dot.dataset.tagColor = tag.color || 'indigo';
      const label = document.createElement('span');
      label.textContent = tag.name;
      btn.append(dot, label);
      btn.addEventListener('click', () => {
        hiddenInput.value = isActive ? '' : String(tag.id);
        renderChips();
      });
      chipsEl.append(btn);
    });

    const addChip = document.createElement('button');
    addChip.type = 'button';
    addChip.className = 'ui-button action-tag-chip action-tag-chip--add';
    addChip.setAttribute('aria-expanded', String(createOpen));
    addChip.textContent = '＋ 新建';
    addChip.addEventListener('click', () => {
      createOpen = !createOpen;
      if (createOpen && typeof window.pickNextAutoTagColor === 'function') {
        draftColor = window.pickNextAutoTagColor();
      }
      renderChips();
      renderCreateBox();
    });
    chipsEl.append(addChip);
  };

  renderChips();
  renderCreateBox();
}

function buildActionTrackSelectHtml(a) {
  const tracks = typeof window.getTrackOptions === 'function' ? window.getTrackOptions() : [];
  const currentTrackId = (a.track_id ?? a.project_id) != null ? String(a.track_id ?? a.project_id) : '';
  const hasCurrent = currentTrackId && tracks.some((t) => String(t.id) === currentTrackId);
  return `<label class="ui-field ui-label">所属主线
    <select class="ui-control" name="track_id">
      <option value="">不归属主线</option>
      ${!hasCurrent && currentTrackId ? `<option value="${wEscape(currentTrackId)}" selected>${wEscape(a.track_name || a.project_name || `主线 #${currentTrackId}`)}</option>` : ''}
      ${tracks.map((t) => `<option value="${t.id}" ${String(t.id) === currentTrackId ? 'selected' : ''}>${wEscape(t.name)}</option>`).join('')}
    </select>
  </label>`;
}

function buildActionTrackingControlsHtml(a) {
  const state = a.tracking_state || 'active';
  const snoozeDate = a.snooze_until || workspaceTomorrowISO();
  return `<div class="action-tracking-fields">
    <label class="ui-field ui-label">跟踪状态
      <select class="ui-control" name="tracking_state">
        <option value="active" ${state === 'active' ? 'selected' : ''}>推进中</option>
        <option value="snoozed" ${state === 'snoozed' ? 'selected' : ''}>暂缓至某天</option>
        <option value="someday" ${state === 'someday' ? 'selected' : ''}>搁置（以后再说）</option>
      </select>
    </label>
    <label class="ui-field ui-label action-snooze-date-field${state === 'snoozed' ? '' : ' hidden'}">唤醒日期
      <input class="ui-control" type="date" name="snooze_until" value="${wEscape(snoozeDate)}">
    </label>
  </div>`;
}

function bindActionTrackingSelect(form) {
  const stateSelect = form?.elements?.tracking_state;
  const dateField = form?.querySelector('.action-snooze-date-field');
  const dateInput = form?.elements?.snooze_until;
  if (!stateSelect || !dateField) return;
  const sync = () => {
    const isSnoozed = stateSelect.value === 'snoozed';
    dateField.classList.toggle('hidden', !isSnoozed);
    if (isSnoozed && dateInput && !dateInput.value) {
      dateInput.value = workspaceTomorrowISO();
    }
  };
  stateSelect.addEventListener('change', sync);
  sync();
}

function reloadActionSourceCollection(source) {
  const map = {
    canvas: typeof fetchCanvasTodos === 'function' ? fetchCanvasTodos : null,
    haoke: typeof fetchHaokeTodos === 'function' ? fetchHaokeTodos : null,
    zhixuemeng: typeof fetchZhixuemengTodos === 'function' ? fetchZhixuemengTodos : null,
    zhihuishu: typeof fetchZhihuishuTodos === 'function' ? fetchZhihuishuTodos : null,
    ketangpai: typeof fetchKetangpaiTodos === 'function' ? fetchKetangpaiTodos : null,
    tongjioj: typeof fetchTongjiojTodos === 'function' ? fetchTongjiojTodos : null,
  };
  return map[source] ? map[source]() : Promise.resolve();
}

function renderActionDetail() {
  const {action: a} = workspaceDetail;
  document.getElementById('action-detail-title').textContent = a.title;
  const body = document.getElementById('action-detail-body');
  const trackingLabel = a.tracking_state === 'snoozed' && a.snooze_until
    ? `暂缓至 ${a.snooze_until}`
    : (a.tracking_state === 'someday' ? '搁置中' : '');
  const meta = [
    a.tag_name,
    a.track_name || a.project_name || a.course,
    a.done ? '已完成' : '',
    trackingLabel,
    a.highlighted ? '已加星标' : '',
    a.due_date ? `截止 ${a.due_date}${a.deadline_time ? ' ' + a.deadline_time : ''}` : '',
    a.estimate_minutes ? `${a.estimate_minutes} 分钟` : '',
  ].filter(Boolean);
  const canEditTag = ['custom', 'recurring', 'project'].includes(a.source);
  const canEditTrack = (a.source === 'custom' || a.source === 'project') && a.source !== 'recurring';
  const canTrackState = a.source !== 'project_due' && a.source !== 'custom_subtask';
  body.innerHTML = `<p class="action-detail-meta">${meta.map(wEscape).join(' · ')}</p>
    <div class="action-detail-text">${wEscape(a.details || '暂无详细说明')}</div>
    ${a.original_name ? `<details class="action-original"><summary><svg class="project-disclosure-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"></polyline></svg><span>原始标题</span></summary><p>${wEscape(a.original_name)}</p></details>` : ''}
    ${a.note ? `<p class="action-detail-text">备注：${wEscape(a.note)}</p>` : ''}
    ${canTrackState ? `
      <form id="action-meta-form" class="action-meta-controls">
        <div class="action-meta-grid">
          ${canEditTag ? buildActionTagSelectHtml(a) : ''}
          ${canEditTrack ? buildActionTrackSelectHtml(a) : ''}
        </div>
        ${buildActionTrackingControlsHtml(a)}
        <div class="action-meta-actions">
          <button type="submit" class="ui-button ui-button--secondary ui-button--sm">保存归类与状态</button>
        </div>
      </form>` : ''}
    <div class="action-detail-buttons" id="action-primary-buttons"></div>
    ${a.source === 'project' && a.editable ? `<div id="project-action-subtasks">${renderSubtaskPanel('project', a.ref, a.subtasks)}</div>` : ''}
    <p id="action-detail-error" class="ui-error" role="alert"></p>`;
  body.querySelectorAll('details.action-original').forEach((d) => window.uiMotion?.enhanceDisclosure?.(d));
  const metaForm = document.getElementById('action-meta-form');
  if (metaForm) {
    bindActionTagPicker(metaForm);
    bindActionTrackingSelect(metaForm);
    metaForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const submit = metaForm.querySelector('[type="submit"]');
      const payload = {
        tracking_state: metaForm.elements.tracking_state.value,
        snooze_until: metaForm.elements.tracking_state.value === 'snoozed'
          ? (metaForm.elements.snooze_until?.value || workspaceTomorrowISO())
          : null,
      };
      if (metaForm.elements.tag_id) {
        payload.tag_id = metaForm.elements.tag_id.value ? Number(metaForm.elements.tag_id.value) : null;
      }
      if (metaForm.elements.track_id) {
        payload.track_id = metaForm.elements.track_id.value ? Number(metaForm.elements.track_id.value) : null;
      }
      if (a.editable && a.updated_at) {
        payload.expected_updated_at = a.updated_at;
      }
      if (submit) submit.disabled = true;
      try {
        await workspaceWrite(`/api/actions/${encodeURIComponent(a.ref)}`, payload);
        await reloadActionSourceCollection(a.source);
        await refreshWorkspaceSurfaces();
        if (workspaceDetail && workspaceDetail.action?.ref === a.ref) {
          await openActionDetail(a.ref);
        }
        showWorkspaceToast('已保存归类与跟踪状态', { tone: 'success' });
      } catch (error) {
        const errEl = document.getElementById('action-detail-error');
        if (errEl) errEl.textContent = error.message;
      } finally {
        if (submit) submit.disabled = false;
      }
    });
  }
  const buttons = document.getElementById('action-primary-buttons');
  const dangerGroup = wNode('div', 'action-detail-danger-group');
  const button = (label, fn, primary = false, danger = false) => {
    const b = wNode('button', `ui-button ui-button--${danger ? 'danger is-danger' : primary ? 'primary' : 'secondary'}`, label);
    b.type = 'button';
    b.addEventListener('click', fn);
    if (danger) dangerGroup.append(b);
    else buttons.append(b);
    return b;
  };
  if (a.editable) button('编辑事项', renderActionEditor);
  const canCompleteOrReopen = a.source !== 'project_due' && a.source !== 'custom_subtask';
  if (!a.done && a.active !== false && canCompleteOrReopen) {
    button(a.source === 'recurring' ? '完成本次待办' : '完成事项', () => saveActionCompletion(true), true);
  } else if (a.done && canCompleteOrReopen && (a.editable || ['canvas', 'haoke', 'zhixuemeng', 'zhihuishu', 'ketangpai', 'tongjioj', 'project', 'custom', 'recurring'].includes(a.source))) {
    button(a.source === 'recurring' ? '撤销本次完成' : '重新开启事项', () => saveActionCompletion(false));
  }
  if (a.track_id || a.project_id) {
    button('所属主线', () => { closeActionDetail({ force: true }); openTrackDrawer(a.track_id || a.project_id); });
  }
  if (a.editable && a.source === 'project' && (a.track_id || a.project_id) && (a.task_id || a.id)) {
    button('删除事项', () => {
      closeActionDetail({ force: true });
      if (typeof deleteTrackStep === 'function') {
        deleteTrackStep(a.track_id || a.project_id, a.alt_ref ? a.id : (a.task_id || a.id), a.title, a.alt_ref || a.ref);
      }
    }, false, true);
  }
  if (a.source === 'recurring') {
    if (!a.done && !a.skipped) {
      button('跳过本次', async () => {
        try {
          await workspaceWrite(`/api/recurring-todos/${a.series_id}/occurrences/${a.original_due_date}/skip`, {skipped: true});
          await refreshWorkspaceSurfaces();
          closeActionDetail({ force: true });
          showWorkspaceToast(`已跳过本次「${a.title}」`, {
            tone: 'neutral',
            actionLabel: '撤销',
            onAction: async () => {
              await workspaceWrite(`/api/recurring-todos/${a.series_id}/occurrences/${a.original_due_date}/skip`, {skipped: false});
              await refreshWorkspaceSurfaces();
            },
          });
        } catch (error) { document.getElementById('action-detail-error').textContent = error.message; }
      });
    }
    button('删除系列', async () => {
      const confirmed = await confirmWorkspaceAction({
        title: '删除重复待办系列',
        message: `确定永久删除重复待办「${a.title}」整个系列吗？此操作不可撤销。`,
        confirmLabel: '永久删除',
        tone: 'danger',
      });
      if (!confirmed) return;
      try {
        await workspaceRequest(`/api/recurring-todos/${a.series_id}`, {method: 'DELETE'});
        await refreshWorkspaceSurfaces();
        closeActionDetail({ force: true });
        showWorkspaceToast(`已删除重复待办「${a.title}」`, { tone: 'info' });
      } catch (error) { document.getElementById('action-detail-error').textContent = error.message; }
    }, false, true);
  }
  if (a.parent_ref) button('查看所属待办', () => openActionDetail(a.parent_ref));
  if (a.url) {
    const url = sanitizeExternalUrl(a.url);
    if (url) { const link = wNode('a', 'ui-button ui-button--secondary', '打开原始任务'); link.href = url; link.target = '_blank'; link.rel = 'noopener noreferrer'; buttons.append(link); }
  }
  if (dangerGroup.children.length > 0) {
    buttons.append(dangerGroup);
  }
}

function renderActionEditor() {
  const a = workspaceDetail.action;
  const canEditTag = ['custom', 'recurring', 'project'].includes(a.source);
  const canEditTrack = (a.source === 'custom' || a.source === 'project') && a.source !== 'recurring';
  workspaceDetail.editorInitial = {
    title: String(a.title || ''),
    details: String(a.details || ''),
    highlighted: Boolean(a.highlighted),
    due_date: String(a.due_date || ''),
    estimate_minutes: a.estimate_minutes ? String(a.estimate_minutes) : '',
    tag_id: a.tag_id != null ? String(a.tag_id) : '',
    track_id: (a.track_id ?? a.project_id) != null ? String(a.track_id ?? a.project_id) : '',
    tracking_state: String(a.tracking_state || 'active'),
    snooze_until: String(a.snooze_until || workspaceTomorrowISO()),
  };
  const body = document.getElementById('action-detail-body');
  const titleLen = workspaceDetail.editorInitial.title.length;
  body.innerHTML = `<form id="action-edit-form" class="project-modal-form">
    <label class="ui-field ui-label">
      <span class="action-field-label-row" style="display:flex;justify-content:space-between;align-items:center;">
        <span>简短标题</span>
        <span class="muted action-title-counter" id="action-title-counter" style="font-size:11px;font-variant-numeric:tabular-nums;">${titleLen}/40</span>
      </span>
      <input class="ui-control" name="title" required maxlength="40" value="${wEscape(a.title)}">
    </label>
    <label class="ui-field ui-label">详细说明<textarea class="ui-control" name="details" rows="7" maxlength="12000" placeholder="步骤、材料和完成标准">${wEscape(a.details || '')}</textarea></label>
    <div class="action-meta-grid">
      <label class="ui-field ui-label">截止日期（选填）<input class="ui-control" type="date" name="due_date" value="${wEscape(a.due_date || '')}"></label>
      <label class="ui-field ui-label">预计分钟数<input class="ui-control" type="number" min="1" max="1440" name="estimate_minutes" value="${a.estimate_minutes || ''}"></label>
    </div>
    <div class="action-meta-grid">
      ${canEditTag ? buildActionTagSelectHtml(a) : ''}
      ${canEditTrack ? buildActionTrackSelectHtml(a) : ''}
    </div>
    ${buildActionTrackingControlsHtml(a)}
    ${a.source !== 'recurring' ? `<label class="ui-checkbox-label"><input type="checkbox" class="ui-checkbox" name="highlighted" ${a.highlighted ? 'checked' : ''}>加星标</label>` : ''}
    <p class="ui-error" id="action-detail-error" role="alert"></p>
    <div class="project-modal-actions"><button type="button" class="ui-button ui-button--secondary" id="action-edit-cancel">取消</button><button type="submit" class="ui-button ui-button--primary">保存事项</button></div></form>`;
  const form = document.getElementById('action-edit-form');
  bindActionTagPicker(form);
  bindActionTrackingSelect(form);
  const titleInput = form.elements.title;
  const counterEl = document.getElementById('action-title-counter');
  titleInput.addEventListener('input', () => {
    if (counterEl) counterEl.textContent = `${titleInput.value.length}/40`;
  });
  titleInput.focus();
  document.getElementById('action-edit-cancel').onclick = () => cancelActionEditor();
  form.onsubmit = async event => {
    event.preventDefault();
    const payload = Object.fromEntries(new FormData(form));
    payload.estimate_minutes = payload.estimate_minutes ? Number(payload.estimate_minutes) : null;
    if (form.elements.tag_id) payload.tag_id = payload.tag_id ? Number(payload.tag_id) : null;
    if (form.elements.track_id) payload.track_id = payload.track_id ? Number(payload.track_id) : null;
    if (payload.tracking_state !== 'snoozed') payload.snooze_until = null;
    if (form.elements.highlighted) payload.highlighted = form.elements.highlighted.checked;
    if (payload.title === a.title) delete payload.title;
    if (a.updated_at) payload.expected_updated_at = a.updated_at;
    const submit = form.querySelector('[type=submit]');
    const saveTask = async () => {
      try {
        await workspaceWrite(`/api/actions/${encodeURIComponent(a.ref)}`, payload);
        await refreshWorkspaceSurfaces();
        await openActionDetail(a.ref);
        showWorkspaceToast('事项修改已保存', { tone: 'success' });
      } catch (error) {
        const errEl = document.getElementById('action-detail-error');
        if (errEl) {
          errEl.textContent = error.message;
          window.uiMotion?.nudgeError?.(errEl);
        }
      }
    };
    if (window.withButtonBusy) {
      await window.withButtonBusy(submit, '保存中…', saveTask);
    } else {
      submit.disabled = true;
      try { await saveTask(); } finally { submit.disabled = false; }
    }
  };
}
async function saveActionCompletion(done) {
  const a = workspaceDetail.action;
  try {
    const result = await workspaceWrite(`/api/actions/${encodeURIComponent(a.ref)}`, {done, ...(a.editable ? {expected_updated_at: a.updated_at} : {})});
    if (PLATFORM_COLLECTIONS[a.source]) {
      if (!applyPlatformCompletion(result.action)) await reloadActionSourceCollection(a.source);
    } else if (a.source === 'custom' || a.source === 'recurring') {
      await fetchCustomTodos();
    } else {
      await refreshWorkspaceSurfaces();
    }
    if (workspaceDetail?.action === a) {
      if (result.action) {
        workspaceDetail = result;
        renderActionDetail();
      } else {
        await closeActionDetail({force: true});
      }
    }
    if (done) {
      showWorkspaceToast(`已完成「${a.title}」`, { tone: 'success' });
    } else {
      showWorkspaceToast(`已恢复「${a.title}」`, { tone: 'info' });
    }
  } catch (error) {
    const target = document.getElementById('action-detail-error');
    if (target && workspaceDetail?.action === a) target.textContent = error.message;
  }
}
async function openTodoAction(source, id) {
  try {
    const {actions} = await workspaceRequest('/api/actions?status=all');
    const a = actions.find(a => a.source === source && String(a.id) === String(id));
    if (a) await openActionDetail(a.ref);
  } catch (error) { showWorkspaceToast(error.message || '加载事项失败', { tone: 'danger' }); }
}
function openAgendaEntry(event) {
  if (event.kind === 'course') return onScheduleCardClick({...event, raw: event.course, courseIndex: event.course_index}, event.date);
  openScheduleItemModal(event.kind.replace('_', '-'), event, {date: event.date});
}

function isCoursePast(event) {
  if (event.kind !== 'course') return false;
  const today = workspaceTodayISO();
  if (event.date < today) return true;
  if (event.date > today) return false;
  if (!event.end_time) return false;
  const currentTime = new Intl.DateTimeFormat('en-GB', {timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit'}).format(new Date());
  return currentTime >= event.end_time;
}

function agendaEventButton(event) {
  const isDone = isCoursePast(event);
  const button = wNode('button', `period-event period-event--${event.kind} ${isDone ? 'is-done' : ''}`);
  button.type = 'button';
  const time = `${event.start_time}–${event.end_time}`;
  const timeEl = wNode('span', 'period-event-time', time);
  button.append(timeEl, wNode('strong', 'period-event-title', event.title));
  const meta = event.location;
  if (meta) button.append(wNode('small', '', meta));
  const tooltip = [event.title, time, meta].filter(Boolean).join('\n');
  button.title = tooltip;
  button.addEventListener('click', () => openAgendaEntry(event));
  return button;
}
async function renderPeriodSchedule(data) {
  const dates = getWeekDates(currentScheduleWeekOffset).map(formatDateISO);
  const requestId = ++workspaceWeekRequest;
  try {
    let agenda = data.agenda;
    if (!agenda || agenda.start !== dates[0]) {
      agenda = await workspaceRequest(`/api/agenda?start=${dates[0]}&end=${dates[6]}`);
      if (requestId !== workspaceWeekRequest) return;
      data.agenda = agenda;
    }
    const header = document.getElementById('schedule-grid-header');
    const grid = document.getElementById('schedule-timetable-grid');
    header.classList.add('period-grid'); grid.classList.add('period-grid');
    header.removeAttribute('aria-hidden'); header.replaceChildren(wNode('div', 'period-label', '时段'));
    grid.replaceChildren();
    if (!dates.includes(workspaceWeekDay)) workspaceWeekDay = dates.includes(workspaceTodayISO()) ? workspaceTodayISO() : dates[0];
    const dayMark = (node, day) => { node.dataset.date = day; node.dataset.selected = String(day === workspaceWeekDay); return node; };
    const selectScheduleDay = (day) => {
      workspaceWeekDay = day;
      header.querySelectorAll('.period-day').forEach((dayBtn) => {
        const selected = dayBtn.dataset.date === day;
        dayBtn.dataset.selected = String(selected);
        dayBtn.setAttribute('aria-pressed', String(selected));
      });
      grid.querySelectorAll('.period-cell').forEach((cell) => {
        cell.dataset.selected = String(cell.dataset.date === day);
      });
    };
    dates.forEach((day, i) => {
      const button = dayMark(wNode('button', `period-day ${day === workspaceTodayISO() ? 'is-today' : ''}`, `${weekdayLabels[i]} ${day.slice(5)}`), day);
      button.type = 'button'; button.setAttribute('aria-pressed', String(day === workspaceWeekDay));
      button.onclick = () => selectScheduleDay(day);
      header.append(button);
    });
    const bands = [{name: '上午', key: 'am', time: '09:00'}, {name: '下午', key: 'pm', time: '14:00'}, {name: '晚上', key: 'eve', time: '19:00'}];
    bands.forEach(band => {
      grid.append(wNode('div', 'period-label', band.name));
      agenda.days.forEach((day, i) => {
        const cell = dayMark(wNode('div', 'period-cell'), day.date);
        cell.dataset.period = band.key;
          const entries = day.timed.filter(e => (e.start_time < '12:00' ? 'am' : e.start_time < '18:00' ? 'pm' : 'eve') === band.key);
        const list = wNode('div', 'period-cell-events');
        entries.forEach(event => list.append(agendaEventButton(event)));
        cell.append(list);
        const controls = wNode('div', 'period-cell-controls');
        const more = wNode('button', 'period-more'); more.type = 'button'; more.hidden = true;
        more.onclick = () => openPeriodEntries(day.date, band.name, entries);
        controls.append(more);
        const add = wNode('button', 'period-add', '+'); add.type = 'button';
        add.setAttribute('aria-label', `${day.date} ${band.name}添加安排`);
        add.onclick = () => openScheduleItemModal('one-off', null, {date: day.date, weekday: i, start_time: band.time});
        controls.append(add);
        cell.append(controls);
        grid.append(cell);
      });
    });
    if (lastScheduleWeekOffset !== null && typeof currentScheduleWeekOffset === 'number' && currentScheduleWeekOffset !== lastScheduleWeekOffset) {
      grid.classList.remove('ui-slide-next', 'ui-slide-prev');
      if (!window.uiMotion?.prefersReducedMotion?.()) {
        const slideCls = currentScheduleWeekOffset > lastScheduleWeekOffset ? 'ui-slide-next' : 'ui-slide-prev';
        void grid.offsetWidth;
        grid.classList.add(slideCls);
        grid.addEventListener('animationend', () => grid.classList.remove('ui-slide-next', 'ui-slide-prev'), { once: true });
      }
    }
    if (typeof currentScheduleWeekOffset === 'number') {
      lastScheduleWeekOffset = currentScheduleWeekOffset;
    }
    requestAnimationFrame(fitPeriodCells);
  } catch (error) { setScheduleStatus(error.message, true); }
}
function fitPeriodCells() {
  const desktop = matchMedia('(min-width: 961px)').matches;
  document.querySelectorAll('.period-cell').forEach(cell => {
    const list = cell.querySelector('.period-cell-events');
    const more = cell.querySelector('.period-more');
    const events = [...list.querySelectorAll('.period-event')];
    if (!desktop || !cell.clientHeight) {
      more.hidden = true;
      return;
    }
    const hasOverflow = list.scrollHeight > list.clientHeight + 1;
    if (hasOverflow) {
      const gap = parseFloat(getComputedStyle(list).gap) || 0;
      let used = 0, visible = 0;
      for (const event of events) {
        const height = event.getBoundingClientRect().height;
        if (used + height > list.clientHeight + .5) break;
        used += height + gap; visible++;
      }
      const hidden = Math.max(1, events.length - visible);
      more.textContent = `还有 ${hidden} 项`;
      more.title = '可在此格内滚轮滑动查看，或点击查看全部';
      more.hidden = false;
    } else {
      more.hidden = true;
    }
  });
}
function openPeriodEntries(day, band, entries) {
  const dialog = document.getElementById('period-entries-dialog');
  if (!dialog) return;
  workspacePeriodOpener = document.activeElement;
  document.getElementById('period-entries-title').textContent = `${workspaceDateLabel(day)} · ${band}`;
  const list = document.getElementById('period-entries-list'); list.replaceChildren();
  entries.forEach(event => {
    const button = agendaEventButton(event);
    button.addEventListener('click', () => closePeriodEntriesDialog(), {capture: true});
    list.append(button);
  });
  if (window.uiDialog?.open) {
    window.uiDialog.open(dialog);
  } else {
    dialog.showModal();
  }
}

function closePeriodEntriesDialog() {
  const dialog = document.getElementById('period-entries-dialog');
  if (!dialog) return;
  if (window.uiDialog?.close) {
    window.uiDialog.close(dialog, { force: true });
  } else if (dialog.open) {
    dialog.close();
  }
  if (!window.uiDialog?.close && workspacePeriodOpener?.isConnected) {
    workspacePeriodOpener.focus();
  }
}

function applyForwardAgenda(data) {
  if (!data || !Array.isArray(data.days) || !data.days.length) return;
  workspaceTodayData = data;
  renderForwardAgenda();
  const courses = (data.days[0].timed || []).filter(e => e.kind === 'course');
  const courseCountEl = document.getElementById('stat-course-count');
  if (courseCountEl) {
    if (window.uiMotion?.animateNumber) window.uiMotion.animateNumber(courseCountEl, courses.length);
    else courseCountEl.textContent = courses.length;
  }
  const currentTime = new Intl.DateTimeFormat('en-GB', {timeZone:'Asia/Shanghai', hour:'2-digit', minute:'2-digit'}).format(new Date());
  const next = courses.find(c => c.end_time > currentTime);
  const nextEl = document.getElementById('stat-course-next');
  if (nextEl) {
    nextEl.textContent = next ? `${next.start_time} ${next.title}` : courses.length ? '今日课程已结束' : '今天没有课程';
  }
}

async function loadForwardAgenda() {
  const requestId = ++workspaceTodayRequest;
  const start = workspaceTodayISO();
  const end = workspaceTomorrowISO();
  try {
    const data = await workspaceRequest(`/api/agenda?start=${start}&end=${end}&view=timed`);
    if (requestId !== workspaceTodayRequest) return;
    applyForwardAgenda(data);
  } catch (error) {
    if (requestId !== workspaceTodayRequest) return;
    renderTodayScheduleState('日程加载失败', error.message, true);
  }
}
function renderTodayScheduleEmptyState(container, title, detail) {
  const state = wNode('div', 'ui-empty rail-empty-state');
  const art = wNode('span', 'ui-empty__art');
  art.setAttribute('aria-hidden', 'true');
  art.innerHTML = `<svg class="ui-empty-svg" width="72" height="64" viewBox="0 0 72 64" fill="none" xmlns="http://www.w3.org/2000/svg"><circle cx="36" cy="32" r="27" fill="var(--color-empty-halo)" stroke="var(--color-empty-halo-ring)" stroke-width="1"/><rect x="19" y="15" width="34" height="34" rx="6" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4" stroke-dasharray="3.5 3"/><path d="M19.5 23.5H52.5" stroke="var(--color-empty-stroke-soft)" stroke-width="1.4"/><line x1="28" y1="12" x2="28" y2="17" stroke="var(--color-empty-accent)" stroke-width="1.6" stroke-linecap="round"/><line x1="44" y1="12" x2="44" y2="17" stroke="var(--color-empty-accent)" stroke-width="1.6" stroke-linecap="round"/><circle cx="36" cy="36" r="7.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.5"/><path d="M36 32.5V36L38.8 37.8" stroke="var(--color-empty-accent)" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/><path d="M53.5 38.5L54.2 40.8L56.5 41.5L54.2 42.2L53.5 44.5L52.8 42.2L50.5 41.5L52.8 40.8L53.5 38.5Z" fill="var(--color-empty-accent-soft)"/><circle cx="24.5" cy="28" r="1.2" fill="var(--color-empty-stroke-soft)"/></svg>`;
  const actions = wNode('div', 'ui-empty__actions');
  const addBtn = wNode('button', 'ui-button ui-button--primary ui-button--sm', '添加今日安排');
  addBtn.type = 'button';
  addBtn.onclick = () => {
    if (typeof openScheduleItemModal === 'function') {
      openScheduleItemModal('one-off', null, { date: workspaceTodayISO() });
    }
  };
  const importBtn = wNode('button', 'ui-button ui-button--secondary ui-button--sm', '导入课表');
  importBtn.type = 'button';
  importBtn.onclick = () => {
    if (typeof switchDashboardView === 'function') {
      Promise.resolve(switchDashboardView('schedule')).then(() => {
        if (typeof openScheduleManagementModal === 'function') openScheduleManagementModal();
      });
    }
  };
  actions.append(addBtn, importBtn);
  state.append(art, wNode('strong', '', title), wNode('p', '', detail), actions);
  container.replaceChildren(state);
}

function renderForwardAgenda() {
  const data = workspaceTodayData;
  const container = document.getElementById('today-schedule-content');
  if (!data || !container) return;
  container.setAttribute('aria-busy', 'false');
  container.replaceChildren();

  const todayDay = data.days?.[0];
  const tomorrowDay = data.days?.[1];
  const todaySub = document.getElementById('today-schedule-sub');
  if (!todayDay) {
    if (todaySub) todaySub.textContent = '今日无安排';
    renderTodayScheduleEmptyState(container, '今天没有安排', '课程与固定时段安排会显示在这里');
    return;
  }

  // Timeline = courses + actual time blocks only (agenda.days[0/1].timed).
  const timed = [...(todayDay.timed || [])].sort((a, b) => (a.start_time || '').localeCompare(b.start_time || ''));
  const tomorrowTimed = [...(tomorrowDay?.timed || [])].sort((a, b) => (a.start_time || '').localeCompare(b.start_time || ''));

  if (todaySub) {
    if (timed.length && tomorrowTimed.length) {
      todaySub.textContent = `${timed.length} 项日程 · 明日 ${tomorrowTimed.length} 项`;
    } else if (timed.length) {
      todaySub.textContent = `${timed.length} 项日程`;
    } else if (tomorrowTimed.length) {
      todaySub.textContent = `今日无安排 · 明日 ${tomorrowTimed.length} 项`;
    } else {
      todaySub.textContent = '今日无安排';
    }
  }

  if (!timed.length && !tomorrowTimed.length) {
    renderTodayScheduleEmptyState(container, '今天没有日程安排', '今日的课程与时段安排会显示在这里');
    return;
  }

  if (timed.length) {
    const group = wNode('section', 'forward-day');
    group.append(wNode('h3', '', workspaceDateLabel(todayDay.date)));
    timed.forEach((event) => group.append(agendaEventButton(event)));
    container.append(group);
  } else {
    const emptyToday = wNode('section', 'forward-day forward-day--empty-today');
    emptyToday.append(wNode('h3', '', workspaceDateLabel(todayDay.date)));
    const row = wNode('div', 'forward-today-empty-row');
    row.append(wNode('p', 'muted', '今天没有课程或时段安排'));
    const addBtn = wNode('button', 'ui-button ui-button--secondary ui-button--sm', '添加今日安排');
    addBtn.type = 'button';
    addBtn.onclick = () => {
      if (typeof openScheduleItemModal === 'function') {
        openScheduleItemModal('one-off', null, { date: workspaceTodayISO() });
      }
    };
    row.append(addBtn);
    emptyToday.append(row);
    container.append(emptyToday);
  }

  if (tomorrowDay && tomorrowTimed.length > 0) {
    if (timed.length <= 2) {
      const tomorrowGroup = wNode('section', 'forward-day forward-tomorrow');
      const head = wNode('div', 'forward-tomorrow-head');
      head.append(
        wNode('h3', '', `明日预告 · ${workspaceDateLabel(tomorrowDay.date)}`),
        wNode('span', 'ui-count-pill', String(tomorrowTimed.length)),
      );
      tomorrowGroup.append(head);
      tomorrowTimed.forEach((event) => tomorrowGroup.append(agendaEventButton(event)));
      container.append(tomorrowGroup);
    } else {
      const tomorrowGroup = wNode('section', 'forward-day forward-tomorrow is-compact');
      const details = document.createElement('details');
      details.className = 'forward-tomorrow-disclosure';
      const summary = document.createElement('summary');
      const first = tomorrowTimed[0];
      const previewText = `${first.start_time} ${first.title}${tomorrowTimed.length > 1 ? ' 等' : ''}`;
      summary.append(
        wNode('span', 'forward-tomorrow-summary-title', `明日预告 · ${tomorrowTimed.length} 项安排`),
        wNode('small', 'forward-tomorrow-summary-meta', previewText),
      );
      const list = wNode('div', 'forward-tomorrow-list');
      tomorrowTimed.forEach((event) => list.append(agendaEventButton(event)));
      details.append(summary, list);
      window.uiMotion?.enhanceDisclosure?.(details);
      tomorrowGroup.append(details);
      container.append(tomorrowGroup);
    }
  } else if (tomorrowDay && timed.length > 0 && timed.length <= 2) {
    container.append(wNode('p', 'forward-tomorrow-empty', '明日预告：暂无课程或时段安排'));
  }
}

let workspaceSearchOpener = null;
let workspaceSearchRequest = 0;

async function openActionSearch() {
  const dialog = document.getElementById('action-search-dialog');
  if (!dialog) return;
  workspaceSearchOpener = document.activeElement;
  const input = document.getElementById('action-search-input');
  if (input) {
    input.value = '';
    input.removeAttribute('aria-activedescendant');
  }
  if (window.uiDialog?.open) {
    window.uiDialog.open(dialog, '#action-search-input');
  } else {
    if (!dialog.open) dialog.showModal();
    input?.focus();
  }
  const list = document.getElementById('action-search-list');
  list.textContent = '正在加载…';
  const reqId = ++workspaceSearchRequest;
  try {
    const [actionsRes, scheduleRes] = await Promise.all([
      workspaceRequest('/api/actions?status=all'),
      workspaceRequest('/api/schedule').catch(() => null),
    ]);
    if (reqId !== workspaceSearchRequest || !dialog.open) return;
    const actions = actionsRes.actions || [];
    let scheduleItems = [];
    if (scheduleRes) {
      const oneOff = (scheduleRes.items?.one_off || []).map(item => ({...item, kind: 'one-off'}));
      const recurring = (scheduleRes.items?.recurring || []).map(item => ({...item, kind: 'recurring'}));
      scheduleItems = [...oneOff, ...recurring];
    }

    let selectedIndex = -1;
    let renderedButtons = [];

    const updateSelection = (nextIdx) => {
      if (!renderedButtons.length) {
        selectedIndex = -1;
        input?.removeAttribute('aria-activedescendant');
        return;
      }
      selectedIndex = ((nextIdx % renderedButtons.length) + renderedButtons.length) % renderedButtons.length;
      renderedButtons.forEach((btn, idx) => {
        const active = idx === selectedIndex;
        btn.classList.toggle('is-active', active);
        btn.setAttribute('aria-selected', String(active));
      });
      const activeBtn = renderedButtons[selectedIndex];
      if (activeBtn) {
        input?.setAttribute('aria-activedescendant', activeBtn.id);
        activeBtn.scrollIntoView({ block: 'nearest' });
      }
    };

    const render = () => {
      list.replaceChildren();
      renderedButtons = [];
      const q = input.value.trim().toLocaleLowerCase();
      const matchedActions = actions.filter(a => [a.title, a.details, a.track_name, a.project_name, a.course, a.tag_name].filter(Boolean).join(' ').toLocaleLowerCase().includes(q));
      const matchedSchedules = scheduleItems.filter(s => [s.title, s.details, s.location].filter(Boolean).join(' ').toLocaleLowerCase().includes(q));
      let optionCounter = 0;
      matchedActions.forEach(a => {
        const b = wNode('button', 'action-pool-item');
        b.type = 'button';
        b.id = `action-search-opt-${optionCounter++}`;
        b.setAttribute('role', 'option');
        b.setAttribute('aria-selected', 'false');
        const titleLine = wNode('strong', '', a.title);
        if (a.done) {
          const doneTag = wNode('span', 'ui-badge', '已完成');
          doneTag.style.cssText = 'font-size: 11px; margin-left: 6px; font-weight: normal; opacity: 0.7;';
          titleLine.append(doneTag);
        }
        b.append(titleLine, wNode('small', '', [a.project_name || a.course, a.due_date ? `截止 ${a.due_date}` : ''].filter(Boolean).join(' · ')));
        b.onclick = () => {
          closeActionDetailIfNeeded();
          closeActionSearch();
          openActionDetail(a.ref);
        };
        renderedButtons.push(b);
        list.append(b);
      });
      matchedSchedules.forEach(s => {
        const b = wNode('button', 'action-pool-item');
        b.type = 'button';
        b.id = `action-search-opt-${optionCounter++}`;
        b.setAttribute('role', 'option');
        b.setAttribute('aria-selected', 'false');
        const titleLine = wNode('strong', '', s.title);
        const badge = wNode('span', 'ui-badge', s.kind === 'recurring' ? '每周日程' : '独立日程');
        badge.style.cssText = 'font-size: 11px; margin-left: 6px; font-weight: normal; color: var(--accent); background: var(--color-action-soft);';
        titleLine.append(badge);
        const metaText = s.kind === 'recurring'
          ? `每周重复 · ${s.start_time || ''}-${s.end_time || ''}`
          : `${s.date || ''} · ${s.start_time || ''}-${s.end_time || ''}`;
        b.append(titleLine, wNode('small', '', [metaText, s.location].filter(Boolean).join(' · ')));
        b.onclick = () => {
          closeActionSearch();
          if (typeof openScheduleItemModal === 'function') {
            openScheduleItemModal(s.kind, s);
          }
        };
        renderedButtons.push(b);
        list.append(b);
      });
      if (!renderedButtons.length) {
        selectedIndex = -1;
        input?.removeAttribute('aria-activedescendant');
        const emptyText = q ? '未找到匹配的事项或日程' : '暂无可查找的事项或日程';
        const emptyEl = wNode('p', 'muted', emptyText);
        emptyEl.style.cssText = 'text-align: center; padding: 20px 0;';
        list.append(emptyEl);
      } else {
        updateSelection(0);
      }
    };
    input.oninput = render;
    input.onkeydown = (event) => {
      if (!renderedButtons.length) return;
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        updateSelection(selectedIndex + 1);
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        updateSelection(selectedIndex - 1);
      } else if (event.key === 'Enter' && selectedIndex >= 0 && renderedButtons[selectedIndex]) {
        event.preventDefault();
        renderedButtons[selectedIndex].click();
      }
    };
    render();
  } catch (error) {
    if (reqId === workspaceSearchRequest) list.textContent = error.message;
  }
}

function closeActionDetailIfNeeded() {
  const detailDialog = document.getElementById('action-detail-dialog');
  if (detailDialog?.open) closeActionDetail({ force: true });
}

function closeActionSearch() {
  const dialog = document.getElementById('action-search-dialog');
  if (window.uiDialog?.close) {
    window.uiDialog.close(dialog, { force: true });
  } else if (dialog?.open) {
    dialog.close();
  }
  if (!window.uiDialog?.close && workspaceSearchOpener?.isConnected) {
    workspaceSearchOpener.focus();
  }
}

document.addEventListener('DOMContentLoaded', () => {
  const grid = document.getElementById('schedule-timetable-grid');
  if (grid) new ResizeObserver(() => requestAnimationFrame(fitPeriodCells)).observe(grid);

  const detailDialog = document.getElementById('action-detail-dialog');
  if (detailDialog) {
    detailDialog.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && document.getElementById('action-edit-form') && !document.getElementById('ui-confirm-dialog')?.open) {
        event.preventDefault();
        event.stopImmediatePropagation();
        cancelActionEditor();
      }
    }, true);
    detailDialog.addEventListener('cancel', (event) => {
      if (document.getElementById('action-edit-form') && !document.getElementById('ui-confirm-dialog')?.open) {
        event.preventDefault();
        event.stopImmediatePropagation();
        cancelActionEditor();
      }
    }, true);
    if (window.uiDialog?.bindDialog) {
      window.uiDialog.bindDialog(detailDialog, {
        isDirty: isActionEditorDirty,
        onClose: () => { workspaceDetail = null; },
      });
    } else {
      detailDialog.addEventListener('close', () => {
        workspaceDetail = null;
        if (workspaceDetailOpener?.isConnected) workspaceDetailOpener.focus();
      });
    }
  }

  const periodDialog = document.getElementById('period-entries-dialog');
  if (periodDialog) {
    if (window.uiDialog?.bindDialog) {
      window.uiDialog.bindDialog(periodDialog, {
        onClose: () => { workspacePeriodOpener = null; },
      });
    } else {
      periodDialog.addEventListener('close', () => {
        if (workspacePeriodOpener?.isConnected) workspacePeriodOpener.focus();
      });
    }
  }

  const searchDialog = document.getElementById('action-search-dialog');
  if (searchDialog) {
    if (window.uiDialog?.bindDialog) {
      window.uiDialog.bindDialog(searchDialog);
    } else {
      searchDialog.addEventListener('close', () => {
        if (workspaceSearchOpener?.isConnected) workspaceSearchOpener.focus();
      });
    }
  }

  document.addEventListener('keydown', (event) => {
    if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === 'k') {
      if (document.getElementById('ui-confirm-dialog')?.open) return;
      event.preventDefault();
      if (searchDialog?.open) {
        closeActionSearch();
      } else {
        openActionSearch();
      }
    }
  });
});
