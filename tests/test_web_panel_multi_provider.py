"""Phase 2C 多云控制台管理接口、安全脱敏与 Master-Detail 前端 VM 交互回归测试。"""

import base64
import hashlib
import hmac
import importlib
import json
import shutil
import subprocess
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from helpers import FakeSDK, Query, State, TestDirectory, load_main

main = load_main()
panel_module = importlib.import_module("sandbox_plugin_test.web_panel")
providers_pkg = importlib.import_module(f"{main.__package__}.providers")
WebPanel = panel_module.WebPanel
ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "views" / "dashboard"
SECRET = "multi-provider-dashboard-test-secret"
TOKEN_PAYLOAD = {"username": "dashboard-admin", "exp": 4102444800}


def _signed_token():
    b64 = lambda v: base64.urlsafe_b64encode(v).rstrip(b"=").decode("ascii")
    h = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    b = b64(json.dumps(TOKEN_PAYLOAD, separators=(",", ":")).encode())
    sig = b64(hmac.new(SECRET.encode(), f"{h}.{b}".encode(), hashlib.sha256).digest())
    return f"{h}.{b}.{sig}"


class FakeJWT:
    @staticmethod
    def decode(token, key, algorithms, options):
        return TOKEN_PAYLOAD


class FakeResponse:
    def __init__(self, content, status_code=200, headers=None):
        self.content = content
        self.status_code = status_code
        self.headers = dict(headers or {})


class FakeRequest:
    def __init__(self, method="GET", payload=None):
        self.method = method
        self.username = "dashboard-admin"
        self.plugin_name = panel_module.PLUGIN_NAME
        self.query = {}
        self.cookies = {}
        self.headers = {"Authorization": f"Bearer {_signed_token()}"}
        self.content_type = "application/json" if method == "POST" else None
        self.raw = json.dumps(payload).encode() if payload is not None else b""
        self.headers["Content-Length"] = str(len(self.raw))
        self._request = types.SimpleNamespace(
            app=types.SimpleNamespace(state=types.SimpleNamespace(jwt_secret=SECRET))
        )

    async def body(self):
        return self.raw


class MultiProviderWebPanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeSDK.reset()
        self.directory = TestDirectory()
        self.addCleanup(self.directory.cleanup)
        self.context = types.SimpleNamespace(add_llm_tools=lambda *tools: None, registered_web_apis=[])
        self.patches = [
            patch.object(main, "AsyncSandbox", FakeSDK),
            patch.object(main, "SandboxQuery", Query),
            patch.object(main, "SandboxState", State),
            patch.object(main, "get_astrbot_data_path", lambda: self.directory.name),
            patch.object(main.SessionStoreMixin, "_load_sandbox_sessions", lambda plugin: None),
            patch.object(main.SessionStoreMixin, "_save_sandbox_sessions", lambda plugin: None),
        ]
        for p in self.patches:
            p.start()
        self.plugin = main.Main(
            self.context,
            {
                "e2b_api_keys": ["e2b_secret_legacy_123456 # 主力"],
                "enable_user_whitelist": False,
            },
        )
        self.plugin._start_maintenance = lambda: None
        self.web = types.SimpleNamespace(request=FakeRequest(), json_response=FakeResponse)
        self.panel = WebPanel(self.plugin)
        self.panel._web, self.panel._jwt = self.web, FakeJWT

    async def asyncTearDown(self):
        await self.panel.close()
        await self.plugin.terminate()
        for p in reversed(self.patches):
            p.stop()

    async def act(self, action, **fields):
        return await self.panel.handle_action(FakeRequest("POST", {"action": action, **fields}))

    async def test_multi_provider_snapshot_and_management_actions(self):
        # 1. 快照默认携带 providers / accounts / routing / extensions 且不泄露明文密钥
        snap = self.panel.snapshot()
        self.assertGreaterEqual(len(snap["providers"]), 4)
        self.assertEqual(snap["routing"], {"strategy": "free_first", "allow_paid_fallback": False})
        self.assertNotIn("e2b_secret_legacy_123456", json.dumps(snap, ensure_ascii=False))

        # 2. 保存多云账号与凭据并验证不回显明文
        blaxel_secret = "bx_secret_abcdefg_9988"
        saved = await self.act(
            "save_account",
            provider_id="blaxel",
            alias="Blaxel 测试账号",
            lane="free",
            priority=20,
            state="enabled",
            options={"workspace": "ws-test"},
            api_key=blaxel_secret,
            key_alias="主 Token",
        )
        self.assertEqual(saved.status_code, 200)
        acc_id = saved.content["data"]["account_id"]
        self.assertNotIn(blaxel_secret, json.dumps(saved.content, ensure_ascii=False))

        # 3. 追加与移除凭据，及对遗留账号拒绝删改凭据
        added = await self.act("add_credential", account_id=acc_id, secret="bx_backup_112233", alias="备号")
        self.assertEqual(added.status_code, 200)
        cred_id = added.content["data"]["cred_id"]

        readonly_err = await self.act("add_credential", account_id="e2b_legacy", secret="e2b_nope")
        self.assertEqual(readonly_err.status_code, 409)
        self.assertEqual(readonly_err.content["data"]["code"], "account_readonly")

        removed = await self.act("remove_credential", account_id=acc_id, cred_id=cred_id)
        self.assertEqual(removed.status_code, 200)

        # 4. test_account 测活写入健康度与实测配额，异常信息严格脱敏
        blaxel_prov = self.plugin._get_provider("blaxel")
        with patch.object(
            blaxel_prov,
            "test_connection",
            AsyncMock(return_value={"ok": True, "quota": {"remaining_usd": 18.5, "limit_usd": 25.0}}),
        ):
            tested = await self.act("test_account", account_id=acc_id)
        self.assertEqual(tested.status_code, 200)
        self.assertTrue(tested.content["data"]["ok"])

        snap2 = self.panel.snapshot()
        acc_view = next(a for a in snap2["accounts"] if a["account_id"] == acc_id)
        self.assertEqual(acc_view["quota"]["quota_source"], "official_api")
        self.assertEqual(acc_view["quota"]["remaining_usd"], 18.5)

        # 5. calibrate_quota 对遗留 E2B 账号生效与清除
        cal = await self.act("calibrate_quota", account_id="e2b_legacy", remaining_usd=66.6)
        self.assertEqual(cal.status_code, 200)
        e2b_acc = next(a for a in self.panel.snapshot()["accounts"] if a["account_id"] == "e2b_legacy")
        self.assertEqual(e2b_acc["quota"]["quota_source"], "calibrated_ledger")
        self.assertEqual(e2b_acc["quota"]["remaining_usd"], 66.6)
        await self.act("calibrate_quota", account_id="e2b_legacy", remaining_usd=None)

        # 6. 供应商启停状态切换（enabled / draining / disabled）与无副作用路由试算
        sw = await self.act("set_provider_enabled", provider_id="e2b", state="draining")
        self.assertEqual(sw.status_code, 200)
        rt = await self.act("set_routing", strategy="priority", allow_paid_fallback=True)
        self.assertEqual(rt.status_code, 200)
        sim = await self.act("simulate_routing")
        self.assertEqual(sim.status_code, 200)
        self.assertEqual(sim.content["data"]["selected"]["account_id"], acc_id)
        self.assertTrue(any(r["provider_id"] == "e2b" for r in sim.content["data"]["rejected"]))

        # 7. set_group 可选传入 provider_policy 且保持旧版 3 字段兼容
        g1 = await self.act(
            "set_group",
            group="qq:GroupMessage:10001",
            scope="group_member",
            admission="inherit",
            provider_policy=f"account:{acc_id}",
        )
        self.assertEqual(g1.status_code, 200)
        snap3 = self.panel.snapshot()
        self.assertEqual(snap3["group_rules"][0]["provider_policy"], f"account:{acc_id}")
        g_legacy = await self.act(
            "set_group",
            group="qq:GroupMessage:10002",
            scope="session",
            admission="all",
        )
        self.assertEqual(g_legacy.status_code, 200)

        # 8. set_extension 授权列表持久化（非法名拒绝，合法名更新 settings）
        bad_ext = await self.act("set_extension", package="bad:pkg", entry_point="ep", approved=True)
        self.assertEqual(bad_ext.status_code, 422)
        self.assertEqual(bad_ext.content["data"]["code"], "extension_invalid")

        ok_ext = await self.act("set_extension", package="demo-plugin", entry_point="demo", approved=True)
        self.assertEqual(ok_ext.status_code, 200)
        self.assertIn("demo-plugin:demo", self.plugin._approved_extension_keys())

        # 9. 删除账号（连同凭据一并清理）
        deleted = await self.act("delete_account", account_id=acc_id)
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(any(a["account_id"] == acc_id for a in self.panel.snapshot()["accounts"]))

    async def test_multicloud_incomplete_cloud_check_and_boolean_options_validation(self):
        # 1) 验证 e2b_compatible 布尔 option 拒绝字符串 "false" 并接受布尔 False
        bad_opt = await self.act(
            "save_account",
            provider_id="e2b_compatible",
            alias="类型校验",
            lane="free",
            priority=50,
            options={"preset": "novita", "inventory_list": "false"},
            api_key="novita_key_1234",
        )
        self.assertEqual(bad_opt.status_code, 422)
        self.assertEqual(bad_opt.content["data"].get("code"), "invalid_body")

        good_opt = await self.act(
            "save_account",
            provider_id="e2b_compatible",
            alias="布尔合法",
            lane="free",
            priority=50,
            options={"preset": "novita", "inventory_list": False},
            api_key="novita_key_1234",
        )
        self.assertEqual(good_opt.status_code, 200)

        # 2) 多云扫描发生部分 incomplete 时不应引发 KeyError
        self.plugin._resource_pool.save_account(
            provider_id="blaxel", alias="未完扫描", options={"workspace": "ws"}, api_key="ws:sec",
        )
        self.plugin._web_panel._cloud = types.SimpleNamespace(
            inventory_targets=lambda: [
                {"target_id": "blaxel:acc1", "provider_id": "blaxel", "label": "Blaxel (未完扫描)"}
            ],
            scan=self._incomplete_scan,
        )
        chk = await self.act("cloud_check")
        self.assertEqual(chk.status_code, 200)
        self.assertTrue(chk.content["data"].get("incomplete_keys"))
        self.assertEqual(len(chk.content["data"].get("incomplete_details", [])), 1)

    @staticmethod
    async def _incomplete_scan():
        return [], ["blaxel:acc1"], {"blaxel:acc1": "timeout"}, set()

    def test_frontend_dashboard_assets_zero_innerhtml_and_csp_clean(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        self.assertIn('<script src="./panel-providers.js" defer></script>', html)
        self.assertNotIn("修改位置：插件配置", html)
        self.assertNotIn("onclick=", html.lower())
        for js_name in ("bridge-client.js", "panel-insights.js", "panel-providers.js", "panel.js"):
            js_src = (DASHBOARD / js_name).read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", js_src, f"{js_name} 禁止使用 innerHTML")
            self.assertNotIn("insertAdjacentHTML", js_src, f"{js_name} 禁止使用 insertAdjacentHTML")
            self.assertNotIn("eval(", js_src, f"{js_name} 禁止使用 eval")

    @unittest.skipUnless(shutil.which("node"), "Node unavailable; JS VM workbench test skipped")
    def test_master_detail_provider_workbench_vm_interactions(self):
        script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

class FakeEl {
  constructor(tag, id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentElement = null;
    this.dataset = {};
    this.attributes = {};
    this.listeners = new Map();
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.open = false;
    this.style = {};
    this._text = '';
  }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k]; }
  removeAttribute(k) { delete this.attributes[k]; }
  appendChild(c) {
    if (c && c._isFragment) c.children.slice().forEach((node) => this.appendChild(node));
    else {
      if (c.parentElement) c.parentElement.children = c.parentElement.children.filter((child) => child !== c);
      c.parentElement = this;
      this.children.push(c);
    }
    return c;
  }
  append(...nodes) { nodes.forEach((node) => this.appendChild(node)); }
  replaceChildren(...nodes) {
    this.children.forEach((child) => { child.parentElement = null; });
    this.children = [];
    this.append(...nodes);
  }
  contains(other) { return Boolean(other && (other === this || this.children.some((node) => node.contains(other)))); }
  querySelector(selector) {
    if (selector === '[aria-pressed="true"]') return this.children.find((node) => node.getAttribute('aria-pressed') === 'true') || null;
    return null;
  }
  querySelectorAll(selector) {
    if (selector === '[data-focus-key]') {
      return this.children.flatMap((node) => node.dataset?.focusKey ? [node] : node.querySelectorAll(selector));
    }
    return [];
  }
  addEventListener(name, fn) {
    if (!this.listeners.has(name)) this.listeners.set(name, []);
    this.listeners.get(name).push(fn);
  }
  removeEventListener() {}
  dispatch(name, ev = {}) {
    const fns = (this.listeners.get(name) || []).slice();
    const event = {preventDefault: () => {}, target: this, ...ev};
    fns.forEach((fn) => fn(event));
  }
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
}

const ids = [
  'refresh-button', 'refresh-label', 'auto-refresh', 'poll-state', 'notice-bar', 'notice',
  'tab-monitor', 'tab-sessions', 'tab-groups', 'tab-keys', 'tab-keys-dot',
  'tabpanel-monitor', 'tabpanel-sessions', 'tabpanel-groups', 'tabpanel-keys',
  'session-list', 'session-search', 'status-filter', 'provider-filter', 'session-sort', 'page-size',
  'previous-page', 'next-page', 'page-label', 'page-summary', 'key-list', 'key-count',
  'confirm-dialog', 'confirm-action', 'cancel-action', 'pause-ack', 'kill-id', 'action-feedback',
  'toast', 'toast-text', 'toast-close',
  'pool-summary', 'routing-strategy', 'routing-paid-fallback', 'routing-save', 'routing-simulate', 'routing-preview',
  'provider-master-list', 'provider-detail-title', 'provider-detail-hint', 'provider-detail-caps',
  'cloud-provider-select', 'cloud-provider-detail', 'provider-state-select', 'provider-detail-status',
  'cloud-provider-tech', 'cloud-legacy-storage', 'routing-fee-note',
  'provider-workbench', 'cloud-empty-state', 'provider-add-btn', 'cloud-preset-dialog', 'cloud-preset-search',
  'cloud-preset-close', 'cloud-preset-list', 'cloud-preset-empty',
  'account-add-btn', 'account-list', 'legacy-key-section', 'extension-list',
  'account-dialog', 'account-dialog-title', 'account-dialog-close', 'account-cancel', 'account-form', 'account-save',
  'account-id', 'account-provider-id', 'account-alias', 'account-priority', 'account-lane', 'account-state',
  'account-apikey', 'account-key-alias', 'account-secret-row', 'account-extra-options',
  'input-modal', 'input-modal-title', 'input-modal-value', 'input-modal-extra', 'input-modal-form', 'input-modal-cancel',
  'group-provider-policy', 'group-scope', 'group-admission', 'group-platform', 'group-name', 'group-form', 'group-save', 'group-rules',
];
const els = new Map(ids.map((id) => [id, new FakeEl('div', id)]));
els.get('status-filter').value = 'all';
els.get('provider-filter').value = 'all';
els.get('routing-strategy').value = 'free_first';

const fakeDoc = {
  hidden: false,
  documentElement: new FakeEl('html'),
  activeElement: null,
  getElementById: (id) => els.get(id) || null,
  createElement: (tag) => new FakeEl(tag),
  createTextNode: (value) => { const node = new FakeEl('text'); node.textContent = value; return node; },
  createDocumentFragment: () => ({_isFragment: true, children: [], appendChild(c) { this.children.push(c); }}),
  addEventListener: () => {},
  querySelector: () => null,
};

const calls = [];
const snap = {
  source: 'local_tracking_only',
  generated_at: 1700000000,
  counts: {total: 1, running: 1, paused: 0, unknown: 0, busy: 0},
  capacity: {limit: 3, occupied: 1, available: 2, waiting: 0, max_queue: 10},
  limits: {},
  routing: {strategy: 'free_first', allow_paid_fallback: false},
  providers: [
    {
      provider_id: 'e2b', display_name: 'E2B', state: 'enabled', available: true,
      account_count: 1, enabled_account_count: 1, active_sandboxes: 1, paused_sandboxes: 0,
      free_tier_hint: '一次性 $100 额度',
      capabilities: {pause_mode: 'memory_and_disk', inventory_list: true, quota_query: false},
      config_schema: [{key: 'domain', label: '域名', type: 'text', default: ''}],
    },
    {
      provider_id: 'blaxel', display_name: 'Blaxel', state: 'enabled', available: true,
      account_count: 1, enabled_account_count: 1, active_sandboxes: 0, paused_sandboxes: 0,
      free_tier_hint: '无限期休眠免账单',
      capabilities: {pause_mode: 'memory_and_disk', inventory_list: true, quota_query: false},
      config_schema: [
        {name: 'workspace', label: 'Workspace', type: 'text', default: ''},
        {name: 'allow_private_endpoint', label: '允许私网端点', type: 'bool', default: false},
      ],
    },
    {
      provider_id: 'e2b_compatible', display_name: 'E2B 兼容 / Novita', state: 'enabled', available: true,
      account_count: 0, enabled_account_count: 0, active_sandboxes: 0, paused_sandboxes: 0,
      default_lane: 'monthly_free',
      config_schema: [
        {name: 'preset', label: '预设', type: 'select', default: 'novita',
          options: [{value:'novita', label:'Novita'}, {value:'custom',label:'自定义'}]},
        {name: 'domain', label: '域名', type: 'text', default: ''},
        {name: 'api_url', label: 'API URL', type: 'text', default: ''},
      ],
    },
    {provider_id:'freestyle', display_name:'Freestyle', state:'disabled', available:true,
      account_count:1, enabled_account_count:0, active_sandboxes:0, paused_sandboxes:0},
  ],
  accounts: [
    {
      account_id: 'e2b_legacy', provider_id: 'e2b', alias: 'E2B 默认池',
      lane: 'free', priority: 10, state: 'enabled', effective_status: 'enabled',
      source: 'legacy_e2b', readonly_keys: true, credential_count: 1, active_credential_count: 1,
      credentials: [{cred_id: 'sha256:aaa', label: '主力', fingerprint_short: 'aaaaaaaa', available: true, cooldown_seconds: 0}],
      quota: {quota_source: 'local_estimate', quota_confidence: 'low', remaining_usd: 99.5, month_calls: 2, month_runtime_seconds: 120, saved_vm_limit: 0},
    },
    {
      account_id: 'acc_bx_1', provider_id: 'blaxel', alias: 'Blaxel主号',
      lane: 'free', priority: 50, state: 'enabled', effective_status: 'enabled',
      source: 'sqlite', readonly_keys: false, credential_count: 1, active_credential_count: 1,
      credentials: [{cred_id: 'c1', label: 'Token', fingerprint_short: '11223344', available: true, cooldown_seconds: 0}],
      quota: {quota_source: 'unknown', quota_confidence: 'low', remaining_usd: null, month_calls: 0, month_runtime_seconds: 0, saved_vm_limit: 0},
      options: {workspace: 'my-ws'},
    },
  ],
  extensions: [{package: 'ext-pkg', entry_point: 'ext', approved: false, loaded: false, error: ''}],
  keys: [],
  sessions: [{
    session_ref: 'a'.repeat(64), session_label: 'qq:friend:u1', provider_id: 'e2b', provider_name: 'E2B',
    sandbox_id: 'sbx-1', version: 'b'.repeat(64), status: 'running', key_label: 'Key #1',
    pending_files: 0, uploaded_files: 0, generated_files: 0, owner_known: true, can_pause: true, can_kill: true,
  }],
  usage: {day: {count: 0, success: 0, failure: 0, timeout: 0, trend: [], keys: []}, week: {count: 0, success: 0, failure: 0, timeout: 0, trend: [], keys: []}, recent: []},
  group_rules: [], known_groups: [], known_platforms: [],
};

const fakeWin = {
  document: fakeDoc, HTMLElement: FakeEl, parent: {},
  AstrBotPluginView: {ready: async () => ({pluginName: 'astrbot_plugin_e2b_sandbox', isDark: false})},
  E2BPanelBridge: {
    PanelClientError: class PanelClientError extends Error {},
    createClient: () => ({
      getSnapshot: async () => snap,
      act: async (body) => {
        calls.push(body);
        if (body.action === 'simulate_routing') {
          return {selected: {provider_id: 'e2b', alias: 'E2B 默认池', priority: 10}, backups: [], rejected: [], strategy: 'free_first'};
        }
        if (body.action === 'test_account') return {ok: true, latency_ms: 42};
        return {saved: true};
      },
      destroy: () => {},
    }),
  },
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 2, clearInterval: () => {},
  addEventListener: () => {},
};
const ctx = vm.createContext({
  window: fakeWin, document: fakeDoc, HTMLElement: FakeEl, AbortController,
  Date, Math, Number, String, Array, Object, Promise, Error, Set, Map,
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);

(async () => {
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(els.get('pool-summary').textContent, '2 / 3 个可调度');
  assert.equal(els.get('provider-master-list').children.length, 3);
  assert.deepEqual(els.get('provider-master-list').children.map((node) => node.dataset.providerId),
    ['e2b', 'blaxel', 'freestyle']);
  assert.equal(els.get('provider-detail-title').textContent, 'E2B');
  assert.equal(els.get('legacy-key-section').parentElement, els.get('account-list').children[0].children[1]);

  // 点击左侧 Blaxel 切换右侧工作台，并验证旧 key-list 容器自动隐藏
  const blaxelNavBtn = els.get('provider-master-list').children[1];
  blaxelNavBtn.dispatch('click');
  assert.equal(els.get('provider-detail-title').textContent, 'Blaxel');
  assert.equal(els.get('legacy-key-section').parentElement, els.get('cloud-legacy-storage'));
  assert.equal(els.get('account-list').children.length, 1);

  // 点击测活按钮发送 test_account
  const testBtn = els.get('account-list').children[0].children[1].children[0].children[0];
  testBtn.dispatch('click');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.some((c) => c.action === 'test_account' && c.account_id === 'acc_bx_1'), true);

  // 点击试算命中并渲染 preview 芯片
  els.get('routing-simulate').dispatch('click');
  await new Promise((r) => setTimeout(r, 20));
  assert.ok(els.get('routing-preview').children[0].textContent.includes('预计命中：E2B'));

  // 修改未保存的调度策略时，试算不可用且显示费用提醒；后台刷新不能覆盖草稿。
  els.get('routing-paid-fallback').checked = true;
  els.get('routing-paid-fallback').dispatch('change');
  assert.equal(els.get('routing-fee-note').hidden, false);
  assert.equal(els.get('routing-simulate').disabled, true);
  assert.equal(els.get('routing-save').disabled, false);
  els.get('routing-paid-fallback').checked = false;
  els.get('routing-paid-fallback').dispatch('change');
  assert.equal(els.get('routing-simulate').disabled, false);

  // 扩展批准切换
  const extApproveBtn = els.get('extension-list').children[0].children[1];
  extApproveBtn.dispatch('click');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.some((c) => c.action === 'set_extension' && c.package === 'ext-pkg' && c.approved === true), true);

  // 行内供应商状态切换
  const blaxelSelect = els.get('provider-state-select');
  blaxelSelect.value = 'draining';
  blaxelSelect.dispatch('change');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.some((c) => c.action === 'set_provider_enabled' && c.provider_id === 'blaxel' && c.state === 'draining'), true);

  // 打开新增 Blaxel 账号弹窗：验证 schema.name 文本框与 type:'bool' 复选框可渲染并被保存收集
  els.get('account-add-btn').dispatch('click');
  const extraRows = els.get('account-extra-options').children;
  const wsInput = extraRows[0].children[1];
  const privCheckbox = extraRows[1].children[1].children[0].children[0].children[0];
  assert.equal(wsInput.attributes['data-opt-key'], 'workspace');
  assert.equal(privCheckbox.type, 'checkbox');
  wsInput.value = 'custom-ws';
  privCheckbox.checked = true;
  els.get('account-alias').value = 'NewBlaxel';
  els.get('account-form').dispatch('submit');
  await new Promise((r) => setTimeout(r, 20));
  const saveCall = calls.find((c) => c.action === 'save_account');
  assert.ok(saveCall);
  assert.equal(saveCall.options.workspace, 'custom-ws');
  assert.equal(saveCall.options.allow_private_endpoint, true);

  // Novita 预设应使用 E2B 兼容适配器的已知选项，不创建虚构的 Provider。
  els.get('provider-add-btn').dispatch('click');
  assert.equal(els.get('cloud-preset-dialog').open, true);
  els.get('cloud-preset-search').value = 'Novita';
  els.get('cloud-preset-search').dispatch('input');
  assert.equal(els.get('cloud-preset-list').children.length, 1);
  els.get('cloud-preset-list').children[0].dispatch('click');
  assert.equal(els.get('cloud-preset-dialog').open, false);
  assert.equal(els.get('account-provider-id').value, 'e2b_compatible');
  assert.equal(els.get('account-lane').value, 'free');
  els.get('account-alias').value = 'Novita fixture';
  els.get('account-form').dispatch('submit');
  await new Promise((r) => setTimeout(r, 20));
  const novitaSave = calls.find((c) => c.action === 'save_account' && c.alias === 'Novita fixture');
  assert.equal(novitaSave?.provider_id, 'e2b_compatible');
  assert.equal(novitaSave?.options?.preset, 'novita');

  // 验证 panel-insights 在仅有多云账号时不会误报 no_keys
  const insightsCtx = vm.createContext({
    window: {E2BPanelInsights: null}, Date, Math, Number, String, Array, Object, Set, Map,
  });
  insightsCtx.window = insightsCtx;
  vm.runInContext(fs.readFileSync(process.argv[3], 'utf8'), insightsCtx);
  const insights = insightsCtx.E2BPanelInsights.computeHealthIssues({
    counts: {total: 0, running: 0, paused: 0, unknown: 0, busy: 0},
    capacity: {limit: 3, occupied: 0, available: 3, waiting: 0, max_queue: 10},
    keys: [],
    accounts: [{account_id: 'acc_bx_1', state: 'enabled', active_credential_count: 1, credential_count: 1}],
    sessions: [], group_rules: [], usage: {recent: []},
  }, {});
  assert.equal(insights.some((it) => it.id === 'no_keys'), false);

  console.log('master-detail provider workbench VM assertions passed');
})().catch((e) => { console.error(e); process.exitCode = 1; });
"""
        node = shutil.which("node")
        assert node is not None
        res = subprocess.run(
            [
                node, "-e", script,
                str(DASHBOARD / "panel-providers.js"),
                str(DASHBOARD / "panel.js"),
                str(DASHBOARD / "panel-insights.js"),
            ],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("master-detail provider workbench VM assertions passed", res.stdout)


if __name__ == "__main__":
    unittest.main()
