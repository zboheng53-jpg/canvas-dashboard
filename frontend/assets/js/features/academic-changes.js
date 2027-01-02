/* Reuse the current task rows for titles, visibility and the existing detail dialog. */
window.academicChanges = (() => {
  const api = '/api/dashboard/academic-changes';
  const strip = document.getElementById('academic-changes');
  const dialog = document.getElementById('academic-changes-dialog');
  const list = dialog.querySelector('.academic-changes-list');
  const read = dialog.querySelector('#academic-changes-read');
  const error = dialog.querySelector('[role="alert"]');
  const labels = {
    earlier: '截止提前', later: '截止延后', assigned: '新增截止时间', removed_due: '取消截止时间',
    returned: '变回待交', updated: '内容更新',
  };
  const types = { assignment: '作业', quiz: '测验', exam: '考试', checkin: '签到', material: '资料', notice: '通知', discussion: '讨论' };
  let page;
  let tasks = [];
  let rows = [];
  let receipt;
  let timer;
  let request = 0;

  function dateLabel(value) {
    if (!value) return '';
    const [year, month, day] = value.slice(0, 10).split('-');
    const prefix = year === getShanghaiTodayISO().slice(0, 4) ? '' : year + '年';
    return prefix + Number(month) + '月' + Number(day) + '日' + value.slice(10);
  }

  function render(unified = tasks) {
    tasks = unified;
    const changes = page?.items || [];
    const active = new Map();
    if (changes.length) {
      for (const item of tasks) {
        if (visibleTodoSources.has(item.source) && !item.done && !item.hidden && !item.is_deferred &&
            !item.disconnected && item.remote_status !== 'submitted') active.set(item.ref, item);
      }
    }
    rows = [];
    for (const change of changes) {
      const item = active.get(change.ref);
      if (!item) continue;
      const label = labels[change.kind] || '新增' + (types[item.item_type] || '事项');
      rows.push({ ...change, item, label });
    }
    const top = rows[0];
    strip.hidden = !top && !page?.incomplete;
    if (strip.hidden) return;
    strip.querySelector('.academic-changes-count').textContent = top ? rows.length + ' 项变化' : '学业变化';
    strip.querySelector('.academic-changes-title').textContent = top ? top.item.title : '部分历史记录不可用，请核对待办';
    strip.querySelector('button').setAttribute('aria-label', top
      ? `查看 ${rows.length} 项学业变化，${top.item.title}，${top.label}` : '查看学业变化，部分历史记录不可用');
    const highlight = strip.querySelector('.academic-changes-highlight');
    highlight.textContent = top?.label || '';
    if (top?.after && ['earlier', 'later'].includes(top.kind)) {
      highlight.append(wNode('span', 'academic-changes-time', '至 ' + dateLabel(top.after)));
    }
    highlight.classList.toggle('is-earlier', top?.kind === 'earlier');
  }

  function apply(data) {
    page = data;
    render();
  }

  function refresh() {
    clearTimeout(timer);
    const id = ++request;
    timer = setTimeout(async () => {
      try {
        const data = await workspaceRequest(api);
        if (id === request) apply(data.academic_changes);
      } catch (_) {
        // Keep the last valid result while a platform or the ledger is unavailable.
      }
    }, 250);
  }

  strip.querySelector('button').addEventListener('click', () => {
    // Keep this batch stable even if another sync completes while it is open.
    receipt = { cursor: page.cursor, refs: rows.map(row => row.ref) };
    error.textContent = '';
    list.replaceChildren();
    if (page.incomplete) {
      list.append(wNode('p', 'ui-feedback ui-feedback--warning', '较早的变化记录不完整，请核对当前待办。标为已读后将从本次继续记录。'));
    }
    for (const row of rows) {
      const button = wNode('button', 'ui-button ui-button--change-row');
      button.type = 'button';
      const text = wNode('span', 'academic-change-copy');
      const title = wNode('strong', '', row.item.title);
      const context = [row.item.course, platformLabels[row.item.source]].filter(Boolean).join(' · ');
      text.append(title, wNode('span', 'academic-change-meta', context));
      const change = wNode('span', 'academic-change-description');
      const label = wNode('strong', row.kind === 'earlier' ? 'is-earlier' : '', row.label);
      change.append(label);
      const dates = [row.before, row.after].filter(Boolean).map(dateLabel);
      if (!dates.length && row.kind === 'added') {
        const due = parseShanghaiDue(row.item);
        if (due.day) {
          const time = due.dateOnly ? '' : ' ' + _SHANGHAI_HMS_FMT.format(due.effectiveMs).slice(0, 5);
          dates.push(dateLabel(due.day) + time + ' 截止');
        }
      }
      if (dates.length) change.append(wNode('span', 'academic-change-date', dates.join(' → ')));
      button.append(text, change);
      button.addEventListener('click', () => openActionDetail(row.ref));
      list.append(button);
    }
    for (const issue of getVisibleSyncIssues({ includeRefreshing: true })) {
      const link = wNode('button', 'ui-button ui-button--text academic-changes-issue', issue.message + ' ›');
      link.type = 'button';
      link.addEventListener('click', () => {
        uiDialog.close(dialog);
        switchDashboardView('connections');
        selectConnectionPlatform(issue.platform);
      });
      list.append(link);
    }
    uiDialog.open(dialog);
    list.scrollTop = 0;
  });

  read.addEventListener('click', async () => {
    read.disabled = true;
    const batch = receipt;
    try {
      const data = await workspaceWrite(api, batch, 'POST');
      if (receipt === batch) uiDialog.close(dialog);
      ++request;
      apply(data.academic_changes);
      if (strip.hidden) document.getElementById('btn-refresh')?.focus({ preventScroll: true });
      try { localStorage.setItem('qishu_changes_read', String(Date.now())); } catch (_) {}
    } catch (_) {
      error.textContent = '未能保存已读进度，请刷新后重试';
    } finally {
      read.disabled = false;
    }
  });
  window.addEventListener('storage', event => {
    if (event.key === 'qishu_changes_read') refresh();
  });
  return { apply, refresh, render };
})();
