/* 多云供应商 Master-Detail 工作台、四态额度渲染与路由试算交互逻辑（纯 DOM 安全节点构建）。 */
(function attachProviderWorkbench(root) {
  'use strict';

  const PROVIDER_STATE_LABELS = Object.freeze({
    enabled: '已启用',
    draining: '停新',
    disabled: '已停用',
  });
  const QUOTA_SOURCE_LABELS = Object.freeze({
    official_api: '官方额度',
    fleet_counts: '实测用量',
    calibrated_ledger: '校准账本',
    local_estimate: '估算',
    unknown: '未知',
  });

  const COMPATIBLE = 'e2b_compatible';
  const ADVANCED_OPTIONS = new Set([
    'work_dir', 'upload_dir', 'native_code_interpreter', 'pause_mode', 'inventory_list',
    'allow_private_endpoint', 'metadata_filter', 'reconnect', 'extend_timeout',
  ]);
  const PRESET_COPY = Object.freeze({
    e2b: ['E2B', '官方 E2B 云沙箱'],
    freestyle: ['Freestyle', 'Freestyle 云沙箱'],
    blaxel: ['Blaxel', '按 Workspace 管理沙箱'],
  });

  const $ = (id) => document.getElementById(id);

  function el(tag, className, textContent) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (textContent !== undefined && textContent !== null) node.textContent = String(textContent);
    return node;
  }

  const usd = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', maximumFractionDigits: 3});

  function formatUsd(value) {
    if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
    return usd.format(value);
  }

  function formatDurationShort(sec) {
    if (typeof sec !== 'number' || !Number.isFinite(sec) || sec <= 0) return '0m';
    if (sec < 60) return `${Math.round(sec)}s`;
    if (sec < 3600) return `${Math.round(sec / 60)}m`;
    return `${(sec / 3600).toFixed(1)}h`;
  }

  function createController(deps) {
    let selectedProviderId = 'e2b';
    let lastSnapshot = null;
    let bound = false;
    let lastSimulate = null;
    let routingDirty = false;
    let routingSaving = false;
    let routingTesting = false;
    let providerSaving = false;
    let lastRoutingSignature = '';
    let prevMasterSignature = '';
    let prevSimulation = undefined;
    let prevDetailSignature = '';
    let accountReturnFocus = null;
    const openAccounts = new Set();

    function getProvider(pid) {
      const providers = Array.isArray(lastSnapshot?.providers) ? lastSnapshot.providers : [];
      return providers.find((p) => p.provider_id === pid) || null;
    }

    function configuredProviders(snapshot) {
      const configuredIds = new Set((Array.isArray(snapshot.accounts) ? snapshot.accounts : [])
        .map((account) => account.provider_id));
      if (Array.isArray(snapshot.keys) && snapshot.keys.length) configuredIds.add('e2b');
      return (Array.isArray(snapshot.providers) ? snapshot.providers : [])
        .filter((prov) => configuredIds.has(prov.provider_id) || Number(prov.account_count) > 0);
    }

    function providerPresets(snapshot) {
      return (Array.isArray(snapshot?.providers) ? snapshot.providers : []).flatMap((prov) => {
        const providerId = prov.provider_id;
        if (providerId === COMPATIBLE) return [
          {providerId, name: 'Novita AI', initials: 'N', description: 'E2B 兼容 · Phoenix', options: {preset: 'novita'}},
          {providerId, name: '自定义 E2B 兼容', initials: '自', description: '自定义域名或 API URL', options: {preset: 'custom'}},
        ];
        const [name, description] = PRESET_COPY[providerId] || [prov.display_name || providerId, ''];
        return [{providerId, name, initials: name.charAt(0).toUpperCase(), description, options: {}}];
      });
    }

    function renderPresetDialog() {
      const search = $('cloud-preset-search');
      const list = $('cloud-preset-list');
      if (!search || !list) return;
      const query = search.value.trim().toLowerCase();
      const choices = providerPresets(lastSnapshot).filter((preset) =>
        `${preset.name} ${preset.description} ${preset.providerId}`.toLowerCase().includes(query));
      list.replaceChildren(...choices.map((preset) => {
        const button = el('button', 'cloud-preset-option');
        button.type = 'button';
        const icon = el('span', 'cloud-preset-icon', preset.initials);
        icon.setAttribute('aria-hidden', 'true');
        const copy = el('span', 'cloud-preset-copy');
        copy.appendChild(el('strong', '', preset.name));
        if (preset.description) copy.appendChild(el('small', 'cloud-meta', preset.description));
        button.append(icon, copy);
        button.addEventListener('click', () => {
          $('cloud-preset-dialog')?.close();
          openAccountDialog(preset.providerId, null, preset, $('provider-add-btn'));
        });
        return button;
      }));
      const empty = $('cloud-preset-empty');
      if (empty) empty.hidden = Boolean(choices.length);
    }

    function openPresetDialog() {
      const dlg = $('cloud-preset-dialog');
      if (!dlg || dlg.open || !providerPresets(lastSnapshot).length) return;
      const search = $('cloud-preset-search');
      if (search) search.value = '';
      renderPresetDialog();
      deps.stopPolling?.();
      dlg.showModal();
      search?.focus();
    }

    function openAccountDialog(providerId, account = null, preset = null, trigger = null) {
      const dlg = $('account-dialog');
      if (!dlg || typeof dlg.showModal !== 'function') return;
      const pid = account?.provider_id || providerId || selectedProviderId;
      const targetProv = getProvider(pid);
      if (!targetProv || dlg.open) return;
      accountReturnFocus = trigger || document.activeElement;
      const providerName = preset?.name || targetProv.display_name || pid;

      $('account-id').value = account ? account.account_id : '';
      $('account-provider-id').value = pid;
      $('account-dialog-title').textContent = account
        ? `编辑账号 · ${providerName}`
        : `新增账号 · ${providerName}`;
      $('account-alias').value = account ? (account.alias || '') : '';
      $('account-alias').placeholder = preset ? `如 ${preset.name} 主账号` : '账号名称';
      $('account-lane').value = account ? (account.lane || 'free') : (targetProv.default_lane === 'paid' ? 'paid' : 'free');
      $('account-priority').value = String(account ? (account.priority || 100) : 50);
      $('account-state').value = account ? (account.state || 'enabled') : 'enabled';
      $('account-apikey').value = '';
      $('account-apikey').placeholder = account ? '留空不修改凭据' : '填写 API Key / Token';
      $('account-key-alias').value = '';

      const keyRow = $('account-secret-row');
      if (keyRow) keyRow.hidden = Boolean(account && account.readonly_keys);

      const optsContainer = $('account-extra-options');
      if (optsContainer) {
        optsContainer.replaceChildren();
        const schema = Array.isArray(targetProv?.config_schema) ? targetProv.config_schema : [];
        const existingOpts = account?.options || preset?.options || {};
        const optionsUi = new Map();
        const advanced = el('details', 'cloud-account-advanced');
        const advancedFields = el('div', 'form-stack');
        advanced.append(el('summary', '', '高级选项'), advancedFields);
        schema.forEach((field) => {
          const optKey = field && (field.key || field.name);
          if (!optKey) return;
          const wrap = el('div', 'form-field');
          if (field.type === 'bool' || field.type === 'boolean') {
            const toggleLbl = el('label', 'routing-toggle');
            toggleLbl.setAttribute('for', `acc-opt-${optKey}`);
            const chk = el('input');
            chk.id = `acc-opt-${optKey}`;
            chk.type = 'checkbox';
            chk.setAttribute('data-opt-key', optKey);
            chk.setAttribute('data-opt-type', 'bool');
            chk.checked = existingOpts[optKey] !== undefined ? Boolean(existingOpts[optKey]) : Boolean(field.default);
            toggleLbl.appendChild(chk);
            toggleLbl.appendChild(el('span', '', field.label || optKey));
            wrap.appendChild(toggleLbl);
            if (optKey === 'allow_private_endpoint') {
              wrap.appendChild(el('p', 'cloud-meta cloud-fee-note', '仅对你信任且有权访问的内网端点启用。'));
            }
          } else {
            const lbl = el('label', '', field.label || optKey);
            lbl.setAttribute('for', `acc-opt-${optKey}`);
            wrap.appendChild(lbl);

            if (field.type === 'select' && Array.isArray(field.options)) {
              const sel = el('select', 'select');
              sel.id = `acc-opt-${optKey}`;
              sel.setAttribute('data-opt-key', optKey);
              field.options.forEach((opt) => {
                const o = el('option', '', opt.label || opt.value);
                o.value = opt.value;
                sel.appendChild(o);
              });
              const storedCustomEndpoint = optKey === 'preset' && account && !existingOpts[optKey]
                && (existingOpts.domain || existingOpts.api_url || existingOpts.base_url);
              if (storedCustomEndpoint) {
                const oldValue = el('option', '', '沿用当前端点');
                oldValue.value = '';
                sel.appendChild(oldValue);
              }
              sel.value = storedCustomEndpoint ? '' : (existingOpts[optKey] ?? field.default ?? (field.options[0]?.value || ''));
              optionsUi.set(optKey, sel);
              wrap.appendChild(sel);
            } else {
              const inp = el('input', 'text-input mono');
              inp.id = `acc-opt-${optKey}`;
              inp.type = field.type === 'int' ? 'number' : 'text';
              if (field.type === 'int') inp.step = '1';
              inp.setAttribute('data-opt-key', optKey);
              inp.value = existingOpts[optKey] !== undefined ? String(existingOpts[optKey]) : String(field.default || '');
              if (field.placeholder) inp.placeholder = field.placeholder;
              optionsUi.set(optKey, inp);
              wrap.appendChild(inp);
            }
          }
          (ADVANCED_OPTIONS.has(optKey) ? advancedFields : optsContainer).appendChild(wrap);
        });
        if (advancedFields.children.length) optsContainer.appendChild(advanced);
        if (pid === COMPATIBLE) {
          const presetField = optionsUi.get('preset');
          const domainField = optionsUi.get('domain');
          const endpointField = optionsUi.get('api_url');
          const applyPresetHints = () => {
            const choice = presetField?.value || '';
            if (domainField) domainField.placeholder = ({
              novita: '默认 us-phx-1.sandbox.novita.ai',
              novita_legacy: '默认 sandbox.novita.ai',
              custom: '例如 sandbox.example.com',
            })[choice] || '沿用当前端点';
            if (endpointField) endpointField.placeholder = choice === 'custom' ? '例如 https://sandbox.example.com' : '留空使用当前渠道';
          };
          applyPresetHints();
          presetField?.addEventListener('change', applyPresetHints);
        }
      }

      if (typeof deps.stopPolling === 'function') deps.stopPolling();
      dlg.showModal();
      $('account-alias').focus();
    }

    function closeAccountDialog() {
      const dlg = $('account-dialog');
      if (dlg && dlg.open && typeof dlg.close === 'function') dlg.close();
      if (typeof deps.schedulePoll === 'function') deps.schedulePoll();
    }

    function openPromptDialog(title, placeholder, initialValue, onSubmit) {
      const dlg = $('input-modal');
      if (!dlg || typeof dlg.showModal !== 'function') return;
      $('input-modal-title').textContent = title;
      const field = $('input-modal-value');
      field.type = placeholder === 'secret' ? 'password' : 'text';
      field.value = initialValue !== undefined && initialValue !== null ? String(initialValue) : '';
      field.placeholder = placeholder === 'secret' ? 'API Key / Token' : (placeholder || '');
      const aliasField = $('input-modal-extra');
      aliasField.value = '';
      field.autocomplete = placeholder === 'secret' ? 'new-password' : 'off';
      aliasField.hidden = placeholder !== 'secret';
      const form = $('input-modal-form');
      const handler = (ev) => {
        ev.preventDefault();
        const value = field.value;
        const alias = aliasField.value;
        dlg.close();
        if (typeof onSubmit === 'function') onSubmit(value, alias);
      };
      form.addEventListener('submit', handler, {once: true});
      dlg.addEventListener('close', () => {
        form.removeEventListener('submit', handler);
        field.value = '';
        aliasField.value = '';
        if (typeof deps.schedulePoll === 'function') deps.schedulePoll();
      }, {once: true});
      if (typeof deps.stopPolling === 'function') deps.stopPolling();
      dlg.showModal();
      field.focus();
    }

    function providerStatus(prov) {
      if (prov.state === 'disabled') return ['已停用', ''];
      if (prov.state === 'draining') return ['停止新分配', 'warning'];
      if (prov.available === false) return ['运行环境异常', 'danger'];
      if (!prov.account_count) return ['未配置', ''];
      if (!prov.enabled_account_count) return ['无可用账号', 'warning'];
      const ready = (lastSnapshot?.accounts || []).filter((account) =>
        account.provider_id === prov.provider_id && account.effective_status === 'enabled');
      const failed = ready.filter((account) => account.last_check_ok === false).length;
      if (failed > 0) return failed === ready.length ? ['连接异常', 'danger'] : ['部分异常', 'warning'];
      return ['可用', ''];
    }

    function status(className, value, tone = '') {
      return el('span', `${className}${tone ? ` is-${tone}` : ''}`, value);
    }

    function effectiveAccountStatus(acc) {
      const effective = acc.effective_status || acc.state;
      if (acc.last_check_ok === false && effective === 'enabled') return ['连通异常', 'danger'];
      return ({
        enabled: ['可调度', ''],
        draining: ['停止新分配', 'warning'],
        disabled: ['已停用', ''],
        exhausted: ['额度耗尽', 'warning'],
        unconfigured: ['缺少凭据', 'warning'],
        cooldown: ['凭据冷却中', 'warning'],
      })[effective] || ['状态未知', ''];
    }

    function renderRouting(snapshot) {
      const routing = snapshot.routing || {strategy: 'free_first', allow_paid_fallback: false};
      const providers = Array.isArray(snapshot.providers) ? snapshot.providers : [];
      const configured = configuredProviders(snapshot);
      const enabledCount = configured.filter((provider) => provider.state === 'enabled' && provider.available === true && provider.enabled_account_count > 0).length;
      const summary = $('pool-summary');
      if (summary) summary.textContent = configured.length ? `${enabledCount} / ${configured.length} 个可调度` : '';
      const strategySelect = $('routing-strategy');
      const paidCheck = $('routing-paid-fallback');
      const signature = JSON.stringify([routing.strategy, Boolean(routing.allow_paid_fallback)]);
      if (!routingDirty && strategySelect && paidCheck) {
        strategySelect.value = routing.strategy || 'free_first';
        paidCheck.checked = Boolean(routing.allow_paid_fallback);
      }
      if (lastRoutingSignature && lastRoutingSignature !== signature) lastSimulate = null;
      lastRoutingSignature = signature;
      updateRoutingControls();

      const preview = $('routing-preview');
      if (!preview || lastSimulate === prevSimulation) return;
      prevSimulation = lastSimulate;
      preview.hidden = !lastSimulate;
      if (!lastSimulate) {
        preview.replaceChildren();
      } else if (lastSimulate.selected) {
        const selected = lastSimulate.selected;
        const provider = providers.find((item) => item.provider_id === selected.provider_id);
        const result = el('span', '', `预计命中：${provider?.display_name || selected.provider_id} / ${selected.alias}`);
        preview.replaceChildren(result);
        if (Array.isArray(lastSimulate.backups) && lastSimulate.backups.length) {
          const detail = el('details', 'cloud-simulation-list');
          detail.appendChild(el('summary', '', `${lastSimulate.backups.length} 个备选`));
          const list = el('ul');
          lastSimulate.backups.forEach((item) => {
            const service = providers.find((providerEntry) => providerEntry.provider_id === item.provider_id);
            list.appendChild(el('li', '', `${service?.display_name || item.provider_id} / ${item.alias}`));
          });
          detail.appendChild(list);
          preview.appendChild(detail);
        }
      } else {
        const note = el('span', 'is-warning', '当前无可调度账号');
        preview.replaceChildren(note);
        if (Array.isArray(lastSimulate.rejected) && lastSimulate.rejected.length) {
          const detail = el('details', 'cloud-simulation-list');
          detail.appendChild(el('summary', '', '查看原因'));
          const list = el('ul');
          lastSimulate.rejected.forEach((item) => list.appendChild(el('li', '', `${item.alias}：${item.reason}`)));
          detail.appendChild(list);
          preview.appendChild(detail);
        }
      }
    }

    function updateRoutingControls() {
      const fee = $('routing-fee-note');
      if (fee) fee.hidden = !$('routing-paid-fallback')?.checked;
      const save = $('routing-save');
      if (save) save.disabled = routingSaving || !lastSnapshot || !routingDirty;
      const test = $('routing-simulate');
      if (test) {
        test.disabled = routingTesting || !lastSnapshot || routingDirty;
        test.title = routingDirty ? '保存后试算' : '用当前调度策略试算，不创建实例';
      }
    }

    function selectProvider(id, fromList = false) {
      if (selectedProviderId === id || !lastSnapshot) return;
      selectedProviderId = id;
      render(lastSnapshot);
      if (fromList) $('provider-master-list')?.querySelector('[aria-pressed="true"]')?.focus();
    }

    function renderMasterList(snapshot) {
      const container = $('provider-master-list');
      const picker = $('cloud-provider-select');
      if (!container || !picker) return;
      const providers = configuredProviders(snapshot);
      const workbench = $('provider-workbench');
      const empty = $('cloud-empty-state');
      const newButton = $('provider-add-btn');
      if (newButton) newButton.disabled = !providerPresets(snapshot).length;
      if (workbench) workbench.hidden = !providers.length;
      if (empty) {
        empty.hidden = Boolean(providers.length);
        empty.textContent = providerPresets(snapshot).length ? '还没有配置云服务商' : '未发现可配置的云服务商';
      }
      if (!providers.some((p) => p.provider_id === selectedProviderId)) {
        selectedProviderId = providers[0]?.provider_id || '';
      }
      const focusProviderId = container.contains(document.activeElement) ? document.activeElement.dataset.providerId : null;
      const masterSignature = JSON.stringify([
        selectedProviderId, providers.map(p => [p.provider_id, p.display_name, p.state, p.available, p.account_count, p.enabled_account_count, providerStatus(p)[0]]),
      ]);
      if (masterSignature === prevMasterSignature) return;
      prevMasterSignature = masterSignature;

      const nodes = providers.map((prov) => {
        const name = prov.display_name || prov.provider_id;
        const [label, tone] = providerStatus(prov);
        const btn = el('button', 'cloud-provider-choice');
        btn.type = 'button';
        btn.dataset.providerId = prov.provider_id;
        btn.setAttribute('aria-pressed', String(prov.provider_id === selectedProviderId));
        btn.addEventListener('click', () => selectProvider(prov.provider_id, true));
        const icon = el('span', 'cloud-provider-icon', name.charAt(0).toUpperCase());
        icon.setAttribute('aria-hidden', 'true');
        const identity = el('span', 'cloud-provider-identity');
        identity.append(el('strong', '', name), el('span', 'cloud-meta', `${prov.account_count || 0} 个账号`));
        btn.append(icon, identity, status('cloud-status', label, tone));
        return btn;
      });
      container.replaceChildren(...(nodes.length ? nodes : [el('p', 'cloud-empty', '未发现云服务商')]));
      picker.replaceChildren(...(providers.length ? providers.map((prov) => {
        const opt = el('option', '', `${prov.display_name || prov.provider_id} · ${providerStatus(prov)[0]}`);
        opt.value = prov.provider_id;
        return opt;
      }) : [el('option', '', '未发现云服务商')]));
      picker.value = selectedProviderId;
      picker.disabled = !providers.length;
      if (focusProviderId) {
        nodes.find((node) => node.dataset.providerId === focusProviderId)?.focus();
      }
    }

    function renderCredentialList(acc) {
      const list = el('div', 'cloud-credential-list');
      const keys = Array.isArray(acc.credentials) ? acc.credentials : [];
      if (!keys.length) list.appendChild(el('p', 'cloud-empty', '未配置 API Key'));
      keys.forEach((cred) => {
        const row = el('div', 'cloud-credential');
        const meta = el('span', 'cloud-key-id');
        const name = cred.label || 'API Key';
        meta.appendChild(el('span', '', name));
        if (cred.fingerprint_short) meta.appendChild(el('span', 'cloud-meta mono', `···${cred.fingerprint_short}`));
        row.appendChild(meta);
        const cooldown = Number(cred.cooldown_seconds || 0);
        const state = cred.retired ? '停止分配' : cooldown > 0 ? `冷却 ${formatDurationShort(cooldown)}` : cred.available === true ? '可用' : '不可用';
        row.appendChild(status('cloud-status', state, cooldown > 0 && !cred.retired ? 'warning' : ''));
        if (!acc.readonly_keys) {
          const remove = el('button', 'btn btn--sm btn--text cloud-destructive', '移除');
          remove.type = 'button';
          remove.dataset.focusKey = `${acc.account_id}:${cred.cred_id}:remove`;
          remove.setAttribute('aria-label', `移除 ${name}`);
          remove.addEventListener('click', () => {
            deps.confirmManagement({
              title: '移除 API Key',
              message: `确认从「${acc.alias || acc.account_id}」移除「${name}」？该凭据将不再可用；如果还有绑定实例，请先确认实例可回收。`,
              confirmLabel: '移除',
              destructive: true,
            }, () => deps.manage(
              'write',
              {action: 'remove_credential', account_id: acc.account_id, cred_id: cred.cred_id},
              () => deps.showToast('凭据已移除', 'success'),
              {updateSnapshot: true, button: remove},
            ));
          });
          row.appendChild(remove);
        }
        list.appendChild(row);
      });
      return list;
    }

    function renderAccountCard(acc) {
      const card = el('details', 'cloud-account');
      card.open = openAccounts.has(acc.account_id);
      card.addEventListener('toggle', () => {
        if (card.open) openAccounts.add(acc.account_id);
        else openAccounts.delete(acc.account_id);
      });
      const summary = el('summary', 'cloud-account-summary');
      summary.dataset.focusKey = `${acc.account_id}:summary`;
      const name = acc.alias || acc.account_id;
      const [label, tone] = effectiveAccountStatus(acc);
      const identity = el('span', 'cloud-account-identity');
      const quota = acc.quota || {};
      const availableQuota = typeof quota.remaining_usd === 'number' && Number.isFinite(quota.remaining_usd)
        ? `余额 ${formatUsd(quota.remaining_usd)}` : '';
      const count = Number(acc.bound_sessions || 0);
      identity.append(el('strong', '', name),
        el('small', 'cloud-meta cloud-account-summary-metrics', [availableQuota, `${count} 台实例`].filter(Boolean).join(' · ')));
      summary.append(identity, status('cloud-status', label, tone), el('span', 'cloud-account-chevron'));
      card.appendChild(summary);
      const body = el('div', 'cloud-account-body');
      card.appendChild(body);
      const actions = el('div', 'cloud-account-actions');
      const button = (label, kind, handler, operation) => {
        const item = el('button', `btn btn--sm ${kind}`, label);
        item.type = 'button';
        item.dataset.focusKey = `${acc.account_id}:${operation}`;
        item.addEventListener('click', () => handler(item));
        actions.appendChild(item);
        return item;
      };
      button('测试连接', 'btn--tonal', (item) => {
        void deps.manage(
          'write',
          {action: 'test_account', account_id: acc.account_id},
          (res) => deps.showToast(
            res?.ok ? `连通正常 · ${res.latency_ms}ms` : `连接失败：${res?.error || '请检查凭据'}`,
            res?.ok ? 'success' : 'error',
          ),
          {updateSnapshot: true, button: item},
        );
      }, 'test');
      button('校准额度', 'btn--text', () => {
        openPromptDialog('校准剩余额度（USD）', '输入剩余美元数值，留空清除校准', acc.manual_remaining_usd ?? '', (raw) => {
          const textValue = String(raw || '').trim();
          const value = textValue === '' ? null : Number(textValue);
          if (value !== null && (!Number.isFinite(value) || value < 0)) {
            deps.showToast('请输入合法非负数字。', 'error');
            return;
          }
          void deps.manage(
            'write',
            {action: 'calibrate_quota', account_id: acc.account_id, remaining_usd: value},
            () => deps.showToast(value === null ? '已清除手动校准' : '额度校准已保存', 'success'),
            {updateSnapshot: true},
          );
        });
      }, 'calibrate');
      if (acc.source !== 'legacy_e2b') {
        button('编辑', 'btn--text', (item) => openAccountDialog(acc.provider_id, acc, null, item), 'edit');
        if (acc.source === 'sqlite') {
          button('删除', 'btn--text cloud-destructive', () => {
            deps.confirmManagement({
              title: '删除账号',
              message: `确认删除账号「${name}」和它保存的 API Key？如果还有绑定实例，请先确认实例可回收。`,
              confirmLabel: '删除',
              destructive: true,
            }, () => deps.manage(
              'write',
              {action: 'delete_account', account_id: acc.account_id},
              () => deps.showToast('账号已删除', 'success'),
              {updateSnapshot: true},
            ));
          }, 'delete');
        }
      }
      body.appendChild(actions);

      const q = acc.quota || {};
      const quotaSource = QUOTA_SOURCE_LABELS[q.quota_source || 'unknown'] || q.quota_source;
      const billing = ({free_tier: '免费额度', pay_as_you_go: '按量计费', subscription: '订阅'})[acc.billing_mode] || acc.billing_mode;
      const metrics = el('dl', 'cloud-account-metrics');
      const pair = (label, value, sub) => {
        const item = el('div');
        const val = el('dd', '', value);
        if (sub) val.appendChild(el('small', 'cloud-meta', sub));
        item.append(el('dt', '', label), val);
        metrics.appendChild(item);
      };
      pair('剩余额度', formatUsd(q.remaining_usd), quotaSource);
      pair('计费模式', billing || '—', acc.lane === 'paid' ? '付费调度' : '免费调度');
      pair('调度优先级', acc.priority ?? '—');
      pair('绑定实例', Number(acc.bound_sessions || 0));
      body.appendChild(metrics);

      const usage = el('p', 'cloud-meta cloud-account-usage',
        `本月 ${q.month_calls || 0} 次执行 · ${formatDurationShort(q.month_runtime_seconds || 0)} 运行`);
      if (q.saved_vm_limit > 0) {
        usage.appendChild(document.createTextNode(` · 保留实例 ${q.saved_vm_count || 0}/${q.saved_vm_limit}`));
      }
      body.appendChild(usage);
      if (acc.last_check_ok === false && acc.last_check_error) {
        body.appendChild(el('p', 'cloud-account-error is-danger', acc.last_check_error));
      }

      if (acc.source === 'legacy_e2b') {
        const mount = $('legacy-key-section');
        if (mount) body.appendChild(mount);
      } else {
        const keyHead = el('div', 'cloud-key-heading');
        const keyCount = Array.isArray(acc.credentials) ? acc.credentials.length : 0;
        keyHead.append(el('h4', '', 'API Key'), el('span', 'cloud-meta', keyCount ? `${keyCount} 把` : ''));
        if (!acc.readonly_keys) {
          const add = el('button', 'btn btn--sm btn--text', '添加密钥');
          add.type = 'button';
          add.dataset.focusKey = `${acc.account_id}:add-key`;
          add.addEventListener('click', () => {
            openPromptDialog('添加 API Key', 'secret', '', (raw, alias) => {
              const secret = String(raw || '').trim();
              if (!secret) {
                deps.showToast('API Key 不能为空。', 'error');
                return;
              }
              void deps.manage(
                'write',
                {action: 'add_credential', account_id: acc.account_id, secret, alias: String(alias || '').trim()},
                () => deps.showToast('凭据已保存', 'success'),
                {updateSnapshot: true},
              );
            });
          });
          keyHead.appendChild(add);
        } else {
          keyHead.appendChild(el('span', 'cloud-meta cloud-key-source', '通过插件配置管理'));
        }
        body.append(keyHead, renderCredentialList(acc));
      }
      return card;
    }

    function renderDetail(snapshot) {
      const prov = getProvider(selectedProviderId);
      const detail = $('cloud-provider-detail');
      const accList = $('account-list');
      const stateSelect = $('provider-state-select');
      const addButton = $('account-add-btn');
      const tech = $('cloud-provider-tech');
      if (!detail || !accList || !stateSelect || !addButton || !tech) return;
      const title = $('provider-detail-title');
      const info = $('provider-detail-status');
      const capsEl = $('provider-detail-caps');
      detail.setAttribute('aria-busy', 'false');
      stateSelect.disabled = !prov || providerSaving;
      addButton.disabled = !prov;
      tech.hidden = !prov;
      if (!prov) {
        title.textContent = '服务商详情';
        info.textContent = '';
        accList.replaceChildren(el('p', 'cloud-empty', '暂无可管理的服务商'));
        return;
      }
      if (!providerSaving) stateSelect.value = prov.state || 'enabled';
      title.textContent = prov.display_name || prov.provider_id;
      const [label, tone] = providerStatus(prov);
      const pieces = [prov.available === false && label !== '运行环境异常' ? '运行环境异常' : '',
        prov.active_sandboxes ? `运行 ${prov.active_sandboxes} 台` : '',
        prov.paused_sandboxes ? `休眠 ${prov.paused_sandboxes} 台` : ''].filter(Boolean);
      info.replaceChildren(status('cloud-status', label, tone));
      if (pieces.length) info.appendChild(document.createTextNode(` · ${pieces.join(' · ')}`));
      if (tech.dataset.providerRef !== prov.provider_id) {
        tech.open = false;
        tech.dataset.providerRef = prov.provider_id;
      }
      const hint = $('provider-detail-hint');
      hint.textContent = [prov.description, prov.free_tier_hint].filter(Boolean).join(' · ');
      hint.hidden = !hint.textContent;
      const caps = prov.capabilities || {};
      const rows = [
        ['运行环境', prov.available === false ? '不可用' : prov.available === true ? '就绪' : '未知'],
        ['生命周期', caps.pause_mode === 'none' ? '不支持休眠，操作会销毁实例' : caps.pause_mode ? '支持休眠' : '未知'],
        ['云端核对', caps.inventory_list ? '支持云端盘点' : '不支持批量盘点'],
        ['额度来源', caps.quota_query ? '支持云端查询' : '本地账本或校准'],
      ];
      capsEl.replaceChildren(...rows.map(([name, value]) => {
        const row = el('div', 'cloud-tech-row');
        row.append(el('span', 'cloud-meta', name), el('span', '', value));
        return row;
      }));

      const storage = $('cloud-legacy-storage');
      const accounts = (Array.isArray(snapshot.accounts) ? snapshot.accounts : []).filter((a) => a.provider_id === prov.provider_id);
      const legacy = $('legacy-key-section');
      const detailSignature = JSON.stringify([selectedProviderId, accounts, snapshot.keys?.length || 0]);
      if (detailSignature === prevDetailSignature) return;
      prevDetailSignature = detailSignature;
      const focusKey = accList.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
      if (storage && legacy) storage.appendChild(legacy);
      if (!accounts.length) {
        accList.replaceChildren(el('p', 'cloud-empty', '尚未配置账号'));
      } else {
        accList.replaceChildren(...accounts.map((acc) => renderAccountCard(acc)));
      }
      if (prov.provider_id === 'e2b' && legacy && !accounts.some((acc) => acc.source === 'legacy_e2b')
          && Array.isArray(snapshot.keys) && snapshot.keys.length) {
        // 旧版快照可没有账号列表：仍把旧凭据归在其默认账号下。
        const fallback = el('article', 'cloud-account cloud-account-body');
        fallback.append(el('h3', '', 'E2B 默认账号'), legacy);
        accList.appendChild(fallback);
      }
      if (focusKey) [...accList.querySelectorAll('[data-focus-key]')].find((node) => node.dataset.focusKey === focusKey)?.focus();
    }

    function renderExtensions(snapshot) {
      const extList = $('extension-list');
      if (extList) {
        const exts = Array.isArray(snapshot.extensions) ? snapshot.extensions : [];
        if (!exts.length) {
          extList.replaceChildren(el('span', 'muted small', '未发现第三方扩展包'));
        } else {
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
                () => deps.showToast(ext.approved ? '已卸载扩展' : '已加载外部扩展', 'success'),
                {updateSnapshot: true, button: btn},
              );
            });
            row.appendChild(btn);
            return row;
          }));
        }
      }
    }

    function bindOnce() {
      if (bound) return;
      bound = true;

      const markRoutingDirty = () => {
        if (!lastSnapshot) return;
        const routing = lastSnapshot?.routing || {};
        routingDirty = (($('routing-strategy')?.value || 'free_first') !== (routing.strategy || 'free_first')
          || Boolean($('routing-paid-fallback')?.checked) !== Boolean(routing.allow_paid_fallback));
        if (routingDirty) {
          lastSimulate = null;
          renderRouting(lastSnapshot);
        } else {
          updateRoutingControls();
        }
      };
      $('routing-strategy')?.addEventListener('change', markRoutingDirty);
      $('routing-paid-fallback')?.addEventListener('change', markRoutingDirty);

      $('routing-save')?.addEventListener('click', async () => {
        if (!routingDirty || routingSaving) return;
        const strategy = $('routing-strategy')?.value || 'free_first';
        const allowPaid = Boolean($('routing-paid-fallback')?.checked);
        routingSaving = true;
        updateRoutingControls();
        // Only persist via the existing dashboard action. Keep an unsaved draft on failure.
        await deps.manage(
          'write',
          {action: 'set_routing', strategy, allow_paid_fallback: allowPaid},
          () => {
            lastSimulate = null;
            routingDirty = false;
            deps.showToast('调度策略已保存', 'success');
          },
          {updateSnapshot: true},
        );
        routingSaving = false;
        updateRoutingControls();
      });

      $('routing-simulate')?.addEventListener('click', async () => {
        if (routingDirty || routingTesting) return;
        routingTesting = true;
        updateRoutingControls();
        await deps.manage(
          'write',
          {action: 'simulate_routing'},
          (res) => {
            lastSimulate = res || null;
            if (lastSnapshot) renderRouting(lastSnapshot);
          },
        );
        routingTesting = false;
        updateRoutingControls();
      });

      $('cloud-provider-select')?.addEventListener('change', (evt) => selectProvider(evt.target.value));
      $('provider-state-select')?.addEventListener('change', async (evt) => {
        const prov = getProvider(selectedProviderId);
        const control = evt.target;
        const state = control.value;
        if (!prov || providerSaving || prov.state === state) return;
        providerSaving = true;
        control.disabled = true;
        await deps.manage(
          'write',
          {action: 'set_provider_enabled', provider_id: prov.provider_id, state},
          () => deps.showToast(`${prov.display_name || prov.provider_id}：${PROVIDER_STATE_LABELS[state]}`, 'success'),
          {updateSnapshot: true},
        );
        providerSaving = false;
        renderDetail(lastSnapshot);
      });

      $('provider-add-btn')?.addEventListener('click', openPresetDialog);
      $('cloud-preset-search')?.addEventListener('input', renderPresetDialog);
      $('cloud-preset-close')?.addEventListener('click', () => $('cloud-preset-dialog')?.close());
      $('cloud-preset-dialog')?.addEventListener('close', () => deps.schedulePoll?.());
      $('account-add-btn')?.addEventListener('click', (evt) => openAccountDialog(selectedProviderId, null, null, evt.target));
      $('account-dialog-close')?.addEventListener('click', closeAccountDialog);
      $('account-cancel')?.addEventListener('click', closeAccountDialog);
      $('account-dialog')?.addEventListener('close', () => {
        $('account-apikey').value = '';
        $('account-key-alias').value = '';
        if (accountReturnFocus?.isConnected && !$('account-dialog')?.open) accountReturnFocus.focus();
        accountReturnFocus = null;
        if (typeof deps.schedulePoll === 'function') deps.schedulePoll();
      });
      $('account-form')?.addEventListener('submit', (ev) => {
        ev.preventDefault();
        const pid = $('account-provider-id')?.value || selectedProviderId;
        const accId = $('account-id')?.value || '';
        const alias = ($('account-alias')?.value || '').trim();
        if (!alias) {
          deps.showToast('请填写账号名称。', 'error');
          return;
        }
        const original = accId ? lastSnapshot?.accounts?.find((acc) => acc.account_id === accId) : null;
        const options = {...(original?.options || {})};
        const extraWrap = $('account-extra-options');
        const collectOptNodes = (node) => {
          if (!node) return;
          const k = node.getAttribute ? node.getAttribute('data-opt-key') : '';
          if (k) {
            if (node.type === 'checkbox' || (node.getAttribute && node.getAttribute('data-opt-type') === 'bool')) {
              options[k] = Boolean(node.checked);
            } else {
              const v = String(node.value || '').trim();
              if (v) options[k] = v;
              else delete options[k];
            }
          }
          if (node.children) {
            Array.from(node.children).forEach(collectOptNodes);
          }
        };
        if (extraWrap) collectOptNodes(extraWrap);
        if (!accId && pid === COMPATIBLE && options.preset === 'custom'
          && !(options.domain || options.api_url || options.base_url)) {
          deps.showToast('请填写兼容网关的域名或 API URL。', 'error');
          return;
        }
        const payload = {
          action: 'save_account',
          provider_id: pid,
          alias,
          lane: $('account-lane')?.value || 'free',
          priority: Math.max(1, Math.min(9999, Number($('account-priority')?.value) || 100)),
          state: $('account-state')?.value || 'enabled',
          options,
        };
        if (accId) {
          payload.account_id = accId;
          if (original?.billing_mode) payload.billing_mode = original.billing_mode;
        }
        const secretVal = ($('account-apikey')?.value || '').trim();
        if (secretVal) {
          payload.api_key = secretVal;
          const kAlias = ($('account-key-alias')?.value || '').trim();
          if (kAlias) payload.key_alias = kAlias;
        }
        void deps.manage(
          'write',
          payload,
          (result) => {
            selectedProviderId = pid;
            if (result?.account_id) openAccounts.add(result.account_id);
            closeAccountDialog();
            deps.showToast('账号配置已保存', 'success');
          },
          {updateSnapshot: true, button: $('account-save')},
        );
      });

      $('input-modal-cancel')?.addEventListener('click', () => {
        const dlg = $('input-modal');
        if (dlg && dlg.open) dlg.close();
        if (typeof deps.schedulePoll === 'function') deps.schedulePoll();
      });
      $('input-modal')?.addEventListener('cancel', () => {
        if (typeof deps.schedulePoll === 'function') deps.schedulePoll();
      });
    }

    function render(snapshot) {
      if (!snapshot || typeof snapshot !== 'object') return;
      lastSnapshot = snapshot;
      bindOnce();
      renderRouting(snapshot);
      renderMasterList(snapshot);
      renderDetail(snapshot);
      renderExtensions(snapshot);
    }

    return Object.freeze({render});
  }

  root.E2BPanelProviders = Object.freeze({
    createController,
    QUOTA_SOURCE_LABELS,
    PROVIDER_STATE_LABELS,
  });
})(window);
