/* 沙箱实例列表与右侧滑出详情抽屉（纯 DOM 安全构建） */
(function initSessionsModule(root) {
  'use strict';

  function createController(deps) {
    const {
      $, element, text, parseSessionIdentity, formatRelativeTime, formatLocalTime, formatDuration,
      formatKeyDisplay, displayNumber, copySandboxId, openConfirmation, fetchHistory, closeDialog,
      safeFailure, statusLabels, blockedLabels, executionLabels, isActionBusy,
    } = deps;
    const inventory = $('sessions-section');
    const dialog = $('session-detail');
    const historyBody = $('session-detail-history');
    let selection = null;
    let current = null;
    let previousFocus = null;
    let historySeq = 0;
    let historyPage = 0;
    let retentionSeconds = 0;
    let latestSnapshot = null;
    let sessionRefreshNeeded = false;

    function closeDrawer() {
      if (!dialog?.open) return;
      if (typeof closeDialog === 'function') return closeDialog(dialog);
      dialog.close();
    }

    async function confirmFromDrawer(action) {
      if (!current || isActionBusy() || !dialog?.open) return;
      const session = current;
      // 等待抽屉退出顶层，再打开确认框。关闭事件会清空 current。
      await closeDrawer();
      openConfirmation(session, action);
    }

    function providerName(session) {
      return session.provider_name || session.provider_id || 'E2B';
    }

    function blockedReason(session) {
      return (Object.hasOwn(blockedLabels, session.blocked_reason) ? blockedLabels[session.blocked_reason] : '')
        || (session.owner_known === false ? blockedLabels.owner_missing : '');
    }

    function runtimeLabel(session) {
      return Number.isFinite(session.billed_seconds_7d) ? formatDuration(session.billed_seconds_7d) : '—';
    }

    function statusBadge(session) {
      const state = Object.hasOwn(statusLabels, session.status) ? session.status : 'unknown';
      const node = element('div', 'instance-status');
      const status = element('span', 'instance-status-text');
      const dot = element('i', 'instance-status-dot');
      dot.dataset.state = state;
      dot.setAttribute('aria-hidden', 'true');
      status.append(dot, element('span', '', session.busy === true && state === 'running' ? '执行中' : statusLabels[state]));
      node.appendChild(status);
      if (session.busy === true && state !== 'running') node.appendChild(element('span', 'instance-secondary', '执行中'));
      if (session.owner_known === false) node.appendChild(element('span', 'instance-warning', 'Key 缺失'));
      if (session.legacy_scope === true) {
        const legacy = element('span', 'instance-secondary', '旧模式');
        legacy.title = '隔离策略已变更';
        node.appendChild(legacy);
      }
      return node;
    }

    function row(session, trackTime) {
      const tr = element('tr', 'session-row instance-row');
      const parsed = parseSessionIdentity(session.session_label);
      const identity = element('td', 'col-identity instance-identity');
      const open = element('button', 'instance-link', session.sandbox_id || 'ID 待确认');
      open.type = 'button';
      open.dataset.sessionRef = session.session_ref || '';
      if (session.sandbox_id) open.title = session.sandbox_id;
      open.setAttribute('aria-label', `查看实例 ${session.sandbox_id || parsed.title}`);
      open.addEventListener('click', () => show(session, open));
      identity.appendChild(open);
      const origin = element('span', 'instance-secondary', [parsed.platform, parsed.title].filter(Boolean).join(' · '));
      if (parsed.raw) origin.title = parsed.raw;
      identity.appendChild(origin);
      tr.appendChild(identity);

      const status = element('td', 'col-status instance-state');
      status.appendChild(statusBadge(session));
      tr.appendChild(status);

      const provider = element('td', 'instance-provider', providerName(session));
      if (session.account_alias) provider.appendChild(element('span', 'instance-secondary', session.account_alias));
      tr.appendChild(provider);

      const time = element('td', 'instance-activity');
      const relative = element('span', 'mono', formatRelativeTime(session.last_active, Date.now()));
      relative.title = formatLocalTime(session.last_active);
      trackTime(relative, session.last_active);
      time.appendChild(element('span', 'instance-mobile-label', '活跃'));
      time.appendChild(relative);
      tr.appendChild(time);

      const bill = element('td', 'instance-billed');
      bill.appendChild(element('span', 'instance-mobile-label', '近 7 天'));
      bill.appendChild(element('span', 'mono', runtimeLabel(session)));
      tr.appendChild(bill);

      const actions = element('td', 'instance-actions');
      actions.setAttribute('aria-hidden', 'true');
      actions.appendChild(element('span', 'instance-chevron'));
      tr.appendChild(actions);

      tr.addEventListener('click', (event) => {
        if (event.target.closest('button, a, input, select') || globalThis.getSelection?.()?.type === 'Range') return;
        show(session, open);
      });
      tr.setAttribute('role', 'row');
      for (const cell of tr.children) cell.setAttribute('role', 'cell');
      return tr;
    }

    function makeDetails(fields) {
      const list = element('dl', 'instance-detail-grid');
      for (const [label, value, extraClass] of fields) {
        const pair = element('div', 'instance-detail-field');
        pair.appendChild(element('dt', '', label));
        pair.appendChild(element('dd', extraClass || '', value));
        list.appendChild(pair);
      }
      return list;
    }

    function inactiveSince(session) {
      return session.status === 'idle' ? session.idle_at : session.paused_at;
    }

    function tick() {
      if (!dialog?.open || !current) return;
      const expiry = $('session-detail-expiry');
      if (!expiry) return;
      const elapsedSeconds = Math.max(0, Date.now() / 1000 - inactiveSince(current));
      const remain = Math.max(0, retentionSeconds - elapsedSeconds);
      text(expiry, remain > 0 ? formatDuration(remain) : '待回收');
    }

    function renderDetail() {
      if (!dialog?.open || !selection) return;
      const session = current;
      $('session-detail-stale').hidden = Boolean(session);
      $('session-detail-summary').hidden = !session;
      $('session-detail-actions').hidden = !session;
      if (!session) return;

      const parsed = parseSessionIdentity(session.session_label);
      text($('session-detail-title'), session.sandbox_id || '实例 ID 待确认');
      $('session-detail-status').replaceChildren(statusBadge(session));
      const since = inactiveSince(session);
      const hasRetention = (session.status === 'paused' || session.status === 'idle')
        && Number.isFinite(since) && since > 0 && retentionSeconds > 0;
      const lifecycle = makeDetails([
        ['最近活跃', formatLocalTime(session.last_active), 'mono'],
        ['创建时间', formatLocalTime(session.created_at), 'mono'],
        [session.status === 'idle' ? '空闲起始' : '休眠时间', formatLocalTime(since), 'mono'],
        [session.automatic_standby ? '近 7 天占用' : '近 7 天计费', runtimeLabel(session), 'mono'],
      ]);
      if (hasRetention) {
        const field = element('div', 'instance-detail-field');
        const value = element('dd', 'mono');
        value.id = 'session-detail-expiry';
        field.append(element('dt', '', '剩余保留'), value);
        lifecycle.appendChild(field);
      }
      $('session-detail-lifecycle').replaceChildren(lifecycle);
      $('session-detail-binding').replaceChildren(makeDetails([
        ['云商', providerName(session)],
        ['账号', session.account_alias || '—'],
        ['API Key', formatKeyDisplay(session.key_label, session.key_alias)],
        ['会话', [parsed.platform, parsed.title].filter(Boolean).join(' · ')],
        ['环境', session.template || '默认'],
      ]));
      $('session-detail-files').replaceChildren(makeDetails([
        ['待上传', displayNumber(session.pending_files), 'mono'],
        ['已上传', displayNumber(session.uploaded_files), 'mono'],
        ['生成产物', displayNumber(session.generated_files), 'mono'],
      ]));
      $('session-detail-copy').disabled = !session.sandbox_id;
      text($('session-detail-pause'), session.automatic_standby ? '释放名额' : '休眠');
      $('session-detail-pause').disabled = isActionBusy() || session.can_pause !== true || session.owner_known === false;
      $('session-detail-kill').disabled = isActionBusy() || session.can_kill !== true || session.owner_known === false;
      const reason = blockedReason(session);
      $('session-detail-blocked').hidden = !reason;
      text($('session-detail-blocked'), reason || '');
      tick();
    }

    function renderHistoryState(message) {
      const empty = $('session-detail-history-empty');
      historyBody?.replaceChildren();
      if (empty) {
        empty.hidden = !message;
        text(empty, message || '');
      }
      if ($('session-detail-history-prev')) $('session-detail-history-prev').disabled = true;
      if ($('session-detail-history-next')) $('session-detail-history-next').disabled = true;
      text($('session-detail-history-page'), '');
    }

    async function loadHistory(page = 0) {
      if (!selection || !dialog?.open) return;
      const ref = selection.historyRef || '';
      if (!/^[0-9a-f]{24}$/.test(ref)) {
        renderHistoryState('暂无会话编号');
        return;
      }
      const seq = ++historySeq;
      renderHistoryState('加载中…');
      $('session-detail-history-retry').hidden = true;
      try {
        const data = await fetchHistory({action: 'history', session: ref, key_ref: '', result: '', page});
        if (seq !== historySeq || !dialog.open) return;
        historyPage = page;
        const rows = Array.isArray(data?.rows) ? data.rows : [];
        if (!rows.length) {
          renderHistoryState('暂无记录');
          $('session-detail-history-prev').disabled = page === 0;
          return;
        }
        const keys = new Map((latestSnapshot?.keys || []).map((key) => [
          key.key_ref, formatKeyDisplay(key.label, key.alias),
        ]));
        $('session-detail-history-empty').hidden = true;
        historyBody.replaceChildren(...rows.map((entry) => {
          const item = element('li', 'instance-history-item');
          const result = Object.hasOwn(executionLabels, entry.result) ? executionLabels[entry.result] : '未知';
          const resultNode = element('span', entry.result === 'failure' ? 'instance-warning' : '', result);
          item.append(
            element('time', 'mono', formatLocalTime(entry.started)),
            resultNode,
            element('span', 'instance-secondary', deps.historyKey?.(entry) || keys.get(entry.key_ref) || '—'),
            element('span', 'mono', Number.isFinite(entry.seconds) ? `${entry.seconds.toFixed(1)}s` : '—'),
          );
          return item;
        }));
        $('session-detail-history-prev').disabled = page === 0;
        $('session-detail-history-next').disabled = data.more !== true;
        text($('session-detail-history-page'), `第 ${page + 1} 页`);
      } catch (error) {
        if (seq !== historySeq || !dialog.open) return;
        renderHistoryState(safeFailure(error));
        $('session-detail-history-retry').hidden = false;
      }
    }

    function show(session, trigger) {
      if (!dialog || typeof dialog.showModal !== 'function' || dialog.open) return;
      previousFocus = trigger;
      selection = {
        ref: session.session_ref,
        id: session.sandbox_id,
        historyRef: session.history_ref,
      };
      current = session;
      historyPage = 0;
      renderHistoryState('');
      dialog.showModal();
      renderDetail();
      if ($('session-detail-scroller')) $('session-detail-scroller').scrollTop = 0;
      void loadHistory();
    }

    function sync(snapshot, retention) {
      latestSnapshot = snapshot;
      if (inventory) {
        const hasAny = snapshot.sessions.some((session) => session && typeof session === 'object');
        inventory.dataset.inventory = hasAny ? 'ready' : 'empty';
        inventory.dataset.adjustPageSize = String(snapshot.sessions.length > 10);
      }
      retentionSeconds = Number.isFinite(retention) ? retention : 0;
      if (!dialog?.open || !selection) return;
      current = snapshot.sessions.find((session) => session && session.session_ref === selection.ref
        && session.sandbox_id === selection.id) || null;
      if (!current) sessionRefreshNeeded = true;
      if (document.activeElement === $('session-detail-pause') && !current) $('session-detail-close').focus();
      renderDetail();
    }

    function destroy() {
      historySeq += 1;
      closeDrawer();
    }

    $('session-detail-close')?.addEventListener('click', destroy);
    $('session-detail-copy')?.addEventListener('click', () => current && copySandboxId(current.sandbox_id));
    $('session-detail-pause')?.addEventListener('click', () => { void confirmFromDrawer('pause'); });
    $('session-detail-kill')?.addEventListener('click', () => { void confirmFromDrawer('kill'); });
    $('session-detail-history-prev')?.addEventListener('click', () => { void loadHistory(Math.max(historyPage - 1, 0)); });
    $('session-detail-history-next')?.addEventListener('click', () => { void loadHistory(historyPage + 1); });
    $('session-detail-history-retry')?.addEventListener('click', () => { void loadHistory(historyPage); });
    dialog?.addEventListener('close', () => {
      historySeq += 1;
      if (previousFocus?.isConnected && !sessionRefreshNeeded) previousFocus.focus();
      else if (selection) {
        const rows = $('session-list')?.querySelectorAll('.instance-link') || [];
        const replacement = Array.from(rows).find((node) => node.dataset.sessionRef === selection.ref);
        (replacement || $('session-search'))?.focus();
      }
      current = null;
      selection = null;
      previousFocus = null;
      sessionRefreshNeeded = false;
    });

    return Object.freeze({row, sync, tick, destroy});
  }

  root.E2BSessionPage = Object.freeze({createController});
})(typeof window !== 'undefined' ? window : globalThis);
