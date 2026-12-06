/* 方案 A 极简卡片平铺多云工作台（供应商 → 多把 Key，零嵌套、零调度策略、纯 DOM 安全构建）。 */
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

  function createController(deps) {
    let lastSnapshot = null;
    let bound = false;
    let prevCardsSig = '';
    let selectedPreset = null;
    let settingsTarget = null;
    let savingKeyAdd = false;
    let savingSettings = false;
    // 本地缓存单次会话内的测活延迟（后端同步后以快照值为准）
    const localLatency = new Map();

    function closeDialog(dlg) {
      if (!dlg || !dlg.open) return;
      if (typeof deps.closeDialog === 'function') deps.closeDialog(dlg);
      else if (typeof dlg.close === 'function') dlg.close();
    }

    function getProvider(pid) {
      const list = Array.isArray(lastSnapshot?.providers) ? lastSnapshot.providers : [];
      return list.find((p) => p.provider_id === pid) || null;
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

    /* 将后端的 providers + accounts + legacy keys 扁平汇聚为“已添加云商卡片”列表。
       未添加任何凭据/账号的云商绝不显示在界面上。 */
    function buildProviderCards(snapshot) {
      const providers = Array.isArray(snapshot?.providers) ? snapshot.providers : [];
      const accounts = Array.isArray(snapshot?.accounts) ? snapshot.accounts : [];
      const legacyKeys = Array.isArray(snapshot?.keys) ? snapshot.keys : [];
      const legacyByRef = new Map(legacyKeys.map((k) => [k.key_ref, k]));
      const cards = [];

      providers.forEach((prov) => {
        const pid = prov.provider_id;
        const provAccounts = accounts.filter((a) => a.provider_id === pid);
        const hasLegacyFallback = pid === 'e2b' && legacyKeys.length > 0 && !provAccounts.some((a) => a.source === 'legacy_e2b');
        if (!provAccounts.length && !hasLegacyFallback) return;

        // 区分 Novita AI 与自定义 E2B 兼容，避免共用一个卡片造成端点混淆
        if (pid === COMPATIBLE) {
          const buckets = new Map();
          provAccounts.forEach((acc) => {
            const opts = acc.options || {};
            const isNovita = opts.preset === 'novita' || opts.preset === 'novita_legacy'
              || (!opts.preset && !opts.domain && !opts.api_url && !opts.base_url);
            const bKey = isNovita ? 'novita' : 'custom';
            if (!buckets.has(bKey)) buckets.set(bKey, []);
            buckets.get(bKey).push(acc);
          });
          buckets.forEach((groupAccs, bKey) => {
            const card = assembleCard(prov, groupAccs, legacyByRef, [], bKey);
            if (card) cards.push(card);
          });
          return;
        }

        const card = assembleCard(prov, provAccounts, legacyByRef, hasLegacyFallback ? legacyKeys : [], pid);
        if (card) cards.push(card);
      });
      return cards;
    }

    function assembleCard(prov, groupAccounts, legacyByRef, fallbackLegacyKeys, presetKey) {
      const pid = prov.provider_id;
      const items = [];
      let runningTotal = 0;

      groupAccounts.forEach((acc) => {
        const quota = acc.quota || {};
        const creds = Array.isArray(acc.credentials) ? acc.credentials : [];
        creds.forEach((cred, idx) => {
          const legacyMeta = cred.key_ref ? legacyByRef.get(cred.key_ref) : null;
          const retired = legacyMeta ? Boolean(legacyMeta.retired) : Boolean(cred.retired);
          const cooldown = Math.max(Number(cred.cooldown_seconds || 0), Number(legacyMeta?.cooldown_seconds || 0));
          const running = Number(cred.running_sessions || 0);
          const bound = Math.max(Number(cred.bound_sessions || 0), Number(legacyMeta?.bound_sessions || 0));
          const cacheKey = `${acc.account_id}:${cred.cred_id}`;
          const latencyMs = typeof cred.latency_ms === 'number'
            ? cred.latency_ms
            : (localLatency.has(cacheKey) ? localLatency.get(cacheKey) : null);
          const checkOk = cred.last_check_ok !== undefined && cred.last_check_ok !== null
            ? Boolean(cred.last_check_ok)
            : (acc.last_check_ok === false ? false : (acc.last_check_ok === true ? true : null));
          const checkErr = cred.last_check_error || (checkOk === false ? (acc.last_check_error || '') : '');
          runningTotal += running;
          items.push({
            account: acc,
            accountId: acc.account_id,
            credId: cred.cred_id,
            keyRef: cred.key_ref || '',
            label: cred.alias || cred.label || `${prov.display_name || pid} #${idx + 1}`,
            tail: cred.fingerprint_short || '',
            retired,
            cooldown,
            running,
            bound,
            readonlyKeys: Boolean(acc.readonly_keys),
            isLegacy: acc.source === 'legacy_e2b',
            canDelete: acc.source === 'sqlite' && !acc.readonly_keys,
            canRename: acc.source === 'sqlite' && !acc.readonly_keys,
            canToggle: acc.source === 'legacy_e2b' ? Boolean(cred.key_ref) : (acc.source === 'sqlite' && !acc.readonly_keys),
            quota,
            latencyMs,
            checkOk,
            checkErr,
          });
        });
      });

      // 兼容仅含旧版 snapshot.keys 但无 accounts 的快照形态
      fallbackLegacyKeys.forEach((key, idx) => {
        items.push({
          account: {account_id: 'e2b_legacy', provider_id: 'e2b', source: 'legacy_e2b', readonly_keys: true, options: {}, quota: {}},
          accountId: 'e2b_legacy',
          credId: key.key_ref || `legacy_${idx}`,
          keyRef: key.key_ref || '',
          label: key.alias || key.label || `Key #${idx + 1}`,
          tail: '',
          retired: Boolean(key.retired),
          cooldown: Number(key.cooldown_seconds || 0),
          running: Number(key.bound_sessions || 0),
          bound: Number(key.bound_sessions || 0),
          readonlyKeys: true,
          isLegacy: true,
          canDelete: false,
          canRename: false,
          canToggle: Boolean(key.key_ref),
          quota: {},
          latencyMs: null,
          checkOk: null,
          checkErr: '',
        });
      });

      // 若完全没有 Key 且没有活跃 SQLite 账号，则不展示该云商
      if (!items.length && !groupAccounts.length) return null;

      const name = presetKey === 'novita'
        ? 'Novita AI'
        : presetKey === 'custom'
          ? (groupAccounts[0]?.options?.domain || '自定义兼容')
          : (prov.display_name || pid);

      const writableAccount = groupAccounts.find((a) => a.source === 'sqlite') || groupAccounts[0] || null;
      const enabled = prov.state !== 'disabled' && (groupAccounts.length ? groupAccounts.some((a) => a.state !== 'disabled') : true);
      const activeSandboxes = Math.max(runningTotal, presetKey === pid ? Number(prov.active_sandboxes || 0) : runningTotal);

      return {
        key: `${pid}:${presetKey}`,
        providerId: pid,
        presetKey,
        provider: prov,
        name,
        visual: visualFor(pid, presetKey),
        enabled,
        activeSandboxes,
        accounts: groupAccounts,
        writableAccount,
        items,
      };
    }

    function openPromptDialog(title, placeholder, initialValue, onSubmit, inputType = 'text') {
      const dlg = $('input-modal');
      if (!dlg || typeof dlg.showModal !== 'function') return;
      $('input-modal-title').textContent = title;
      const field = $('input-modal-value');
      field.type = inputType;
      if (inputType === 'number') {
        field.step = '0.01';
        field.min = '0';
      } else {
        field.removeAttribute('step');
        field.removeAttribute('min');
      }
      field.value = initialValue !== undefined && initialValue !== null ? String(initialValue) : '';
      field.placeholder = placeholder || '';
      const form = $('input-modal-form');
      const handler = (ev) => {
        ev.preventDefault();
        const val = field.value;
        closeDialog(dlg);
        if (typeof onSubmit === 'function') onSubmit(val);
      };
      form.addEventListener('submit', handler, {once: true});
      dlg.addEventListener('close', () => {
        form.removeEventListener('submit', handler);
        field.value = '';
        deps.schedulePoll?.();
      }, {once: true});
      deps.stopPolling?.();
      dlg.showModal();
      field.focus();
      field.select?.();
    }

    /* ==================== 添加 Key 弹窗（选云商图标格 + 批量粘贴多 Key） ==================== */
    function renderRequiredOptsForPreset(preset) {
      const wrap = $('key-add-required-opts');
      if (!wrap) return;
      wrap.replaceChildren();
      if (!preset) {
        wrap.hidden = true;
        return;
      }
      const prov = getProvider(preset.providerId);
      const existingAcc = (Array.isArray(lastSnapshot?.accounts) ? lastSnapshot.accounts : [])
        .find((a) => a.provider_id === preset.providerId && a.source === 'sqlite'
          && (preset.providerId !== COMPATIBLE || (preset.key === 'novita') === (a.options?.preset !== 'custom')));
      // 仅对 Blaxel(workspace) 和自定义 E2B 兼容(domain) 在首次接入时展示核心必填项
      const neededKeys = preset.providerId === 'blaxel'
        ? ['workspace']
        : (preset.key === 'custom' ? ['domain'] : []);
      const schema = Array.isArray(prov?.config_schema) ? prov.config_schema : [];
      const existingOpts = existingAcc?.options || {};
      const fields = neededKeys
        .filter((k) => !existingOpts[k])
        .map((k) => schema.find((f) => (f.key || f.name) === k))
        .filter(Boolean);

      if (!fields.length) {
        wrap.hidden = true;
        return;
      }
      wrap.hidden = false;
      fields.forEach((field) => {
        const k = field.key || field.name;
        const box = el('div', 'form-field');
        const lbl = el('label', '', field.label || k);
        lbl.setAttribute('for', `key-add-opt-${k}`);
        const inp = el('input', 'text-input mono');
        inp.id = `key-add-opt-${k}`;
        inp.type = 'text';
        inp.setAttribute('data-req-opt', k);
        inp.placeholder = k === 'workspace' ? 'Workspace 名称' : 'sandbox.example.com';
        box.append(lbl, inp);
        wrap.appendChild(box);
      });
    }

    function renderPresetGrid(presets) {
      const grid = $('key-add-provider-grid');
      if (!grid) return;
      grid.replaceChildren(...presets.map((preset) => {
        const btn = el('button', 'provider-picker-item');
        btn.type = 'button';
        btn.setAttribute('aria-pressed', String(selectedPreset && selectedPreset.key === preset.key));
        const badge = el('span', `provider-badge provider-badge--sm ${preset.visual.badgeClass}`, preset.visual.initials);
        badge.setAttribute('aria-hidden', 'true');
        btn.append(badge, el('span', '', preset.name));
        btn.addEventListener('click', () => {
          selectedPreset = preset;
          renderPresetGrid(presets);
          renderRequiredOptsForPreset(preset);
        });
        return btn;
      }));
    }

    function openKeyAddDialog(lockedPresetKey = '') {
      const dlg = $('key-add-dialog');
      if (!dlg || typeof dlg.showModal !== 'function' || dlg.open) return;
      const presets = buildPresets(lastSnapshot);
      if (!presets.length) return;
      selectedPreset = presets.find((p) => p.key === lockedPresetKey || p.providerId === lockedPresetKey) || presets[0];

      const pickerWrap = $('key-add-provider-wrap');
      if (pickerWrap) pickerWrap.hidden = Boolean(lockedPresetKey);
      $('key-add-title').textContent = lockedPresetKey ? `添加 Key · ${selectedPreset.name}` : '添加 API Key';
      $('key-add-secrets').value = '';
      $('key-add-alias').value = '';
      if (!lockedPresetKey) renderPresetGrid(presets);
      renderRequiredOptsForPreset(selectedPreset);

      deps.stopPolling?.();
      dlg.showModal();
      $('key-add-secrets').focus();
    }

    /* ==================== 云商连接设置弹窗（仅低频端点与镜像） ==================== */
    function openProviderSettingsDialog(card) {
      const dlg = $('provider-settings-dialog');
      if (!dlg || typeof dlg.showModal !== 'function' || dlg.open || !card) return;
      settingsTarget = card;
      $('provider-settings-title').textContent = `${card.name} · 设置`;
      const container = $('provider-settings-fields');
      container.replaceChildren();

      const prov = card.provider;
      const schema = Array.isArray(prov?.config_schema) ? prov.config_schema : [];
      const primaryAcc = card.writableAccount || card.accounts[0] || null;
      const existingOpts = (primaryAcc && primaryAcc.options && typeof primaryAcc.options === 'object')
        ? primaryAcc.options
        : (card.presetKey === 'novita' ? {preset: 'novita'} : {});

      const advancedDetails = el('details', 'cloud-advanced');
      const advFields = el('div', 'form-stack');
      advancedDetails.append(el('summary', '', '高级选项'), advFields);

      schema.forEach((field) => {
        const key = field && (field.key || field.name);
        if (!key) return;
        const targetBox = ADVANCED_OPTIONS.has(key) ? advFields : container;

        if (field.type === 'bool' || field.type === 'boolean') {
          const row = el('label', 'cloud-bool-row');
          row.setAttribute('for', `pset-${key}`);
          row.appendChild(el('span', '', field.label || key));
          const chk = el('input', 'native-switch');
          chk.id = `pset-${key}`;
          chk.type = 'checkbox';
          chk.setAttribute('role', 'switch');
          chk.setAttribute('data-opt-key', key);
          chk.setAttribute('data-opt-type', 'bool');
          chk.checked = existingOpts[key] !== undefined ? Boolean(existingOpts[key]) : Boolean(field.default);
          row.appendChild(chk);
          targetBox.appendChild(row);
          return;
        }

        const box = el('div', 'form-field');
        const lbl = el('label', '', field.label || key);
        lbl.setAttribute('for', `pset-${key}`);
        box.appendChild(lbl);

        if (field.type === 'select' && Array.isArray(field.options)) {
          const sel = el('select', 'select');
          sel.id = `pset-${key}`;
          sel.setAttribute('data-opt-key', key);
          field.options.forEach((opt) => {
            const o = el('option', '', opt.label || opt.value);
            o.value = opt.value;
            sel.appendChild(o);
          });
          sel.value = existingOpts[key] ?? field.default ?? (field.options[0]?.value || '');
          box.appendChild(sel);
        } else {
          const inp = el('input', 'text-input mono');
          inp.id = `pset-${key}`;
          inp.type = field.type === 'int' ? 'number' : 'text';
          if (field.type === 'int') inp.step = '1';
          inp.setAttribute('data-opt-key', key);
          inp.value = existingOpts[key] !== undefined ? String(existingOpts[key]) : String(field.default || '');
          if (field.placeholder) inp.placeholder = field.placeholder;
          box.appendChild(inp);
        }
        targetBox.appendChild(box);
      });

      if (advFields.children.length) container.appendChild(advancedDetails);
      if (!container.children.length) {
        container.appendChild(el('p', 'muted small', '暂无可调连接项'));
      }

      deps.stopPolling?.();
      dlg.showModal();
    }

    /* ==================== 单把 Key 行渲染 ==================== */
    function renderKeyRow(item, card) {
      const row = el('div', item.retired ? 'key-row is-retired' : 'key-row');
      const main = el('div', 'key-row-main');

      const dotClass = item.retired
        ? 'dot'
        : item.checkOk === false
          ? 'dot dot--danger'
          : item.cooldown > 0
            ? 'dot dot--paused'
            : 'dot dot--running';
      const dot = el('span', dotClass);
      dot.setAttribute('aria-hidden', 'true');
      main.appendChild(dot);

      const nameNode = el('span', 'key-row-name', item.label);
      nameNode.title = item.label;
      main.appendChild(nameNode);

      if (item.tail) {
        main.appendChild(el('span', 'key-row-tail mono', `···${item.tail.slice(-4)}`));
      }
      if (item.readonlyKeys) {
        main.appendChild(el('span', 'key-row-source', '配置'));
      }
      if (item.checkOk === false && item.checkErr) {
        const err = el('span', 'key-row-error', item.checkErr);
        err.title = item.checkErr;
        main.appendChild(err);
      }
      row.appendChild(main);

      const right = el('div', 'key-row-right');

      // 额度按钮（Freestyle 显示实测 VM 数，其余显示剩余 USD，点击校准）
      const q = item.quota || {};
      const quotaText = q.saved_vm_limit > 0
        ? `VM ${q.saved_vm_count || 0}/${q.saved_vm_limit}`
        : (typeof q.remaining_usd === 'number' ? formatUsd(q.remaining_usd) : '校准');
      const quotaBtn = el('button', `key-quota-btn mono${typeof q.remaining_usd !== 'number' && !q.saved_vm_limit ? ' is-empty' : ''}`, quotaText);
      quotaBtn.type = 'button';
      quotaBtn.title = '校准剩余余额';
      quotaBtn.addEventListener('click', () => {
        openPromptDialog(
          `剩余余额 · ${item.label}`,
          '美元数值（留空清除）',
          item.account.manual_remaining_usd ?? '',
          (raw) => {
            const trimmed = String(raw || '').trim();
            const val = trimmed === '' ? null : Number(trimmed);
            if (val !== null && (!Number.isFinite(val) || val < 0)) {
              deps.showToast('请输入非负数字', 'error');
              return;
            }
            void deps.manage(
              'write',
              {action: 'calibrate_quota', account_id: item.accountId, remaining_usd: val},
              () => deps.showToast(val === null ? '已清除校准' : '余额已更新', 'success'),
              {updateSnapshot: true},
            );
          },
          'number',
        );
      });
      right.appendChild(quotaBtn);

      // 运行实例 / 冷却 / 真实测活延迟
      let metricText = '—';
      let metricWarn = false;
      if (item.cooldown > 0) {
        metricText = `冷却 ${formatCooldown(item.cooldown)}`;
        metricWarn = true;
      } else if (item.running > 0) {
        metricText = `${item.running} 运行`;
      } else if (typeof item.latencyMs === 'number') {
        metricText = `${item.latencyMs}ms`;
      }
      right.appendChild(el('span', metricWarn ? 'key-metric key-metric--warn mono' : 'key-metric mono', metricText));

      const actions = el('div', 'key-row-actions');

      // 单把 Key 真实测活
      const testBtn = el('button', 'btn btn--text btn--sm', '测活');
      testBtn.type = 'button';
      testBtn.addEventListener('click', () => {
        void deps.manage(
          'write',
          {action: 'test_account', account_id: item.accountId, cred_id: item.credId},
          (res) => {
            if (res && typeof res.latency_ms === 'number') {
              localLatency.set(`${item.accountId}:${item.credId}`, res.latency_ms);
            }
            deps.showToast(
              res?.ok ? `${item.label} · ${res.latency_ms}ms` : `连接失败：${res?.error || '请检查 Key'}`,
              res?.ok ? 'success' : 'error',
            );
          },
          {updateSnapshot: true, button: testBtn, labelNode: testBtn, busyLabel: '…'},
        );
      });
      actions.appendChild(testBtn);

      // 单把 Key 改名（动态 Key）
      if (item.canRename) {
        const renameBtn = el('button', 'btn btn--text btn--sm', '改名');
        renameBtn.type = 'button';
        renameBtn.addEventListener('click', () => {
          openPromptDialog('修改名称', '输入 Key 名称', item.label, (raw) => {
            const clean = String(raw || '').trim();
            if (!clean) return;
            void deps.manage(
              'write',
              {action: 'update_credential', account_id: item.accountId, cred_id: item.credId, alias: clean},
              () => deps.showToast('已更新名称', 'success'),
              {updateSnapshot: true},
            );
          });
        });
        actions.appendChild(renameBtn);
      }

      // 单把 Key 开关 Switch
      if (item.canToggle) {
        const sw = el('input', 'native-switch');
        sw.type = 'checkbox';
        sw.setAttribute('role', 'switch');
        sw.setAttribute('aria-label', `启停 ${item.label}`);
        sw.checked = !item.retired;
        sw.addEventListener('change', () => {
          const nextRetired = !sw.checked;
          const payload = item.isLegacy
            ? {action: 'set_key', key_ref: item.keyRef, retired: nextRetired}
            : {action: 'update_credential', account_id: item.accountId, cred_id: item.credId, retired: nextRetired};
          void deps.manage(
            'write',
            payload,
            () => deps.showToast(nextRetired ? '已停用' : '已启用', 'success'),
            {updateSnapshot: true, button: sw},
          );
        });
        actions.appendChild(sw);
      }

      // 删除动态 Key（若为该账号最后一把且无绑定实例，同步删除空壳账号以保持干净）
      if (item.canDelete) {
        const delBtn = el('button', 'btn btn--text-danger btn--icon', '✕');
        delBtn.type = 'button';
        delBtn.setAttribute('aria-label', `移除 ${item.label}`);
        delBtn.title = '移除 Key';
        delBtn.addEventListener('click', () => {
          const accCreds = Array.isArray(item.account.credentials) ? item.account.credentials.length : 0;
          const removeWholeAccount = accCreds <= 1 && Number(item.account.bound_sessions || 0) === 0;
          deps.confirmManagement({
            title: '移除 API Key',
            message: `确认移除「${item.label}」？`,
            confirmLabel: '移除',
            destructive: true,
          }, () => deps.manage(
            'write',
            removeWholeAccount
              ? {action: 'delete_account', account_id: item.accountId}
              : {action: 'remove_credential', account_id: item.accountId, cred_id: item.credId},
            () => deps.showToast('已移除', 'success'),
            {updateSnapshot: true},
          ));
        });
        actions.appendChild(delBtn);
      }

      right.appendChild(actions);
      row.appendChild(right);
      return row;
    }

    /* ==================== 单张供应商卡片渲染 ==================== */
    function renderProviderCard(card) {
      const section = el('section', card.enabled ? 'provider-card' : 'provider-card is-disabled');
      section.dataset.providerId = card.providerId;

      const head = el('div', 'provider-card-head');
      const identity = el('div', 'provider-card-identity');
      const badge = el('span', `provider-badge ${card.visual.badgeClass}`, card.visual.initials);
      badge.setAttribute('aria-hidden', 'true');
      const titleBox = el('div', 'provider-card-title');
      titleBox.appendChild(el('h3', '', card.name));
      const metaParts = [`${card.items.length} Key`];
      if (card.activeSandboxes > 0) metaParts.push(`${card.activeSandboxes} 运行`);
      if (card.provider.available === false) metaParts.push('缺少依赖');
      titleBox.appendChild(el('span', 'provider-card-meta mono', metaParts.join(' · ')));
      identity.append(badge, titleBox);
      head.appendChild(identity);

      const actions = el('div', 'provider-card-actions');
      const hasSettings = Array.isArray(card.provider.config_schema) && card.provider.config_schema.length > 0;
      if (hasSettings) {
        const cfgBtn = el('button', 'btn btn--text btn--sm', '设置');
        cfgBtn.type = 'button';
        cfgBtn.addEventListener('click', () => openProviderSettingsDialog(card));
        actions.appendChild(cfgBtn);
      }

      const addBtn = el('button', 'btn btn--tonal btn--sm', '+ Key');
      addBtn.type = 'button';
      addBtn.addEventListener('click', () => openKeyAddDialog(card.presetKey));
      actions.appendChild(addBtn);

      const provSwitch = el('input', 'native-switch');
      provSwitch.type = 'checkbox';
      provSwitch.setAttribute('role', 'switch');
      provSwitch.setAttribute('aria-label', `启停 ${card.name}`);
      provSwitch.checked = card.enabled;
      provSwitch.addEventListener('change', () => {
        const nextState = provSwitch.checked ? 'enabled' : 'disabled';
        void deps.manage(
          'write',
          {action: 'set_provider_enabled', provider_id: card.providerId, state: nextState},
          () => deps.showToast(`${card.name} 已${provSwitch.checked ? '启用' : '停用'}`, 'success'),
          {updateSnapshot: true, button: provSwitch},
        );
      });
      actions.appendChild(provSwitch);

      head.appendChild(actions);
      section.appendChild(head);

      const list = el('div', 'provider-keys');
      if (!card.items.length) {
        list.appendChild(el('div', 'provider-keys-empty', '暂无 Key'));
      } else {
        card.items.forEach((item) => list.appendChild(renderKeyRow(item, card)));
      }
      section.appendChild(list);
      return section;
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

    function renderCards(snapshot) {
      const container = $('cloud-provider-cards');
      const empty = $('cloud-empty-state');
      const emptyText = $('cloud-empty-text');
      const emptyBtn = $('cloud-empty-add-btn');
      const addBtn = $('provider-add-btn');
      if (!container) return;

      const presets = buildPresets(snapshot);
      if (addBtn) addBtn.disabled = presets.length === 0;

      const cards = buildProviderCards(snapshot);
      const sig = JSON.stringify(cards.map((c) => [
        c.key, c.name, c.enabled, c.activeSandboxes, c.provider.available,
        c.items.map((it) => [it.accountId, it.credId, it.label, it.retired, it.cooldown, it.running, it.latencyMs, it.checkOk, it.quota?.remaining_usd, it.quota?.saved_vm_count]),
      ]));
      if (sig === prevCardsSig) return;
      prevCardsSig = sig;

      const hasCards = cards.length > 0;
      container.hidden = !hasCards;
      if (empty) empty.hidden = hasCards;
      if (emptyText) emptyText.textContent = presets.length ? '尚未添加云沙箱 Key' : '暂无可用云沙箱供应商';
      if (emptyBtn) emptyBtn.hidden = !presets.length;
      if (hasCards) {
        container.replaceChildren(...cards.map(renderProviderCard));
      } else {
        container.replaceChildren();
      }
    }

    async function handleAddKeysSubmit(ev) {
      ev.preventDefault();
      if (savingKeyAdd || !selectedPreset) return;
      const rawSecrets = ($('key-add-secrets')?.value || '').trim();
      const baseAlias = ($('key-add-alias')?.value || '').trim();
      const lines = rawSecrets.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
      if (!lines.length) {
        deps.showToast('请输入至少一把 API Key', 'error');
        $('key-add-secrets')?.focus();
        return;
      }

      const entries = lines.map((line, idx) => {
        let alias = baseAlias ? (lines.length > 1 ? `${baseAlias} #${idx + 1}` : baseAlias) : '';
        let secret = line;
        const eqIdx = line.indexOf('=');
        if (eqIdx > 0 && eqIdx < line.length - 1 && !line.startsWith('http://') && !line.startsWith('https://')) {
          const left = line.slice(0, eqIdx).trim();
          const right = line.slice(eqIdx + 1).trim();
          if (left && right && left.length <= 40 && !/\s/.test(right)) {
            alias = left;
            secret = right;
          }
        }
        return {secret, alias};
      });

      const reqOpts = {...(selectedPreset.options || {})};
      const reqWrap = $('key-add-required-opts');
      if (reqWrap && !reqWrap.hidden) {
        Array.from(reqWrap.querySelectorAll('[data-req-opt]')).forEach((inp) => {
          const k = inp.getAttribute('data-req-opt');
          const v = String(inp.value || '').trim();
          if (k && v) reqOpts[k] = v;
        });
      }

      const pid = selectedPreset.providerId;
      const accounts = Array.isArray(lastSnapshot?.accounts) ? lastSnapshot.accounts : [];
      const writable = accounts.find((a) => {
        if (a.provider_id !== pid || a.source !== 'sqlite' || a.readonly_keys) return false;
        if (pid === COMPATIBLE) {
          const isNovita = a.options?.preset !== 'custom';
          return (selectedPreset.key === 'novita') === isNovita;
        }
        return true;
      });

      savingKeyAdd = true;
      const submitBtn = $('key-add-submit');
      if (submitBtn) submitBtn.disabled = true;
      try {
        let targetAccId = writable ? writable.account_id : '';
        let startIdx = 0;

        if (!targetAccId) {
          const first = entries[0];
          const createPayload = {
            action: 'save_account',
            provider_id: pid,
            alias: selectedPreset.name,
            lane: 'free',
            priority: 50,
            state: 'enabled',
            options: reqOpts,
            api_key: first.secret,
          };
          if (first.alias) createPayload.key_alias = first.alias;
          let createdId = '';
          const ok = await deps.manage('write', createPayload, (res) => {
            createdId = res?.account_id || '';
          }, {updateSnapshot: entries.length === 1});
          if (!ok || !createdId) return;
          targetAccId = createdId;
          startIdx = 1;
        }

        let addedCount = startIdx;
        for (let i = startIdx; i < entries.length; i += 1) {
          const entry = entries[i];
          const payload = {action: 'add_credential', account_id: targetAccId, secret: entry.secret};
          if (entry.alias) payload.alias = entry.alias;
          const ok = await deps.manage('write', payload, () => { addedCount += 1; }, {updateSnapshot: i === entries.length - 1});
          if (!ok) break;
        }

        if (addedCount > 0) {
          closeDialog($('key-add-dialog'));
          deps.showToast(addedCount > 1 ? `已添加 ${addedCount} 把 Key` : '已添加 Key', 'success');
        }
      } finally {
        savingKeyAdd = false;
        if (submitBtn) submitBtn.disabled = false;
      }
    }

    async function handleSettingsSubmit(ev) {
      ev.preventDefault();
      if (savingSettings || !settingsTarget) return;
      const container = $('provider-settings-fields');
      const nextOpts = {};
      const collect = (node) => {
        if (!node) return;
        const k = node.getAttribute ? node.getAttribute('data-opt-key') : '';
        if (k) {
          if (node.type === 'checkbox' || node.getAttribute('data-opt-type') === 'bool') {
            nextOpts[k] = Boolean(node.checked);
          } else {
            const v = String(node.value || '').trim();
            if (v) nextOpts[k] = node.type === 'number' ? Number(v) : v;
          }
        }
        if (node.children) Array.from(node.children).forEach(collect);
      };
      collect(container);

      const targetAcc = settingsTarget.writableAccount || settingsTarget.accounts[0];
      if (!targetAcc) {
        closeDialog($('provider-settings-dialog'));
        return;
      }

      savingSettings = true;
      const saveBtn = $('provider-settings-save');
      if (saveBtn) saveBtn.disabled = true;
      try {
        const ok = await deps.manage(
          'write',
          {
            action: 'save_account',
            provider_id: settingsTarget.providerId,
            account_id: targetAcc.account_id,
            alias: targetAcc.alias || settingsTarget.name,
            lane: targetAcc.lane || 'free',
            priority: Number(targetAcc.priority) || 50,
            state: targetAcc.state || 'enabled',
            options: nextOpts,
          },
          () => {
            closeDialog($('provider-settings-dialog'));
            deps.showToast('设置已保存', 'success');
          },
          {updateSnapshot: true},
        );
        if (!ok) return;
      } finally {
        savingSettings = false;
        if (saveBtn) saveBtn.disabled = false;
      }
    }

    function bindOnce() {
      if (bound) return;
      bound = true;

      $('provider-add-btn')?.addEventListener('click', () => openKeyAddDialog(''));
      $('cloud-empty-add-btn')?.addEventListener('click', () => openKeyAddDialog(''));
      $('key-add-close')?.addEventListener('click', () => closeDialog($('key-add-dialog')));
      $('key-add-cancel')?.addEventListener('click', () => closeDialog($('key-add-dialog')));
      $('key-add-dialog')?.addEventListener('close', () => deps.schedulePoll?.());
      $('key-add-form')?.addEventListener('submit', (ev) => { void handleAddKeysSubmit(ev); });

      $('provider-settings-close')?.addEventListener('click', () => closeDialog($('provider-settings-dialog')));
      $('provider-settings-cancel')?.addEventListener('click', () => closeDialog($('provider-settings-dialog')));
      $('provider-settings-dialog')?.addEventListener('close', () => {
        settingsTarget = null;
        deps.schedulePoll?.();
      });
      $('provider-settings-form')?.addEventListener('submit', (ev) => { void handleSettingsSubmit(ev); });

      $('input-modal-close')?.addEventListener('click', () => closeDialog($('input-modal')));
      $('input-modal-cancel')?.addEventListener('click', () => closeDialog($('input-modal')));
    }

    function render(snapshot) {
      if (!snapshot || typeof snapshot !== 'object') return;
      lastSnapshot = snapshot;
      bindOnce();
      renderCards(snapshot);
      renderExtensions(snapshot);
    }

    return Object.freeze({render});
  }

  root.E2BPanelProviders = Object.freeze({
    createController,
    visualFor,
  });
})(window);
