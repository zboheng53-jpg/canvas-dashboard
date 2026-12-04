/* Agent v2 settings and credential display. */
(() => {
  const form = document.getElementById('agent-v2-preferences');
  if (!form) return;
  const address = document.getElementById('agent-v2-url');
  const tokenField = document.getElementById('agent-token-input');
  const tokenCard = document.getElementById('agent-token-plaintext-card');
  const status = document.getElementById('agent-token-status');
  const copy = document.getElementById('agent-token-copy');
  const create = document.getElementById('agent-token-create');
  const feedback = document.getElementById('agent-preferences-feedback');
  const priorities = document.getElementById('agent-course-priorities');
  let directApi = '';

  async function api(url, method = 'GET', body) {
    const response = await fetch(url, {method, ...(body ? {
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
    } : {})});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '请求失败');
    return data;
  }

  function draw(data) {
    const prefs = data.preferences;
    for (const name of ['reminder_minutes', 'briefing_time', 'quiet_start', 'quiet_end', 'mode', 'habit']) {
      form.elements[name].value = prefs[name];
    }
    form.elements.include_personal.checked = prefs.include_personal;
    address.value = data.url;
    directApi = data.api_url;
    const names = [...new Set([...data.courses, ...Object.keys(prefs.course_priorities)])];
    priorities.replaceChildren();
    if (names.length) {
      const details = document.createElement('details');
      const summary = document.createElement('summary');
      summary.textContent = '课程关注度';
      details.append(summary);
      for (const name of names) {
        const label = document.createElement('label');
        label.className = 'ui-field ui-label';
        label.textContent = name;
        const select = document.createElement('select');
        select.className = 'ui-control';
        select.dataset.course = name;
        for (const [value, title] of [['high', '核心'], ['normal', '正常'], ['low', '少打扰']]) {
          select.add(new Option(title, value));
        }
        select.value = prefs.course_priorities[name] || 'normal';
        label.append(select);
        details.append(label);
      }
      priorities.append(details);
    }

    const pending = data.tokens.find(token => !token.verified_at);
    const active = data.tokens.find(token => token.verified_at);
    status.replaceChildren();
    status.append(document.createTextNode(pending ? '等待客户端首次成功读取。' :
      active ? '新版连接已验证。' : '生成口令后，在客户端填入地址和 Bearer Token。'));
    if (active || pending) {
      const token = pending || active;
      const revoke = document.createElement('button');
      revoke.type = 'button';
      revoke.className = 'ui-button ui-button--text';
      revoke.textContent = pending ? '撤销待验证口令' : '撤销连接';
      revoke.onclick = async () => {
        try {
          await api('/api/agent/token-v2?id=' + encodeURIComponent(token.id), 'DELETE');
          clearPlaintext();
          await window.loadAgentSettings();
        } catch (error) {
          status.textContent = error.message;
        }
      };
      status.append(revoke);
    }
  }

  function clearPlaintext() {
    tokenField.value = '';
    tokenCard.classList.add('hidden');
    copy.disabled = true;
  }

  window.loadAgentSettings = async () => {
    try {
      draw(await api('/api/agent/settings-v2'));
    } catch (error) {
      status.textContent = error.message;
    }
  };

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form));
    data.reminder_minutes = Number(data.reminder_minutes);
    data.include_personal = form.elements.include_personal.checked;
    data.course_priorities = Object.fromEntries([...priorities.querySelectorAll('select')]
      .map(select => [select.dataset.course, select.value]));
    try {
      draw(await api('/api/agent/settings-v2', 'PUT', data));
      feedback.textContent = '已保存';
    } catch (error) {
      feedback.textContent = error.message;
    }
    feedback.classList.remove('hidden');
  });

  create.addEventListener('click', async () => {
    create.disabled = true;
    try {
      const data = await api('/api/agent/token-v2', 'POST', {});
      address.value = data.url;
      tokenField.value = data.token;
      tokenCard.classList.remove('hidden');
      copy.disabled = false;
      await window.loadAgentSettings();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      create.disabled = false;
    }
  });
  copy.addEventListener('click', async () => {
    if (!tokenField.value) return;
    const description = [
      'MCP: ' + address.value, 'Agent API: ' + directApi,
      'Authorization: Bearer ' + tokenField.value,
    ].join('\n');
    try {
      await navigator.clipboard.writeText(description);
      window.uiToast?.show('连接信息已复制', {tone: 'success'});
    } catch {
      tokenField.select();
      window.uiToast?.show('请复制已选中的 Token', {tone: 'info'});
    }
  });
})();
