/* 多云供应商 Master-Detail 工作台、四态额度渲染与路由试算交互逻辑（纯 DOM 安全节点构建）。 */
(function attachProviderWorkbench(root) {
  'use strict';

  const PROVIDER_STATE_LABELS = Object.freeze({
    enabled: '已启用',
    draining: '停新',
    disabled: '已停用',
  });
  const PROVIDER_STATE_CLASSES = Object.freeze({
    enabled: 'chip chip--running',
    draining: 'chip chip--paused',
    disabled: 'chip chip--neutral',
  });
  const QUOTA_SOURCE_LABELS = Object.freeze({
    official_api: '官方额度',
    fleet_counts: '实测用量',
    calibrated_ledger: '校准账本',
    local_estimate: '估算',
    unknown: '未知',
  });
  const QUOTA_SOURCE_CLASSES = Object.freeze({
    official_api: 'chip chip--running',
    fleet_counts: 'chip chip--running',
    calibrated_ledger: 'chip chip--primary',
    local_estimate: 'chip chip--paused',
    unknown: 'chip chip--neutral',
  });
  const STRATEGY_LABELS = Object.freeze({
    free_first: '免费优先',
    priority: '优先级',
    round_robin: '轮询',
    least_loaded: '最少负载',
  });

  const $ = (id) => document.getElementById(id);

  function el(tag, className, textContent) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (textContent !== undefined && textContent !== null) node.textContent = String(textContent);
    return node;
  }

  function formatUsd(value) {
    if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
    return `$${value.toFixed(value >= 10 ? 2 : 3)}`;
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

    function getProvider(pid) {
      const list = Array.isArray(lastSnapshot?.providers) ? lastSnapshot.providers : [];
      return list.find((p) => p.provider_id === pid) || list[0] || null;
    }

    function openAccountDialog(providerId, account = null) {
      const dlg = $('account-dialog');
      if (!dlg || typeof dlg.showModal !== 'function') return;
      const prov = getProvider(providerId || selectedProviderId);
      const pid = account ? account.provider_id : (prov ? prov.provider_id : 'e2b');
      const targetProv = getProvider(pid);

      $('account-id').value = account ? account.account_id : '';
      $('account-provider-id').value = pid;
      $('account-dialog-title').textContent = account
        ? `编辑账号 · ${targetProv ? targetProv.display_name : pid}`
        : `新增账号 · ${targetProv ? targetProv.display_name : pid}`;
      $('account-alias').value = account ? (account.alias || '') : '';
      $('account-lane').value = account ? (account.lane || 'free') : (targetProv?.default_lane || 'free');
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
        const existingOpts = (account && account.options && typeof account.options === 'object') ? account.options : {};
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
              sel.value = existingOpts[optKey] ?? field.default ?? (field.options[0]?.value || '');
              wrap.appendChild(sel);
            } else {
              const inp = el('input', 'text-input mono');
              inp.id = `acc-opt-${optKey}`;
              inp.type = 'text';
              inp.setAttribute('data-opt-key', optKey);
              inp.value = existingOpts[optKey] !== undefined ? String(existingOpts[optKey]) : String(field.default || '');
              if (field.placeholder) inp.placeholder = field.placeholder;
              wrap.appendChild(inp);
            }
          }
          optsContainer.appendChild(wrap);
        });
      }

      if (typeof deps.stopPolling === 'function') deps.stopPolling();
      dlg.showModal();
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
      field.placeholder = placeholder || '';
      const aliasField = $('input-modal-extra');
      aliasField.value = '';
      aliasField.hidden = placeholder !== 'secret';
      const form = $('input-modal-form');
      const handler = (ev) => {
        ev.preventDefault();
        dlg.close();
        if (typeof onSubmit === 'function') onSubmit(field.value, aliasField.value);
      };
      form.addEventListener('submit', handler, {once: true});
      dlg.addEventListener('close', () => form.removeEventListener('submit', handler), {once: true});
      if (typeof deps.stopPolling === 'function') deps.stopPolling();
      dlg.showModal();
      field.focus();
    }

    function renderRouting(snapshot) {
      const routing = snapshot.routing || {strategy: 'free_first', allow_paid_fallback: false};
      const providers = Array.isArray(snapshot.providers) ? snapshot.providers : [];
      const enabledCount = providers.filter((p) => p.state === 'enabled' && p.enabled_account_count > 0).length;

      const summaryChip = $('pool-summary');
      if (summaryChip) {
        summaryChip.textContent = `${enabledCount} / ${providers.length} 云可用`;
        summaryChip.className = enabledCount > 0 ? 'chip chip--running mono' : 'chip chip--danger mono';
      }

      const stratSel = $('routing-strategy');
      if (stratSel && document.activeElement !== stratSel) {
        stratSel.value = routing.strategy || 'free_first';
      }
      const paidChk = $('routing-paid-fallback');
      if (paidChk) {
        paidChk.checked = Boolean(routing.allow_paid_fallback);
      }

      const previewEl = $('routing-preview');
      if (previewEl) {
        if (!lastSimulate) {
          previewEl.replaceChildren(el('span', 'chip chip--neutral', '未试算'));
        } else if (lastSimulate.selected) {
          const hit = el('span', 'chip chip--running',
            `命中: ${lastSimulate.selected.provider_id} / ${lastSimulate.selected.alias}`);
          hit.setAttribute('title', `策略 ${STRATEGY_LABELS[lastSimulate.strategy] || lastSimulate.strategy} · 优先级 ${lastSimulate.selected.priority}`);
          previewEl.replaceChildren(hit);
          if (Array.isArray(lastSimulate.backups) && lastSimulate.backups.length) {
            previewEl.appendChild(el('span', 'chip chip--neutral', `备选 ${lastSimulate.backups.length}`));
          }
        } else {
          const miss = el('span', 'chip chip--danger', '无命中可用源');
          if (Array.isArray(lastSimulate.rejected) && lastSimulate.rejected.length) {
            miss.setAttribute('title', lastSimulate.rejected.map((r) => `${r.alias}:${r.reason}`).join('；'));
          }
          previewEl.replaceChildren(miss);
        }
      }
    }

    function renderMasterList(snapshot) {
      const container = $('provider-master-list');
      if (!container) return;
      const providers = Array.isArray(snapshot.providers) ? snapshot.providers : [];
      if (!providers.some((p) => p.provider_id === selectedProviderId) && providers.length) {
        selectedProviderId = providers[0].provider_id;
      }

      const nodes = providers.map((prov) => {
        const isSelected = prov.provider_id === selectedProviderId;
        const card = el('div', isSelected ? 'provider-nav-item is-active' : 'provider-nav-item');

        const mainBtn = el('button', 'provider-nav-btn');
        mainBtn.type = 'button';
        mainBtn.addEventListener('click', () => {
          selectedProviderId = prov.provider_id;
          render(lastSnapshot);
        });

        const top = el('div', 'provider-nav-top');
        const nameSpan = el('span', 'provider-nav-name', prov.display_name || prov.provider_id);
        if (prov.free_tier_hint) nameSpan.setAttribute('title', prov.free_tier_hint);
        top.appendChild(nameSpan);
        const stChip = el('span', PROVIDER_STATE_CLASSES[prov.state] || 'chip chip--neutral',
          PROVIDER_STATE_LABELS[prov.state] || prov.state);
        top.appendChild(stChip);
        mainBtn.appendChild(top);

        const sub = el('div', 'provider-nav-sub mono');
        sub.textContent = `${prov.enabled_account_count}/${prov.account_count} 账号 · 运行 ${prov.active_sandboxes} · 休眠 ${prov.paused_sandboxes}`;
        mainBtn.appendChild(sub);
        card.appendChild(mainBtn);

        const stateSelect = el('select', 'select select--compact');
        stateSelect.setAttribute('aria-label', `${prov.display_name} 状态`);
        [['enabled', '启用'], ['draining', '停新'], ['disabled', '停用']].forEach(([val, txt]) => {
          const o = el('option', '', txt);
          o.value = val;
          stateSelect.appendChild(o);
        });
        stateSelect.value = prov.state || 'enabled';
        stateSelect.addEventListener('change', () => {
          void deps.manage(
            'write',
            {action: 'set_provider_enabled', provider_id: prov.provider_id, state: stateSelect.value},
            () => deps.showToast(`${prov.display_name} 已切换为 ${PROVIDER_STATE_LABELS[stateSelect.value]}`, 'success'),
            {updateSnapshot: true},
          );
        });
        card.appendChild(stateSelect);

        return card;
      });
      container.replaceChildren(...nodes);
    }

    function renderAccountCard(acc, prov) {
      const card = el('article', 'account-card');
      const head = el('div', 'account-card-head');
      const titleGroup = el('div', 'account-title-group');
      titleGroup.appendChild(el('strong', 'account-alias', acc.alias || acc.account_id));
      titleGroup.appendChild(el('span', acc.lane === 'free' ? 'chip chip--running' : 'chip chip--paused',
        acc.lane === 'free' ? '免费' : '付费'));
      titleGroup.appendChild(el('span', 'chip chip--neutral mono', `P${acc.priority}`));
      titleGroup.appendChild(el('span', 'chip chip--neutral', acc.effective_status || acc.state));
      head.appendChild(titleGroup);

      const actionGroup = el('div', 'account-actions');
      const testBtn = el('button', 'btn btn--sm btn--tonal', '测活');
      testBtn.type = 'button';
      testBtn.addEventListener('click', () => {
        void deps.manage(
          'write',
          {action: 'test_account', account_id: acc.account_id},
          (res) => deps.showToast(
            res && res.ok ? `连通正常 · ${res.latency_ms}ms` : `测活失败: ${(res && res.error) || '请检查凭据'}`,
            res && res.ok ? 'success' : 'error',
          ),
          {updateSnapshot: true, button: testBtn},
        );
      });
      actionGroup.appendChild(testBtn);

      const calBtn = el('button', 'btn btn--sm btn--text', '校准');
      calBtn.type = 'button';
      calBtn.title = '校准剩余美元额度（留空清除校准）';
      calBtn.addEventListener('click', () => {
        openPromptDialog('校准剩余额度 (USD)', '输入剩余美元数值，留空清除校准', acc.manual_remaining_usd ?? '', (raw) => {
          const textVal = String(raw || '').trim();
          const numVal = textVal === '' ? null : Number(textVal);
          if (numVal !== null && (!Number.isFinite(numVal) || numVal < 0)) {
            deps.showToast('请输入合法非负数字。', 'error');
            return;
          }
          void deps.manage(
            'write',
            {action: 'calibrate_quota', account_id: acc.account_id, remaining_usd: numVal},
            () => deps.showToast(numVal === null ? '已清除手动校准' : '额度校准已保存', 'success'),
            {updateSnapshot: true},
          );
        });
      });
      actionGroup.appendChild(calBtn);

      if (acc.source !== 'legacy_e2b') {
        const editBtn = el('button', 'btn btn--sm btn--text', '编辑');
        editBtn.type = 'button';
        editBtn.addEventListener('click', () => openAccountDialog(acc.provider_id, acc));
        actionGroup.appendChild(editBtn);

        if (acc.source === 'sqlite') {
          const delBtn = el('button', 'btn btn--sm btn--text-danger', '删除');
          delBtn.type = 'button';
          delBtn.addEventListener('click', () => {
            deps.confirmManagement({
              title: '删除账号',
              message: `确认删除账号「${acc.alias}」及其保存的凭据？`,
              confirmLabel: '删除',
              destructive: true,
            }, () => deps.manage(
              'write',
              {action: 'delete_account', account_id: acc.account_id},
              () => deps.showToast('账号已删除', 'success'),
              {updateSnapshot: true},
            ));
          });
          actionGroup.appendChild(delBtn);
        }
      }
      head.appendChild(actionGroup);
      card.appendChild(head);

      // 额度行（四态来源标签 + 关键指标 + 无冗长说明）
      const q = acc.quota || {};
      const quotaRow = el('div', 'account-quota-row');
      const qSrc = q.quota_source || 'unknown';
      const qChip = el('span', QUOTA_SOURCE_CLASSES[qSrc] || 'chip chip--neutral', QUOTA_SOURCE_LABELS[qSrc] || qSrc);
      qChip.setAttribute('title', `可信度: ${q.quota_confidence || 'low'}`);
      quotaRow.appendChild(qChip);

      if (typeof q.remaining_usd === 'number') {
        quotaRow.appendChild(el('span', 'mono account-metric', `余 ${formatUsd(q.remaining_usd)}`));
      }
      if (q.saved_vm_limit > 0) {
        quotaRow.appendChild(el('span', 'mono account-metric', `Saved VM ${q.saved_vm_count}/${q.saved_vm_limit}`));
      }
      quotaRow.appendChild(el('span', 'mono account-metric muted',
        `本月 ${q.month_calls || 0} 次 · ${formatDurationShort(q.month_runtime_seconds || 0)}`));
      if (acc.last_check_ok === true) {
        quotaRow.appendChild(el('span', 'chip chip--running', '健康'));
      } else if (acc.last_check_ok === false) {
        const errChip = el('span', 'chip chip--danger', '异常');
        if (acc.last_check_error) errChip.setAttribute('title', acc.last_check_error);
        quotaRow.appendChild(errChip);
      }
      card.appendChild(quotaRow);

      // 凭据芯片栏
      const credRow = el('div', 'cred-chips');
      (acc.credentials || []).forEach((cred) => {
        const item = el('span', cred.available ? 'chip chip--neutral mono' : 'chip chip--paused mono',
          `${cred.label} · ..${cred.fingerprint_short || ''}`);
        if (cred.cooldown_seconds > 0) item.setAttribute('title', `冷却剩 ${cred.cooldown_seconds}s`);
        credRow.appendChild(item);
        if (!acc.readonly_keys) {
          const rmBtn = el('button', 'chip-remove-btn', '×');
          rmBtn.type = 'button';
          rmBtn.title = '移除该凭据';
          rmBtn.addEventListener('click', () => {
            void deps.manage(
              'write',
              {action: 'remove_credential', account_id: acc.account_id, cred_id: cred.cred_id},
              () => deps.showToast('凭据已移除', 'success'),
              {updateSnapshot: true},
            );
          });
          item.appendChild(rmBtn);
        }
      });
      if (!acc.readonly_keys) {
        const addCredBtn = el('button', 'btn btn--sm btn--text', '+ 凭据');
        addCredBtn.type = 'button';
        addCredBtn.addEventListener('click', () => {
          openPromptDialog('添加凭据密钥', 'secret', '', (secVal, aliasVal) => {
            const cleanSec = String(secVal || '').trim();
            if (!cleanSec) {
              deps.showToast('凭据不能为空。', 'error');
              return;
            }
            void deps.manage(
              'write',
              {action: 'add_credential', account_id: acc.account_id, secret: cleanSec, alias: String(aliasVal || '').trim()},
              () => deps.showToast('凭据已加密保存', 'success'),
              {updateSnapshot: true},
            );
          });
        });
        credRow.appendChild(addCredBtn);
      }
      card.appendChild(credRow);
      return card;
    }

    function renderDetail(snapshot) {
      const prov = getProvider(selectedProviderId);
      if (!prov) return;

      const titleEl = $('provider-detail-title');
      if (titleEl) titleEl.textContent = prov.display_name || prov.provider_id;
      const hintEl = $('provider-detail-hint');
      if (hintEl) {
        hintEl.textContent = prov.free_tier_hint || prov.provider_id;
        hintEl.title = prov.description || '';
      }

      const capsEl = $('provider-detail-caps');
      if (capsEl) {
        const caps = prov.capabilities || {};
        const badges = [
          [prov.available ? 'SDK/就绪' : '缺依赖', prov.available ? 'chip chip--running' : 'chip chip--danger'],
          [caps.pause_mode === 'none' ? '不休眠(直删)' : '支持休眠', 'chip chip--neutral'],
          [caps.inventory_list ? '云端盘点' : '单点查询', 'chip chip--neutral'],
          [caps.quota_query ? '实测配额' : '账本估算', 'chip chip--neutral'],
        ];
        capsEl.replaceChildren(...badges.map(([txt, cls]) => el('span', cls, txt)));
      }

      const accList = $('account-list');
      if (accList) {
        const accounts = (Array.isArray(snapshot.accounts) ? snapshot.accounts : [])
          .filter((a) => a.provider_id === prov.provider_id);
        if (!accounts.length) {
          accList.replaceChildren(el('p', 'muted small', '暂无账号，点击右上角添加'));
        } else {
          accList.replaceChildren(...accounts.map((acc) => renderAccountCard(acc, prov)));
        }
      }

      const legacyWrap = $('legacy-key-section');
      if (legacyWrap) {
        legacyWrap.hidden = prov.provider_id !== 'e2b';
      }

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

      $('routing-save')?.addEventListener('click', () => {
        const strategy = $('routing-strategy')?.value || 'free_first';
        const allowPaid = Boolean($('routing-paid-fallback')?.checked);
        void deps.manage(
          'write',
          {action: 'set_routing', strategy, allow_paid_fallback: allowPaid},
          () => {
            lastSimulate = null;
            deps.showToast('调度策略已保存', 'success');
          },
          {updateSnapshot: true, button: $('routing-save')},
        );
      });

      $('routing-simulate')?.addEventListener('click', () => {
        void deps.manage(
          'write',
          {action: 'simulate_routing'},
          (res) => {
            lastSimulate = res || null;
            if (lastSnapshot) renderRouting(lastSnapshot);
            deps.showToast(res && res.selected ? `预计命中: ${res.selected.provider_id}` : '当前无可调度账号',
              res && res.selected ? 'success' : 'error');
          },
          {button: $('routing-simulate')},
        );
      });

      $('account-add-btn')?.addEventListener('click', () => openAccountDialog(selectedProviderId, null));
      $('account-dialog-close')?.addEventListener('click', closeAccountDialog);
      $('account-cancel')?.addEventListener('click', closeAccountDialog);
      $('account-dialog')?.addEventListener('cancel', () => {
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
        const options = {};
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
            }
          }
          if (node.children) {
            Array.from(node.children).forEach(collectOptNodes);
          }
        };
        if (extraWrap) collectOptNodes(extraWrap);
        const payload = {
          action: 'save_account',
          provider_id: pid,
          alias,
          lane: $('account-lane')?.value || 'free',
          priority: Math.max(1, Math.min(9999, Number($('account-priority')?.value) || 100)),
          state: $('account-state')?.value || 'enabled',
          options,
        };
        if (accId) payload.account_id = accId;
        const secretVal = ($('account-apikey')?.value || '').trim();
        if (secretVal) {
          payload.api_key = secretVal;
          const kAlias = ($('account-key-alias')?.value || '').trim();
          if (kAlias) payload.key_alias = kAlias;
        }
        void deps.manage(
          'write',
          payload,
          () => {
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
    }

    return Object.freeze({render});
  }

  root.E2BPanelProviders = Object.freeze({
    createController,
    QUOTA_SOURCE_LABELS,
    PROVIDER_STATE_LABELS,
  });
})(window);
