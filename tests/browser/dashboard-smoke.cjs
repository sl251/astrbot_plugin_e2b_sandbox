/* Run with Node + playwright-core and three dashboard_test_host.py instances. */
'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { chromium } = require('playwright-core');

const output = process.argv[2] || 'artifacts/dashboard-browser';
const browsers = {many: 18724, few: 18725, empty: 18726};
const tabs = ['monitor', 'sessions', 'keys', 'groups', 'settings'];
const errors = [];

async function load(browser, density, theme, width, height, extra = '') {
  const page = await browser.newPage({ viewport: { width, height }, colorScheme: theme });
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', msg => {
    if (msg.type() === 'error' && /Content Security Policy/.test(msg.text())) errors.push(msg.text());
  });
  await page.goto(`http://127.0.0.1:${browsers[density]}/?theme=${theme}${extra}`);
  page.setDefaultTimeout(7000);
  const frame = page.frameLocator('iframe');
  await frame.locator('#tab-monitor').waitFor();
  return {page, frame};
}

async function ready(frame) {
  await frame.locator('#last-updated').filter({hasText: /\d/}).waitFor({state: 'attached'});
  assert.equal(await frame.locator('#notice-bar').isVisible(), false);
}

async function clickTab(frame, tab) {
  await frame.locator('#tab-' + tab).click();
  await frame.locator('#tabpanel-' + tab).waitFor();
  assert.equal(await frame.locator('[role=tab][aria-selected=true]').count(), 1);
}

async function layout(frame, tab) {
  const n = await frame.locator('#tabpanel-' + tab).evaluate(el => ({
    documentWidth: document.documentElement.scrollWidth, viewport: innerWidth,
    panelWidth: el.scrollWidth, clientWidth: el.clientWidth,
    theme: document.documentElement.getAttribute('data-theme'),
  }));
  const tabs = await frame.locator('#main-tablist').evaluate(node => node.scrollWidth - node.clientWidth);
  assert.ok(tabs <= 1, '导航页签不应超出手机屏幕 ' + tabs);
  assert.ok(n.documentWidth <= n.viewport + 1, JSON.stringify({tab,...n}));
  assert.ok(n.panelWidth <= n.clientWidth + 1, JSON.stringify({tab,...n}));
  return n.theme;
}

async function shot(page, frame, name) {
  const target = path.join(output, name + '.png');
  // Resize the test host rather than asking Chrome to capture pixels
  // outside the iframe's compositor viewport.
  const current = page.viewportSize();
  const docHeight = await frame.locator('main').evaluate(node => Math.ceil(node.getBoundingClientRect().height));
  const height = Math.max(240, docHeight + 14);
  try {
    await page.setViewportSize({width: current.width, height});
    await page.evaluate((pixels) => {
      document.querySelector('iframe').style.height = pixels + 'px';
      scrollTo(0, 0);
    }, height);
    await frame.locator('main').evaluate(node => { node.ownerDocument.defaultView.scrollTo(0, 0); });
    await page.waitForTimeout(130);
    await page.screenshot({path: target, animations: 'disabled'});
  } finally {
    await page.evaluate(() => document.querySelector('iframe').style.removeProperty('height'));
    await page.setViewportSize(current);
  }
}

async function checkBlaxelRelease(browser) {
  const {page, frame} = await load(browser, 'few', 'dark', 320, 900);
  const sandboxId = 'qa-sandbox-0001';
  let releasedAt = null;
  // Only simulate cloud-facing actions. Keep the panel's real confirmation and refresh flow.
  await page.route('**/snapshot', async route => {
    const response = await route.fetch();
    const payload = await response.json();
    const snap = payload.data;
    const session = snap.sessions.find(item => item.sandbox_id === sandboxId);
    Object.assign(session, {provider_id:'blaxel', provider_name:'Blaxel', automatic_standby:true});
    if (releasedAt) {
      Object.assign(session, {status:'idle', idle_at:releasedAt, can_pause:false});
      snap.counts.running -= 1;
      snap.counts.idle = 1;
    }
    await route.fulfill({response, json:payload});
  });
  await page.route('**/action', async route => {
    const body = route.request().postDataJSON();
    if (body.action !== 'pause') return route.continue();
    assert.equal(body.expected_sandbox_id, sandboxId);
    assert.equal(body.confirm, true);
    assert.equal(releasedAt, null);
    releasedAt = Date.now() / 1000;
    await route.fulfill({json:{status:'ok', data:{action:'pause', sandbox_id:sandboxId, outcome:'idle'}}});
  });
  await page.reload();
  await ready(frame);
  await clickTab(frame, 'sessions');
  await layout(frame, 'sessions');
  const opener = frame.locator('.instance-link').filter({hasText:sandboxId});
  await opener.click();
  const release = frame.locator('#session-detail-pause');
  assert.equal(await release.textContent(), '释放名额');
  await release.click();
  await frame.locator('#confirm-dialog').waitFor();
  assert.match(await frame.locator('#confirm-title').textContent(), /释放本地名额/);
  assert.equal(await frame.locator('#confirm-action').isDisabled(), true);
  await frame.locator('#pause-ack').check();
  await frame.locator('#confirm-action').click();
  await frame.locator('#session-list').getByText('本地空闲').waitFor();
  await frame.locator('#status-pills [data-filter="idle"]').click();
  assert.equal(await frame.locator('.instance-link').count(), 1);
  await opener.click();
  assert.equal(await release.isDisabled(), true);
  await frame.locator('#session-detail-expiry').waitFor();
  await frame.locator('#session-detail-kill').click();
  await frame.locator('#kill-id').waitFor();
  assert.equal(await frame.locator('#confirm-action').isDisabled(), true);
  await frame.locator('#cancel-action').click();
  await frame.locator('#confirm-dialog').waitFor({state:'hidden'});
  await page.close();
  console.log('PASS 320px Blaxel release, idle filter, retention and cancel destroy');
}

async function main() {
  fs.mkdirSync(output, {recursive: true});
  const browser = await chromium.launch({
    executablePath: process.env.E2B_BROWSER || undefined,
    headless: true, args: ['--disable-gpu'],
  });
  try {
    await checkBlaxelRelease(browser);
    const scenarios = [
      ['many', 'light', 1440, 1050],
      ['few', 'dark', 820, 1050],
      ['few', 'dark', 390, 900],
      ['empty', 'light', 320, 900],
    ];
    for (const [density, theme, width, height] of scenarios) {
      const {page, frame} = await load(browser, density, theme, width, height);
      await ready(frame);
      for (const tab of tabs) {
        await clickTab(frame, tab);
        assert.equal(await layout(frame, tab), theme);
        await shot(page, frame, `${width}-${theme}-${density}-${tab}`);
      }
      if (density !== 'empty') {
        await clickTab(frame, 'sessions');
        const opener = frame.locator('.instance-link').first();
        await opener.click();
        const drawer = frame.locator('#session-detail');
        await drawer.waitFor();
        await drawer.getByText('会话执行记录', {exact: true}).waitFor();
        assert.equal(await drawer.locator('#session-detail-title').textContent(), 'qa-sandbox-0001');
        await drawer.locator('#session-detail-history li').first().waitFor();
        if (width < 600) assert.ok((await drawer.boundingBox()).width >= width - 1, 'mobile drawer is fullscreen');
        await page.screenshot({path: path.join(output, `${width}-instance-detail.png`), animations: 'disabled'});
        await frame.locator('#session-detail-close').click();
        await drawer.waitFor({state:'hidden'});
        await frame.locator('#session-search').fill('qa-sandbox-0002');
        await page.waitForTimeout(230);
        await frame.locator('#session-list tr').filter({hasText:'qa-sandbox-0002'}).waitFor();
        await frame.locator('#status-pills button[data-filter="running"]').click();
        await frame.locator('#session-empty').waitFor();
        await frame.locator('#reset-filters').click();
        await frame.locator('#session-list tr').first().waitFor();
      }
      if (width === 1440) {
        await clickTab(frame, 'monitor');
        await frame.locator('#window-week').click();
        await frame.locator('#trend-latency').click();
        assert.equal(await frame.locator('#trend-latency').getAttribute('aria-pressed'), 'true');
        await clickTab(frame, 'groups');
        await frame.locator('#group-add-btn').click();
        await frame.locator('#group-search').fill('100101');
        assert.equal(await frame.locator('#group-known option').count(), 2);
        await frame.locator('#group-known').selectOption({value:'qq:GroupMessage:100101'});
        assert.equal(await frame.locator('#group-scope').inputValue(), 'inherit');
        await frame.locator('#group-effect-preview').filter({hasText: '全群共享'}).waitFor();
        await frame.locator('#group-scope-seg button[data-val="group_member"]').click();
        await frame.locator('#group-scope-warning').filter({hasText:'1 台'}).waitFor();
        await page.screenshot({path: path.join(output, '1440-group-dialog.png')});
        await frame.locator('#group-save').click();
        await frame.locator('#group-dialog').waitFor({state:'hidden'});
        await frame.locator('#group-rules').getByText('100101',{exact:true}).waitFor();
        await clickTab(frame, 'keys');
        const rows = frame.locator('.account-row');
        const bx = rows.filter({hasText: '开发测试'});
        const other = rows.filter({hasText: '离线账号'});
        const drawer = frame.locator('#account-detail');
        const editor = frame.locator('#key-add-dialog');
        const result = frame.locator('#routing-result');
        await result.getByText('首选', {exact: true}).waitFor();
        assert.equal(await rows.count(), 4);
        assert.equal(await bx.getByText('$9.25', {exact:true}).count(), 1);
        await shot(page, frame, '1440-light-many-accounts');
        await rows.filter({hasText:'E2B 默认池'}).locator('.account-live').click();
        await frame.locator('#session-account-reset').filter({hasText:'E2B 默认池'}).waitFor();
        assert.equal(await frame.locator('#status-filter').inputValue(), 'running');
        await frame.locator('#session-account-reset').click();
        await clickTab(frame, 'keys');
        await frame.locator('#account-provider').selectOption('blaxel');
        assert.equal(await rows.count(), 2);
        await frame.locator('#account-search').fill('qa-only');
        assert.equal(await rows.count(), 1);
        await frame.locator('#account-search').fill('');
        await frame.locator('#account-provider').selectOption('');
        await bx.click();
        await drawer.getByText('主凭据', {exact:true}).waitFor();
        await drawer.getByText('备用凭据', {exact:true}).waitFor();
        await page.screenshot({path: path.join(output, '1440-account-detail.png'), animations: 'disabled'});
        await drawer.getByRole('button', {name:'停新', exact:true}).click();
        await bx.locator('.chip').filter({hasText:'停新'}).waitFor({state:'attached'});
        await drawer.getByRole('button', {name:'启用', exact:true}).click();
        await bx.locator('.chip').filter({hasText:'可分配'}).waitFor({state:'attached'});
        assert.match(await other.innerText(), /停新/);
        await drawer.getByText('+ 添加 Key', {exact:true}).click();
        await editor.locator('#key-add-secrets').fill('新凭据=synthetic-browser-extra');
        await editor.locator('#key-add-submit').click();
        await drawer.getByText('新凭据', {exact:true}).waitFor();
        assert.equal(await drawer.locator('.key-row').count(), 3);
        assert.equal(await editor.locator('#key-add-secrets').inputValue(), '');
        await drawer.locator('.key-row').filter({hasText:'新凭据'}).getByText('移除').click();
        await frame.locator('#management-approve').click();
        await drawer.getByText('新凭据', {exact:true}).waitFor({state:'detached'});
        await drawer.getByText('校准余额').click();
        await frame.locator('#input-modal-value').fill('7.25');
        await frame.locator('#input-modal-submit').click();
        await drawer.getByText('$7.25', {exact:true}).waitFor();
        await frame.locator('#account-close').click();
        await frame.locator('#provider-add-btn').click();
        await editor.getByText('Blaxel', {exact:true}).click();
        await editor.locator('#account-name').fill('独立工作区');
        await editor.locator('#account-opt-workspace').fill('third-workspace');
        await editor.locator('#key-add-secrets').fill('独立凭据=synthetic-browser-other');
        await editor.locator('#key-add-submit').click();
        const added = rows.filter({hasText:'独立工作区'});
        await added.waitFor();
        assert.equal(await rows.count(), 5);
        await added.click();
        assert.match(await drawer.innerText(), /third-workspace/);
        assert.equal(await drawer.locator('.key-row').count(), 1);
        await drawer.getByText('编辑账号').click();
        await editor.locator('#account-lane').selectOption('paid');
        await editor.locator('#key-add-submit').click();
        await drawer.getByText(/付费 · 优先级/).waitFor();
        await frame.locator('#account-close').click();
        const accountId = await added.getAttribute('data-account-id');
        await clickTab(frame, 'groups');
        await frame.locator('#group-add-btn').click();
        await frame.locator('#group-known').selectOption({value:'qq:GroupMessage:100103'});
        await frame.locator('#group-provider-policy').selectOption({value:'account:'+accountId});
        await frame.locator('#group-paid-warning').waitFor();
        await frame.locator('#group-save').click();
        await frame.locator('#group-rules').getByText(/独立工作区/).waitFor();
        await clickTab(frame, 'keys');
        await added.click();
        await drawer.getByText(/1 个群仍在使用/).click();
        assert.equal(await drawer.getByRole('button', {name:'删除账号'}).isDisabled(), true);
        await drawer.getByText('qq:GroupMessage:100103', {exact:true}).click();
        await frame.locator('#group-effect-preview').filter({hasText:'独立工作区'}).waitFor();
        assert.equal(await frame.locator('#group-scope').inputValue(), 'inherit');
        await frame.locator('#group-cancel').click();
        await clickTab(frame,'keys');
        await frame.locator('#routing-group').selectOption('qq:GroupMessage:100103');
        await result.getByText('该群指定了付费账号').waitFor();
        await result.locator('.btn--tonal').filter({hasText:'独立工作区'}).waitFor();
        await frame.locator('#routing-group').selectOption('qq:GroupMessage:100105');
        await result.getByText('该群已禁用沙箱').waitFor();
        await frame.locator('#routing-group').selectOption('');
        await frame.locator('#routing-edit').click();
        await frame.locator('#routing-strategy').selectOption('least_loaded');
        await frame.locator('#routing-paid').selectOption('fallback');
        await frame.locator('#routing-cost').filter({hasText:'均不可用'}).waitFor();
        await frame.locator('#routing-save').click();
        await frame.locator('#routing-summary').filter({hasText:'仅免费不可用时付费'}).waitFor();
        await frame.locator('#routing-summary').filter({hasText:'最少负载'}).waitFor();
        await result.locator('.btn--tonal').filter({hasText:'开发测试'}).waitFor();

        // 两个预设共用适配器，账号启停不可误改整个供应商。
        for (const preset of ['Novita AI', '自定义兼容']) {
          await frame.locator('#provider-add-btn').click();
          await editor.getByText(preset, {exact:true}).click();
          await editor.locator('#account-name').fill('测试 ' + preset);
          await editor.locator('#key-add-secrets').fill('synthetic-compatible-' + (preset === 'Novita AI' ? 1 : 2));
          if (preset === '自定义兼容') {
            await editor.locator('#key-add-submit').click();
            await editor.locator('#key-add-feedback').filter({hasText:'域名'}).waitFor();
            await editor.locator('#account-opt-domain').fill('sandbox.example.com');
          }
          await editor.locator('#key-add-submit').click();
          await rows.filter({hasText:'测试 ' + preset}).waitFor();
        }
        const novita = rows.filter({hasText:'测试 Novita AI'});
        await novita.click();
        await drawer.getByRole('button', {name:'停用', exact:true}).click();
        await frame.locator('#management-approve').click();
        await novita.locator('.chip').filter({hasText:'停用'}).waitFor({state:'attached'});
        await frame.locator('#account-close').click();
        assert.match(await rows.filter({hasText:'测试 自定义兼容'}).innerText(), /可分配/);
        assert.equal(await rows.filter({hasText:'测试 自定义兼容'}).count(), 1);
        await clickTab(frame, 'settings');
        const runtime = frame.locator('[data-edit-config="runtime"]');
        await runtime.click();
        const config = frame.locator('#panel-config-dialog');
        await config.waitFor();
        const limit = config.getByRole('spinbutton',{name:'并发上限（台）',exact:true});
        const previous = await limit.inputValue();
        await limit.fill(previous === '19' ? '18' : '19');
        await page.screenshot({path: path.join(output,'1440-edit-config.png')});
        await frame.locator('#panel-config-save').click();
        await config.waitFor({state:'hidden'});
        await frame.locator('#capacity-limit-detail').filter({hasText:previous === '19' ? '18' : '19'}).waitFor();
        // 安全敏感配置变动需二次勾选风险确认
        await clickTab(frame,'groups');
        await frame.locator('[data-edit-config="access"]').click();
        const admission = config.getByRole('switch',{name:'仅白名单用户可用',exact:true});
        if (!await admission.isChecked()) {
          await admission.check();
          await frame.locator('#panel-config-save').click();
        } else await frame.locator('#panel-config-cancel').click();
        await config.waitFor({state:'hidden'});
        await frame.locator('[data-edit-config="access"]').click();
        await admission.uncheck();
        await frame.locator('#panel-config-risk').waitFor();
        assert.equal(await frame.locator('#panel-config-save').isDisabled(),true);
        await frame.locator('#panel-config-cancel').click();
      }
      if (density === 'empty') {
        await clickTab(frame,'keys');
        await frame.locator('#cloud-empty-state').waitFor();
        assert.equal(await frame.locator('#account-list').isVisible(),false);
        await frame.locator('#provider-add-btn').click();
        await frame.locator('#key-add-dialog').waitFor();
        await frame.locator('#key-add-provider-grid').getByText('Novita AI', {exact:true}).click();
        await page.screenshot({path: path.join(output,'320-key-add-dialog.png')});
        await frame.locator('#key-add-cancel').click();
        await clickTab(frame,'monitor');
        await frame.locator('#setup-add').click();
        const editor = frame.locator('#key-add-dialog');
        const secret = editor.locator('#key-add-secrets');
        await secret.fill('synthetic-review-key-1');
        await editor.getByText('E2B', {exact:true}).click();
        assert.equal(await secret.inputValue(), 'synthetic-review-key-1');
        await editor.getByText('Blaxel', {exact:true}).click();
        await frame.locator('#management-confirm-message').filter({hasText:'清空'}).waitFor();
        await frame.locator('#management-confirm').press('Escape');
        assert.equal(await secret.inputValue(), 'synthetic-review-key-1');
        await editor.locator('#account-lane').selectOption('paid');
        await editor.locator('#key-add-submit').click();
        await frame.locator('#account-next').waitFor();
        await frame.locator('.account-row').filter({hasText:'受限'}).waitFor();
        await frame.locator('#account-preview').click();
        await frame.locator('#routing-result').filter({hasText:'无可用账号'}).waitFor();
        await layout(frame,'keys');
        await shot(page, frame, '320-paid-route');
        let checks = 0;
        await page.route('**/action', async route => {
          if (route.request().postDataJSON().action !== 'test_account') return route.continue();
          checks++;
          await route.fulfill({json:{status:'ok', data:{ok:true,latency_ms:23}}});
        });
        await frame.locator('#account-test-now').click();
        await frame.locator('#account-next-text').filter({hasText:'连接成功'}).waitFor();
        await frame.locator('#account-test-now:enabled').waitFor();
        await frame.locator('#test-accounts').click();
        await frame.locator('#test-accounts:enabled').waitFor();
        assert.equal(checks, 2);
        await clickTab(frame, 'monitor');
        assert.equal(await frame.locator('#overview-available-providers').innerText(), '0 / 1');
        await frame.locator('#health-card').filter({hasText:'自动付费已关闭'}).waitFor();
        await clickTab(frame,'sessions');
        assert.equal(await frame.locator('.instances-pagination').isVisible(),false);
        assert.equal(await frame.locator('#session-search').isVisible(),false);
        assert.equal(await frame.locator('#cloud-check').isVisible(),true);
      } else if (density === 'few') {
        await clickTab(frame,'keys');
        assert.equal(await frame.locator('#account-rows .account-row').count(),1);
        await frame.locator('#routing-toggle').click();
        await frame.locator('#routing-result').getByText('首选', {exact:true}).waitFor();
        await frame.locator('#routing-toggle').click();
        await frame.locator('#account-rows .account-row').click();
        await frame.locator('#account-detail').waitFor();
        assert.equal(await frame.locator('#account-body').getByText('+ 添加 Key').count(),0);
        assert.equal(await frame.locator('#account-body').getByRole('switch').count(),1);
        await frame.locator('#account-close').click();
      }
      await page.close();
      console.log(`PASS ${width}px ${theme} / ${density}: all 5 pages`);
    }
    const loading = await load(browser,'few','light',390,900,'&delay=1');
    await loading.frame.locator('#refresh-label').filter({hasText:'同步中…'}).waitFor();
    await ready(loading.frame);
    await loading.page.close();
    const failed = await load(browser,'few','dark',820,1000,'&fail=1');
    await failed.frame.locator('#notice-bar').waitFor();
    assert.ok(await failed.frame.locator('#retry-button').isVisible());
    await shot(failed.page,failed.frame,'820-dark-snapshot-error');
    await failed.page.close();
    assert.deepEqual(errors, []);
    console.log('PASS table/list, detail/history, filters, group save, routing save/simulate, themes, loading and error');
  } finally {
    await browser.close();
  }
}
main().catch(e => {console.error(e); process.exitCode = 1;});
