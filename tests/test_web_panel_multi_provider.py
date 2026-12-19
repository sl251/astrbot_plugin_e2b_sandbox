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

from helpers import Event, FakeSDK, Query, State, TestDirectory, load_main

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

    async def test_connection_counts_do_not_override_zero_balance_or_hide_calibration(self):
        acc_id = "e2b_legacy"
        calibrated = await self.act("calibrate_quota", account_id=acc_id, remaining_usd=0)
        self.assertEqual(calibrated.status_code, 200)
        self.assertIsNone((await self.act("simulate_routing")).content["data"]["selected"])
        health = await self.act("test_account", account_id=acc_id)
        self.assertTrue(health.content["data"]["ok"])
        quota = next(a["quota"] for a in self.panel.snapshot()["accounts"] if a["account_id"] == acc_id)
        self.assertEqual(quota["quota_source"], "calibrated_ledger")
        self.assertEqual(quota["remaining_usd"], 0)
        self.assertEqual(quota["saved_vm_limit"], 0)
        self.assertTrue(quota["exhausted"])
        self.assertIsNone((await self.act("simulate_routing")).content["data"]["selected"])
        self.assertIn("没有可用", await self.plugin.run_python_code(Event(), "print(1)"))
        self.assertEqual(FakeSDK.create_count, 0)

        pool = self.plugin._resource_pool
        pool.record_health(acc_id, ok=True, quota_payload={"remaining_usd": 0, "limit_usd": 5})
        await self.act("test_account", account_id=acc_id)
        quota = pool.compute_quota(pool.get_internal_account(acc_id))
        self.assertEqual(quota["quota_source"], "official_api")
        self.assertTrue(quota["exhausted"])

    async def test_deletion_rechecks_owner_and_busy_bindings(self):
        pool = self.plugin._resource_pool
        a, b = [
            pool.save_account(provider_id="freestyle", alias=name, api_key="synthetic_" + name)
            for name in ("account_a", "account_b")
        ]
        acc_id = a["account_id"]
        key = a["credentials"][0]
        cred_id = key["cred_id"]
        wrong = await self.act("remove_credential", account_id=b["account_id"], cred_id=cred_id)
        self.assertEqual(wrong.status_code, 404)
        self.assertEqual(pool.get_internal_account(acc_id)["credentials"][0]["cred_id"], cred_id)

        async def assert_in_use():
            removed = await self.act("remove_credential", account_id=acc_id, cred_id=cred_id)
            deleted = await self.act("delete_account", account_id=acc_id)
            self.assertEqual(removed.status_code, 409)
            self.assertEqual(removed.content["data"]["code"], "credential_in_use")
            self.assertEqual(deleted.status_code, 409)
            self.assertEqual(deleted.content["data"]["code"], "account_in_use")

        async with pool.creation_lock(key["fingerprint"]):
            await assert_in_use()
        for status in ("starting", "paused", "running", "unknown"):
            self.plugin._update_sandbox_session(
                "test:friend:user", "vm", provider_id="freestyle", status=status,
                account_id=acc_id, key_id=key["fingerprint"],
            )
            await assert_in_use()
        extra = pool.add_credential(account_id=acc_id, secret="synthetic_unused")
        free = await self.act("remove_credential", account_id=acc_id, cred_id=extra)
        self.assertEqual(free.status_code, 200)
        self.plugin._delete_sandbox_session("test:friend:user")
        self.assertEqual((await self.act("delete_account", account_id=acc_id)).status_code, 200)

    async def test_multi_provider_snapshot_and_management_actions(self):
        # 1. 快照默认携带 providers / accounts / routing / extensions 且不泄露明文密钥
        snap = self.panel.snapshot()
        self.assertGreaterEqual(len(snap["providers"]), 4)
        self.assertEqual(snap["routing"], {"strategy": "free_first", "allow_paid_fallback": False, "paid_mode": "off"})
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

        # 3. 追加、改名/启停与移除凭据，及对遗留账号拒绝删改凭据
        added = await self.act("add_credential", account_id=acc_id, secret="bx_backup_112233", alias="备号")
        self.assertEqual(added.status_code, 200)
        cred_id = added.content["data"]["cred_id"]

        upd = await self.act("update_credential", account_id=acc_id, cred_id=cred_id, alias="备号改名", retired=True)
        self.assertEqual(upd.status_code, 200)
        snap_upd = self.panel.snapshot()
        acc_upd = next(a for a in snap_upd["accounts"] if a["account_id"] == acc_id)
        cred_upd = next(c for c in acc_upd["credentials"] if c["cred_id"] == cred_id)
        self.assertEqual(cred_upd["alias"], "备号改名")
        self.assertTrue(cred_upd["retired"])

        readonly_upd = await self.act("update_credential", account_id="e2b_legacy", cred_id="sha256:x", alias="禁止")
        self.assertEqual(readonly_upd.status_code, 409)
        self.assertEqual(readonly_upd.content["data"]["code"], "account_readonly")

        readonly_err = await self.act("add_credential", account_id="e2b_legacy", secret="e2b_nope")
        self.assertEqual(readonly_err.status_code, 409)
        self.assertEqual(readonly_err.content["data"]["code"], "account_readonly")

        # 3.5 指定 cred_id 精准测活并在快照中记住该 Key 延迟
        blaxel_prov = self.plugin._get_provider("blaxel")
        with patch.object(
            blaxel_prov,
            "test_connection",
            AsyncMock(return_value={"ok": True, "latency_ms": 28}),
        ) as mock_tc:
            tested_cred = await self.act("test_account", account_id=acc_id, cred_id=cred_id)
        self.assertEqual(tested_cred.status_code, 200)
        self.assertTrue(tested_cred.content["data"]["ok"])
        self.assertEqual(mock_tc.await_args.kwargs["api_key"], "bx_backup_112233")
        snap_lat = self.panel.snapshot()
        acc_lat = next(a for a in snap_lat["accounts"] if a["account_id"] == acc_id)
        cred_lat = next(c for c in acc_lat["credentials"] if c["cred_id"] == cred_id)
        self.assertIsInstance(cred_lat["latency_ms"], int)
        self.assertTrue(cred_lat["last_check_ok"])

        removed = await self.act("remove_credential", account_id=acc_id, cred_id=cred_id)
        self.assertEqual(removed.status_code, 200)

        # 4. test_account 测活写入健康度与实测配额，异常信息严格脱敏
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

        # 9. 旧页面也不能删除仍有群绑定的账号
        self.assertEqual((await self.act("delete_account", account_id=acc_id)).status_code, 409)
        await self.act("set_group", group="qq:GroupMessage:10001", scope="inherit",
                       admission="inherit", provider_policy="")
        deleted = await self.act("delete_account", account_id=acc_id)
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(any(a["account_id"] == acc_id for a in self.panel.snapshot()["accounts"]))

        stale = await self.act("set_group", group="qq:GroupMessage:10001", scope="group_member",
                               admission="all", provider_policy="account:" + acc_id)
        self.assertEqual(stale.status_code, 404)
        self.assertFalse(any(r["group"].endswith(":10001") for r in self.panel.snapshot()["group_rules"]))

    async def test_snapshot_account_index_ownership_and_default_route(self):
        p = self.plugin
        pool = p._resource_pool
        a = pool.save_account(provider_id="freestyle", alias="云账号", api_key="synthetic-test-token",
                              key_alias="工作凭据", lane="paid")
        pool.set_provider_state("e2b", "disabled")
        for i in range(20):
            p.sandbox_sessions[str(i)] = dict(provider_id="freestyle", account_id=a["account_id"],
                key_id=a["credentials"][0]["fingerprint"], sandbox_id="vm-" + str(i), status="paused", paused_at=time.time())
        with patch.object(pool, "_build_accounts_map", wraps=pool._build_accounts_map) as build:
            snap = self.panel.snapshot()
            self.assertEqual(build.call_count, 1)
        self.assertEqual(snap["sessions"][0]["key_alias"], "工作凭据")
        self.assertEqual(snap["default_route"]["eligible"], [])
        self.assertNotIn("synthetic-test-token", json.dumps(snap))
        p.sandbox_sessions.clear()
        self.assertIn("付费", await p.run_python_code(Event("new"), "print(2)"))
        self.assertFalse(p._usage.get_account_monthly_usage())
        await self.act("set_routing", strategy="priority", allow_paid_fallback=True, paid_mode="fallback")
        self.assertEqual(self.panel.snapshot()["default_route"]["eligible"], [a["account_id"]])

    async def test_group_only_changes_route_and_paid_mode_validation(self):
        p = self.plugin
        group = "qq:GroupMessage:43210"
        event = Event("member")
        event.unified_msg_origin = group
        sid = p._get_session_id(event)
        self.assertEqual(sid, group)
        a = p._resource_pool.save_account(provider_id="e2b", alias="Team", api_key="synthetic-team")
        assigned = await self.act("set_group", group=group, scope="inherit", admission="inherit",
                                  provider_policy="account:" + a["account_id"])
        self.assertEqual(assigned.status_code, 200)
        self.assertEqual(sid, p._get_session_id(event))
        self.assertFalse(p._is_legacy_group_session(sid))
        self.assertEqual((await self.act("simulate_routing", group=group)).content["data"]["selected"]["alias"], "Team")
        for mode in ("mixed", "fallback", "invalid"):
            resp = await self.act("set_routing", strategy="priority", allow_paid_fallback=False, paid_mode=mode)
            self.assertEqual(resp.status_code, 422)
        self.assertEqual(p._router.get_routing_config()["paid_mode"], "off")
        p.config["provider_settings"] = {"paid_mode": "fallback"}
        self.assertEqual(p._router.get_routing_config()["paid_mode"], "fallback")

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
    def test_provider_accounts_workbench_vm_interactions(self):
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
  querySelectorAll(selector) {
    const out = [];
    const walk = (n) => {
      n.children.forEach((c) => {
        if (selector === '[data-req-opt]' && c.attributes['data-req-opt']) out.push(c);
        if (selector === '.seg-btn' && String(c.className).includes('seg-btn')) out.push(c);
        walk(c);
      });
    };
    walk(this);
    return out;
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
  select() {}
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatch('close'); }
}

const ids = [
  'refresh-button', 'refresh-label', 'auto-refresh', 'poll-state', 'notice-bar', 'notice',
  'tab-monitor', 'tab-sessions', 'tab-groups', 'tab-keys', 'tab-settings', 'tab-keys-dot',
  'tabpanel-monitor', 'tabpanel-sessions', 'tabpanel-groups', 'tabpanel-keys', 'tabpanel-settings',
  'session-list', 'session-search', 'status-filter', 'provider-filter', 'session-sort', 'page-size',
  'previous-page', 'next-page', 'page-label', 'page-summary', 'key-list', 'key-count',
  'confirm-dialog', 'confirm-action', 'cancel-action', 'pause-ack', 'kill-id', 'action-feedback',
  'toast', 'toast-text', 'toast-close',
  'cloud-empty-state', 'account-list', 'account-rows', 'provider-add-btn', 'account-count',
  'account-tools', 'account-search', 'account-provider', 'account-status', 'account-detail', 'account-title',
  'account-body', 'account-close', 'account-subtitle', 'account-feedback', 'key-add-feedback', 'key-alias-field',
  'provider-search', 'account-fields', 'account-name', 'account-lane', 'account-priority', 'account-options', 'credential-fields',
  'routing-panel', 'routing-toggle', 'routing-preview', 'routing-summary', 'routing-group', 'routing-strategy', 'routing-dialog', 'routing-result', 'routing-paid',
  'key-add-dialog', 'key-add-title', 'key-add-form', 'key-add-close', 'key-add-cancel', 'key-add-submit',
  'key-add-provider-wrap', 'key-add-provider-grid', 'key-add-secrets', 'key-add-alias',
  'input-modal', 'input-modal-title', 'input-modal-value', 'input-modal-form', 'input-modal-close', 'input-modal-cancel',
  'settings-ext-section', 'extension-list',
  'group-provider-policy', 'group-scope', 'group-admission', 'group-platform', 'group-name', 'group-form', 'group-save', 'group-rules',
];
const els = new Map(ids.map((id) => [id, new FakeEl('div', id)]));
els.get('status-filter').value = 'all';
els.get('provider-filter').value = 'all';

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
  querySelectorAll: () => [],
};

const calls = [];
const snap = {
  source: 'local_tracking_only',
  generated_at: 1700000000,
  counts: {total: 1, running: 1, paused: 0, unknown: 0, busy: 0},
  capacity: {limit: 3, occupied: 1, available: 2, waiting: 0, max_queue: 10},
  limits: {},
  providers: [
    {
      provider_id: 'e2b', display_name: 'E2B', state: 'enabled', available: true,
      account_count: 1, enabled_account_count: 1, active_sandboxes: 1, paused_sandboxes: 0,
      config_schema: [{key: 'domain', label: '域名', type: 'text', default: ''}],
    },
    {
      provider_id: 'blaxel', display_name: 'Blaxel', state: 'enabled', available: true,
      account_count: 1, enabled_account_count: 1, active_sandboxes: 0, paused_sandboxes: 0,
      config_schema: [
        {name: 'workspace', label: 'Workspace', type: 'text', default: ''},
        {name: 'allow_private_endpoint', label: '允许私网端点', type: 'bool', default: false},
      ],
    },
    {
      provider_id: 'e2b_compatible', display_name: 'E2B 兼容 / Novita', state: 'enabled', available: true,
      account_count: 0, enabled_account_count: 0, active_sandboxes: 0, paused_sandboxes: 0,
      config_schema: [
        {name: 'preset', label: '预设', type: 'select', default: 'novita',
          options: [{value: 'novita', label: 'Novita'}, {value: 'custom', label: '自定义'}]},
        {name: 'domain', label: '域名', type: 'text', default: ''},
      ],
    },
    {
      provider_id: 'freestyle', display_name: 'Freestyle', state: 'enabled', available: true,
      account_count: 0, enabled_account_count: 0, active_sandboxes: 0, paused_sandboxes: 0,
    },
  ],
  accounts: [
    {
      account_id: 'e2b_legacy', provider_id: 'e2b', alias: 'E2B 默认池',
      lane: 'free', priority: 10, state: 'enabled', effective_status: 'enabled',
      source: 'legacy_e2b', readonly_keys: true, credential_count: 1, active_credential_count: 1,
      credentials: [{cred_id: 'sha256:aaa', key_ref: 'f'.repeat(64), label: '主力', fingerprint_short: 'aaaaaaaa', available: true, cooldown_seconds: 0, latency_ms: 88, last_check_ok: true}],
      quota: {quota_source: 'local_estimate', remaining_usd: 99.5, saved_vm_limit: 0},
    },
    {
      account_id: 'acc_bx_1', provider_id: 'blaxel', alias: 'Blaxel',
      lane: 'free', priority: 50, state: 'enabled', effective_status: 'enabled',
      source: 'sqlite', readonly_keys: false, credential_count: 1, active_credential_count: 1,
      credentials: [{cred_id: 'c1', label: 'Token-1', fingerprint_short: '11223344', available: true, cooldown_seconds: 0, retired: false}],
      quota: {quota_source: 'unknown', remaining_usd: null, saved_vm_limit: 0},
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
        if (body.action === 'test_account') return {ok: true, latency_ms: 42};
        if (body.action === 'save_account') return {saved: true, account_id: 'acc_new_1'};
        return {saved: true, updated: true, cred_id: 'cred_new'};
      },
      destroy: () => {},
    }),
  },
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 2, clearInterval: () => {},
  addEventListener: () => {},
};
const ctx = vm.createContext({
  window: fakeWin, document: fakeDoc, HTMLElement: FakeEl, AbortController,
  Date, Math, Number, String, Array, Object, Promise, Error, Set, Map, Intl,
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), ctx);

function findNodes(rootNode, pred, out = []) {
  if (pred(rootNode)) out.push(rootNode);
  (rootNode.children || []).forEach((c) => findNodes(c, pred, out));
  return out;
}

(async () => {
  await new Promise((r) => setTimeout(r, 30));
  const rows = els.get('account-rows').children;
  assert.deepEqual(rows.map((c) => c.dataset.accountId), ['e2b_legacy', 'acc_bx_1']);
  assert.equal(els.get('cloud-empty-state').hidden, true);
  rows[1].dispatch('click');
  const blaxelCard = els.get('account-body');
  assert.equal(els.get('account-detail').open, true);
  assert.match(els.get('account-subtitle').textContent, /my-ws/);
  const testBtns = findNodes(blaxelCard, (n) => n.tagName === 'BUTTON' && n.textContent === '测活');
  assert.equal(testBtns.length, 1);
  testBtns[0].dispatch('click');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.some((c) => c.action === 'test_account' && c.account_id === 'acc_bx_1' && c.cred_id === 'c1'), true);

  // 3. Blaxel 卡片内单把 Key 开关 Switch 应调用 update_credential(retired=true)
  const keySwitches = findNodes(blaxelCard, (n) => n.tagName === 'INPUT' && n.attributes['aria-label'] === '启停 Token-1');
  assert.equal(keySwitches.length, 1);
  keySwitches[0].checked = false;
  keySwitches[0].dispatch('change');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.some((c) => c.action === 'update_credential' && c.account_id === 'acc_bx_1' && c.cred_id === 'c1' && c.retired === true), true);

  // 停新必须限定当前账号，不能误改全供应商。
  const draining = findNodes(blaxelCard, (n) => n.tagName === 'BUTTON' && n.textContent === '停新')[0];
  draining.dispatch('click');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.some((c) => c.action === 'save_account' && c.account_id === 'acc_bx_1' && c.state === 'draining'), true);
  assert.equal(calls.some((c) => c.action === 'set_provider_enabled'), false);
  els.get('account-close').dispatch('click');

  // 5. 批量添加多行 Key（通过主按钮选择 Novita AI 并一次粘贴两行）
  els.get('provider-add-btn').dispatch('click');
  assert.equal(els.get('key-add-dialog').open, true);
  const novitaBtn = findNodes(els.get('key-add-provider-grid'), (n) => n.tagName === 'BUTTON' && n.children.some((c) => c.textContent === 'Novita AI'))[0];
  assert.ok(novitaBtn);
  novitaBtn.dispatch('click');
  els.get('key-add-secrets').value = '主号=nv_key_111\n备号=nv_key_222';
  els.get('key-add-form').dispatch('submit');
  await new Promise((r) => setTimeout(r, 30));
  const nvSave = calls.find((c) => c.action === 'save_account' && c.provider_id === 'e2b_compatible');
  assert.equal(nvSave?.options?.preset, 'novita');
  assert.equal(nvSave.account_id, undefined);
  assert.equal(els.get('key-add-secrets').value, '');
  assert.equal(nvSave?.api_key, 'nv_key_111');
  assert.equal(nvSave?.key_alias, '主号');
  const nvSecond = calls.find((c) => c.action === 'add_credential' && c.account_id === 'acc_new_1');
  assert.equal(nvSecond?.secret, 'nv_key_222');
  assert.equal(nvSecond?.alias, '备号');

  // 6. 扩展批准切换
  assert.equal(els.get('settings-ext-section').hidden, false);
  const extApproveBtn = els.get('extension-list').children[0].children[1];
  extApproveBtn.dispatch('click');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(calls.some((c) => c.action === 'set_extension' && c.package === 'ext-pkg' && c.approved === true), true);

  // 7. 云商设置弹窗保存（校验 bool 开关与文本字段收集）
  rows[1].dispatch('click');
  const settingsBtn = findNodes(blaxelCard, (n) => n.tagName === 'BUTTON' && n.textContent === '编辑账号')[0];
  settingsBtn.dispatch('click');
  assert.equal(els.get('key-add-dialog').open, true);
  const wsInput = findNodes(els.get('account-options'), (n) => n.attributes['data-opt-key'] === 'workspace')[0];
  const privSwitch = findNodes(els.get('account-options'), (n) => n.attributes['data-opt-key'] === 'allow_private_endpoint')[0];
  wsInput.value = 'new-ws';
  privSwitch.checked = true;
  els.get('key-add-form').dispatch('submit');
  await new Promise((r) => setTimeout(r, 20));
  const bxSave = calls.slice().reverse().find((c) => c.action === 'save_account' && c.account_id === 'acc_bx_1');
  assert.equal(bxSave?.options?.workspace, 'new-ws');
  assert.equal(bxSave?.options?.allow_private_endpoint, true);

  // 8. panel-insights 在仅有多云账号时不会误报 no_keys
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
  assert.equal(insights.some((it) => ['no_keys', 'keys_unavailable'].includes(it.id)), false);
  const stopped = insightsCtx.E2BPanelInsights.computeHealthIssues({
    keys: [], accounts: [{effective_status: 'draining', credential_count: 1, active_credential_count: 1}],
  }, {limitMismatch: true});
  assert.ok(stopped.some((it) => it.id === 'keys_unavailable' && it.tab === 'keys'));
  assert.ok(stopped.some((it) => it.id === 'limit_pending' && it.tab === 'settings'));

  console.log('provider accounts workbench VM assertions passed');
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
        self.assertIn("provider accounts workbench VM assertions passed", res.stdout)


if __name__ == "__main__":
    unittest.main()
