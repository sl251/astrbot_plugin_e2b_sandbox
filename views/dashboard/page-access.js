/* Access view helpers. The host owns global settings; group writes use the existing bridge. */
(function () {
  'use strict';
  const byId = (id) => document.getElementById(id);
  const write = (id, value) => { const node = byId(id); if (node) node.textContent = value; };
  const qty = (number, unit) => Number.isFinite(number) ? (number > 0 ? `${number} ${unit}` : '不限') : '—';
  const duration = (number, format) => Number.isFinite(number) ? (number > 0 ? format(number) : '不限') : '—';

  function renderDefaults(snapshot, format) {
    const {capacity = {}, limits = {}, setup = {}} = snapshot;
    const white = setup.whitelist_enabled ?? limits.whitelist_enabled;
    const size = setup.whitelist_size;
    write('access-admission', white === false ? '不限制白名单' : white === true
      ? (Number.isFinite(size) ? `用户白名单 · ${size} 人` : '用户白名单') : '—');
    const warning = byId('access-whitelist-warning');
    if (warning) warning.hidden = !(white === true && size === 0);
    write('access-isolation', capacity.sandbox_scope === 'group_member' ? '群内成员独立'
      : capacity.sandbox_scope === 'session' ? '同群共享' : '—');
    write('access-user-calls', qty(limits.user_daily_calls, '次/日'));
    write('access-group-calls', qty(limits.group_daily_calls, '次/日'));
    write('access-user-runtime', duration(limits.user_daily_runtime, format));
    write('access-group-runtime', duration(limits.group_daily_runtime, format));
    write('access-user-cooldown', qty(limits.user_cooldown_seconds, '秒'));
    write('access-group-cooldown', qty(limits.group_cooldown_seconds, '秒'));
    write('access-global-runtime', duration(limits.global_daily_runtime, format));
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
