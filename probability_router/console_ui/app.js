'use strict';

(() => {
  const $ = id => document.getElementById(id);
  const all = selector => [...document.querySelectorAll(selector)];
  const clone = value => JSON.parse(JSON.stringify(value));
  const text = value => value == null ? '—' : typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value);
  const clock = () => new Date().toLocaleTimeString('zh-CN', { hour12: false });
  const storageKey = 'switchyard-console-access';
  let ticket = new URLSearchParams(location.hash.slice(1)).get('open');
  function getAccess() {
    const token = new URLSearchParams(location.hash.slice(1)).get('access');
    if (token !== null || ticket || location.search) history.replaceState(null, '', location.pathname);
    try {
      if (token) sessionStorage.setItem(storageKey, token);
      return token || sessionStorage.getItem(storageKey) || '';
    } catch { return token || ''; }
  }
  let access = getAccess();
  const pages = {
    routes: ['供应商与模型', ''], modes: ['模式与接入', ''],
    policy: ['路由策略', '调整选择规则、重试预算与协同权限。'],
    logs: ['运行日志', '最近 60 次请求，含顾问调用。费用仅估算有价格和完整用量的部分。'],
  };
  const protocols = { openai_chat: 'Chat Completions', openai_responses: 'Responses', anthropic_messages: 'Anthropic Messages' };
  const presets = {
    opencode_go: ['OpenCode Go', 'openai_chat', 'https://opencode.ai/inference/go/openai/v1', 'bolt'],
    codex: ['Codex 本地 CPA', 'openai_responses', 'http://127.0.0.1:8317/v1', 'terminal'],
    openai: ['OpenAI 兼容', 'openai_chat', 'https://api.openai.com/v1', 'chat'],
    responses: ['OpenAI Responses', 'openai_responses', 'https://api.openai.com/v1', 'layers'],
    anthropic: ['Anthropic Messages', 'anthropic_messages', 'https://api.anthropic.com/v1', 'message'],
    custom: ['自定义', 'openai_chat', '', 'plus'],
  };
  const tiers = { efficient: '低成本组', capable: '高级组' };
  const modes = [
    ['switchyard-policy', '策略路由', '本地规则按任务特征选组，信号不足时使用策略默认组。'],
    ['switchyard-efficient', '低成本组', '固定使用低成本模型，适合日常对话和批量任务。', 'efficient'],
    ['switchyard-capable', '高级组', '固定使用高级模型，适合复杂推理和关键任务。', 'capable'],
    ['switchyard', '决策路由', '本地模型评估任务。达到门槛或决策失败时，交给高级组。'],
    ['switchyard-synergy', '协同', '低成本组执行；开启顾问后，可按需请高级组提供建议。'],
  ];
  const alias = 'switchyard-default';
  const paths = {
    brand: 'M4 3v9c0 5 3 7 8 7h8M4 12c0-5 3-7 8-7h8M4 12h16M17 2l3 3-3 3m0 8 3 3-3 3',
    layers: 'M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5',
    fork: 'M5 20v-7a6 6 0 016-6h8m-4-4 4 4-4 4M5 13c0 4 4 5 7 5h7m-4-4 4 4-4 4',
    tune: 'M3 6h5m4 0h9M3 18h11m4 0h3M8 3v6m8 6v6M3 12h12m4 0h2M17 9v6',
    activity: 'M2 12h5l3-8 4 16 3-8h5', monitor: 'M3 4h18v13H3zM8 21h8m-4-4v4',
    plus: 'M12 5v14M5 12h14', close: 'M6 6l12 12M18 6 6 18', right: 'M5 12h14m-6-6 6 6-6 6',
    refresh: 'M20 10a8 8 0 10-1 7M20 4v6h-6', copy: 'M9 9h12v12H9zM15 6V3H3v12h3',
    check: 'M4 12l5 5L20 6', remove: 'M3 6h18m-16 0 1 15h12l1-15M9 6V3h6v3m-5 4v7m4-7v7',
    bolt: 'M14 2 4 14h7l-1 8 10-13h-7z', terminal: 'M3 4h18v16H3zM7 9l3 3-3 3m6 0h4',
    chat: 'M3 4h18v13H9l-6 4zM7 9h10M7 13h7', message: 'M3 4h18v13H9l-6 4zM7 10h.1m4.9 0h.1m4.9 0h.1',
    up: 'M5 15l7-7 7 7', down: 'M5 9l7 7 7-7', play: 'M6 4l13 8-13 8z',
  };
  let saved, draft, baseline, busy = false, conflict = false, stale = false, dirty = false;
  let tab = Object.hasOwn(pages, location.hash.slice(1)) ? location.hash.slice(1) : 'routes';
  let logType = 'requests', advisorEntries = null, modalAction;
  // A pending key lives outside the serializable configuration. Never hydrate a password input.
  const secrets = new Map();
  const candidates = () => draft.config.candidates;
  const enabled = tier => candidates().filter(c => c.enabled && (!tier || c.tier === tier)).sort((a, b) => a.priority - b.priority);
  const isFull = () => draft.deployment.edition === 'full';
  const modeName = id => modes.find(([key]) => key === id)?.[1] || id;
  function el(tag, css, content) {
    const item = document.createElement(tag);
    if (css) item.className = css;
    if (content !== undefined) item.textContent = content;
    return item;
  }
  function box(css, ...children) {
    const result = el('div', css);
    result.append(...children);
    return result;
  }
  function icon(name) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', paths[name]);
    svg.append(path);
    return svg;
  }
  function button(label, action, css = '', glyph = '') {
    const b = el('button', css, label);
    b.type = 'button';
    if (glyph) b.prepend(icon(glyph));
    b.addEventListener('click', action);
    return b;
  }
  function iconButton(label, glyph, action) {
    const b = button('', action, 'icon-button quiet', glyph);
    b.title = label;
    b.setAttribute('aria-label', label);
    return b;
  }
  function copyValue(value, label) {
    const code = el('code', '', value);
    const btn = iconButton(`复制${label}`, 'copy', async () => {
      try {
        await navigator.clipboard.writeText(value);
        btn.replaceChildren(icon('check'));
        feedback(hint, '已复制', 'ok');
      } catch {
        const range = document.createRange();
        range.selectNodeContents(code);
        const selection = window.getSelection();
        selection.removeAllRanges(); selection.addRange(range);
        feedback(hint, '请手动复制选中文本');
      }
      setTimeout(() => { btn.replaceChildren(icon('copy')); feedback(hint, ''); }, 2600);
    });
    const hint = status();
    return box('copy-value', code, btn, hint);
  }
  function status(id) {
    const s = el('p'); s.setAttribute('role', 'status'); s.hidden = true;
    if (id) s.id = id;
    return s;
  }
  function feedback(target, message, kind = '') {
    target.textContent = message;
    target.className = `${target.id === 'notice' || target.id === 'modal-error' ? 'notice' : 'hint'} ${kind}`;
    target.hidden = !message;
  }
  function notify(message, kind = '') {
    feedback($('notice'), message, kind);
    if (message && $('notice').getBoundingClientRect().top < 0) $('notice').scrollIntoView({ block: 'start' });
  }
  function field(label, control, hint) {
    const title = el('label', '', label); title.htmlFor = control.id;
    const wrapper = box('field', title, control);
    if (hint) {
      const desc = el('p', 'hint', hint); desc.id = control.id + '-hint';
      control.setAttribute('aria-describedby', desc.id); wrapper.append(desc);
    }
    return wrapper;
  }
  function input(id, value, update, props = {}) {
    const control = el('input');
    Object.assign(control, { id, autocomplete: 'off', spellcheck: false, required: true, ...props });
    if (value != null && control.type !== 'password') control.value = value;
    control.addEventListener('input', () => {
      control.setCustomValidity('');
      update(control.type === 'number' ? (control.value === '' ? null : control.valueAsNumber) : control.value.trim());
      changed();
    });
    return control;
  }
  function select(id, choices, value, update) {
    const control = el('select'); control.id = id;
    for (const [key, label] of Object.entries(choices)) control.add(new Option(label, key));
    control.value = value;
    control.addEventListener('change', () => { update(control.value); changed(); });
    return control;
  }
  function check(id, title, value, update, hint = '') {
    const control = el('input');
    Object.assign(control, { type: 'checkbox', id, checked: !!value });
    const label = el('label', 'check');
    const copy = el('span', '', title);
    if (hint) copy.append(el('small', 'hint', hint));
    label.append(control, copy);
    control.addEventListener('change', () => { update(control.checked); changed(); });
    return label;
  }
  function numeric(obj, key, label, min, max, integer = false, unit = '秒', prefix = 'runtime') {
    const control = input(`${prefix}-${key}`, obj[key], value => { obj[key] = value; }, { type: 'number', min, max, step: integer ? 1 : 'any' });
    return field(label, control, `${min}–${max} ${unit}`);
  }
  function fold(title, ...children) {
    const d = el('details'); d.append(el('summary', '', title), ...children); return d;
  }
  function safe(value) {
    let result = text(value);
    for (const secret of [access, ...secrets.values()]) {
      if (secret) result = result.replaceAll(secret, '•••');
    }
    return result;
  }
  async function api(path, payload, timeout = 25000) {
    if (!access) throw new Error('请打开本机启动链接，或输入控制台访问码。');
    const options = { cache: 'no-store', credentials: 'omit', redirect: 'error', signal: AbortSignal.timeout(timeout),
      headers: { Accept: 'application/json', Authorization: `Bearer ${access}` } };
    if (payload !== undefined) {
      options.method = 'POST';
      options.headers['Content-Type'] = 'application/json';
      options.headers['X-Console-Token'] = access;
      options.body = JSON.stringify(payload);
    }
    let response, data;
    try { response = await fetch(path, options); data = await response.json(); }
    catch (error) {
      const reason = error.name === 'TimeoutError' ? '请求超时' : '未收到有效响应，请检查本地控制台';
      throw new Error(reason + '。请刷新状态核对结果后再操作。');
    }
    if (!response.ok || !data || typeof data !== 'object' || data.error) {
      if (response.status === 409 || /revision|conflict/i.test(data?.error || '')) conflict = true;
      if ([401, 403].includes(response.status)) $('unlock').hidden = false;
      const message = [401, 403].includes(response.status) ? '请重新输入本机控制台访问码。'
        : safe(data?.message || data?.error || `请求失败（HTTP ${response.status}）`);
      throw new Error(message);
    }
    return data;
  }
  function lock(value) {
    busy = value;
    $('shell').inert = value && !$('modal').open && stale;
    for (const id of ['modal-confirm', 'modal-cancel', 'modal-close', 'refresh']) $(id).disabled = value;
    if ($('editor').hidden === false) updateStatus();
  }
  function showDialog(title, actionLabel, action, ...content) {
    if (busy) return;
    $('modal-title').textContent = title;
    $('modal-confirm').textContent = actionLabel;
    $('modal-confirm').disabled = !action;
    $('modal-error').hidden = true;
    $('modal-body').replaceChildren(...content);
    modalAction = action;
    $('modal').showModal();
    $('modal-body').scrollTop = 0;
    $('modal-cancel').focus();
  }
  function closeDialog() {
    $('modal').close(); modalAction = null;
    $('modal-body').replaceChildren();
  }
  function changed() {
    if ($('notice').classList.contains('ok')) notify('');
    dirty = secrets.size > 0 || JSON.stringify(draft) !== baseline;
    updateStatus();
  }
  function updateStatus() {
    const runnable = saved.config.candidates.some(c => c.enabled);
    const pending = !saved.applied && runnable;
    const state = conflict ? '版本冲突' : stale ? '待同步' : dirty ? '编辑中' : pending ? '待应用' : saved.applied ? '已应用' : '待配置';
    $('save-status').textContent = state;
    $('save-status').className = 'badge ' + (state === '已应用' ? 'ok' : (dirty || pending || stale || conflict) ? 'warn' : '');
    $('runtime-status').textContent = conflict ? '草稿已保留' : dirty ? '仅保留在本页' : pending ? saved.health?.ready ? '旧版本仍在运行' : '已保存' : saved.health?.ready ? '网关运行中' : '网关未启动';
    $('discard').hidden = !dirty && !conflict;
    $('discard').disabled = busy;
    $('preview').hidden = !dirty;
    $('preview').disabled = busy || conflict || stale;
    $('apply').hidden = !pending || dirty || conflict || stale;
    $('apply').disabled = busy;
    $('apply').textContent = saved.runtimeRevision ? '应用配置' : '应用并启动';
    $('draft-hint').textContent = dirty ? '切换页面会保留草稿，关闭或重载前请保存。' : '';
    $('rollback').disabled = busy || dirty || conflict || stale || !saved.can_rollback;
    $('stop-row').hidden = !saved.runtimeRevision && !saved.health?.ready;
    $('stop').disabled = busy || conflict || stale;
    $('rollback-hint').textContent = !saved.can_rollback ? '暂无可恢复的版本。' : dirty ? '请先保存或放弃草稿。' : '恢复上次保存的配置与凭据，应用后生效。';
    $('edition-label').textContent = saved.deployment.edition === 'full' ? 'Full' : 'Lite';
    $('test-hint').textContent = canTest() ? '测试会发送一条真实请求，可能计费。' : '保存并应用后可测试各入口。';
    for (const b of all('[data-test]')) {
      b.disabled = busy || !canTest() || b.dataset.unavailable === 'true';
      b.title = !canTest() ? '先保存并应用配置' : b.disabled ? '此入口当前不可用' : '使用已应用配置发送测试请求';
    }
    if (tab === 'routes') $('page-description').textContent = draft.providers.length ? `供应商 ${draft.providers.length} · 低成本组 ${enabled('efficient').length} · 高级组 ${enabled('capable').length}` : '连接模型服务，按成本与能力分组。';
  }
  function go(next, explicit = true) {
    if (!Object.hasOwn(pages, next) || !draft) return;
    tab = next;
    for (const b of all('[data-tab]')) {
      if (b.dataset.tab === tab) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
      $('panel-' + b.dataset.tab).hidden = b.dataset.tab !== tab;
    }
    $('page-title').textContent = pages[tab][0]; $('page-description').textContent = pages[tab][1];
    $('page-description').hidden = tab === 'modes';
    $('new-provider').hidden = tab !== 'routes' || !$('presets').hidden;
    if (tab === 'modes') renderModes();
    if (tab === 'policy') renderOrder();
    if (tab === 'logs') {
      renderLogs();
      if (explicit && !busy && logType === 'requests') refresh();
    }
    if (explicit) {
      history.replaceState(null, '', '#' + tab);
      if (!conflict && !stale) notify('');
      window.scrollTo(0, 0);
    }
    updateStatus();
  }
  function clearSecrets() {
    secrets.clear();
    for (const item of all('input[type="password"]')) item.value = '';
  }
  function resetDraft() {
    clearSecrets();
    const { providers, config, runtime, deployment } = saved;
    draft = clone({ providers, config, runtime, deployment });
    baseline = JSON.stringify(draft);
    dirty = conflict = stale = false;
    $('loading').hidden = true; $('editor').hidden = false;
    $('editor').inert = false;
    renderProviders(); renderSettings(); renderRuntime(); go(tab, false);
  }
  async function sync(force = false) {
    const data = await api('/api/state');
    if (!data.revision || !data.deployment || !data.runtime || !data.config?.policy || !Array.isArray(data.config.candidates) || !Array.isArray(data.providers)) throw new Error('配置响应不完整，请刷新状态。');
    data.providers = data.providers.map(({ id, name, format, base_url, has_key, preset }) => ({ id, name, format, base_url, has_key, preset }));
    const replace = !saved || force || (!dirty && saved.revision !== data.revision);
    if (replace) {
      saved = data; resetDraft();
    } else {
      conflict = data.revision !== saved.revision;
      for (const key of ['logs', 'usage', 'health', 'capabilities', 'applied', 'runtimeRevision', 'can_rollback', 'startup_error']) saved[key] = data[key];
      renderRuntime();
      if (tab === 'logs') renderLogs();
      if (tab === 'modes') renderModes();
      updateStatus();
    }
    $('updated-at').textContent = `最近同步 ${clock()}`;
  }
  async function refresh() {
    if (busy) return;
    if (tab === 'logs' && logType === 'advisors' && saved && !stale) return loadAdvisors();
    lock(true);
    try {
      await sync(stale);
      $('unlock').hidden = true;
      notify(conflict ? '配置已在其他页面更改，当前草稿仍保留。核对编辑后可放弃草稿，载入最新版本。' : saved.startup_error || '', 'warn');
    } catch (err) {
      if (!saved) { $('loading').hidden = true; $('save-status').textContent = '未连接'; }
      notify(err.message, 'error');
    } finally { lock(false); }
  }

  // Providers and candidates are edited in place, including incomplete model rows.
  function newId(prefix) {
    const used = new Set([...draft.providers, ...candidates(), ...saved.providers].map(x => x.id));
    let id;
    do { id = prefix + '-' + crypto.getRandomValues(new Uint32Array(1))[0].toString(36); } while (used.has(id));
    return id;
  }
  function showPresets(show) {
    $('presets').hidden = !show;
    $('new-provider').hidden = tab !== 'routes' || show;
    $('preset-title').textContent = draft.providers.length ? '选择连接方式' : '接入第一个供应商';
    $('cancel-presets').hidden = !draft.providers.length;
    $('routes-next').hidden = !draft.providers.length;
  }
  function renderPresets() {
    for (const [preset, [title, format, base_url, glyph]] of Object.entries(presets)) {
      const option = button('', () => {
        const p = { id: newId(preset), name: preset === 'custom' ? '' : title, format, base_url, has_key: false, preset };
        draft.providers.push(p);
        $('providers').prepend(providerCard(p, true));
        showPresets(false); changed();
        $(p.id + (p.name ? '-key' : '-name')).focus();
      }, 'preset');
      option.dataset.preset = preset;
      const subtitle = preset === 'custom' ? '指定地址与协议' : preset === 'codex' ? '本地服务 · Responses' : protocols[format];
      option.append(icon(glyph), box('', el('strong', '', title), el('small', 'hint', subtitle)), icon('right'));
      $('preset-list').append(option);
    }
  }
  function renderProviders() {
    $('providers').replaceChildren(...draft.providers.map(p => providerCard(p)));
    showPresets(!draft.providers.length);
  }
  function providerPayload(p) {
    const result = { ...p };
    if (secrets.has(p.id)) result.api_key = secrets.get(p.id);
    return result;
  }
  function needsKey(p) {
    const old = saved.providers.find(item => item.id === p.id);
    return old?.has_key && !p.clear_key && !secrets.has(p.id) && (old.base_url !== p.base_url || old.format !== p.format);
  }
  function validBase(url) {
    try {
      const u = new URL(url);
      return !u.username && !u.password && !/[?#\\\s]/.test(url) && (u.protocol === 'https:' || /^http:\/\/(127\.0\.0\.1|localhost):\d+(\/|$)/.test(url));
    } catch { return false; }
  }
  function validateProvider(p) {
    if (!p.name) return invalid(p.id + '-name', '请输入供应商名称。');
    if (!validBase(p.base_url)) return invalid(p.id + '-url', '请输入 HTTPS 公网或 http://127.0.0.1:端口/v1 地址，去掉查询参数与登录信息。');
    if (needsKey(p)) return invalid(p.id + '-key', '连接地址或协议已变更，请重新填写密钥，或勾选清除已存密钥。');
    return true;
  }
  function providerCard(p, fresh = false) {
    const card = el('article', 'panel provider'); card.id = 'provider-' + p.id;
    const title = el('h2', '', p.name || '新供应商');
    const protocol = el('span', 'tag', protocols[p.format]);
    const body = el('div', 'connection');
    body.hidden = !fresh;
    const edit = button(fresh ? '收起连接' : '编辑连接', () => {
      body.hidden = !body.hidden;
      edit.textContent = body.hidden ? '编辑连接' : '收起连接';
      edit.setAttribute('aria-expanded', String(!body.hidden));
    }, 'quiet');
    edit.id = p.id + '-edit'; edit.setAttribute('aria-expanded', String(fresh));
    const remove = iconButton('删除供应商', 'remove', () => {
      const count = candidates().filter(c => c.channel === p.id).length;
      showDialog('删除供应商？', '从草稿删除', () => {
        secrets.delete(p.id); key.value = '';
        draft.providers.splice(draft.providers.indexOf(p), 1);
        draft.config.candidates = candidates().filter(c => c.channel !== p.id);
        pruneOrder(); card.remove(); showPresets(!draft.providers.length); changed();
      }, el('p', '', `同时移除「${p.name || '新供应商'}」的连接、凭据和 ${count} 个候选模型。保存并应用后生效。`));
    });
    const keyState = el('span', 'hint');
    const info = status();
    const choices = el('div', 'model-choices');
    const updateKey = () => {
      keyState.textContent = secrets.has(p.id) ? '密钥待保存' : p.clear_key ? '密钥待清除' : needsKey(p) ? '请重新填写密钥' : p.has_key ? '已保存密钥' : '未设密钥';
      keyState.className = needsKey(p) ? 'hint warn' : 'hint';
    };
    const invalidate = () => { choices.replaceChildren(); feedback(info, ''); updateKey(); };
    const name = input(p.id + '-name', p.name, value => { p.name = value; title.textContent = value || '新供应商'; }, { maxLength: 64, placeholder: '连接名称' });
    const format = select(p.id + '-format', protocols, p.format, value => { p.format = value; protocol.textContent = protocols[value]; invalidate(); });
    const url = input(p.id + '-url', p.base_url, value => { p.base_url = value; invalidate(); }, { type: 'url', placeholder: 'https://…/v1' });
    const key = input(p.id + '-key', null, value => {
      if (value) secrets.set(p.id, value); else secrets.delete(p.id);
      invalidate();
    }, { type: 'password', required: false, placeholder: p.has_key ? '留空保留已存密钥' : '输入 API Key' });
    const keyField = field('API Key', key, '密钥以明文保存在本机私有配置中，导出时移除。');
    if (p.has_key || saved.providers.some(old => old.id === p.id && old.has_key)) keyField.append(check(p.id + '-clear', '清除已存密钥', !!p.clear_key, value => {
      if (value) { p.clear_key = true; secrets.delete(p.id); key.value = ''; } else delete p.clear_key;
      key.disabled = value; key.setCustomValidity(''); invalidate();
    }));
    updateKey();
    body.append(box('grid two', field('供应商名称', name), field('上游协议', format),
      field('Base URL', url, p.preset === 'codex' ? '先在本机配置并启动 CPA 服务。' : '包含版本路径，如 /v1。仅接受 HTTPS 公网或本机回环地址。'), keyField));
    const rows = el('div', 'model-rows');
    const add = model => {
      const owned = candidates().filter(c => c.channel === p.id);
      if (model && owned.some(c => c.model === model)) { feedback(info, '此模型已在下方，可直接编辑。'); return; }
      if (candidates().length >= 32) { feedback(info, '最多可添加 32 个候选模型。', 'warn'); return; }
      const id = newId('model');
      const tier = 'efficient';
      const c = { id, tier, route: 'direct-' + id, model, channel: p.id, reference_price_model: model,
        input_modalities: ['text'], tool_calls: false, enabled: true, priority: Math.min(1000, Math.max(0, ...enabled(tier).map(item => item.priority)) + 10) };
      candidates().push(c); rows.append(candidateRow(c)); changed();
      if (!model) $('model-' + id).focus();
    };
    for (const c of candidates().filter(c => c.channel === p.id)) rows.append(candidateRow(c));
    const discover = button('查询模型', () => {
      if (!validateProvider(p)) return;
      showDialog('查询模型列表？', '确认查询', async () => {
        try {
          const result = await api('/api/discover', { provider: providerPayload(p), revision: saved.revision, confirm: true });
          if (!Array.isArray(result.models)) throw new Error('未取得模型列表。');
          const models = [...new Set(result.models.filter(m => typeof m === 'string' && m && safe(m) === m))];
          choices.replaceChildren();
          feedback(info, models.length ? `连接成功 · ${models.length} 个模型可选` : '未查到可用模型。可手动添加模型 ID。');
          if (!models.length) return;
          const picker = el('select'); picker.setAttribute('aria-label', '可用模型');
          for (const model of models) picker.add(new Option(model, model));
          choices.append(picker, button('添加所选', () => {
            add(picker.value);
            if (candidates().some(c => c.channel === p.id && c.model === picker.value)) feedback(info, '已在下方列出，可继续选择模型。');
          }, '', 'plus'));
        } catch (err) { feedback(info, `${err.message} 请检查地址与密钥，或手动添加模型 ID。`, 'error'); }
      }, el('p', '', '将使用此连接的凭据向以下服务查询模型，不发送对话内容。'), el('pre', '', p.base_url));
    }, '', 'refresh');
    discover.id = p.id + '-discover';
    const manual = button('手动添加模型', () => add(''), 'quiet', 'plus'); manual.id = p.id + '-add';
    card.append(box('line', box('identity', title, protocol, keyState), box('actions', edit, remove)), body,
      box('line model-tools', el('h3', '', '候选模型'), box('actions', discover, manual)), info, choices, rows);
    return card;
  }
  function candidateRow(c) {
    const row = el('section', 'candidate');
    const price = input('price-' + c.id, c.reference_price_model, value => { c.reference_price_model = value || c.model; }, { maxLength: 128, required: false, placeholder: '跟随模型 ID' });
    const model = input('model-' + c.id, c.model, value => {
      if (!price.value || c.reference_price_model === c.model) { c.reference_price_model = value; price.value = value; }
      c.model = value;
    }, { maxLength: 128, placeholder: '供应商提供的模型 ID' });
    const tier = select('tier-' + c.id, tiers, c.tier, value => { c.tier = value; pruneOrder(); });
    const priority = input('priority-' + c.id, c.priority, value => { c.priority = value; }, { type: 'number', min: 0, max: 1000, step: 1 });
    const remove = iconButton('删除模型', 'remove', () => {
      showDialog('删除候选模型？', '从草稿删除', () => {
        candidates().splice(candidates().indexOf(c), 1); pruneOrder(); row.remove(); changed();
      }, el('p', '', `移除「${c.model || '新模型'}」后，应用配置会同时停用它的直连入口。`));
    });
    const tools = check('tools-' + c.id, '工具调用', c.tool_calls, value => { c.tool_calls = value; });
    tools.title = '代码助手通常需要此能力。只为确实支持调用工具的模型开启。';
    const image = check('image-' + c.id, '图像输入', c.input_modalities.includes('image'), value => { c.input_modalities = value ? ['text', 'image'] : ['text']; });
    const on = check('enabled-' + c.id, '启用', c.enabled, value => { c.enabled = value; pruneOrder(); });
    const test = testButton(c.route, '测试连接', !c.enabled);
    const advanced = fold('直连与计价', box('grid two', box('field', el('span', '', '直连模型 ID'), copyValue(c.route, '直连模型 ID')), field('参考计价模型', price)));
    row.append(box('model-grid', field('模型 ID', model), field('组别', tier), field('优先级', priority), remove),
      box('line model-options', box('checks', on, image, tools), test), advanced);
    return row;
  }

  function canTest() { return saved?.applied && !dirty && !conflict && !stale; }
  function testButton(model, label, unavailable) {
    const result = status();
    const test = button(label, () => {
      if (!canTest()) return;
      showDialog('发送真实测试请求？', '发送测试', async () => {
        try {
          const data = await api('/api/test', { revision: saved.revision, model, confirm: true }, 110000);
          const detail = [data.ok ? '测试通过' : '测试失败', data.http && `HTTP ${data.http}`, Number.isFinite(data.elapsed_ms) && `${data.elapsed_ms} ms`, data.message].filter(Boolean);
          feedback(result, safe(detail.join(' · ')), data.ok ? 'ok' : 'error');
        } catch (error) { feedback(result, error.message, 'error'); }
      }, el('p', '', '使用已应用的配置发送一条简短的合成请求，可能产生上游费用。实际路由与尝试记录可在运行日志中查看。'), el('pre', '', model));
    }, 'quiet', 'play');
    test.dataset.test = model; test.dataset.unavailable = String(!!unavailable);
    return box('test', test, result);
  }
  function renderModes() {
    const { runtime, deployment } = draft;
    const full = isFull();
    $('edition').value = deployment.edition;
    const active = saved.applied;
    $('connection-state').textContent = active ? '已应用' : '应用后使用';
    $('connection-state').className = active ? 'badge ok' : 'badge';
    $('connection-values').replaceChildren(
      box('field', el('span', '', 'Base URL'), copyValue(saved.gateway_url, '接入地址')),
      box('field', el('span', '', '默认模型 ID'), copyValue(alias, '默认模型 ID')));
    $('connection-help').textContent = `仅供本机单用户使用。客户端若要求 API Key，填 local，切勿填上游密钥。${active ? ' 当前默认：' + modeName(saved.runtime.default_route) + '。' : ''}`;
    $('default-test').replaceChildren(testButton(alias, '测试默认入口', false));
    $('mode-list').replaceChildren();
    for (const [index, [id, title, description, group]] of modes.entries()) {
      const fullOnly = index > 2 && !full;
      const missing = group && !enabled(group).length;
      const reasons = [];
      if (fullOnly) reasons.push('需 Full');
      if (missing) reasons.push('组内无已启用模型');
      if (id === 'switchyard-synergy' && !runtime.advisor_enabled) reasons.push('仅执行');
      const choice = el('input');
      Object.assign(choice, { type: 'radio', name: 'default-route', value: id, disabled: fullOnly || !!missing, checked: runtime.default_route === id });
      choice.addEventListener('change', () => { runtime.default_route = id; changed(); });
      const label = el('label', 'mode-choice');
      const titleRow = box('identity', el('strong', '', title));
      if (reasons.length) titleRow.append(el('span', 'tag', reasons.join(' · ')));
      label.append(choice, box('', titleRow, el('p', 'hint', description)));
      $('mode-list').append(box('mode-row', label, copyValue(id, '模型 ID'), testButton(id, '测试', fullOnly || missing)));
    }
    const decision = $('decision-settings');
    decision.hidden = !full;
    const endpoint = input('decision-endpoint', deployment.decision_endpoint, value => { deployment.decision_endpoint = value; updateManaged(); }, { type: 'url' });
    const managed = check('managed-decision', '由网关启动本地决策服务', deployment.managed_decision, value => {
      deployment.managed_decision = value; updateManaged();
    });
    const note = el('p', 'hint');
    function updateManaged() {
      const installed = saved.capabilities?.decision_installed;
      note.textContent = deployment.managed_decision ? installed ? '应用配置时启动决策服务。' : '需先按安装指南安装本地决策模型。' : saved.health?.decision_ready && saved.deployment.decision_endpoint === deployment.decision_endpoint && !saved.deployment.managed_decision ? '本机决策服务已就绪。' : '请先启动兼容的本地决策服务。';
      note.className = deployment.managed_decision && !installed ? 'hint warn' : 'hint';
    }
    updateManaged();
    decision.replaceChildren(box('grid two', box('', managed, note), field('决策服务地址', endpoint, '仅限本机地址，如 http://127.0.0.1:8321')));
  }
  function pruneOrder() {
    const order = draft.runtime.advisor_prefer;
    if (!order) return;
    const ids = new Set(enabled('capable').map(c => c.id));
    const valid = order.filter(id => ids.has(id));
    draft.runtime.advisor_prefer = valid.length ? valid : null;
  }
  function renderOrder() {
    const wrap = $('advisor-order');
    if (!wrap) return;
    const r = draft.runtime;
    const list = enabled('capable');
    wrap.replaceChildren();
    if (!list.length) {
      wrap.append(el('p', 'hint', '请先在供应商页启用高级组模型。')); return;
    }
    wrap.append(check('advisor-follow', '按高级组优先级选择顾问', !r.advisor_prefer, value => {
      r.advisor_prefer = value ? null : list.map(c => c.id); renderOrder();
    }));
    if (!r.advisor_prefer) return;
    const order = [...new Set([...r.advisor_prefer, ...list.map(c => c.id)])];
    order.forEach((id, index) => {
      const c = list.find(x => x.id === id);
      if (!c) return;
      const owner = draft.providers.find(p => p.id === c.channel);
      const actions = box('actions');
      for (const step of [-1, 1]) {
        const move = iconButton(`${step > 0 ? '下移' : '上移'} ${c.model}`, step > 0 ? 'down' : 'up', () => {
          [order[index], order[index + step]] = [order[index + step], order[index]];
          r.advisor_prefer = order; changed(); renderOrder();
        });
        move.disabled = !order[index + step]; actions.append(move);
      }
      wrap.append(box('line order-row', el('span', '', `${index + 1}. ${c.model} · ${owner?.name || ''}`), actions));
    });
  }
  function renderSettings() {
    const policy = draft.config.policy, r = draft.runtime, privacy = r.advisor_privacy;
    const grid = (...items) => box('grid', ...items);
    const section = (title, ...content) => box('panel settings', el('h2', '', title), ...content);
    const params = (...items) => grid(...items.map(args => numeric(r, ...args)));
    const order = box('order'); order.id = 'advisor-order';
    const permission = check('advisor-enabled', '允许协同模式调用高级组顾问', r.advisor_enabled, v => { r.advisor_enabled = v; },
      '仅 Chat Completions 请求可触发，顾问会收到本地脱敏后的部分上下文，可能另行计费。关闭后只执行任务。');
    const transcript = check('advisor-transcript', '在本机记录顾问输入与输出', r.advisor_transcript_enabled, v => { r.advisor_transcript_enabled = v; },
      '日志可能包含敏感文本。关闭只影响后续记录。');
    const cross = check('synergy-fallback', '协同模式允许跨组回退', r.synergy_cross_tier_fallback, v => { r.synergy_cross_tier_fallback = v; },
      '低成本组无法执行时，高级组可能收到完整请求，费用可能增加。');
    const sample = el('textarea');
    Object.assign(sample, { id: 'privacy-sample', maxLength: 12000, autocomplete: 'off', spellcheck: false, value: '请联系 reader@example.test 确认变更。' });
    const sampleResult = status();
    const trial = button('本地试验', async () => {
      if (!sample.value.trim()) { sample.focus(); return; }
      if (!$('privacy-space').reportValidity()) return;
      trial.disabled = true;
      feedback(sampleResult, '正在处理…');
      try {
        const data = await api('/api/privacy/test', { text: sample.value, settings: privacy, confirm: true });
        const output = data.messages?.map(m => m.content).join('\n') || data.text || data.message;
        feedback(sampleResult, safe(output || '服务未返回脱敏结果。'), output ? 'ok' : 'warn');
      } catch (err) { feedback(sampleResult, err.message, 'error'); }
      finally { trial.disabled = false; }
    });
    const space = input('privacy-space', privacy.default_space, v => { privacy.default_space = v; }, { maxLength: 64, pattern: '[A-Za-z0-9_\\-]{1,64}' });
    $('settings').replaceChildren(
      section('选组与回退', grid(
        field('策略默认组', select('policy-default-tier', tiers, policy.default_tier, v => { policy.default_tier = v; }), '规则信号不足时使用'),
        numeric(policy, 'max_total_attempts', '最多尝试', 1, 10, true, '次，含首次', 'policy'),
        numeric(policy, 'total_deadline_seconds', '选路与首输出总预算', 1, 285, true, '秒', 'policy')),
      check('policy-fallback', '策略与决策路由允许跨组回退', policy.auto_cross_tier_fallback, v => { policy.auto_cross_tier_fallback = v; }, '固定组始终组内尝试。开始输出后停止切换。')),
      section('请求与超时', params(['first_byte_timeout', '首字节超时', 1, 285], ['stream_idle_timeout', '流式空闲超时', 1, 285], ['stream_total_timeout', '流式总超时', 1, 3600], ['transport_unhealthy_ttl', '故障冷却时间', 0, 3600]),
        fold('上下文压缩', params(['compaction_first_output_timeout', '首输出超时', 1, 120], ['compaction_attempt_timeout', '单次超时', 1, 360], ['compaction_timeout', '总超时', 1, 420]))),
      section('本地决策 · Full', params(['decision_threshold', '升级到高级组的门槛', 0, 1, false, '，越低越容易升级'], ['decision_timeout', '决策超时', 1, 120])),
      section('协同与隐私 · Full', permission, cross, transcript,
        fold('顾问优先顺序与预算', order, params(['advisor_timeout', '顾问超时', 1, 120], ['advisor_context_chars', '上下文上限', 1000, 60000, true, '字符'], ['advisor_max_tokens', '输出上限', 128, 8000, true, 'tokens'])),
        fold('本地脱敏与试验', el('p', 'hint', '发给顾问的内容先按本地规则替换邮箱、电话、密钥等，失败时跳过顾问。姓名、公司等自由文本可能保留。执行模型仍接收完整输入。'),
          field('映射空间', space, '1–64 位字母、数字、短横线或下划线。试验会在本机创建映射。'),
          field('试验文本', sample, '仅使用本地规则处理。'), trial, sampleResult)));
    renderOrder();
  }
  function renderRuntime() {
    const info = $('runtime-info'); info.replaceChildren();
    const h = saved.health, caps = saved.capabilities || {};
    const state = ready => ready == null ? '未检查' : ready ? '已就绪' : '未就绪';
    for (const [name, value] of [['网关', state(h?.ready)], ['原生后端', caps.backend ? state(h?.backend_ready) : '请运行 ./install.sh'],
      ['策略引擎', caps.policy ? state(h?.policy_ready) : '请运行 ./install.sh'], ['决策服务', saved.deployment.edition === 'lite' ? 'Lite 未启用' : state(h?.decision_ready)],
      ['已保存版本', saved.revision], ['运行版本', saved.runtimeRevision || '未启动']]) info.append(el('dt', '', name), el('dd', '', value));
  }

  function invalid(id, message) {
    let target = $(id);
    const page = target.closest('section[id^="panel-"]');
    if (page && page.hidden) { go(page.id.slice(6)); target = $(id); }
    const body = target.closest('.connection');
    if (body?.hidden) body.closest('.provider').querySelector('[aria-expanded]').click();
    for (let node = target.parentElement; node; node = node.parentElement) if (node.tagName === 'DETAILS') node.open = true;
    if (message) target.setCustomValidity(message);
    target.focus(); target.reportValidity();
    if (message) target.setCustomValidity('');
    return false;
  }
  function validate() {
    for (const p of draft.providers) if (!validateProvider(p)) return false;
    for (const c of candidates()) if (!c.model) return invalid('model-' + c.id, '请填写模型 ID，或移除这条候选。');
    for (const item of all('#editor input, #editor select')) {
      if (!item.disabled && !item.closest('#decision-settings[hidden]') && !item.checkValidity()) return invalid(item.id);
    }
    const r = draft.runtime;
    if (r.compaction_first_output_timeout > r.compaction_attempt_timeout || r.compaction_attempt_timeout > r.compaction_timeout) {
      return invalid('runtime-compaction_first_output_timeout', '压缩超时需满足：首输出 ≤ 单次 ≤ 总超时。');
    }
    if (r.first_byte_timeout > r.stream_total_timeout) return invalid('runtime-first_byte_timeout', '首字节超时不能超过流式总超时。');
    return true;
  }
  const payload = () => ({ revision: saved.revision, ...draft, providers: draft.providers.map(providerPayload) });
  async function reloadAfterWrite(message, applied = false) {
    clearSecrets(); dirty = false; stale = true; $('editor').inert = true;
    try {
      await sync(true);
      if (applied && saved.applied) go('modes');
      notify(message, 'ok');
    } catch {
      notify(`${message} 状态同步失败，请刷新状态后继续。`, 'warn');
    }
  }
  const fieldNames = {
    providers: '供应商', candidates: '模型', runtime: '路由策略', policy: '选组与回退', deployment: '运行环境',
    name: '名称', base_url: '服务地址', format: '协议', has_key: '密钥', model: '模型 ID', tier: '组别',
    enabled: '启用模型', input_modalities: '输入类型', reference_price_model: '参考计价模型', priority: '优先级', tool_calls: '工具调用',
    default_route: '默认模式', edition: '版本', decision_endpoint: '决策服务地址', managed_decision: '托管决策服务',
    default_tier: '策略默认组', auto_cross_tier_fallback: '自动跨组回退', max_total_attempts: '最多尝试次数', total_deadline_seconds: '总预算（秒）',
    advisor_enabled: '高级组顾问', synergy_cross_tier_fallback: '协同跨组回退', advisor_transcript_enabled: '本机顾问记录',
    advisor_prefer: '顾问顺序', default_space: '脱敏映射空间', order: '顺序',
  };
  function diffItem({path, before, after}) {
    const parts = path.split('/').filter(p => p && p !== 'config');
    const [section, ident] = parts, field = parts.at(-1);
    const known = [...draft.providers, ...saved.providers, ...candidates(), ...saved.config.candidates];
    const title = id => { const ref = known.find(item => item.id === id); return ref?.model || ref?.name || id; };
    const item = box('diff');
    if (['providers', 'candidates'].includes(section) && parts.length === 2 && !Array.isArray(before) && !Array.isArray(after)) {
      const record = after || before;
      const label = `${after ? '新增' : '移除'}${fieldNames[section]} · ${record.model || record.name}`;
      const detail = section === 'providers' ? [protocols[record.format], record.base_url, record.has_key ? '已设密钥' : '未设密钥']
        : [title(record.channel), tiers[record.tier], `优先级 ${record.priority}`, record.enabled ? '已启用' : '已停用',
          record.tool_calls && '工具调用', record.input_modalities.includes('image') && '图像输入'];
      item.append(el('strong', '', safe(label)), el('p', 'hint', safe(detail.filter(Boolean).join(' · '))));
    } else {
      const label = fieldNames[field] || $(`runtime-${field}`)?.labels?.[0]?.textContent || field;
      const owner = parts.length > 2 && section !== 'runtime' ? title(ident) : fieldNames[section];
      const display = v => {
        if (v == null) return field === 'advisor_prefer' ? '跟随高级组' : '—';
        if (field === 'has_key' && typeof v === 'boolean') return v ? '已设置' : '未设置';
        if (Array.isArray(v)) return v.map(id => ({ text: '文本', image: '图像' }[id] || title(id))).join('、');
        if (typeof v === 'boolean') return v ? '开' : '关';
        return ({ lite: 'Lite', full: 'Full', ...tiers, ...protocols })[v] || modeName(v);
      };
      item.append(el('strong', '', safe(`${owner} · ${label}`)), el('p', 'hint', safe(`${display(before)} → ${display(after)}`)));
    }
    return item;
  }
  async function preview() {
    if (busy || !dirty || conflict || stale || !validate()) return;
    showDialog('预览更改', '保存配置', null, el('p', 'hint', '正在校验本机配置…'));
    lock(true);
    try {
      const result = await api('/api/preview', payload());
      if (result.valid !== true || !Array.isArray(result.changes)) throw new Error('配置未通过校验，请检查填写内容。');
      const body = $('modal-body');
      body.replaceChildren(el('p', '', '保存会更新本机配置与凭据，应用后才会切换运行版本。'));
      for (const warning of result.warnings || []) body.append(el('p', 'notice warn', safe(warning)));
      for (const change of result.changes) body.append(diffItem(change));
      if (!result.changes.length && !secrets.size) { body.append(el('p', 'hint', '没有可保存的变更。')); return; }
      modalAction = async () => {
        const data = await api('/api/save', payload());
        if (!data.revision) throw new Error('服务未返回版本号，请刷新状态核对结果。');
        await reloadAfterWrite(enabled().length ? '配置已保存。应用后，网关才会使用新配置。' : '连接已保存。添加并启用模型后即可应用。');
      };
    } catch (err) { $('modal-body').replaceChildren(el('p', 'error', err.message)); }
    finally { lock(false); $('modal-confirm').disabled = !modalAction; }
  }
  function apply() {
    if (dirty || conflict || stale || busy) return;
    const caps = saved.capabilities;
    if (!caps?.backend || !caps?.policy) { notify('请在项目目录执行 ./install.sh 安装原生后端和策略引擎，再刷新状态。', 'warn'); return; }
    const forced = modes.find(([id]) => id === saved.runtime.default_route)?.[3];
    if (forced && !enabled(forced).length) { go('modes'); notify('默认模式没有可用模型，请切换默认模式或启用该组模型。', 'warn'); return; }
    const starting = !saved.runtimeRevision;
    showDialog(starting ? '启动本机网关？' : '应用已保存配置？', starting ? '确认启动' : '确认应用', async () => {
      const data = await api('/api/apply', { revision: saved.revision, confirm: true }, 110000);
      if (!data.applied) throw new Error(safe(data.message || '应用未完成，请检查运行环境后刷新状态。'));
      await reloadAfterWrite('已应用配置。复制接入地址和模型 ID，或先测试一个入口。', true);
    }, el('p', '', starting ? '使用已保存的配置启动网关。请仅在本机单用户环境使用。' : '重载网关可能中断正在执行的请求，建议等待当前请求结束再应用。'),
    el('pre', '', `${saved.gateway_url}\n默认：${modeName(saved.runtime.default_route)}`),
    saved.deployment.edition === 'full' && saved.deployment.managed_decision ? el('p', 'hint', '启动托管决策服务可能需要约两分钟。') : '');
  }
  function rollback() {
    if (dirty || busy || conflict || stale || !saved.can_rollback) return;
    showDialog('恢复上一份配置？', '确认回滚', async () => {
      await api('/api/rollback', { revision: saved.revision, confirm: true });
      await reloadAfterWrite('已恢复上一份保存的配置。请核对后按需应用。');
    }, el('p', '', '上一份备份会覆盖本机已保存的配置与凭据。运行中的网关保持原状，需单独应用。'));
  }
  function stopGateway() {
    if (busy || conflict || stale) return;
    showDialog('停止本机网关？', '确认停止', async () => {
      await api('/api/stop', { revision: saved.revision, confirm: true });
      await sync();
      notify('网关已停止。应用配置可重新启动。');
    }, el('p', '', '会中断进行中的请求，并取消下次自动启动。配置、控制台和本页草稿都会保留，需要时可再次应用配置。'));
  }
  function discard() {
    showDialog('放弃本页草稿？', '放弃草稿', async () => {
      if (conflict) await sync(true); else resetDraft();
      notify('已载入保存的配置。');
    }, el('p', '', '所有未保存的编辑和本次输入的密钥都会丢失。'));
  }
  async function exportConfig() {
    if (busy) return;
    $('export').disabled = true;
    try {
      const config = await api('/api/export');
      if (config.schema_version !== 2 || !Array.isArray(config.providers)) throw new Error('请检查控制台版本。');
      config.providers = config.providers.map(({ id, name, format, base_url, preset }) => ({ id, name, format, base_url, preset }));
      const blob = new Blob([JSON.stringify(config, null, 2)], { type: 'application/json' });
      const link = el('a'); link.href = URL.createObjectURL(blob); link.download = 'switchyard.json';
      link.click(); setTimeout(() => URL.revokeObjectURL(link.href), 60000);
      feedback($('migration-status'), '已请求下载本机保存的配置。', 'ok');
    } catch (err) { feedback($('migration-status'), err.message, 'error'); }
    finally { $('export').disabled = false; }
  }
  function importConfig() {
    const file = $('import-file').files[0]; $('import-file').value = '';
    if (!file || busy) return;
    showDialog('载入配置草稿？', '校验并载入', async () => {
      let doc;
      try {
        if (file.size > 1048576) throw new Error();
        doc = JSON.parse(await file.text());
        if (doc?.schema_version !== 2 || !Array.isArray(doc.providers) || doc.providers.some(p => 'api_key' in p)) throw new Error();
      } catch { throw new Error('请选择控制台导出的无密钥 JSON 配置（最大 1 MB）。'); }
      const { providers, config, runtime, deployment } = await api('/api/import', { revision: saved.revision, document: doc, confirm: true });
      if (!Array.isArray(providers) || !config?.policy || !Array.isArray(config.candidates) || !runtime?.advisor_privacy || !deployment) throw new Error('导入配置响应不完整。');
      clearSecrets();
      draft = { providers: providers.map(({ id, name, format, base_url, has_key, preset }) => ({ id, name, format, base_url, has_key, preset })), config, runtime, deployment };
      renderProviders(); renderSettings(); go('routes'); changed();
      notify(dirty ? '已载入草稿。请检查地址、补充密钥，再预览并保存。' : '导入内容与当前配置一致。');
    }, el('p', '', '仅在本机校验文件。只复用 ID、地址和协议都一致的本机凭据。需要另行预览、保存和应用。'),
    dirty ? el('p', 'notice warn', '校验通过后，本页未保存的编辑与密钥会被替换。') : '');
  }

  // Request summaries never need the advisor payload. Fetch it only on demand.
  function privacyTag(p) {
    if (p?.status === 'sanitized') return p.count ? 'hit' : 'clean';
    return ['disabled', 'not_called', 'failed'].includes(p?.status) ? p.status : 'unknown';
  }
  async function loadAdvisors() {
    if (busy) return;
    logType = 'advisors'; renderLogs();
    lock(true); feedback($('log-feedback'), '正在读取顾问记录…');
    try {
      const data = await api('/api/advisor/logs');
      if (!Array.isArray(data.entries)) throw new Error('顾问日志不完整，请重试。');
      advisorEntries = data.entries;
      if (logType === 'advisors') {
        renderLogs(); feedback($('log-feedback'), safe((data.warnings || []).join(' · ')), 'warn');
        $('updated-at').textContent = `最近读取顾问记录 ${clock()}`;
      }
    } catch (err) { if (logType === 'advisors') feedback($('log-feedback'), err.message, 'error'); }
    finally { lock(false); }
  }
  function renderLogs() {
    const advisors = logType === 'advisors';
    const usage = saved.usage;
    $('usage').hidden = advisors || !usage;
    if (usage && !advisors) {
      $('usage').replaceChildren();
      for (const [label, value] of [['请求数', usage.requests], ['输入 tokens', usage.input_tokens], ['输出 tokens', usage.output_tokens],
        ['缓存读取', usage.cache_read], ['已知费用', Number.isFinite(usage.known_cost_usd) ? `$${usage.known_cost_usd.toFixed(4)}` : null], ['未计价尝试', usage.unknown_attempts]]) {
        $('usage').append(box('', el('small', 'hint', label), el('strong', '', value?.toLocaleString() ?? '—')));
      }
    }
    $('requests-tab').setAttribute('aria-pressed', String(!advisors));
    $('advisors-tab').setAttribute('aria-pressed', String(advisors));
    $('log-hint').textContent = advisors ? '仅显示本机留存的顾问记录，可能含敏感内容。复制会写入系统剪贴板。' : '传输完成仅代表响应已送达。展开查看选组、回退与失败原因。';
    feedback($('log-feedback'), '');
    const logs = $('logs'); logs.replaceChildren();
    const entries = advisors ? advisorEntries : saved.logs;
    if (!entries) return;
    for (const item of entries) {
      const privacy = advisors ? item.privacy : item.advisor?.privacy;
      const category = privacyTag(privacy);
      if (!['all', category].includes($('privacy-filter').value)) continue;
      const label = { hit: `脱敏 ${privacy?.count} 项`, clean: '脱敏未命中', failed: '脱敏失败已拦截', disabled: '未开启脱敏', not_called: '未调用顾问', unknown: '' }[category];
      const model = advisors ? item.model : item.requestmodel;
      const chosen = item.attempts?.findLast(a => a.role !== 'advisor');
      const title = advisors ? saved.config.candidates.find(c => c.id === model)?.model || model : [modeName(model), chosen?.model].filter(Boolean).join(' → ');
      const stamp = new Date(advisors ? item.at : item.timestamp);
      const elapsed = advisors ? item.attempt?.latency_ms : item.total_latency_ms;
      const ok = advisors ? ['completed', 'legacy_completed'].includes(item.status) : item.transport_succeeded;
      const outcome = advisors ? ok ? '顾问已完成' : '顾问未完成' : ok == null ? '状态未确认' : ok ? '传输完成' : '传输失败';
      const detail = el('details', 'log-entry');
      const summary = el('summary');
      summary.append(box('log-title', el('strong', '', safe(title || '未记录模型')), el('small', 'hint', Number.isNaN(stamp.valueOf()) ? '—' : stamp.toLocaleString('zh-CN', { hour12: false }))),
        el('span', 'hint', label), el('span', 'badge ' + (ok ? 'ok' : 'warn'), outcome), el('span', 'hint', Number.isFinite(elapsed) ? `${elapsed} ms` : '—'));
      detail.append(summary);
      detail.addEventListener('toggle', () => {
        if (!detail.open || detail.childElementCount > 1) return;
        const body = box('log-body');
        const meta = el('dl');
        const attrs = advisors ? [['调用状态', item.attempt?.status], ['结束原因', item.attempt?.finish_reason], ['错误', item.attempt?.error]]
          : [['路由决策', item.decision_status], ['首选组', tiers[item.tier]], ['实际组', tiers[item.selectedtier]], ['跨组回退', item.cross_tier_fallback == null ? null : item.cross_tier_fallback ? '是' : '否'],
            ['决策错误', item.decision_error], ['错误', item.errors?.length ? item.errors : null], ['顾问', item.advisor?.skipped || item.consult_decision]];
        for (const [key, value] of [...attrs, ['脱敏原因', privacy?.reason]]) if (value != null) meta.append(el('dt', '', key), el('dd', '', safe(value)));
        body.append(meta);
        if (advisors) {
          if (item.capture_truncated || !ok) body.append(el('p', 'hint warn', '记录可能不完整。'));
          const content = item.inputAvailable && item.messages?.map(m => `${m.role}\n${m.content}`).join('\n\n');
          for (const [title, value] of [['外发输入', content], ['顾问输出', item.outputAvailable && item.advice]]) {
            body.append(el('h3', '', title), value ? copyValue(safe(value), title) : el('p', 'hint', '未留存此内容。'));
          }
        } else {
          for (const attempt of item.attempts || []) {
            const detailText = [attempt.role === 'advisor' ? '顾问' : '执行', attempt.model || attempt.candidate, attempt.status, Number.isFinite(attempt.latency_ms) ? `${attempt.latency_ms} ms` : '', attempt.error].filter(Boolean).join(' · ');
            body.append(el('p', 'attempt', safe(detailText)));
          }
        }
        detail.append(body);
      });
      logs.append(detail);
    }
    if (!logs.childElementCount) logs.append(el('div', 'empty', entries.length ? '暂无匹配记录，请调整脱敏筛选。' : advisors ? '暂无顾问记录。可在路由策略中按需开启记录。' : '暂无请求。应用后可在模式与接入页测试。'));
  }

  for (const slot of all('[data-icon]')) slot.append(icon(slot.dataset.icon));
  for (const b of all('[data-tab], [data-go]')) b.addEventListener('click', () => go(b.dataset.tab || b.dataset.go));
  $('edition').addEventListener('change', () => {
    draft.deployment.edition = $('edition').value;
    if (!isFull() && ['switchyard', 'switchyard-synergy'].includes(draft.runtime.default_route)) {
      draft.runtime.default_route = 'switchyard-policy'; notify('Lite 的默认模式已切换为策略路由。');
    }
    renderModes(); changed();
  });
  $('new-provider').addEventListener('click', () => showPresets(true));
  $('cancel-presets').addEventListener('click', () => showPresets(false));
  $('modal-cancel').addEventListener('click', closeDialog);
  $('modal-close').addEventListener('click', closeDialog);
  $('modal').addEventListener('cancel', event => { event.preventDefault(); if (!busy) closeDialog(); });
  $('modal-confirm').addEventListener('click', async () => {
    if (busy || !modalAction) return;
    const label = $('modal-confirm').textContent;
    lock(true); $('modal-error').hidden = true; $('modal-confirm').textContent = '处理中…';
    try { await modalAction(); closeDialog(); }
    catch (err) { feedback($('modal-error'), err.message, 'error'); }
    finally {
      $('modal-confirm').textContent = label; lock(false);
      if (conflict) notify('配置版本已变化，当前草稿已保留。核对后可放弃草稿，载入最新版本。', 'warn');
    }
  });
  $('preview').addEventListener('click', preview);
  $('apply').addEventListener('click', apply);
  $('rollback').addEventListener('click', rollback);
  $('stop').addEventListener('click', stopGateway);
  $('discard').addEventListener('click', discard);
  $('refresh').addEventListener('click', refresh);
  $('import').addEventListener('click', () => $('import-file').click());
  $('import-file').addEventListener('change', importConfig);
  $('export').addEventListener('click', exportConfig);
  $('privacy-filter').addEventListener('change', renderLogs);
  $('requests-tab').addEventListener('click', () => { logType = 'requests'; renderLogs(); });
  $('advisors-tab').addEventListener('click', loadAdvisors);
  $('connect').addEventListener('click', () => {
    if (busy || !$('access').value.trim()) return;
    access = $('access').value.trim(); $('access').value = '';
    try { sessionStorage.setItem(storageKey, access); } catch { /* Keep access in memory. */ }
    refresh();
  });
  $('access').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.isComposing) $('connect').click(); });
  window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });
  window.addEventListener('hashchange', () => go(location.hash.slice(1), false));
  async function start() {
    if (ticket) {
      try {
        const result = await fetch('/api/unlock', { method: 'POST', credentials: 'omit', redirect: 'error',
          cache: 'no-store', headers: { 'X-Open-Ticket': ticket }, signal: AbortSignal.timeout(5000) });
        if (result.ok) {
          access = (await result.json()).access;
          try { sessionStorage.setItem(storageKey, access); } catch { /* This tab only. */ }
        }
      } catch { /* Manual unlock remains available. */ }
      ticket = null;
    }
    $('unlock').hidden = !!access;
    renderPresets(); refresh();
  }
  start();
})();
