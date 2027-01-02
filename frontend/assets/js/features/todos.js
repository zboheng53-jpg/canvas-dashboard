/* Dashboard: features/todos.js; loaded in index.html order. */
    // ---- Unified Todo Data ----
    let canvasItems = [];
    let customItems = [];
    const workspaceTodoReadErrors = new Set();
    function setWorkspaceTodoReadError(source, failed) {
      if (failed) workspaceTodoReadErrors.add(source);
      else workspaceTodoReadErrors.delete(source);
      if (typeof renderDashboardSyncStatus === 'function') renderDashboardSyncStatus();
    }
    let customDataRevision = 0;
    let customFetchRequest = 0;
    let projectItems = [];
    let expandedTodoKeys = [];
    let expandedCustomTodoIds = expandedTodoKeys;
    function todoKey(source, todoId) {
      return `${source}:${todoId}`;
    }
    let openMobileActionItemId = null;
    let hiddenIds = [];
    let highlightedIds = [];

    let haokeItems = [];
    let haokeHiddenIds = [];
    let haokeHighlightedIds = [];

    let zhixuemengItems = [];
    let zhixuemengHiddenIds = [];
    let zhixuemengHighlightedIds = [];
    let zhihuishuItems = [];
    let zhihuishuHiddenIds = [];
    let zhihuishuHighlightedIds = [];
    let ketangpaiItems = [];
    let ketangpaiHiddenIds = [];
    let ketangpaiHighlightedIds = [];
    let tongjiojItems = [];
    let tongjiojHiddenIds = [];
    let tongjiojHighlightedIds = [];
    let canvasDeletedIds = [];
    let haokeDeletedIds = [];
    let zhixuemengDeletedIds = [];
    let zhihuishuDeletedIds = [];
    let ketangpaiDeletedIds = [];
    let tongjiojDeletedIds = [];

    const todoInFlightKeys = new Set();
    const todoDesiredToggleState = new Map();
    let _bootCoalesceActive = false;
    let _bootCoalesceExpiresAt = 0;
    let _renderScheduledTimer = null;
    let _renderScheduledRaf = null;
    let _pendingPulseTodoKey = null;
    let _pendingFocusSelector = null;

    function beginBootRenderCoalesce(windowMs = 240) {
      _bootCoalesceActive = true;
      _bootCoalesceExpiresAt = Date.now() + windowMs;
    }

    function scheduleRenderUnifiedList() {
      if (_renderScheduledTimer !== null || _renderScheduledRaf !== null) return;
      _renderScheduledTimer = setTimeout(() => {
        _renderScheduledTimer = null;
        _renderScheduledRaf = requestAnimationFrame(() => {
          _renderScheduledRaf = null;
          _bootCoalesceActive = false;
          renderUnifiedListNow();
        });
      }, 30);
    }

    function renderUnifiedList({ immediate = false } = {}) {
      if (!immediate && _bootCoalesceActive) {
        if (Date.now() < _bootCoalesceExpiresAt) {
          scheduleRenderUnifiedList();
          return;
        }
        _bootCoalesceActive = false;
      }
      if (_renderScheduledTimer !== null) {
        clearTimeout(_renderScheduledTimer);
        _renderScheduledTimer = null;
      }
      if (_renderScheduledRaf !== null) {
        cancelAnimationFrame(_renderScheduledRaf);
        _renderScheduledRaf = null;
      }
      renderUnifiedListNow();
    }

    function showUiToast(message, options = {}) {
      if (window.uiToast?.show) {
        return window.uiToast.show(message, options);
      }
      return { dismiss() {} };
    }

    async function confirmUiAction({ title, message, confirmLabel = '确认', cancelLabel = '取消', tone = 'danger' }) {
      if (typeof window.uiConfirm === 'function') {
        return await window.uiConfirm({ title, message, confirmLabel, cancelLabel, tone });
      }
      return false;
    }

    function shortTodoToastTitle(title, maxLen = 18) {
      const text = String(title || '').trim();
      return text.length > maxLen ? `${text.slice(0, maxLen)}…` : text;
    }

    function flipTodoList(mutateFn) {
      const container = document.getElementById('todo-list');
      if (container && window.uiMotion?.flipList) {
        return window.uiMotion.flipList(container, '.todo-group-items > [data-flip-key]', mutateFn);
      }
      return mutateFn();
    }

    function flipSubtasks(source, todoId, mutateFn) {
      const key = todoKey(source, todoId);
      const wrap = document.querySelector(`#todo-list .todo-row-wrap[data-todo-key="${CSS.escape(key)}"]`);
      const panel = wrap?.querySelector('.todo-subtask-panel');
      if (panel && window.uiMotion?.flipList) {
        return window.uiMotion.flipList(panel, '.todo-subtask-row[data-flip-key]', mutateFn);
      }
      return mutateFn();
    }

    function getTodayDateString() {
      if (typeof window.getShanghaiTodayISO === 'function') {
        return window.getShanghaiTodayISO();
      }
      if (window.customToday) return window.customToday;
      return new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
      }).format(new Date());
    }

    function sortSubtasks(subtasks) {
      return [...subtasks].sort((a, b) => {
        if (a.done === b.done) return 0;
        return a.done ? 1 : -1;
      });
    }

    function closeMobileActions({ restoreFocus = false } = {}) {
      if (!openMobileActionItemId) return;
      const prevId = openMobileActionItemId;
      openMobileActionItemId = null;
      const container = document.getElementById('todo-list');
      if (!container) return;
      const prevRow = container.querySelector(`.todo-row[data-todo-id="${CSS.escape(String(prevId))}"]`);
      if (prevRow) {
        prevRow.querySelector('.item-mobile-actions')?.classList.remove('open');
        const trigger = prevRow.querySelector('.mobile-action-trigger');
        if (trigger) {
          trigger.setAttribute('aria-expanded', 'false');
          if (restoreFocus) trigger.focus({ preventScroll: true });
        }
      }
    }

    function toggleMobileActions(itemId) {
      const container = document.getElementById('todo-list');
      if (!container) return;
      if (openMobileActionItemId === itemId) {
        closeMobileActions();
        return;
      }
      if (openMobileActionItemId) closeMobileActions();
      openMobileActionItemId = itemId;
      const row = container.querySelector(`.todo-row[data-todo-id="${CSS.escape(String(itemId))}"]`);
      if (row) {
        row.querySelector('.item-mobile-actions')?.classList.add('open');
        row.querySelector('.mobile-action-trigger')?.setAttribute('aria-expanded', 'true');
      }
    }

    const CUSTOM_TAG_COLORS = [
      { key: 'rose', label: '玫红' },
      { key: 'orange', label: '暖橙' },
      { key: 'amber', label: '琥珀' },
      { key: 'emerald', label: '翠绿' },
      { key: 'teal', label: '青碧' },
      { key: 'blue', label: '天蓝' },
      { key: 'indigo', label: '靛蓝' },
      { key: 'violet', label: '紫罗兰' },
      { key: 'pink', label: '樱粉' },
      { key: 'slate', label: '石板灰' },
    ];
    const AUTO_TAG_COLOR_ORDER = ['indigo', 'emerald', 'blue', 'amber', 'rose', 'violet', 'teal', 'orange', 'pink', 'slate'];
    const TAG_EDIT_SVG = '<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.3 2.7a1.5 1.5 0 0 1 2.1 2.1L5.6 12.6 2.5 13.5l.9-3.1 7.9-7.7Z"></path></svg>';
    const TAG_CHECK_SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 5"></path></svg>';
    let customTags = [];
    let todoTagFilter = null;
    let skipAutoComposerTag = false;
    let activeTagPopover = null;
    window.CUSTOM_TAG_COLORS = CUSTOM_TAG_COLORS;

    function normalizeTagNameKey(name) {
      return String(name || '').normalize('NFKC').trim().toLowerCase();
    }

    function getCustomTagById(tagId) {
      if (tagId === null || tagId === undefined || tagId === '') return null;
      return customTags.find((tag) => Number(tag.id) === Number(tagId)) || null;
    }

    function findCustomTagByName(name) {
      const key = normalizeTagNameKey(name);
      if (!key) return null;
      return customTags.find((tag) => normalizeTagNameKey(tag.name) === key) || null;
    }

    function pickNextAutoTagColor() {
      const counts = Object.fromEntries(AUTO_TAG_COLOR_ORDER.map((c) => [c, 0]));
      customTags.forEach((t) => {
        if (counts[t.color] !== undefined) counts[t.color] += 1;
      });
      return AUTO_TAG_COLOR_ORDER.reduce((best, cur) => (counts[cur] < counts[best] ? cur : best), AUTO_TAG_COLOR_ORDER[0]);
    }
    window.pickNextAutoTagColor = pickNextAutoTagColor;

    function createColorSwatchRow(selectedColor, onSelect) {
      const row = document.createElement('div');
      row.className = 'todo-tag-swatch-row';
      row.setAttribute('role', 'group');
      row.setAttribute('aria-label', '选择标签颜色');
      CUSTOM_TAG_COLORS.forEach((c) => {
        const isActive = selectedColor === c.key;
        const swatch = document.createElement('button');
        swatch.type = 'button';
        swatch.className = `todo-tag-swatch${isActive ? ' is-active' : ''}`;
        swatch.dataset.tagColor = c.key;
        swatch.setAttribute('aria-label', c.label);
        swatch.setAttribute('aria-pressed', String(isActive));
        if (isActive) {
          swatch.innerHTML = TAG_CHECK_SVG;
        }
        swatch.addEventListener('click', (event) => {
          event.stopPropagation();
          onSelect(c.key);
        });
        row.append(swatch);
      });
      return row;
    }
    window.createTagColorSwatchRow = createColorSwatchRow;

    function countTasksUsingTag(tagId) {
      const tid = Number(tagId);
      const customCount = customItems.filter((t) => Number(t.tag_id) === tid).length;
      const projectCount = projectItems.filter((t) => Number(t.tag_id) === tid && !customItems.some((c) => c.track_id === t.project_id && c.id === t.todo_id)).length;
      return customCount + projectCount;
    }

    function renderComposerTagContext() {
      const ctxEl = document.getElementById('todo-composer-tag-context');
      if (!ctxEl) return;
      const activeTag = todoTagFilter !== null ? getCustomTagById(todoTagFilter) : null;
      if (!activeTag || skipAutoComposerTag) {
        ctxEl.classList.add('hidden');
        ctxEl.replaceChildren();
        return;
      }
      ctxEl.classList.remove('hidden');
      ctxEl.replaceChildren();
      const label = document.createElement('span');
      label.textContent = '新待办将自动归入';
      const pill = document.createElement('span');
      pill.className = 'ui-source-tag ui-source-tag--tagged';
      pill.dataset.tagColor = activeTag.color || 'indigo';
      pill.textContent = activeTag.name;
      const clearBtn = document.createElement('button');
      clearBtn.type = 'button';
      clearBtn.className = 'ui-button ui-button--text todo-composer-tag-skip';
      clearBtn.setAttribute('aria-label', '本次不自动添加该标签');
      clearBtn.title = '本次不自动归入';
      clearBtn.textContent = '×';
      clearBtn.addEventListener('click', () => {
        skipAutoComposerTag = true;
        renderComposerTagContext();
      });
      ctxEl.append(label, pill, clearBtn);
    }

    function applyCustomTags(tags, { deferRender = false } = {}) {
      customTags = Array.isArray(tags) ? tags : [];
      if (todoTagFilter !== null && !customTags.some((t) => Number(t.id) === Number(todoTagFilter))) {
        todoTagFilter = null;
        skipAutoComposerTag = false;
      }
      renderComposerTagContext();
      if (activeTagPopover) {
        if (activeTagPopover.singleEditMode && !getCustomTagById(activeTagPopover.editingTagId)) {
          closeTagPopover({ restoreFocus: false });
        } else {
          renderTagPopoverContent();
        }
      }
      if (!deferRender) renderUnifiedList();
    }

    async function fetchCustomTags() {
      try {
        const resp = await fetch('/api/tags');
        if (resp.status === 404) {
          customTags = [];
          renderComposerTagContext();
          return;
        }
        const result = await resp.json().catch(() => ({}));
        if (!resp.ok || result.ok === false) return;
        applyCustomTags(result.tags);
      } catch (e) {
        console.warn('Failed to fetch custom tags:', e);
      }
    }
    window.fetchCustomTags = fetchCustomTags;
    window.getCustomTags = () => customTags;

    function setTodoTagFilter(tagId) {
      const next = (tagId === null || tagId === undefined || Number(todoTagFilter) === Number(tagId))
        ? null
        : Number(tagId);
      todoTagFilter = next;
      todoSourceFilter = 'all';
      skipAutoComposerTag = false;
      renderComposerTagContext();
      flipTodoList(() => renderUnifiedListNow());
    }

    function syncTagTriggerExpandedState() {
      const addBtn = document.getElementById('btn-add-tag');
      if (addBtn) {
        addBtn.setAttribute('aria-expanded', String(Boolean(activeTagPopover && activeTagPopover.anchor === addBtn)));
      }
      document.querySelectorAll('.todo-tag-active-edit').forEach((btn) => {
        const isOpen = Boolean(
          activeTagPopover
          && activeTagPopover.singleEditMode
          && Number(activeTagPopover.editingTagId) === Number(btn.dataset.todoTagEditId)
        );
        btn.setAttribute('aria-expanded', String(isOpen));
      });
    }

    function renderTodoTagFilters(tagCounts) {
      const filtersEl = document.getElementById('todo-source-filters');
      const addBtn = document.getElementById('btn-add-tag');
      if (!filtersEl || !addBtn) return;

      filtersEl.querySelectorAll('[data-todo-tag-node="1"]').forEach((node) => node.remove());

      const frag = document.createDocumentFragment();
      customTags.forEach((tag) => {
        const tagCount = tagCounts.get(Number(tag.id)) || 0;
        const isActive = Number(todoTagFilter) === Number(tag.id);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = `ui-button ui-button--choice f-chip todo-tag-chip${isActive ? ' is-on is-active' : ''}${tagCount === 0 && !isActive ? ' is-empty-count' : ''}`;
        btn.dataset.todoTagNode = '1';
        btn.dataset.todoTagId = String(tag.id);
        btn.setAttribute('aria-pressed', String(isActive));
        btn.title = `${tag.name}（点击筛选，右键编辑）`;

        const dot = document.createElement('span');
        dot.className = 'dot todo-tag-dot';
        dot.dataset.tagColor = tag.color || 'indigo';

        const nameSpan = document.createElement('span');
        nameSpan.textContent = tag.name;

        const countSpan = document.createElement('span');
        countSpan.className = 'n';
        countSpan.textContent = String(tagCounts.get(Number(tag.id)) || 0);

        btn.append(dot, nameSpan, countSpan);
        btn.addEventListener('click', () => setTodoTagFilter(tag.id));
        btn.addEventListener('contextmenu', (event) => {
          event.preventDefault();
          event.stopPropagation();
          openTagPopover(btn, null, { focusTagId: tag.id });
        });
        frag.append(btn);

        if (isActive) {
          const editBtn = document.createElement('button');
          editBtn.type = 'button';
          editBtn.className = 'ui-icon-button todo-tag-active-edit';
          editBtn.dataset.todoTagNode = '1';
          editBtn.dataset.todoTagEditId = String(tag.id);
          editBtn.title = `编辑标签「${tag.name}」`;
          editBtn.setAttribute('aria-label', `编辑标签「${tag.name}」`);
          editBtn.setAttribute('aria-haspopup', 'dialog');
          editBtn.innerHTML = TAG_EDIT_SVG;
          editBtn.addEventListener('click', (event) => {
            event.stopPropagation();
            if (activeTagPopover && activeTagPopover.singleEditMode && Number(activeTagPopover.editingTagId) === Number(tag.id)) {
              closeTagPopover({ restoreFocus: false });
            } else {
              openTagPopover(editBtn, null, { focusTagId: tag.id });
            }
          });
          frag.append(editBtn);
        }
      });

      filtersEl.insertBefore(frag, addBtn);
      syncTagTriggerExpandedState();
    }

    function resolveLivePopoverAnchor() {
      if (!activeTagPopover) return null;
      if (activeTagPopover.anchor?.isConnected) return activeTagPopover.anchor;
      if (activeTagPopover.singleEditMode && activeTagPopover.editingTagId != null) {
        const id = String(activeTagPopover.editingTagId);
        activeTagPopover.anchor =
          document.querySelector(`.todo-tag-active-edit[data-todo-tag-edit-id="${CSS.escape(id)}"]`)
          || document.querySelector(`.todo-tag-chip[data-todo-tag-id="${CSS.escape(id)}"]`)
          || document.getElementById('btn-add-tag');
      } else if (!activeTagPopover.target) {
        activeTagPopover.anchor = document.getElementById('btn-add-tag') || activeTagPopover.anchor;
      } else {
        const target = activeTagPopover.target;
        const selector = target.kind === 'project'
          ? `[data-todo-tag-edit="${CSS.escape(String(target.taskId))}"][data-tag-target-kind="project"][data-project-id="${CSS.escape(String(target.projectId))}"]`
          : target.kind === 'recurring'
            ? `[data-tag-target-kind="recurring"][data-series-id="${CSS.escape(String(target.seriesId))}"]`
            : `[data-todo-tag-edit="${CSS.escape(String(target.id))}"][data-tag-target-kind="custom"]`;
        activeTagPopover.anchor = document.querySelector(selector) || activeTagPopover.anchor;
      }
      return activeTagPopover.anchor;
    }

    function positionFloatingPopover(popover, anchor, { matchAnchorWidth = false } = {}) {
      if (!popover || !anchor?.getBoundingClientRect) return;
      const rect = anchor.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) return;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      if (matchAnchorWidth) {
        popover.style.minWidth = `${Math.max(220, Math.min(rect.width, 320))}px`;
      }
      popover.style.visibility = 'hidden';
      popover.style.top = '0px';
      popover.style.left = '0px';
      const popRect = popover.getBoundingClientRect();
      const gap = 6;
      const spaceBelow = vh - rect.bottom - gap;
      const spaceAbove = rect.top - gap;
      let top = rect.bottom + gap;
      if (spaceBelow < popRect.height && spaceAbove > spaceBelow) {
        top = Math.max(8, rect.top - popRect.height - gap);
      } else {
        top = Math.max(8, Math.min(top, vh - popRect.height - 8));
      }
      let left = rect.left;
      if (left + popRect.width > vw - 8) {
        left = Math.max(8, vw - popRect.width - 8);
      }
      popover.style.top = `${Math.round(top)}px`;
      popover.style.left = `${Math.round(left)}px`;
      popover.style.visibility = '';
    }

    function closeTagPopover({ restoreFocus = false } = {}) {
      if (!activeTagPopover) return;
      const { el, anchor } = activeTagPopover;
      activeTagPopover = null;
      el?.remove();
      syncTagTriggerExpandedState();
      if (restoreFocus && anchor?.isConnected) {
        anchor.focus({ preventScroll: true });
      }
    }

    async function applyTaskTagSelection(target, nextTagId) {
      if (!target) return;
      const tagObj = getCustomTagById(nextTagId);
      let prevState = null;
      let endpoint = '';
      let payload = { tag_id: nextTagId };

      if (target.kind === 'custom') {
        const item = customItems.find((t) => Number(t.id) === Number(target.id));
        if (item) {
          prevState = { tag_id: item.tag_id, tag_name: item.tag_name, tag_color: item.tag_color };
          item.tag_id = nextTagId;
          item.tag_name = tagObj?.name || '';
          item.tag_color = tagObj?.color || '';
          if (item.updated_at) payload.expected_updated_at = item.updated_at;
        }
        endpoint = `/api/custom/todos/${target.id}`;
      } else if (target.kind === 'recurring') {
        const sid = Number(target.seriesId);
        const matches = customItems.filter((t) => t.is_recurring && Number(t.series_id) === sid);
        prevState = matches.map((m) => ({ item: m, tag_id: m.tag_id, tag_name: m.tag_name, tag_color: m.tag_color }));
        matches.forEach((m) => {
          m.tag_id = nextTagId;
          m.tag_name = tagObj?.name || '';
          m.tag_color = tagObj?.color || '';
        });
        endpoint = `/api/recurring-todos/${sid}`;
      } else if (target.kind === 'project') {
        const item = projectItems.find((t) => Number(t.project_id) === Number(target.projectId) && Number(t.todo_id ?? t.task_id) === Number(target.taskId));
        if (item) {
          prevState = { tag_id: item.tag_id, tag_name: item.tag_name, tag_color: item.tag_color };
          item.tag_id = nextTagId;
          item.tag_name = tagObj?.name || '';
          item.tag_color = tagObj?.color || '';
        }
        endpoint = projectTodoStepUrl(target.projectId, target.taskId);
      }

      closeTagPopover({ restoreFocus: true });
      renderUnifiedListNow();
      try {
        const resp = await fetch(endpoint, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok === false) throw new Error(data.error || '标签更新失败');
        if (target.kind === 'project' && typeof fetchProjectTodos === 'function') {
          await fetchProjectTodos();
        } else {
          await fetchCustomTodos();
        }
        showUiToast(tagObj ? `已设为「${tagObj.name}」` : '已移除标签', { tone: 'success' });
      } catch (err) {
        if (target.kind === 'recurring' && Array.isArray(prevState)) {
          prevState.forEach(({ item, tag_id, tag_name, tag_color }) => {
            item.tag_id = tag_id;
            item.tag_name = tag_name;
            item.tag_color = tag_color;
          });
        } else if (prevState) {
          const item = target.kind === 'project'
            ? projectItems.find((t) => Number(t.project_id) === Number(target.projectId) && Number(t.todo_id ?? t.task_id) === Number(target.taskId))
            : customItems.find((t) => Number(t.id) === Number(target.id));
          if (item) Object.assign(item, prevState);
        }
        renderUnifiedListNow();
        showUiToast(err.message || '标签更新失败', { tone: 'danger' });
      }
    }

    async function updateTagAttributes(tag, { name, color }, errEl) {
      const nextName = name !== undefined ? name : tag.name;
      const nextColor = color !== undefined ? color : tag.color;
      try {
        const resp = await fetch(`/api/tags/${tag.id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: nextName, color: nextColor }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok === false) throw new Error(data.error || '更新标签失败');
        await Promise.all([
          fetchCustomTags(),
          fetchCustomTodos(),
          typeof fetchProjectTodos === 'function' ? fetchProjectTodos() : Promise.resolve(),
        ]);
        if (name !== undefined && name !== tag.name) {
          showUiToast(`已重命名为「${nextName}」`, { tone: 'success' });
        }
        return true;
      } catch (err) {
        if (errEl) errEl.textContent = err.message || '更新标签失败';
        return false;
      }
    }

    function buildTagEditPanel(tag, errEl, { showHeaderPreview = false, showManageAll = false } = {}) {
      const editPanel = document.createElement('div');
      editPanel.className = 'todo-tag-popover-edit';

      let previewPill = null;
      let previewText = null;
      if (showHeaderPreview) {
        const previewRow = document.createElement('div');
        previewRow.className = 'todo-tag-preview-row';
        previewPill = document.createElement('span');
        previewPill.className = 'todo-tag-preview-pill';
        previewPill.dataset.tagColor = tag.color || 'indigo';
        const dot = document.createElement('span');
        dot.className = 'todo-tag-dot';
        dot.dataset.tagColor = tag.color || 'indigo';
        previewText = document.createElement('span');
        previewText.className = 'todo-tag-preview-pill-text';
        previewText.textContent = tag.name;
        previewPill.append(dot, previewText);
        const countHint = document.createElement('span');
        countHint.className = 'todo-tag-preview-hint';
        const used = countTasksUsingTag(tag.id);
        countHint.textContent = used > 0 ? `${used} 项待办` : '暂未使用';
        previewRow.append(previewPill, countHint);
        editPanel.append(previewRow);
      }

      const renameRow = document.createElement('div');
      renameRow.className = 'todo-tag-popover-edit-row';

      const renameInput = document.createElement('input');
      renameInput.type = 'text';
      renameInput.className = 'ui-control todo-tag-popover-rename';
      renameInput.maxLength = 24;
      renameInput.value = tag.name;
      renameInput.setAttribute('aria-label', `重命名标签：${tag.name}`);

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'ui-button ui-button--secondary todo-tag-popover-save';
      saveBtn.textContent = '保存';
      saveBtn.disabled = true;

      let savingRename = false;
      const syncRenameState = () => {
        const val = renameInput.value.trim();
        const clash = val && findCustomTagByName(val);
        const isDup = Boolean(clash && Number(clash.id) !== Number(tag.id));
        if (previewText) previewText.textContent = val || tag.name;
        if (errEl) errEl.textContent = isDup ? '已有同名标签' : '';
        saveBtn.disabled = !val || val === tag.name || isDup;
      };
      const commitRename = async () => {
        if (savingRename) return;
        const nextName = renameInput.value.trim();
        if (!nextName || nextName === tag.name) return;
        const clash = findCustomTagByName(nextName);
        if (clash && Number(clash.id) !== Number(tag.id)) {
          if (errEl) errEl.textContent = '已有同名标签';
          return;
        }
        savingRename = true;
        saveBtn.disabled = true;
        const ok = await updateTagAttributes(tag, { name: nextName, color: tag.color }, errEl);
        savingRename = false;
        if (!ok) syncRenameState();
      };
      renameInput.addEventListener('input', syncRenameState);
      renameInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          commitRename();
        } else if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          if (activeTagPopover?.singleEditMode) {
            closeTagPopover({ restoreFocus: true });
          } else if (activeTagPopover) {
            activeTagPopover.editingTagId = null;
            renderTagPopoverContent();
          }
        }
      });
      saveBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        commitRename();
      });

      renameRow.append(renameInput, saveBtn);

      const swatchRow = createColorSwatchRow(tag.color || 'indigo', async (colorKey) => {
        if (tag.color === colorKey) return;
        if (previewPill) {
          previewPill.dataset.tagColor = colorKey;
          const pDot = previewPill.querySelector('.todo-tag-dot');
          if (pDot) pDot.dataset.tagColor = colorKey;
        }
        await updateTagAttributes(tag, { name: tag.name, color: colorKey }, errEl);
      });

      const actionsRow = document.createElement('div');
      actionsRow.className = 'todo-tag-popover-edit-actions';

      const deleteBtn = document.createElement('button');
      deleteBtn.type = 'button';
      deleteBtn.className = 'ui-button ui-button--text todo-tag-popover-delete';
      deleteBtn.textContent = '删除标签';
      deleteBtn.addEventListener('click', async (event) => {
        event.stopPropagation();
        const usedCount = countTasksUsingTag(tag.id);
        const impact = usedCount > 0
          ? `当前有 ${usedCount} 项待办使用此标签，删除后待办本身会保留并回到「自定义」。`
          : '删除后不可恢复。';
        const confirmed = await confirmUiAction({
          title: '删除自定义标签',
          message: `确定删除标签「${tag.name}」吗？${impact}`,
          confirmLabel: '删除标签',
          tone: 'danger',
        });
        if (!confirmed) return;
        try {
          const resp = await fetch(`/api/tags/${tag.id}`, { method: 'DELETE' });
          const data = await resp.json().catch(() => ({}));
          if (!resp.ok || data.ok === false) throw new Error(data.error || '删除失败');
          if (activeTagPopover) {
            if (activeTagPopover.singleEditMode) {
              closeTagPopover({ restoreFocus: false });
            } else {
              activeTagPopover.editingTagId = null;
            }
          }
          await Promise.all([
            fetchCustomTags(),
            fetchCustomTodos(),
            typeof fetchProjectTodos === 'function' ? fetchProjectTodos() : Promise.resolve(),
          ]);
          showUiToast(`已删除标签「${tag.name}」`, { tone: 'info' });
        } catch (err) {
          if (errEl) errEl.textContent = err.message || '删除失败';
        }
      });
      actionsRow.append(deleteBtn);

      if (showManageAll) {
        const allBtn = document.createElement('button');
        allBtn.type = 'button';
        allBtn.className = 'ui-button ui-button--text todo-tag-popover-back';
        allBtn.textContent = '管理全部标签';
        allBtn.addEventListener('click', (event) => {
          event.stopPropagation();
          if (!activeTagPopover) return;
          activeTagPopover.singleEditMode = false;
          activeTagPopover.editingTagId = null;
          const addBtn = document.getElementById('btn-add-tag');
          if (addBtn) activeTagPopover.anchor = addBtn;
          buildTagPopoverChrome();
          renderTagPopoverContent();
          activeTagPopover.el.querySelector('.todo-tag-popover-input')?.focus({ preventScroll: true });
        });
        actionsRow.append(allBtn);
      }

      editPanel.append(renameRow, swatchRow, actionsRow);
      return editPanel;
    }

    function syncCreateSectionUI() {
      if (!activeTagPopover || activeTagPopover.target || activeTagPopover.singleEditMode) return;
      const { el, query, selectedColor } = activeTagPopover;
      const trimmed = query.trim();
      const dup = trimmed ? findCustomTagByName(trimmed) : null;
      const previewPill = el.querySelector('.todo-tag-preview-pill');
      const previewDot = previewPill?.querySelector('.todo-tag-dot');
      const previewText = previewPill?.querySelector('.todo-tag-preview-pill-text');
      const hintEl = el.querySelector('.todo-tag-preview-hint');
      const submitBtn = el.querySelector('.todo-tag-create-submit');
      const swatchMount = el.querySelector('.todo-tag-create-swatches');

      if (previewPill) previewPill.dataset.tagColor = selectedColor;
      if (previewDot) previewDot.dataset.tagColor = selectedColor;
      if (previewText) previewText.textContent = trimmed || '新标签';
      if (hintEl) {
        hintEl.classList.toggle('is-warning', Boolean(dup));
        hintEl.textContent = dup ? '已有同名标签' : '选个颜色';
      }
      if (submitBtn) submitBtn.disabled = !trimmed || Boolean(dup);
      if (swatchMount) {
        swatchMount.replaceChildren(createColorSwatchRow(selectedColor, (colorKey) => {
          if (!activeTagPopover) return;
          activeTagPopover.selectedColor = colorKey;
          syncCreateSectionUI();
        }));
      }
    }

    function buildTagPopoverChrome() {
      if (!activeTagPopover) return;
      const { el, target, singleEditMode } = activeTagPopover;
      el.replaceChildren();

      if (singleEditMode) {
        const errEl = document.createElement('p');
        errEl.className = 'todo-tag-popover-error';
        errEl.setAttribute('role', 'alert');
        const bodyEl = document.createElement('div');
        bodyEl.className = 'todo-tag-popover-list';
        el.append(bodyEl, errEl);
        return;
      }

      if (!target) {
        const createBox = document.createElement('div');
        createBox.className = 'todo-tag-popover-create-box';

        const previewRow = document.createElement('div');
        previewRow.className = 'todo-tag-preview-row';
        const previewPill = document.createElement('span');
        previewPill.className = 'todo-tag-preview-pill';
        previewPill.dataset.tagColor = activeTagPopover.selectedColor;
        const previewDot = document.createElement('span');
        previewDot.className = 'todo-tag-dot';
        previewDot.dataset.tagColor = activeTagPopover.selectedColor;
        const previewText = document.createElement('span');
        previewText.className = 'todo-tag-preview-pill-text';
        previewText.textContent = '新标签';
        previewPill.append(previewDot, previewText);
        const hintEl = document.createElement('span');
        hintEl.className = 'todo-tag-preview-hint';
        hintEl.textContent = '选个颜色';
        previewRow.append(previewPill, hintEl);

        const inputRow = document.createElement('div');
        inputRow.className = 'todo-tag-create-input-row';
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'ui-control todo-tag-popover-input';
        input.maxLength = 24;
        input.placeholder = '标签名，如 英语、健身…';
        input.setAttribute('aria-label', '输入新标签名');
        input.value = activeTagPopover.query || '';

        const createBtn = document.createElement('button');
        createBtn.type = 'button';
        createBtn.className = 'ui-button ui-button--primary todo-tag-create-submit';
        createBtn.textContent = '创建';
        createBtn.disabled = true;

        input.addEventListener('input', () => {
          if (!activeTagPopover) return;
          activeTagPopover.query = input.value;
          const errNode = activeTagPopover.el.querySelector('.todo-tag-popover-error');
          if (errNode) errNode.textContent = '';
          syncCreateSectionUI();
        });
        input.addEventListener('keydown', (e) => {
          if (e.key === 'Enter' && !e.isComposing) {
            e.preventDefault();
            const trimmed = input.value.trim();
            if (!trimmed || findCustomTagByName(trimmed)) return;
            submitQuickCreateTag(trimmed, activeTagPopover.selectedColor);
          } else if (e.key === 'Escape') {
            e.preventDefault();
            closeTagPopover({ restoreFocus: true });
          }
        });
        createBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          const trimmed = input.value.trim();
          if (!trimmed || findCustomTagByName(trimmed)) return;
          submitQuickCreateTag(trimmed, activeTagPopover.selectedColor);
        });

        inputRow.append(input, createBtn);
        const swatchMount = document.createElement('div');
        swatchMount.className = 'todo-tag-create-swatches';
        createBox.append(previewRow, inputRow, swatchMount);

        const errEl = document.createElement('p');
        errEl.className = 'todo-tag-popover-error';
        errEl.setAttribute('role', 'alert');

        const sectionLabel = document.createElement('div');
        sectionLabel.className = 'todo-tag-popover-section-label hidden';

        const listEl = document.createElement('div');
        listEl.className = 'todo-tag-popover-list';

        el.append(createBox, errEl, sectionLabel, listEl);
        syncCreateSectionUI();
        return;
      }

      // Task picker mode
      const input = document.createElement('input');
      input.type = 'text';
      input.className = 'ui-control todo-tag-popover-input';
      input.maxLength = 24;
      input.placeholder = '搜索或新建标签…';
      input.setAttribute('aria-label', '搜索或新建标签');
      input.value = activeTagPopover.query || '';

      const errEl = document.createElement('p');
      errEl.className = 'todo-tag-popover-error';
      errEl.setAttribute('role', 'alert');

      const quickCreateEl = document.createElement('div');
      quickCreateEl.className = 'todo-tag-popover-quickcreate hidden';

      const listEl = document.createElement('div');
      listEl.className = 'todo-tag-popover-list';

      const footerEl = document.createElement('div');
      footerEl.className = 'todo-tag-popover-footer hidden';

      input.addEventListener('input', () => {
        if (!activeTagPopover) return;
        activeTagPopover.query = input.value;
        renderTagPopoverContent();
      });
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.isComposing) {
          e.preventDefault();
          const trimmed = input.value.trim();
          if (!trimmed) return;
          const exact = findCustomTagByName(trimmed);
          if (exact) {
            applyTaskTagSelection(target, exact.id);
          } else {
            submitQuickCreateTag(trimmed, activeTagPopover.selectedColor);
          }
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeTagPopover({ restoreFocus: true });
        }
      });

      el.append(input, errEl, quickCreateEl, listEl, footerEl);
    }

    function renderTagPopoverContent() {
      if (!activeTagPopover) return;
      const { el, target, query = '', editingTagId = null, singleEditMode = false, selectedColor } = activeTagPopover;
      const listEl = el.querySelector('.todo-tag-popover-list');
      const errEl = el.querySelector('.todo-tag-popover-error');
      const sectionLabel = el.querySelector('.todo-tag-popover-section-label');
      const quickCreateEl = el.querySelector('.todo-tag-popover-quickcreate');
      const clearWrap = el.querySelector('.todo-tag-popover-footer');
      if (!listEl) return;
      if (errEl) errEl.textContent = '';

      if (singleEditMode) {
        const tag = getCustomTagById(editingTagId);
        listEl.replaceChildren();
        if (!tag) {
          closeTagPopover({ restoreFocus: false });
          return;
        }
        listEl.append(buildTagEditPanel(tag, errEl, { showHeaderPreview: true, showManageAll: true }));
        positionFloatingPopover(el, resolveLivePopoverAnchor());
        return;
      }

      if (!target) {
        syncCreateSectionUI();
        if (sectionLabel) {
          sectionLabel.classList.toggle('hidden', customTags.length === 0);
          sectionLabel.replaceChildren();
          if (customTags.length > 0) {
            const titleSpan = document.createElement('span');
            titleSpan.textContent = '已有标签';
            const countSpan = document.createElement('span');
            countSpan.textContent = String(customTags.length);
            sectionLabel.append(titleSpan, countSpan);
          }
        }
        listEl.replaceChildren();
        customTags.forEach((tag) => {
          const isEditing = Number(editingTagId) === Number(tag.id);
          const rowWrap = document.createElement('div');
          rowWrap.className = `todo-tag-popover-entry${isEditing ? ' is-editing' : ''}`;

          const row = document.createElement('div');
          row.className = 'todo-tag-popover-item';

          const pickBtn = document.createElement('button');
          pickBtn.type = 'button';
          pickBtn.className = 'todo-tag-popover-pick';
          const dot = document.createElement('span');
          dot.className = 'todo-tag-dot';
          dot.dataset.tagColor = tag.color || 'indigo';
          const nameSpan = document.createElement('span');
          nameSpan.className = 'todo-tag-popover-name';
          nameSpan.textContent = tag.name;
          const countSpan = document.createElement('span');
          countSpan.className = 'todo-tag-popover-count';
          countSpan.textContent = String(countTasksUsingTag(tag.id));
          pickBtn.append(dot, nameSpan, countSpan);
          pickBtn.addEventListener('click', (event) => {
            event.stopPropagation();
            activeTagPopover.editingTagId = isEditing ? null : tag.id;
            renderTagPopoverContent();
          });

          const editToggleBtn = document.createElement('button');
          editToggleBtn.type = 'button';
          editToggleBtn.className = 'ui-icon-button todo-tag-popover-more';
          editToggleBtn.title = `编辑标签：${tag.name}`;
          editToggleBtn.setAttribute('aria-label', `编辑标签：${tag.name}`);
          editToggleBtn.setAttribute('aria-expanded', String(isEditing));
          editToggleBtn.innerHTML = TAG_EDIT_SVG;
          editToggleBtn.addEventListener('click', (event) => {
            event.stopPropagation();
            activeTagPopover.editingTagId = isEditing ? null : tag.id;
            renderTagPopoverContent();
          });

          row.append(pickBtn, editToggleBtn);
          rowWrap.append(row);

          if (isEditing) {
            rowWrap.append(buildTagEditPanel(tag, errEl));
          }
          listEl.append(rowWrap);
        });
        positionFloatingPopover(el, resolveLivePopoverAnchor());
        return;
      }

      // Task picker mode
      const trimmed = query.trim();
      const lowerQuery = trimmed.toLowerCase();
      const filtered = trimmed
        ? customTags.filter((t) => t.name.toLowerCase().includes(lowerQuery))
        : customTags;
      const exactMatch = Boolean(trimmed && findCustomTagByName(trimmed));

      if (quickCreateEl) {
        quickCreateEl.replaceChildren();
        const showQuick = Boolean(trimmed && !exactMatch);
        quickCreateEl.classList.toggle('hidden', !showQuick);
        if (showQuick) {
          quickCreateEl.append(createColorSwatchRow(selectedColor, (colorKey) => {
            if (!activeTagPopover) return;
            activeTagPopover.selectedColor = colorKey;
            renderTagPopoverContent();
          }));
          const createBtn = document.createElement('button');
          createBtn.type = 'button';
          createBtn.className = 'ui-button todo-tag-popover-create';
          const lead = document.createElement('span');
          lead.textContent = '＋ 创建并使用';
          const pill = document.createElement('span');
          pill.className = 'todo-tag-preview-pill';
          pill.dataset.tagColor = selectedColor;
          const dot = document.createElement('span');
          dot.className = 'todo-tag-dot';
          dot.dataset.tagColor = selectedColor;
          const text = document.createElement('span');
          text.className = 'todo-tag-preview-pill-text';
          text.textContent = trimmed;
          pill.append(dot, text);
          createBtn.append(lead, pill);
          createBtn.addEventListener('click', (event) => {
            event.stopPropagation();
            submitQuickCreateTag(trimmed, selectedColor);
          });
          quickCreateEl.append(createBtn);
        }
      }

      listEl.replaceChildren();
      if (!filtered.length && !trimmed) {
        const empty = document.createElement('div');
        empty.className = 'todo-tag-popover-empty';
        empty.textContent = '输入名称并选色，即可创建第一个标签';
        listEl.append(empty);
      }

      filtered.forEach((tag) => {
        const isSelected = Boolean(target.currentTagId != null && Number(target.currentTagId) === Number(tag.id));
        const isEditing = Number(editingTagId) === Number(tag.id);

        const rowWrap = document.createElement('div');
        rowWrap.className = `todo-tag-popover-entry${isEditing ? ' is-editing' : ''}`;

        const row = document.createElement('div');
        row.className = `todo-tag-popover-item${isSelected ? ' is-selected' : ''}`;

        const pickBtn = document.createElement('button');
        pickBtn.type = 'button';
        pickBtn.className = 'todo-tag-popover-pick';
        const dot = document.createElement('span');
        dot.className = 'todo-tag-dot';
        dot.dataset.tagColor = tag.color || 'indigo';
        const nameSpan = document.createElement('span');
        nameSpan.className = 'todo-tag-popover-name';
        nameSpan.textContent = tag.name;
        pickBtn.append(dot, nameSpan);
        if (isSelected) {
          const check = document.createElement('span');
          check.className = 'todo-tag-popover-check';
          check.setAttribute('aria-hidden', 'true');
          check.textContent = '✓';
          pickBtn.append(check);
        }
        pickBtn.addEventListener('click', (event) => {
          event.stopPropagation();
          applyTaskTagSelection(target, isSelected ? null : tag.id);
        });

        const editToggleBtn = document.createElement('button');
        editToggleBtn.type = 'button';
        editToggleBtn.className = 'ui-icon-button todo-tag-popover-more';
        editToggleBtn.title = `编辑标签：${tag.name}`;
        editToggleBtn.setAttribute('aria-label', `编辑标签：${tag.name}`);
        editToggleBtn.setAttribute('aria-expanded', String(isEditing));
        editToggleBtn.innerHTML = TAG_EDIT_SVG;
        editToggleBtn.addEventListener('click', (event) => {
          event.stopPropagation();
          activeTagPopover.editingTagId = isEditing ? null : tag.id;
          renderTagPopoverContent();
        });

        row.append(pickBtn, editToggleBtn);
        rowWrap.append(row);

        if (isEditing) {
          rowWrap.append(buildTagEditPanel(tag, errEl));
        }
        listEl.append(rowWrap);
      });

      if (clearWrap) {
        clearWrap.replaceChildren();
        const showClear = Boolean(target.currentTagId != null && target.currentTagId !== '');
        clearWrap.classList.toggle('hidden', !showClear);
        if (showClear) {
          const removeBtn = document.createElement('button');
          removeBtn.type = 'button';
          removeBtn.className = 'ui-button ui-button--text todo-tag-popover-clear';
          removeBtn.textContent = '移除标签';
          removeBtn.addEventListener('click', (event) => {
            event.stopPropagation();
            applyTaskTagSelection(target, null);
          });
          clearWrap.append(removeBtn);
        }
      }

      positionFloatingPopover(el, resolveLivePopoverAnchor());
    }

    async function submitQuickCreateTag(rawName, color = null) {
      const name = String(rawName || '').trim();
      if (!name || !activeTagPopover) return;
      const errEl = activeTagPopover.el?.querySelector('.todo-tag-popover-error');
      const target = activeTagPopover.target;
      const chosenColor = color || activeTagPopover.selectedColor || pickNextAutoTagColor();
      try {
        const resp = await fetch('/api/tags', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, color: chosenColor }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok === false) throw new Error(data.error || '创建标签失败');
        const createdTag = data.tag;
        await fetchCustomTags();
        if (target && createdTag?.id != null) {
          await applyTaskTagSelection(target, createdTag.id);
        } else if (activeTagPopover) {
          activeTagPopover.query = '';
          activeTagPopover.selectedColor = pickNextAutoTagColor();
          const input = activeTagPopover.el.querySelector('.todo-tag-popover-input');
          if (input) {
            input.value = '';
            input.focus({ preventScroll: true });
          }
          renderTagPopoverContent();
          showUiToast(`已创建标签「${createdTag?.name || name}」`, { tone: 'success' });
        }
      } catch (err) {
        if (errEl) errEl.textContent = err.message || '创建标签失败';
      }
    }

    function openTagPopover(anchorEl, target = null, { focusTagId = null } = {}) {
      if (!anchorEl) return;
      closeTagPopover({ restoreFocus: false });
      document.getElementById('todo-source-manager')?.removeAttribute('open');

      const pop = document.createElement('div');
      pop.id = 'todo-tag-popover';
      pop.className = 'todo-tag-popover';
      pop.setAttribute('role', 'dialog');
      pop.setAttribute('aria-label', target ? '选择或创建标签' : (focusTagId ? '编辑标签' : '新建或管理标签'));
      document.body.append(pop);

      activeTagPopover = {
        el: pop,
        anchor: anchorEl,
        target,
        query: '',
        selectedColor: pickNextAutoTagColor(),
        editingTagId: focusTagId ? Number(focusTagId) : null,
        singleEditMode: Boolean(focusTagId),
      };

      buildTagPopoverChrome();
      renderTagPopoverContent();
      syncTagTriggerExpandedState();

      const focusTarget = pop.querySelector('.todo-tag-popover-input, .todo-tag-popover-rename');
      focusTarget?.focus({ preventScroll: true });
    }

    window.openTagManagerModal = (opts = {}) => {
      const anchor = opts?.anchor || document.getElementById('btn-add-tag') || document.getElementById('todo-source-filters');
      if (anchor) openTagPopover(anchor, null, { focusTagId: opts?.focusTagId || null });
    };
    window.closeTagManagerModal = () => closeTagPopover({ restoreFocus: true });

    function setupHashTagAutocomplete() {
      const input = document.getElementById('new-todo-input');
      if (!input) return;
      let dropdown = null;
      let selectedIdx = 0;
      let currentMatch = null;

      const closeDropdown = () => {
        if (dropdown) {
          dropdown.remove();
          dropdown = null;
        }
        currentMatch = null;
      };

      const applyCandidate = (tagName) => {
        if (!currentMatch) return;
        const val = input.value;
        const before = val.slice(0, currentMatch.start);
        const after = val.slice(currentMatch.end);
        const inserted = `#${tagName} `;
        input.value = before + inserted + after.replace(/^\s+/, '');
        const nextPos = before.length + inserted.length;
        input.setSelectionRange(nextPos, nextPos);
        closeDropdown();
        input.focus();
      };

      const getCandidates = (query) => {
        const q = query.trim().toLowerCase();
        const matches = customTags
          .filter((t) => !q || t.name.toLowerCase().includes(q))
          .slice(0, 6)
          .map((t) => ({ kind: 'existing', name: t.name, color: t.color || 'indigo' }));
        if (q && !customTags.some((t) => t.name.trim().toLowerCase() === q)) {
          matches.push({ kind: 'create', name: query.trim(), color: pickNextAutoTagColor() });
        }
        return matches;
      };

      const renderDropdown = () => {
        const pos = input.selectionStart ?? input.value.length;
        const prefix = input.value.slice(0, pos);
        const m = prefix.match(/(?:^|\s)#([^\s#]*)$/);
        if (!m) {
          closeDropdown();
          return;
        }
        const query = m[1];
        const hashOffset = m[0].indexOf('#');
        currentMatch = { start: m.index + hashOffset, end: pos, query };
        const candidates = getCandidates(query);
        if (!candidates.length) {
          closeDropdown();
          return;
        }
        if (selectedIdx >= candidates.length) selectedIdx = 0;

        if (!dropdown) {
          dropdown = document.createElement('div');
          dropdown.className = 'todo-hash-autocomplete';
          dropdown.setAttribute('role', 'listbox');
          document.body.append(dropdown);
        }
        dropdown.replaceChildren();
        candidates.forEach((cand, idx) => {
          const opt = document.createElement('button');
          opt.type = 'button';
          opt.className = `todo-hash-option${idx === selectedIdx ? ' is-active' : ''}`;
          opt.setAttribute('role', 'option');
          opt.setAttribute('aria-selected', String(idx === selectedIdx));
          const dot = document.createElement('span');
          dot.className = 'todo-tag-dot';
          dot.dataset.tagColor = cand.color;
          const label = document.createElement('span');
          label.textContent = cand.kind === 'create' ? `＋ 新建标签「${cand.name}」` : cand.name;
          opt.append(dot, label);
          opt.addEventListener('mousedown', (e) => {
            e.preventDefault();
            applyCandidate(cand.name);
          });
          dropdown.append(opt);
        });
        positionFloatingPopover(dropdown, input, { matchAnchorWidth: true });
      };

      input.addEventListener('input', () => {
        selectedIdx = 0;
        renderDropdown();
      });
      input.addEventListener('keydown', (e) => {
        if (!dropdown || !currentMatch) return;
        const candidates = getCandidates(currentMatch.query);
        if (!candidates.length) return;
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          selectedIdx = (selectedIdx + 1) % candidates.length;
          renderDropdown();
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          selectedIdx = (selectedIdx - 1 + candidates.length) % candidates.length;
          renderDropdown();
        } else if (e.key === 'Enter' || e.key === 'Tab') {
          e.preventDefault();
          const chosen = candidates[selectedIdx] || candidates[0];
          if (chosen) applyCandidate(chosen.name);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeDropdown();
        }
      });
      input.addEventListener('blur', () => {
        setTimeout(closeDropdown, 120);
      });
    }

    function applyCustomTodos(result, { deferRender = false } = {}) {
      if (!result?.ok || !Array.isArray(result.data)) throw new Error('个人待办读取失败');
      customItems = result.data;
      setWorkspaceTodoReadError('custom', false);
      customItems.forEach(todo => {
        const overrideKey = todo.is_recurring && todo.series_id != null && todo.original_due_date
          ? `recurring:${todo.series_id}:${todo.original_due_date}`
          : `custom:${todo.id}`;
        if (todoDesiredToggleState.has(overrideKey)) {
          todo.done = todoDesiredToggleState.get(overrideKey);
        }
        if (todo.subtasks) {
          todo.subtasks.forEach((subtask, idx) => {
            if (subtask.id == null) {
              subtask.id = idx + 1;
            }
          });
          todo.subtasks = sortSubtasks(todo.subtasks);
        }
      });
      window.customToday = result?.today || getTodayDateString();
      if (!deferRender) renderUnifiedList();
    }

    async function fetchCustomTodos() {
      const revision = customDataRevision;
      const requestId = ++customFetchRequest;
      try {
        const resp = await fetch('/api/custom/todos');
        const result = await resp.json();
        if (revision !== customDataRevision || requestId !== customFetchRequest) return;
        if (!resp.ok) throw new Error(result?.error || '个人待办读取失败');
        applyCustomTodos(result);
      } catch (e) {
        if (revision !== customDataRevision || requestId !== customFetchRequest) return;
        setWorkspaceTodoReadError('custom', true);
        renderUnifiedList();
        console.error('Failed to fetch custom todos:', e);
        window.customToday = window.customToday || getTodayDateString();
      }
    }

    const TODO_SOURCE_ORDER = ['canvas', 'haoke', 'zhixuemeng', 'zhihuishu', 'ketangpai', 'tongjioj', 'project', 'custom'];
    const TODO_PLATFORM_SOURCES = new Set(['canvas', 'haoke', 'zhixuemeng', 'zhihuishu', 'ketangpai', 'tongjioj']);
    let visibleTodoSources = new Set(TODO_SOURCE_ORDER);
    let committedVisibleTodoSources = new Set(TODO_SOURCE_ORDER);
    let todoSourcePreferenceRevision = 0;
    let todoSourcePreferenceSaveTimer = null;
    let todoSourceFilter = 'all';

    function todoSourceIsAvailable(source, counts) {
      if (!TODO_PLATFORM_SOURCES.has(source)) return true;
      const sync = platformSyncs[source];
      return (counts[source] || 0) > 0 || Boolean(sync && sync.connection_state !== 'unconfigured');
    }

    function applyTodoSourcePreferences(result, { deferRender = false } = {}) {
      const status = document.getElementById('todo-source-manager-status');
      if (!result || !Array.isArray(result.visible_todo_sources)) return false;
      visibleTodoSources = new Set(
        result.visible_todo_sources.filter((source) => TODO_SOURCE_ORDER.includes(source))
      );
      committedVisibleTodoSources = new Set(visibleTodoSources);
      if (typeof window.syncCompletedRetentionPreference === 'function') {
        window.syncCompletedRetentionPreference(result.completed_retention_days);
      }
      if (status) status.textContent = '仅控制筛选栏显示，不影响「全部」视图';
      if (!deferRender) {
        renderUnifiedList();
        renderDashboardSyncStatus();
        updateAttentionStatus();
      }
      return true;
    }

    async function loadTodoSourcePreferences() {
      const status = document.getElementById('todo-source-manager-status');
      try {
        const response = await fetch('/api/dashboard/preferences');
        const result = await response.json();
        if (!response.ok || !result.ok || !Array.isArray(result.visible_todo_sources)) {
          throw new Error(result.error || '读取失败');
        }
        applyTodoSourcePreferences(result);
      } catch (error) {
        if (status) status.textContent = '暂时无法读取设置，当前使用默认标签。';
      }
    }

    function persistTodoSourceVisibility() {
      const revision = ++todoSourcePreferenceRevision;
      const status = document.getElementById('todo-source-manager-status');
      if (status) status.textContent = '正在保存…';
      clearTimeout(todoSourcePreferenceSaveTimer);
      todoSourcePreferenceSaveTimer = setTimeout(async () => {
        const requestedSources = TODO_SOURCE_ORDER.filter((item) => visibleTodoSources.has(item));
        try {
          const response = await fetch('/api/dashboard/preferences', {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({visible_todo_sources: requestedSources}),
          });
          const result = await response.json();
          if (!response.ok || !result.ok) throw new Error(result.error || '保存失败');
          if (revision !== todoSourcePreferenceRevision) return;
          visibleTodoSources = new Set(result.visible_todo_sources || requestedSources);
          committedVisibleTodoSources = new Set(visibleTodoSources);
          if (status) status.textContent = '已保存';
          renderUnifiedListNow();
          renderDashboardSyncStatus();
          updateAttentionStatus();
        } catch (error) {
          if (revision !== todoSourcePreferenceRevision) return;
          visibleTodoSources = new Set(committedVisibleTodoSources);
          if (todoSourceFilter !== 'all' && !visibleTodoSources.has(todoSourceFilter)) {
            todoSourceFilter = 'all';
          }
          if (status) status.textContent = '保存失败，已恢复原设置。';
          showUiToast('来源标签保存失败，已恢复原设置', { tone: 'danger' });
          renderUnifiedListNow();
          renderDashboardSyncStatus();
          updateAttentionStatus();
        }
      }, 250);
    }

    function setTodoSourceVisibility(source, visible) {
      if (!TODO_SOURCE_ORDER.includes(source)) return;
      if (visible) visibleTodoSources.add(source);
      else visibleTodoSources.delete(source);
      if (!visible && todoSourceFilter === source) todoSourceFilter = 'all';
      renderUnifiedListNow();
      renderDashboardSyncStatus();
      updateAttentionStatus();
      persistTodoSourceVisibility();
    }

    function resetTodoSourceVisibility() {
      visibleTodoSources = new Set(TODO_SOURCE_ORDER);
      renderUnifiedListNow();
      renderDashboardSyncStatus();
      updateAttentionStatus();
      persistTodoSourceVisibility();
    }

    function syncTodoFilterGlide() {
      const filtersEl = document.getElementById('todo-source-filters');
      const activeBtn = filtersEl?.querySelector('button.f-chip.is-active:not(.hidden)');
      if (filtersEl && activeBtn) {
        if (filtersEl.scrollWidth > filtersEl.clientWidth + 2 && typeof activeBtn.scrollIntoView === 'function') {
          const reduced = Boolean(window.uiMotion?.prefersReducedMotion?.());
          try {
            activeBtn.scrollIntoView({ inline: 'nearest', block: 'nearest', behavior: reduced ? 'auto' : 'smooth' });
          } catch (_) {}
        }
        if (window.uiMotion?.glideIndicator) {
          window.uiMotion.glideIndicator(filtersEl, activeBtn, { indicatorClass: 'ui-glide-pill' });
        }
      }
    }

    let todoItemTypeFilter = 'all';
    const VALID_TODO_ITEM_TYPES = new Set([
      'assignment', 'quiz', 'exam', 'checkin', 'material', 'notice', 'discussion', 'other',
    ]);
    const NON_ASSIGNMENT_ITEM_TYPES = new Set([
      'checkin', 'material', 'notice', 'discussion', 'other',
    ]);

    function normalizeTodoItemType(rawType) {
      const normalized = String(rawType || '').trim().toLowerCase();
      return VALID_TODO_ITEM_TYPES.has(normalized) ? normalized : 'assignment';
    }
    window.normalizeTodoItemType = normalizeTodoItemType;

    function todoItemTypeCategory(item) {
      const normalized = normalizeTodoItemType(item?.item_type);
      return NON_ASSIGNMENT_ITEM_TYPES.has(normalized) ? 'non_assignment' : 'assignment';
    }
    window.todoItemTypeCategory = todoItemTypeCategory;

    function setTodoItemTypeFilter(filterType, { allowToggleOff = false } = {}) {
      const validFilters = new Set(['all', 'assignment', 'non_assignment']);
      let nextFilter = validFilters.has(filterType) ? filterType : 'all';
      if (allowToggleOff && nextFilter !== 'all' && todoItemTypeFilter === nextFilter) {
        nextFilter = 'all';
      }
      todoItemTypeFilter = nextFilter;
      flipTodoList(() => renderUnifiedListNow());
    }
    window.setTodoItemTypeFilter = setTodoItemTypeFilter;

    function resetTodoFilters() {
      todoItemTypeFilter = 'all';
      setTodoSourceFilter('all');
    }
    window.resetTodoFilters = resetTodoFilters;

    const TODO_ITEM_TYPE_LABELS = {
      assignment: '作业/测验',
      non_assignment: '资料/通知/签到',
    };

    function renderTodoTypeFilters(items) {
      const bar = document.getElementById('todo-type-filters');
      if (!bar) return;
      const counts = { all: items.length, assignment: 0, non_assignment: 0 };
      items.forEach((item) => {
        counts[todoItemTypeCategory(item)] += 1;
      });
      bar.dataset.activeType = todoItemTypeFilter;
      bar.querySelectorAll('button[data-todo-item-type]').forEach((button) => {
        const key = button.dataset.todoItemType;
        const countVal = counts[key] || 0;
        const countEl = button.querySelector('.n') || document.getElementById(`type-count-${key}`);
        if (countEl) countEl.textContent = String(countVal);
        const isActive = key === todoItemTypeFilter;
        button.classList.toggle('is-on', isActive);
        button.classList.toggle('is-active', isActive);
        button.classList.toggle('is-empty-count', key !== 'all' && countVal === 0 && !isActive);
        button.setAttribute('aria-pressed', String(isActive));
      });
      const manager = document.getElementById('todo-source-manager');
      const typePill = document.getElementById('todo-manager-type-pill');
      const isNarrowed = todoItemTypeFilter !== 'all';
      if (manager) {
        manager.dataset.hasActiveType = isNarrowed ? 'true' : 'false';
      }
      if (typePill) {
        typePill.textContent = isNarrowed ? (TODO_ITEM_TYPE_LABELS[todoItemTypeFilter] || '') : '';
        typePill.classList.toggle('hidden', !isNarrowed);
      }
    }

    function setTodoSourceFilter(source, { allowToggleOff = false } = {}) {
      let nextSource = source;
      if (allowToggleOff && source !== 'all' && todoTagFilter === null && todoSourceFilter === source) {
        nextSource = 'all';
      }
      todoSourceFilter = nextSource;
      todoTagFilter = null;
      skipAutoComposerTag = false;
      renderComposerTagContext();
      const selectEl = document.getElementById('todo-source-select');
      if (selectEl && selectEl.value !== nextSource) {
        selectEl.value = nextSource;
      }
      flipTodoList(() => renderUnifiedListNow());
    }

    let collapsedTodoGroups = new Set(['completed', 'ignored', 'deferred']);
    function toggleTodoGroup(key) {
      const isCollapsed = !collapsedTodoGroups.has(key);
      if (isCollapsed) {
        collapsedTodoGroups.add(key);
      } else {
        collapsedTodoGroups.delete(key);
      }
      const groupEl = document.querySelector(`#todo-list .todo-group[data-group-key="${CSS.escape(key)}"]`);
      if (!groupEl) return;
      groupEl.classList.toggle('is-collapsed', isCollapsed);
      const heading = groupEl.querySelector('.todo-group-heading');
      if (heading) {
        heading.setAttribute('aria-expanded', String(!isCollapsed));
        heading.title = isCollapsed ? '点击展开' : '点击折叠';
      }
      const collapseEl = groupEl.querySelector('.ui-collapse');
      if (collapseEl) {
        collapseEl.classList.toggle('is-collapsed', isCollapsed);
        if (getComputedStyle(collapseEl).display !== 'grid') {
          const itemsEl = collapseEl.querySelector('.todo-group-items');
          if (itemsEl) itemsEl.style.display = isCollapsed ? 'none' : '';
        }
      }
    }

    let deletingCustomIds = new Set();

    function renderTodoSourceFilters(items) {
      const labels = {
        all: '全部',
        canvas: 'Canvas',
        haoke: '好课',
        zhixuemeng: '智学盟',
        zhihuishu: '智慧树',
        ketangpai: '课堂派',
        tongjioj: '同济OJ',
        project: '项目',
        custom: '自定义',
      };
      // 计数只反映真正进入清单的事项：自定义仅统计未贴标签项，与各自定义标签合计刚好等于全部。
      const counts = { all: items.length, canvas: 0, haoke: 0, zhixuemeng: 0, zhihuishu: 0, ketangpai: 0, tongjioj: 0, project: 0, custom: 0 };
      const tagCounts = new Map();
      items.forEach((item) => {
        const hasTag = item.tagId !== null && item.tagId !== undefined && item.tagId !== '';
        if (hasTag) {
          const tid = Number(item.tagId);
          tagCounts.set(tid, (tagCounts.get(tid) || 0) + 1);
        }
        if (item.source === 'custom') {
          if (!hasTag) counts.custom += 1;
        } else if (counts[item.source] !== undefined) {
          counts[item.source] += 1;
        }
      });
      const displayedSources = new Set(
        TODO_SOURCE_ORDER.filter((source) => todoSourceIsAvailable(source, counts) && visibleTodoSources.has(source))
      );
      if (todoSourceFilter !== 'all' && !displayedSources.has(todoSourceFilter)) todoSourceFilter = 'all';

      const selectEl = document.getElementById('todo-source-select');
      if (selectEl) {
        selectEl.value = todoTagFilter !== null ? 'all' : todoSourceFilter;
        Array.from(selectEl.options).forEach((opt) => {
          const source = opt.value || opt.dataset.todoSource;
          if (labels[source]) {
            opt.textContent = `${labels[source]} (${counts[source] || 0})`;
            const isDisplayed = source === 'all' || displayedSources.has(source);
            opt.hidden = !isDisplayed;
            opt.disabled = !isDisplayed;
          }
        });
      }

      document.querySelectorAll('button[data-todo-source]').forEach((button) => {
        const source = button.dataset.todoSource;
        const countVal = counts[source] || 0;
        button.classList.toggle('hidden', source !== 'all' && !displayedSources.has(source));
        const countSpan = button.querySelector('.n') || document.getElementById('src-count-' + source);
        if (countSpan) {
          countSpan.textContent = String(countVal);
        } else {
          button.textContent = `${labels[source]} (${countVal})`;
        }
        const isActive = todoTagFilter === null && source === todoSourceFilter;
        button.classList.toggle('is-on', isActive);
        button.classList.toggle('is-active', isActive);
        button.classList.toggle('is-empty-count', source !== 'all' && countVal === 0 && !isActive);
        button.setAttribute('aria-pressed', String(isActive));
      });

      let availableCount = 0;
      let hiddenAvailableCount = 0;
      document.querySelectorAll('[data-todo-source-option]').forEach((option) => {
        const source = option.dataset.todoSourceOption;
        const available = todoSourceIsAvailable(source, counts);
        option.classList.toggle('hidden', !available);
        if (available) {
          availableCount += 1;
          if (!visibleTodoSources.has(source)) {
            hiddenAvailableCount += 1;
          }
        }
        const countEl = option.querySelector('[data-todo-source-option-count]');
        if (countEl) {
          countEl.textContent = String(counts[source] || 0);
        }
        const input = option.querySelector('[data-todo-source-visibility]');
        if (input) {
          input.disabled = !available;
          input.checked = visibleTodoSources.has(source);
        }
      });
      const sourceManagerEl = document.getElementById('todo-source-manager');
      if (sourceManagerEl) {
        sourceManagerEl.dataset.hasHidden = hiddenAvailableCount > 0 ? 'true' : 'false';
      }
      const ratioEl = document.getElementById('todo-source-manager-ratio');
      if (ratioEl) {
        ratioEl.textContent = hiddenAvailableCount > 0
          ? `${availableCount - hiddenAvailableCount}/${availableCount}`
          : '';
      }
      const resetVisibilityBtn = document.getElementById('btn-reset-source-visibility');
      if (resetVisibilityBtn) {
        resetVisibilityBtn.classList.toggle('hidden', hiddenAvailableCount === 0);
      }

      renderTodoTagFilters(tagCounts);
      syncTodoFilterGlide();
    }

    const _SHANGHAI_DAY_FMT = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    });
    const _SHANGHAI_HMS_FMT = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Shanghai',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hourCycle: 'h23',
    });

    function parseShanghaiDue(item) {
      if (item?.deadline) {
        const { day, effective_at: effectiveAt, date_only: dateOnly } = item.deadline;
        const effectiveMs = Date.parse(effectiveAt);
        if (day && Number.isFinite(effectiveMs)) return { day, effectiveMs, dateOnly };
      } else if (item?.deadline === null) {
        return { day: '', effectiveMs: null, dateOnly: false };
      }
      const rawTs = item?.due_ts ? String(item.due_ts).trim() : '';
      const rawStr = String(item?.due_str || item?.due_date || '').trim();

      // Pure YYYY-MM-DD in due_ts or due_str without timestamp -> Asia/Shanghai 23:59:59
      if (/^\d{4}-\d{2}-\d{2}$/.test(rawTs)) {
        const effMs = Date.parse(`${rawTs}T23:59:59+08:00`);
        if (!Number.isNaN(effMs)) {
          return { day: rawTs, effectiveMs: effMs, dateOnly: true };
        }
      }
      if (rawTs) {
        const naive = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(rawTs);
        const parsed = new Date(naive ? rawTs.replace(' ', 'T') + '+08:00' : rawTs);
        if (!Number.isNaN(parsed.getTime())) {
          const dateOnly = item.due_date_only === true || /^\d{4}-\d{2}-\d{2}$/.test(rawStr);
          let effMs = parsed.getTime();
          if (dateOnly) {
            const day = _SHANGHAI_DAY_FMT.format(parsed);
            return { day, effectiveMs: Date.parse(`${day}T23:59:59+08:00`), dateOnly: true };
          }
          if (_SHANGHAI_HMS_FMT.format(parsed) === '00:00:00' && parsed.getMilliseconds() === 0) {
            effMs -= 1000;
          }
          const day = _SHANGHAI_DAY_FMT.format(new Date(effMs));
          return { day, effectiveMs: effMs, dateOnly };
        }
      }
      const match = rawStr.match(/^(\d{4}-\d{2}-\d{2})/);
      if (match) {
        const day = match[1];
        const effMs = Date.parse(`${day}T23:59:59+08:00`);
        if (!Number.isNaN(effMs)) {
          return { day, effectiveMs: effMs, dateOnly: true };
        }
      }
      return { day: '', effectiveMs: null, dateOnly: false };
    }

    function todoDueDate(item) {
      // 唯一截止时间来源：锁定 Asia/Shanghai 时区，与 todoDeadlineState 保持一致。
      const { day } = parseShanghaiDue(item);
      if (!day) return null;
      const parsed = new Date(`${day}T00:00:00+08:00`);
      return Number.isNaN(parsed.getTime()) ? null : parsed;
    }

    function todoDeadlineState(item) {
      const today = workspaceTodayISO();
      const { day, effectiveMs } = parseShanghaiDue(item);
      if (!day) return { day: '', effectiveMs, overdue: false };
      const overdue = day < today || (effectiveMs !== null && effectiveMs < Date.now());
      return { day, effectiveMs, overdue };
    }

    function buildTodoGroups(items) {
      const labels = {
        overdue: '已逾期',
        today: '今天',
        next3: '近三天',
        later: '以后',
        nodate: '无日期',
        completed: '已完成',
        ignored: '已忽略',
        deferred: '暂缓与搁置',
      };
      const groups = { overdue: [], today: [], next3: [], later: [], nodate: [], completed: [], ignored: [], deferred: [] };
      const todayStr = getTodayDateString();

      const todayDate = new Date(`${todayStr}T00:00:00+08:00`);
      const tomorrowDate = new Date(todayDate.getTime() + 86400000);
      const tomorrowStr = _SHANGHAI_DAY_FMT.format(tomorrowDate);
      const next3EndDate = new Date(todayDate.getTime() + 3 * 86400000);
      const next3EndStr = _SHANGHAI_DAY_FMT.format(next3EndDate);

      items.forEach((item) => {
        if (item.hidden || item.ignored) { groups.ignored.push(item); return; }
        if (item.done) { groups.completed.push(item); return; }
        if (item.is_deferred) { groups.deferred.push(item); return; }

        // Determine if genuinely overdue:
        // True timestamp deadline before now => overdue; date-only due_date is end-of-day.
        const {day: datePart, overdue: isGenuinelyOverdue} = todoDeadlineState(item);
        item.isGenuinelyOverdue = isGenuinelyOverdue;

        // Genuine overdue priority
        if (isGenuinelyOverdue) {
          item.isGenuinelyOverdue = true;
          groups.overdue.push(item);
          return;
        }

        if (datePart === todayStr || item.manualHighlighted) {
          groups.today.push(item);
          return;
        }
        const targetDate = datePart;
        if (!targetDate) {
          groups.nodate.push(item);
          return;
        }

        if (targetDate >= tomorrowStr && targetDate <= next3EndStr) {
          groups.next3.push(item);
          return;
        }

        if (targetDate > next3EndStr) {
          groups.later.push(item);
          return;
        }

        groups.nodate.push(item);
      });

      const dueOrder = new Map(items.map(item => [item, parseShanghaiDue(item).effectiveMs ?? Infinity]));
      const sortGroup = (arr) => arr.sort((a, b) =>
        (a.done ? 1 : 0) - (b.done ? 1 : 0) ||
        (b.manualHighlighted ? 1 : 0) - (a.manualHighlighted ? 1 : 0) ||
        dueOrder.get(a) - dueOrder.get(b) || a._stableIndex - b._stableIndex
      );
      Object.values(groups).forEach(sortGroup);
      const order = ['overdue', 'today', 'next3', 'later', 'nodate', 'completed', 'ignored', 'deferred'];
      return order
        .filter((k) => groups[k].length)
        .map((k) => ({ key: k, title: labels[k], items: groups[k] }));
    }

    function compactTodoDateLabel(item, today) {
      const deadline = parseShanghaiDue(item);
      let day = deadline.day;
      if (!day) return '未设截止';
      const time = !deadline.dateOnly && deadline.effectiveMs !== null
        ? _SHANGHAI_HMS_FMT.format(deadline.effectiveMs).slice(0, 5) : '';
      const match = day.match(/^(\d{4})-(\d{2})-(\d{2})/);
      if (match) {
        const iso = match[0];
        const offset = Math.round((Date.parse(iso) - Date.parse(today)) / 86400000);
        day = offset === 0 ? '今天' : offset === 1 ? '明天' : offset === -1 ? '昨天'
          : `${match[1] === today.slice(0, 4) ? '' : match[1] + '/'}${Number(match[2])}/${Number(match[3])}`;
      }
      return `截止 ${day}${time ? ' ' + time : ''}`;
    }

    function focusNewTodoComposer() {
      const mobile = window.matchMedia('(max-width: 768px)');
      const composer = document.getElementById('todo-composer');
      const toggle = document.getElementById('mobile-add-toggle');
      if (mobile.matches && composer?.classList.contains('is-collapsed')) {
        toggle?.click();
        return;
      }
      document.getElementById('new-todo-input')?.focus();
    }

    function handleKpiJump(kind) {
      if (kind === 'course') {
        const scheduleCard = document.getElementById('today-schedule-card');
        if (scheduleCard) {
          const behavior = window.uiMotion?.prefersReducedMotion?.() ? 'auto' : 'smooth';
          scheduleCard.scrollIntoView({ behavior, block: 'nearest' });
          window.uiMotion?.pulseArrival?.(scheduleCard);
        }
        return;
      }
      if (todoSourceFilter !== 'all' || todoTagFilter !== null) {
        setTodoSourceFilter('all');
      }
      if (kind === 'due') {
        for (const groupKey of ['overdue', 'today', 'next3']) {
          if (collapsedTodoGroups.has(groupKey)) toggleTodoGroup(groupKey);
        }
        const targetGroup = document.querySelector('#todo-list .todo-group[data-group-key="overdue"], #todo-list .todo-group[data-group-key="today"], #todo-list .todo-group[data-group-key="next3"]');
        if (targetGroup) {
          const behavior = window.uiMotion?.prefersReducedMotion?.() ? 'auto' : 'smooth';
          targetGroup.scrollIntoView({ behavior, block: 'start' });
          window.uiMotion?.pulseArrival?.(targetGroup);
          return;
        }
      }
      const pendingCount = Number(document.getElementById('stat-pending-count')?.textContent || '0');
      if (pendingCount === 0) {
        if (typeof hasUnconfirmedOverviewSources === 'function' && hasUnconfirmedOverviewSources() && typeof openSyncStatus === 'function') {
          openSyncStatus();
          return;
        }
        focusNewTodoComposer();
        return;
      }
      const listCard = document.getElementById('todo-workspace-card');
      const todoList = document.getElementById('todo-list');
      const behavior = window.uiMotion?.prefersReducedMotion?.() ? 'auto' : 'smooth';
      listCard?.scrollIntoView({ behavior, block: 'start' });
      todoList?.scrollTo({ top: 0, behavior });
    }

    function setAnimatedKpiNumber(el, nextValue) {
      if (!el) return;
      if (window.uiMotion?.animateNumber) {
        window.uiMotion.animateNumber(el, nextValue);
      } else {
        el.textContent = String(nextValue);
      }
    }

    function renderUnifiedListNow() {
      const container = document.getElementById('todo-list');
      if (!container) return;
      // Keep the live editor (and its handlers) until the user commits or cancels.
      // Each editor renders again on exit, using the latest fetched data.
      if (container.querySelector('.inline-edit-input, .inline-edit-date-input, .subtask-edit-input')) return;
      const savedScrollTop = container.scrollTop;
      // Background refreshes must not erase a subtask the user is still typing.
      const subtaskDrafts = Array.from(container.querySelectorAll('.subtask-add-row input')).map(input => ({
        id: input.id, value: input.value, focused: input === document.activeElement,
        start: input.selectionStart, end: input.selectionEnd,
      }));

      // Build unified items
      let unified = [];
      const today = getTodayDateString();
      const isItemDeferred = (item) => {
        if (item.done || item.skipped) return false;
        if (item.tracking_state === 'snoozed') return Boolean(item.snooze_until && item.snooze_until > today);
        if (item.tracking_state) return item.tracking_state === 'someday';
        return Boolean(item.is_deferred);
      };
      const platformRows = {
        canvas: ['c'], haoke: ['h'], zhixuemeng: ['z'],
        zhihuishu: ['s', 'zhihuishu'], ketangpai: ['k', 'ketangpai'], tongjioj: ['t', '同济OJ'],
      };
      for (const [source, [prefix, fallbackType]] of Object.entries(platformRows)) {
        const collection = PLATFORM_COLLECTIONS[source];
        const deleted = new Set(collection.getDeleted().map(String));
        const hidden = new Set(collection.getHidden().map(String));
        const highlighted = new Set(collection.getHighlighted().map(String));
        for (const item of collection.getItems()) {
          const key = String(item.id);
          if (deleted.has(key)) continue;
          const isHidden = hidden.has(key);
          const isHighlighted = highlighted.has(key);
          unified.push({
            id: prefix + key,
            source,
            title: item.title,
            course: item.course,
            due_str: item.due_str,
            due_ts: item.due_ts,
            deadline: item.deadline,
            due_date_only: item.due_date_only,
            type: item.type || fallbackType,
            item_type: normalizeTodoItemType(item.item_type),
            url: item.url,
            done: !isHidden && Boolean(item.done),
            hidden: isHidden,
            ignored: isHidden,
            remote_status: item.remote_status || 'unknown',
            unsubmitted_warning: !isHidden && Boolean(item.unsubmitted_warning),
            highlighted: isHighlighted,
            rawId: item.id,
            ref: item.canonical_ref || (key.startsWith(`${source}:`) ? key : `${source}:${key}`),
            manualHighlighted: isHighlighted,
            subtasks: item.subtasks || [],
            disconnected: platformSyncs[source]?.connection_state === 'disconnected',
            tracking_state: item.tracking_state || 'active',
            snooze_until: item.snooze_until || null,
            is_deferred: !isHidden && isItemDeferred(item),
          });
        }
      }

      projectItems.forEach(item => {
        const category = item.project_category || '项目';
        const tagObj = getCustomTagById(item.tag_id);
        const tagName = tagObj?.name || item.tag_name || '';
        const tagColor = tagObj?.color || item.tag_color || '';
        unified.push({
          id: `p${item.todo_id != null ? `todo-${item.todo_id}` : item.id}`,
          source: 'project',
          title: item.title,
          course: item.track_name || item.project_name,
          category: category,
          groupName: item.group_name || '',
          due_str: item.due_date || '',
          due_ts: item.due_date || null,
          deadline: item.deadline,
          type: tagName || category,
          item_type: normalizeTodoItemType(item.item_type),
          url: '',
          done: Boolean(item.done),
          subtasks: item.subtasks || [],
          hidden: false,
          highlighted: Boolean(item.flagged),
          rawId: item.id,
          manualHighlighted: Boolean(item.flagged),
          projectId: item.track_id ?? item.project_id,
          trackId: item.track_id ?? item.project_id,
          trackName: item.track_name || item.project_name || '',
          taskId: item.todo_id ?? item.task_id,
          stepTodoId: item.todo_id,
          projectKind: item.kind,
          isTodayAction: Boolean(item.is_today),
          tagId: item.tag_id ?? null,
          tagName,
          tagColor,
          tracking_state: item.tracking_state || 'active',
          snooze_until: item.snooze_until || null,
          is_deferred: isItemDeferred(item),
          ref: item.canonical_ref || item.alt_ref || item.ref || item.action_ref || `project:${item.project_id}:${item.task_id || item.id}`,
        });
      });

      customItems.forEach(item => {
        if (item.active === false) return;
        const isOverdue = item.due_date && item.due_date < today && !item.done;
        const displayHighlighted = (item.highlighted || isOverdue) && !item.done;
        const isTodayAction = Boolean(item.isTodayAction);
        const deferred = isItemDeferred(item);
        const hasTrack = item.track_id !== null && item.track_id !== undefined && item.track_id !== '';
        // Track steps are admitted via /api/projects/todos (projectItems) when due/highlighted/done;
        // undated/far-future pending steps stay in the right-rail Track card, while deferred steps fold below.
        if (hasTrack && (!deferred || item.done)) {
          return;
        }
        const tagObj = getCustomTagById(item.tag_id);
        const tagName = tagObj?.name || item.tag_name || '';
        const tagColor = tagObj?.color || item.tag_color || '';
        unified.push({
          id: `x${item.id}`,
          source: 'custom',
          title: item.text,
          course: '',
          labels: item.labels || [],
          due_str: item.due_date || '',
          due_ts: item.due_date || null,
          deadline: item.deadline,
          type: tagName || '自定义',
          item_type: normalizeTodoItemType(item.item_type),
          url: '',
          done: item.done,
          hidden: false,
          highlighted: displayHighlighted,
          rawId: item.id,
          manualHighlighted: item.highlighted || false,
          subtasks: item.subtasks || [],
          is_recurring: Boolean(item.is_recurring),
          series_id: item.series_id,
          original_due_date: item.original_due_date,
          repeat_label: item.repeat_label,
          ref: item.canonical_ref || item.ref,
          legacy_ref: item.legacy_ref || null,
          alt_ref: item.alt_ref || null,
          isTodayAction: isTodayAction,
          tagId: item.tag_id ?? null,
          tagName,
          tagColor,
          trackId: hasTrack ? Number(item.track_id) : null,
          trackName: item.track_name || '',
          projectId: hasTrack ? Number(item.track_id) : null,
          tracking_state: item.tracking_state || 'active',
          snooze_until: item.snooze_until || null,
          is_deferred: deferred,
        });
      });

      const seenRefs = new Set();
      const dedupedUnified = [];
      unified.forEach((item) => {
        const todoId = item.stepTodoId ?? (item.source === 'custom' && item.trackId != null ? item.rawId : null);
        const key = todoId != null ? `track-step:${todoId}` : (item.ref || `${item.source}:${item.rawId ?? item.id}`);
        if (seenRefs.has(key)) return;
        seenRefs.add(key);
        dedupedUnified.push(item);
      });
      unified = dedupedUnified;

      // Stable sorting happens inside each requested time group: highlighted
      // tasks never leap across a due-date group, and completed tasks remain
      // at that group's quiet bottom until their normal retention expires.
      unified.forEach((item, index) => { item._stableIndex = index; });

      renderTodoSourceFilters(unified);
      updateStatsBar(unified);
      window.academicChanges?.render(unified);

      // Render compact deadline list on Today overview

      // 侧栏 nav-count 数字：今日总览的未完成待办数
      const overviewCount = unified.filter((it) => !it.done && !it.hidden && !it.is_deferred).length;
      const overviewEl = document.querySelector('[data-nav-count="overview"]');
      if (overviewEl) {
        if (overviewCount > 0) { overviewEl.textContent = overviewCount; overviewEl.hidden = false; }
        else { overviewEl.textContent = ''; overviewEl.hidden = true; }
      }

      const todayStr = getTodayDateString();

      let sourceFilteredItems = unified;
      if (todoTagFilter !== null) {
        sourceFilteredItems = unified.filter((item) => Number(item.tagId) === Number(todoTagFilter));
      } else if (todoSourceFilter === 'custom') {
        sourceFilteredItems = unified.filter((item) => item.source === 'custom' && (item.tagId === null || item.tagId === undefined || item.tagId === ''));
      } else if (todoSourceFilter !== 'all') {
        sourceFilteredItems = unified.filter((item) => item.source === todoSourceFilter || (todoSourceFilter === 'project' && item.trackId != null));
      }

      renderTodoTypeFilters(sourceFilteredItems);

      let filteredItems = sourceFilteredItems;
      if (todoItemTypeFilter !== 'all') {
        filteredItems = sourceFilteredItems.filter((item) => todoItemTypeCategory(item) === todoItemTypeFilter);
      }

      if (filteredItems.length === 0) {
        const isFiltered = todoSourceFilter !== 'all' || todoTagFilter !== null || todoItemTypeFilter !== 'all';
        const hasUnconfirmed = !isFiltered && (
          typeof hasUnconfirmedOverviewSources === 'function'
            ? hasUnconfirmedOverviewSources()
            : workspaceTodoReadErrors.size > 0
        );
        const primaryIssue = hasUnconfirmed && typeof getVisibleSyncIssues === 'function'
          ? (getVisibleSyncIssues({ includeRefreshing: true })[0] || null)
          : null;
        const emptyTitle = hasUnconfirmed
          ? '暂无已确认待办，部分来源尚未更新'
          : (todoItemTypeFilter !== 'all'
            ? '该类型暂无待办事项'
            : (todoTagFilter !== null ? '该标签暂无待办事项' : (isFiltered ? '该来源暂无待办事项' : '没有待办事项')));
        const emptyDesc = hasUnconfirmed
          ? (primaryIssue?.message || (workspaceTodoReadErrors.size > 0 ? '个人待办未同步，已保留本地数据。' : '部分来源尚未完成确认，请查看连接与同步状态。'))
          : (todoItemTypeFilter !== 'all'
            ? '切换类型筛选条件或查看全部待办。'
            : (todoTagFilter !== null
              ? '在上方直接添加新待办会自动归入此标签，或切回全部待办。'
              : (isFiltered ? '切换筛选条件或查看全部待办。' : '写一句话就能记下新待办，连接平台后作业也会自动同步到这里。')));
        const emptyCtaHtml = hasUnconfirmed
          ? '<button type="button" class="ui-button ui-button--primary" id="empty-open-sync-status" onclick="openSyncStatus()">查看连接与同步</button>'
          : (isFiltered
            ? '<button type="button" class="ui-button ui-button--secondary" onclick="resetTodoFilters()">查看全部待办</button>'
            : '<button type="button" class="ui-button ui-button--primary" onclick="focusNewTodoComposer()">添加第一条待办</button>');
        container.innerHTML = `
          <div class="ui-empty empty-state${hasUnconfirmed ? ' is-unconfirmed' : ''}">
            <span class="ui-empty__art" aria-hidden="true">
              <svg class="ui-empty-svg" width="72" height="64" viewBox="0 0 72 64" fill="none" xmlns="http://www.w3.org/2000/svg">
                <circle cx="36" cy="32" r="27" fill="var(--color-empty-halo)" stroke="var(--color-empty-halo-ring)" stroke-width="1"/>
                <path d="M36 14H24a6 6 0 0 0-6 6v24a6 6 0 0 0 6 6h24a6 6 0 0 0 6-6V32" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke)" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" stroke-dasharray="3.5 3"/>
                <circle cx="36" cy="32" r="10.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-stroke-soft)" stroke-width="1.4"/>
                <circle cx="36" cy="32" r="6.5" fill="var(--color-empty-surface)" stroke="var(--color-empty-accent)" stroke-width="1.5"/>
                <path d="M33.2 32.1L35.2 34.1L39.1 29.9" stroke="var(--color-empty-accent)" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
                <path d="M43.4 39.4L51.2 47.2" stroke="var(--color-empty-stroke)" stroke-width="1.5" stroke-linecap="round"/>
                <path d="M52.5 12.5L53.6 15.6L56.7 16.7L53.6 17.8L52.5 20.9L51.4 17.8L48.3 16.7L51.4 15.6Z" fill="var(--color-qidi-gold, #CCAA65)"/>
                <circle cx="23.5" cy="22.5" r="1.4" fill="var(--color-empty-accent-soft)"/>
              </svg>
            </span>
            <strong>${escapeHtml(emptyTitle)}</strong>
            <p>${escapeHtml(emptyDesc)}</p>
            <div class="ui-empty__actions">${emptyCtaHtml}</div>
          </div>`;
        return;
      }


      const renderTodoItem = (item) => {
        const isDismissed = item.done || item.hidden;
        const manualFlag = item.manualHighlighted || false;

        // 颜色只由有效截止时间决定，与来源无关：
        // 已逾期 / 今天标红；3 天内截止标黄；其余不标色。
        let urgencyClass = '';
        if (!isDismissed) {
          const dueDate = todoDueDate(item);
          if (dueDate) {
            const daysLeft = Math.round((dueDate.getTime() - new Date(`${todayStr}T00:00:00+08:00`).getTime()) / 86400000);
            if (daysLeft < 0) {
              urgencyClass = 'urgent is-overdue';
            } else if (daysLeft === 0) {
              urgencyClass = 'urgent is-today';
            } else if (daysLeft <= 3) {
              urgencyClass = 'approaching is-approaching';
            } else {
              urgencyClass = 'remote is-normal';
            }
          } else if (item.isTodayAction) {
            urgencyClass = 'urgent is-today';
          } else {
            urgencyClass = 'remote';
          }
        }

        if (!isDismissed && todoDeadlineState(item).overdue) urgencyClass = 'urgent is-overdue';
        const todoActionSvg = (paths, extraClass = '') =>
          `<svg class="todo-action-icon${extraClass ? ` ${extraClass}` : ''}" viewBox="0 0 24 24" aria-hidden="true">${paths}</svg>`;
        const completeIconHtml = todoActionSvg('<path d="M5 12.5 9.5 17 19 7.5"></path>');
        const undoIconHtml = todoActionSvg('<path d="M9 14 4 9l5-5"></path><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"></path>');
        const flagIcon = manualFlag
          ? todoActionSvg('<path class="todo-action-icon__fill" d="m12 3 2.7 5.6 6.2.9-4.5 4.4 1.1 6.1L12 17l-5.5 3 1-6.1-4.4-4.4 6.2-.9z"></path>')
          : todoActionSvg('<path d="m12 3 2.7 5.6 6.2.9-4.5 4.4 1.1 6.1L12 17l-5.5 3 1-6.1-4.4-4.4 6.2-.9z"></path>');
        const skipIconHtml = todoActionSvg('<path d="M6 6.5 14 12l-8 5.5V6.5Z"></path><path d="M18 6v12"></path>');
        const trashIconHtml = todoActionSvg('<path d="M4 7h16"></path><path d="M9.5 7V5a1.5 1.5 0 0 1 1.5-1.5h2A1.5 1.5 0 0 1 14.5 5v2"></path><path d="M6.5 7l1 12a1.5 1.5 0 0 0 1.5 1.5h6a1.5 1.5 0 0 0 1.5-1.5l1-12"></path><path d="M10 11.5v5"></path><path d="M14 11.5v5"></path>');
        const dismissIconHtml = todoActionSvg('<path d="M5.5 12.5 10 17 18.5 7.5"></path>', 'todo-check-icon');
        const flagTitle = manualFlag ? '取消星标' : '加星标';
        const flagClass = manualFlag ? 'btn-flag active' : 'btn-flag';
        const dismissTitle = (item.hidden || item.ignored) ? '取消忽略' : (item.done ? '取消完成' : '标记完成');
        const dismissAriaLabel = (item.hidden || item.ignored) ? '取消忽略' : (item.done ? '取消完成' : '完成');
        // 只有逾期行保留红底与左侧强调线；今天与近三天只用截止标签的颜色区分，行底色保持正常。
        const uiListStateClass = urgencyClass.includes('is-overdue') ? ' ui-list-item--danger' : '';
        const uiListMutedClass = isDismissed ? ' ui-list-item--muted' : '';

        const detailRef = item.ref || (item.source === 'project'
          ? (item.taskId === null ? `project_due:${item.projectId}` : `project:${item.projectId}:${item.taskId}`)
          : `${item.source}:${item.rawId}`);
        const escapedDetailRef = escapeHtml(detailRef);
        const detailBtnHtml = `<button type="button" class="todo-action-button btn-detail" data-todo-detail="${escapedDetailRef}" title="查看详情与排程" aria-label="查看详情与排程">详情</button>`;

        let flagBtnHtml = '';
        let dismissBtnHtml = '';
        let skipBtnHtml = '';
        let deleteBtnHtml = '';

        if (item.source === 'canvas') {
          flagBtnHtml = `<button type="button" class="todo-action-button ${flagClass}" onclick="toggleHighlight('${item.id}', ${manualFlag})" title="${flagTitle}" aria-label="${flagTitle}" aria-pressed="${manualFlag}">${flagIcon}</button>`;
          dismissBtnHtml = (item.hidden || item.ignored)
            ? `<button type="button" class="btn-dismiss" onclick="togglePlatformHide('canvas', '${escapeHtml(String(item.rawId))}', true)" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`
            : `<button type="button" class="btn-dismiss" onclick="togglePlatformCompletion('canvas', '${escapeHtml(String(item.rawId))}', ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
          deleteBtnHtml = `<button type="button" class="btn-delete" onclick="toggleCanvasDelete('${escapeHtml(String(item.rawId))}')" title="从清单隐藏" aria-label="从清单隐藏">${trashIconHtml}</button>`;
        } else if (item.source === 'haoke') {
          flagBtnHtml = `<button type="button" class="todo-action-button ${flagClass}" onclick="togglePlatformHighlight('haoke', ${JSON.stringify(item.rawId)}, ${manualFlag})" title="${flagTitle}" aria-label="${flagTitle}" aria-pressed="${manualFlag}">${flagIcon}</button>`;
          dismissBtnHtml = (item.hidden || item.ignored)
            ? `<button type="button" class="btn-dismiss" onclick="togglePlatformHide('haoke', ${item.rawId}, true)" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`
            : `<button type="button" class="btn-dismiss" onclick="togglePlatformCompletion('haoke', ${item.rawId}, ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
          deleteBtnHtml = `<button type="button" class="btn-delete" onclick="toggleHaokeDelete(${item.rawId})" title="从清单隐藏" aria-label="从清单隐藏">${trashIconHtml}</button>`;
        } else if (item.source === 'custom') {
          if (item.is_recurring) {
            dismissBtnHtml = `<button type="button" class="btn-dismiss" onclick="toggleRecurringCheck(${item.series_id}, '${escapeHtml(item.original_due_date)}', ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
            if (!item.done) skipBtnHtml = `<button type="button" class="todo-action-button btn-action-skip" onclick="skipRecurringOccurrence(${item.series_id}, '${escapeHtml(item.original_due_date)}')" title="跳过本次" aria-label="跳过本次">${skipIconHtml}</button>`;
            deleteBtnHtml = `<button type="button" class="btn-delete" onclick="deleteRecurringSeries(${item.series_id})" title="删除系列" aria-label="永久删除重复待办系列">${trashIconHtml}</button>`;
          } else {
            const isDeleting = deletingCustomIds.has(item.rawId);
            flagBtnHtml = `<button type="button" class="todo-action-button ${flagClass}" onclick="toggleCustomHighlight(${item.rawId}, ${manualFlag})" title="${flagTitle}" aria-label="${flagTitle}" aria-pressed="${manualFlag}">${flagIcon}</button>`;
            dismissBtnHtml = `<button type="button" class="btn-dismiss" onclick="toggleTodoCheck(${item.rawId}, ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
            deleteBtnHtml = `<button type="button" class="btn-delete" onclick="toggleCustomDelete(${item.rawId})" ${isDeleting ? 'disabled aria-busy="true"' : ''} title="永久删除" aria-label="永久删除">${trashIconHtml}</button>`;
          }
        } else if (item.source === 'zhixuemeng') {
          const zxmId = String(item.rawId);
          flagBtnHtml = `<button type="button" class="todo-action-button ${flagClass}" onclick="togglePlatformHighlight('zhixuemeng', ${JSON.stringify(zxmId)}, ${manualFlag})" title="${flagTitle}" aria-label="${flagTitle}" aria-pressed="${manualFlag}">${flagIcon}</button>`;
          dismissBtnHtml = (item.hidden || item.ignored)
            ? `<button type="button" class="btn-dismiss" onclick="togglePlatformHide('zhixuemeng', '${escapeHtml(zxmId)}', true)" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`
            : `<button type="button" class="btn-dismiss" onclick="togglePlatformCompletion('zhixuemeng', '${escapeHtml(zxmId)}', ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
          deleteBtnHtml = `<button type="button" class="btn-delete" onclick="toggleZhixuemengDelete('${escapeHtml(zxmId)}')" title="从清单隐藏" aria-label="从清单隐藏">${trashIconHtml}</button>`;
        } else if (item.source === 'zhihuishu') {
          flagBtnHtml = `<button type="button" class="todo-action-button ${flagClass}" onclick="togglePlatformHighlight('zhihuishu', ${JSON.stringify(item.rawId)}, ${manualFlag})" title="${flagTitle}" aria-label="${flagTitle}" aria-pressed="${manualFlag}">${flagIcon}</button>`;
          dismissBtnHtml = (item.hidden || item.ignored)
            ? `<button type="button" class="btn-dismiss" onclick="togglePlatformHide('zhihuishu', '${escapeHtml(String(item.rawId))}', true)" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`
            : `<button type="button" class="btn-dismiss" onclick="togglePlatformCompletion('zhihuishu', '${escapeHtml(String(item.rawId))}', ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
          deleteBtnHtml = `<button type="button" class="btn-delete" onclick="toggleZhihuishuDelete('${escapeHtml(String(item.rawId))}')" title="从清单隐藏" aria-label="从清单隐藏">${trashIconHtml}</button>`;
        } else if (item.source === 'ketangpai') {
          flagBtnHtml = `<button type="button" class="todo-action-button ${flagClass}" onclick="togglePlatformHighlight('ketangpai', ${JSON.stringify(item.rawId)}, ${manualFlag})" title="${flagTitle}" aria-label="${flagTitle}" aria-pressed="${manualFlag}">${flagIcon}</button>`;
          dismissBtnHtml = (item.hidden || item.ignored)
            ? `<button type="button" class="btn-dismiss" onclick="togglePlatformHide('ketangpai', '${escapeHtml(String(item.rawId))}', true)" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`
            : `<button type="button" class="btn-dismiss" onclick="togglePlatformCompletion('ketangpai', '${escapeHtml(String(item.rawId))}', ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
          deleteBtnHtml = `<button type="button" class="btn-delete" onclick="toggleKetangpaiDelete('${escapeHtml(String(item.rawId))}')" title="从清单隐藏" aria-label="从清单隐藏">${trashIconHtml}</button>`;
        } else if (item.source === 'tongjioj') {
          flagBtnHtml = `<button type="button" class="todo-action-button ${flagClass}" onclick="togglePlatformHighlight('tongjioj', ${JSON.stringify(item.rawId)}, ${manualFlag})" title="${flagTitle}" aria-label="${flagTitle}" aria-pressed="${manualFlag}">${flagIcon}</button>`;
          dismissBtnHtml = (item.hidden || item.ignored)
            ? `<button type="button" class="btn-dismiss" onclick="togglePlatformHide('tongjioj', '${escapeHtml(String(item.rawId))}', true)" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`
            : `<button type="button" class="btn-dismiss" onclick="togglePlatformCompletion('tongjioj', '${escapeHtml(String(item.rawId))}', ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
          deleteBtnHtml = `<button type="button" class="btn-delete" onclick="toggleTongjiojDelete('${escapeHtml(String(item.rawId))}')" title="从清单隐藏" aria-label="从清单隐藏">${trashIconHtml}</button>`;
        } else if (item.source === 'project') {
          const taskArg = item.taskId === null ? 'null' : item.taskId;
          flagBtnHtml = `<button type="button" class="todo-action-button ${flagClass}" onclick="toggleOverviewProjectFlag(${item.projectId}, ${taskArg}, '${item.projectKind}', ${manualFlag})" title="${flagTitle}" aria-label="${flagTitle}" aria-pressed="${manualFlag}">${flagIcon}</button>`;
          dismissBtnHtml = `<button type="button" class="btn-dismiss" onclick="completeOverviewProjectTodo(${item.projectId}, ${taskArg}, '${item.projectKind}', ${item.done})" title="${dismissTitle}" aria-label="${dismissAriaLabel}">${dismissIconHtml}</button>`;
          deleteBtnHtml = `<button type="button" class="btn-delete" onclick="deleteProjectTodo(${item.projectId}, ${taskArg}, '${item.projectKind}')" title="${item.projectKind === 'project_due' ? '清除项目截止日期' : '永久删除'}" aria-label="${item.projectKind === 'project_due' ? '清除项目截止日期' : '删除'}">${trashIconHtml}</button>`;
        }

        const secondaryActionHtml = flagBtnHtml || skipBtnHtml || '<span class="todo-action-slot-placeholder" aria-hidden="true"></span>';
        const desktopActionsHtml = `${secondaryActionHtml}${detailBtnHtml}${deleteBtnHtml}`;
        const mobileActionsHtml = `${flagBtnHtml}${deleteBtnHtml}${skipBtnHtml}<button type="button" class="ui-button ui-button--secondary" data-mobile-detail="${escapedDetailRef}">详情</button>`;

        const safeUrl = sanitizeExternalUrl(item.url);
        const titleHtml = item.is_recurring
          ? `<button type="button" class="ui-button ui-button--text ui-list-item__title item-title action-title-button" onclick="openActionDetail('${escapeHtml(item.ref)}')">${escapeHtml(item.title)}</button>`
          : (item.source === 'custom'
            ? `<span class="ui-list-item__title item-title item-title-plain editable-title" data-id="${item.rawId}" data-field="text" tabindex="0" role="button" aria-label="编辑待办标题：${escapeHtml(item.title)}" title="点击或按回车编辑标题">${escapeHtml(item.title)}</span>`
            : (item.source === 'project'
              ? `<button type="button" class="ui-button ui-button--text ui-list-item__title item-title action-title-button" onclick="openActionDetail('${escapedDetailRef}')">${escapeHtml(item.title)}</button>`
              : (safeUrl ? `<a class="ui-list-item__title item-title" href="${safeUrl}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</a>` : `<span class="ui-list-item__title item-title item-title-plain">${escapeHtml(item.title)}</span>`)));
        const dueLabel = `<span class="todo-date-desktop">${escapeHtml(item.due_str || '')}</span><span class="todo-date-mobile">${escapeHtml(compactTodoDateLabel(item, todayStr))}</span>`;
        const dueHtml = (item.source === 'custom' && !item.is_recurring)
          ? `<span class="ui-list-item__meta item-due editable-due" data-id="${item.rawId}" data-field="due_date" data-value="${escapeHtml(item.due_str || '')}" tabindex="0" role="button" aria-label="修改截止日期：${escapeHtml(item.due_str || '未设截止')}" title="点击或按回车修改截止日期">${dueLabel}</span>`
          : item.source === 'project'
            ? `<button type="button" class="ui-button ui-button--text ui-list-item__meta item-due project-due-editable" data-project-id="${item.projectId}" data-task-id="${item.taskId === null ? '' : item.taskId}" data-project-kind="${item.projectKind}" data-date-field="due_date" data-date-value="${escapeHtml(item.due_str || '')}" aria-label="修改截止日期" title="修改截止日期">${dueLabel}</button>`
            : `<span class="ui-list-item__meta item-due">${dueLabel}</span>`;

        const srcLabels = { canvas: 'Canvas', haoke: '好课', zhixuemeng: '智学盟', zhihuishu: '智慧树', ketangpai: '课堂派', tongjioj: '同济OJ', project: '主线', custom: '自定义' };
        let tagLabel = srcLabels[item.source] || item.type || '';
        let tagHtml = '';
        if (item.source === 'custom') {
          const targetKind = item.is_recurring ? 'recurring' : 'custom';
          const seriesAttr = item.is_recurring ? ` data-series-id="${item.series_id}"` : '';
          const inlineAttr = ` data-todo-tag-edit="${item.rawId}" data-tag-target-kind="${targetKind}"${seriesAttr} data-tag-id="${item.tagId ?? ''}" tabindex="0" role="button" title="点击选择或管理标签" aria-label="更改标签：${escapeHtml(item.tagName || '自定义')}"`;
          if (item.tagName) {
            tagLabel = item.tagName;
            tagHtml = `<span class="ui-source-tag ui-source-tag--tagged is-editable" data-tag-color="${escapeHtml(item.tagColor || 'indigo')}"${inlineAttr}>${escapeHtml(item.tagName)}</span>`;
          } else {
            tagLabel = '自定义';
            tagHtml = `<span class="ui-source-tag ui-source-tag--custom is-editable"${inlineAttr}>自定义</span>`;
          }
        } else if (item.source === 'project') {
          tagHtml = `<span class="ui-source-tag ui-source-tag--project">${escapeHtml(srcLabels.project)}</span>`;
          if (item.projectKind === 'project_task' && item.tagName) {
            const projTagAttr = ` data-todo-tag-edit="${item.taskId}" data-tag-target-kind="project" data-project-id="${item.projectId}" data-tag-id="${item.tagId ?? ''}" tabindex="0" role="button" title="点击更改标签" aria-label="更改标签：${escapeHtml(item.tagName)}"`;
            tagHtml += `<span class="ui-source-tag ui-source-tag--tagged is-editable" data-tag-color="${escapeHtml(item.tagColor || 'indigo')}"${projTagAttr}>${escapeHtml(item.tagName)}</span>`;
          }
        } else if (tagLabel) {
          tagHtml = `<span class="ui-source-tag ui-source-tag--${item.source}">${escapeHtml(tagLabel)}</span>`;
        }

        const subtasks = item.subtasks || [];
        const supportsSubtasks = ['custom', 'canvas', 'haoke', 'zhixuemeng', 'zhihuishu', 'ketangpai', 'tongjioj'].includes(item.source) && !item.is_recurring;
        const itemKey = todoKey(item.source, item.rawId);
        const isSubtaskExpanded = supportsSubtasks && (expandedTodoKeys.includes(itemKey) || (item.source === 'custom' && expandedCustomTodoIds.includes(item.rawId)));
        const doneSubtasks = subtasks.filter((s) => s.done).length;
        const subtaskCountSuffix = subtasks.length ? `（${doneSubtasks}/${subtasks.length}）` : '';
        const subtaskToggleLabel = (isSubtaskExpanded ? '收起子任务' : '展开子任务') + subtaskCountSuffix;
        const subtaskToggleIcon = isSubtaskExpanded ? '&#x25be;' : '&#x25b8;';
        const subtaskCountPill = (!isSubtaskExpanded && subtasks.length > 0)
          ? `<span class="subtask-count-pill" aria-hidden="true">${doneSubtasks}/${subtasks.length}</span>`
          : '';
        const sourceArg = JSON.stringify(item.source);
        const rawIdArg = JSON.stringify(String(item.rawId));
        const subtaskToggleHtml = supportsSubtasks
          ? `<button type="button" class="subtask-toggle" onclick='toggleSubtasks(${sourceArg}, ${rawIdArg})' title="${subtaskToggleLabel}" aria-label="${subtaskToggleLabel}" aria-expanded="${isSubtaskExpanded}">${subtaskToggleIcon}${subtaskCountPill}</button>`
          : '<span class="subtask-toggle subtask-toggle-placeholder" aria-hidden="true"></span>';
        const mobileActionsOpen = openMobileActionItemId === item.id;


        // 设计稿两行结构：body（上：标题+副标题）+ right（下：来源+截止胶囊+操作）
        // 副标题：课程名 · 类型 · 截止时间
        const metaParts = [];
        if (item.is_recurring) {
          metaParts.push(`↻ 重复待办 · ${escapeHtml(item.repeat_label || '每周')}`);
        } else if (item.course) {
          metaParts.push(item.source === 'project'
            ? `<button type="button" class="project-todo-link" onclick="openTrackDrawer(${item.trackId || item.projectId})">${escapeHtml(item.course)}</button>`
            : escapeHtml(item.course));
        } else if (item.trackName && item.trackId) {
          metaParts.push(`<button type="button" class="project-todo-link" onclick="openTrackDrawer(${item.trackId})">${escapeHtml(item.trackName)}</button>`);
        }
        if (item.groupName) metaParts.push(escapeHtml(item.groupName));
        if (item.type && !item.course && item.type !== tagLabel && item.source !== 'custom') metaParts.push(escapeHtml(item.type));
        if (!item.course && item.labels && item.labels.length) metaParts.push(escapeHtml(item.labels[0]));
        if (item.is_deferred) {
          metaParts.push(item.tracking_state === 'snoozed' && item.snooze_until ? `暂缓至 ${escapeHtml(item.snooze_until)}` : '已搁置');
        }
        const unsubmittedBadgeHtml = (item.done && item.unsubmitted_warning)
          ? '<span class="todo-unsubmitted-warning" title="已在本地勾选完成，但平台尚未识别为已提交，请确认是否漏交">本地已勾 · 平台未交</span>'
          : '';
        const metaText = metaParts.join(' · ');
        const metaHtml = (tagHtml || unsubmittedBadgeHtml || metaText)
          ? `<div class="biz-todo__meta">${tagHtml}${unsubmittedBadgeHtml}${metaText ? `<span class="biz-todo__meta-text">${metaText}</span>` : ''}</div>`
          : '';

        const flipKey = escapeHtml(item.ref || `${item.source}:${item.rawId}`);
        const rowFlipAttr = supportsSubtasks ? '' : ` data-flip-key="${flipKey}"`;
        const mobileBadgeAttrs = item.source === 'custom' && item.tagName
          ? ` class="ui-badge ui-badge--source ui-source--custom ui-badge--tagged" data-tag-color="${escapeHtml(item.tagColor || 'indigo')}"`
          : ` class="ui-badge ui-badge--source ui-source--${item.source} src-${item.source}"`;

        const rowHtml = `
          <div class="ui-list-item ui-list-item--interactive todo-row${uiListStateClass}${uiListMutedClass} ${urgencyClass} ${manualFlag ? 'manual-flagged' : ''} ${isDismissed ? 'dismissed' : ''}"${rowFlipAttr} data-todo-id="${escapeHtml(item.id)}" data-source="${escapeHtml(item.source)}">
            <span class="todo-check-slot">${dismissBtnHtml}</span>
            <div class="biz-todo__body">
              <div class="biz-todo__title">${titleHtml}</div>
              ${metaHtml}
            </div>
            <div class="biz-todo__right">
              <span class="item-source-badge" title="${item.course ? escapeHtml(item.course) : escapeHtml(item.type)}">
                <span${mobileBadgeAttrs}>${escapeHtml(item.type)}</span>
                ${item.disconnected ? '<span class="ui-status ui-status--warning">已断开</span>' : ''}
              </span>
              ${dueHtml}
              <span class="item-subtask-slot">${subtaskToggleHtml}</span>
              <span class="item-desktop-actions">${desktopActionsHtml}</span>
            </div>
            <button type="button" class="ui-icon-button mobile-action-trigger" onclick="toggleMobileActions('${escapeHtml(item.id)}')" aria-label="更多操作" aria-expanded="${mobileActionsOpen}">•••</button>
            <span class="item-mobile-actions ${mobileActionsOpen ? 'open' : ''}">${mobileActionsHtml}</span>
          </div>
        `;

        if (!supportsSubtasks) {
          return rowHtml;
        }

        const panelHtml = isSubtaskExpanded ? renderSubtaskPanel(item.source, item.rawId, subtasks) : '';
        return `
          <div class="todo-row-wrap" data-flip-key="${flipKey}" data-todo-key="${escapeHtml(itemKey)}">
            ${rowHtml}
            <div class="ui-collapse todo-subtask-collapse${isSubtaskExpanded ? '' : ' is-collapsed'}">
              <div class="ui-collapse__inner">${panelHtml}</div>
            </div>
          </div>
        `;
      };

      container.innerHTML = buildTodoGroups(filteredItems).map((group) => {
        const isCollapsed = collapsedTodoGroups.has(group.key);
        return `
        <section class="todo-group ${group.key === 'overdue' ? 'is-overdue' : ''} ${group.key === 'completed' ? 'is-completed' : ''} ${group.key === 'ignored' ? 'is-ignored' : ''} ${isCollapsed ? 'is-collapsed' : ''}" data-group-key="${group.key}">
          <div class="todo-group-heading" onclick="toggleTodoGroup('${group.key}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();toggleTodoGroup('${group.key}');}" role="button" tabindex="0" aria-expanded="${!isCollapsed}" title="${isCollapsed ? '点击展开' : '点击折叠'}">
            <div class="todo-group-heading-left">
              <span class="todo-group-chevron-wrap" aria-hidden="true">
                <svg class="todo-group-chevron" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                  <polyline points="4 6 8 10 12 6"></polyline>
                </svg>
              </span>
              <h3 class="ui-card__title">${escapeHtml(group.title)}</h3>
              <span class="ui-count-pill">${group.items.length}</span>
            </div>
            <div class="todo-group-divider-line" aria-hidden="true"></div>
            ${group.key === 'completed' ? '<button type="button" class="ui-button ui-button--text ui-button--sm todo-group-clear-btn" onclick="event.stopPropagation(); clearCompletedTodos();" onkeydown="event.stopPropagation();" aria-label="清空已完成">清空已完成</button>' : ''}
          </div>
          <div class="ui-collapse${isCollapsed ? ' is-collapsed' : ''}">
            <div class="todo-group-items ui-collapse__inner">${group.items.map(renderTodoItem).join('')}</div>
          </div>
        </section>
        `;
      }).join('');

      // Pre-merge progressive fallback when motion.css (.ui-collapse grid rules) is not loaded yet
      const firstCollapse = container.querySelector('.ui-collapse');
      if (firstCollapse && getComputedStyle(firstCollapse).display !== 'grid') {
        container.querySelectorAll('.ui-collapse.is-collapsed > .ui-collapse__inner').forEach((inner) => {
          inner.style.display = 'none';
        });
      }

      container.scrollTop = savedScrollTop;
      for (const draft of subtaskDrafts) {
        const input = document.getElementById(draft.id);
        if (!input) continue;
        input.value = draft.value;
        if (draft.focused) {
          input.focus({preventScroll: true});
          if (input.type !== 'date' && draft.start !== null) input.setSelectionRange(draft.start, draft.end);
        }
      }

      if (_pendingPulseTodoKey) {
        const pulseTarget = container.querySelector(`[data-flip-key="${CSS.escape(_pendingPulseTodoKey)}"]`);
        _pendingPulseTodoKey = null;
        const pulseRow = pulseTarget?.classList?.contains('todo-row') ? pulseTarget : pulseTarget?.querySelector('.todo-row');
        if (pulseRow) window.uiMotion?.pulseArrival?.(pulseRow);
      }
      if (_pendingFocusSelector) {
        const focusEl = container.querySelector(_pendingFocusSelector);
        _pendingFocusSelector = null;
        focusEl?.focus({ preventScroll: true });
      }

      const projectsEl = document.querySelector('[data-nav-count="projects"]');
      const activeProjectsEl = document.getElementById('active-project-count');
      if (projectsEl && activeProjectsEl) {
        const n = Number(activeProjectsEl.textContent || '0');
        if (n > 0) { projectsEl.textContent = n; projectsEl.hidden = false; }
        else { projectsEl.textContent = ''; projectsEl.hidden = true; }
      }

    }

    let lastStatsPendingCount = 0;
    let lastStatsCompletedCount = 0;
    let lastStatsTodayCount = 0;

    function refreshOverviewPendingStatusHint() {
      const pendingDiffEl = document.getElementById('stat-pending-diff');
      if (!pendingDiffEl) return;
      if (lastStatsPendingCount > 0) {
        pendingDiffEl.textContent = `今日 ${lastStatsTodayCount} 项 · 已完成 ${lastStatsCompletedCount} 项`;
        pendingDiffEl.classList.remove('is-unconfirmed', 'warn');
        pendingDiffEl.removeAttribute('title');
        return;
      }
      const hasUnconfirmed = typeof hasUnconfirmedOverviewSources === 'function'
        ? hasUnconfirmedOverviewSources()
        : (workspaceTodoReadErrors.size > 0);
      const hintText = hasUnconfirmed
        ? '暂无已确认待办，部分来源尚未更新'
        : (lastStatsCompletedCount > 0 ? `全部清零 · 已完成 ${lastStatsCompletedCount} 项` : '全部清零');
      pendingDiffEl.textContent = hintText;
      pendingDiffEl.classList.toggle('is-unconfirmed', hasUnconfirmed);
      pendingDiffEl.classList.toggle('warn', hasUnconfirmed);
      if (hasUnconfirmed) pendingDiffEl.setAttribute('title', hintText);
      else pendingDiffEl.removeAttribute('title');
    }
    window.refreshOverviewPendingStatusHint = refreshOverviewPendingStatusHint;

    function updateStatsBar(unified) {
      const activeItems = unified.filter(item => !item.done && !item.hidden && !item.is_deferred);
      const pending = activeItems.length;
      const completedCount = unified.filter(item => item.done && !item.hidden).length;

      const todayStr = getTodayDateString();
      const now = Date.now();

      let due72h = 0;
      let overdue = 0;
      let todayCount = 0;
      activeItems.forEach(item => {
        const deadline = todoDeadlineState(item);
        if (deadline.overdue) {
          overdue++;
          due72h++;
        } else {
          if (deadline.effectiveMs !== null && deadline.effectiveMs - now <= 72 * 3600000) due72h++;
          if (deadline.day === todayStr || item.manualHighlighted) {
            todayCount++;
          }
        }
      });

      lastStatsPendingCount = pending;
      lastStatsCompletedCount = completedCount;
      lastStatsTodayCount = todayCount;

      // Update Top KPI Cards
      const pendingCountEl = document.getElementById('stat-pending-count');
      const dueCountEl = document.getElementById('stat-due-count');
      const dueOverdueEl = document.getElementById('stat-due-overdue');

      setAnimatedKpiNumber(pendingCountEl, pending);
      refreshOverviewPendingStatusHint();
      setAnimatedKpiNumber(dueCountEl, due72h);
      if (dueOverdueEl) {
        dueOverdueEl.textContent = overdue > 0 ? `含 ${overdue} 项已逾期` : '无逾期事项';
        dueOverdueEl.classList.toggle('warn', overdue > 0);
      }
    }

    const PLATFORM_COLLECTIONS = {
      canvas: {
        getItems: () => canvasItems,
        getDeleted: () => canvasDeletedIds,
        setDeleted: (v) => { canvasDeletedIds = v; },
        getHidden: () => hiddenIds,
        setHidden: (v) => { hiddenIds = v; },
        getHighlighted: () => highlightedIds,
        setHighlighted: (v) => { highlightedIds = v; },
        refresh: () => fetchCanvasTodos(),
      },
      haoke: {
        getItems: () => haokeItems,
        getDeleted: () => haokeDeletedIds,
        setDeleted: (v) => { haokeDeletedIds = v; },
        getHidden: () => haokeHiddenIds,
        setHidden: (v) => { haokeHiddenIds = v; },
        getHighlighted: () => haokeHighlightedIds,
        setHighlighted: (v) => { haokeHighlightedIds = v; },
        refresh: () => fetchHaokeTodos(),
      },
      zhixuemeng: {
        getItems: () => zhixuemengItems,
        getDeleted: () => zhixuemengDeletedIds,
        setDeleted: (v) => { zhixuemengDeletedIds = v; },
        getHidden: () => zhixuemengHiddenIds,
        setHidden: (v) => { zhixuemengHiddenIds = v; },
        getHighlighted: () => zhixuemengHighlightedIds,
        setHighlighted: (v) => { zhixuemengHighlightedIds = v; },
        refresh: () => fetchZhixuemengTodos(),
      },
      zhihuishu: {
        getItems: () => zhihuishuItems,
        getDeleted: () => zhihuishuDeletedIds,
        setDeleted: (v) => { zhihuishuDeletedIds = v; },
        getHidden: () => zhihuishuHiddenIds,
        setHidden: (v) => { zhihuishuHiddenIds = v; },
        getHighlighted: () => zhihuishuHighlightedIds,
        setHighlighted: (v) => { zhihuishuHighlightedIds = v; },
        refresh: () => fetchZhihuishuTodos(),
      },
      ketangpai: {
        getItems: () => ketangpaiItems,
        getDeleted: () => ketangpaiDeletedIds,
        setDeleted: (v) => { ketangpaiDeletedIds = v; },
        getHidden: () => ketangpaiHiddenIds,
        setHidden: (v) => { ketangpaiHiddenIds = v; },
        getHighlighted: () => ketangpaiHighlightedIds,
        setHighlighted: (v) => { ketangpaiHighlightedIds = v; },
        refresh: () => fetchKetangpaiTodos(),
      },
      tongjioj: {
        getItems: () => tongjiojItems,
        getDeleted: () => tongjiojDeletedIds,
        setDeleted: (v) => { tongjiojDeletedIds = v; },
        getHidden: () => tongjiojHiddenIds,
        setHidden: (v) => { tongjiojHiddenIds = v; },
        getHighlighted: () => tongjiojHighlightedIds,
        setHighlighted: (v) => { tongjiojHighlightedIds = v; },
        refresh: () => fetchTongjiojTodos(),
      },
    };

    async function refreshCompletedTodoSurfaces() {
      const tasks = [
        fetchCustomTodos(),
        typeof fetchProjectTodos === 'function' ? fetchProjectTodos() : Promise.resolve(),
      ];
      Object.entries(PLATFORM_COLLECTIONS).forEach(([platform, cfg]) => {
        const configured = typeof isPlatformConfigured === 'function' ? isPlatformConfigured(platform) : false;
        if (configured || (cfg.getItems && cfg.getItems().length > 0)) {
          tasks.push(cfg.refresh());
        }
      });
      await Promise.allSettled(tasks);
      if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
    }
    window.refreshCompletedTodoSurfaces = refreshCompletedTodoSurfaces;

    async function clearCompletedTodos() {
      const plainCustomCount = customItems.filter(
        (t) => t.done && !t.is_recurring && (t.track_id === null || t.track_id === undefined || t.track_id === '')
      ).length;
      const recurringCount = customItems.filter((t) => t.done && t.is_recurring).length;
      const trackCount = projectItems.filter((t) => t.done).length;
      const platformCount = Object.values(PLATFORM_COLLECTIONS).reduce((sum, cfg) => {
        const deleted = new Set(cfg.getDeleted ? cfg.getDeleted() : []);
        const hidden = new Set(cfg.getHidden ? cfg.getHidden() : []);
        const items = cfg.getItems ? cfg.getItems() : [];
        return sum + items.filter((t) => !deleted.has(t.id) && !hidden.has(t.id) && Boolean(t.done)).length;
      }, 0);
      const archiveCount = recurringCount + trackCount + platformCount;
      const totalCount = plainCustomCount + archiveCount;
      if (totalCount === 0) {
        showUiToast('当前没有可清理的已完成任务', { tone: 'info' });
        return;
      }

      const parts = [];
      if (plainCustomCount > 0) parts.push(`永久删除 ${plainCustomCount} 条普通自定义待办`);
      if (archiveCount > 0) parts.push(`从首页隐藏 ${archiveCount} 条主线步骤/重复/平台任务（保留主线进度，且不会重新标为未完成）`);
      const confirmed = await confirmUiAction({
        title: '清空已完成任务',
        message: `将${parts.join('，并')}。确认继续吗？`,
        confirmLabel: '确认清空',
        tone: plainCustomCount > 0 ? 'danger' : 'primary',
      });
      if (!confirmed) return;

      try {
        const result = await dashboardApi.requestJson('/api/todos/completed/clear', {
          method: 'POST',
        });
        await refreshCompletedTodoSurfaces();
        const cleared = Number(result.total_cleared ?? totalCount);
        showUiToast(cleared > 0 ? `已清理 ${cleared} 项已完成任务` : '已完成列表已清空', { tone: 'success' });
      } catch (error) {
        showUiToast(error.message || '清空已完成失败，请稍后重试', { tone: 'danger' });
      }
    }
    window.clearCompletedTodos = clearCompletedTodos;

    function applyPlatformCompletion(action) {
      const source = action?.source;
      if (!source || platformRequests[source] > 0 || platformSyncs[source]?.refreshing) return false;
      const item = PLATFORM_COLLECTIONS[source]?.getItems().find(entry => String(entry.id) === String(action.id));
      if (!item) return false;
      for (const key of ['done', 'remote_status', 'local_completion', 'unsubmitted_warning', 'is_deferred']) {
        item[key] = action[key];
      }
      flipTodoList(() => renderUnifiedListNow());
      return true;
    }

    async function togglePlatformCompletion(platform, id, done) {
      const lockKey = `${platform}:${id}`;
      const cfg = PLATFORM_COLLECTIONS[platform];
      const getItem = () => (cfg?.getItems() || []).find((entry) => String(entry.id) === String(id));
      const item = getItem();
      const targetDone = !done;
      const shortTitle = shortTodoToastTitle(item?.title || '该待办');

      todoDesiredToggleState.set(lockKey, targetDone);
      if (item) item.done = targetDone;
      flipTodoList(() => renderUnifiedListNow());

      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);
      let committedDone = done;

      try {
        while (todoDesiredToggleState.has(lockKey)) {
          const sendDone = todoDesiredToggleState.get(lockKey);
          const response = await fetch(`/api/${platform}/state`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: sendDone ? 'complete' : 'uncomplete', id, return_item: true}),
          });
          const result = await response.json();
          if (!response.ok || !result.ok) throw new Error('state update failed');
          committedDone = result.item?.done ?? sendDone;
          if (todoDesiredToggleState.get(lockKey) !== sendDone) continue;
          if (!applyPlatformCompletion(result.item) && cfg?.refresh) await cfg.refresh();
          if (todoDesiredToggleState.get(lockKey) === sendDone) {
            if (sendDone) {
              showUiToast(`已完成「${shortTitle}」`, {
                tone: 'success',
                actionLabel: '撤销',
                onAction: () => togglePlatformCompletion(platform, id, true),
              });
            } else {
              showUiToast(`已恢复「${shortTitle}」`, { tone: 'info' });
            }
            break;
          }
          const latest = getItem();
          if (latest) {
            latest.done = todoDesiredToggleState.get(lockKey);
            flipTodoList(() => renderUnifiedListNow());
          }
        }
      } catch (error) {
        const latest = getItem();
        if (latest) latest.done = committedDone;
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('状态更新失败，已恢复原状', { tone: 'danger' });
      } finally {
        todoDesiredToggleState.delete(lockKey);
        todoInFlightKeys.delete(lockKey);
      }
    }

    function renderSubtaskPanel(source, todoId, subtasks) {
      if (typeof source === 'number' || (typeof source === 'string' && subtasks === undefined)) {
        subtasks = todoId;
        todoId = source;
        source = 'custom';
      }
      const sourceArg = escapeHtml(JSON.stringify(source));
      const todoIdArg = escapeHtml(JSON.stringify(String(todoId)));
      const rowsHtml = (subtasks || []).map((subtask, idx) => {
        const sid = escapeHtml(JSON.stringify(subtask.id != null ? subtask.id : idx));
        const dueDateVal = subtask.due_date || '';
        const subFlipKey = `sub:${source}:${todoId}:${sid}`;
        return `
        <div class="ui-list-item todo-subtask-row" data-flip-key="${escapeHtml(subFlipKey)}">
          <input type="checkbox" ${subtask.done ? 'checked' : ''} onchange='toggleSubtaskDone(${sourceArg}, ${todoIdArg}, ${sid})' class="ui-checkbox" aria-label="完成子任务：${escapeHtml(subtask.text)}">
          <span class="ui-list-item__title subtask-text ${subtask.done ? 'done' : ''}" title="${escapeHtml(subtask.text)}" tabindex="0" role="button" aria-label="编辑子任务：${escapeHtml(subtask.text)}" onclick='startSubtaskEdit(${sourceArg}, ${todoIdArg}, ${sid}, this)' onkeydown='if(event.key==="Enter"||event.key===" "){event.preventDefault();startSubtaskEdit(${sourceArg}, ${todoIdArg}, ${sid}, this);}'>${escapeHtml(subtask.text)}</span>
          <input type="date" class="ui-control subtask-due-input" value="${escapeHtml(dueDateVal)}" onchange='handleSubtaskDueChange(${sourceArg}, ${todoIdArg}, ${sid}, this.value)' title="截止日期" aria-label="子任务截止日期">
          <button type="button" class="ui-icon-button subtask-delete" onclick='deleteSubtask(${sourceArg}, ${todoIdArg}, ${sid})' title="删除子任务" aria-label="删除子任务">✕</button>
        </div>
      `;
      }).join('');

      return `
        <div class="ui-card ui-card--subtle todo-subtask-panel">
          ${rowsHtml}
          <form class="subtask-add-row subtask-add-form" onsubmit="event.preventDefault(); submitSubtaskAdd(${sourceArg}, ${todoIdArg});">
            <input type="text" class="ui-control subtask-add-input" id="subtask-add-text-${escapeHtml(String(source))}-${escapeHtml(String(todoId))}" name="subtask_title" placeholder="添加子步骤，按 Enter 快速添加..." autocomplete="off" data-lpignore="true" onkeydown='handleSubtaskAddKey(event, ${sourceArg}, ${todoIdArg})'>
            <input type="date" class="ui-control subtask-add-due-input" id="subtask-add-due-${escapeHtml(String(source))}-${escapeHtml(String(todoId))}" name="subtask_due" value="" autocomplete="off" onkeydown='handleSubtaskAddKey(event, ${sourceArg}, ${todoIdArg})' title="截止日期（选填）" aria-label="子任务截止日期">
            <button type="button" class="ui-button ui-button--primary subtask-add-btn" onclick='submitSubtaskAdd(${sourceArg}, ${todoIdArg})' title="添加子任务">添加</button>
          </form>
        </div>
      `;
    }

    function renderSubtaskPanelInPlace(source, todoId) {
      const key = todoKey(source, todoId);
      const wrap = document.querySelector(`#todo-list .todo-row-wrap[data-todo-key="${CSS.escape(key)}"]`);
      const todo = findTodo(source, todoId);
      if (source === 'project' && todo) {
        const panel = document.getElementById('project-action-subtasks');
        if (panel) panel.innerHTML = renderSubtaskPanel(source, todoId, todo.subtasks);
        return;
      }
      if (!wrap || !todo) {
        renderUnifiedListNow();
        return;
      }
      const subtasks = todo.subtasks || [];
      const doneCount = subtasks.filter((s) => s.done).length;
      const isExpanded = expandedTodoKeys.includes(key);
      const toggleBtn = wrap.querySelector('.subtask-toggle');
      if (toggleBtn) {
        const countSuffix = subtasks.length ? `（${doneCount}/${subtasks.length}）` : '';
        const label = (isExpanded ? '收起子任务' : '展开子任务') + countSuffix;
        toggleBtn.title = label;
        toggleBtn.setAttribute('aria-label', label);
        toggleBtn.setAttribute('aria-expanded', String(isExpanded));
        toggleBtn.innerHTML = (isExpanded ? '&#x25be;' : '&#x25b8;')
          + (!isExpanded && subtasks.length > 0 ? `<span class="subtask-count-pill" aria-hidden="true">${doneCount}/${subtasks.length}</span>` : '');
      }
      const inner = wrap.querySelector('.todo-subtask-collapse .ui-collapse__inner');
      if (!inner) return;
      const draftInputs = Array.from(inner.querySelectorAll('.subtask-add-row input')).map((input) => ({
        id: input.id,
        value: input.value,
        focused: input === document.activeElement,
        start: input.selectionStart,
        end: input.selectionEnd,
      }));
      inner.innerHTML = renderSubtaskPanel(source, todoId, subtasks);
      for (const draft of draftInputs) {
        const input = document.getElementById(draft.id);
        if (!input) continue;
        input.value = draft.value;
        if (draft.focused) {
          input.focus({ preventScroll: true });
          if (input.type !== 'date' && draft.start !== null) input.setSelectionRange(draft.start, draft.end);
        }
      }
    }

    async function togglePlatformHighlight(platform, rawId, current) {
      const cfg = PLATFORM_COLLECTIONS[platform];
      if (!cfg) return;
      const lockKey = `${platform}:flag:${rawId}`;
      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);

      const prevHighlighted = [...cfg.getHighlighted()];
      const nextHighlighted = current
        ? prevHighlighted.filter((id) => String(id) !== String(rawId))
        : (prevHighlighted.some((id) => String(id) === String(rawId)) ? prevHighlighted : [...prevHighlighted, rawId]);

      cfg.setHighlighted(nextHighlighted);
      flipTodoList(() => renderUnifiedListNow());

      try {
        const response = await fetch(`/api/${platform}/state`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action: current ? 'unhighlight' : 'highlight', id: rawId }),
        });
        if (!response.ok) throw new Error('flag update failed');
      } catch (error) {
        cfg.setHighlighted(prevHighlighted);
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('标红状态更新失败，已恢复原状', { tone: 'danger' });
      } finally {
        todoInFlightKeys.delete(lockKey);
      }
    }

    async function toggleHighlight(itemId, current) {
      const rawId = String(itemId).startsWith('c') ? String(itemId).substring(1) : itemId;
      await togglePlatformHighlight('canvas', rawId, current);
    }

    async function togglePlatformHide(platform, rawId, current) {
      const cfg = PLATFORM_COLLECTIONS[platform];
      if (!cfg) return;
      const lockKey = `${platform}:hide:${rawId}`;
      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);

      const item = (cfg.getItems() || []).find((entry) => String(entry.id) === String(rawId));
      const shortTitle = shortTodoToastTitle(item?.title || '该事项');
      const prevHidden = [...(cfg.getHidden() || [])];
      const nextHidden = current
        ? prevHidden.filter((id) => String(id) !== String(rawId))
        : (prevHidden.some((id) => String(id) === String(rawId)) ? prevHidden : [...prevHidden, rawId]);
      cfg.setHidden(nextHidden);
      flipTodoList(() => renderUnifiedListNow());

      try {
        const resp = await fetch(`/api/${platform}/state`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action: current ? 'unhide' : 'hide', id: rawId }),
        });
        if (!resp.ok) throw new Error('hide update failed');
        if (!current) {
          showUiToast(`已忽略「${shortTitle}」`, {
            tone: 'neutral',
            actionLabel: '撤销',
            onAction: () => togglePlatformHide(platform, rawId, true),
          });
        } else {
          showUiToast(`已恢复「${shortTitle}」`, { tone: 'info' });
        }
      } catch (error) {
        cfg.setHidden(prevHidden);
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('忽略状态更新失败，已恢复原状', { tone: 'danger' });
      } finally {
        todoInFlightKeys.delete(lockKey);
      }
    }

    async function toggleHide(itemId, current) {
      const rawId = String(itemId).startsWith('c') ? String(itemId).substring(1) : itemId;
      await togglePlatformHide('canvas', rawId, current);
    }

    async function toggleOverviewProjectFlag(projectId, taskId, kind, current) {
      const lockKey = `project:flag:${projectId}:${taskId}`;
      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);

      const matched = projectItems.filter((it) =>
        Number(it.project_id) === Number(projectId) &&
        (kind === 'project_due' ? it.kind === 'project_due' : Number(it.todo_id ?? it.task_id) === Number(taskId))
      );
      const prevFlagged = matched.map((it) => Boolean(it.flagged));
      matched.forEach((it) => { it.flagged = !current; });
      flipTodoList(() => renderUnifiedListNow());

      const url = kind === 'project_due' ? `/api/projects/${projectId}` : projectTodoStepUrl(projectId, taskId);
      const payload = kind === 'project_due' ? { due_highlighted: !current } : { highlighted: !current };
      try {
        const resp = await fetch(url, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok === false) throw new Error(data.error || '标红同步失败');
        if (typeof refreshProjectSurfaces === 'function') await refreshProjectSurfaces();
      } catch (error) {
        matched.forEach((it, idx) => { it.flagged = prevFlagged[idx]; });
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('标红状态同步失败，已恢复原状', { tone: 'danger' });
      } finally {
        todoInFlightKeys.delete(lockKey);
      }
    }

    async function completeOverviewProjectTodo(projectId, taskId, kind, done) {
      if (kind === 'project_due') {
        if (typeof completeProjectTodo === 'function') return completeProjectTodo(projectId, taskId, kind, !done);
        return;
      }
      const lockKey = `project:${projectId}:${taskId}`;
      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);

      const prevItems = [...projectItems];
      const target = projectItems.find((it) => Number(it.project_id) === Number(projectId) && Number(it.todo_id ?? it.task_id) === Number(taskId));
      const shortTitle = shortTodoToastTitle(target?.title || '项目步骤');
      const url = projectTodoStepUrl(projectId, taskId);
      projectItems = projectItems.filter((it) => it !== target);
      flipTodoList(() => renderUnifiedListNow());

      try {
        const resp = await fetch(url, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ done: true }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok === false) throw new Error(data.error || '完成同步失败');
        if (typeof refreshProjectSurfaces === 'function') await refreshProjectSurfaces();
        else if (typeof fetchProjectTodos === 'function') await fetchProjectTodos();
        showUiToast(`已完成「${shortTitle}」`, {
          tone: 'success',
          actionLabel: '撤销',
          onAction: async () => {
            try {
              const undoResp = await fetch(url, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ done: false }),
              });
              if (!undoResp.ok) throw new Error('undo failed');
              if (typeof refreshProjectSurfaces === 'function') await refreshProjectSurfaces();
              else if (typeof fetchProjectTodos === 'function') await fetchProjectTodos();
            } catch (_) {
              showUiToast('撤销失败，请到项目页操作', { tone: 'danger' });
            }
          },
        });
      } catch (error) {
        projectItems = prevItems;
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('任务完成状态同步失败，已恢复', { tone: 'danger' });
      } finally {
        todoInFlightKeys.delete(lockKey);
      }
    }

    // ---- Unified Todos Subtasks & CRUD ----
    function findTodo(source, todoId) {
      if (todoId === undefined) {
        todoId = source;
        source = 'custom';
      }
      const idStr = String(todoId);
      if (source === 'project') {
        const action = workspaceDetail?.action;
        return action?.ref === idStr ? action : null;
      }
      if (source === 'custom') {
        return customItems.find(item => String(item.id) === idStr);
      } else if (source === 'canvas') {
        return canvasItems.find(item => String(item.id) === idStr);
      } else if (source === 'haoke') {
        return haokeItems.find(item => String(item.id) === idStr);
      } else if (source === 'zhixuemeng') {
        return zhixuemengItems.find(item => String(item.id) === idStr);
      } else if (source === 'zhihuishu') {
        return zhihuishuItems.find(item => String(item.id) === idStr);
      } else if (source === 'ketangpai') {
        return ketangpaiItems.find(item => String(item.id) === idStr);
      } else if (source === 'tongjioj') {
        return tongjiojItems.find(item => String(item.id) === idStr);
      }
      return null;
    }

    function findCustomTodo(todoId) {
      return findTodo('custom', todoId);
    }

    function toggleSubtasks(source, todoId) {
      if (todoId === undefined) {
        todoId = source;
        source = 'custom';
      }
      const key = todoKey(source, todoId);
      const isExpanding = !expandedTodoKeys.includes(key);
      if (isExpanding) {
        expandedTodoKeys.push(key);
      } else {
        expandedTodoKeys = expandedTodoKeys.filter(k => k !== key);
      }
      expandedCustomTodoIds = expandedTodoKeys;

      const wrap = document.querySelector(`#todo-list .todo-row-wrap[data-todo-key="${CSS.escape(key)}"]`);
      if (!wrap) return;
      const todo = findTodo(source, todoId);
      const subtasks = todo?.subtasks || [];
      const doneCount = subtasks.filter((s) => s.done).length;
      const countSuffix = subtasks.length ? `（${doneCount}/${subtasks.length}）` : '';
      const toggleBtn = wrap.querySelector('.subtask-toggle');
      if (toggleBtn) {
        const label = (isExpanding ? '收起子任务' : '展开子任务') + countSuffix;
        toggleBtn.title = label;
        toggleBtn.setAttribute('aria-label', label);
        toggleBtn.setAttribute('aria-expanded', String(isExpanding));
        toggleBtn.innerHTML = (isExpanding ? '&#x25be;' : '&#x25b8;')
          + (!isExpanding && subtasks.length > 0 ? `<span class="subtask-count-pill" aria-hidden="true">${doneCount}/${subtasks.length}</span>` : '');
      }
      const collapse = wrap.querySelector('.todo-subtask-collapse');
      const inner = collapse?.querySelector('.ui-collapse__inner');
      if (collapse && inner) {
        if (isExpanding) {
          if (!inner.querySelector('.todo-subtask-panel')) {
            inner.innerHTML = renderSubtaskPanel(source, todoId, subtasks);
          }
          if (getComputedStyle(collapse).display === 'grid') {
            void collapse.offsetHeight;
          } else {
            inner.style.display = '';
          }
          collapse.classList.remove('is-collapsed');
        } else {
          collapse.classList.add('is-collapsed');
          if (getComputedStyle(collapse).display !== 'grid') {
            inner.style.display = 'none';
          }
        }
      }
    }

    function handleSubtaskAddKey(event, source, todoId) {
      if (todoId === undefined) {
        todoId = source;
        source = 'custom';
      }
      if (event.key === 'Enter') {
        event.preventDefault();
        submitSubtaskAdd(source, todoId);
      } else if (event.key === 'Escape') {
        const textInput = document.getElementById(`subtask-add-text-${source}-${todoId}`) || document.getElementById(`subtask-add-text-${todoId}`) || event.target;
        if (textInput) {
          textInput.value = '';
          textInput.blur();
        }
      }
    }

    async function submitSubtaskAdd(source, todoId) {
      if (todoId === undefined) {
        todoId = source;
        source = 'custom';
      }
      const textInput = document.getElementById(`subtask-add-text-${source}-${todoId}`) || document.getElementById(`subtask-add-text-${todoId}`) || document.querySelector('.subtask-add-input');
      const dueInput = document.getElementById(`subtask-add-due-${source}-${todoId}`) || document.getElementById(`subtask-add-due-${todoId}`) || document.querySelector('.subtask-add-due-input');
      if (!textInput) return;
      if (textInput.dataset.submitting === 'true') return;
      const text = textInput.value.trim();
      const dueDate = dueInput ? dueInput.value : '';
      if (!text) return;
      textInput.dataset.submitting = 'true';
      try {
        const saved = await addSubtask(source, todoId, text, dueDate);
        if (saved) {
          const currentInput = document.getElementById(textInput.id);
          const currentDue = dueInput && document.getElementById(dueInput.id);
          if (currentInput?.value.trim() === text) currentInput.value = '';
          if (currentDue?.value === dueDate) currentDue.value = '';
        }
      } finally {
        if (textInput) delete textInput.dataset.submitting;
      }
    }

    async function saveSubtasks(source, todoId, subtasks, { prevSubtasks = null, optimistic = false } = {}) {
      if (subtasks === undefined) {
        subtasks = todoId;
        todoId = source;
        source = 'custom';
      }
      const todo = findTodo(source, todoId);
      const rollbackSubtasks = prevSubtasks || (todo?.subtasks ? todo.subtasks.map((s) => ({ ...s })) : []);
      if (source === 'custom') customDataRevision++;
      if (optimistic && todo) {
        todo.subtasks = subtasks;
        flipSubtasks(source, todoId, () => renderSubtaskPanelInPlace(source, todoId));
      }
      try {
        if (source === 'project') {
          const data = await workspaceWrite('/api/actions/' + encodeURIComponent(todoId), {
            subtasks, expected_updated_at: todo.updated_at,
          });
          const current = findTodo(source, todoId);
          if (current) Object.assign(current, data.action);
          void fetchProjectTodos();
        } else if (source === 'custom') {
          const payload = { subtasks };
          if (todo && todo.updated_at) payload.updated_at = todo.updated_at;
          const resp = await fetch(`/api/custom/todos/${todoId}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
          if (!resp.ok) {
            const errData = await resp.json().catch(() => ({}));
            throw new Error(errData.error || '');
          }
          const data = await resp.json();
          customDataRevision++;
          const current = findTodo(source, todoId);
          if (current) {
            current.subtasks = data.todo?.subtasks || subtasks;
            if (data.todo?.updated_at) current.updated_at = data.todo.updated_at;
          }
        } else {
          const resp = await fetch('/api/external-subtasks', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ source, item_id: String(todoId), subtasks }),
          });
          if (!resp.ok) {
            const errData = await resp.json().catch(() => ({}));
            throw new Error(errData.error || '');
          }
          const data = await resp.json();
          const current = findTodo(source, todoId);
          if (current) current.subtasks = data.subtasks || subtasks;
        }
        if (!optimistic) {
          flipSubtasks(source, todoId, () => renderSubtaskPanelInPlace(source, todoId));
        } else {
          renderSubtaskPanelInPlace(source, todoId);
        }
        return true;
      } catch (e) {
        if (optimistic && todo) {
          todo.subtasks = rollbackSubtasks;
          renderSubtaskPanelInPlace(source, todoId);
        }
        showUiToast(e?.message ? `子任务保存失败：${e.message}` : '子任务保存失败，已恢复原状态', { tone: 'danger' });
        const cfg = PLATFORM_COLLECTIONS[source];
        if (source === 'custom') fetchCustomTodos();
        else if (cfg?.refresh) cfg.refresh();
        return false;
      }
    }

    function saveCustomSubtasks(todoId, subtasks) {
      return saveSubtasks('custom', todoId, subtasks);
    }

    async function addSubtask(source, todoId, text, dueDate) {
      if (dueDate === undefined) {
        dueDate = text;
        text = todoId;
        todoId = source;
        source = 'custom';
      }
      const trimmed = text.trim();
      if (!trimmed) return false;

      const todo = findTodo(source, todoId);
      if (!todo) return false;

      const prevSubtasks = (todo.subtasks || []).map((s) => ({ ...s }));
      const newId = Math.max(0, ...prevSubtasks.map(subtask => subtask.id || 0)) + 1;
      const finalDueDate = (dueDate && String(dueDate).trim()) ? String(dueDate).trim() : null;
      const subtasks = [
        ...prevSubtasks,
        { id: newId, text: trimmed, done: false, due_date: finalDueDate },
      ];
      return await saveSubtasks(source, todoId, sortSubtasks(subtasks), { prevSubtasks });
    }

    async function toggleSubtaskDone(source, todoId, subtaskId) {
      if (subtaskId === undefined) {
        subtaskId = todoId;
        todoId = source;
        source = 'custom';
      }
      const todo = findTodo(source, todoId);
      if (!todo) return;

      const prevSubtasks = (todo.subtasks || []).map((s) => ({ ...s }));
      const sid = Number(subtaskId);
      const subtasks = prevSubtasks.map((subtask, idx) => {
        const id = subtask.id != null ? subtask.id : idx;
        if (id === sid) {
          const newSubtask = { ...subtask, done: !subtask.done };
          if (newSubtask.id == null) {
            newSubtask.id = idx;
          }
          return newSubtask;
        }
        if (subtask.id == null) {
          return { ...subtask, id: idx };
        }
        return subtask;
      });

      await saveSubtasks(source, todoId, sortSubtasks(subtasks), { prevSubtasks, optimistic: true });
    }

    async function deleteSubtask(source, todoId, subtaskId) {
      if (subtaskId === undefined) {
        subtaskId = todoId;
        todoId = source;
        source = 'custom';
      }
      const todo = findTodo(source, todoId);
      if (!todo) return;

      const prevSubtasks = (todo.subtasks || []).map((s) => ({ ...s }));
      const sid = Number(subtaskId);
      const removed = prevSubtasks.find((subtask, idx) => (subtask.id != null ? subtask.id : idx) === sid);
      const subtasks = prevSubtasks.filter((subtask, idx) => {
        const id = subtask.id != null ? subtask.id : idx;
        return id !== sid;
      });
      const ok = await saveSubtasks(source, todoId, sortSubtasks(subtasks), { prevSubtasks, optimistic: true });
      if (ok && removed) {
        showUiToast(`已删除子任务「${shortTodoToastTitle(removed.text)}」`, {
          tone: 'neutral',
          actionLabel: '撤销',
          onAction: () => saveSubtasks(source, todoId, sortSubtasks(prevSubtasks)),
        });
      }
    }

    async function handleSubtaskDueChange(source, todoId, subtaskId, dueDate) {
      if (dueDate === undefined) {
        dueDate = subtaskId;
        subtaskId = todoId;
        todoId = source;
        source = 'custom';
      }
      const todo = findTodo(source, todoId);
      if (!todo) return;

      const prevSubtasks = (todo.subtasks || []).map((s) => ({ ...s }));
      const sid = Number(subtaskId);
      const subtasks = prevSubtasks.map((subtask, idx) => {
        const id = subtask.id != null ? subtask.id : idx;
        return id === sid ? { ...subtask, due_date: dueDate || null } : subtask;
      });
      await saveSubtasks(source, todoId, sortSubtasks(subtasks), { prevSubtasks });
    }

    function startSubtaskEdit(source, todoId, subtaskId, spanEl) {
      if (spanEl === undefined) {
        spanEl = subtaskId;
        subtaskId = todoId;
        todoId = source;
        source = 'custom';
      }
      const todo = findTodo(source, todoId);
      if (!todo) return;

      const sid = Number(subtaskId);
      const subtask = (todo.subtasks || []).find((item, idx) => {
        const id = item.id != null ? item.id : idx;
        return id === sid;
      });
      if (!subtask) return;

      const originalText = subtask.text;
      const input = document.createElement('input');
      input.type = 'text';
      input.className = 'ui-control subtask-edit-input';
      input.value = originalText;
      spanEl.replaceWith(input);
      input.focus();
      input.select();

      let finished = false;
      let restoreFocus = false;

      async function finish(save) {
        if (finished) return;
        finished = true;
        const nextText = input.value.trim();
        input.replaceWith(spanEl);
        if (!save || !nextText || nextText === originalText) {
          if (restoreFocus) spanEl.focus({ preventScroll: true });
          return;
        }

        const prevSubtasks = (todo.subtasks || []).map((s) => ({ ...s }));
        const subtasks = prevSubtasks.map((item, idx) => {
          const id = item.id != null ? item.id : idx;
          return id === sid ? { ...item, text: nextText } : item;
        });
        await saveSubtasks(source, todoId, sortSubtasks(subtasks), { prevSubtasks });
      }

      input.addEventListener('keydown', event => {
        if (event.key === 'Enter') { event.preventDefault(); restoreFocus = true; finish(true); }
        if (event.key === 'Escape') { event.preventDefault(); restoreFocus = true; finish(false); }
      });
      input.addEventListener('blur', () => finish(true));
    }

    let isSubmittingTodo = false;
    let currentTodoRequestId = null;

    function resetTodoRequestId() {
      currentTodoRequestId = null;
      const errEl = document.getElementById('add-todo-error');
      if (errEl) { errEl.textContent = ''; errEl.style.display = 'none'; }
    }

    async function addTodo(e) {
      if (e && e.preventDefault) e.preventDefault();
      if (isSubmittingTodo) return;

      const input = document.getElementById('new-todo-input');
      const dueInput = document.getElementById('new-todo-due');
      const repeatSelect = document.getElementById('new-todo-repeat');
      const submitBtn = document.getElementById('btn-add-todo') || document.querySelector('#add-todo-form button[type="submit"]');
      const errEl = document.getElementById('add-todo-error');

      const text = input ? input.value.trim() : '';
      if (!text) return;

      if (!currentTodoRequestId) {
        currentTodoRequestId = (typeof crypto !== 'undefined' && crypto.randomUUID)
          ? crypto.randomUUID()
          : ('req-' + Date.now() + '-' + Math.random().toString(36).slice(2));
      }

      const hashTags = [];
      const cleanedParts = [];
      text.split(/\s+/).forEach((token) => {
        if (/^#[^\s#]+$/.test(token)) {
          hashTags.push(token.slice(1));
        } else if (token) {
          cleanedParts.push(token);
        }
      });
      const taskText = cleanedParts.join(' ').trim() || text;
      const primaryHashTag = hashTags[0] || '';
      const labels = hashTags.slice(1);

      const repeatVal = repeatSelect ? repeatSelect.value : 'none';
      const inheritedTagId = (!primaryHashTag && todoTagFilter !== null && !skipAutoComposerTag) ? Number(todoTagFilter) : null;
      const origBtnText = submitBtn ? submitBtn.textContent : '添加';

      isSubmittingTodo = true;
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.setAttribute('aria-busy', 'true');
        submitBtn.textContent = '添加中…';
      }
      if (errEl) {
        errEl.textContent = '';
        errEl.style.display = 'none';
      }

      try {
        let resp;
        const headers = {
          'Content-Type': 'application/json',
          'Idempotency-Key': currentTodoRequestId,
        };
        if (repeatVal === 'weekly' || repeatVal === 'biweekly') {
          resp = await fetch('/api/recurring-todos', {
            method: 'POST',
            headers,
            body: JSON.stringify({
              title: taskText,
              first_due_date: dueInput.value || getTodayDateString(),
              interval_weeks: repeatVal === 'weekly' ? 1 : 2,
              details: labels.length ? ('标签: ' + labels.join(', ')) : '',
              ...(primaryHashTag ? { tag: primaryHashTag } : (inheritedTagId !== null ? { tag_id: inheritedTagId } : {})),
              request_id: currentTodoRequestId,
            }),
          });
        } else {
          resp = await fetch('/api/custom/todos', {
            method: 'POST',
            headers,
            body: JSON.stringify({
              text: taskText,
              due_date: dueInput.value,
              labels: labels,
              ...(primaryHashTag ? { tag: primaryHashTag } : (inheritedTagId !== null ? { tag_id: inheritedTagId } : {})),
              request_id: currentTodoRequestId,
            }),
          });
        }

        if (resp.ok) {
          const created = await resp.json().catch(() => ({}));
          if (created?.todo?.ref) {
            _pendingPulseTodoKey = created.todo.ref;
          } else if (created?.todo?.id != null) {
            _pendingPulseTodoKey = `custom:${created.todo.id}`;
          } else if (created?.series?.id != null) {
            _pendingPulseTodoKey = `recurring:${created.series.id}:${dueInput.value || getTodayDateString()}`;
          }
          input.value = '';
          dueInput.value = '';
          delete dueInput.dataset.autoRepeatDefault;
          if (repeatSelect) repeatSelect.value = 'none';
          skipAutoComposerTag = false;
          renderComposerTagContext();
          currentTodoRequestId = null;

          const createdTagId = created?.todo?.tag_id ?? created?.series?.tag_id ?? null;
          const createdTagName = created?.todo?.tag_name || created?.series?.tag_name || primaryHashTag || '';

          document.getElementById('add-todo-form').dispatchEvent(new Event('todo:created'));
          await Promise.all([fetchCustomTags(), fetchCustomTodos()]);

          if (createdTagId != null) {
            const matchesCurrentTag = todoTagFilter !== null && Number(todoTagFilter) === Number(createdTagId);
            if (!matchesCurrentTag && (todoTagFilter !== null || todoSourceFilter !== 'all')) {
              setTodoTagFilter(createdTagId);
              showUiToast(`已归入标签「${createdTagName || getCustomTagById(createdTagId)?.name || ''}」`, { tone: 'info' });
            }
          } else if (todoTagFilter !== null || (todoSourceFilter !== 'all' && todoSourceFilter !== 'custom')) {
            setTodoSourceFilter('all');
            showUiToast('已添加到「自定义」，已切换至全部待办', { tone: 'info' });
          }

          if (!window.matchMedia('(max-width: 768px)').matches) {
            input.focus({ preventScroll: true });
          }
          if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
        } else {
          const err = await resp.json().catch(() => ({}));
          const errMsg = err.error || err.message || ('服务端错误（' + resp.status + '）');
          if (errEl) {
            errEl.textContent = '添加失败：' + errMsg;
            errEl.style.display = 'block';
            window.uiMotion?.nudgeError?.(errEl);
          } else {
            showUiToast('添加失败：' + errMsg, { tone: 'danger' });
          }
        }
      } catch (networkErr) {
        if (errEl) {
          errEl.textContent = '网络连接失败，请检查网络后重试。';
          errEl.style.display = 'block';
          window.uiMotion?.nudgeError?.(errEl);
        } else {
          showUiToast('网络连接失败，请检查网络后重试。', { tone: 'danger' });
        }
      } finally {
        isSubmittingTodo = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.removeAttribute('aria-busy');
          submitBtn.textContent = origBtnText;
        }
      }
    }

    async function toggleTodoCheck(id, done) {
      if (typeof id === 'string' && id.startsWith('recurring_')) {
        const parts = id.split('_');
        const seriesId = parts[1];
        const origDate = parts.slice(2).join('_');
        await toggleRecurringCheck(seriesId, origDate, done);
        return;
      }
      const lockKey = `custom:${id}`;
      const getItem = () => (Array.isArray(customItems) ? customItems.find(t => String(t.id) === String(id)) : null);
      const item = getItem();
      const targetDone = !done;
      const prevDone = Boolean(done);
      const prevCompletedAt = item?.completed_at;
      const wasOverdue = Boolean(item?.due_date && item.due_date < getTodayDateString());
      const shortTitle = shortTodoToastTitle(item?.text || '该待办');

      todoDesiredToggleState.set(lockKey, targetDone);
      if (item) item.done = targetDone;
      flipTodoList(() => renderUnifiedListNow());

      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);

      try {
        while (todoDesiredToggleState.has(lockKey)) {
          const sendDone = todoDesiredToggleState.get(lockKey);
          const currentItem = getItem();
          const payload = { done: sendDone };
          if (currentItem && currentItem.updated_at) payload.expected_updated_at = currentItem.updated_at;
          const resp = await fetch(`/api/custom/todos/${id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
          if (!resp.ok) throw new Error('update failed');
          await fetchCustomTodos();
          if (todoDesiredToggleState.get(lockKey) === sendDone) {
            if (sendDone) {
              showUiToast(`已完成「${shortTitle}」`, {
                tone: 'success',
                actionLabel: '撤销',
                onAction: () => toggleTodoCheck(id, true),
              });
            } else {
              showUiToast(`已恢复「${shortTitle}」`, { tone: 'info' });
            }
            if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
            break;
          }
        }
      } catch (error) {
        const latest = getItem();
        if (latest) {
          latest.done = prevDone;
          latest.completed_at = prevCompletedAt;
        }
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('状态更新失败，已恢复原状', { tone: 'danger' });
      } finally {
        todoDesiredToggleState.delete(lockKey);
        todoInFlightKeys.delete(lockKey);
      }
    }

    async function toggleRecurringCheck(seriesId, origDate, done) {
      const lockKey = `recurring:${seriesId}:${origDate}`;
      const getItem = () => customItems.find((t) => Number(t.series_id) === Number(seriesId) && t.original_due_date === origDate);
      const item = getItem();
      const targetDone = !done;
      const prevDone = Boolean(done);
      const wasOverdue = Boolean(item?.due_date && item.due_date < getTodayDateString());
      const shortTitle = shortTodoToastTitle(item?.text || '重复待办');

      todoDesiredToggleState.set(lockKey, targetDone);
      if (item) item.done = targetDone;
      flipTodoList(() => renderUnifiedListNow());

      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);

      try {
        while (todoDesiredToggleState.has(lockKey)) {
          const sendDone = todoDesiredToggleState.get(lockKey);
          const resp = await fetch(`/api/recurring-todos/${seriesId}/occurrences/${origDate}/complete`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ done: sendDone }),
          });
          if (!resp.ok) throw new Error('recurring complete failed');
          await fetchCustomTodos();
          if (todoDesiredToggleState.get(lockKey) === sendDone) {
            if (sendDone) {
              showUiToast(`已完成「${shortTitle}」`, {
                tone: 'success',
                actionLabel: '撤销',
                onAction: () => toggleRecurringCheck(seriesId, origDate, true),
              });
            } else {
              showUiToast(`已恢复「${shortTitle}」`, { tone: 'info' });
            }
            if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
            break;
          }
        }
      } catch (error) {
        const latest = getItem();
        if (latest) latest.done = prevDone;
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('重复待办更新失败，已恢复原状', { tone: 'danger' });
      } finally {
        todoDesiredToggleState.delete(lockKey);
        todoInFlightKeys.delete(lockKey);
      }
    }

    async function skipRecurringOccurrence(seriesId, origDate) {
      const lockKey = `recurring:${seriesId}:${origDate}`;
      if (todoInFlightKeys.has(lockKey)) return;
      const item = customItems.find((t) => Number(t.series_id) === Number(seriesId) && t.original_due_date === origDate);
      const shortTitle = shortTodoToastTitle(item?.text || '重复待办');
      const prevItems = [...customItems];

      todoInFlightKeys.add(lockKey);
      customItems = customItems.filter((t) => !(Number(t.series_id) === Number(seriesId) && t.original_due_date === origDate));
      flipTodoList(() => renderUnifiedListNow());

      try {
        const resp = await fetch(`/api/recurring-todos/${seriesId}/occurrences/${origDate}/skip`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ skipped: true }),
        });
        if (!resp.ok) throw new Error('skip failed');
        await fetchCustomTodos();
        showUiToast(`已跳过本次「${shortTitle}」`, {
          tone: 'neutral',
          actionLabel: '撤销',
          onAction: async () => {
            try {
              const undoResp = await fetch(`/api/recurring-todos/${seriesId}/occurrences/${origDate}/skip`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ skipped: false }),
              });
              if (!undoResp.ok) throw new Error('unskip failed');
              await fetchCustomTodos();
              if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
            } catch (_) {
              showUiToast('撤销跳过失败，请重试', { tone: 'danger' });
            }
          },
        });
        if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
      } catch (error) {
        customItems = prevItems;
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('跳过本次失败，已恢复原状', { tone: 'danger' });
      } finally {
        todoInFlightKeys.delete(lockKey);
      }
    }

    async function deleteRecurringSeries(seriesId) {
      const item = customItems.find((t) => Number(t.series_id) === Number(seriesId));
      const title = item ? item.text : '此重复待办';
      const confirmed = await confirmUiAction({
        title: '删除重复待办系列',
        message: `确定永久删除「${title}」整个重复系列吗？删除后后续周期将不再生成，此操作不可撤销。`,
        confirmLabel: '永久删除',
        tone: 'danger',
      });
      if (!confirmed) return;

      const lockKey = `recurring-series:${seriesId}`;
      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);
      try {
        const resp = await fetch(`/api/recurring-todos/${seriesId}`, {
          method: 'DELETE',
        });
        if (!resp.ok) throw new Error('delete failed');
        await fetchCustomTodos();
        if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
        showUiToast(`已删除重复待办「${shortTodoToastTitle(title)}」`, { tone: 'info' });
      } catch (error) {
        showUiToast('删除重复待办失败，请重试', { tone: 'danger' });
      } finally {
        todoInFlightKeys.delete(lockKey);
      }
    }

    async function toggleCustomHighlight(id, current) {
      const lockKey = `custom:flag:${id}`;
      if (todoInFlightKeys.has(lockKey)) return;
      const item = Array.isArray(customItems) ? customItems.find(t => String(t.id) === String(id)) : null;
      const prevFlag = Boolean(item?.highlighted);

      todoInFlightKeys.add(lockKey);
      if (item) item.highlighted = !current;
      flipTodoList(() => renderUnifiedListNow());

      const payload = { highlighted: !current };
      if (item && item.updated_at) payload.expected_updated_at = item.updated_at;
      try {
        const resp = await fetch(`/api/custom/todos/${id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        if (!resp.ok) throw new Error('highlight failed');
        fetchCustomTodos();
      } catch (error) {
        if (item) item.highlighted = prevFlag;
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('标红状态更新失败，已恢复原状', { tone: 'danger' });
      } finally {
        todoInFlightKeys.delete(lockKey);
      }
    }

    async function performPlatformDelete(platform, id) {
      const cfg = PLATFORM_COLLECTIONS[platform];
      if (!cfg) return;
      const lockKey = `${platform}:delete:${id}`;
      if (todoInFlightKeys.has(lockKey)) return;
      todoInFlightKeys.add(lockKey);

      const item = (cfg.getItems() || []).find((entry) => String(entry.id) === String(id));
      const shortTitle = shortTodoToastTitle(item?.title || '该事项');
      const prevDeleted = [...cfg.getDeleted()];
      if (!prevDeleted.some((x) => String(x) === String(id))) {
        cfg.setDeleted([...prevDeleted, id]);
      }
      flipTodoList(() => renderUnifiedListNow());

      try {
        const resp = await fetch(`/api/${platform}/state`, {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ action: 'delete', id }),
        });
        if (!resp.ok) throw new Error('delete failed');
        showUiToast(`已从清单隐藏「${shortTitle}」`, {
          tone: 'neutral',
          actionLabel: '撤销',
          onAction: async () => {
            try {
              const undoResp = await fetch(`/api/${platform}/state`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ action: 'undelete', id }),
              });
              if (!undoResp.ok) throw new Error('undelete failed');
              cfg.setDeleted(cfg.getDeleted().filter((x) => String(x) !== String(id)));
              flipTodoList(() => renderUnifiedListNow());
            } catch (_) {
              showUiToast('撤销隐藏失败，可在连接与同步页恢复', { tone: 'danger' });
            }
          },
        });
      } catch (error) {
        cfg.setDeleted(prevDeleted);
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('从清单隐藏失败，已恢复显示', { tone: 'danger' });
      } finally {
        todoInFlightKeys.delete(lockKey);
      }
    }

    function toggleCanvasDelete(id) { return performPlatformDelete('canvas', id); }
    function toggleHaokeDelete(id) { return performPlatformDelete('haoke', id); }
    function toggleZhixuemengDelete(id) { return performPlatformDelete('zhixuemeng', id); }
    function toggleZhihuishuDelete(id) { return performPlatformDelete('zhihuishu', id); }
    function toggleKetangpaiDelete(id) { return performPlatformDelete('ketangpai', id); }
    function toggleTongjiojDelete(id) { return performPlatformDelete('tongjioj', id); }

    async function toggleCustomDelete(id) {
      if (deletingCustomIds.has(id)) return;
      const item = customItems.find(t => t.id === id);
      const title = item ? item.text : '此待办';
      const subtaskCount = item && Array.isArray(item.subtasks) ? item.subtasks.length : 0;
      const subtaskWarning = subtaskCount > 0 ? ` 将同时删除其包含的 ${subtaskCount} 个子任务。` : '';
      const confirmed = await confirmUiAction({
        title: '永久删除待办',
        message: `确定永久删除待办「${title}」吗？${subtaskWarning}此操作不可撤销。`,
        confirmLabel: '永久删除',
        tone: 'danger',
      });
      if (!confirmed) return;

      deletingCustomIds.add(id);
      renderUnifiedListNow();
      try {
        const resp = await fetch(`/api/custom/todos/${id}`, { method: 'DELETE' });
        if (resp.ok) {
          await fetchCustomTodos();
          if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
          if (typeof loadForwardAgenda === 'function') loadForwardAgenda();
          showUiToast(`已删除「${shortTodoToastTitle(title)}」`, { tone: 'info' });
        } else {
          const err = await resp.json().catch(() => ({}));
          const errMsg = err.error || err.message || ('服务端状态 ' + resp.status);
          showUiToast('删除待办失败：' + errMsg, { tone: 'danger' });
        }
      } catch (err) {
        showUiToast('删除待办失败，网络连接异常，请重试。', { tone: 'danger' });
      } finally {
        deletingCustomIds.delete(id);
        renderUnifiedListNow();
      }
    }

    async function saveInlineEdit(id, field, value) {
      customDataRevision++;
      const item = customItems.find(t => t.id === id);
      const prevText = item ? item.text : undefined;
      const prevDue = item ? item.due_date : undefined;
      const prevLabels = item && Array.isArray(item.labels) ? [...item.labels] : [];

      if (item) {
        if (field === 'multi') {
          item.text = value.text;
          item.labels = value.labels;
        } else if (field === 'text') {
          item.text = value;
        } else if (field === 'due_date') {
          item.due_date = value || null;
        } else if (field === 'labels') {
          item.labels = value;
        }
      }
      flipTodoList(() => renderUnifiedListNow());

      const payload = {};
      if (item && item.updated_at) {
        payload.expected_updated_at = item.updated_at;
      }
      if (field === 'multi') {
        payload.text = value.text;
        payload.labels = value.labels;
      } else {
        payload[field] = value;
      }

      try {
        const response = await fetch(`/api/custom/todos/${id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || data.ok === false) {
          throw new Error(data.error || `保存失败（${response.status}）`);
        }
        customDataRevision++;
        const current = findTodo('custom', id);
        if (current && data.todo?.updated_at) {
          current.updated_at = data.todo.updated_at;
        }
        if (typeof notifyCrossTabChange === 'function') notifyCrossTabChange('custom');
        if (typeof refreshWorkspaceSurfaces === 'function') {
          await refreshWorkspaceSurfaces();
        } else {
          await fetchCustomTodos();
          if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
        }
      } catch (err) {
        if (item) {
          item.text = prevText;
          item.due_date = prevDue;
          item.labels = prevLabels;
        }
        flipTodoList(() => renderUnifiedListNow());
        showUiToast('修改未保存：' + (err.message || '网络或服务异常'), { tone: 'danger' });
      }
    }

    function startInlineEdit(spanEl, field) {
      const id = parseInt(spanEl.dataset.id, 10);
      const originalValue = field === 'due_date' ? (spanEl.dataset.value ?? spanEl.textContent.trim()) : spanEl.textContent.trim();

      const input = document.createElement('input');
      input.type = field === 'due_date' ? 'date' : 'text';
      input.className = field === 'due_date' ? 'inline-edit-date-input' : 'inline-edit-input';
      input.value = originalValue || '';

      spanEl.replaceWith(input);
      input.focus();
      if (input.type === 'text') input.select();
      let finished = false;
      let viaKeyboard = false;

      function commit() {
        if (finished) return;
        finished = true;
        const newValue = input.value.trim();
        input.replaceWith(spanEl);
        if (newValue !== originalValue) {
          if (viaKeyboard) {
            _pendingFocusSelector = `[data-id="${id}"][data-field="${field}"]`;
          }
          if (field === 'text') {
            const parts = newValue.split(/\s+(#[^#\s]+)/);
            let taskText = parts[0];
            let labels = [];
            if (parts.length > 1) {
              taskText = parts[0].trim();
              labels = parts.slice(1).map(tag => tag.substring(1)).filter(tag => tag);
            }
            saveInlineEdit(id, 'multi', { text: taskText, labels });
          } else {
            saveInlineEdit(id, field, newValue);
          }
        } else if (viaKeyboard) {
          spanEl.focus({ preventScroll: true });
        }
      }

      function cancel() {
        if (finished) return;
        finished = true;
        input.replaceWith(spanEl);
        if (viaKeyboard) spanEl.focus({ preventScroll: true });
      }

      input.addEventListener('blur', commit);
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); viaKeyboard = true; input.blur(); }
        if (e.key === 'Escape') { e.preventDefault(); viaKeyboard = true; cancel(); }
      });
    }


    function startInlineTagEdit(pillEl) {
      if (!pillEl) return;
      const kind = pillEl.dataset.tagTargetKind || 'custom';
      const rawId = pillEl.dataset.todoTagEdit;
      const currentTagId = pillEl.dataset.tagId ? Number(pillEl.dataset.tagId) : null;
      const target = kind === 'project'
        ? { kind: 'project', projectId: Number(pillEl.dataset.projectId), taskId: Number(rawId), currentTagId }
        : kind === 'recurring'
          ? { kind: 'recurring', seriesId: Number(pillEl.dataset.seriesId), id: rawId, currentTagId }
          : { kind: 'custom', id: Number(rawId), currentTagId };
      if (activeTagPopover && activeTagPopover.anchor === pillEl) {
        closeTagPopover({ restoreFocus: false });
        return;
      }
      openTagPopover(pillEl, target);
    }


(function initializeTodoFeature() {
  const byId = (id) => document.getElementById(id);
  byId('todo-list')?.addEventListener('click', (event) => {
    const mobileDetail = event.target.closest('[data-mobile-detail]');
    if (mobileDetail) { openActionDetail(mobileDetail.dataset.mobileDetail); return; }
    const desktopDetail = event.target.closest('[data-todo-detail]');
    if (desktopDetail) { openActionDetail(desktopDetail.dataset.todoDetail); return; }
  });

  const composer = byId('todo-composer');
  const toggle = byId('mobile-add-toggle');
  const mobile = window.matchMedia('(max-width: 768px)');
  let composerOpen = false;
  function updateComposer() {
    composer?.classList.toggle('is-collapsed', mobile.matches && !composerOpen);
    toggle?.setAttribute('aria-expanded', String(composerOpen));
    if (toggle) toggle.textContent = composerOpen ? '收起' : '＋ 新增';
  }
  toggle?.addEventListener('click', () => {
    composerOpen = !composerOpen;
    updateComposer();
    if (composerOpen) byId('new-todo-input')?.focus();
  });
  composer?.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && mobile.matches) {
      composerOpen = false;
      updateComposer();
      toggle?.focus();
    }
  });
  byId('add-todo-form')?.addEventListener('todo:created', () => {
    if (!mobile.matches) return;
    composerOpen = false;
    updateComposer();
    toggle?.focus({preventScroll: true});
  });
  mobile.addEventListener('change', updateComposer);
  updateComposer();

  byId('add-todo-form')?.addEventListener('submit', addTodo);
  byId('new-todo-input')?.addEventListener('input', () => { if (typeof resetTodoRequestId === 'function') resetTodoRequestId(); });
  byId('new-todo-due')?.addEventListener('change', () => {
    const dueEl = byId('new-todo-due');
    if (dueEl) delete dueEl.dataset.autoRepeatDefault;
    if (typeof resetTodoRequestId === 'function') resetTodoRequestId();
  });
  byId('new-todo-repeat')?.addEventListener('change', () => {
    const repeatEl = byId('new-todo-repeat');
    const dueEl = byId('new-todo-due');
    if (repeatEl && dueEl) {
      if (repeatEl.value !== 'none') {
        if (!dueEl.value) {
          dueEl.value = getTodayDateString();
          dueEl.dataset.autoRepeatDefault = 'true';
        }
      } else if (dueEl.dataset.autoRepeatDefault === 'true') {
        dueEl.value = '';
        delete dueEl.dataset.autoRepeatDefault;
      }
    }
    if (typeof resetTodoRequestId === 'function') resetTodoRequestId();
  });
  setupHashTagAutocomplete();

  byId('btn-refresh')?.addEventListener('click', async () => {
    if (workspaceRefreshing) return;
    workspaceRefreshing = true;
    workspaceRefreshFailed = false;
    renderDashboardSyncStatus();

    const platformFetches = [];
    const canFetchPlatform = (name) => typeof isPlatformConfigured !== 'function' || isPlatformConfigured(name);
    if (typeof fetchCanvasTodos === 'function' && canFetchPlatform('canvas')) platformFetches.push(fetchCanvasTodos(true));
    if (typeof fetchHaokeTodos === 'function' && canFetchPlatform('haoke')) platformFetches.push(fetchHaokeTodos(true));
    if (typeof fetchZhixuemengTodos === 'function' && canFetchPlatform('zhixuemeng')) platformFetches.push(fetchZhixuemengTodos());
    if (typeof fetchZhihuishuTodos === 'function' && canFetchPlatform('zhihuishu')) platformFetches.push(fetchZhihuishuTodos());
    if (typeof fetchKetangpaiTodos === 'function' && canFetchPlatform('ketangpai')) platformFetches.push(fetchKetangpaiTodos());
    if (typeof fetchTongjiojTodos === 'function' && canFetchPlatform('tongjioj')) platformFetches.push(fetchTongjiojTodos('', true));

    try {
      if (typeof refreshWorkspaceSurfaces === 'function') {
        await refreshWorkspaceSurfaces();
      } else {
        const localResults = await Promise.allSettled([
          typeof fetchProjectTodos === 'function' ? fetchProjectTodos() : Promise.resolve(),
          typeof fetchCustomTodos === 'function' ? fetchCustomTodos() : Promise.resolve(),
          typeof loadTodaySchedule === 'function' ? loadTodaySchedule() : Promise.resolve(),
        ]);
        const rejected = localResults.find((r) => r.status === 'rejected');
        if (rejected) throw rejected.reason;
      }
    } catch (_) {
      workspaceRefreshFailed = true;
    } finally {
      workspaceRefreshing = false;
      renderDashboardSyncStatus();
    }

    if (platformFetches.length) {
      const results = await Promise.allSettled(platformFetches);
      if (results.some((r) => r.status === 'rejected')) {
        workspaceRefreshFailed = true;
      }
      renderDashboardSyncStatus();
    }
  });
  byId('list-updated')?.addEventListener('click', openSyncStatus);
  byId('todo-source-select')?.addEventListener('change', (event) => setTodoSourceFilter(event.target.value));
  byId('todo-source-filters')?.addEventListener('click', (event) => {
    const button = event.target.closest('[data-todo-source]');
    if (button) setTodoSourceFilter(button.dataset.todoSource, { allowToggleOff: true });
  });
  byId('todo-type-filters')?.addEventListener('click', (event) => {
    const button = event.target.closest('[data-todo-item-type]');
    if (button) setTodoItemTypeFilter(button.dataset.todoItemType, { allowToggleOff: true });
  });
  byId('btn-add-tag')?.addEventListener('click', (event) => {
    event.stopPropagation();
    const addBtn = byId('btn-add-tag');
    if (activeTagPopover && activeTagPopover.anchor === addBtn) {
      closeTagPopover({ restoreFocus: false });
    } else {
      openTagPopover(addBtn, null);
    }
  });
  byId('todo-source-visibility-options')?.addEventListener('change', (event) => {
    const input = event.target.closest('[data-todo-source-visibility]');
    if (input) setTodoSourceVisibility(input.dataset.todoSourceVisibility, input.checked);
  });
  byId('btn-reset-source-visibility')?.addEventListener('click', (event) => {
    event.preventDefault();
    event.stopPropagation();
    resetTodoSourceVisibility();
  });
  byId('todo-source-manager')?.addEventListener('toggle', () => {
    const manager = byId('todo-source-manager');
    if (manager?.open) {
      closeTagPopover({ restoreFocus: false });
    }
  });
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    const manager = byId('todo-source-manager');
    if (manager?.open) {
      manager.removeAttribute('open');
      manager.querySelector('summary')?.focus({ preventScroll: true });
    }
  });
  document.addEventListener('click', (event) => {
    const manager = byId('todo-source-manager');
    if (manager?.open && !manager.contains(event.target)) manager.removeAttribute('open');
    if (activeTagPopover && !event.target.closest('.todo-tag-popover, [data-todo-tag-edit], #btn-add-tag, .todo-tag-active-edit, dialog')) {
      closeTagPopover({ restoreFocus: false });
    }
    if (openMobileActionItemId && !event.target.closest('.todo-row .item-mobile-actions, .todo-row .mobile-action-trigger, dialog')) {
      closeMobileActions();
    }
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      byId('todo-source-manager')?.removeAttribute('open');
      if (activeTagPopover && !document.querySelector('dialog[open]')) {
        closeTagPopover({ restoreFocus: true });
      }
      if (openMobileActionItemId && !document.querySelector('dialog[open]') && !event.target?.closest?.('dialog')) {
        const insideActions = Boolean(document.activeElement?.closest('.item-mobile-actions'));
        closeMobileActions({ restoreFocus: insideActions });
      }
    }
  });
  byId('todo-list')?.addEventListener('click', (event) => {
    const tagEditEl = event.target.closest('[data-todo-tag-edit]');
    if (tagEditEl) { startInlineTagEdit(tagEditEl); return; }
    const projectDueEl = event.target.closest('.project-due-editable');
    if (projectDueEl) { startProjectTodoDueEdit(projectDueEl); return; }
    const titleEl = event.target.closest('.editable-title');
    if (titleEl) { startInlineEdit(titleEl, 'text'); return; }
    const dueEl = event.target.closest('.editable-due');
    if (dueEl) startInlineEdit(dueEl, 'due_date');
  });
  byId('todo-list')?.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const tagEditEl = event.target.closest('[data-todo-tag-edit]');
    if (tagEditEl) { event.preventDefault(); startInlineTagEdit(tagEditEl); return; }
    const titleEl = event.target.closest('.editable-title');
    if (titleEl) { event.preventDefault(); startInlineEdit(titleEl, 'text'); return; }
    const dueEl = event.target.closest('.editable-due');
    if (dueEl) { event.preventDefault(); startInlineEdit(dueEl, 'due_date'); }
  });
})();
