/* A native-style edit dialog for the host-owned settings this panel exposes. */
(function (root) {
  'use strict';
  const absent = '—';
  const presetLabels = {
    off: '不估算费用', e2b_2c512m: 'E2B 2C / 512 MB', e2b_2c1g: 'E2B 2C / 1 GB',
    e2b_2c4g: 'E2B 2C / 4 GB', e2b_4c8g: 'E2B 4C / 8 GB', e2b_8c8g: 'E2B 8C / 8 GB', custom: '自定义费率',
  };
  const sections = {
    access: ['全局策略', [
      ['sandbox_scope', '群聊沙箱', {session:'同群共享', group_member:'成员独立'}],
      ['enable_user_whitelist', '限制为白名单用户', 'switch', '白名单成员仍在 AstrBot 原生插件配置中管理。'],
      ['user_daily_calls', '个人每日调用次数', 0], ['group_daily_calls', '群聊每日调用次数', 0],
      ['user_daily_runtime', '个人每日运行时长（秒）', 0], ['group_daily_runtime', '群聊每日运行时长（秒）', 0],
      ['global_daily_runtime', '全局每日运行时长（秒）', 0], ['user_cooldown_seconds', '个人冷却（秒）', 0],
      ['group_cooldown_seconds', '群聊冷却（秒）', 0],
    ]],
    runtime: ['运行与生命周期', [
      ['max_running_sandboxes','并发上限（台）',1,20], ['timeout','执行超时（秒）',5],
      ['idle_pause_seconds','空闲休眠（秒）',5,3600], ['paused_sandbox_retention_hours','休眠保留（小时）',1,720],
      ['max_queue_size','排队上限',0,100], ['queue_wait_timeout','排队超时（秒）',1,120],
      ['allow_keep_running','允许执行后保持运行','switch','实例继续运行可能产生费用，仍受空闲休眠控制。'],
    ]],
    usage: ['用量与预算', [
      ['billing_preset','估算费率',presetLabels], ['estimated_hourly_usd','每小时费率（美元）',0,undefined,'any'],
      ['monthly_budget_usd','每月预算（美元）',0,undefined,'any'],
    ]],
    files: ['文件与输出', [
      ['max_upload_file_size_mb','上传上限（MB）',1,100], ['max_return_file_size_mb','回传上限（MB）',1,50],
      ['max_output_length','输出上限（字符）',200,20000], ['file_retention_hours','导出缓存保留（小时）',1,168],
      ['execution_history_days','执行历史保留（天）',7,365],
    ]],
  };
  function create({$, element, text, manage, stopPolling, schedulePoll, canOpen, showToast, formatDuration}) {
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
    function fieldValue(input) {
      if (input.type === 'checkbox') return input.checked;
      if (input.type === 'number') return input.value === '' ? null : input.valueAsNumber;
      return input.value;
    }
    function collect() {
      return Object.fromEntries(inputs.filter(([,input]) => !input.disabled).map(([key,input]) => [key,fieldValue(input)])
        .filter(([key,value]) => value !== null && value !== '' && value !== initial.values[key]));
    }
    function validate() {
      let changes = collect();
      const warnings = [];
      if (changes.enable_user_whitelist === false) warnings.push('关闭白名单后，未被群规则禁用的用户也可以使用沙箱。');
      if (changes.sandbox_scope) warnings.push('切换隔离方式后，新对话不会复用旧模式的沙箱。');
      if (changes.paused_sandbox_retention_hours < initial.values.paused_sandbox_retention_hours)
        warnings.push('缩短休眠保留时间可能使已有沙箱提前到期销毁。');
      if (changes.file_retention_hours < initial.values.file_retention_hours
          || changes.execution_history_days < initial.values.execution_history_days)
        warnings.push('缩短保留时间后，旧文件或执行记录可能提前清理。');
      const wanted = warnings.join(' ');
      if (riskText.textContent !== wanted) ack.checked = false;
      text(riskText, wanted); risk.hidden = warnings.length === 0;
      const rate = inputs.find(([key]) => key === 'estimated_hourly_usd')?.[1];
      if (rate) {
        const custom = inputs.find(([key]) => key === 'billing_preset')?.[1].value === 'custom';
        rate.closest('label').hidden = !custom;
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
      text(status, ''); status.hidden = true;
      ack.checked = false;
      const rows = [];
      inputs = [];
      for (const [key,label,kind,upper,step] of sections[name][1]) {
        const row = element('label', 'native-field' + (kind === 'switch' ? ' native-field--switch' : ''));
        const nameNode = element('span', 'native-field-label', label);
        row.appendChild(nameNode);
        let input;
        if (kind === 'switch') {
          input = element('input', 'native-switch');
          input.type = 'checkbox'; input.setAttribute('role', 'switch');
          input.checked = initial.values[key] === true;
          if (upper) row.appendChild(element('small','native-field-hint',upper));
        } else if (typeof kind === 'object') {
          input = element('select','select');
          for (const [value,labelText] of Object.entries(kind)) {
            const option = element('option','',labelText);
            option.value = value; input.append(option);
          }
          if (initial.values[key] === null) {
            const option = element('option','','保持现有配置'); option.value = '';
            input.prepend(option);
          }
          input.value = initial.values[key] ?? '';
        } else {
          input = element('input','text-input');
          input.type = 'number'; input.min = String(kind);
          if (Number.isFinite(upper)) input.max = String(upper);
          input.step = step || '1';
          input.value = initial.values[key] ?? '';
          input.placeholder = initial.values[key] === null ? '保持现有配置' : '';
          if (initial.values[key] !== null) input.required = true;
        }
        input.setAttribute('aria-label', label);
        row.append(input);
        inputs.push([key,input]); rows.push(row);
      }
      $('panel-config-fields').replaceChildren(...rows);
      const note = name === 'access' ? '调用次数、时长和冷却为 0 时不限制。'
        : name === 'usage' ? '预算按本地估算执行，0 表示不设上限。'
        : name === 'runtime' ? '排队上限为 0 时不排队。已在运行的实例不会因并发上限调低而被关闭。' : '';
      text($('panel-config-note'), note); $('panel-config-note').hidden = !note;
      stopPolling();
      dialog.showModal();
      validate();
    }
    function finish() { if (!saving && dialog.open) dialog.close(); }
    toggles.forEach(button => button.addEventListener('click', open));
    form.addEventListener('input', validate);
    form.addEventListener('change', validate);
    $('panel-config-close').addEventListener('click', finish);
    $('panel-config-cancel').addEventListener('click', finish);
    dialog.addEventListener('cancel', (event) => { event.preventDefault(); finish(); });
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
        const ok = await manage('write', {action:'save_panel_settings',changes,expected_revision:initial.revision}, () => {
          dialog.close();
          showToast('配置已保存', 'success');
        }, {updateSnapshot:true, onError: (err) => {text(status, err.message || '保存未完成，请重试'); status.hidden = false;}});
        if (!ok && dialog.open && status.hidden) {
          text(status, '当前无法保存，稍后重试'); status.hidden = false;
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
      toggles.forEach(button => {button.disabled = saving || state?.editable !== true;
        button.title = state?.editable === true ? '' : '当前宿主需在插件配置页编辑';});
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
          ? `$ ${values.monthly_budget_usd.toFixed(2)}` : '不限';
        const usage = snapshot.usage || {};
        const sec = Number.isFinite(usage.month_runtime_seconds) ? formatDuration(usage.month_runtime_seconds) : absent;
        const estimate = Number.isFinite(usage.estimated_month_usd) ? `$ ${usage.estimated_month_usd.toFixed(2)}` : absent;
        text($('settings-budget'), budget);
        text($('settings-billed'), sec);
        text($('settings-estimate'), estimate);
      }
    }
    return {render};
  }
  root.E2BPanelConfig = Object.freeze({create});
})(window);
