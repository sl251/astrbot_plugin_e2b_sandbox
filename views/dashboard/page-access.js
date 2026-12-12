/* 访问控制页辅助函数 — 两栏平铺默认策略与已知群聊筛选 */
(function () {
  'use strict';
  const byId = (id) => document.getElementById(id);
  const write = (id, value, unset = false) => {
    const node = byId(id);
    if (!node) return;
    node.textContent = value;
    node.classList?.toggle('is-unset', Boolean(unset));
  };
  const qty = (number, unit) => (Number.isFinite(number) ? (number > 0 ? [`${number} ${unit}`, false] : ['不限', true]) : ['—', true]);
  const duration = (number, format) => (Number.isFinite(number) ? (number > 0 ? [format(number), false] : ['不限', true]) : ['—', true]);

  function renderDefaults(snapshot, format) {
    const {capacity = {}, limits = {}, setup = {}} = snapshot;
    const white = setup.whitelist_enabled ?? limits.whitelist_enabled;
    const size = setup.whitelist_size;
    write(
      'access-admission',
      white === false ? '开放使用' : white === true
        ? (Number.isFinite(size) ? `白名单 · ${size} 人` : '白名单') : '—',
      white === undefined,
    );
    const warning = byId('access-whitelist-warning');
    if (warning) warning.hidden = !(white === true && size === 0);

    write(
      'access-isolation',
      capacity.sandbox_scope === 'group_member' ? '成员独立'
        : capacity.sandbox_scope === 'session' ? '同群共享' : '—',
      !capacity.sandbox_scope,
    );

    write('access-user-calls', ...qty(limits.user_daily_calls, '次/日'));
    write('access-group-calls', ...qty(limits.group_daily_calls, '次/日'));
    write('access-user-runtime', ...duration(limits.user_daily_runtime, format));
    write('access-group-runtime', ...duration(limits.group_daily_runtime, format));
    write('access-global-runtime', ...duration(limits.global_daily_runtime, format));

    const [uCd, uUnset] = qty(limits.user_cooldown_seconds, '秒');
    const [gCd, gUnset] = qty(limits.group_cooldown_seconds, '秒');
    write('access-cooldown-pair', uUnset && gUnset ? '不限' : `${uCd} / ${gCd}`, uUnset && gUnset);
    // 保留旧 ID 写入兼容
    write('access-user-cooldown', uCd, uUnset);
    write('access-group-cooldown', gCd, gUnset);
  }

  function groupLabel(snapshot, group) {
    const raw = String(group || '');
    const separator = raw.indexOf(':GroupMessage:');
    const id = separator < 0 ? raw : raw.slice(separator + ':GroupMessage:'.length);
    const platform = separator < 0 ? '' : raw.slice(0, separator);
    const directory = snapshot?.known_group_names;
    const name = directory && Object.prototype.hasOwnProperty.call(directory, raw) && typeof directory[raw] === 'string'
      ? directory[raw].trim() : '';
    return {title: name || id, secondary: [name ? id : '', platform].filter(Boolean).join(' · ')};
  }

  function filterGroups(snapshot, groups, query) {
    const terms = String(query || '').toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
    return groups.filter((group) => {
      const {title, secondary} = groupLabel(snapshot, group);
      const haystack = `${title} ${secondary} ${group}`.toLocaleLowerCase();
      return terms.every((term) => haystack.includes(term));
    });
  }

  window.E2BPageAccess = {renderDefaults, groupLabel, filterGroups};
})();
