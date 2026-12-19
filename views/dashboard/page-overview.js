/* 概览页 — 极简指标、趋势与已添加云商状态（纯 DOM 安全构建） */
(function initOverview(root) {
  'use strict';

  const DAY = 24 * 60 * 60;
  const detailsRenderers = new WeakMap();
  const resultLabels = Object.freeze({success: '成功', failure: '失败', timeout: '超时'});
  const $ = (id) => document.getElementById(id);
  const finite = (value) => typeof value === 'number' && Number.isFinite(value);
  const quantity = (value) => (finite(value) ? value : 0);
  const list = (value) => (Array.isArray(value) ? value.filter((item) => item && typeof item === 'object') : []);
  const print = (id, content) => {
    const target = $(id);
    if (target) target.textContent = content;
  };
  const show = (id, visible) => {
    const target = $(id);
    if (target) target.hidden = !visible;
  };

  function node(tag, className, content) {
    const result = document.createElement(tag);
    if (className) result.className = className;
    if (content !== undefined) result.textContent = String(content);
    return result;
  }

  function providerStatus(provider) {
    if (provider.state === 'disabled' || provider.enabled === false) return {label: '已停用', dot: 'dot'};
    if (provider.state === 'draining') return {label: '停新', tone: 'warning', dot: 'dot dot--paused'};
    const hasAccountCount = finite(provider.account_count);
    if (hasAccountCount && provider.account_count === 0) return {label: '未配置', dot: 'dot'};
    if (provider.available === false) return {label: '缺依赖', tone: 'warning', dot: 'dot dot--paused'};
    if (provider.routable === false) return {label: '不可分配', tone: 'warning', dot: 'dot dot--paused'};
    if (finite(provider.enabled_account_count) && provider.enabled_account_count === 0) {
      return {label: '无可用 Key', tone: hasAccountCount ? 'warning' : '', dot: 'dot dot--paused'};
    }
    if (provider.available === true && quantity(provider.enabled_account_count) > 0) {
      return {label: '可分配', available: true, dot: 'dot dot--running'};
    }
    return {label: '待确认', dot: 'dot'};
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
      if (!refs.has(ref)) refs.set(ref, key.available === true);
    });
    return {total: refs.size, available: [...refs.values()].filter(Boolean).length};
  }

  function keyCountByProvider(accounts, legacyKeys) {
    const map = new Map();
    accounts.forEach((acc) => {
      const pid = acc.provider_id || '';
      if (!pid) return;
      const cnt = Array.isArray(acc.credentials) ? acc.credentials.length : quantity(acc.credential_count);
      map.set(pid, (map.get(pid) || 0) + cnt);
    });
    if (!map.has('e2b') && legacyKeys.length > 0) {
      map.set('e2b', legacyKeys.length);
    }
    return map;
  }

  function renderProviders(providers, accounts, legacyKeys) {
    const target = $('overview-provider-list');
    if (!target) return;
    if (!providers.length) {
      target.replaceChildren(node('li', 'overview-empty', '未添加云商'));
      return;
    }
    const countsByPid = keyCountByProvider(accounts, legacyKeys);
    const visualFor = root.E2BPanelProviders?.visualFor;
    target.replaceChildren(...providers.map((provider) => {
      const status = providerStatus(provider);
      const pid = provider.provider_id || '';
      const visual = typeof visualFor === 'function'
        ? visualFor(pid)
        : {initials: String(provider.display_name || pid || '?').charAt(0).toUpperCase(), badgeClass: ''};
      const keyNum = countsByPid.get(pid) || 0;
      const row = node('li', 'overview-provider-row');
      const label = node('span', 'overview-provider-label');
      const badge = node('span', `provider-badge provider-badge--sm ${visual.badgeClass || ''}`, visual.initials);
      badge.setAttribute('aria-hidden', 'true');
      const textWrap = node('span', 'overview-provider-text');
      textWrap.append(
        node('span', 'overview-provider-name', provider.display_name || pid || '未知云商'),
        node('span', 'overview-secondary mono', `${keyNum} Key`),
      );
      label.append(badge, textWrap);

      const st = node('span', `overview-provider-status${status.tone ? ` overview-tone--${status.tone}` : ''}`);
      const dot = node('span', status.dot || 'dot');
      dot.setAttribute('aria-hidden', 'true');
      st.append(dot, node('span', '', status.label));
      row.append(label, st);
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

  function renderRecent(rows, keys, formatLocalTime, formatKeyDisplay, historyKey) {
    const target = $('overview-recent');
    if (!target) return;
    const visible = rows.slice(-5).reverse();
    if (visible.length === 0) {
      target.replaceChildren(node('li', 'overview-empty', '暂无执行记录'));
      return;
    }
    const labels = new Map(keys.map((key) => [key.key_ref, formatKeyDisplay(key.label, key.alias)]));
    target.replaceChildren(...visible.map((row) => {
      const item = node('li', 'overview-recent-row');
      const when = node('time', 'overview-secondary mono', formatLocalTime(row.started));
      const keyName = historyKey?.(row) || labels.get(row.key_ref) || '—';
      const duration = finite(row.seconds) ? `${row.seconds.toFixed(1)}s` : '—';
      const result = Object.hasOwn(resultLabels, row.result) ? resultLabels[row.result] : '未知';
      const chipCls = row.result === 'success'
        ? 'chip chip--running'
        : row.result === 'timeout'
          ? 'chip chip--paused'
          : row.result === 'failure'
            ? 'chip chip--danger'
            : 'chip chip--neutral';
      item.append(
        when,
        node('span', 'overview-recent-key', keyName),
        node('span', chipCls, result),
        node('span', 'overview-recent-duration mono', duration),
      );
      return item;
    }));
  }

  function render(deps) {
    if (!$('overview-running')) return false;
    $('tabpanel-monitor')?.classList.add('overview-ready');
    const {
      snapshot, trendMetric, renderTrendChart, renderLatencyChart, renderSplitBar, renderKeyLoadGrid,
      formatDuration, formatUsd, formatLocalTime, formatKeyDisplay,
    } = deps;
    const usage = snapshot.usage || {};
    const capacity = snapshot.capacity || {};
    const counts = snapshot.counts || {};
    const accounts = list(snapshot.accounts);
    const keys = list(snapshot.keys);
    const providers = list(snapshot.providers).filter((provider) => (
      Number(provider.account_count) > 0
      || (provider.provider_id === 'e2b' && keys.length > 0)
    ));
    const eligible = snapshot.default_route?.eligible;
    if (eligible) {
      for (let i = 0; i < providers.length; i++) {
        const pid = providers[i].provider_id;
        providers[i] = {...providers[i], routable: accounts.some(a => a.provider_id === pid && eligible.includes(a.account_id))};
      }
    }
    show('cloud-setup', !accounts.length && !keys.length && !counts.total && !usage.week?.count);
    print('setup-access', snapshot.setup?.whitelist_enabled
      ? '白名单已开启，请确认自己在名单中，或为指定群设置例外。' : '白名单已关闭，请确认允许使用沙箱的群和成员。');
    const displayKeys = new Map(keys.map(k => [k.key_ref, k]));
    for (const a of accounts) {
      for (const c of list(a.credentials)) {
        if (!displayKeys.has(c.key_ref)) displayKeys.set(c.key_ref, {...c, label: a.alias, alias: c.alias || c.label});
      }
    }
    const isWeek = $('usage-window')?.value === 'week';
    const range = isWeek ? '近 7 天' : '近 24 小时';
    const shortRange = isWeek ? '7 天' : '24 小时';
    const stats = usage[isWeek ? 'week' : 'day'] || {};
    const calls = quantity(stats.count);
    const succeeded = quantity(stats.success);
    const rate = finite(stats.success_rate) ? stats.success_rate : (calls ? succeeded / calls : null);
    const effectiveLimit = finite(capacity.runtime_limit) ? capacity.runtime_limit : capacity.limit;
    const supply = credentials(eligible ? accounts.filter(a => eligible.includes(a.account_id)) : accounts, eligible ? [] : keys);
    const total = credentials(accounts, keys).total;
    const currentCapacity = finite(effectiveLimit) ? `上限 ${effectiveLimit}` : '—';
    const availableCount = providers.filter((provider) => providerStatus(provider).available).length;
    const recent = inWindow(usage.recent, snapshot.generated_at, isWeek);

    print('overview-running', finite(counts.running) ? String(counts.running) : '—');
    print('overview-capacity', quantity(capacity.waiting) > 0 ? `${currentCapacity} · 排队 ${capacity.waiting}` : currentCapacity);
    print('overview-available-providers', providers.length ? `${availableCount} / ${providers.length}` : '0');
    print('overview-credentials', total ? `${supply.available} / ${total} Key` : '未添加 Key');
    print('overview-success', rate === null ? '—' : `${(rate * 100).toFixed(1)}%`);
    print('overview-execution-count', finite(stats.count) ? `${shortRange} · ${calls} 次` : shortRange);
    print('overview-billed', finite(usage.month_runtime_seconds) ? formatDuration(usage.month_runtime_seconds) : '—');
    print('overview-cost', finite(usage.estimated_month_usd) && quantity(usage.hourly_usd) > 0
      ? `估算 ${formatUsd(usage.estimated_month_usd)}`
      : '本月累计');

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
      print('overview-chart-summary', calls && finite(stats.average_seconds) ? `均值 ${stats.average_seconds.toFixed(1)}s` : '');
      print('overview-latency-summary', calls && finite(stats.p95_seconds) ? `P95 ${stats.p95_seconds.toFixed(1)}s` : '');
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
      renderKeyLoadGrid(list(stats.keys), [...displayKeys.values()]);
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
    renderProviders(providers, accounts, keys);
    print('overview-activity-range', range);
    renderRecent(recent, [...displayKeys.values()], formatLocalTime, formatKeyDisplay, deps.historyKey);
    return true;
  }

  root.E2BPageOverview = Object.freeze({render, inWindow, providerStatus, credentials});
}(window));
