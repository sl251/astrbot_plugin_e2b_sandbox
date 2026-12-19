/* 云服务：账号列表、凭据管理与新会话试算。 */
(function attachProviderWorkbench(root) {
  'use strict';

  const COMPATIBLE = 'e2b_compatible';
  const ADVANCED_OPTIONS = new Set([
    'work_dir', 'upload_dir', 'native_code_interpreter', 'pause_mode', 'inventory_list',
    'allow_private_endpoint', 'metadata_filter', 'reconnect', 'extend_timeout', 'runtime_url',
  ]);
  const PROVIDER_VISUAL = Object.freeze({
    e2b: {initials: 'E2', badgeClass: 'provider-badge--e2b'},
    freestyle: {initials: 'FS', badgeClass: 'provider-badge--freestyle'},
    novita: {initials: 'NV', badgeClass: 'provider-badge--novita'},
    e2b_compatible: {initials: '兼', badgeClass: 'provider-badge--novita'},
    blaxel: {initials: 'BX', badgeClass: 'provider-badge--blaxel'},
  });

  const $ = (id) => document.getElementById(id);
  const usdFmt = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', maximumFractionDigits: 2});

  function el(tag, className, textContent) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (textContent !== undefined && textContent !== null) node.textContent = String(textContent);
    return node;
  }

  function formatUsd(value) {
    if (typeof value !== 'number' || !Number.isFinite(value)) return '';
    return usdFmt.format(value);
  }

  function formatCooldown(sec) {
    if (typeof sec !== 'number' || !Number.isFinite(sec) || sec <= 0) return '';
    if (sec < 60) return `${Math.ceil(sec)}s`;
    return `${Math.ceil(sec / 60)}m`;
  }

  function visualFor(providerId, presetKey = '') {
    if (presetKey === 'novita') return PROVIDER_VISUAL.novita;
    if (Object.prototype.hasOwnProperty.call(PROVIDER_VISUAL, providerId)) {
      return PROVIDER_VISUAL[providerId];
    }
    const ch = String(providerId || '?').trim().charAt(0).toUpperCase() || '?';
    return {initials: ch, badgeClass: ''};
  }

  const STATES = {restricted: '受限', enabled: '可分配', draining: '停新', disabled: '停用', exhausted: '额度耗尽', cooldown: '冷却中',
    unconfigured: '未配置', missing: '缺少依赖', unavailable: '未加载'};
  const SOURCES = {official_api: '官方', calibrated_ledger: '校准估算', local_estimate: '本地估算', fleet_counts: '云端统计'};

  function button(label, handler, style = 'text') {
    const b = el('button', `btn btn--sm btn--${style}`, label);
    b.type = 'button';
    b.addEventListener('click', handler);
    return b;
  }

  function option(value, label) {
    const item = el('option', '', label);
    item.value = value;
    return item;
  }

  function presetKey(account) {
    if (account.provider_id !== COMPATIBLE) return account.provider_id;
    const opts = account.options || {};
    if (opts.preset) return opts.preset === 'custom' ? 'custom' : 'novita';
    return opts.domain || opts.api_url || opts.base_url ? 'custom' : 'novita';
  }

  function accountSource(account, provider) {
    const opts = account.options || {};
    const key = presetKey(account);
    const name = key === 'novita' ? 'Novita AI' : key === 'custom' ? '自定义兼容'
      : provider?.display_name || account.provider_id;
    const detail = opts.workspace || opts.domain || (account.readonly_keys ? '插件配置' : '');
    return [name, detail].filter(Boolean).join(' · ');
  }

  function accountLabel(account, provider) {
    return [account.alias || account.account_id, accountSource(account, provider)].join(' · ');
  }

  function quotaInfo(account) {
    const q = account.quota || {};
    if (q.quota_source === 'fleet_counts' && q.saved_vm_limit > 0) {
      return [`${q.saved_vm_count}/${q.saved_vm_limit} VM`, '云端统计'];
    }
    if (Number.isFinite(q.remaining_usd)) {
      return [formatUsd(q.remaining_usd), SOURCES[q.quota_source] || '来源未知'];
    }
    if (q.saved_vm_limit > 0 && Number.isFinite(q.saved_vm_count)) {
      return [`${q.saved_vm_count}/${q.saved_vm_limit} VM`, '本地记录'];
    }
    return ['未知', ''];
  }

  function pair(main, sub, cls = '') {
    const box = el('span', 'account-pair ' + cls);
    box.appendChild(el('span', '', main));
    if (sub) box.appendChild(el('span', 'muted small', sub));
    return box;
  }

  function accountState(account, provider) {
    if (!provider) return 'unavailable';
    if (provider.available === false) return 'missing';
    return account.effective_status || account.state;
  }

  function statusLabel(state) {
    const tone = state === 'enabled' ? 'running' : state === 'disabled' ? 'neutral' : 'paused';
    return el('span', `chip chip--${tone}`, STATES[state] || '未知');
  }

  function dotBadge(account) {
    const v = visualFor(account.provider_id, presetKey(account));
    const badge = el('span', 'provider-badge ' + v.badgeClass, v.initials);
    badge.setAttribute('aria-hidden', 'true');
    return badge;
  }

  // 试算只读取已保存的规则。快速切换群聊时丢弃旧结果，串行请求最后一次选择。
  function createRouting(deps, openAccount) {
    const group = $('routing-group');
    const result = $('routing-result');
    const preview = $('routing-preview');
    const toggle = $('routing-toggle');
    toggle?.addEventListener('click', () => {
      toggle.setAttribute('aria-expanded', String(toggle.getAttribute('aria-expanded') !== 'true'));
    });
    let snapshot;
    let inFlight = false;
    let revision = 0;
    const paidLabels = {off: '禁止自动付费', fallback: '仅免费不可用时付费', mixed: '混合调度'};
    function costNote() {
      const note = $('routing-cost');
      if (!note) return;
      const mode = $('routing-paid').value;
      note.textContent = mode === 'off' ? '仅指定付费账号的群可使用该账号。'
        : mode === 'fallback' || $('routing-strategy').value === 'free_first'
          ? '优先使用免费账号，均不可用时才会自动付费。'
          : '即使免费账号可用，也可能优先选中付费账号。';
    }
    $('routing-paid')?.addEventListener('change', costNote);
    $('routing-strategy')?.addEventListener('change', costNote);

    function reasonLabel(reason) {
      if (reason.startsWith('群策略指定账号')) return '群聊已指定其他账号';
      if (reason.startsWith('群策略指定')) return '群聊已指定其他供应商';
      return reason.replace('(Draining)', '').replace('付费保护锁已开启', '禁止自动付费');
    }

    function appendList(rows, rejected = false) {
      if (!rows.length) return;
      if (rejected) result.appendChild(el('h3', 'route-skipped', `已跳过 ${rows.length}`));
      const list = el('div', 'route-list');
      rows.forEach((item, index) => {
        const label = rejected ? reasonLabel(item.reason || '不可用') : index ? `备选 ${index}` : '首选';
        const row = button('', () => openAccount(item.account_id), !rejected && !index ? 'tonal' : 'text');
        row.className += ' route-option';
        const account = snapshot.accounts.find((a) => a.account_id === item.account_id);
        if (account) {
          const provider = snapshot.providers.find((p) => p.provider_id === account.provider_id);
          row.title = accountLabel(account, provider);
        }
        const sameName = snapshot.accounts.some((a) => a.account_id !== item.account_id && a.alias === item.alias);
        const name = sameName && row.title ? row.title : item.alias || item.account_id;
        row.append(el('span', 'route-name', name), el('span', 'route-reason', label));
        list.appendChild(row);
      });
      result.appendChild(list);
      if (rows.length > 3) {
        const toggle = button(`展开其余 ${rows.length - 3} 项`, () => {
          const expanded = list.classList.toggle('expanded');
          toggle.setAttribute('aria-expanded', String(expanded));
          toggle.textContent = expanded ? '收起' : `展开其余 ${rows.length - 3} 项`;
        });
        toggle.setAttribute('aria-expanded', 'false');
        result.appendChild(toggle);
      }
    }

    async function simulate() {
      const token = ++revision;
      if (!snapshot || !group || !result || $('tabpanel-keys')?.hidden || !snapshot.accounts?.length || inFlight) return;
      const selectedGroup = group.value;
      if (selectedGroup && snapshot.group_rules?.some((r) => r.group === selectedGroup && r.scope === 'disabled')) {
        preview.textContent = '已禁用';
        result.replaceChildren(el('span', 'muted small', '该群已禁用沙箱'));
        return;
      }
      inFlight = true;
      const payload = {action: 'simulate_routing'};
      if (selectedGroup) payload.group = selectedGroup;
      try {
        const ok = await deps.manage('routing', payload, (value) => {
          if (revision !== token) return;
          result.replaceChildren();
          preview.textContent = value.selected ? value.selected.alias : '无可用账号';
          if (value.selected) {
            if (value.selected.lane === 'paid' && !value.allow_paid_fallback) {
              result.appendChild(el('p', 'console-warning', '该群指定了付费账号'));
            }
            appendList([value.selected, ...(value.backups || [])]);
          } else result.appendChild(el('p', 'console-warning', '无可用账号'));
          appendList(value.rejected || [], true);
        });
        if (!ok && revision === token) {
          preview.textContent = '试算失败';
          result.replaceChildren(button('重试试算', simulate));
        }
      } finally {
        inFlight = false;
        if (revision !== token) void simulate();
      }
    }

    function render(snap) {
      snapshot = snap;
      if (!group) return;
      $('routing-panel').hidden = !snap.accounts?.length;
      const previous = group.value;
      const groups = new Set([...(snap.known_groups || []), ...(snap.group_rules || []).map((r) => r.group)]);
      group.replaceChildren(option('', '默认规则'), ...Array.from(groups).sort().map((id) => {
        const name = window.E2BPageAccess?.groupLabel(snap, id);
        return option(id, name ? [name.title, name.secondary].filter(Boolean).join(' · ') : id);
      }));
      group.value = groups.has(previous) ? previous : '';
      const strategy = $('routing-strategy');
      strategy.value = snap.routing?.strategy || 'free_first';
      const strategyLabel = Array.from(strategy.children).find((o) => o.value === strategy.value)?.textContent || '';
      const mode = snap.routing?.paid_mode || (snap.routing?.allow_paid_fallback ? 'mixed' : 'off');
      $('routing-summary').textContent = strategyLabel + ' · ' + paidLabels[mode];
      void simulate();
    }

    group?.addEventListener('change', () => {
      preview.textContent = '';
      result.replaceChildren(el('span', 'muted small', '试算中…'));
      void simulate();
    });
    $('routing-edit')?.addEventListener('click', () => {
      if (!snapshot) return;
      deps.cancelRead();
      deps.stopPolling();
      $('routing-strategy').value = snapshot.routing.strategy;
      $('routing-paid').value = snapshot.routing.paid_mode || (snapshot.routing.allow_paid_fallback ? 'mixed' : 'off');
      costNote();
      $('routing-feedback').hidden = true;
      $('routing-dialog').showModal();
    });
    $('routing-form')?.addEventListener('submit', (event) => {
      event.preventDefault();
      void deps.manage('write', {
        action: 'set_routing', strategy: $('routing-strategy').value, paid_mode: $('routing-paid').value,
        allow_paid_fallback: $('routing-paid').value !== 'off',
      }, () => deps.closeDialog($('routing-dialog')), {updateSnapshot: true, button: $('routing-save')});
    });
    return {render, simulate};
  }

  function createController(deps) {
    const drawer = $('account-detail');
    const editor = $('key-add-dialog');
    const routing = createRouting(deps, openAccount);
    let lastSnapshot;
    let selectedId = '';
    let formTarget = null;
    let presets = [];
    let busy = false;
    let lastRows = '';
    let promptSave;
    let savedId = '';
    let testing = false;

    async function testAccounts(ids, control) {
      if (testing || busy) return;
      testing = true;
      const label = control.textContent;
      let passed = 0;
      control.disabled = true;
      try {
        for (const [index, id] of ids.entries()) {
          control.textContent = ids.length === 1 ? '测试中…' : (index + 1) + ' / ' + ids.length;
          const ok = await deps.manage('write', {action: 'test_account', account_id: id}, (res) => {
            if (res.ok) passed++;
            if (ids.length === 1 && $('account-next-text') && savedId === id) {
              $('account-next-text').textContent = res.ok ? '连接成功 · ' + res.latency_ms + ' ms'
                : '连接失败，请打开账号检查 Key';
            }
          });
          if (!ok && ids.length === 1) return;
        }
        await deps.refresh();
        deps.showToast('连接成功 ' + passed + ' / ' + ids.length + ' 个账号', passed === ids.length ? 'success' : 'error');
      } finally {
        testing = false;
        control.disabled = false;
        control.textContent = label;
      }
    }

    $('test-accounts')?.addEventListener('click', (event) => {
      const ids = lastSnapshot.accounts.filter(a => a.credentials?.some(c => !c.retired)).map(a => a.account_id);
      if (!ids.length) return deps.showToast('没有启用的 Key', 'error');
      void testAccounts(ids, event.currentTarget);
    });
    $('account-test-now')?.addEventListener('click', (event) => {
      if (savedId) void testAccounts([savedId], event.currentTarget);
    });
    $('account-next-close')?.addEventListener('click', () => { $('account-next').hidden = true; savedId = ''; });
    $('account-access')?.addEventListener('click', () => deps.switchTab('groups', true));
    $('account-preview')?.addEventListener('click', () => {
      $('routing-toggle').setAttribute('aria-expanded', 'true');
      $('routing-group').value = '';
      void routing.simulate();
      $('routing-group').focus();
      $('routing-panel').scrollIntoView({block: 'nearest'});
    });

    function routeStatus(a, provider) {
      const state = accountState(a, provider);
      const eligible = lastSnapshot.default_route?.eligible;
      return state === 'enabled' && eligible && !eligible.includes(a.account_id) ? 'restricted' : state;
    }

    function getProvider(id) {
      return lastSnapshot.providers?.find((p) => p.provider_id === id);
    }

    function getAccount(id) {
      return lastSnapshot.accounts?.find((a) => a.account_id === id);
    }

    function openDialog(dialog) {
      deps.stopPolling();
      deps.cancelRead();
      dialog.showModal();
    }

    function renderRows() {
      const accounts = lastSnapshot?.accounts || [];
      const query = $('account-search').value.trim().toLowerCase();
      const filter = $('account-provider').value;
      const state = $('account-status').value;
      const visible = accounts.filter((a) => {
        const p = getProvider(a.provider_id);
        const status = routeStatus(a, p);
        if (filter && filter !== a.provider_id) return false;
        if (state === 'other' ? ['enabled', 'draining', 'disabled'].includes(status) : state && status !== state) return false;
        return !query || accountLabel(a, p).toLowerCase().includes(query);
      });
      const empty = $('cloud-empty-state');
      empty.hidden = visible.length > 0;
      $('account-list').hidden = !visible.length;
      empty.textContent = !accounts.length ? '暂无云账号' : '无匹配账号';
      const rows = visible.map((a) => {
        const provider = getProvider(a.provider_id);
        const label = accountSource(a, provider);
        const status = routeStatus(a, provider);
        const running = (a.credentials || []).reduce((n, c) => n + (c.running_sessions || 0), 0);
        const health = !a.credential_count ? '无 Key' : a.last_check_ok == null ? '未测试' : a.last_check_ok ? '连接成功' : '连接失败';
        return {health, checked: a.last_checked_at, id: a.account_id, pid: a.provider_id, name: a.alias || a.account_id, label, status, running,
          active: a.active_credential_count || 0, total: a.credential_count || 0, quota: quotaInfo(a), paid: a.lane === 'paid'};
      });
      const signature = JSON.stringify(rows);
      if (signature === lastRows) return;
      lastRows = signature;
      $('account-rows').replaceChildren(...rows.map((r) => {
        const row = button('', (event) => {
          if (r.running && event?.target === running) deps.showInstances(getAccount(r.id), true);
          else openAccount(r.id);
        });
        row.className = 'account-grid account-row';
        row.dataset.accountId = r.id;
        row.dataset.providerId = r.pid;
        const title = el('span', 'account-title');
        title.append(dotBadge(getAccount(r.id)), pair(r.name, r.label + (r.paid ? ' · 付费' : '')));
        row.title = `${r.name} · ${r.label}`;
        const count = el('span', 'account-count mono', `${r.active} / ${r.total}`);
        const running = el('span', 'account-live mono', r.running);
        count.setAttribute('aria-label', `可用 Key ${r.active} / ${r.total}`);
        running.setAttribute('aria-label', `运行中 ${r.running}`);
        const state = el('span', 'account-state');
        const health = el('span', r.health === '连接失败' ? 'cloud-error' : 'muted', r.health);
        if (r.checked) health.title = '上次测试 ' + new Date(r.checked * 1000).toLocaleString();
        state.append(statusLabel(r.status), health);
        if (r.running) {
          running.className += ' account-live-link';
          running.title = '查看运行实例';
        }
        row.append(title, state, pair(...r.quota, 'account-quota'), count, running, el('span', 'muted', '›'));
        return row;
      }));
    }

    function openAccount(id) {
      if (!getAccount(id) || drawer.open) return;
      selectedId = id;
      $('account-feedback').hidden = true;
      drawDetail();
      $('account-body').scrollTop = 0;
      openDialog(drawer);
    }

    function write(payload, control, after = () => {}) {
      return deps.manage('write', payload, after, {button: control, updateSnapshot: true});
    }

    function editValue(title, value, save, numeric = false) {
      const field = $('input-modal-value');
      field.type = numeric ? 'number' : 'text';
      field.value = value ?? '';
      field.placeholder = numeric ? '美元，留空清除校准' : 'Key 备注';
      field.maxLength = 40;
      field.min = '0';
      field.step = '0.0001';
      $('input-modal-title').textContent = title;
      $('input-feedback').hidden = true;
      promptSave = save;
      openDialog($('input-modal'));
      field.focus();
    }

    function credentialRow(a, c) {
      const label = c.alias || c.label || 'Key';
      const writable = a.source === 'sqlite' && !a.readonly_keys;
      const row = el('div', 'key-row' + (c.retired ? ' is-retired' : ''));
      const info = el('div', 'key-row-main');
      const details = [];
      if (c.fingerprint_short) details.push('···' + c.fingerprint_short.slice(-4));
      if (c.retired) details.push('已停用');
      else if (c.cooldown_seconds > 0) details.push('冷却 ' + formatCooldown(c.cooldown_seconds));
      if (c.running_sessions) details.push(`${c.running_sessions} 运行`);
      if (c.last_check_ok === true && Number.isFinite(c.latency_ms)) details.push(`${c.latency_ms}ms`);
      info.appendChild(pair(label, details.join(' · ')));
      if (c.last_check_ok === false) info.appendChild(el('span', 'cloud-error', c.last_check_error || '连接失败'));
      const actions = el('div', 'key-row-actions');
      const target = {account_id: a.account_id, cred_id: c.cred_id};
      const test = button('测活', () => {
        void deps.manage('write', {action: 'test_account', ...target}, (res) => {
          deps.showToast(res.ok ? `${label} · ${res.latency_ms}ms` : res.error || '连接失败', res.ok ? 'success' : 'error');
        }, {updateSnapshot: true, button: test, labelNode: test, busyLabel: '测试中'});
      });
      actions.appendChild(test);
      if (writable) {
        actions.appendChild(button('改名', () => editValue('修改 Key 备注', label,
          (alias) => ({action: 'update_credential', ...target, alias}))));
      }
      if (writable || (a.source === 'legacy_e2b' && c.key_ref)) {
        const toggle = el('input', 'native-switch');
        toggle.type = 'checkbox';
        toggle.setAttribute('role', 'switch');
        toggle.setAttribute('aria-label', `启停 ${label}`);
        toggle.checked = !c.retired;
        toggle.addEventListener('change', async () => {
          const retired = !toggle.checked;
          const ok = await write(writable ? {action: 'update_credential', ...target, retired}
            : {action: 'set_key', key_ref: c.key_ref, retired}, toggle);
          if (!ok) toggle.checked = !c.retired;
        });
        actions.appendChild(toggle);
      }
      if (writable) {
        const remove = button('移除', () => deps.confirmManagement({
          parent: drawer, title: '移除 Key', message: `从「${a.alias}」移除「${label}」？`, destructive: true, confirmLabel: '移除',
        }, () => write({action: 'remove_credential', ...target}, remove)), 'text-danger');
        remove.disabled = Boolean(c.bound_sessions);
        if (remove.disabled) remove.title = '仍有绑定实例';
        actions.appendChild(remove);
      }
      row.append(info, actions);
      return row;
    }

    function buildPresets(snapshot) {
      const providers = Array.isArray(snapshot?.providers) ? snapshot.providers : [];
      return providers.flatMap((prov) => {
        const pid = prov.provider_id;
        if (pid === COMPATIBLE) {
          return [
            {key: 'novita', providerId: pid, name: 'Novita AI', visual: visualFor(pid, 'novita'), options: {preset: 'novita'}},
            {key: 'custom', providerId: pid, name: '自定义兼容', visual: visualFor(pid, 'custom'), options: {preset: 'custom'}},
          ];
        }
        return [{
          key: pid,
          providerId: pid,
          name: prov.display_name || pid,
          visual: visualFor(pid),
          options: {},
        }];
      });
    }

    function stateControls(a, provider = null) {
      const states = el('div', 'seg-group seg-group--stretch');
      states.setAttribute('role', 'group');
      states.setAttribute('aria-label', provider ? '供应商状态' : '账号状态');
      for (const [state, title] of [['enabled', '启用'], ['draining', '停新'], ['disabled', '停用']]) {
        const b = button(title, () => {
          if ((provider || a).state === state) return;
          const apply = () => write(provider
            ? {action: 'set_provider_enabled', provider_id: provider.provider_id, state}
            : {...accountPayload(a), state}, b);
          if (provider || state === 'disabled') {
            const message = provider
              ? `将${title}「${provider.display_name}」的全部 ${provider.account_count} 个账号。`
              : `停用「${a.alias}」？已绑定 ${a.bound_sessions || 0} 个实例。`;
            deps.confirmManagement({parent: drawer, title: provider ? '供应商状态' : '账号状态',
              message, confirmLabel: title, destructive: state === 'disabled'}, apply);
          } else void apply();
        });
        b.className = 'seg-btn';
        b.setAttribute('aria-pressed', String((provider || a).state === state));
        states.appendChild(b);
      }
      return states;
    }

    function drawDetail() {
      const a = getAccount(selectedId);
      if (!a) {
        if (drawer.open) void deps.closeDialog(drawer);
        return;
      }
      const p = getProvider(a.provider_id);
      $('account-title').textContent = a.alias || a.account_id;
      $('account-subtitle').textContent = accountSource(a, p);
      const section = () => el('section', 'instance-detail-section');
      const overview = section();
      const line = el('div', 'cloud-line');
      const quota = a.quota || {};
      line.appendChild(pair(...quotaInfo(a), 'account-quota'));
      if (!quota.saved_vm_limit && quota.quota_source !== 'official_api') {
        line.appendChild(button('校准余额', () => editValue(`校准余额 · ${a.alias}`, a.manual_remaining_usd,
          (raw) => ({action: 'calibrate_quota', account_id: a.account_id, remaining_usd: raw === '' ? null : Number(raw)}), true)));
      }
      const info = el('div', 'cloud-line');
      info.appendChild(el('span', 'small muted',
        `${a.lane === 'paid' ? '付费' : '免费'} · 优先级 ${a.priority} · 绑定 ${a.bound_sessions || 0} 台`));
      if (p && a.source !== 'config') info.appendChild(button('编辑账号', () => openEditor('edit', a)));
      overview.append(line, info);
      if (Number.isFinite(quota.remaining_usd) && quota.hourly_usd > 0) {
        const hours = quota.remaining_usd / quota.hourly_usd;
        overview.appendChild(el('span', 'muted small', '按每小时 $' + quota.hourly_usd +
          ' 估算，单台还可运行约 ' + hours.toLocaleString('zh-CN', {maximumFractionDigits: 1}) + ' 小时'));
      }
      if (routeStatus(a, p) === 'restricted') {
        const why = quota.saved_full ? '休眠实例已满，请检查绑定实例。'
          : a.lane === 'paid' && !lastSnapshot.routing?.allow_paid_fallback
            ? '自动付费已关闭。指定此账号的群仍可使用。' : '默认规则未选中此账号，请查看调度试算。';
        overview.appendChild(el('span', 'console-warning', why));
      }
      if (a.last_checked_at) {
        overview.appendChild(el('span', a.last_check_ok ? 'muted small' : 'cloud-error',
          '上次测试 ' + new Date(a.last_checked_at * 1000).toLocaleString() +
          (a.last_check_ok ? ' · 连接成功' : ' · ' + (a.last_check_error || '连接失败'))));
      }
      if (a.bound_sessions) overview.appendChild(button('查看绑定实例', async () => {
        await deps.closeDialog(drawer);
        deps.showInstances(a, false);
      }));
      if (p && a.source !== 'config') overview.appendChild(stateControls(a));
      const creds = section();
      const head = el('div', 'cloud-line');
      head.appendChild(el('h3', '', `API Key · ${a.credential_count}`));
      if (a.source === 'sqlite' && !a.readonly_keys) {
        head.appendChild(button('+ 添加 Key', () => openEditor('key', a), 'tonal'));
      } else head.appendChild(el('span', 'muted small', '来自插件配置'));
      creds.append(head, ...(a.credentials || []).map((c) => credentialRow(a, c)));
      const nodes = [overview, creds];
      if (p) {
        const all = el('details', 'cloud-advanced');
        all.append(el('summary', '', `供应商 · ${p.display_name}（${STATES[p.state] || p.state}）`), stateControls(a, p));
        nodes.push(all);
      }
      const groups = (lastSnapshot.group_rules || []).filter(r => r.provider_policy === 'account:' + a.account_id);
      if (groups.length) {
        const bindings = el('details', 'cloud-advanced');
        bindings.appendChild(el('summary', '', groups.length + ' 个群仍在使用，查看绑定'));
        for (const rule of groups) bindings.appendChild(button(rule.group, async () => {
          await deps.closeDialog(drawer);
          deps.switchTab('groups');
          deps.openGroupDialog(rule.group);
        }));
        nodes.push(bindings);
      }
      if (a.source === 'sqlite' && !a.bound_sessions) {
        const bound = groups.length > 0;
        const remove = button('删除账号', () => deps.confirmManagement({
          parent: drawer, title: '删除账号', message: `删除「${a.alias}」及其 ${a.credential_count} 把 Key？`,
          confirmLabel: '删除', destructive: true,
        }, () => write({action: 'delete_account', account_id: a.account_id}, remove, () => deps.closeDialog(drawer))), 'text-danger');
        remove.disabled = Boolean(bound);
        if (bound) remove.title = '仍有群聊绑定';
        nodes.push(remove);
      }
      $('account-body').replaceChildren(...nodes);
    }

    function accountPayload(a) {
      const {account_id, provider_id, alias, lane, state, priority, billing_mode, options} = a;
      return {action: 'save_account', account_id, provider_id, alias, lane, state, priority, billing_mode, options};
    }

    function renderFields(preset, existing) {
      const container = $('account-options');
      container.replaceChildren();
      const provider = getProvider(preset.providerId);
      const values = {...(existing?.options || preset.options)};
      if (preset.providerId === COMPATIBLE && !values.preset) values.preset = preset.key;
      const advanced = el('details', 'cloud-advanced');
      const fields = el('div', 'form-stack');
      advanced.append(el('summary', '', '高级选项'), fields);
      const controls = new Map();
      for (const field of provider?.config_schema || []) {
        const key = field.name || field.key;
        if (!key || (provider.provider_id === COMPATIBLE && key === 'preset' && !existing)) continue;
        const primary = (key === 'workspace' && provider.provider_id === 'blaxel')
          || (key === 'domain' && preset.key === 'custom') || field.required;
        const parent = primary || (existing && !ADVANCED_OPTIONS.has(key)) ? container : fields;
        const bool = ['bool', 'boolean'].includes(field.type);
        const choice = field.type === 'select' && Array.isArray(field.options);
        const control = el(choice ? 'select' : 'input', choice ? 'select' : bool ? 'native-switch' : 'text-input');
        control.id = 'account-opt-' + key;
        control.setAttribute('data-opt-key', key);
        const value = values[key] ?? field.default;
        if (choice) {
          control.replaceChildren(...field.options.map((item) => option(item.value, item.label || item.value)));
          control.value = value ?? field.options[0]?.value ?? '';
        } else if (bool) {
          control.type = 'checkbox';
          control.setAttribute('role', 'switch');
          control.checked = Boolean(value);
        } else {
          control.type = field.type === 'int' ? 'number' : 'text';
          control.placeholder = field.placeholder || '';
          control.value = value ?? '';
          control.autocomplete = 'off';
        }
        const box = el('div', bool ? 'cloud-line' : 'form-field');
        const label = el('label', '', field.label || key);
        label.setAttribute('for', control.id);
        box.append(label, control);
        parent.appendChild(box);
        controls.set(key, {control, required: field.required, bool});
      }
      if (fields.children.length) container.appendChild(advanced);
      container.hidden = !controls.size;
      formTarget.controls = controls;
    }

    function choosePreset(preset) {
      if (busy || formTarget.preset?.key === preset.key) return;
      if ($('key-add-secrets').value.trim()) {
        deps.confirmManagement({parent: editor, title: '切换供应商？',
          message: '将清空已填写的 Key 和供应商专属选项。', confirmLabel: '切换'}, () => {
          $('key-add-secrets').value = '';
          choosePreset(preset);
        });
        return;
      }
      formTarget.preset = preset;
      $('key-add-secrets').value = '';
      const names = new Set(lastSnapshot.accounts.map((a) => a.alias));
      let name = preset.name;
      for (let i = 2; names.has(name); i++) name = preset.name + ' ' + i;
      $('account-name').placeholder = name;
      $('key-add-feedback').hidden = true;
      renderPresets();
      renderFields(preset);
    }

    function renderPresets() {
      const query = $('provider-search').value.trim().toLowerCase();
      const matches = presets.filter((p) => `${p.name} ${p.providerId}`.toLowerCase().includes(query));
      const grid = $('key-add-provider-grid');
      grid.replaceChildren(...matches.map((p) => {
        const b = button('', () => choosePreset(p));
        b.className = 'provider-picker-item';
        b.setAttribute('aria-pressed', String(p.key === formTarget.preset?.key));
        b.append(el('span', `provider-badge provider-badge--sm ${p.visual.badgeClass}`, p.visual.initials), el('span', '', p.name));
        return b;
      }));
      if (!matches.length) grid.appendChild(el('span', 'muted small', '无匹配供应商'));
    }

    function openEditor(mode, account = null) {
      if (busy || editor.open) return;
      const create = mode === 'new';
      const keyOnly = mode === 'key';
      formTarget = {mode, account};
      $('key-add-title').textContent = create ? '添加账号' : keyOnly ? `添加 Key · ${account.alias}` : '编辑账号';
      $('key-add-provider-wrap').hidden = !create;
      $('account-fields').hidden = keyOnly;
      $('credential-fields').hidden = mode === 'edit';
      $('key-alias-field').hidden = !keyOnly;
      $('provider-search').value = '';
      $('provider-search').hidden = presets.length <= 6;
      $('key-add-feedback').hidden = true;
      $('account-options').replaceChildren();
      $('account-name').value = account?.alias || '';
      $('account-lane').value = account?.lane || 'free';
      $('account-priority').value = account?.priority ?? 50;
      $('key-add-alias').value = '';
      $('key-add-secrets').value = '';
      if (create) {
        if (!presets.length) return;
        choosePreset(presets[0]);
      } else if (!keyOnly) {
        formTarget.preset = {key: presetKey(account), providerId: account.provider_id};
        renderFields(formTarget.preset, account);
      }
      openDialog(editor);
      $(keyOnly ? 'key-add-secrets' : 'account-name').focus();
    }

    function readAccount(target) {
      const {preset, account, controls} = target;
      const payload = account ? accountPayload(account) : {action: 'save_account', provider_id: preset.providerId, state: 'enabled'};
      payload.alias = $('account-name').value.trim() || account?.alias || $('account-name').placeholder;
      payload.priority = Number($('account-priority').value);
      payload.lane = $('account-lane').value;
      payload.options = {...(account?.options || preset.options)};
      for (const [key, {control, required, bool}] of controls) {
        const raw = String(control.value).trim();
        if (required && !bool && !raw) {
          control.focus();
          deps.showToast('请填写必填项', 'error');
          return null;
        }
        if (bool) payload.options[key] = control.checked;
        else if (raw) payload.options[key] = control.type === 'number' ? Number(raw) : raw;
        else delete payload.options[key];
      }
      if (payload.provider_id === COMPATIBLE && payload.options.preset === 'custom'
          && !payload.options.domain && !payload.options.api_url && !payload.options.base_url) {
        deps.showToast('请填写兼容域名或 API URL', 'error');
        return null;
      }
      return payload;
    }

    function parseEntries() {
      const alias = $('key-add-alias').value.trim();
      const lines = $('key-add-secrets').value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
      return lines.map((raw, i) => {
        const named = /^([^=]{1,40})=\s*([^=\s]\S*)$/.exec(raw);
        const name = alias && lines.length > 1 ? `${alias} #${i + 1}` : alias;
        return {secret: named ? named[2] : raw, alias: named ? named[1].trim() : name, raw};
      });
    }

    async function submitEditor(event) {
      event.preventDefault();
      if (!formTarget || busy) return;
      const target = formTarget;
      const {mode, account} = target;
      const submit = $('key-add-submit');
      if (submit.disabled) return;
      const entries = mode === 'edit' ? [] : parseEntries();
      const payload = mode === 'key' ? null : readAccount(target);
      if (mode !== 'key' && !payload) return;
      if (mode === 'edit' && account.lane !== 'paid' && payload.lane === 'paid' && !target.confirmedPaid) {
        const count = lastSnapshot.group_rules?.filter(r => r.provider_policy === 'account:' + account.account_id).length;
        if (count) {
          deps.confirmManagement({parent: editor, title: '将绑定账号改为付费？',
            message: count + ' 个群直接绑定此账号，即使自动付费已关闭也可能产生费用。',
            confirmLabel: '确认修改'}, () => {
            target.confirmedPaid = true;
            editor.querySelector('form').requestSubmit();
          });
          return;
        }
      }
      target.confirmedPaid = false;
      if (mode !== 'edit' && (!entries.length || entries.some((item) => item.secret.length > 512 || item.alias.length > 40))) {
        deps.showToast(!entries.length ? '请填写 API Key' : 'Key 或备注超长', 'error');
        return;
      }
      busy = true;
      submit.disabled = true;
      $('key-add-cancel').disabled = $('key-add-close').disabled = true;
      let id = account?.account_id;
      let saved = 0;
      try {
        if (mode === 'edit') {
          await write(payload, null, () => deps.closeDialog(editor));
          return;
        }
        // 创建账号与追加凭据是两个不同的动作。后续请求只使用明确的 account_id。
        if (mode === 'new') {
          const first = entries[0];
          const ok = await deps.manage('write', {...payload, api_key: first.secret, key_alias: first.alias},
            (res) => { id = res.account_id; });
          if (!ok || !id) return;
          saved = 1;
        }
        while (saved < entries.length) {
          const {secret, alias} = entries[saved];
          const ok = await deps.manage('write', {action: 'add_credential', account_id: id, secret, alias}, () => {});
          if (!ok) break;
          saved++;
        }
        if (saved === entries.length) {
          await deps.closeDialog(editor);
          deps.showToast(`已添加 ${saved} 把 Key`, 'success');
        } else if (saved > 0) {
          // 重试只提交剩余凭据，避免重复创建账号。
          formTarget = {mode: 'key', account: {account_id: id}};
          $('key-add-title').textContent = '继续添加 Key';
          $('key-add-provider-wrap').hidden = $('account-fields').hidden = true;
          $('key-add-secrets').value = entries.slice(saved).map((item) => item.raw).join('\n');
          deps.showToast(`已保存 ${saved} 把，剩余 ${entries.length - saved} 把未保存`, 'error');
        }
        if (mode === 'new' && saved > 0) {
          $('account-search').value = $('account-status').value = $('account-provider').value = '';
        }
        if (saved > 0) await deps.refresh();
        if (mode === 'new' && saved === entries.length && $('account-next') && getAccount(id)) {
          savedId = id;
          $('account-next-text').textContent = getAccount(id).alias + ' 已保存';
          $('account-next').hidden = false;
        }
      } finally {
        busy = false;
        submit.disabled = false;
        $('key-add-cancel').disabled = $('key-add-close').disabled = false;
      }
    }

    function renderExtensions(snapshot) {
      const section = $('settings-ext-section');
      const extList = $('extension-list');
      if (!extList) return;
      const exts = Array.isArray(snapshot?.extensions) ? snapshot.extensions : [];
      if (section) section.hidden = exts.length === 0;
      if (!exts.length) {
        extList.replaceChildren();
        return;
      }
      extList.replaceChildren(...exts.map((ext) => {
        const epName = ext.entry_point || ext.name || '';
        const row = el('div', 'ext-row');
        const left = el('div', 'ext-info');
        left.appendChild(el('span', 'mono', `${ext.package}:${epName}`));
        left.appendChild(el('span', ext.loaded ? 'chip chip--running' : 'chip chip--neutral',
          ext.loaded ? '已加载' : (ext.approved ? '已批准' : '未授权')));
        if (ext.error) {
          const errTag = el('span', 'chip chip--danger', '异常');
          errTag.title = ext.error;
          left.appendChild(errTag);
        }
        row.appendChild(left);
        const btn = el('button', ext.approved ? 'btn btn--sm btn--text-danger' : 'btn btn--sm btn--tonal',
          ext.approved ? '卸载' : '批准加载');
        btn.type = 'button';
        btn.addEventListener('click', () => {
          void deps.manage(
            'write',
            {action: 'set_extension', package: ext.package, entry_point: epName, approved: !ext.approved},
            () => deps.showToast(ext.approved ? '已卸载扩展' : '已加载扩展', 'success'),
            {updateSnapshot: true, button: btn},
          );
        });
        row.appendChild(btn);
        return row;
      }));
    }

    function render(snapshot) {
      lastSnapshot = snapshot;
      presets = buildPresets(snapshot);
      const accounts = snapshot.accounts || [];
      $('provider-add-btn').disabled = !presets.length;
      $('account-count').textContent = accounts.length;
      if ($('test-accounts')) $('test-accounts').hidden = !accounts.length;
      if (savedId && !getAccount(savedId)) { $('account-next').hidden = true; savedId = ''; }
      $('account-tools').hidden = accounts.length < 2;
      const select = $('account-provider');
      const previous = select.value;
      const providers = (snapshot.providers || []).filter((p) => accounts.some((a) => a.provider_id === p.provider_id));
      select.replaceChildren(option('', '全部供应商'), ...providers.map((p) => option(p.provider_id, p.display_name)));
      select.value = providers.some((p) => p.provider_id === previous) ? previous : '';
      if (accounts.length < 2) {
        $('account-search').value = '';
        $('account-status').value = select.value = '';
      }
      renderRows();
      if (drawer.open) drawDetail();
      renderExtensions(snapshot);
      routing.render(snapshot);
    }

    for (const [name, dialog] of [['account', drawer], ['key-add', editor], ['input-modal', $('input-modal')], ['routing', $('routing-dialog')]]) {
      for (const suffix of ['close', 'cancel']) {
        $(`${name}-${suffix}`)?.addEventListener('click', () => deps.closeDialog(dialog));
      }
      dialog.addEventListener('close', deps.schedulePoll);
    }
    $('provider-add-btn').addEventListener('click', () => openEditor('new'));
    $('account-search').addEventListener('input', renderRows);
    $('account-provider').addEventListener('change', renderRows);
    $('account-status').addEventListener('change', renderRows);
    $('provider-search').addEventListener('input', () => {
      if (busy) return;
      const query = $('provider-search').value.trim().toLowerCase();
      const first = presets.find((p) => `${p.name} ${p.providerId}`.toLowerCase().includes(query));
      if (first && first.key !== formTarget.preset?.key) choosePreset(first);
      else renderPresets();
      $('key-add-submit').disabled = !first;
    });
    $('key-add-form').addEventListener('submit', submitEditor);
    editor.addEventListener('cancel', (event) => { if (busy) event.preventDefault(); });
    editor.addEventListener('close', () => {
      $('key-add-secrets').value = '';
      $('key-add-submit').disabled = false;
      formTarget = null;
    });
    $('input-modal-form').addEventListener('submit', (event) => {
      event.preventDefault();
      const input = $('input-modal-value');
      const value = input.value.trim();
      if (input.type === 'number' && (input.validity?.badInput || !Number.isFinite(Number(value)) || Number(value) < 0)) {
        deps.showToast('余额必须是非负数', 'error');
        return;
      }
      void write(promptSave(value), $('input-modal-submit'), () => deps.closeDialog($('input-modal')));
    });
    return Object.freeze({render, simulate: routing.simulate});
  }

  root.E2BPanelProviders = Object.freeze({createController, visualFor, accountLabel});
})(window);
