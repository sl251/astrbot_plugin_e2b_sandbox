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
  const frame = page.frameLocator('iframe');
  await frame.locator('#tab-monitor').waitFor();
  return {page, frame};
}

async function ready(frame) {
  await frame.locator('#last-updated').filter({hasText: /\d/}).waitFor();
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

async function main() {
  fs.mkdirSync(output, {recursive: true});
  const browser = await chromium.launch({
    executablePath: process.env.E2B_BROWSER || undefined,
    headless: true, args: ['--disable-gpu'],
  });
  try {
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
        await page.screenshot({path: path.join(output, `${width}-instance-detail.png`)});
        await frame.locator('#session-detail-close').click();
        await drawer.waitFor({state:'hidden'});
        await frame.locator('#session-search').fill('qa-sandbox-0002');
        await page.waitForTimeout(230);
        await frame.locator('#session-list tr').filter({hasText:'qa-sandbox-0002'}).waitFor();
        await frame.locator('#status-filter').selectOption('running');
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
        await frame.locator('#group-scope').selectOption('group_member');
        await page.screenshot({path: path.join(output, '1440-group-dialog.png')});
        await frame.locator('#group-save').click();
        await frame.locator('#group-dialog').waitFor({state:'hidden'});
        await frame.locator('#group-rules').getByText('100101',{exact:true}).waitFor();
        await clickTab(frame, 'keys');
        const providers = frame.locator('#provider-master-list');
        await providers.getByText('Blaxel',{exact:true}).click();
        await frame.locator('.cloud-account > summary').filter({hasText:'开发测试'}).click();
        await frame.getByText('主凭据',{exact:true}).waitFor();
        await frame.getByText('备用凭据',{exact:true}).waitFor();
        await shot(page,frame,'1440-light-many-cloud-blaxel');
        await frame.locator('#cloud-routing-shortcut').click();
        await frame.locator('#tabpanel-settings').waitFor();
        const strategy = frame.locator('#routing-strategy');
        await strategy.selectOption(await strategy.inputValue() === 'priority' ? 'free_first' : 'priority');
        await frame.locator('#routing-save').click();
        await frame.locator('#routing-simulate').click();
        await frame.locator('#routing-preview').filter({hasText:/命中|没有|未命中|无可用/}).waitFor();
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
        // Security-sensitive changes require a separate acknowledgement.
        await clickTab(frame,'groups');
        await frame.locator('[data-edit-config="access"]').click();
        const admission = config.getByRole('switch',{name:'限制为白名单用户',exact:true});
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
        assert.equal(await frame.locator('#provider-workbench').isVisible(),false);
        await frame.locator('#provider-add-btn').click();
        await frame.locator('#cloud-preset-search').fill('Novita');
        const preset = frame.locator('.cloud-preset-option');
        assert.equal(await preset.count(),1);
        await page.screenshot({path: path.join(output,'320-provider-picker.png')});
        await preset.click();
        await frame.locator('#account-dialog').waitFor();
        await page.screenshot({path: path.join(output,'320-novita-form.png')});
        await frame.locator('#account-cancel').click();
        await clickTab(frame,'sessions');
        assert.equal(await frame.locator('.instances-pagination').isVisible(),false);
        assert.equal(await frame.locator('#session-search').isVisible(),false);
        assert.equal(await frame.locator('#cloud-check').isVisible(),true);
      } else if (density === 'few') {
        await clickTab(frame,'keys');
        assert.equal(await frame.locator('#provider-master-list button').count(),1);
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
