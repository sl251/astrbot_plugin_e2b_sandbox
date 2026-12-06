/* Overview: present one local snapshot without mixing current, selected-range and calendar-month totals. */
(function initOverview(root) {
  'use strict';

  const DAY = 24 * 60 * 60;
  const detailsRenderers = new WeakMap();
  const resultLabels = Object.freeze({success: '成功', failure: '失败', timeout: '超时'});
  const $ = (id) => document.getElementById(id);
  const finite = (value) => typeof value === 'number' && Number.isFinite(value);
  const quantity = (value) => (finite(value) ? value : 0);
  const list = (value) => Array.isArray(value) ? value.filter((item) => item && typeof item === 'object') : [];
  const print = (id, content) => {
    const node = $(id);
    if (node) node.textContent = content;
  };
  const show = (id, visible) => {
    const node = $(id);
    if (node) node.hidden = !visible;
  };

  function node(tag, className, content) {
    const result = document.createElement(tag);
    result.className = className;
    if (content !== undefined) result.textContent = content;
    return result;
  }

  function providerStatus(provider) {
    if (provider.state === 'disabled' || provider.enabled === false) return {label: '已停用'};
    if (provider.state === 'draining') return {label: '停止分配', tone: 'warning'};
    const hasAccountCount = finite(provider.account_count);
    if (hasAccountCount && provider.account_count === 0) return {label: '未配置'};
    if (provider.available === false) return {label: '依赖不可用', tone: 'warning'};
    if (finite(provider.enabled_account_count) && provider.enabled_account_count === 0) {
      return {label: '无可用账号', tone: hasAccountCount ? 'warning' : ''};
    }
    if (provider.available === true && quantity(provider.enabled_account_count) > 0) {
      return {label: '可用', available: true};
    }
    return {label: '待确认'};
  }

  function credentials(accounts, legacyKeys) {
    const refs = new Map();
    accounts.forEach((account) => {
      list(account.credentials).forEach((key) => {
        const ref = key.key_ref || `${account.account_id || ''}:${key.cred_id || refs.size}`;
        const available = account.effective_status === 'enabled' && key.available === true;
        refs.set(ref, Boolean(refs.get(ref)) || available);
      });
    });
    legacyKeys.forEach((key, index) => {
      const ref = key.key_ref || key.cred_id || `legacy:${index}`;
      // The account snapshot contains effective provider/account state. Favor it
      // over the legacy pool's key-only state when both describe the same ref.
      if (!refs.has(ref)) refs.set(ref, key.available === true);
    });
    return {total: refs.size, available: [...refs.values()].filter(Boolean).length};
  }

  function renderProviders(providers) {
    const target = $('overview-provider-list');
    if (!target) return;
    if (!providers.length) {
      target.replaceChildren(node('li', 'overview-empty', '没有云服务状态'));
      return;
    }
    target.replaceChildren(...providers.map((provider) => {
      const status = providerStatus(provider);
      const row = node('li', 'overview-provider-row');
      const group = node('span', 'overview-provider-label');
      group.append(
        node('span', 'overview-provider-name', provider.display_name || provider.provider_id || '未知云商'),
        node('span', 'overview-secondary', finite(provider.account_count) ? `${provider.account_count} 个账号` : '账号数未知'),
      );
      row.append(group, node('span', `overview-provider-status${status.tone ? ` overview-tone--${status.tone}` : ''}`, status.label));
      return row;
    }));
  }

  function inWindow(recent, generatedAt, isWeek) {
    const now = finite(generatedAt) ? generatedAt : Date.now() / 1000;
    const since = now - (isWeek ? 7 : 1) * DAY;
    return list(recent)
      .filter((entry) => finite(entry.started) && entry.started >= since && entry.started <= now)
      .sort((a, b) => a.started - b.started);
  }

  function renderRecent(rows, keys, formatLocalTime, formatKeyDisplay) {
    const target = $('overview-recent');
    if (!target) return;
    const visible = rows.slice(-5).reverse();
    if (visible.length === 0) {
      target.replaceChildren(node('li', 'overview-empty', '此时间范围内没有执行记录'));
      return;
    }
    const labels = new Map(keys.map((key) => [key.key_ref, formatKeyDisplay(key.label, key.alias)]));
    target.replaceChildren(...visible.map((row) => {
      const item = node('li', 'overview-recent-row');
      const when = node('time', 'overview-secondary', formatLocalTime(row.started));
      const keyName = row.key_ref ? (labels.get(row.key_ref) || '未列出的凭据') : '无凭据记录';
      const duration = finite(row.seconds) ? `${row.seconds.toFixed(1)} 秒` : '—';
      const result = Object.hasOwn(resultLabels, row.result) ? resultLabels[row.result] : '未知';
      const tone = row.result === 'failure' ? ' overview-tone--danger' : row.result === 'timeout' ? ' overview-tone--warning' : '';
      item.append(
        when,
        node('span', 'overview-recent-key', keyName),
        node('span', `overview-recent-result${tone}`, result),
        node('span', 'overview-recent-duration', duration),
      );
      return item;
    }));
  }

  function render(deps) {
    if (!$('overview-running')) return false;
    $('tabpanel-monitor')?.classList.add('overview-ready');
    const {snapshot, trendMetric, renderTrendChart, renderLatencyChart, renderSplitBar, renderKeyLoadGrid,
      formatDuration, formatUsd, formatLocalTime, formatKeyDisplay} = deps;
    const usage = snapshot.usage || {};
    const capacity = snapshot.capacity || {};
    const counts = snapshot.counts || {};
    const providers = list(snapshot.providers).filter((provider) => Number(provider.account_count) > 0);
    const accounts = list(snapshot.accounts);
    const keys = list(snapshot.keys);
    const isWeek = $('usage-window')?.value === 'week';
    const range = isWeek ? '近 7 天' : '近 24 小时';
    const shortRange = isWeek ? '7 天' : '24 小时';
    const stats = usage[isWeek ? 'week' : 'day'] || {};
    const calls = quantity(stats.count);
    const succeeded = quantity(stats.success);
    const rate = finite(stats.success_rate) ? stats.success_rate : (calls ? succeeded / calls : null);
    const effectiveLimit = finite(capacity.runtime_limit) ? capacity.runtime_limit : capacity.limit;
    const supply = credentials(accounts, keys);
    const currentCapacity = finite(effectiveLimit) ? `并发上限 ${effectiveLimit}` : '并发上限未知';
    const availableCount = providers.filter((provider) => providerStatus(provider).available).length;
    const recent = inWindow(usage.recent, snapshot.generated_at, isWeek);

    print('overview-running', finite(counts.running) ? counts.running : '—');
    print('overview-capacity', quantity(capacity.waiting) > 0 ? `${currentCapacity} · 等待 ${capacity.waiting}` : currentCapacity);
    print('overview-available-providers', providers.length ? `${availableCount} / ${providers.length}` : '—');
    print('overview-credentials', supply.total ? `可用凭据 ${supply.available} / ${supply.total}` : '未配置凭据');
    print('overview-success', rate === null ? '—' : `${(rate * 100).toFixed(1)}%`);
    print('overview-execution-count', finite(stats.count) ? `${range} · ${calls} 次` : `${range} · 无统计`);
    print('overview-billed', finite(usage.month_runtime_seconds) ? formatDuration(usage.month_runtime_seconds) : '—');
    print('overview-cost', finite(usage.estimated_month_usd) && quantity(usage.hourly_usd) > 0
      ? `按全局费率估算 ${formatUsd(usage.estimated_month_usd)}`
      : '未启用费用估算');

    const latency = trendMetric === 'latency';
    show('overview-trend-graph', !latency);
    show('overview-latency-graph', latency);
    for (const metric of ['time', 'calls', 'latency']) {
      const button = $(`trend-${metric}`);
      if (!button) continue;
      button.classList.toggle('is-active', trendMetric === metric);
      button.setAttribute('aria-pressed', trendMetric === metric ? 'true' : 'false');
    }
    const run = quantity(stats.exec_seconds);
    const idle = quantity(stats.idle_seconds);
    const billed = finite(stats.billed_seconds) ? stats.billed_seconds : run + idle;
    const hourlyUsd = quantity(usage.hourly_usd);
    if (latency) {
      renderLatencyChart(recent);
      print('overview-chart-summary', calls && finite(stats.average_seconds) ? `区间均值 ${stats.average_seconds.toFixed(1)} 秒` : '');
      print('overview-latency-summary', calls && finite(stats.p95_seconds) ? `区间 P95 ${stats.p95_seconds.toFixed(1)} 秒` : '');
    } else {
      const hasSamples = trendMetric === 'calls' ? calls > 0 : billed > 0;
      renderTrendChart(hasSamples ? stats : {...stats, trend: []}, isWeek, shortRange, hourlyUsd);
      const summary = trendMetric === 'calls'
        ? (calls ? `成功 ${succeeded} · 超时 ${quantity(stats.timeout)} · 失败 ${quantity(stats.failure)}` : '')
        : (billed > 0 ? `运行 ${formatDuration(run)} · 空载 ${formatDuration(idle)}` : '');
      print('overview-chart-summary', summary);
    }
    const share = billed > 0 ? Math.min(1, Math.max(0, run / billed)) : null;
    const breakdown = document.querySelector('#tabpanel-monitor .overview-breakdown')?.closest('details');
    const renderBreakdown = () => {
      renderSplitBar(shortRange, run, idle, billed, share, hourlyUsd, capacity.idle_pause_seconds);
      renderKeyLoadGrid(list(stats.keys), keys);
    };
    if (breakdown) {
      if (!detailsRenderers.has(breakdown)) {
        breakdown.addEventListener('toggle', () => {
          if (breakdown.open) detailsRenderers.get(breakdown)?.();
        });
      }
      detailsRenderers.set(breakdown, renderBreakdown);
      if (breakdown.open) renderBreakdown();
    }
    renderProviders(providers);
    print('overview-activity-range', range);
    renderRecent(recent, keys, formatLocalTime, formatKeyDisplay);
    return true;
  }

  root.E2BPageOverview = Object.freeze({render, inWindow, providerStatus, credentials});
}(window));
