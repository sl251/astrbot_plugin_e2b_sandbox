/* 插件设置编辑弹窗 — 极简字段、二选一分段胶囊与风险确认（纯 DOM 安全构建） */
(function (root) {
  'use strict';
  const absent = '—';
  const presetLabels = {
    off: '不估算',
    e2b_2c512m: '2C / 512M',
    e2b_2c1g: '2C / 1G',
    e2b_2c4g: '2C / 4G',
    e2b_4c8g: '4C / 8G',
    e2b_8c8g: '8C / 8G',
    custom: '自定义',
  };
  const sections = {
    access: ['全局策略', [
      ['sandbox_scope', '群聊沙箱', {session: '同群共享', group_member: '成员独立'}],
      ['enable_user_whitelist', '仅白名单用户可用', 'switch'],
      ['user_daily_calls', '个人日调用（0 不限）', 0],
      ['group_daily_calls', '群聊日调用（0 不限）', 0],
      ['user_daily_runtime', '个人日时长（秒）', 0],
      ['group_daily_runtime', '群聊日时长（秒）', 0],
      ['global_daily_runtime', '全局日时长（秒）', 0],
      ['user_cooldown_seconds', '个人冷却（秒）', 0],
      ['group_cooldown_seconds', '群聊冷却（秒）', 0],
    ]],
    runtime: ['运行与并发', [
      ['max_running_sandboxes', '并发上限（台）', 1, 20],
      ['timeout', '执行超时（秒）', 5],
      ['idle_pause_seconds', '空闲休眠（秒）', 5, 3600],
      ['paused_sandbox_retention_hours', '休眠保留（小时）', 1, 720],
      ['max_queue_size', '排队上限', 0, 100],
      ['queue_wait_timeout', '排队超时（秒）', 1, 120],
      ['allow_keep_running', '允许执行后保持运行', 'switch'],
    ]],
    usage: ['用量与预算', [
      ['billing_preset', '估算费率', presetLabels],
      ['estimated_hourly_usd', '每小时费率（美元）', 0, undefined, 'any'],
      ['monthly_budget_usd', '每月预算（美元，0 不限）', 0, undefined, 'any'],
    ]],
    files: ['文件与保留', [
      ['max_upload_file_size_mb', '上传上限（MB）', 1, 100],
      ['max_return_file_size_mb', '回传上限（MB）', 1, 50],
      ['max_output_length', '输出上限（字符）', 200, 20000],
      ['file_retention_hours', '导出缓存（小时）', 1, 168],
      ['execution_history_days', '执行历史（天）', 7, 365],
    ]],
  };

  function create({$, element, text, manage, stopPolling, schedulePoll, canOpen, closeDialog, showToast, formatDuration}) {
    let state = null;
    let initial = null;
    let inputs = [];
    let opener = null;
    let saving = false;
    const dialog = $('panel-config-dialog');
    const form = $('panel-config-form');
    const btn = $('panel-config-save');
    const status = $('panel-config-error');
    const ack = $('panel-config-ack');
    const risk = $('panel-config-risk');
    const riskText = $('panel-config-risk-text');
    const toggles = [...document.querySelectorAll('[data-edit-config]')];

    function closeSelf() {
      if (saving || !dialog?.open) return;
      if (typeof closeDialog === 'function') closeDialog(dialog);
      else dialog.close();
    }

    function fieldValue(input) {
      if (input.type === 'checkbox') return input.checked;
      if (input.type === 'number') return input.value === '' ? null : input.valueAsNumber;
      return input.value;
    }

    function collect() {
      return Object.fromEntries(
        inputs
          .filter(([, input]) => !input.disabled)
          .map(([key, input]) => [key, fieldValue(input)])
          .filter(([key, value]) => value !== null && value !== '' && value !== initial.values[key]),
      );
    }

    function validate() {
      let changes = collect();
      const warnings = [];
      if (changes.enable_user_whitelist === false) warnings.push('关闭白名单后，未禁用群聊中的任意用户均可使用沙箱。');
      if (changes.sandbox_scope) warnings.push('切换隔离方式后，新对话不会复用旧沙箱。');
      if (changes.paused_sandbox_retention_hours < initial.values.paused_sandbox_retention_hours) {
        warnings.push('缩短保留时间可能提前清理已有休眠沙箱。');
      }
      if (changes.file_retention_hours < initial.values.file_retention_hours
          || changes.execution_history_days < initial.values.execution_history_days) {
        warnings.push('缩短保留时间可能提前清理旧文件或历史记录。');
      }
      const wanted = warnings.join(' ');
      if (riskText.textContent !== wanted) ack.checked = false;
      text(riskText, wanted);
      risk.hidden = warnings.length === 0;

      const rate = inputs.find(([key]) => key === 'estimated_hourly_usd')?.[1];
      if (rate) {
        const custom = inputs.find(([key]) => key === 'billing_preset')?.[1].value === 'custom';
        rate.closest('.native-field').hidden = !custom;
        rate.disabled = !custom;
        changes = collect();
      }
      btn.disabled = saving || !Object.keys(changes).length || !form.checkValidity() || (!risk.hidden && !ack.checked);
      return changes;
    }

    function open(event) {
      if (saving || !canOpen() || !state?.editable) return;
      const name = event.currentTarget.dataset.editConfig;
      if (!sections[name]) return;
      opener = event.currentTarget;
      initial = state;
      text($('panel-config-title'), sections[name][0]);
      text(status, '');
      status.hidden = true;
      ack.checked = false;

      const rows = [];
      inputs = [];
      for (const [key, label, kind, upper, step] of sections[name][1]) {
        const entries = typeof kind === 'object' ? Object.entries(kind) : null;
        const isSeg = Boolean(entries && entries.length <= 2);
        const row = element(
          isSeg ? 'div' : 'label',
          'native-field' + (kind === 'switch' ? ' native-field--switch' : (isSeg ? ' native-field--wide' : '')),
        );
        row.appendChild(element('span', 'native-field-label', label));

        let input;
        if (kind === 'switch') {
          input = element('input', 'native-switch');
          input.type = 'checkbox';
          input.setAttribute('role', 'switch');
          input.checked = initial.values[key] === true;
          input.setAttribute('aria-label', label);
          row.append(input);
        } else if (isSeg) {
          // 2 项配置用分段胶囊取代原生下拉框
          input = element('select', 'sr-only');
          entries.forEach(([value, labelText]) => {
            const o = element('option', '', labelText);
            o.value = value;
            input.append(o);
          });
          if (initial.values[key] === null) {
            const o = element('option', '', '保持现有');
            o.value = '';
            input.prepend(o);
          }
          input.value = initial.values[key] ?? '';
          input.setAttribute('aria-label', label);

          const seg = element('div', 'seg-group seg-group--stretch');
          seg.setAttribute('role', 'group');
          seg.setAttribute('aria-label', label);
          const segBtns = entries.map(([value, labelText]) => {
            const b = element('button', input.value === value ? 'seg-btn is-active' : 'seg-btn', labelText);
            b.type = 'button';
            b.setAttribute('aria-pressed', String(input.value === value));
            b.addEventListener('click', () => {
              input.value = value;
              segBtns.forEach(([btnEl, btnVal]) => {
                const active = btnVal === value;
                btnEl.className = active ? 'seg-btn is-active' : 'seg-btn';
                btnEl.setAttribute('aria-pressed', String(active));
              });
              validate();
            });
            seg.appendChild(b);
            return [b, value];
          });
          row.append(seg, input);
        } else if (entries) {
          input = element('select', 'select');
          entries.forEach(([value, labelText]) => {
            const option = element('option', '', labelText);
            option.value = value;
            input.append(option);
          });
          if (initial.values[key] === null) {
            const option = element('option', '', '保持现有');
            option.value = '';
            input.prepend(option);
          }
          input.value = initial.values[key] ?? '';
          input.setAttribute('aria-label', label);
          row.append(input);
        } else {
          input = element('input', 'text-input mono');
          input.type = 'number';
          input.min = String(kind);
          if (Number.isFinite(upper)) input.max = String(upper);
          input.step = step || '1';
          input.value = initial.values[key] ?? '';
          input.placeholder = initial.values[key] === null ? '保持现有' : '';
          if (initial.values[key] !== null) input.required = true;
          input.setAttribute('aria-label', label);
          row.append(input);
        }
        inputs.push([key, input]);
        rows.push(row);
      }

      $('panel-config-fields').replaceChildren(...rows);
      stopPolling();
      dialog.showModal();
      validate();
    }

    toggles.forEach((button) => button.addEventListener('click', open));
    form.addEventListener('input', validate);
    form.addEventListener('change', validate);
    $('panel-config-close').addEventListener('click', closeSelf);
    $('panel-config-cancel').addEventListener('click', closeSelf);
    dialog.addEventListener('cancel', (event) => {
      event.preventDefault();
      closeSelf();
    });
    dialog.addEventListener('close', () => {
      if (opener?.isConnected) opener.focus();
      opener = null;
      schedulePoll();
    });

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const changes = validate();
      if (btn.disabled) return;
      saving = true;
      syncToggles();
      btn.disabled = true;
      text(btn, '保存中…');
      $('panel-config-close').disabled = true;
      $('panel-config-cancel').disabled = true;
      status.hidden = true;
      try {
        const ok = await manage(
          'write',
          {action: 'save_panel_settings', changes, expected_revision: initial.revision},
          () => {
            if (typeof closeDialog === 'function') closeDialog(dialog);
            else dialog.close();
            showToast('配置已保存', 'success');
          },
          {
            updateSnapshot: true,
            onError: (err) => {
              text(status, err.message || '保存失败');
              status.hidden = false;
            },
          },
        );
        if (!ok && dialog.open && status.hidden) {
          text(status, '无法保存，请重试');
          status.hidden = false;
        }
      } finally {
        saving = false;
        syncToggles();
        text(btn, '保存');
        $('panel-config-close').disabled = false;
        $('panel-config-cancel').disabled = false;
        if (dialog.open) validate();
      }
    });

    function syncToggles() {
      toggles.forEach((button) => {
        button.disabled = saving || state?.editable !== true;
        button.title = state?.editable === true ? '' : '请在插件配置页编辑';
      });
    }

    function render(snapshot) {
      state = snapshot.panel_settings || null;
      syncToggles();
      const values = state?.values || {};
      text($('settings-history-days'), Number.isFinite(values.execution_history_days) ? `${values.execution_history_days} 天` : absent);
      text($('settings-file-retention'), Number.isFinite(values.file_retention_hours) ? `${values.file_retention_hours} 小时` : absent);
      text($('settings-rate'), presetLabels[values.billing_preset] || absent);
      if ($('settings-budget')) {
        const budget = Number.isFinite(values.monthly_budget_usd) && values.monthly_budget_usd > 0
          ? `$${values.monthly_budget_usd.toFixed(2)}` : '不限';
        const usage = snapshot.usage || {};
        const sec = Number.isFinite(usage.month_runtime_seconds) ? formatDuration(usage.month_runtime_seconds) : absent;
        const estimate = Number.isFinite(usage.estimated_month_usd) && Number(usage.hourly_usd) > 0
          ? `$${usage.estimated_month_usd.toFixed(2)}` : '—';
        text($('settings-budget'), budget);
        text($('settings-billed'), sec);
        text($('settings-estimate'), estimate);
      }
    }

    return {render};
  }

  root.E2BPanelConfig = Object.freeze({create});
})(window);
