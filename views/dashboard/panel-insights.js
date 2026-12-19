/* E2B 云沙箱控制台纯计算辅助模块：配置体检与群聊规则生效文案推导。 */
(function initE2BPanelInsights() {
  'use strict';

  const LEVEL_ORDER = Object.freeze({error: 0, warn: 1, info: 2});
  const isFiniteNum = (value) => typeof value === 'number' && Number.isFinite(value);

  /**
   * 根据快照与运行状态生成按严重级别排序的配置体检条目。
   * 仅做纯计算，缺字段或异常类型时安全忽略，不抛出异常。
   */
  function computeHealthIssues(snapshot, options) {
    if (!snapshot || typeof snapshot !== 'object') return [];
    const limitMismatch = Boolean(options && options.limitMismatch);
    const keys = Array.isArray(snapshot.keys)
      ? snapshot.keys.filter((item) => item && typeof item === 'object')
      : null;
    const setup = snapshot.setup && typeof snapshot.setup === 'object' ? snapshot.setup : {};
    const limits = snapshot.limits && typeof snapshot.limits === 'object' ? snapshot.limits : {};
    const usage = snapshot.usage && typeof snapshot.usage === 'object' ? snapshot.usage : {};
    const capacity = snapshot.capacity && typeof snapshot.capacity === 'object' ? snapshot.capacity : {};
    const counts = snapshot.counts && typeof snapshot.counts === 'object' ? snapshot.counts : {};

    const issues = [];

    const accounts = Array.isArray(snapshot.accounts)
      ? snapshot.accounts.filter((item) => item && typeof item === 'object')
      : null;
    const hasConfiguredMultiCloud = Boolean(
      accounts && accounts.some((acc) => Number(acc.credential_count || 0) > 0)
    );
    const hasActiveMultiCloud = Boolean(accounts?.some((acc) =>
      (acc.effective_status || acc.state) === 'enabled' && Number(acc.active_credential_count || 0) > 0
      && (!Array.isArray(snapshot.providers) || snapshot.providers.some(
        (p) => p.provider_id === acc.provider_id && p.available !== false
      ))
    ));
    const legacyAvailable = !accounts?.some((a) => a.source === 'legacy_e2b')
      && keys?.some((key) => key.available !== false);

    if (keys && keys.length === 0 && !hasConfiguredMultiCloud) {
      issues.push({
        level: 'error',
        id: 'no_keys',
        title: '未配置云沙箱凭据',
        tab: 'keys',
      });
    } else if (
      (keys?.length || hasConfiguredMultiCloud) && !legacyAvailable && !hasActiveMultiCloud
    ) {
      issues.push({
        level: 'error',
        id: 'keys_unavailable',
        title: '暂无可用的云账号',
        tab: 'keys',
      });
    }

    if (hasActiveMultiCloud && snapshot.default_route?.eligible?.length === 0) {
      issues.push({id: 'no_route', level: 'error', title: '默认新会话暂无可分配账号',
        detail: snapshot.default_route.reason, tab: 'keys'});
    }

    if (setup.whitelist_enabled === true && isFiniteNum(setup.whitelist_size) && setup.whitelist_size === 0) {
      issues.push({
        level: 'error',
        id: 'whitelist_empty',
        title: '白名单已启用但名单为空',
        detail: '除群规则设为『允许全群』的群外，所有人都会被拒绝。',
        field: '启用用户白名单 / 白名单用户 ID',
      });
    }

    const monthlyBudget = isFiniteNum(limits.monthly_budget_usd)
      ? limits.monthly_budget_usd
      : (isFiniteNum(usage.monthly_budget_usd) ? usage.monthly_budget_usd : 0);
    const hourlyUsd = isFiniteNum(usage.hourly_usd) ? usage.hourly_usd : 0;
    const billingPreset = typeof usage.billing_preset === 'string' ? usage.billing_preset : '';

    if (monthlyBudget > 0 && !(hourlyUsd > 0)) {
      if (billingPreset === 'off') {
        issues.push({
          level: 'warn',
          id: 'budget_inactive',
          title: '已填写月预算但费用估算未开启',
          detail: '启用费用估算后，月预算才会生效。',
          field: '费用估算规格',
        });
      } else {
        issues.push({
          level: 'error',
          id: 'budget_without_rate',
          title: '设置了月预算但未填有效费率',
          detail: '补全费率前，所有执行都会被拒绝。',
          field: '费用估算规格 / 自定义每小时费率',
        });
      }
    } else if (monthlyBudget > 0 && hourlyUsd > 0 && isFiniteNum(usage.estimated_month_usd)) {
      const ratio = usage.estimated_month_usd / monthlyBudget;
      if (ratio >= 0.9) {
        const pct = Math.round(ratio * 1000) / 10;
        issues.push({
          level: 'warn',
          id: 'budget_near',
          title: ratio >= 1 ? '本月预估费用已达到预算上限' : '本月预估费用接近预算上限',
          detail: `当前已达月预算的 ${pct}%，达到 100% 后将暂停新执行。`,
          field: '每月预估预算上限',
        });
      }
    }

    if (isFiniteNum(capacity.available) && capacity.available === 0
        && isFiniteNum(capacity.waiting) && capacity.waiting > 0) {
      issues.push({
        level: 'warn',
        id: 'queue_full',
        title: '并发槽位已满，有请求在排队',
        detail: `当前有 ${Math.floor(capacity.waiting)} 个请求正在等待空闲槽位。`,
        field: '同时运行上限',
      });
    }

    if (limitMismatch) {
      issues.push({
        level: 'info',
        id: 'limit_pending',
        title: '并发上限修改待生效',
        tab: 'settings',
      });
    }

    if (isFiniteNum(counts.unknown) && counts.unknown > 0) {
      const unknownCount = Math.floor(counts.unknown);
      issues.push({
        level: 'info',
        id: 'unknown_instances',
        title: `${unknownCount} 台实例状态待确认`,
        detail: '在实例页核对云端状态。',
        tab: 'sessions',
      });
    }

    const totalCount = isFiniteNum(counts.total) ? counts.total : null;
    const runtimeSec = isFiniteNum(usage.runtime_seconds) ? usage.runtime_seconds : 0;
    if (keys && keys.length > 0 && totalCount === 0 && !(runtimeSec > 0)) {
      issues.push({
        level: 'info',
        id: 'first_run',
        title: '尚无沙箱记录',
        detail: '在聊天中让 Bot 运行一段 Python 代码即可创建第一台云沙箱。',
      });
    }

    issues.sort((a, b) => (LEVEL_ORDER[a.level] ?? 9) - (LEVEL_ORDER[b.level] ?? 9));
    return issues;
  }

  /**
   * 结合全局默认模式与白名单状态，生成群聊例外规则的实际生效说明。
   */
  function describeGroupEffect(rule, ctx) {
    const row = rule && typeof rule === 'object' ? rule : {};
    const scope = typeof row.scope === 'string' ? row.scope : 'inherit';
    if (scope === 'disabled') {
      return '本群无法使用云沙箱';
    }
    const admission = typeof row.admission === 'string' ? row.admission : 'inherit';
    const context = ctx && typeof ctx === 'object' ? ctx : {};
    const globalScope = context.globalScope === 'group_member' ? 'group_member' : 'session';
    const globalLabel = globalScope === 'group_member' ? '成员独立' : '全群共享';

    let scopeText;
    if (scope === 'inherit') {
      scopeText = `${globalLabel}（跟随全局）`;
    } else if (scope === 'group_member') {
      scopeText = '成员独立';
    } else {
      scopeText = '全群共享';
    }

    let admissionText;
    if (admission === 'all') {
      admissionText = '群内所有人可用';
    } else {
      const whitelistEnabled = typeof context.whitelistEnabled === 'boolean'
        ? context.whitelistEnabled
        : true;
      const hasSize = isFiniteNum(context.whitelistSize);
      const whitelistSize = hasSize ? Math.max(0, Math.floor(context.whitelistSize)) : null;
      if (!whitelistEnabled) {
        admissionText = '所有人可用（白名单未启用）';
      } else if (whitelistSize === 0) {
        admissionText = '白名单为空，无人可用';
      } else if (whitelistSize !== null) {
        admissionText = `仅白名单内 ${whitelistSize} 人可用`;
      } else {
        admissionText = '仅白名单内用户可用';
      }
    }

    return `${scopeText} · ${admissionText}`;
  }

  window.E2BPanelInsights = Object.freeze({
    computeHealthIssues,
    describeGroupEffect,
  });
})();
