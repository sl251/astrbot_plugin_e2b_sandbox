/* E2B 云沙箱可视化控制台交互逻辑。所有服务端返回文本统一通过 textContent 写入以防御 XSS。 */
(function startE2BPanel() {
  'use strict';
  const POLL_MS = 10000;
  const TICK_MS = 1000;
  const TOAST_MS = 2600;
  const FAILURE_LIMIT = 3;
  const BRIDGE_READY_MS = 8000;
  const COMPACT_CARD_WIDTH = 704;
  const RING_R = 15;
  const RING_C = 2 * Math.PI * RING_R;
  const VALID_PAGE_SIZES = Object.freeze([10, 20, 50]);
  const TAB_ORDER = Object.freeze(['monitor', 'sessions', 'keys', 'groups', 'settings']);
  const THEME_MODES = Object.freeze(['auto', 'light', 'dark']);
  const THEME_LABELS = Object.freeze({auto: '跟随宿主', light: '浅色', dark: '深色'});
  const BILLING_PRESET_LABELS = Object.freeze({
    e2b_2c512m: '2C/512M · $0.109/时',
    e2b_2c1g: '2C/1G · $0.117/时',
    e2b_2c4g: '2C/4G · $0.166/时',
    e2b_4c8g: '4C/8G · $0.331/时',
    e2b_8c8g: '8C/8G · $0.533/时',
    custom: '自定义费率',
  });
  const STATUS_LABELS = Object.freeze({
    running: '运行中',
    idle: '本地空闲',
    deployed: '已部署',
    paused: '已休眠',
    starting: '唤醒中',
    unknown: '待确认',
  });
  const PLATFORM_NAMES = Object.freeze({
    aiocqhttp: 'QQ',
    onebot: 'QQ',
    qqofficial: 'QQ 官方',
    webchat: 'WebChat',
    telegram: 'Telegram',
    discord: 'Discord',
    lark: '飞书',
    feishu: '飞书',
    wecom: '企业微信',
    wechatpadpro: '微信',
    gewechat: '微信',
    slack: 'Slack',
    dingtalk: '钉钉',
    kook: 'KOOK',
  });
  const BLOCKED_LABELS = Object.freeze({
    busy: '正在执行中',
    owner_missing: '原 Key 已移除',
    identity_unconfirmed: '沙箱 ID 待确认',
    stopping: '插件停止中',
    session_busy: '该会话正在执行或清理，操作未排队。',
    stale_target: '目标沙箱或版本已变化，请刷新后重试。',
    target_missing: '目标会话已不存在，请刷新面板。',
    ambiguous_target: '存在重复会话记录，已拒绝操作。',
    invalid_target: '目标标识无效，请刷新面板。',
    pause_unconfirmed: '暂停未确认，请刷新检查。',
    kill_unconfirmed: '销毁未确认，请刷新检查。',
    operation_failed: '云端操作未确认，请刷新检查。',
  });
  const EXECUTION_LABELS = Object.freeze({success: '成功', failure: '失败', timeout: '超时'});
  const EXECUTION_CHIP_CLASSES = Object.freeze({
    success: 'chip chip--running',
    failure: 'chip chip--danger',
    timeout: 'chip chip--paused',
  });
  const GROUP_SCOPES = Object.freeze({
    inherit: '跟随全局',
    session: '全群共享',
    group_member: '成员独立',
    disabled: '禁用沙箱',
  });
  const CLOUD_LABELS = Object.freeze({
    key_missing: '原 Key 缺失',
    expired: '实例已失效',
    mismatch: '状态不一致',
    orphan: '未绑定实例',
    unconfirmed: '找到待确认实例',
    unconfirmed_missing: '云端无此实例',
    unverified: '暂无法确认',
  });
  const CLOUD_CHIP_CLASSES = Object.freeze({
    key_missing: 'chip chip--danger',
    expired: 'chip chip--paused',
    mismatch: 'chip chip--paused',
    orphan: 'chip chip--danger',
    unconfirmed: 'chip chip--primary',
    unconfirmed_missing: 'chip chip--paused',
    unverified: 'chip chip--neutral',
  });
  const INCOMPLETE_REASON_LABELS = Object.freeze({
    timeout: '超时',
    auth: '鉴权失败',
    rate_limit: '触发限流',
    quota: '额度不足',
    truncated: '结果分页截断',
    sdk_unavailable: 'SDK 不支持列表',
    network: '网络异常',
  });

  const $ = (id) => document.getElementById(id);
  const dom = {
    refresh: $('refresh-button'),
    refreshIcon: $('refresh-icon'),
    refreshLabel: $('refresh-label'),
    retry: $('retry-button'),
    auto: $('auto-refresh'),
    pollPill: $('poll-pill'),
    poll: $('poll-state'),
    themeToggle: $('theme-toggle'),
    themeLabel: $('theme-label'),
    scopeBadge: $('scope-badge'),
    noticeBar: $('notice-bar'),
    notice: $('notice'),
    version: $('plugin-version'),
    uptime: $('plugin-uptime'),
    lastUpdated: $('last-updated'),
    tabMonitor: $('tab-monitor'),
    tabSessions: $('tab-sessions'),
    tabGroups: $('tab-groups'),
    tabKeys: $('tab-keys'),
    tabSettings: $('tab-settings'),
    tabKeysDot: $('tab-keys-dot'),
    panelMonitor: $('tabpanel-monitor'),
    panelSessions: $('tabpanel-sessions'),
    panelGroups: $('tabpanel-groups'),
    panelKeys: $('tabpanel-keys'),
    panelSettings: $('tabpanel-settings'),
    viewSwitchWrap: $('view-switch-wrap'),
    viewTableBtn: $('view-table-btn'),
    viewCardBtn: $('view-card-btn'),
    sessionsRegion: $('sessions-region'),
    tableWrap: $('table-wrap'),
    list: $('session-list'),
    empty: $('session-empty'),
    emptyTitle: $('empty-title'),
    resetFilters: $('reset-filters'),
    search: $('session-search'),
    filter: $('status-filter'),
    providerFilter: $('provider-filter'),
    statusPills: $('status-pills'),
    sort: $('session-sort'),
    pageSize: $('page-size'),
    previous: $('previous-page'),
    next: $('next-page'),
    page: $('page-label'),
    pageSummary: $('page-summary'),
    keys: $('key-list'),
    dialog: $('confirm-dialog'),
    groupDialog: $('group-dialog'),
    managementDialog: $('management-confirm'),
    confirm: $('confirm-action'),
    cancel: $('cancel-action'),
    pauseAck: $('pause-ack'),
    killId: $('kill-id'),
    fillKillId: $('fill-kill-id'),
    killMatchHint: $('kill-match-hint'),
    feedback: $('action-feedback'),
    tooltip: $('chart-tooltip'),
    toast: $('toast'),
    toastText: $('toast-text'),
    toastClose: $('toast-close'),
  };

  let client = null;
  let snapshot = null;
  let snapshotReceivedAt = 0;
  let baseUptimeSeconds = null;
  let pollTimer = null;
  let tickTimer = null;
  let searchTimer = null;
  let readyTimer = null;
  let toastTimer = null;
  let resizeObserver = null;
  let unsubscribeContext = null;
  let lastFocusedElement = null;
  let readController = null;
  let readSequence = 0;
  let failures = 0;
  let pageIndex = 0;
  let accountFilter = '';
  let activeTab = dom.tabMonitor ? 'monitor' : 'sessions';
  let trendMetric = 'time';
  let viewMode = 'table';
  let themeMode = 'auto';
  let hostIsDark = null;
  let pendingTarget = null;
  let actionBusy = false;
  let isLoading = false;
  let bridgeUnavailable = false;
  let disposed = false;
  let historyPage = 0;
  let lastCloudResult = null;
  let providerController = null;
  let settingsController = null;
  const busyScopes = {history: false, diagnostics: false, write: false, cloud: false};

  const keyCountdowns = [];
  const keyCooldownPeaks = Object.create(null);
  const relativeTimeNodes = [];
  const lifespanNodes = [];

  const isAnyDialogOpen = () => Boolean(
    (dom.dialog && dom.dialog.open)
    || (dom.groupDialog && dom.groupDialog.open)
    || (dom.managementDialog && dom.managementDialog.open)
    || $('key-add-dialog')?.open
    || $('account-detail')?.open
    || $('routing-dialog')?.open
    || $('input-modal')?.open
    || $('panel-config-dialog')?.open
    || $('session-detail')?.open
  );

  /* 现代顶层 <dialog> 退出动效探测与 closedby="any" 坐标外部点击回退 */
  let _supportsDisplayTransition;
  function canTransitionDisplay() {
    if (_supportsDisplayTransition !== undefined) return _supportsDisplayTransition;
    if (!window.CSS?.supports?.('transition-behavior', 'allow-discrete') || !document.body || typeof window.getComputedStyle !== 'function') {
      return false;
    }
    const probe = document.createElement('div');
    probe.style.cssText = 'transition: display 1s allow-discrete !important; display: block;';
    document.body.appendChild(probe);
    window.getComputedStyle(probe).display;
    probe.style.display = 'none';
    _supportsDisplayTransition = window.getComputedStyle(probe).display === 'block';
    probe.remove();
    return _supportsDisplayTransition;
  }

  function supportsTopLayerExit() {
    return Boolean(window.CSS?.supports?.('overlay', 'auto') && canTransitionDisplay());
  }

  async function closeTopLayer(dlg) {
    if (!dlg || !dlg.open || typeof dlg.close !== 'function') return;
    if (!supportsTopLayerExit() && typeof dlg.getAnimations === 'function') {
      dlg.setAttribute('data-closing', '');
      const anims = dlg.getAnimations({subtree: true});
      if (anims.length > 0) {
        await Promise.race([
          Promise.allSettled(anims.map((a) => a.finished)),
          new Promise((r) => window.setTimeout(r, 320)),
        ]);
      }
      if (!dlg.hasAttribute('data-closing')) return;
      dlg.removeAttribute('data-closing');
    }
    dlg.close();
  }

  function initDialogEnhancements() {
    if (typeof document.querySelectorAll !== 'function') return;
    const nativeClosedBy = typeof window.HTMLDialogElement === 'function'
      && 'closedBy' in window.HTMLDialogElement.prototype;
    document.querySelectorAll('dialog').forEach((dlg) => {
      if (dlg.id !== 'management-confirm') {
        dlg.addEventListener('close', () => { dlg.returnValue = ''; });
      }
      if (!nativeClosedBy && dlg.getAttribute('closedby') === 'any') {
        const outside = (e) => {
          const r = dlg.getBoundingClientRect();
          return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
        };
        let pressedOutside = false;
        dlg.addEventListener('pointerdown', (e) => { pressedOutside = outside(e); });
        dlg.addEventListener('pointerup', (e) => { if (pressedOutside && outside(e)) void closeTopLayer(dlg); });
      }
    });
  }
  const hasOwn = (object, key) => Object.prototype.hasOwnProperty.call(object, key);
  const isFiniteNum = (value) => typeof value === 'number' && Number.isFinite(value);
  const number = (value) => (isFiniteNum(value) ? value : 0);
  const displayNumber = (value) => (isFiniteNum(value) ? String(value) : '—');
  const safeLabel = (value, fallback = '—') => (typeof value === 'string' && value.trim() ? value.trim() : fallback);
  const isImeComposing = (event) => Boolean(event && (event.isComposing || event.keyCode === 229));

  const text = (node, value) => {
    if (!node) return;
    node.textContent = value == null || Number.isNaN(value) ? '—' : String(value);
  };

  const element = (tag, className, value) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value != null) text(node, value);
    return node;
  };

  let cachedSvgNs = '';
  function resolveSvgNamespace() {
    const existing = typeof document.querySelector === 'function' ? document.querySelector('svg') : null;
    if (existing && existing.namespaceURI) return existing.namespaceURI;
    const tpl = $('tpl-icon-group');
    const tplSvg = tpl && tpl.content && tpl.content.firstElementChild;
    return (tplSvg && tplSvg.namespaceURI) || '';
  }

  function svgNode(tag, attrs = {}, value) {
    if (!cachedSvgNs) cachedSvgNs = resolveSvgNamespace();
    const node = (cachedSvgNs && typeof document.createElementNS === 'function')
      ? document.createElementNS(cachedSvgNs, tag)
      : document.createElement(tag);
    Object.keys(attrs).forEach((key) => {
      if (attrs[key] != null) node.setAttribute(key, String(attrs[key]));
    });
    if (value != null) text(node, value);
    return node;
  }

  function cloneIcon(templateId, fallbackClass = '') {
    const tpl = $(templateId);
    if (tpl && tpl.content && typeof tpl.content.cloneNode === 'function') {
      return tpl.content.cloneNode(true);
    }
    return element('span', fallbackClass);
  }

  /* 悬浮图表提示 */
  function hideTooltip() {
    if (dom.tooltip) dom.tooltip.hidden = true;
  }

  function moveTooltip(event) {
    if (!dom.tooltip || !dom.tooltip.style || !event) return;
    const vw = typeof window.innerWidth === 'number' ? window.innerWidth : 960;
    const x = Math.min(Math.max(12, vw - 270), (event.clientX || 0) + 12);
    const y = Math.max(12, (event.clientY || 0) - 38);
    dom.tooltip.style.left = `${x}px`;
    dom.tooltip.style.top = `${y}px`;
  }

  function attachTooltip(node, message) {
    if (!node || !message) return;
    node.appendChild(svgNode('title', {}, message));
    if (!dom.tooltip || typeof node.addEventListener !== 'function') return;
    node.addEventListener('mouseenter', (event) => {
      text(dom.tooltip, message);
      dom.tooltip.hidden = false;
      moveTooltip(event);
    });
    node.addEventListener('mousemove', moveTooltip);
    node.addEventListener('mouseleave', hideTooltip);
  }

  /* 身份与时间格式化 */
  function parseSessionIdentity(rawLabel) {
    const raw = safeLabel(rawLabel, '');
    if (!raw) return {title: '未命名会话', platform: '', isGroup: false, raw: ''};
    let mainPart = raw;
    let memberId = '';
    const memberSplit = raw.indexOf('#user:');
    if (memberSplit !== -1) {
      mainPart = raw.slice(0, memberSplit);
      memberId = raw.slice(memberSplit + 6).trim();
    }
    mainPart = mainPart.replace(/#scope:\d+$/, '');
    const parts = mainPart.split(':');
    if (parts.length >= 3) {
      const rawPlatform = parts[0].trim();
      const rawKind = parts[1].trim();
      const peerId = parts.slice(2).join(':').trim();
      const lowerPlatform = rawPlatform.toLowerCase();
      const platform = hasOwn(PLATFORM_NAMES, lowerPlatform) ? PLATFORM_NAMES[lowerPlatform] : rawPlatform;
      const lowerKind = rawKind.toLowerCase();
      const isGroup = lowerKind.includes('group') || lowerKind.includes('guild') || lowerKind.includes('channel');
      if (isGroup) {
        const title = memberId ? `群聊 ${peerId || '未知'} · 成员 ${memberId}` : `群聊 ${peerId || raw}`;
        return {title, platform, isGroup: true, raw};
      }
      if (lowerKind.includes('friend') || lowerKind.includes('private') || lowerKind.includes('direct')) {
        return {title: `私聊 ${peerId || raw}`, platform, isGroup: false, raw};
      }
      return {title: peerId || raw, platform, isGroup: false, raw};
    }
    return {title: raw, platform: '', isGroup: false, raw};
  }

  function formatKeyDisplay(label, alias) {
    const base = safeLabel(label);
    const cleanAlias = typeof alias === 'string' ? alias.trim() : '';
    if (!cleanAlias || base === '—') return base;
    return `${base} · ${cleanAlias}`;
  }

  function historyKey(entry) {
    const accounts = snapshot?.accounts || [];
    const account = accounts.find(a => a.account_id === entry.account_id && a.provider_id === entry.provider_id);
    const key = account?.credentials?.find(c => c.key_ref === entry.key_ref);
    if (account) {
      const provider = snapshot.providers?.find(p => p.provider_id === account.provider_id);
      return [provider?.display_name, account.alias, key?.alias || key?.label || '已移除'].filter(Boolean).join(' · ');
    }
    if (entry.account_id) return '原账号已移除';
    if (entry.provider_id === '' && !entry.key_ref) return '未分配';
    return '';
  }

  function formatLocalTime(tsSeconds, fallback = '—') {
    if (!isFiniteNum(tsSeconds) || tsSeconds <= 0) return fallback;
    const date = new Date(tsSeconds * 1000);
    if (Number.isNaN(date.getTime())) return fallback;
    const pad = (n) => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  }

  function formatClockTime(tsSeconds, fallback = '—') {
    if (!isFiniteNum(tsSeconds) || tsSeconds <= 0) return fallback;
    const date = new Date(tsSeconds * 1000);
    if (Number.isNaN(date.getTime())) return fallback;
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  }

  function formatCompactTime(tsSeconds, nowMs = Date.now(), fallback = '—') {
    if (!isFiniteNum(tsSeconds) || tsSeconds <= 0) return fallback;
    const date = new Date(tsSeconds * 1000);
    if (Number.isNaN(date.getTime())) return fallback;
    const pad = (n) => String(n).padStart(2, '0');
    const y = date.getFullYear();
    const m = pad(date.getMonth() + 1);
    const d = pad(date.getDate());
    const hh = pad(date.getHours());
    const mm = pad(date.getMinutes());
    return y !== new Date(nowMs).getFullYear() ? `${y}-${m}-${d} ${hh}:${mm}` : `${m}-${d} ${hh}:${mm}`;
  }

  function formatBucketLabel(tsSeconds, isWeek) {
    if (!isFiniteNum(tsSeconds) || tsSeconds <= 0) return '—';
    const date = new Date(tsSeconds * 1000);
    if (Number.isNaN(date.getTime())) return '—';
    const pad = (n) => String(n).padStart(2, '0');
    return isWeek ? `${pad(date.getMonth() + 1)}-${pad(date.getDate())}` : `${pad(date.getHours())}时`;
  }

  function formatRelativeTime(tsSeconds, nowMs, fallback = '—') {
    if (!isFiniteNum(tsSeconds) || tsSeconds <= 0) return fallback;
    const diffSec = Math.floor((nowMs - tsSeconds * 1000) / 1000);
    if (!Number.isFinite(diffSec)) return fallback;
    if (diffSec < 5) return '刚刚';
    if (diffSec < 60) return `${diffSec} 秒前`;
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`;
    return `${Math.floor(diffSec / 86400)} 天前`;
  }

  function formatDuration(seconds) {
    if (!isFiniteNum(seconds) || seconds < 0) return '—';
    const total = Math.round(seconds);
    const days = Math.floor(total / 86400);
    const hours = Math.floor((total % 86400) / 3600);
    const mins = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (days > 0) return `${days}天${String(hours).padStart(2, '0')}时`;
    if (hours > 0) return `${hours}时${String(mins).padStart(2, '0')}分`;
    if (mins > 0) return `${mins}分${String(secs).padStart(2, '0')}秒`;
    return `${secs}秒`;
  }

  function formatUsd(value) {
    if (!isFiniteNum(value) || value < 0) return '—';
    if (value >= 1) return `$${value.toFixed(2)}`;
    if (value >= 0.01) return `$${value.toFixed(3)}`;
    return `$${value.toFixed(4)}`;
  }

  function formatUnit(value, unit) {
    return isFiniteNum(value) ? `${value} ${unit}` : '—';
  }

  /* 三态主题管理：跟随宿主（默认）/ 浅色 / 深色 */
  function updateMetaColorScheme(content) {
    if (!document.querySelector) return;
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta && typeof meta.setAttribute === 'function') meta.setAttribute('content', content);
  }

  function applyThemeState() {
    if (!document.documentElement) return;
    document.documentElement.setAttribute('data-theme-mode', themeMode);
    if (themeMode === 'auto') {
      if (typeof hostIsDark === 'boolean') {
        const resolved = hostIsDark ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', resolved);
        updateMetaColorScheme(resolved);
      } else {
        updateMetaColorScheme('light dark');
      }
    } else {
      document.documentElement.setAttribute('data-theme', themeMode);
      updateMetaColorScheme(themeMode);
    }
    if (dom.themeLabel) text(dom.themeLabel, THEME_LABELS[themeMode] || '跟随宿主');
    if (dom.themeToggle) {
      const hostDesc = typeof hostIsDark === 'boolean' ? (hostIsDark ? '深色' : '浅色') : '自动';
      const title = themeMode === 'auto'
        ? `当前跟随宿主（${hostDesc}），点击切换浅色`
        : themeMode === 'light'
          ? '当前浅色，点击切换深色'
          : '当前深色，点击跟随宿主';
      dom.themeToggle.setAttribute('title', title);
      dom.themeToggle.setAttribute('aria-label', title);
    }
  }

  function setThemeMode(nextMode) {
    themeMode = THEME_MODES.includes(nextMode) ? nextMode : 'auto';
    applyThemeState();
  }

  function applyContextTheme(context) {
    if (context && typeof context.isDark === 'boolean') {
      hostIsDark = context.isDark;
      if (themeMode === 'auto') applyThemeState();
    }
  }

  /* 轻提示与异常横幅 */
  function hideToast() {
    window.clearTimeout(toastTimer);
    toastTimer = null;
    if (dom.toast) dom.toast.hidden = true;
  }

  function showToast(message, kind = '') {
    if (disposed) return;
    if (isAnyDialogOpen()) {
      const feedback = ['key-add', 'routing', 'input', 'account', 'group'].map((name) => $(name + '-feedback'))
        .find((node) => node?.closest?.('dialog')?.open);
      if (feedback) {
        text(feedback, message);
        feedback.hidden = false;
        feedback.className = kind === 'success' ? 'cloud-feedback success' : 'cloud-feedback';
      }
      return;
    }
    if (!dom.toast || !dom.toastText) return;
    window.clearTimeout(toastTimer);
    text(dom.toastText, message);
    dom.toast.className = kind ? `toast toast--${kind}` : 'toast';
    dom.toast.hidden = false;
    toastTimer = window.setTimeout(() => {
      if (dom.toastClose && document.activeElement === dom.toastClose) return;
      hideToast();
    }, TOAST_MS);
  }

  function setNotice(message, kind = '', showRetry = false) {
    text(dom.notice, message);
    if (dom.noticeBar) {
      const isError = kind === 'error';
      dom.noticeBar.className = isError ? 'alert-banner alert-banner--error' : 'alert-banner';
      dom.noticeBar.hidden = !isError;
    }
    if (dom.retry) dom.retry.hidden = !showRetry;
  }

  /* 四页签切换与键盘漫游焦点 */
  function tabElements(name) {
    if (name === 'monitor') return {tab: dom.tabMonitor, panel: dom.panelMonitor};
    if (name === 'sessions') return {tab: dom.tabSessions, panel: dom.panelSessions};
    if (name === 'groups') return {tab: dom.tabGroups, panel: dom.panelGroups};
    if (name === 'settings') return {tab: dom.tabSettings, panel: dom.panelSettings};
    return {tab: dom.tabKeys, panel: dom.panelKeys};
  }

  function switchTab(nextTab, focusTab = false) {
    const resolved = TAB_ORDER.includes(nextTab) ? nextTab : 'monitor';
    activeTab = resolved;
    hideTooltip();
    TAB_ORDER.forEach((name) => {
      const {tab, panel} = tabElements(name);
      const selected = name === resolved;
      if (tab) {
        tab.setAttribute('aria-selected', selected ? 'true' : 'false');
        tab.setAttribute('tabindex', selected ? '0' : '-1');
        if (focusTab && selected && typeof tab.focus === 'function') tab.focus();
      }
      if (panel) panel.hidden = !selected;
    });
    if (dom.viewSwitchWrap) {
      const isSessions = resolved === 'sessions';
      dom.viewSwitchWrap.hidden = !isSessions;
      if (isSessions && dom.sessionsRegion && isFiniteNum(dom.sessionsRegion.clientWidth) && dom.sessionsRegion.clientWidth > 0) {
        syncCompactSwitcher(dom.sessionsRegion.clientWidth);
      }
    }
    if (resolved === 'groups' && snapshot) renderGroupRules();
    if (resolved === 'keys') providerController?.simulate();
  }

  function setViewMode(nextMode) {
    viewMode = nextMode === 'cards' ? 'cards' : 'table';
    if (dom.sessionsRegion) dom.sessionsRegion.setAttribute('data-view', viewMode);
    if (dom.viewTableBtn) {
      const active = viewMode === 'table';
      dom.viewTableBtn.className = active ? 'seg-btn is-active' : 'seg-btn';
      dom.viewTableBtn.setAttribute('aria-pressed', active ? 'true' : 'false');
    }
    if (dom.viewCardBtn) {
      const active = viewMode === 'cards';
      dom.viewCardBtn.className = active ? 'seg-btn is-active' : 'seg-btn';
      dom.viewCardBtn.setAttribute('aria-pressed', active ? 'true' : 'false');
    }
  }

  function syncCompactSwitcher(width) {
    if (!dom.viewSwitchWrap || activeTab !== 'sessions') return;
    if (isFiniteNum(width) && width > 0) dom.viewSwitchWrap.hidden = width < COMPACT_CARD_WIDTH;
  }

  function syncStatusPills(filterValue) {
    if (!dom.statusPills || !dom.statusPills.querySelectorAll) return;
    const pills = dom.statusPills.querySelectorAll('.seg-btn, .filter-pill');
    for (let i = 0; i < pills.length; i += 1) {
      const btn = pills[i];
      const val = btn.getAttribute('data-filter');
      const active = val === filterValue || ((filterValue === 'starting' || filterValue === 'unknown') && val === 'pending');
      const base = btn.classList && btn.classList.contains('filter-pill') ? 'filter-pill' : 'seg-btn';
      btn.className = active ? `${base} is-active` : base;
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    }
  }

  function setStatusFilter(value) {
    if (dom.filter) dom.filter.value = value;
    syncStatusPills(value);
    pageIndex = 0;
    renderSessions();
  }

  function copySandboxId(sandboxId) {
    if (!sandboxId) return;
    const nav = window.navigator;
    if (nav && nav.clipboard && typeof nav.clipboard.writeText === 'function') {
      nav.clipboard.writeText(sandboxId).then(
        () => showToast('已复制沙箱 ID', 'success'),
        () => fallbackCopyText(sandboxId),
      );
      return;
    }
    fallbackCopyText(sandboxId);
  }

  function fallbackCopyText(value) {
    try {
      if (!document.body || typeof document.execCommand !== 'function') {
        showToast('不支持剪贴板复制');
        return;
      }
      const area = document.createElement('textarea');
      area.value = value;
      area.setAttribute('readonly', '');
      area.className = 'sr-only';
      document.body.appendChild(area);
      area.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(area);
      showToast(ok ? '已复制沙箱 ID' : '复制失败', ok ? 'success' : '');
    } catch {
      showToast('复制失败');
    }
  }

  function restoreFocus() {
    if (lastFocusedElement && lastFocusedElement.isConnected && !lastFocusedElement.disabled) {
      lastFocusedElement.focus();
    } else if (dom.refresh && !dom.refresh.disabled) {
      dom.refresh.focus();
    }
    lastFocusedElement = null;
  }

  function safeFailure(error) {
    if (window.E2BPanelBridge && error instanceof window.E2BPanelBridge.PanelClientError) {
      if (error.code && hasOwn(BLOCKED_LABELS, error.code)) return BLOCKED_LABELS[error.code];
      return error.message;
    }
    return '请求未完成，请检查登录状态后重试。';
  }

  function setLoadingState(loading) {
    isLoading = Boolean(loading);
    if (dom.sessionsRegion) dom.sessionsRegion.setAttribute('aria-busy', isLoading ? 'true' : 'false');
    if (dom.refreshIcon) dom.refreshIcon.setAttribute('class', isLoading ? 'refresh-icon is-spinning' : 'refresh-icon');
    text(dom.refreshLabel || dom.refresh, isLoading ? '同步中…' : '刷新');
    updatePollLabel();
  }

  function stopPolling() {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }

  function updatePollLabel() {
    let label = '已连接 · 自动同步';
    let pillClass = 'sync-inline sync-pill--active';
    if (bridgeUnavailable) {
      label = '未连接';
      pillClass = 'sync-inline sync-pill--error';
    } else if (!client) {
      label = '连接中';
      pillClass = 'sync-inline';
    } else if (isLoading) {
      label = '同步中…';
      pillClass = 'sync-inline sync-pill--active';
    } else if (document.hidden) {
      label = '后台静默';
      pillClass = 'sync-inline sync-pill--paused';
    } else if (actionBusy) {
      label = '执行中';
      pillClass = 'sync-inline sync-pill--paused';
    } else if (isAnyDialogOpen()) {
      label = '等待确认';
      pillClass = 'sync-inline sync-pill--paused';
    } else if (dom.auto && !dom.auto.checked) {
      label = '已暂停同步';
      pillClass = 'sync-inline sync-pill--paused';
    } else if (failures >= FAILURE_LIMIT) {
      label = '同步中断';
      pillClass = 'sync-inline sync-pill--error';
    }
    text(dom.poll, label);
    if (dom.pollPill) dom.pollPill.className = pillClass;
  }

  function schedulePoll() {
    stopPolling();
    updatePollLabel();
    if (!client || disposed || document.hidden || (dom.auto && !dom.auto.checked)
        || actionBusy || isAnyDialogOpen() || failures >= FAILURE_LIMIT) {
      return;
    }
    pollTimer = window.setTimeout(() => { void refresh(false); }, POLL_MS);
  }

  function cancelRead() {
    readSequence += 1;
    if (readController) readController.abort();
    readController = null;
    setLoadingState(false);
  }

  function invalidateActions() {
    if (snapshot && Array.isArray(snapshot.sessions)) {
      snapshot.sessions.forEach((session) => {
        if (!session || typeof session !== 'object') return;
        session.can_pause = false;
        session.can_kill = false;
      });
      renderSessions();
    }
  }

  function validateSnapshot(value) {
    if (!value || typeof value !== 'object' || value.source !== 'local_tracking_only'
        || !value.counts || typeof value.counts !== 'object'
        || !value.capacity || typeof value.capacity !== 'object'
        || !Array.isArray(value.sessions) || !Array.isArray(value.keys)) {
      throw new Error('invalid snapshot');
    }
    return value;
  }

  async function refresh(manual, announce = false, afterWrite = false) {
    if (!client || disposed || document.hidden || actionBusy || (isAnyDialogOpen() && !afterWrite)) return false;
    if (manual) failures = 0;
    stopPolling();
    cancelRead();
    const sequence = readSequence;
    const controller = new AbortController();
    readController = controller;
    setLoadingState(true);
    try {
      const result = validateSnapshot(await client.getSnapshot(controller.signal));
      if (disposed || sequence !== readSequence || controller.signal.aborted) return false;
      snapshot = result;
      snapshotReceivedAt = Date.now();
      const pluginInfo = result.plugin && typeof result.plugin === 'object' ? result.plugin : null;
      baseUptimeSeconds = pluginInfo && isFiniteNum(pluginInfo.uptime_seconds) && pluginInfo.uptime_seconds >= 0
        ? pluginInfo.uptime_seconds : null;
      failures = 0;
      renderSnapshot();
      setNotice('', '', false);
      if (announce) showToast('状态已更新', 'success');
      return true;
    } catch (error) {
      if (disposed || sequence !== readSequence || (error && error.name === 'AbortError')) return false;
      failures += 1;
      invalidateActions();
      const suffix = failures >= FAILURE_LIMIT ? '（自动同步已暂停）' : '';
      setNotice(`${safeFailure(error)}${suffix}`, 'error', true);
      return false;
    } finally {
      if (sequence === readSequence) {
        readController = null;
        setLoadingState(false);
        schedulePoll();
      }
    }
  }

  /* ==================== SVG 图表构建器（零外链、严格 CSP） ==================== */
  function renderDonut(container, segments, centerText, isEmpty = false) {
    if (!container) return;
    const svg = svgNode('svg', {class: 'ring-svg', viewBox: '0 0 40 40', 'aria-hidden': 'true'});
    svg.appendChild(svgNode('circle', {
      cx: 20, cy: 20, r: RING_R, fill: 'none', stroke: 'var(--track)', 'stroke-width': 4.4,
      ...(isEmpty ? {'stroke-dasharray': '3 3'} : {}),
    }));
    if (!isEmpty) {
      let offset = 0;
      segments.forEach((seg) => {
        if (!isFiniteNum(seg.ratio) || seg.ratio <= 0) return;
        const len = Math.min(1, seg.ratio) * RING_C;
        svg.appendChild(svgNode('circle', {
          cx: 20, cy: 20, r: RING_R, fill: 'none', stroke: seg.color, 'stroke-width': 4.4,
          'stroke-linecap': segments.length === 1 ? 'round' : 'butt',
          'stroke-dasharray': `${len.toFixed(2)} ${(RING_C - len).toFixed(2)}`,
          'stroke-dashoffset': (-offset).toFixed(2),
          transform: 'rotate(-90 20 20)',
        }));
        offset += len;
      });
    }
    const label = element('span', isEmpty ? 'ring-value ring-value--muted mono' : 'ring-value mono', centerText);
    container.replaceChildren(svg, label);
  }

  function makeLegendItem(dotClass, labelText) {
    const item = element('span', 'legend-item');
    item.appendChild(element('span', `legend-dot ${dotClass}`));
    item.appendChild(element('span', '', labelText));
    return item;
  }

  const getInsights = () => (
    window.E2BPanelInsights && typeof window.E2BPanelInsights === 'object' ? window.E2BPanelInsights : null
  );

  function groupEffectContext() {
    const cap = snapshot && snapshot.capacity && typeof snapshot.capacity === 'object' ? snapshot.capacity : {};
    const setup = snapshot && snapshot.setup && typeof snapshot.setup === 'object' ? snapshot.setup : null;
    const limits = snapshot && snapshot.limits && typeof snapshot.limits === 'object' ? snapshot.limits : {};
    const whitelistEnabled = setup && typeof setup.whitelist_enabled === 'boolean'
      ? setup.whitelist_enabled
      : (typeof limits.whitelist_enabled === 'boolean' ? limits.whitelist_enabled : true);
    const whitelistSize = setup && isFiniteNum(setup.whitelist_size) ? setup.whitelist_size : null;
    return {
      globalScope: cap.sandbox_scope === 'group_member' ? 'group_member' : 'session',
      whitelistEnabled,
      whitelistSize,
    };
  }

  function renderHealth(limitMismatch = false) {
    const insights = getInsights();
    const card = $('health-card');
    const list = $('health-list');
    const countEl = $('health-count');
    if (!insights || typeof insights.computeHealthIssues !== 'function' || !snapshot) {
      if (card) card.hidden = true;
      return;
    }
    if (!card || !list) return;
    const issues = insights.computeHealthIssues(snapshot, {limitMismatch});
    if (!Array.isArray(issues) || issues.length === 0) {
      card.hidden = true;
      list.replaceChildren();
      if (countEl) {
        countEl.className = 'chip chip--neutral mono';
        text(countEl, '0 项');
      }
      return;
    }
    card.hidden = false;
    const errorCount = issues.filter((item) => item && item.level === 'error').length;
    if (countEl) {
      countEl.className = errorCount > 0 ? 'chip chip--danger mono' : 'chip chip--neutral mono';
      text(countEl, `${issues.length} 项`);
    }
    const nodes = issues.map((issue) => {
      const level = issue && (issue.level === 'error' || issue.level === 'warn') ? issue.level : 'info';
      const item = element('li', `health-item health-item--${level}`);
      const dot = element('span', 'health-dot');
      dot.setAttribute('aria-hidden', 'true');
      item.appendChild(dot);

      const body = element('div', 'health-body');
      body.appendChild(element('strong', 'health-title', issue && issue.title ? issue.title : ''));
      if (issue && issue.detail) {
        body.appendChild(element('p', 'health-detail', issue.detail));
      }
      item.appendChild(body);

      const hasTab = Boolean(issue && issue.tab && TAB_ORDER.includes(issue.tab));
      const hasField = Boolean(issue && issue.field);
      if (hasTab || hasField) {
        const actions = element('div', 'health-actions');
        if (hasField) {
          actions.appendChild(element('span', 'health-field', `插件配置：${issue.field}`));
        }
        if (hasTab) {
          const btn = element('button', 'btn btn--text btn--sm', '前往查看 →');
          btn.type = 'button';
          btn.addEventListener('click', () => switchTab(issue.tab));
          actions.appendChild(btn);
        }
        item.appendChild(actions);
      }
      return item;
    });
    list.replaceChildren(...nodes);
  }

  /* ==================== 渲染运行监控（Tab 1） ==================== */
  function renderMonitor() {
    if (!snapshot) return;
    if (window.E2BPageOverview?.render({snapshot, trendMetric, renderTrendChart, renderLatencyChart,
      renderSplitBar, renderKeyLoadGrid, formatDuration, formatUsd, formatLocalTime, formatKeyDisplay, historyKey})) return;
    const usage = snapshot.usage && typeof snapshot.usage === 'object' ? snapshot.usage : null;
    const counts = snapshot.counts;
    const cap = snapshot.capacity;
    const limits = snapshot.limits && typeof snapshot.limits === 'object' ? snapshot.limits : {};
    const windowSelect = $('usage-window');
    const isWeek = Boolean(windowSelect && windowSelect.value === 'week');
    const winLabel = isWeek ? '近 7 天' : '近 24 小时';
    const shortWin = isWeek ? '7 天' : '24h';
    const metrics = usage && typeof usage[isWeek ? 'week' : 'day'] === 'object' ? usage[isWeek ? 'week' : 'day'] : null;

    // 1. 顶部实时摘要条
    const running = isFiniteNum(counts.running) ? counts.running : null;
    const paused = isFiniteNum(counts.paused) ? counts.paused : null;
    const stripInst = $('strip-instances');
    if (stripInst) {
      stripInst.className = (running && running > 0) ? 'chip chip--running mono' : 'chip chip--neutral mono';
      text(stripInst, `运行 ${displayNumber(running)} · 休眠 ${displayNumber(paused)}`);
    }
    const scopeText = cap.sandbox_scope === 'group_member' ? '成员独立' : '群聊共享';
    const wlText = limits.whitelist_enabled === false ? '开放使用' : '白名单开启';
    text($('strip-policy'), `${scopeText} · ${wlText}`);

    const hourlyUsd = usage && isFiniteNum(usage.hourly_usd) ? usage.hourly_usd : 0;
    const budgetUsd = usage && isFiniteNum(usage.monthly_budget_usd)
      ? usage.monthly_budget_usd
      : (isFiniteNum(limits.monthly_budget_usd) ? limits.monthly_budget_usd : 0);
    const monthSec = usage && isFiniteNum(usage.month_runtime_seconds) ? usage.month_runtime_seconds : 0;
    const todaySec = usage && isFiniteNum(usage.today_runtime_seconds) ? usage.today_runtime_seconds : 0;
    const totalSec = usage && isFiniteNum(usage.runtime_seconds) ? usage.runtime_seconds : 0;
    const monthUsd = usage && isFiniteNum(usage.estimated_month_usd) ? usage.estimated_month_usd : null;
    const todayUsd = usage && isFiniteNum(usage.estimated_today_usd) ? usage.estimated_today_usd : null;
    const totalUsd = usage && isFiniteNum(usage.estimated_total_usd) ? usage.estimated_total_usd : null;
    const presetId = usage && typeof usage.billing_preset === 'string' ? usage.billing_preset : 'off';

    const stripBilling = $('strip-billing');
    const stripNote = $('strip-runtime-note');
    if (stripBilling && stripNote) {
      if (hourlyUsd > 0 && budgetUsd > 0 && monthUsd !== null) {
        const pct = Math.min(100, (monthUsd / budgetUsd) * 100);
        stripBilling.hidden = false;
        stripBilling.className = pct >= 90 ? 'chip chip--danger mono' : pct >= 75 ? 'chip chip--paused mono' : 'chip chip--running mono';
        text(stripBilling, `月预算 ${formatUsd(monthUsd)} / $${budgetUsd.toFixed(2)}`);
        text(stripNote, `本月运行 ${formatDuration(monthSec)}`);
      } else if (hourlyUsd > 0 && monthUsd !== null) {
        stripBilling.hidden = false;
        stripBilling.className = 'chip chip--primary mono';
        text(stripBilling, hasOwn(BILLING_PRESET_LABELS, presetId) ? BILLING_PRESET_LABELS[presetId] : `$${hourlyUsd.toFixed(3)}/时`);
        text(stripNote, `本月约 ${formatUsd(monthUsd)}`);
      } else {
        stripBilling.hidden = true;
        text(stripNote, monthSec > 0 ? `本月计费 ${formatDuration(monthSec)}` : '');
      }
    }

    // 健康徽章
    const validKeys = snapshot.keys.filter((k) => k && typeof k === 'object');
    const coolingKeys = validKeys.filter((k) => isFiniteNum(k.cooldown_seconds) && k.cooldown_seconds > 0).length;
    const limitMismatch = isFiniteNum(cap.runtime_limit) && isFiniteNum(cap.limit) && cap.runtime_limit !== cap.limit;
    const healthChip = $('monitor-health-chip');
    const healthText = $('monitor-health-text');
    if (healthChip && healthText) {
      const insights = getInsights();
      const issues = insights && typeof insights.computeHealthIssues === 'function'
        ? insights.computeHealthIssues(snapshot, {limitMismatch})
        : [];
      const errorCount = Array.isArray(issues) ? issues.filter((item) => item && item.level === 'error').length : 0;
      if (errorCount > 0) {
        healthChip.className = 'chip chip--danger';
        text(healthText, `${errorCount} 项需处理`);
      } else if (coolingKeys > 0) {
        healthChip.className = 'chip chip--paused';
        text(healthText, `${coolingKeys} Key 冷却中`);
      } else if (isFiniteNum(cap.waiting) && cap.waiting > 0) {
        healthChip.className = 'chip chip--paused';
        text(healthText, `排队 ${cap.waiting}`);
      } else {
        healthChip.className = 'chip chip--running';
        text(healthText, '正常');
      }
    }

    // 2. KPI 1：执行次数与成功率
    text($('kpi-exec-title'), `${shortWin} 执行`);
    const execCount = metrics && isFiniteNum(metrics.count) ? metrics.count : 0;
    const okCount = metrics && isFiniteNum(metrics.success) ? metrics.success : 0;
    const toCount = metrics && isFiniteNum(metrics.timeout) ? metrics.timeout : 0;
    const flCount = metrics && isFiniteNum(metrics.failure) ? metrics.failure : 0;
    if (execCount > 0) {
      const okPct = isFiniteNum(metrics.success_rate) ? `${(metrics.success_rate * 100).toFixed(1)}%` : `${((okCount / execCount) * 100).toFixed(1)}%`;
      text($('kpi-exec-rate'), `成功 ${okPct}`);
      text($('kpi-exec-split'), `${okCount} / ${toCount} / ${flCount}`);
      renderDonut($('ring-exec'), [
        {ratio: okCount / execCount, color: 'var(--running)'},
        {ratio: toCount / execCount, color: 'var(--paused)'},
        {ratio: flCount / execCount, color: 'var(--danger)'},
      ], String(execCount));
    } else {
      text($('kpi-exec-rate'), '—');
      text($('kpi-exec-split'), '0 / 0 / 0');
      renderDonut($('ring-exec'), [], '0', true);
    }

    // 3. KPI 2：代码运行 vs 沙箱空载比率
    const execSec = metrics && isFiniteNum(metrics.exec_seconds) ? metrics.exec_seconds : 0;
    const idleSec = metrics && isFiniteNum(metrics.idle_seconds) ? metrics.idle_seconds : 0;
    const billedSec = metrics && isFiniteNum(metrics.billed_seconds) ? metrics.billed_seconds : (execSec + idleSec);
    const activeRatio = billedSec > 0 ? Math.max(0, Math.min(1, execSec / billedSec)) : null;
    const utilTag = $('kpi-util-tag');
    if (activeRatio !== null) {
      const highIdle = activeRatio < 0.5;
      if (utilTag) {
        utilTag.className = highIdle ? 'chip chip--paused' : 'chip chip--running';
        text(utilTag, highIdle ? '空载偏高' : '较高效');
      }
      text($('kpi-util-split'), `${formatDuration(execSec)} / ${formatDuration(idleSec)}`);
      renderDonut($('ring-util'), [
        {ratio: activeRatio, color: 'var(--primary)'},
        {ratio: Math.max(0, 1 - activeRatio), color: 'var(--paused)'},
      ], `${Math.round(activeRatio * 100)}%`);
    } else {
      if (utilTag) {
        utilTag.className = 'chip chip--neutral';
        text(utilTag, '暂无');
      }
      text($('kpi-util-split'), '—');
      renderDonut($('ring-util'), [], '—', true);
    }

    // 4. KPI 3：平均耗时与 P50/P95/峰值
    const avgSec = metrics && isFiniteNum(metrics.average_seconds) ? metrics.average_seconds : null;
    const p50Sec = metrics && isFiniteNum(metrics.p50_seconds) ? metrics.p50_seconds : null;
    const p95Sec = metrics && isFiniteNum(metrics.p95_seconds) ? metrics.p95_seconds : null;
    const maxSec = metrics && isFiniteNum(metrics.max_seconds) ? metrics.max_seconds : null;
    text($('kpi-lat-avg'), avgSec !== null ? `${avgSec.toFixed(1)} s` : '—');
    text($('kpi-lat-p95'), p95Sec !== null ? `P95 ${p95Sec.toFixed(1)} s` : 'P95 —');
    text($('kpi-lat-p50'), p50Sec !== null ? `中位 ${p50Sec.toFixed(1)} s` : '中位 —');
    text($('kpi-lat-max'), maxSec !== null ? `峰值 ${maxSec.toFixed(1)} s` : '峰值 —');
    const latTrack = $('kpi-lat-track');
    if (latTrack) {
      if (maxSec && maxSec > 0 && p50Sec !== null && p95Sec !== null) {
        const p95Bar = element('div', 'range-p95');
        const p50Bar = element('div', 'range-p50');
        p95Bar.style.width = `${Math.min(100, Math.round((p95Sec / maxSec) * 100))}%`;
        p50Bar.style.width = `${Math.min(100, Math.round((p50Sec / maxSec) * 100))}%`;
        latTrack.replaceChildren(p95Bar, p50Bar);
      } else {
        latTrack.replaceChildren();
      }
    }

    // 5. KPI 4：计费 / 预算 / 运行时长 4 场景自适应
    renderCostAdaptiveCard(hourlyUsd, budgetUsd, todaySec, monthSec, totalSec, todayUsd, monthUsd, totalUsd);

    // 6. 图表 1：运行与空载 / 执行次数 分时段堆叠趋势
    renderTrendChart(metrics, isWeek, shortWin, hourlyUsd);

    // 7. 图表 2：近期耗时（近 20 次）
    renderLatencyChart(usage && Array.isArray(usage.recent) ? usage.recent : []);

    // 8. 计费时间构成条
    renderSplitBar(shortWin, execSec, idleSec, billedSec, activeRatio, hourlyUsd, cap.idle_pause_seconds);

    // 9. API Key 负载分布
    renderKeyLoadGrid(metrics && Array.isArray(metrics.keys) ? metrics.keys : [], validKeys);

    // 10. 底部执行历史摘要（兼容旧 usage-preview 锚点与新 history 摘要标签）
    text($('history-win-tag'), winLabel);
    text($('history-count-tag'), `${execCount} 条`);
    const latestRun = usage && Array.isArray(usage.recent) && usage.recent.length
      ? usage.recent[usage.recent.length - 1]
      : null;
    if (latestRun && isFiniteNum(latestRun.seconds)) {
      const latestLabel = hasOwn(EXECUTION_LABELS, latestRun.result) ? EXECUTION_LABELS[latestRun.result] : '未知';
      text($('history-preview'), `最新 ${latestRun.seconds.toFixed(1)} s · ${latestLabel}`);
    } else {
      text($('history-preview'), execCount > 0 ? '' : '暂无记录');
    }
  }

  function renderCostAdaptiveCard(hourlyUsd, budgetUsd, todaySec, monthSec, totalSec, todayUsd, monthUsd, totalUsd) {
    const card = $('kpi-cost-card');
    if (!card) return;
    if (hourlyUsd > 0 && budgetUsd > 0 && monthUsd !== null) {
      const ratio = Math.max(0, Math.min(1, monthUsd / budgetUsd));
      const color = ratio >= 0.9 ? 'var(--danger)' : ratio >= 0.75 ? 'var(--paused)' : 'var(--running)';
      const head = element('div', 'kpi-head');
      head.appendChild(element('span', 'kpi-label', '本月预算'));
      head.appendChild(element('span', 'kpi-meta mono', `上限 $${budgetUsd.toFixed(2)}`));
      const ring = element('div', 'ring-wrap');
      renderDonut(ring, [{ratio, color}], `${(ratio * 100).toFixed(1)}%`, monthSec <= 0);
      const foot = element('div', 'kpi-foot');
      foot.appendChild(element('span', '', `已估 ${formatUsd(monthUsd)}`));
      foot.appendChild(element('strong', 'mono', formatDuration(monthSec)));
      card.replaceChildren(head, ring, foot);
      return;
    }

    if (hourlyUsd > 0 && monthUsd !== null) {
      const share = monthUsd > 0 && todayUsd !== null ? Math.min(100, Math.max(todayUsd > 0 ? 6 : 0, Math.round((todayUsd / monthUsd) * 100))) : 0;
      const head = element('div', 'kpi-head');
      head.appendChild(element('span', 'kpi-label', '本月预估'));
      head.appendChild(element('span', 'kpi-meta', '未设预算'));
      const body = element('div', 'kpi-metric-body');
      body.appendChild(element('strong', 'kpi-big mono', formatUsd(monthUsd)));
      const track = element('div', 'mini-bar-track');
      const fill = element('div', 'mini-bar-fill');
      fill.style.width = `${share}%`;
      track.appendChild(fill);
      body.appendChild(track);
      body.appendChild(element('span', 'kpi-subline mono', `今日 ${formatUsd(todayUsd || 0)} · ${formatDuration(monthSec)}`));
      const foot = element('div', 'kpi-foot');
      foot.appendChild(element('span', '', '历史累计'));
      foot.appendChild(element('strong', 'mono', formatUsd(totalUsd || 0)));
      card.replaceChildren(head, body, foot);
      return;
    }

    const share = monthSec > 0 ? Math.min(100, Math.max(todaySec > 0 ? 6 : 0, Math.round((todaySec / monthSec) * 100))) : 0;
    const head = element('div', 'kpi-head');
    head.appendChild(element('span', 'kpi-label', '本月计费时长'));
    head.appendChild(element('span', 'kpi-meta', '按秒累计'));
    const body = element('div', 'kpi-metric-body');
    body.appendChild(element('strong', 'kpi-big mono', formatDuration(monthSec)));
    const track = element('div', 'mini-bar-track');
    const fill = element('div', 'mini-bar-fill mini-bar-fill--ok');
    fill.style.width = `${share}%`;
    track.appendChild(fill);
    body.appendChild(track);
    body.appendChild(element('span', 'kpi-subline mono', todaySec > 0 ? `今日 ${formatDuration(todaySec)}` : '今日 0秒'));
    const foot = element('div', 'kpi-foot');
    foot.appendChild(element('span', '', '历史累计'));
    foot.appendChild(element('strong', 'mono', formatDuration(totalSec)));
    card.replaceChildren(head, body, foot);
  }

  function renderTrendChart(metrics, isWeek, shortWin, hourlyUsd) {
    const stage = $('chart-trend');
    const legend = $('trend-legend');
    const meta = $('trend-meta');
    const rangeNote = $('trend-range-note');
    if (!stage) return;

    text($('trend-title'), trendMetric === 'time' ? `${shortWin} 运行与空载` : `${shortWin} 执行次数`);
    const rows = metrics && Array.isArray(metrics.trend) ? metrics.trend : [];
    const hasActivity = rows.some((row) => (
      number(row.success) + number(row.timeout) + number(row.failure)
      + number(row.exec_seconds) + number(row.idle_seconds) > 0
    ));
    if (!rows.length || !hasActivity) {
      text(meta, '暂无数据');
      text(rangeNote, '');
      if (legend) legend.replaceChildren();
      stage.replaceChildren(element('div', 'chart-empty', '暂无趋势样本'));
      return;
    }

    const firstLabel = formatBucketLabel(rows[0].ts, isWeek);
    const lastLabel = formatBucketLabel(rows[rows.length - 1].ts, isWeek);
    text(rangeNote, `${firstLabel} → ${lastLabel}`);

    const tw = 480;
    const th = 78;
    const baseY = 72;
    const maxH = 62;
    const svg = svgNode('svg', {class: 'chart-svg', viewBox: `0 0 ${tw} ${th}`, role: 'img', 'aria-label': '趋势柱状图'});
    svg.appendChild(svgNode('line', {x1: 0, y1: baseY, x2: tw, y2: baseY, stroke: 'var(--border-strong)', 'stroke-width': 1}));
    const slotW = tw / rows.length;
    const bw = Math.min(34, Math.max(7, slotW * 0.56));

    if (trendMetric === 'time') {
      const totals = rows.map((r) => number(r.exec_seconds) + number(r.idle_seconds));
      const maxS = Math.max(...totals, 1);
      text(meta, `峰值 ${formatDuration(maxS)}`);
      if (legend) {
        legend.replaceChildren(
          makeLegendItem('legend-dot--primary', '代码运行'),
          makeLegendItem('legend-dot--paused', '沙箱空载'),
        );
      }
      rows.forEach((row, idx) => {
        const runS = number(row.exec_seconds);
        const idlS = number(row.idle_seconds);
        const sumS = runS + idlS;
        const x = idx * slotW + (slotW - bw) / 2;
        if (sumS <= 0) {
          svg.appendChild(svgNode('rect', {x: x.toFixed(1), y: baseY - 2, width: bw.toFixed(1), height: 2, rx: 1, fill: 'var(--track)'}));
          return;
        }
        const totalH = Math.max(6, Math.round((sumS / maxS) * maxH));
        const runH = runS > 0 ? Math.max(2, Math.round((runS / sumS) * totalH)) : 0;
        const idlH = Math.max(0, totalH - runH);
        const g = svgNode('g', {class: 'bar-hover'});
        if (runH > 0) {
          g.appendChild(svgNode('rect', {
            x: x.toFixed(1), y: (baseY - runH).toFixed(1), width: bw.toFixed(1),
            height: runH, rx: idlH > 0 ? 0 : 3, fill: 'var(--primary)',
          }));
        }
        if (idlH > 0) {
          g.appendChild(svgNode('rect', {
            x: x.toFixed(1), y: (baseY - totalH).toFixed(1), width: bw.toFixed(1),
            height: idlH, rx: 3, fill: 'var(--paused)',
          }));
        }
        const pct = Math.round((runS / sumS) * 100);
        const costNote = hourlyUsd > 0 ? ` · ${formatUsd((sumS * hourlyUsd) / 3600)}` : '';
        attachTooltip(g, `${formatBucketLabel(row.ts, isWeek)} · 运行 ${formatDuration(runS)} / 空载 ${formatDuration(idlS)} (${pct}%)${costNote}`);
        svg.appendChild(g);
      });
    } else {
      const totals = rows.map((r) => number(r.success) + number(r.timeout) + number(r.failure));
      const maxV = Math.max(...totals, 1);
      const sumV = totals.reduce((a, b) => a + b, 0);
      text(meta, `峰值 ${maxV} 次 · 共 ${sumV} 次`);
      if (legend) {
        legend.replaceChildren(
          makeLegendItem('legend-dot--running', '成功'),
          makeLegendItem('legend-dot--paused', '超时'),
          makeLegendItem('legend-dot--danger', '失败'),
        );
      }
      rows.forEach((row, idx) => {
        const ok = number(row.success);
        const to = number(row.timeout);
        const fl = number(row.failure);
        const sum = ok + to + fl;
        const x = idx * slotW + (slotW - bw) / 2;
        if (sum <= 0) {
          svg.appendChild(svgNode('rect', {x: x.toFixed(1), y: baseY - 2, width: bw.toFixed(1), height: 2, rx: 1, fill: 'var(--track)'}));
          return;
        }
        const totalH = Math.max(6, Math.round((sum / maxV) * maxH));
        let curY = baseY;
        const parts = [
          {v: ok, color: 'var(--running)'},
          {v: to, color: 'var(--paused)'},
          {v: fl, color: 'var(--danger)'},
        ].filter((p) => p.v > 0);
        const g = svgNode('g', {class: 'bar-hover'});
        parts.forEach((part, pIdx) => {
          const segH = pIdx === parts.length - 1
            ? Math.max(2, curY - (baseY - totalH))
            : Math.max(3, Math.round((part.v / sum) * totalH));
          curY -= segH;
          g.appendChild(svgNode('rect', {
            x: x.toFixed(1), y: curY.toFixed(1), width: bw.toFixed(1),
            height: segH, rx: pIdx === parts.length - 1 ? 3 : 0, fill: part.color,
          }));
        });
        const errNote = (to + fl) > 0 ? `（超时 ${to} · 失败 ${fl}）` : '';
        attachTooltip(g, `${formatBucketLabel(row.ts, isWeek)} · ${sum} 次${errNote}`);
        svg.appendChild(g);
      });
    }
    stage.replaceChildren(svg);
  }

  function renderLatencyChart(recent) {
    const stage = $('chart-latency');
    const meta = $('latency-meta');
    const peak = $('latency-peak');
    if (!stage) return;

    const valid = recent.filter((item) => item && isFiniteNum(item.seconds));
    if (!valid.length) {
      text(meta, '暂无数据');
      text(peak, '—');
      stage.replaceChildren(element('div', 'chart-empty', '暂无耗时记录'));
      return;
    }

    const maxSec = Math.max(...valid.map((item) => item.seconds), 0.1);
    const avgSec = valid.reduce((sum, item) => sum + item.seconds, 0) / valid.length;
    const latestSec = valid[valid.length - 1].seconds;
    text(meta, `最新 ${latestSec.toFixed(1)} s · 均值 ${avgSec.toFixed(1)} s`);
    text(peak, `峰值 ${maxSec.toFixed(1)} s`);

    const keyLabels = new Map(snapshot.keys.map((k) => [k.key_ref, formatKeyDisplay(k.label, k.alias)]));
    const nowMs = Date.now();
    const tw = 480;
    const th = 78;
    const baseY = 72;
    const maxH = 62;
    const svg = svgNode('svg', {class: 'chart-svg', viewBox: `0 0 ${tw} ${th}`, role: 'img', 'aria-label': '近期耗时柱状图'});
    svg.appendChild(svgNode('line', {x1: 0, y1: baseY, x2: tw, y2: baseY, stroke: 'var(--border-strong)', 'stroke-width': 1}));

    const slotW = tw / Math.max(valid.length, 8);
    const bw = Math.min(22, Math.max(8, slotW * 0.54));
    valid.forEach((item, idx) => {
      const h = Math.max(5, Math.round((item.seconds / maxSec) * maxH));
      const x = idx * slotW + (slotW - bw) / 2;
      const y = baseY - h;
      const color = item.result === 'success' ? 'var(--primary)' : item.result === 'timeout' ? 'var(--paused)' : 'var(--danger)';
      const rect = svgNode('rect', {
        class: 'bar-hover', x: x.toFixed(1), y: y.toFixed(1), width: bw.toFixed(1), height: h, rx: 3, fill: color,
      });
      const resTxt = hasOwn(EXECUTION_LABELS, item.result) ? EXECUTION_LABELS[item.result] : '未知';
      const kTxt = item.key_ref && keyLabels.has(item.key_ref) ? ` · ${keyLabels.get(item.key_ref)}` : '';
      const agoTxt = isFiniteNum(item.started) ? ` · ${formatRelativeTime(item.started, nowMs)}` : '';
      attachTooltip(rect, `${item.seconds.toFixed(1)} s · ${resTxt}${kTxt}${agoTxt}`);
      svg.appendChild(rect);
    });

    const avgY = baseY - Math.max(4, Math.round((avgSec / maxSec) * maxH));
    svg.appendChild(svgNode('line', {
      x1: 0, y1: avgY, x2: tw, y2: avgY, stroke: 'var(--muted)', 'stroke-dasharray': '5 4', 'stroke-width': 1.1,
    }));
    stage.replaceChildren(svg);
  }

  function renderSplitBar(shortWin, execSec, idleSec, billedSec, activeRatio, hourlyUsd, idlePauseSec) {
    text($('split-title'), `${shortWin} 计费时间构成`);
    const barWrap = $('split-bar');
    const legend = $('split-legend');
    const advice = $('split-advice');
    if (!barWrap) return;

    const pauseText = isFiniteNum(idlePauseSec) ? `${idlePauseSec} 秒` : '—';
    if (activeRatio === null || billedSec <= 0) {
      text($('split-total'), '0秒');
      const track = element('div', 'mini-bar-track');
      barWrap.replaceChildren(track);
      if (legend) legend.replaceChildren(element('span', 'muted', '暂无计费记录'));
      text(advice, `空闲休眠 ${pauseText}`);
      return;
    }

    text($('split-total'), formatDuration(billedSec));
    const w = 300;
    const runW = execSec > 0 ? Math.max(4, Math.round(activeRatio * w)) : 0;
    const svg = svgNode('svg', {class: 'split-bar-svg', viewBox: `0 0 ${w} 11`, preserveAspectRatio: 'none', 'aria-hidden': 'true'});
    svg.appendChild(svgNode('rect', {x: 0, y: 0, width: w, height: 11, fill: 'var(--track)'}));
    if (runW > 0) svg.appendChild(svgNode('rect', {x: 0, y: 0, width: runW, height: 11, fill: 'var(--primary)'}));
    if (w - runW > 0) svg.appendChild(svgNode('rect', {x: runW, y: 0, width: w - runW, height: 11, fill: 'var(--paused)'}));
    barWrap.replaceChildren(svg);

    const runPct = (activeRatio * 100).toFixed(1);
    const idlPct = (Math.max(0, 1 - activeRatio) * 100).toFixed(1);
    const runCost = hourlyUsd > 0 ? ` · ${formatUsd((execSec * hourlyUsd) / 3600)}` : '';
    const idlCost = hourlyUsd > 0 ? ` · ${formatUsd((idleSec * hourlyUsd) / 3600)}` : '';
    if (legend) {
      legend.replaceChildren(
        makeLegendItem('legend-dot--primary', `运行 ${formatDuration(execSec)} (${runPct}%${runCost})`),
        makeLegendItem('legend-dot--paused', `空载 ${formatDuration(idleSec)} (${idlPct}%${idlCost})`),
      );
    }
    text(advice, activeRatio < 0.5
      ? `空载偏高 · 当前空闲休眠 ${pauseText}，可调小省费`
      : `空闲休眠 ${pauseText} · 占比良好`);
  }

  function renderKeyLoadGrid(winKeys, configuredKeys) {
    const grid = $('key-load-grid');
    if (!grid) return;
    const statsByRef = new Map();
    winKeys.forEach((row) => {
      if (row && typeof row.key_ref === 'string') statsByRef.set(row.key_ref, row);
    });

    const rows = configuredKeys.map((key) => {
      const stat = key.key_ref ? statsByRef.get(key.key_ref) : null;
      const count = stat ? number(stat.count) : 0;
      const ok = stat ? number(stat.success) : 0;
      const err = Math.max(0, count - ok);
      const state = key.retired ? 'retired' : (number(key.cooldown_seconds) > 0 ? 'cooldown' : 'ready');
      return {
        label: safeLabel(key.label),
        alias: typeof key.alias === 'string' ? key.alias.trim() : '',
        bound: number(key.bound_sessions),
        count, ok, err, state,
      };
    });

    if (!rows.length) {
      grid.replaceChildren(element('div', 'chart-empty', '未配置 API Key'));
      return;
    }

    const totalCalls = rows.reduce((sum, r) => sum + r.count, 0);
    grid.replaceChildren(...rows.map((r) => {
      const card = element('div', 'key-load-card');
      const top = element('div', 'key-load-top');
      const nameWrap = element('span', 'key-load-name');
      const dotCls = r.state === 'ready' ? 'dot dot--running' : r.state === 'cooldown' ? 'dot dot--paused' : 'dot';
      nameWrap.appendChild(element('i', dotCls));
      nameWrap.appendChild(element('span', '', r.alias ? `${r.label} · ${r.alias}` : r.label));
      top.appendChild(nameWrap);
      const share = totalCalls > 0 ? `${Math.round((r.count / totalCalls) * 100)}%` : '0%';
      top.appendChild(element('span', 'mono', share));
      card.appendChild(top);

      const bar = element('div', 'key-load-bar');
      if (r.count > 0) {
        const okDiv = element('div', 'key-load-ok');
        okDiv.style.width = `${Math.round((r.ok / r.count) * 100)}%`;
        bar.appendChild(okDiv);
        if (r.err > 0) {
          const errDiv = element('div', 'key-load-err');
          errDiv.style.width = `${Math.round((r.err / r.count) * 100)}%`;
          bar.appendChild(errDiv);
        }
      }
      card.appendChild(bar);

      const foot = element('div', 'key-load-foot mono');
      const okPct = r.count > 0 ? `成功 ${Math.round((r.ok / r.count) * 100)}%` : '无调用';
      foot.appendChild(element('span', '', `${r.count} 次 · ${okPct}`));
      foot.appendChild(element('span', '', `绑 ${r.bound} 台`));
      card.appendChild(foot);
      return card;
    }));
  }

  /* ==================== 渲染运行配额（Tab 4 自适应区块） ==================== */
  function renderQuotaUsageBox() {
    const box = $('quota-usage-box');
    if (!box || !snapshot) return;
    const usage = snapshot.usage && typeof snapshot.usage === 'object' ? snapshot.usage : {};
    const limits = snapshot.limits && typeof snapshot.limits === 'object' ? snapshot.limits : {};
    const hourlyUsd = isFiniteNum(usage.hourly_usd) ? usage.hourly_usd : 0;
    const budgetUsd = isFiniteNum(usage.monthly_budget_usd)
      ? usage.monthly_budget_usd
      : (isFiniteNum(limits.monthly_budget_usd) ? limits.monthly_budget_usd : 0);
    const monthSec = isFiniteNum(usage.month_runtime_seconds) ? usage.month_runtime_seconds : 0;
    const todaySec = isFiniteNum(usage.today_runtime_seconds) ? usage.today_runtime_seconds : 0;
    const monthUsd = isFiniteNum(usage.estimated_month_usd) ? usage.estimated_month_usd : null;

    const nodes = [];
    if (hourlyUsd > 0 && budgetUsd > 0 && monthUsd !== null) {
      const pct = Math.min(100, (monthUsd / budgetUsd) * 100);
      const block = element('div', 'quota-bar-block');
      const row = element('div', 'policy-row');
      row.appendChild(element('dt', '', '本月预算'));
      row.appendChild(element('dd', 'mono', `${formatUsd(monthUsd)} / $${budgetUsd.toFixed(2)}`));
      const track = element('div', 'mini-bar-track');
      const fill = element('div', pct >= 90 ? 'mini-bar-fill mini-bar-fill--danger' : pct >= 75 ? 'mini-bar-fill mini-bar-fill--warn' : 'mini-bar-fill mini-bar-fill--ok');
      fill.style.width = `${pct.toFixed(1)}%`;
      track.appendChild(fill);
      block.appendChild(row);
      block.appendChild(track);
      nodes.push(block);
    } else if (hourlyUsd > 0 && monthUsd !== null) {
      const row = element('div', 'policy-row');
      row.appendChild(element('dt', '', '本月预算'));
      row.appendChild(element('dd', 'muted mono', `不限（已估 ${formatUsd(monthUsd)}）`));
      nodes.push(row);
    } else {
      const row = element('div', 'policy-row');
      row.appendChild(element('dt', '', '本月计费时长'));
      row.appendChild(element('dd', 'mono', formatDuration(monthSec)));
      nodes.push(row);
    }

    const globalDaily = number(limits.global_daily_runtime);
    if (globalDaily > 0) {
      const pct = Math.min(100, (todaySec / globalDaily) * 100);
      const block = element('div', 'quota-bar-block');
      const row = element('div', 'policy-row');
      row.appendChild(element('dt', '', '今日全局时长'));
      row.appendChild(element('dd', 'mono', `${formatDuration(todaySec)} / ${formatDuration(globalDaily)}`));
      const track = element('div', 'mini-bar-track');
      const fill = element('div', pct >= 90 ? 'mini-bar-fill mini-bar-fill--danger' : 'mini-bar-fill');
      fill.style.width = `${pct.toFixed(1)}%`;
      track.appendChild(fill);
      block.appendChild(row);
      block.appendChild(track);
      nodes.push(block);
    }

    const activeLimits = [];
    if (number(limits.user_daily_calls) > 0) activeLimits.push(['个人日调用', `${limits.user_daily_calls} 次`]);
    if (number(limits.group_daily_calls) > 0) activeLimits.push(['群聊日调用', `${limits.group_daily_calls} 次`]);
    if (number(limits.user_daily_runtime) > 0) activeLimits.push(['个人日时长', formatDuration(limits.user_daily_runtime)]);
    if (number(limits.group_daily_runtime) > 0) activeLimits.push(['群聊日时长', formatDuration(limits.group_daily_runtime)]);
    if (number(limits.user_cooldown_seconds) > 0) activeLimits.push(['个人冷却', `${limits.user_cooldown_seconds} 秒`]);
    if (number(limits.group_cooldown_seconds) > 0) activeLimits.push(['群聊冷却', `${limits.group_cooldown_seconds} 秒`]);

    if (activeLimits.length) {
      activeLimits.forEach(([k, v]) => {
        const row = element('div', 'policy-row');
        row.appendChild(element('dt', '', k));
        row.appendChild(element('dd', 'mono', v));
        nodes.push(row);
      });
    } else if (globalDaily <= 0) {
      const row = element('div', 'policy-row');
      row.appendChild(element('dt', '', '日调用 / 时长 / 冷却'));
      row.appendChild(element('dd', 'muted', '未限制'));
      nodes.push(row);
    }
    box.replaceChildren(...nodes);
  }

  /* ==================== 主快照渲染 ==================== */
  function renderSnapshot() {
    if (!snapshot) return;
    const pluginInfo = snapshot.plugin && typeof snapshot.plugin === 'object' ? snapshot.plugin : {};
    text(dom.version, typeof pluginInfo.version === 'string' && pluginInfo.version.trim()
      ? `v${pluginInfo.version.trim()}` : 'v—');
    text(dom.lastUpdated, formatClockTime(snapshot.generated_at, '—'));
    if (isFiniteNum(snapshot.generated_at)) {
      const fullTs = formatLocalTime(snapshot.generated_at);
      if (dom.lastUpdated) dom.lastUpdated.setAttribute('title', fullTs);
      if (dom.refresh) dom.refresh.setAttribute('title', `上次同步 ${fullTs}`);
    }

    const counts = snapshot.counts;
    const cap = snapshot.capacity;

    if (dom.scopeBadge) {
      const isolated = cap.sandbox_scope === 'group_member';
      dom.scopeBadge.className = isolated ? 'chip chip--running' : 'chip chip--neutral';
      text(dom.scopeBadge, isolated ? '成员独立' : '群聊共享');
    }

    // 兼容可选旧节点锚点
    text($('count-running'), displayNumber(counts.running));
    text($('count-paused'), displayNumber(counts.paused));
    text($('count-unknown'), displayNumber(counts.unknown));
    text($('count-total'), displayNumber(counts.total));
    text($('pill-count-all'), displayNumber(counts.total));
    text($('pill-count-running'), displayNumber(counts.running));
    text($('pill-count-paused'), displayNumber(counts.paused));
    text($('pill-count-busy'), displayNumber(isFiniteNum(counts.busy) ? counts.busy : 0));

    text($('capacity-used'), displayNumber(cap.occupied));
    text($('capacity-limit'), displayNumber(cap.limit));
    text($('capacity-limit-detail'), formatUnit(cap.limit, '台'));
    text($('capacity-occupied-detail'), formatUnit(cap.occupied, '台'));
    text($('capacity-free'), formatUnit(cap.available, '台'));
    text($('capacity-queue'), `${displayNumber(cap.waiting)} / ${displayNumber(cap.max_queue)}`);
    text($('capacity-timeout'), formatUnit(cap.wait_timeout_seconds, '秒'));
    text($('policy-idle-pause'), formatUnit(cap.idle_pause_seconds, '秒'));
    text($('policy-paused-retention'), formatUnit(cap.paused_retention_hours, '小时'));
    text($('policy-upload-limit'), formatUnit(cap.upload_limit_mb, 'MB'));
    text($('policy-return-limit'), formatUnit(cap.return_file_limit_mb, 'MB'));

    const pendingBanner = $('capacity-pending');
    const limitMismatch = isFiniteNum(cap.runtime_limit) && isFiniteNum(cap.limit) && cap.runtime_limit !== cap.limit;
    if (pendingBanner) {
      pendingBanner.hidden = !limitMismatch;
      if (limitMismatch) text(pendingBanner, `生效 ${cap.runtime_limit} / 配置 ${cap.limit}`);
    }

    const ruleCount = Array.isArray(snapshot.group_rules) ? snapshot.group_rules.length : 0;
    text($('group-rules-count'), String(ruleCount));
    text($('group-rules-preview'), `${ruleCount} 条`);

    renderMonitor();
    renderHealth(limitMismatch);
    renderSessions();
    renderKeys(limitMismatch);
    if (!settingsController && window.E2BPanelConfig && $('panel-config-dialog')) {
      settingsController = window.E2BPanelConfig.create({
        $, element, text, manage, stopPolling, schedulePoll, showToast, formatDuration,
        closeDialog: closeTopLayer,
        canOpen: () => !disposed && !actionBusy && !isAnyDialogOpen(),
      });
    }
    if (settingsController) settingsController.render(snapshot);
    else renderQuotaUsageBox();
    renderGroupRules();
    if (!providerController && window.E2BPanelProviders && typeof window.E2BPanelProviders.createController === 'function') {
      providerController = window.E2BPanelProviders.createController({
        manage,
        showToast,
        switchTab,
        openGroupDialog,
        showInstances(account, runningOnly) {
          accountFilter = account.account_id;
          if (dom.search) dom.search.value = '';
          if (dom.providerFilter) dom.providerFilter.value = 'all';
          setStatusFilter(runningOnly ? 'running' : 'all');
          switchTab('sessions', true);
        },
        confirmManagement,
        cancelRead,
        refresh: () => refresh(true, false, true),
        stopPolling,
        schedulePoll,
        closeDialog: closeTopLayer,
      });
    }
    if (providerController) providerController.render(snapshot);
    startTicker();
  }

  /* ==================== 通用管理动作与确认框 ==================== */
  function managementButton(label, click, destructive = false) {
    const button = element('button', `btn btn--sm ${destructive ? 'btn--text-danger' : 'btn--text'}`, label);
    button.type = 'button';
    button.addEventListener('click', click);
    return button;
  }

  function confirmManagement(config, callback) {
    const options = typeof config === 'string' ? {message: config} : (config || {});
    const dialog = dom.managementDialog || $('management-confirm');
    if (disposed || actionBusy || busyScopes.write || busyScopes.cloud || (isAnyDialogOpen() && !options.parent?.open)) return;
    if (!dialog || typeof dialog.showModal !== 'function') {
      showToast('当前浏览器不支持原生确认框，已禁用该操作。', 'error');
      return;
    }
    hideToast();
    stopPolling();
    cancelRead();
    dialog.returnValue = '';
    text($('management-confirm-title'), options.title || '确认操作');
    text($('management-confirm-message'), options.message || '');
    const metaList = $('management-confirm-meta');
    if (metaList) {
      const items = Array.isArray(options.meta) ? options.meta.filter((entry) => entry && entry.value) : [];
      metaList.hidden = items.length === 0;
      metaList.replaceChildren(...items.map((entry) => {
        const row = element('div');
        row.appendChild(element('dt', '', entry.label));
        row.appendChild(element('dd', entry.mono ? 'mono' : '', entry.value));
        return row;
      }));
    }
    const approveBtn = $('management-approve');
    if (approveBtn) {
      approveBtn.className = options.destructive ? 'btn btn--flat-danger btn--pill' : 'btn btn--flat btn--pill';
      text(approveBtn, options.confirmLabel || '确认');
    }
    dialog.addEventListener('close', () => {
      const decision = dialog.returnValue;
      dialog.returnValue = '';
      schedulePoll();
      if (decision === 'confirm' && !disposed) callback();
    }, {once: true});
    dialog.showModal();
    updatePollLabel();
  }

  async function manage(scope, body, apply, options = {}) {
    const {updateSnapshot = false, button = null, labelNode = null, busyLabel = '', onError = null} = options;
    if (!client || disposed || actionBusy) return false;
    if (busyScopes[scope]) {
      if (scope === 'write' || scope === 'cloud') showToast('已有操作正在进行，请稍候…');
      return false;
    }
    busyScopes[scope] = true;
    const prevDisabled = button ? button.disabled : false;
    const prevLabel = labelNode ? labelNode.textContent : '';
    if (button) button.disabled = true;
    if (labelNode && busyLabel) text(labelNode, busyLabel);
    try {
      const value = await client.act(body);
      if (disposed) return false;
      await apply(value);
      if (updateSnapshot) await refresh(true, false, true);
      return true;
    } catch (error) {
      if (!disposed) {
        if (typeof onError === 'function') onError(error);
        showToast(safeFailure(error), 'error');
      }
      return false;
    } finally {
      busyScopes[scope] = false;
      if (button && !disposed) button.disabled = prevDisabled;
      if (labelNode && busyLabel && !disposed) text(labelNode, prevLabel);
    }
  }

  /* ==================== 执行历史（独立折叠） ==================== */
  function updateHistoryResetVisibility() {
    const resetBtn = $('history-reset');
    if (!resetBtn) return;
    const hasFilter = Boolean(
      ($('history-session') && $('history-session').value.trim())
      || ($('history-key') && $('history-key').value)
      || ($('history-result') && $('history-result').value)
    );
    resetBtn.hidden = !hasFilter;
  }

  function syncHistoryResultPills(val) {
    const group = $('history-result-pills');
    if (!group || !group.querySelectorAll) return;
    const btns = group.querySelectorAll('.seg-btn');
    for (let i = 0; i < btns.length; i += 1) {
      const active = btns[i].getAttribute('data-result') === val;
      btns[i].className = active ? 'seg-btn is-active' : 'seg-btn';
      btns[i].setAttribute('aria-pressed', active ? 'true' : 'false');
    }
  }

  function loadHistory(page) {
    if (!snapshot) return;
    const sessionInput = $('history-session');
    const session = sessionInput ? sessionInput.value.trim().toLowerCase() : '';
    if (session && !/^[0-9a-f]{24}$/.test(session)) {
      if (sessionInput) {
        sessionInput.setAttribute('aria-invalid', 'true');
        sessionInput.focus();
      }
      showToast('请输入完整的 24 位会话编号，或直接点击记录中的编号。', 'error');
      return;
    }
    if (sessionInput) sessionInput.removeAttribute('aria-invalid');
    updateHistoryResetVisibility();
    const select = $('history-key');
    const resultSelect = $('history-result');
    const rowsBody = $('history-rows');
    if (rowsBody && !rowsBody.children.length) {
      const tr = element('tr');
      const td = element('td', 'muted', '加载中…');
      td.setAttribute('colspan', '5');
      tr.appendChild(td);
      rowsBody.replaceChildren(tr);
    }
    void manage(
      'history',
      {action: 'history', session, key_ref: select ? select.value : '', result: resultSelect ? resultSelect.value : '', page},
      (data) => {
        historyPage = page;
        const labels = new Map(snapshot.keys.map((key) => [key.key_ref, formatKeyDisplay(key.label, key.alias)]));
        for (const a of snapshot.accounts || []) {
          for (const c of a.credentials || []) {
            if (!labels.has(c.key_ref)) labels.set(c.key_ref, [a.alias, c.alias || c.label].join(' · '));
          }
        }
        const keyLabel = (key) => labels.get(key) || (key ? `已移除 · ${key.slice(0, 8)}` : '—');
        if (select) {
          const selected = select.value;
          const options = [...new Set([...labels.keys(), ...(Array.isArray(data.keys) ? data.keys : [])])].filter(Boolean);
          const all = element('option', '', '全部 Key');
          all.value = '';
          select.replaceChildren(all);
          options.forEach((key) => {
            const option = element('option', '', keyLabel(key));
            option.value = key;
            select.appendChild(option);
          });
          select.value = options.includes(selected) ? selected : '';
        }
        const rows = Array.isArray(data.rows) ? data.rows : [];
        const items = rows.map((row) => {
          const tr = element('tr');
          tr.appendChild(element('td', 'mono muted', formatLocalTime(row.started)));
          const tdRes = element('td');
          const chipCls = hasOwn(EXECUTION_CHIP_CLASSES, row.result) ? EXECUTION_CHIP_CLASSES[row.result] : 'chip chip--neutral';
          tdRes.appendChild(element('span', chipCls, hasOwn(EXECUTION_LABELS, row.result) ? EXECUTION_LABELS[row.result] : '未知'));
          tr.appendChild(tdRes);

          const tdSess = element('td');
          const sessStr = typeof row.session === 'string' ? row.session : '';
          const pickBtn = managementButton(sessStr.length > 12 ? `${sessStr.slice(0, 12)}…` : (sessStr || '—'), () => {
            if (sessionInput && sessStr) {
              sessionInput.value = sessStr;
              loadHistory(0);
            }
          });
          pickBtn.className = 'btn btn--sm btn--text mono';
          if (sessStr) pickBtn.setAttribute('title', sessStr);
          tdSess.appendChild(pickBtn);
          tr.appendChild(tdSess);

          tr.appendChild(element('td', 'small', historyKey(row) || keyLabel(row.key_ref)));
          tr.appendChild(element('td', 'mono col-num', isFiniteNum(row.seconds) ? `${row.seconds.toFixed(1)} s` : '—'));
          return tr;
        });
        if (rowsBody) {
          if (items.length) {
            rowsBody.replaceChildren(...items);
          } else {
            const emptyRow = element('tr');
            const td = element('td', 'muted', '暂无记录');
            td.setAttribute('colspan', '5');
            emptyRow.appendChild(td);
            rowsBody.replaceChildren(emptyRow);
          }
        }
        if ($('history-prev')) $('history-prev').disabled = page === 0;
        if ($('history-next')) $('history-next').disabled = !data.more;
        text($('history-page'), `第 ${page + 1} 页`);
        updateHistoryResetVisibility();
      },
      {button: $('history-search')},
    );
  }

  /* ==================== 群聊例外规则（独立 Tab + 模态框） ==================== */
  function syncGroupSegs() {
    const scopeVal = $('group-scope')?.value || 'inherit';
    const admVal = $('group-admission')?.value || 'inherit';
    $('group-scope-seg')?.querySelectorAll?.('.seg-btn').forEach((btn) => {
      const active = btn.getAttribute('data-val') === scopeVal;
      btn.className = active ? 'seg-btn is-active' : 'seg-btn';
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    $('group-admission-seg')?.querySelectorAll?.('.seg-btn').forEach((btn) => {
      const active = btn.getAttribute('data-val') === admVal;
      btn.className = active ? 'seg-btn is-active' : 'seg-btn';
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }

  function updateGroupCostWarning() {
    const warning = $('group-paid-warning');
    if (!warning) return;
    const policy = $('group-provider-policy')?.value;
    warning.hidden = !snapshot?.accounts?.some((a) => a.lane === 'paid' && policy === 'account:' + a.account_id);
  }

  function syncGroupAdmissionVisibility() {
    updateGroupCostWarning();
    const scopeSelect = $('group-scope');
    const admissionSelect = $('group-admission');
    const admissionField = $('group-admission-field');
    const policyField = $('group-policy-field');
    const hidden = Boolean(scopeSelect && scopeSelect.value === 'disabled');
    if (admissionSelect) admissionSelect.hidden = hidden;
    if (admissionField) admissionField.hidden = hidden;
    if (policyField) policyField.hidden = hidden;
    syncGroupSegs();
  }

  function updateGroupEffectPreview() {
    const preview = $('group-effect-preview');
    if (!preview) return;
    const insights = getInsights();
    if (!insights || typeof insights.describeGroupEffect !== 'function') {
      preview.hidden = true;
      return;
    }
    const scopeEl = $('group-scope');
    const admissionEl = $('group-admission');
    const rule = {
      scope: scopeEl && typeof scopeEl.value === 'string' && scopeEl.value ? scopeEl.value : 'inherit',
      admission: admissionEl && typeof admissionEl.value === 'string' && admissionEl.value ? admissionEl.value : 'inherit',
    };
    preview.hidden = false;
    const ctx = groupEffectContext();
    const selected = $('group-provider-policy')?.selectedOptions?.[0]?.textContent || '自动选择';
    const group = [$('group-platform').value.trim(), $('group-name').value.trim()].join(':GroupMessage:');
    const prior = snapshot?.group_rules?.find((row) => row.group === group)?.scope || 'inherit';
    const effective = value => value === 'inherit' ? ctx.globalScope : value;
    const changed = effective(prior) !== effective(rule.scope);
    const suffix = rule.scope === 'disabled' ? '' : '。新会话按「' + selected + '」分配。'
      + (changed ? '' : '已有实例继续使用原账号。');
    text(preview, insights.describeGroupEffect(rule, ctx) + suffix);
    const warning = $('group-scope-warning');
    if (warning) {
      const count = snapshot.sessions.filter(s => !s.legacy_scope &&
        (s.session_label === group || s.session_label?.startsWith(group + '#'))).length;
      warning.hidden = !changed || !count;
      text(warning, '将影响 ' + count + ' 台已有实例。原会话将变为旧模式，文件和变量不会自动迁移。');
    }
  }

  function fillGroupForm(group) {
    const [platform, groupId] = group ? group.split(/:GroupMessage:(.*)/) : ['', ''];
    const platformInput = $('group-platform');
    const nameInput = $('group-name');
    const platforms = snapshot && Array.isArray(snapshot.known_platforms) ? snapshot.known_platforms : [];
    if (platformInput) {
      platformInput.value = platform || (platforms.length === 1 ? platforms[0].id : '');
      platformInput.removeAttribute('aria-invalid');
    }
    if (nameInput) {
      nameInput.value = groupId || '';
      nameInput.removeAttribute('aria-invalid');
    }
    const rule = snapshot && Array.isArray(snapshot.group_rules)
      ? snapshot.group_rules.find((row) => row.group === group) : null;
    if ($('group-scope')) $('group-scope').value = rule ? rule.scope : 'inherit';
    if ($('group-admission')) $('group-admission').value = rule ? rule.admission : 'inherit';
    const policySelect = $('group-provider-policy');
    if (policySelect) {
      const targetPolicy = rule && typeof rule.provider_policy === 'string' ? rule.provider_policy : '';
      const opts = Array.from(policySelect.children || []);
      if (targetPolicy && !opts.some((o) => o.value === targetPolicy)) {
        const extra = element('option', '', targetPolicy);
        extra.value = targetPolicy;
        policySelect.appendChild(extra);
      }
      policySelect.value = targetPolicy;
    }
    if ($('group-known')) $('group-known').value = group || '';
    syncGroupAdmissionVisibility();
    updateGroupEffectPreview();
  }

  function openGroupDialog(group = '') {
    const dlg = dom.groupDialog || $('group-dialog');
    if (disposed || actionBusy || isAnyDialogOpen()) return;
    if ($('group-feedback')) $('group-feedback').hidden = true;
    if ($('group-search')) $('group-search').value = '';
    renderKnownGroups(group);
    fillGroupForm(group);
    text($('group-dialog-title'), group && snapshot && snapshot.group_rules.some((r) => r.group === group) ? '编辑群聊规则' : '添加群聊规则');
    if (dlg && typeof dlg.showModal === 'function') {
      stopPolling();
      cancelRead();
      dlg.showModal();
      updatePollLabel();
      if ($('group-search') && !group) $('group-search').focus();
      else if ($('group-name') && !$('group-name').value) $('group-name').focus();
    }
  }

  function closeGroupDialog() {
    const dlg = dom.groupDialog || $('group-dialog');
    if (dlg && dlg.open) void closeTopLayer(dlg);
    schedulePoll();
  }

  function saveGroup(group, scope, admission, deleted = false, providerPolicy = '') {
    if (!group) {
      if ($('group-platform') && !$('group-platform').value.trim()) {
        $('group-platform').setAttribute('aria-invalid', 'true');
        $('group-platform').focus();
      } else if ($('group-name')) {
        $('group-name').setAttribute('aria-invalid', 'true');
        $('group-name').focus();
      }
      showToast('请填写平台 ID 与群号。', 'error');
      return;
    }
    const cleanPolicy = typeof providerPolicy === 'string' ? providerPolicy.trim() : '';
    const effectiveDeleted = deleted || (scope === 'inherit' && admission === 'inherit' && !cleanPolicy);
    const body = {action: 'set_group', group, scope, admission: scope === 'disabled' ? 'inherit' : admission};
    const existingRule = snapshot && Array.isArray(snapshot.group_rules)
      ? snapshot.group_rules.find((row) => row.group === group) : null;
    if (cleanPolicy || (existingRule && existingRule.provider_policy)) {
      body.provider_policy = deleted || scope === 'disabled' ? '' : cleanPolicy;
    }
    void manage(
      'write',
      body,
      () => {
        closeGroupDialog();
        showToast(effectiveDeleted ? '已恢复全局规则' : '群聊规则已保存', 'success');
      },
      {updateSnapshot: true, button: $('group-save')},
    );
  }

  function renderKnownGroups(preselected) {
    if (!snapshot || !Array.isArray(snapshot.group_rules)) return;
    const known = [...new Set([
      ...(Array.isArray(snapshot.known_groups) ? snapshot.known_groups : []),
      ...snapshot.group_rules.map((row) => row.group),
    ])].sort();

    const select = $('group-known');
    if (!select) return;
    const selected = preselected === undefined ? select.value : preselected;
    const page = window.E2BPageAccess;
    const matched = page ? page.filterGroups(snapshot, known, $('group-search')?.value) : known;
    const initial = element('option', '', '选择群聊或手动填写');
    initial.value = '';
    select.replaceChildren(initial, ...matched.map((group) => {
      const label = page ? page.groupLabel(snapshot, group) : {title: parseSessionIdentity(group).title, secondary: group.split(':GroupMessage:', 1)[0]};
      const option = element('option', '', [label.title, label.secondary].filter(Boolean).join(' · '));
      option.value = group;
      return option;
    }));
    select.value = matched.includes(selected) ? selected : '';
    const hint = $('group-known-feedback');
    if (hint) {
      hint.hidden = matched.length > 0;
      text(hint, known.length ? '没有匹配的群聊，可以手动填写' : '暂未记录群聊，可以手动填写');
    }
  }

  function renderGroupRules() {
    if (!snapshot || !Array.isArray(snapshot.group_rules)) return;
    const platformList = $('group-platform-list');
    const platforms = Array.isArray(snapshot.known_platforms) ? snapshot.known_platforms : [];
    if (platformList) {
      platformList.replaceChildren(...platforms.map((item) => {
        const option = element('option');
        option.value = item.id;
        if (item.type) text(option, `${item.id} (${item.type})`);
        return option;
      }));
    }
    const platformInput = $('group-platform');
    if (platformInput && !platformInput.value && platforms.length === 1 && document.activeElement !== platformInput) {
      platformInput.value = platforms[0].id;
    }

    const accountNames = new Map((snapshot.accounts || []).map((account) => {
      const provider = snapshot.providers?.find((p) => p.provider_id === account.provider_id);
      const name = window.E2BPanelProviders?.accountLabel?.(account, provider) || account.alias || account.account_id;
      return ['account:' + account.account_id, name + (account.lane === 'paid' ? ' · 付费' : '')];
    }));
    const policySelect = $('group-provider-policy');
    if (policySelect) {
      const cur = policySelect.value;
      const defaultOpt = element('option', '', '自动选择');
      defaultOpt.value = '';
      const opts = [defaultOpt];
      const hasLegacyE2b = Array.isArray(snapshot.keys) && snapshot.keys.length > 0;
      (Array.isArray(snapshot.providers) ? snapshot.providers : []).forEach((p) => {
        const added = Number(p.account_count) > 0 || (p.provider_id === 'e2b' && hasLegacyE2b);
        if (!added) return;
        const o = element('option', '', p.display_name || p.provider_id);
        o.value = `provider:${p.provider_id}`;
        opts.push(o);
      });
      accountNames.forEach((name, policy) => {
        const item = element('option', '', '账号 · ' + name);
        item.value = policy;
        opts.push(item);
      });
      policySelect.replaceChildren(...opts);
      policySelect.value = opts.some((o) => o.value === cur) ? cur : '';
    }

    window.E2BPageAccess?.renderDefaults(snapshot, formatDuration);
    const add = $('group-add-btn');
    if (add) add.disabled = false;
    renderKnownGroups();

    const list = $('group-rules');
    if (!list) return;
    if (!snapshot.group_rules.length) {
      list.replaceChildren(element('li', 'muted small', '暂无例外规则'));
      return;
    }
    const provNames = new Map((Array.isArray(snapshot.providers) ? snapshot.providers : [])
      .map((p) => [p.provider_id, p.display_name || p.provider_id]));
    list.replaceChildren(...snapshot.group_rules.map((rule) => {
      const row = element('li');
      const main = element('div', 'management-row-main');
      const fallback = parseSessionIdentity(rule.group);
      const label = window.E2BPageAccess?.groupLabel(snapshot, rule.group)
        || {title: fallback.title, secondary: rule.group.split(':GroupMessage:', 1)[0]};
      main.appendChild(element('strong', '', label.title));
      if (label.secondary) main.appendChild(element('span', 'rule-detail mono', label.secondary));
      const badges = element('div', 'rule-badges');
      if (rule.scope === 'disabled') {
        badges.appendChild(element('span', 'chip chip--danger', '禁用沙箱'));
      } else {
        if (rule.scope && rule.scope !== 'inherit') {
          badges.appendChild(element('span', 'chip chip--primary', hasOwn(GROUP_SCOPES, rule.scope) ? GROUP_SCOPES[rule.scope] : rule.scope));
        }
        if (rule.admission === 'all') {
          badges.appendChild(element('span', 'chip chip--running', '允许全群'));
        }
        if (rule.provider_policy) {
          const pText = rule.provider_policy.startsWith('provider:')
            ? (provNames.get(rule.provider_policy.slice(9)) || rule.provider_policy.slice(9))
            : accountNames.get(rule.provider_policy) || '未找到绑定账号';
          badges.appendChild(element('span', 'chip chip--neutral', pText));
        }
        if (!badges.children.length) badges.appendChild(element('span', 'chip chip--neutral', '默认'));
      }
      main.appendChild(badges);
      row.appendChild(main);
      const actions = element('div', 'management-row-actions');
      actions.appendChild(managementButton('编辑', () => openGroupDialog(rule.group)));
      actions.appendChild(managementButton('删除', () => {
        confirmManagement({
          title: '删除群聊例外？',
          message: `删除后 ${label.title} 将恢复全局默认策略。`,
          confirmLabel: '删除',
          destructive: true,
        }, () => saveGroup(rule.group, 'inherit', 'inherit', true));
      }, true));
      row.appendChild(actions);
      return row;
    }));
  }

  /* ==================== 云端核对抽屉 ==================== */
  function showCloudCheck(result) {
    lastCloudResult = result;
    const drawer = $('cloud-drawer');
    const rows = $('cloud-findings');
    const details = Array.isArray(result.incomplete_details) ? result.incomplete_details : [];
    const incompleteTexts = details.length
      ? details.map((item) => {
        const name = formatKeyDisplay(item.key_label, item.key_alias);
        const reason = hasOwn(INCOMPLETE_REASON_LABELS, item.reason) ? INCOMPLETE_REASON_LABELS[item.reason] : '';
        return reason ? `${name}（${reason}）` : name;
      })
      : (Array.isArray(result.incomplete_keys) ? result.incomplete_keys : []);
    const incomplete = incompleteTexts.length ? ` · ${incompleteTexts.join('、')} 未完成` : '';
    const findings = Array.isArray(result.findings) ? result.findings : [];
    const hasAlert = findings.length > 0 || incompleteTexts.length > 0;
    if (drawer) {
      drawer.hidden = false;
      drawer.className = hasAlert ? 'cloud-drawer cloud-drawer--alert' : 'cloud-drawer';
    }
    text($('cloud-summary'), `${findings.length ? `发现 ${findings.length} 项差异` : '云端状态一致'}${incomplete}`);
    if (!rows) return;
    rows.hidden = !findings.length;
    rows.replaceChildren(...findings.map((finding) => {
      const row = element('li');
      const main = element('div', 'management-row-main');
      const badgeCls = hasOwn(CLOUD_CHIP_CLASSES, finding.kind) ? CLOUD_CHIP_CLASSES[finding.kind] : 'chip chip--neutral';
      main.appendChild(element('span', badgeCls, hasOwn(CLOUD_LABELS, finding.kind) ? CLOUD_LABELS[finding.kind] : '异常'));
      const keyDisplay = formatKeyDisplay(finding.key_label, finding.key_alias);
      if (keyDisplay !== '—') main.appendChild(element('span', 'muted', keyDisplay));
      if (finding.session) {
        const parsed = parseSessionIdentity(finding.session);
        const sessionSpan = element('span', '', parsed.platform ? `${parsed.title} (${parsed.platform})` : parsed.title);
        sessionSpan.setAttribute('title', finding.session);
        main.appendChild(sessionSpan);
      }
      if (finding.sandbox_id) main.appendChild(element('span', 'mono muted', finding.sandbox_id));
      if (finding.cloud_state && hasOwn(STATUS_LABELS, finding.cloud_state)) {
        main.appendChild(element('span', 'chip chip--neutral', `云端 ${STATUS_LABELS[finding.cloud_state]}`));
      }
      if (finding.kind === 'key_missing') main.appendChild(element('span', 'muted', '需恢复原 Key'));
      row.appendChild(main);

      if (finding.finding_ref) {
        const orphan = finding.kind === 'orphan';
        const isCleanup = finding.kind === 'expired' || finding.kind === 'unconfirmed_missing';
        const label = orphan ? '销毁' : isCleanup ? '清理记录' : '同步状态';
        const targetDisplay = finding.sandbox_id || (finding.session ? parseSessionIdentity(finding.session).title : '目标记录');
        const actions = element('div', 'management-row-actions');
        actions.appendChild(managementButton(label, () => {
          confirmManagement({
            title: orphan ? '销毁未绑定沙箱？' : `${label}？`,
            message: orphan
              ? '销毁后无法恢复，提交前将再次复核归属。'
              : isCleanup
                ? '将清理该失效记录并释放槽位。'
                : '按云端最新状态同步本地记录。',
            meta: [
              {label: '目标', value: targetDisplay, mono: Boolean(finding.sandbox_id)},
              {label: '所属 Key', value: keyDisplay !== '—' ? keyDisplay : ''},
              {label: '云端状态', value: finding.cloud_state && hasOwn(STATUS_LABELS, finding.cloud_state) ? STATUS_LABELS[finding.cloud_state] : ''},
            ],
            confirmLabel: orphan ? '确认销毁' : `确认${label}`,
            destructive: orphan,
          }, () => {
            void manage(
              'cloud',
              {action: 'cloud_repair', finding_ref: finding.finding_ref, confirm: true},
              () => {
                result.findings = result.findings.filter((item) => item !== finding);
                showCloudCheck(result);
                showToast('已处理', 'success');
              },
              {
                updateSnapshot: true,
                onError: (error) => {
                  if (error && error.code === 'cloud_stale_target' && lastCloudResult === result) {
                    result.findings = result.findings.map((item) => ({...item, finding_ref: ''}));
                    showCloudCheck(result);
                  }
                },
              },
            );
          });
        }, orphan));
        row.appendChild(actions);
      }
      return row;
    }));
  }

  function exportDiagnostics(report) {
    const serialized = JSON.stringify(report, null, 2);
    try {
      if (typeof window.Blob === 'function' && window.URL && typeof window.URL.createObjectURL === 'function' && document.body) {
        const file = new window.Blob([serialized], {type: 'application/json'});
        const url = window.URL.createObjectURL(file);
        const link = element('a');
        link.href = url;
        link.download = 'e2b-sandbox-diagnostics.json';
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(() => window.URL.revokeObjectURL(url), 5000);
        showToast('已导出诊断 JSON', 'success');
        return;
      }
      throw new Error('download unavailable');
    } catch {
      const nav = window.navigator;
      if (nav && nav.clipboard && typeof nav.clipboard.writeText === 'function') {
        nav.clipboard.writeText(serialized).then(
          () => showToast('已复制诊断 JSON', 'success'),
          () => showToast('导出失败', 'error'),
        );
      } else {
        showToast('导出失败', 'error');
      }
    }
  }

  /* ==================== 沙箱实例列表（Tab 2） ==================== */
  function getPageSize() {
    const raw = dom.pageSize ? Number(dom.pageSize.value) : 20;
    return VALID_PAGE_SIZES.includes(raw) ? raw : 20;
  }

  function matchesFilter(session, query, filter, providerFilter = 'all') {
    if (providerFilter && providerFilter !== 'all') {
      const pid = typeof session.provider_id === 'string' && session.provider_id ? session.provider_id : 'e2b';
      if (pid !== providerFilter) return false;
    }
    const labelText = typeof session.session_label === 'string' ? session.session_label : '';
    const parsed = parseSessionIdentity(labelText);
    const sandboxText = typeof session.sandbox_id === 'string' ? session.sandbox_id : '';
    const aliasText = typeof session.key_alias === 'string' ? session.key_alias : '';
    const keyText = typeof session.key_label === 'string' ? session.key_label : '';
    const provText = typeof session.provider_name === 'string' ? session.provider_name : (session.provider_id || '');
    const haystack = (session.account_alias || '').toLocaleLowerCase('zh-CN') + '\n' + `${labelText}\n${parsed.title}\n${parsed.platform}\n${sandboxText}\n${keyText}\n${aliasText}\n${provText}`.toLocaleLowerCase('zh-CN');
    if (query && !haystack.includes(query)) return false;
    if (filter === 'busy') return session.busy === true;
    if (filter === 'pending') return !['running', 'paused', 'idle'].includes(session.status);
    if (filter === 'starting') return session.status === 'starting';
    if (filter === 'unknown') return !['running', 'paused', 'idle'].includes(session.status) && session.status !== 'starting';
    return filter === 'all' || session.status === filter;
  }

  function sortSessions(sessions, sortKey) {
    const numOrZero = (v) => (isFiniteNum(v) ? v : 0);
    const refStr = (s) => (typeof s.session_ref === 'string' ? s.session_ref : '');
    const copy = Array.from(sessions);
    copy.sort((a, b) => {
      let diff = 0;
      if (sortKey === 'last_active_asc') diff = numOrZero(a.last_active) - numOrZero(b.last_active);
      else if (sortKey === 'created_at_desc') diff = numOrZero(b.created_at) - numOrZero(a.created_at);
      else if (sortKey === 'created_at_asc') diff = numOrZero(a.created_at) - numOrZero(b.created_at);
      else diff = numOrZero(b.last_active) - numOrZero(a.last_active);
      return diff !== 0 ? diff : refStr(a).localeCompare(refStr(b));
    });
    return copy;
  }

  let sessionPage = null;
  function getSessionPage() {
    if (!sessionPage && window.E2BSessionPage && $('session-detail')) {
      sessionPage = window.E2BSessionPage.createController({
        $, element, text, parseSessionIdentity, formatRelativeTime, formatLocalTime, formatDuration,
        formatKeyDisplay, historyKey, displayNumber, copySandboxId, openConfirmation, safeFailure,
        closeDialog: closeTopLayer,
        fetchHistory: (body) => {
          if (!client || disposed || actionBusy) return Promise.reject(new Error('panel unavailable'));
          return client.act(body);
        },
        statusLabels: STATUS_LABELS, blockedLabels: BLOCKED_LABELS, executionLabels: EXECUTION_LABELS,
        isActionBusy: () => disposed || actionBusy,
      });
    }
    return sessionPage;
  }

  function renderSessions() {
    if (!snapshot) return;
    relativeTimeNodes.length = 0;
    lifespanNodes.length = 0;
    const query = dom.search ? dom.search.value.trim().toLocaleLowerCase('zh-CN') : '';
    const filter = dom.filter ? dom.filter.value : 'all';
    const providerFilter = dom.providerFilter ? dom.providerFilter.value : 'all';
    const sortKey = dom.sort ? dom.sort.value : 'last_active_desc';
    const pageSize = getPageSize();

    const allSessions = snapshot.sessions.filter((session) => session && typeof session === 'object');
    if (dom.providerFilter) {
      const provOpts = [['all', '全部云商']];
      const seenPids = new Set();
      const hasLegacy = Array.isArray(snapshot.keys) && snapshot.keys.length > 0;
      (Array.isArray(snapshot.providers) ? snapshot.providers : []).forEach((p) => {
        const added = Number(p.account_count) > 0 || (p.provider_id === 'e2b' && hasLegacy);
        if (p && p.provider_id && added && !seenPids.has(p.provider_id)) {
          seenPids.add(p.provider_id);
          provOpts.push([p.provider_id, p.display_name || p.provider_id]);
        }
      });
      allSessions.forEach((s) => {
        const pid = typeof s.provider_id === 'string' && s.provider_id ? s.provider_id : 'e2b';
        if (!seenPids.has(pid)) {
          seenPids.add(pid);
          provOpts.push([pid, s.provider_name || pid]);
        }
      });
      const prev = dom.providerFilter.value || 'all';
      dom.providerFilter.replaceChildren(...provOpts.map(([val, lbl]) => {
        const o = element('option', '', lbl);
        o.value = val;
        return o;
      }));
      dom.providerFilter.value = provOpts.some(([val]) => val === prev) ? prev : 'all';
      dom.providerFilter.hidden = seenPids.size <= 1;
    }
    const activeProviderFilter = dom.providerFilter ? dom.providerFilter.value : providerFilter;
    const account = snapshot.accounts?.find(a => a.account_id === accountFilter);
    if (!account) accountFilter = '';
    const clearAccount = $('session-account-reset');
    if (clearAccount) {
      clearAccount.hidden = !account;
      clearAccount.textContent = account ? '账号 · ' + account.alias + '  ×' : '';
    }
    const filtered = allSessions.filter((session) => {
      const id = session.account_id || ((session.provider_id || 'e2b') === 'e2b' ? 'e2b_legacy' : '');
      return (!accountFilter || id === accountFilter) && matchesFilter(session, query, filter, activeProviderFilter);
    });
    const sorted = sortSessions(filtered, sortKey);

    const pageCount = Math.max(1, Math.ceil(sorted.length / pageSize));
    pageIndex = Math.min(pageIndex, pageCount - 1);
    const start = pageIndex * pageSize;
    const visible = sorted.slice(start, start + pageSize);

    const retentionSeconds = isFiniteNum(snapshot.capacity.paused_retention_hours)
      ? snapshot.capacity.paused_retention_hours * 3600 : 12 * 3600;

    const fragment = document.createDocumentFragment();
    const page = getSessionPage();
    visible.forEach((session) => fragment.appendChild(page
      ? page.row(session, (node, ts) => relativeTimeNodes.push({node, ts}))
      : sessionRow(session, retentionSeconds)));
    page?.sync(snapshot, retentionSeconds);
    if (dom.list) dom.list.replaceChildren(fragment);

    const hasRows = visible.length > 0;
    if (dom.tableWrap) dom.tableWrap.hidden = !hasRows;
    if (dom.empty) {
      dom.empty.hidden = hasRows;
      if (!hasRows) {
        const hasFilters = Boolean(query || accountFilter || filter !== 'all' || activeProviderFilter !== 'all');
        text(dom.emptyTitle, hasFilters ? '无匹配实例' : '暂无云沙箱实例');
        if (dom.resetFilters) dom.resetFilters.hidden = !hasFilters;
      }
    }

    text($('session-summary'), sorted.length === allSessions.length
      ? `共 ${allSessions.length} 台`
      : `匹配 ${sorted.length} / ${allSessions.length} 台`);
    const rangeStart = sorted.length ? start + 1 : 0;
    const rangeEnd = start + visible.length;
    text(dom.pageSummary, sorted.length ? `${rangeStart}–${rangeEnd}` : '');
    text(dom.page, `${pageIndex + 1} / ${pageCount}`);
    if (dom.previous) dom.previous.disabled = pageIndex === 0;
    if (dom.next) dom.next.disabled = pageIndex >= pageCount - 1;
    updateRelativeTimes();
  }

  function sessionRow(session, retentionSeconds) {
    const tr = element('tr', 'session-row');

    // 列 1：来源与沙箱 ID
    const tdIdentity = element('td', 'col-identity');
    const idBox = element('div', 'cell-identity');
    const parsed = parseSessionIdentity(session.session_label);
    const avatar = element('span', parsed.isGroup ? 'origin-avatar origin-avatar--group' : 'origin-avatar');
    avatar.appendChild(cloneIcon(parsed.isGroup ? 'tpl-icon-group' : 'tpl-icon-user'));
    idBox.appendChild(avatar);

    const idStack = element('div', 'identity-stack');
    const headline = element('div', 'identity-headline');
    const labelNode = element('span', 'session-label', parsed.title);
    if (parsed.raw) labelNode.setAttribute('title', parsed.raw);
    headline.appendChild(labelNode);
    if (parsed.platform) headline.appendChild(element('span', 'platform-tag', parsed.platform));
    idStack.appendChild(headline);

    const rawSandbox = typeof session.sandbox_id === 'string' ? session.sandbox_id.trim() : '';
    const sandboxText = rawSandbox || (typeof session.sandbox_id === 'string' ? 'ID 待确认' : '—');
    const sandboxLine = element('div', 'sandbox-line');
    const sandboxNode = element('span', 'sandbox-id mono', sandboxText);
    if (rawSandbox) sandboxNode.setAttribute('title', rawSandbox);
    sandboxLine.appendChild(sandboxNode);
    if (rawSandbox) {
      const copyBtn = element('button', 'copy-id-btn');
      copyBtn.type = 'button';
      copyBtn.setAttribute('aria-label', '复制沙箱 ID');
      copyBtn.setAttribute('title', '复制沙箱 ID');
      copyBtn.appendChild(cloneIcon('tpl-icon-copy'));
      copyBtn.addEventListener('click', () => copySandboxId(rawSandbox));
      sandboxLine.appendChild(copyBtn);
    }
    idStack.appendChild(sandboxLine);
    idBox.appendChild(idStack);
    tdIdentity.appendChild(idBox);
    tr.appendChild(tdIdentity);

    // 列 2：运行状态
    const tdStatus = element('td', 'col-status');
    const statusWrap = element('div', 'cell-status');
    const status = typeof session.status === 'string' && hasOwn(STATUS_LABELS, session.status) ? session.status : 'unknown';
    const chipClass = status === 'running' ? 'chip chip--running'
      : status === 'paused' ? 'chip chip--paused'
        : status === 'starting' ? 'chip chip--primary' : 'chip chip--neutral';
    const badge = element('span', chipClass);
    badge.appendChild(element('i', `dot dot--${status}`));
    badge.appendChild(element('span', '', STATUS_LABELS[status]));
    statusWrap.appendChild(badge);
    if (session.busy === true) statusWrap.appendChild(element('span', 'chip chip--primary', '执行中'));
    if (session.owner_known === false) statusWrap.appendChild(element('span', 'chip chip--danger', 'Key 缺失'));
    if (session.legacy_scope === true) {
      const legacyChip = element('span', 'chip chip--neutral', '旧作用域');
      legacyChip.setAttribute('title', '隔离策略已变更，新对话不再复用');
      statusWrap.appendChild(legacyChip);
    }
    tdStatus.appendChild(statusWrap);
    tr.appendChild(tdStatus);

    // 列 3：云商、Key 与模板
    const tdKey = element('td', 'col-key');
    const keyStack = element('div', 'cell-meta-stack');
    const keyDisplay = formatKeyDisplay(session.key_label, session.key_alias);
    const providerTag = session.provider_name || session.provider_id || '';
    keyStack.appendChild(element('span', 'cell-primary', providerTag ? `${providerTag} · ${keyDisplay}` : keyDisplay));
    const rawTemplate = typeof session.template === 'string' ? session.template.trim() : '';
    keyStack.appendChild(element('span', 'cell-secondary mono', rawTemplate || '默认环境'));
    tdKey.appendChild(keyStack);
    tr.appendChild(tdKey);

    // 列 4：活跃度与休眠寿命
    const nowMs = Date.now();
    const tdTime = element('td', 'col-time');
    const timeStack = element('div', 'cell-meta-stack');
    const activeRel = element('span', 'cell-primary mono', formatRelativeTime(session.last_active, nowMs));
    const activeExact = formatLocalTime(session.last_active);
    if (activeExact !== '—') activeRel.setAttribute('title', `最后活跃 ${activeExact}`);
    relativeTimeNodes.push({node: activeRel, ts: session.last_active});
    timeStack.appendChild(activeRel);

    const createdNode = element('span', 'cell-secondary mono', `创建 ${formatCompactTime(session.created_at, nowMs)}`);
    timeStack.appendChild(createdNode);

    const since = status === 'idle' ? session.idle_at : session.paused_at;
    if ((status === 'paused' || status === 'idle') && isFiniteNum(since) && since > 0 && retentionSeconds > 0) {
      const lifeBox = element('div', 'lifespan-box');
      const lifeLabel = element('span', 'lifespan-label mono');
      const lifeTrack = element('div', 'lifespan-track');
      const lifeFill = element('div', 'lifespan-fill');
      lifeTrack.appendChild(lifeFill);
      lifeBox.appendChild(lifeLabel);
      lifeBox.appendChild(lifeTrack);
      lifespanNodes.push({label: lifeLabel, fill: lifeFill, pausedAt: since, retentionSeconds});
      timeStack.appendChild(lifeBox);
    }
    tdTime.appendChild(timeStack);
    tr.appendChild(tdTime);

    // 列 5：文件往来
    const tdFiles = element('td', 'col-files');
    const filesWrap = element('div', 'cell-files mono');
    const hasPending = isFiniteNum(session.pending_files);
    const hasUploaded = isFiniteNum(session.uploaded_files);
    const pendingCount = hasPending ? session.pending_files : 0;
    const uploadedCount = hasUploaded ? session.uploaded_files : 0;
    const outCount = isFiniteNum(session.generated_files) ? session.generated_files : 0;

    let inLabel = '↑ 附件 —';
    if (hasPending || hasUploaded) {
      inLabel = pendingCount > 0 ? `↑ 入箱 ${uploadedCount} (+${pendingCount})` : `↑ 入箱 ${uploadedCount}`;
    }
    const inPill = element('span', (pendingCount + uploadedCount) > 0 ? 'file-pill file-pill--in-active' : 'file-pill', inLabel);
    const outPill = element('span', outCount > 0 ? 'file-pill file-pill--out-active' : 'file-pill', `↓ 产物 ${displayNumber(session.generated_files)}`);
    filesWrap.appendChild(inPill);
    filesWrap.appendChild(outPill);
    tdFiles.appendChild(filesWrap);
    tr.appendChild(tdFiles);

    // 列 6：休眠与销毁（保持 .cell-actions > .action-row 契约）
    const tdActions = element('td', 'col-actions');
    const actionBox = element('div', 'cell-actions');
    const actionRow = element('div', 'action-row');
    const ownerMissing = session.owner_known === false;
    const canPause = session.can_pause === true && !ownerMissing;
    const canKill = session.can_kill === true && !ownerMissing;

    const pauseBtn = element('button', 'btn btn--tonal btn--sm', session.automatic_standby ? '释放名额' : '休眠');
    pauseBtn.type = 'button';
    pauseBtn.disabled = !canPause || actionBusy;
    pauseBtn.addEventListener('click', () => openConfirmation(session, 'pause'));
    actionRow.appendChild(pauseBtn);

    const killBtn = element('button', 'btn btn--tonal-danger btn--sm', '销毁');
    killBtn.type = 'button';
    killBtn.disabled = !canKill || actionBusy;
    killBtn.addEventListener('click', () => openConfirmation(session, 'kill'));
    actionRow.appendChild(killBtn);
    actionBox.appendChild(actionRow);

    const blockedKey = typeof session.blocked_reason === 'string' ? session.blocked_reason : '';
    const reason = ownerMissing && !hasOwn(BLOCKED_LABELS, blockedKey)
      ? BLOCKED_LABELS.owner_missing
      : hasOwn(BLOCKED_LABELS, blockedKey) ? BLOCKED_LABELS[blockedKey] : '';
    if (reason) actionBox.appendChild(element('span', 'blocked-hint', reason));

    tdActions.appendChild(actionBox);
    tr.appendChild(tdActions);
    return tr;
  }

  /* ==================== Key 池（Tab 4） ==================== */
  function renderKeys(limitMismatch = false) {
    keyCountdowns.length = 0;
    const validKeys = snapshot.keys.filter((key) => key && typeof key === 'object');
    const availableCount = validKeys.filter((key) => key.available !== false && number(key.cooldown_seconds) <= 0).length;
    const cooldownCount = validKeys.filter((key) => isFiniteNum(key.cooldown_seconds) && key.cooldown_seconds > 0).length;

    text($('key-count'), validKeys.length ? `${availableCount} / ${validKeys.length} 可用` : '0 把');
    if (dom.tabKeysDot) {
      const insights = getInsights();
      const issues = insights && typeof insights.computeHealthIssues === 'function'
        ? insights.computeHealthIssues(snapshot, {limitMismatch})
        : [];
      const hasKeyError = Array.isArray(issues)
        && issues.some((item) => item && (item.id === 'no_keys' || item.id === 'keys_unavailable'));
      const cooling = snapshot.accounts?.some((a) => a.effective_status === 'cooldown');
      dom.tabKeysDot.hidden = !cooling && cooldownCount === 0 && !hasKeyError && (Boolean(snapshot.accounts?.length) || !validKeys.length || availableCount > 0);
    }

    if (!dom.keys) return;
    const activePeakKeys = new Set();
    const fragment = document.createDocumentFragment();
    validKeys.forEach((key) => {
      const label = safeLabel(key.label);
      const peakKey = (typeof key.key_ref === 'string' && key.key_ref) ? key.key_ref : label;
      activePeakKeys.add(peakKey);
      const validCooldown = isFiniteNum(key.cooldown_seconds);
      const initialRemaining = number(key.cooldown_seconds);

      if (validCooldown && initialRemaining > 0) {
        const defaultPeak = initialRemaining > 60 ? 300 : 60;
        const prevPeak = keyCooldownPeaks[peakKey] || 0;
        keyCooldownPeaks[peakKey] = Math.max(prevPeak, defaultPeak, initialRemaining);
      } else {
        delete keyCooldownPeaks[peakKey];
      }

      const item = element(
        'div',
        key.retired === true ? 'key-item key-item--retired'
          : (initialRemaining > 0 ? 'key-item key-item--cooldown' : 'key-item key-item--ready'),
      );

      const top = element('div', 'key-item-top');
      const titleWrap = element('div', 'key-title-wrap');
      const iconWrap = element('span', 'key-icon');
      iconWrap.appendChild(cloneIcon('tpl-icon-key'));
      titleWrap.appendChild(iconWrap);
      titleWrap.appendChild(element('span', 'key-name', label));
      if (typeof key.alias === 'string' && key.alias.trim()) {
        const aliasBadge = element('span', 'key-alias', key.alias.trim());
        aliasBadge.setAttribute('title', key.alias.trim());
        titleWrap.appendChild(aliasBadge);
      }
      top.appendChild(titleWrap);
      const stateBadge = element('span', 'chip chip--neutral');
      top.appendChild(stateBadge);
      item.appendChild(top);

      const bottom = element('div', 'key-item-bottom');
      bottom.appendChild(element('span', '', `绑定 ${displayNumber(key.bound_sessions)} 台`));
      const countdown = element('span', 'mono');
      bottom.appendChild(countdown);
      item.appendChild(bottom);

      let cooldownFill = null;
      if (validCooldown && initialRemaining > 0) {
        const bar = element('div', 'key-cooldown-bar');
        cooldownFill = element('div', 'key-cooldown-fill');
        bar.appendChild(cooldownFill);
        item.appendChild(bar);
      }

      if (key.key_ref) {
        const controls = element('div', 'key-controls');
        const toggleBtn = managementButton(key.retired ? '恢复轮询' : '停止分配', () => {
          void manage(
            'write',
            {action: 'set_key', key_ref: key.key_ref, retired: !key.retired},
            () => showToast(key.retired ? '已恢复轮询' : '已停止分配新沙箱', 'success'),
            {updateSnapshot: true, button: toggleBtn},
          );
        });
        toggleBtn.disabled = busyScopes.write || actionBusy;
        controls.appendChild(toggleBtn);
        const notes = element('div', 'management-controls');
        if (key.pending_creations) notes.appendChild(element('span', 'chip chip--paused', `${key.pending_creations} 待确认`));
        if (key.can_remove) notes.appendChild(element('span', 'chip chip--neutral', '可移除'));
        else if (!key.bound_sessions && !key.pending_creations) {
          notes.appendChild(element('span', 'chip chip--neutral', '云端未确认清空'));
        }
        if (notes.children.length) controls.appendChild(notes);
        item.appendChild(controls);
      }

      keyCountdowns.push({
        card: item,
        badge: stateBadge,
        countdown,
        fill: cooldownFill,
        valid: validCooldown,
        initialTotal: keyCooldownPeaks[peakKey] || Math.max(60, initialRemaining),
        remaining: initialRemaining,
        availableFlag: key.available !== false,
        retired: key.retired === true,
      });
      fragment.appendChild(item);
    });

    Object.keys(keyCooldownPeaks).forEach((k) => {
      if (!activePeakKeys.has(k)) delete keyCooldownPeaks[k];
    });
    if (!validKeys.length) fragment.appendChild(element('p', 'muted small', '未配置 API Key'));
    if (dom.keys) dom.keys.replaceChildren(fragment);
    updateDynamicTicks();
  }

  /* ==================== 实时计时更新 ==================== */
  function updateRelativeTimes() {
    sessionPage?.tick();
    const nowMs = Date.now();
    relativeTimeNodes.forEach((item) => text(item.node, formatRelativeTime(item.ts, nowMs)));
    lifespanNodes.forEach((item) => {
      const elapsed = Math.max(0, (nowMs / 1000) - item.pausedAt);
      const remainSec = Math.max(0, Math.ceil(item.retentionSeconds - elapsed));
      const ratio = Math.max(0, Math.min(100, Math.round((remainSec / item.retentionSeconds) * 100)));
      if (item.fill && item.fill.style) item.fill.style.width = `${ratio}%`;
      const warn = remainSec < 3600;
      item.label.className = warn ? 'lifespan-label lifespan-label--warn mono' : 'lifespan-label mono';
      item.fill.className = warn ? 'lifespan-fill lifespan-fill--warn' : 'lifespan-fill';
      text(item.label, remainSec <= 0 ? '待回收' : `剩 ${formatDuration(remainSec)}`);
    });
  }

  function updateDynamicTicks() {
    const nowMs = Date.now();
    const elapsedSec = snapshotReceivedAt > 0 ? Math.max(0, (nowMs - snapshotReceivedAt) / 1000) : 0;
    text(dom.uptime, baseUptimeSeconds !== null ? formatDuration(baseUptimeSeconds + Math.floor(elapsedSec)) : '—');

    keyCountdowns.forEach((item) => {
      const remaining = Math.max(0, Math.ceil(item.remaining - elapsedSec));
      if (item.retired) {
        item.card.className = 'key-item key-item--retired';
        item.badge.className = 'chip chip--neutral';
        text(item.badge, '停止分配');
        item.countdown.className = remaining > 0 ? 'mono key-cooldown' : 'mono key-retired';
        text(item.countdown, remaining > 0 ? `冷却 ${formatDuration(remaining)}` : '已停用');
        if (item.fill && item.fill.style) item.fill.style.width = `${Math.max(0, Math.min(100, Math.round((remaining / item.initialTotal) * 100)))}%`;
        return;
      }
      if (!item.valid) {
        item.badge.className = 'chip chip--neutral';
        text(item.badge, item.availableFlag ? '未知' : '不可用');
        item.countdown.className = 'mono key-unavailable';
        text(item.countdown, '—');
        return;
      }
      if (remaining > 0) {
        item.card.className = 'key-item key-item--cooldown';
        item.badge.className = 'chip chip--paused';
        text(item.badge, '冷却中');
        item.countdown.className = 'mono key-cooldown';
        const mm = String(Math.floor(remaining / 60)).padStart(2, '0');
        const ss = String(remaining % 60).padStart(2, '0');
        text(item.countdown, `剩余 ${mm}:${ss}`);
        if (item.fill && item.fill.style) item.fill.style.width = `${Math.max(0, Math.min(100, Math.round((remaining / item.initialTotal) * 100)))}%`;
      } else if (item.remaining > 0) {
        item.card.className = 'key-item';
        item.badge.className = 'chip chip--neutral';
        text(item.badge, '待刷新');
        item.countdown.className = 'mono';
        text(item.countdown, '冷却结束');
        if (item.fill && item.fill.style) item.fill.style.width = '0%';
      } else if (!item.availableFlag) {
        item.card.className = 'key-item';
        item.badge.className = 'chip chip--neutral';
        text(item.badge, '不可用');
        item.countdown.className = 'mono key-unavailable';
        text(item.countdown, '不可分配');
      } else {
        item.card.className = 'key-item key-item--ready';
        item.badge.className = 'chip chip--running';
        text(item.badge, '可轮询');
        item.countdown.className = 'mono key-ready';
        text(item.countdown, '正常');
      }
    });
    updateRelativeTimes();
  }

  function stopTicker() {
    window.clearInterval(tickTimer);
    tickTimer = null;
  }

  function startTicker() {
    stopTicker();
    updateDynamicTicks();
    if (!disposed && !document.hidden) tickTimer = window.setInterval(updateDynamicTicks, TICK_MS);
  }

  /* ==================== 休眠 / 销毁二次确认 ==================== */
  function confirmationLabel(session, action) {
    if (action === 'kill') return '永久销毁';
    return session.automatic_standby ? '确认释放' : '确认休眠';
  }

  function openConfirmation(session, action) {
    if (disposed || actionBusy || isAnyDialogOpen()) return;
    if (!session || session.owner_known === false) return;
    if (session[action === 'pause' ? 'can_pause' : 'can_kill'] !== true) return;
    if (typeof session.session_ref !== 'string' || !session.session_ref
        || typeof session.sandbox_id !== 'string' || !session.sandbox_id
        || typeof session.version !== 'string' || !session.version) return;
    if (!dom.dialog || typeof dom.dialog.showModal !== 'function') {
      setNotice('当前浏览器不支持原生确认框，已禁用管理操作。', 'error', false);
      invalidateActions();
      return;
    }

    hideToast();
    stopPolling();
    cancelRead();
    lastFocusedElement = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    pendingTarget = Object.freeze({session: {...session}, action});

    const parsed = parseSessionIdentity(session.session_label);
    const displayOrigin = parsed.platform ? `${parsed.title}（${parsed.platform}）` : parsed.title;

    const managed = session.automatic_standby === true;
    text($('confirm-title'), action === 'kill' ? '永久销毁云沙箱？' : managed ? '释放本地名额？' : '休眠云沙箱？');
    text($('pause-ack-text'), managed ? '确认释放' : '确认休眠');
    text($('confirm-description'), action === 'kill'
      ? '销毁后不可恢复，沙箱内文件与变量将清除。'
      : managed ? '释放插件的并发名额。云端自动待机，实际计费以供应商为准。'
        : '暂停后释放名额，状态保留至到期。');
    text($('confirm-session'), displayOrigin);
    text($('confirm-sandbox'), safeLabel(session.sandbox_id));
    text($('confirm-key'), [session.provider_name, session.account_alias,
      formatKeyDisplay(session.key_label, session.key_alias)].filter(Boolean).join(' · '));

    if ($('pause-ack-label')) $('pause-ack-label').hidden = action !== 'pause';
    if ($('kill-input-label')) $('kill-input-label').hidden = action !== 'kill';
    if (dom.pauseAck) dom.pauseAck.checked = false;
    if (dom.killId) dom.killId.value = '';
    if (dom.feedback) dom.feedback.textContent = '';

    dom.confirm.className = action === 'kill' ? 'btn btn--flat-danger btn--pill' : 'btn btn--flat btn--pill';
    text(dom.confirm, confirmationLabel(session, action));
    dom.confirm.disabled = true;
    dom.cancel.disabled = false;
    updateConfirmation();

    dom.dialog.showModal();
    updatePollLabel();
    if (action === 'kill') {
      if (dom.killId) dom.killId.focus();
      else if (dom.cancel) dom.cancel.focus();
    } else if (dom.pauseAck) {
      dom.pauseAck.focus();
    }
  }

  function updateConfirmation() {
    if (!pendingTarget || actionBusy || !dom.confirm) return;
    if (pendingTarget.action === 'kill') {
      const expected = pendingTarget.session.sandbox_id;
      const typed = dom.killId ? dom.killId.value : '';
      dom.confirm.disabled = !dom.killId || dom.killId.value !== pendingTarget.session.sandbox_id;
      if (dom.killMatchHint) {
        if (!typed) {
          dom.killMatchHint.className = 'kill-match-hint mono';
          text(dom.killMatchHint, '');
        } else if (typed === expected) {
          dom.killMatchHint.className = 'kill-match-hint kill-match-hint--ok mono';
          text(dom.killMatchHint, '✓ 一致');
        } else if (expected.startsWith(typed)) {
          dom.killMatchHint.className = 'kill-match-hint mono';
          text(dom.killMatchHint, `${typed.length} / ${expected.length}`);
        } else {
          dom.killMatchHint.className = 'kill-match-hint kill-match-hint--mismatch mono';
          text(dom.killMatchHint, '✕ 不一致');
        }
      }
    } else {
      dom.confirm.disabled = !dom.pauseAck.checked;
    }
  }

  function closeConfirmation() {
    if (actionBusy) return;
    pendingTarget = null;
    if (dom.dialog && dom.dialog.open && typeof dom.dialog.close === 'function') {
      dom.dialog.close();
      dom.dialog.returnValue = '';
    }
    restoreFocus();
    schedulePoll();
  }

  async function performAction() {
    if (disposed || !pendingTarget || actionBusy || !dom.confirm || dom.confirm.disabled) return;
    const {session, action} = pendingTarget;
    actionBusy = true;
    stopPolling();
    cancelRead();

    dom.confirm.disabled = true;
    dom.cancel.disabled = true;
    if (dom.refresh) dom.refresh.disabled = true;
    if (dom.killId) dom.killId.disabled = true;
    if (dom.fillKillId) dom.fillKillId.disabled = true;
    if (dom.pauseAck) dom.pauseAck.disabled = true;
    text(dom.confirm, '执行中…');
    text(dom.feedback, '正在提交…');
    renderSessions();
    updatePollLabel();

    let success = false;
    let message = '';
    try {
      const result = await client.act({
        action,
        session_ref: session.session_ref,
        expected_sandbox_id: session.sandbox_id,
        expected_version: session.version,
        confirm: true,
      });
      if (!result || result.action !== action || result.sandbox_id !== session.sandbox_id
          || !['paused', 'idle', 'already_missing', 'killed'].includes(result.outcome)) {
        throw new Error('invalid result');
      }
      success = true;
      message = result.outcome === 'killed' ? '云沙箱已销毁'
        : result.outcome === 'idle' ? '已释放本地名额'
        : result.outcome === 'paused' ? '云沙箱已休眠' : '记录已清理';
    } catch (error) {
      message = safeFailure(error);
    } finally {
      actionBusy = false;
      pendingTarget = null;
      if (dom.killId) dom.killId.disabled = false;
      if (dom.fillKillId) dom.fillKillId.disabled = false;
      if (dom.pauseAck) dom.pauseAck.disabled = false;
      dom.cancel.disabled = false;
      if (dom.refresh) dom.refresh.disabled = false;
      text(dom.confirm, confirmationLabel(session, action));
      if (dom.dialog && dom.dialog.open && typeof dom.dialog.close === 'function') {
        dom.dialog.close();
        dom.dialog.returnValue = '';
      }
      if (!disposed) {
        invalidateActions();
        restoreFocus();
        if (success) showToast(message, 'success');
        else setNotice(message, 'error', true);
        if (!document.hidden) await refresh(true, false);
        schedulePoll();
      }
    }
  }

  /* ==================== 生命周期初始化与清理 ==================== */
  async function initialize() {
    applyThemeState();
    const sdk = window.AstrBotPluginView || window.AstrBotPluginPage;
    if (!sdk || typeof sdk.ready !== 'function' || !window.E2BPanelBridge || window.parent === window) {
      setNotice('请从 AstrBot WebUI 插件页面入口打开此控制台。', 'error', false);
      bridgeUnavailable = true;
      setLoadingState(false);
      return;
    }
    try {
      const context = await Promise.race([
        sdk.ready(),
        new Promise((_, reject) => {
          readyTimer = window.setTimeout(() => reject(new Error('ready timeout')), BRIDGE_READY_MS);
        }),
      ]);
      if (disposed) return;
      if (!context || context.pluginName !== 'astrbot_plugin_e2b_sandbox') throw new Error('wrong plugin');
      applyContextTheme(context);
      if (typeof sdk.onContext === 'function') {
        const maybeUnsub = sdk.onContext((nextContext) => {
          if (!disposed) applyContextTheme(nextContext);
        });
        if (typeof maybeUnsub === 'function') unsubscribeContext = maybeUnsub;
      }
      bridgeUnavailable = false;
      client = window.E2BPanelBridge.createClient(window, 30000);
      if (dom.refresh) dom.refresh.disabled = false;
      if (document.hidden) {
        setLoadingState(false);
        schedulePoll();
      } else {
        await refresh(true, false);
      }
    } catch (error) {
      if (disposed) return;
      const detail = window.E2BPanelBridge && error instanceof window.E2BPanelBridge.PanelClientError
        ? error.message : '无法连接宿主桥接，请登录后重试。';
      setNotice(detail, 'error', false);
      bridgeUnavailable = true;
      setLoadingState(false);
    } finally {
      window.clearTimeout(readyTimer);
      readyTimer = null;
    }
  }

  function destroy() {
    if (disposed) return;
    disposed = true;
    stopPolling();
    cancelRead();
    stopTicker();
    hideToast();
    hideTooltip();
    sessionPage?.destroy();
    window.clearTimeout(searchTimer);
    searchTimer = null;
    window.clearTimeout(readyTimer);
    readyTimer = null;
    if (resizeObserver && typeof resizeObserver.disconnect === 'function') {
      resizeObserver.disconnect();
      resizeObserver = null;
    }
    if (typeof unsubscribeContext === 'function') {
      unsubscribeContext();
      unsubscribeContext = null;
    }
    [dom.dialog, dom.groupDialog, dom.managementDialog].forEach((dlg) => {
      if (dlg && dlg.open && typeof dlg.close === 'function') {
        dlg.returnValue = '';
        dlg.close();
      }
    });
    if (client) {
      client.destroy();
      client = null;
    }
  }

  /* ==================== 事件绑定 ==================== */
  function setUsageWindow(nextWin) {
    const isWeek = nextWin === 'week';
    if ($('usage-window')) $('usage-window').value = isWeek ? 'week' : 'day';
    if ($('window-day')) {
      $('window-day').className = !isWeek ? 'seg-btn is-active' : 'seg-btn';
      $('window-day').setAttribute('aria-pressed', !isWeek ? 'true' : 'false');
    }
    if ($('window-week')) {
      $('window-week').className = isWeek ? 'seg-btn is-active' : 'seg-btn';
      $('window-week').setAttribute('aria-pressed', isWeek ? 'true' : 'false');
    }
    if (snapshot) renderMonitor();
  }

  function setTrendMetric(metric) {
    trendMetric = ['time', 'calls', 'latency'].includes(metric) ? metric : 'time';
    if ($('trend-time')) {
      $('trend-time').className = trendMetric === 'time' ? 'seg-btn is-active' : 'seg-btn';
      $('trend-time').setAttribute('aria-pressed', trendMetric === 'time' ? 'true' : 'false');
    }
    if ($('trend-calls')) {
      $('trend-calls').className = trendMetric === 'calls' ? 'seg-btn is-active' : 'seg-btn';
      $('trend-calls').setAttribute('aria-pressed', trendMetric === 'calls' ? 'true' : 'false');
    }
    if (snapshot) renderMonitor();
  }

  $('window-day')?.addEventListener('click', () => setUsageWindow('day'));
  $('window-week')?.addEventListener('click', () => setUsageWindow('week'));
  $('usage-window')?.addEventListener('change', () => setUsageWindow($('usage-window').value));
  $('trend-time')?.addEventListener('click', () => setTrendMetric('time'));
  $('trend-calls')?.addEventListener('click', () => setTrendMetric('calls'));
  $('trend-latency')?.addEventListener('click', () => setTrendMetric('latency'));
  $('setup-add')?.addEventListener('click', () => {
    switchTab('keys');
    $('provider-add-btn')?.click();
  });
  $('setup-groups')?.addEventListener('click', () => switchTab('groups', true));
  $('overview-open-services')?.addEventListener('click', () => switchTab('keys'));
  $('goto-sessions')?.addEventListener('click', () => switchTab('sessions'));
  $('goto-keys')?.addEventListener('click', () => switchTab('keys'));

  $('history-panel')?.addEventListener('toggle', () => {
    const isOpen = Boolean($('history-panel').open);
    text($('history-toggle-text'), isOpen ? '收起记录' : '展开记录');
    if (isOpen && snapshot) loadHistory(0);
  });
  $('history-result-pills')?.addEventListener('click', (event) => {
    const btn = event.target && typeof event.target.closest === 'function' ? event.target.closest('.seg-btn') : null;
    if (!btn) return;
    const val = btn.getAttribute('data-result') || '';
    if ($('history-result')) $('history-result').value = val;
    syncHistoryResultPills(val);
    loadHistory(0);
  });
  $('history-form')?.addEventListener('submit', (event) => { event.preventDefault(); loadHistory(0); });
  $('history-session')?.addEventListener('input', () => {
    $('history-session').removeAttribute('aria-invalid');
    updateHistoryResetVisibility();
  });
  $('history-key')?.addEventListener('change', () => { updateHistoryResetVisibility(); loadHistory(0); });
  $('history-result')?.addEventListener('change', () => {
    syncHistoryResultPills($('history-result').value);
    updateHistoryResetVisibility();
    loadHistory(0);
  });
  $('history-reset')?.addEventListener('click', () => {
    if ($('history-session')) {
      $('history-session').value = '';
      $('history-session').removeAttribute('aria-invalid');
    }
    if ($('history-key')) $('history-key').value = '';
    if ($('history-result')) $('history-result').value = '';
    syncHistoryResultPills('');
    updateHistoryResetVisibility();
    loadHistory(0);
  });
  $('history-prev')?.addEventListener('click', () => loadHistory(Math.max(0, historyPage - 1)));
  $('history-next')?.addEventListener('click', () => loadHistory(historyPage + 1));

  $('group-add-btn')?.addEventListener('click', () => openGroupDialog(''));
  $('group-dialog-close')?.addEventListener('click', closeGroupDialog);
  $('group-cancel')?.addEventListener('click', closeGroupDialog);
  $('group-dialog')?.addEventListener('cancel', (event) => { event.preventDefault(); closeGroupDialog(); });
  $('group-search')?.addEventListener('input', () => renderKnownGroups());
  $('group-known')?.addEventListener('change', () => { if (snapshot) fillGroupForm($('group-known').value); });
  $('group-platform')?.addEventListener('input', () => $('group-platform').removeAttribute('aria-invalid'));
  $('group-name')?.addEventListener('input', () => $('group-name').removeAttribute('aria-invalid'));
  $('group-scope-seg')?.addEventListener('click', (event) => {
    const btn = event.target?.closest?.('.seg-btn');
    if (!btn) return;
    const val = btn.getAttribute('data-val');
    if (val && $('group-scope')) {
      $('group-scope').value = val;
      syncGroupAdmissionVisibility();
      updateGroupEffectPreview();
    }
  });
  $('group-admission-seg')?.addEventListener('click', (event) => {
    const btn = event.target?.closest?.('.seg-btn');
    if (!btn) return;
    const val = btn.getAttribute('data-val');
    if (val && $('group-admission')) {
      $('group-admission').value = val;
      syncGroupSegs();
      updateGroupEffectPreview();
    }
  });
  $('group-scope')?.addEventListener('change', () => {
    syncGroupAdmissionVisibility();
    updateGroupEffectPreview();
  });
  $('group-admission')?.addEventListener('change', () => {
    syncGroupSegs();
    updateGroupEffectPreview();
  });
  $('group-provider-policy')?.addEventListener('change', () => {
    updateGroupCostWarning();
    updateGroupEffectPreview();
  });
  for (const id of ['group-name', 'group-platform']) $(id)?.addEventListener('input', updateGroupEffectPreview);
  $('group-form')?.addEventListener('submit', (event) => {
    event.preventDefault();
    const platform = $('group-platform') ? $('group-platform').value.trim() : '';
    const name = $('group-name') ? $('group-name').value.trim() : '';
    const policy = $('group-provider-policy') ? $('group-provider-policy').value : '';
    saveGroup(platform && name ? `${platform}:GroupMessage:${name}` : '', $('group-scope').value, $('group-admission').value, false, policy);
  });

  $('export-diagnostics')?.addEventListener('click', () => {
    void manage('diagnostics', {action: 'diagnostics'}, exportDiagnostics,
      {button: $('export-diagnostics'), labelNode: $('export-diagnostics-label'), busyLabel: '导出中…'});
  });
  $('cloud-dismiss')?.addEventListener('click', () => { if ($('cloud-drawer')) $('cloud-drawer').hidden = true; });
  $('cloud-check')?.addEventListener('click', async () => {
    if (!client || actionBusy || busyScopes.cloud) {
      if (busyScopes.cloud) showToast('正在核对云端…');
      return;
    }
    const drawer = $('cloud-drawer');
    if (drawer) { drawer.hidden = false; drawer.className = 'cloud-drawer'; }
    if ($('cloud-findings')) $('cloud-findings').hidden = true;
    text($('cloud-summary'), '正在只读核对云端…');
    const ok = await manage('cloud', {action: 'cloud_check'}, showCloudCheck,
      {button: $('cloud-check'), labelNode: $('cloud-check-label'), busyLabel: '核对中…'});
    if (ok) void refresh(true);
    if (!ok && $('cloud-summary') && $('cloud-summary').textContent === '正在只读核对云端…') {
      text($('cloud-summary'), '核对未完成，请稍后重试。');
    }
  });

  dom.refresh?.addEventListener('click', () => { void refresh(true, true); });
  dom.retry?.addEventListener('click', () => { void refresh(true, true); });
  dom.auto?.addEventListener('change', () => {
    schedulePoll();
    showToast(dom.auto.checked ? '已开启自动同步' : '已暂停自动同步');
  });
  dom.themeToggle?.addEventListener('click', () => {
    const next = THEME_MODES[(THEME_MODES.indexOf(themeMode) + 1) % THEME_MODES.length];
    setThemeMode(next);
  });
  dom.viewTableBtn?.addEventListener('click', () => setViewMode('table'));
  dom.viewCardBtn?.addEventListener('click', () => setViewMode('cards'));

  TAB_ORDER.forEach((name, idx) => {
    const {tab} = tabElements(name);
    if (!tab) return;
    tab.addEventListener('click', () => switchTab(name));
    tab.addEventListener('keydown', (event) => {
      if (event.key === 'ArrowRight') { event.preventDefault(); switchTab(TAB_ORDER[(idx + 1) % TAB_ORDER.length], true); }
      else if (event.key === 'ArrowLeft') { event.preventDefault(); switchTab(TAB_ORDER[(idx - 1 + TAB_ORDER.length) % TAB_ORDER.length], true); }
      else if (event.key === 'Home') { event.preventDefault(); switchTab(TAB_ORDER[0], true); }
      else if (event.key === 'End') { event.preventDefault(); switchTab(TAB_ORDER[TAB_ORDER.length - 1], true); }
    });
  });

  dom.statusPills?.addEventListener('click', (event) => {
    const target = event.target && typeof event.target.closest === 'function' ? event.target.closest('.seg-btn, .filter-pill') : null;
    if (!target) return;
    const filterVal = target.getAttribute('data-filter');
    if (filterVal) setStatusFilter(filterVal);
  });

  if (dom.search) {
    dom.search.addEventListener('input', () => {
      window.clearTimeout(searchTimer);
      searchTimer = window.setTimeout(() => { pageIndex = 0; renderSessions(); }, 180);
    });
    dom.search.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        if (isImeComposing(event)) return;
        window.clearTimeout(searchTimer);
        pageIndex = 0;
        renderSessions();
      }
    });
  }
  dom.filter?.addEventListener('change', () => { syncStatusPills(dom.filter.value); pageIndex = 0; renderSessions(); });
  dom.providerFilter?.addEventListener('change', () => { pageIndex = 0; renderSessions(); });
  dom.sort?.addEventListener('change', () => { pageIndex = 0; renderSessions(); });
  dom.pageSize?.addEventListener('change', () => { pageIndex = 0; renderSessions(); });
  $('session-account-reset')?.addEventListener('click', () => {
    accountFilter = '';
    pageIndex = 0;
    renderSessions();
  });
  dom.resetFilters?.addEventListener('click', () => {
    accountFilter = '';
    if (dom.search) dom.search.value = '';
    if (dom.providerFilter) dom.providerFilter.value = 'all';
    setStatusFilter('all');
  });
  dom.previous?.addEventListener('click', () => { pageIndex = Math.max(0, pageIndex - 1); renderSessions(); });
  dom.next?.addEventListener('click', () => { pageIndex += 1; renderSessions(); });
  dom.pauseAck?.addEventListener('change', updateConfirmation);
  dom.fillKillId?.addEventListener('click', () => {
    if (!pendingTarget || pendingTarget.action !== 'kill' || actionBusy || !dom.killId) return;
    dom.killId.value = pendingTarget.session.sandbox_id;
    updateConfirmation();
    dom.killId.focus();
  });
  if (dom.killId) {
    dom.killId.addEventListener('input', updateConfirmation);
    dom.killId.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        if (isImeComposing(event)) return;
        if (pendingTarget && pendingTarget.action === 'kill' && !dom.confirm.disabled && !actionBusy) void performAction();
      }
    });
  }
  dom.cancel?.addEventListener('click', closeConfirmation);
  dom.confirm?.addEventListener('click', () => { void performAction(); });
  dom.dialog?.addEventListener('cancel', (event) => { event.preventDefault(); if (!actionBusy) closeConfirmation(); });
  dom.toastClose?.addEventListener('click', hideToast);

  if (typeof window.ResizeObserver === 'function' && dom.sessionsRegion) {
    resizeObserver = new window.ResizeObserver((entries) => {
      if (!entries || !entries[0] || !entries[0].contentRect) return;
      syncCompactSwitcher(entries[0].contentRect.width);
    });
    resizeObserver.observe(dom.sessionsRegion);
  }

  document.addEventListener('visibilitychange', () => {
    if (disposed) return;
    stopPolling();
    stopTicker();
    if (document.hidden) { cancelRead(); updatePollLabel(); return; }
    if (snapshot) startTicker();
    if (client && (!dom.auto || dom.auto.checked) && failures < FAILURE_LIMIT && !actionBusy && !isAnyDialogOpen()) {
      void refresh(false, false);
    } else {
      schedulePoll();
    }
  });

  window.addEventListener('pagehide', destroy, {once: true});
  initDialogEnhancements();
  switchTab(activeTab);
  void initialize();
})();
