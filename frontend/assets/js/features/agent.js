/* Agent v2: two-column calm workspace with visible name/permission controls, auto-expanded prompt, and secret copy. */
(() => {
  const manager = document.getElementById('agent-manager-card');
  if (!manager) return;

  const includePersonal = document.getElementById('agent-include-personal');
  const address = document.getElementById('agent-v2-url');
  const guideAddress = document.getElementById('agent-v2-guide-url');
  const tokenField = document.getElementById('agent-token-input');
  const cardPreview = document.getElementById('agent-connect-card-preview');
  const tokenCard = document.getElementById('agent-token-plaintext-card');
  const connectDetails = document.getElementById('agent-connect-details');
  const status = document.getElementById('agent-token-status');
  const copyBtn = document.getElementById('agent-token-copy');
  const copySecretBtn = document.getElementById('agent-token-copy-secret');
  const copyUrlBtn = document.getElementById('agent-url-copy');
  const hideBtn = document.getElementById('agent-token-hide');
  const createBtn = document.getElementById('agent-token-create');
  const nameInput = document.getElementById('agent-token-name-input');
  const modeGroup = document.getElementById('agent-token-mode-group');
  const modeError = document.getElementById('agent-mode-error');
  const feedback = document.getElementById('agent-preferences-feedback');
  const tokensList = document.getElementById('agent-tokens-list');
  const onboardedBadge = document.getElementById('agent-onboarded-badge');
  const resetPrefsBtn = document.getElementById('agent-prefs-reset');
  const syncedBody = document.getElementById('agent-synced-prefs-body');

  async function api(url, method = 'GET', body) {
    const response = await fetch(url, {
      method,
      ...(body !== undefined ? {
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body),
      } : {}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '请求失败');
    return data;
  }

  function formatLeadTime(minutes) {
    if (!minutes || minutes <= 0) return '截止时提醒';
    if (minutes % 1440 === 0) return `提前 ${minutes / 1440} 天提醒`;
    if (minutes % 60 === 0) return `提前 ${minutes / 60} 小时提醒`;
    return `提前 ${minutes} 分钟提醒`;
  }

  function formatTime(iso) {
    if (!iso) return '尚未连上';
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('zh-CN', {hour12: false});
  }

  function showStatus(msg) {
    if (!msg) {
      status.textContent = '';
      status.classList.add('hidden');
      return;
    }
    status.textContent = msg;
    status.classList.remove('hidden');
  }

  function flashButtonLabel(button, copiedText) {
    if (!button) return;
    if (!button.dataset.defaultLabel) {
      button.dataset.defaultLabel = button.textContent;
    }
    button.textContent = copiedText;
    window.clearTimeout(button._copyResetTimer);
    button._copyResetTimer = window.setTimeout(() => {
      button.textContent = button.dataset.defaultLabel || button.textContent;
    }, 1800);
  }

  async function writeClipboard(value) {
    if (!value) return false;
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      return false;
    }
  }

  function renderSyncedPrefs(prefs) {
    syncedBody.replaceChildren();
    if (!prefs.onboarded) {
      onboardedBadge.className = 'ui-tag ui-tag--neutral';
      onboardedBadge.textContent = '等待沟通';
      resetPrefsBtn.classList.add('hidden');
      const p = document.createElement('p');
      p.className = 'agent-calm-empty';
      p.textContent = '连上后，AI 会主动向你了解本学期重点关注的课程与作息免打扰时段，聊完会自动记在这里，不用手动填写。';
      syncedBody.append(p);
      return;
    }

    onboardedBadge.className = 'ui-tag ui-tag--success';
    onboardedBadge.textContent = '已同步';
    resetPrefsBtn.classList.remove('hidden');

    const reminderText = prefs.briefing_time
      ? `${formatLeadTime(prefs.reminder_minutes)} · 每天 ${prefs.briefing_time}`
      : formatLeadTime(prefs.reminder_minutes);
    const rows = [
      ['提醒节奏', reminderText],
      ['免打扰', `${prefs.quiet_start} – ${prefs.quiet_end}`],
    ];
    if (prefs.poll_interval_minutes || prefs.notify_channels) {
      const pollText = prefs.poll_interval_minutes ? `每 ${prefs.poll_interval_minutes} 分钟看一眼` : '按助手默认检查';
      const chanText = prefs.notify_channels ? ` · ${prefs.notify_channels}` : '';
      rows.push(['检查与通知', `${pollText}${chanText}`]);
    }
    const priorities = prefs.course_priorities || {};
    const high = Object.entries(priorities).filter(([, v]) => v === 'high').map(([k]) => k);
    if (high.length) rows.push(['重点课程', high.join('、')]);
    if (prefs.habit) rows.push(['个人习惯', prefs.habit]);

    const dl = document.createElement('dl');
    dl.className = 'agent-synced-prefs-dl';
    for (const [label, value] of rows) {
      const row = document.createElement('div');
      row.className = 'agent-synced-prefs-row';
      const dt = document.createElement('dt');
      dt.textContent = label;
      const dd = document.createElement('dd');
      dd.textContent = value;
      row.append(dt, dd);
      dl.append(row);
    }
    syncedBody.append(dl);
  }

  function renderTokens(tokens) {
    tokensList.replaceChildren();
    if (!tokens || !tokens.length) {
      const empty = document.createElement('p');
      empty.className = 'agent-calm-empty';
      empty.textContent = '还没有已创建的 AI 链接。在左侧填写连接名称并选好权限，点击「生成并复制，发给 AI」，就会在这里看到并管理每个连接。';
      tokensList.append(empty);
      return;
    }

    for (const token of tokens) {
      const item = document.createElement('div');
      item.className = 'agent-token-item';

      const content = document.createElement('div');
      content.className = 'agent-token-item-content';

      const header = document.createElement('div');
      header.className = 'agent-token-item-header';

      const title = document.createElement('strong');
      title.textContent = token.name || '学习连接';
      header.append(title);

      const rawTier = token.tier || token.mode || 'read';
      const tierBadge = rawTier === 'full_collaborate'
        ? { label: '全协作', cls: 'ui-tag ui-tag--success' }
        : (rawTier === 'academic_collaborate' || rawTier === 'collaborate')
          ? { label: '学业轻协作', cls: 'ui-tag ui-tag--accent' }
          : { label: '仅查看', cls: 'ui-tag ui-tag--neutral' };
      const modeTag = document.createElement('span');
      modeTag.className = tierBadge.cls;
      modeTag.textContent = tierBadge.label;
      header.append(modeTag);

      const stateTag = document.createElement('span');
      stateTag.className = token.verified_at ? 'ui-tag ui-tag--success' : 'ui-tag ui-tag--warning';
      stateTag.textContent = token.verified_at ? '已连接' : '等待发给 AI';
      header.append(stateTag);

      const meta = document.createElement('div');
      meta.className = 'agent-token-item-meta';
      meta.textContent = token.verified_at
        ? `最近活跃：${formatTime(token.last_used_at)}`
        : `创建于 ${formatTime(token.created_at)}`;

      content.append(header, meta);

      const revoke = document.createElement('button');
      revoke.type = 'button';
      revoke.className = 'ui-button ui-button--danger agent-token-revoke-btn';
      revoke.textContent = '断开';
      revoke.onclick = async () => {
        revoke.disabled = true;
        try {
          await api('/api/agent/token-v2?id=' + encodeURIComponent(token.id), 'DELETE');
          clearPlaintext();
          await window.loadAgentSettings();
          window.uiToast?.show(`已断开「${token.name || '学习连接'}」`, {tone: 'info'});
        } catch (error) {
          showStatus(error.message);
          revoke.disabled = false;
        }
      };

      item.append(content, revoke);
      tokensList.append(item);
    }
  }

  function draw(data) {
    const prefs = data.preferences || {};
    if (includePersonal) includePersonal.checked = Boolean(prefs.include_personal);
    if (address) address.value = data.url || '';
    if (guideAddress) guideAddress.value = data.guide_url || '';
    renderSyncedPrefs(prefs);
    renderTokens(data.tokens || []);
  }

  function clearPlaintext() {
    if (tokenField) tokenField.value = '';
    if (cardPreview) cardPreview.value = '';
    if (connectDetails) connectDetails.open = false;
    tokenCard.classList.add('hidden');
  }

  async function copyConnectCard(silent = false) {
    if (!cardPreview.value) return false;
    const copied = await writeClipboard(cardPreview.value);
    if (connectDetails) connectDetails.open = true;
    if (!silent) {
      window.uiToast?.show(
        copied ? '已复制，直接粘贴发给你的 AI 助手即可' : '提示词已展开，请从下方框内手动全选复制',
        {tone: copied ? 'success' : 'info'},
      );
    }
    return copied;
  }

  window.loadAgentSettings = async () => {
    try {
      draw(await api('/api/agent/settings-v2'));
    } catch (error) {
      showStatus(error.message);
    }
  };

  includePersonal?.addEventListener('change', async () => {
    includePersonal.disabled = true;
    try {
      draw(await api('/api/agent/settings-v2', 'PUT', {include_personal: includePersonal.checked}));
      feedback.textContent = includePersonal.checked
        ? '已开启：仅查看 / 学业轻协作连接可只读查看你的网页手记'
        : '已关闭：仅查看 / 学业轻协作连接只看学校课表与作业';
      feedback.className = 'ui-feedback ui-feedback--success';
      feedback.classList.remove('hidden');
    } catch (error) {
      includePersonal.checked = !includePersonal.checked;
      feedback.textContent = error.message;
      feedback.className = 'ui-feedback ui-feedback--danger';
      feedback.classList.remove('hidden');
    } finally {
      includePersonal.disabled = false;
    }
  });

  resetPrefsBtn?.addEventListener('click', async () => {
    resetPrefsBtn.disabled = true;
    try {
      await api('/api/agent/preferences-v2', 'DELETE');
      await window.loadAgentSettings();
      window.uiToast?.show('已清空习惯，下次聊天时 AI 会重新问你', {tone: 'info'});
    } catch (error) {
      showStatus(error.message);
    } finally {
      resetPrefsBtn.disabled = false;
    }
  });

  function selectedMode() {
    return manager.querySelector('input[name="agent-token-mode"]:checked')?.value || '';
  }

  function clearModeError() {
    modeGroup?.classList.remove('is-error');
    if (modeError) {
      modeError.textContent = '';
      modeError.classList.add('hidden');
    }
  }

  manager.querySelectorAll('input[name="agent-token-mode"]').forEach((input) => {
    input.addEventListener('change', clearModeError);
  });

  createBtn.addEventListener('click', async () => {
    const mode = selectedMode();
    if (!mode) {
      modeGroup?.classList.add('is-error');
      if (modeError) {
        modeError.textContent = '请先在上方「允许 AI 做什么」中选择本次连接的权限范围';
        modeError.classList.remove('hidden');
      }
      document.getElementById('agent-mode-read')?.focus();
      return;
    }
    clearModeError();
    createBtn.disabled = true;
    showStatus('');
    try {
      const data = await api('/api/agent/token-v2', 'POST', {
        name: (nameInput?.value || '').trim() || '学习连接',
        mode,
      });
      if (address) address.value = data.url;
      if (guideAddress) guideAddress.value = data.guide_url;
      if (tokenField) tokenField.value = data.token;
      if (cardPreview) cardPreview.value = data.connect_card;
      tokenCard.classList.remove('hidden');
      const copied = await copyConnectCard(true);
      await window.loadAgentSettings();
      window.uiToast?.show(
        copied ? '已生成并复制，提示词与密钥已展开' : '已生成，可直接从下方复制提示词或密钥',
        {tone: 'success'},
      );
    } catch (error) {
      showStatus(error.message);
    } finally {
      createBtn.disabled = false;
    }
  });

  copyBtn?.addEventListener('click', () => copyConnectCard(false));

  copySecretBtn?.addEventListener('click', async () => {
    if (!tokenField?.value) return;
    const copied = await writeClipboard(tokenField.value);
    if (copied) {
      flashButtonLabel(copySecretBtn, '已复制');
      window.uiToast?.show('专属密钥已复制，可粘进 AI 连接器安全页', {tone: 'success'});
    } else {
      tokenField.focus();
      tokenField.select();
      window.uiToast?.show('请按 Ctrl+C 复制选中的专属密钥', {tone: 'info'});
    }
  });

  copyUrlBtn?.addEventListener('click', async () => {
    if (!address?.value) return;
    const copied = await writeClipboard(address.value);
    if (copied) {
      flashButtonLabel(copyUrlBtn, '已复制');
      window.uiToast?.show('在线地址已复制', {tone: 'success'});
    } else {
      address.focus();
      address.select();
      window.uiToast?.show('请按 Ctrl+C 复制选中的在线地址', {tone: 'info'});
    }
  });

  hideBtn?.addEventListener('click', clearPlaintext);
})();
