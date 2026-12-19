"""Loopback-only browser test host. Real panel snapshot/actions over test SQLite;
synthetic account/session inputs and no real cloud credentials or provider calls.
"""
from argparse import ArgumentParser
import asyncio
import json
import mimetypes
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from test_web_panel_multi_provider import MultiProviderWebPanelTests

ASSETS = ROOT / "views" / "dashboard"
HOST_JS = r"""
const options = new URL(location.href).searchParams;
const frame = document.querySelector('iframe');
addEventListener('message', async (event) => {
  const m = event.data;
  if (event.source !== frame.contentWindow || event.origin !== 'null' || m?.channel !== 'astrbot-plugin-page' || m.kind !== 'request') return;
  const snapshot = m.action === 'api:get' && m.endpoint === 'dashboard/snapshot';
  const action = m.action === 'api:post' && m.endpoint === 'dashboard/action';
  if (!snapshot && !action) return;
  const response = await fetch(snapshot ? '/snapshot' : '/action', snapshot ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(m.body)
  });
  if (snapshot && options.has('delay')) await new Promise(r => setTimeout(r, 600));
  const data = snapshot && options.has('fail') ? {status: 'error', data: {code: 'snapshot_failed'}} : await response.json();
  frame.contentWindow.postMessage({channel: m.channel, kind: 'response', requestId: m.requestId, ok: true, data}, '*');
});
frame.src = '/dashboard/index.html?' + new URLSearchParams({theme: options.get('theme') || 'light'});
"""
SDK_JS = b"window.AstrBotPluginView={ready: async()=>({pluginName:'astrbot_plugin_e2b_sandbox',isDark:location.search.includes('dark')})};"
HTML = b"<!doctype html><title>Isolated dashboard browser QA</title><style>html,body,iframe{margin:0;width:100%;height:100%;border:0;display:block}</style><iframe title='plugin' sandbox='allow-scripts allow-forms allow-downloads'></iframe><script src='/qa-host.js'></script>"


async def seed(test, density):
    class BrowserConfig(dict):
        def save_config(self):
            destination = Path(test.directory.name) / "browser-settings.json"
            destination.write_text(json.dumps(self), encoding="utf-8")
    test.plugin.config = BrowserConfig(test.plugin.config)
    test.plugin._usage.config = test.plugin.config
    if density == "empty":
        from sandbox_plugin_test.api_keys import ApiKeyPool
        pool = ApiKeyPool({})
        test.plugin._key_pool = test.plugin._resource_pool.key_pool = pool
        return
    now = time.time()
    if density == "many":
        first = await test.act("save_account", provider_id="blaxel", alias="开发测试", lane="free",
            priority=20, state="enabled", options={"workspace": "qa-only"}, api_key="synthetic-blaxel-browser-1", key_alias="主凭据")
        assert first.status_code == 200, first.content
        aid = first.content["data"]["account_id"]
        await test.act("add_credential", account_id=aid, secret="synthetic-blaxel-browser-2", alias="备用凭据")
        await test.act("calibrate_quota", account_id=aid, remaining_usd=9.25)
        await test.act("save_account", provider_id="freestyle", alias="团队试用", lane="paid", priority=11,
            state="disabled", options={}, api_key="synthetic-freestyle-browser-1")
        await test.act("save_account", provider_id="blaxel", alias="离线账号", lane="paid", priority=5,
            state="draining", options={"workspace": "qa-disabled"})
    test.plugin.config["max_running_sandboxes"] = 20 if density == "many" else 3
    test.plugin._capacity.limit = test.plugin.config["max_running_sandboxes"]
    active_count = 38 if density == "many" else 3
    for i in range(1, active_count + 1):
        sid = f"qq:GroupMessage:{100100+i}"
        test.plugin._known_groups[sid] = None
        is_running = i % 3 == 1
        test.plugin._update_sandbox_session(sid, f"qa-sandbox-{i:04}", status="running" if is_running else "paused")
        key = test.plugin._key_pool._order[0]
        row = test.plugin.sandbox_sessions[sid]
        row.update({"key_id": key, "last_active": now - 30*i, "created_at": now - 900*i})
        usage_start = now - i * 240 - 100
        test.plugin._usage.begin_runtime(sid, str(i), sid, usage_start + 1000, now=usage_start)
        if is_running:
            test.plugin._capacity.occupied.add(sid)
        else:
            test.plugin._usage.stop_runtime(sid, now=usage_start + 100)
            row["paused_at"] = usage_start + 100
        for j in range(1 if density == "few" else 3):
            start = now - i * 240 - j * 60
            test.plugin._usage.record(start, sid, key, ("success", "success", "timeout", "failure")[(i+j) % 4], (i+j) * .34, j > 0, code_started=start, code_duration=(i+j) * .34)
    await test.act("set_group", group="qq:GroupMessage:100102", scope="group_member", admission="all")
    if density == "many":
        await test.act("set_group", group="qq:GroupMessage:100105", scope="disabled", admission="inherit")


def run(port, density):
    test = MultiProviderWebPanelTests()
    loop = asyncio.new_event_loop()
    loop.run_until_complete(test.asyncSetUp())
    loop.run_until_complete(seed(test, density))

    class Handler(BaseHTTPRequestHandler):
        def send(self, data, mime, status=200):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def reply(self, response):
            self.send(json.dumps(response.content, ensure_ascii=False).encode(), "application/json", response.status_code)

        def do_GET(self):
            requested = urlsplit(self.path).path
            if requested == "/":
                self.send(HTML, "text/html; charset=utf-8")
            elif requested == "/qa-host.js":
                self.send(HOST_JS.encode(), "text/javascript")
            elif requested == "/api/plugin/page/bridge-sdk.js":
                self.send(SDK_JS, "text/javascript")
            elif requested == "/snapshot":
                from test_web_panel_multi_provider import FakeRequest
                self.reply(loop.run_until_complete(test.panel.handle_snapshot(FakeRequest())))
            elif requested.startswith("/dashboard/"):
                name = requested.removeprefix("/dashboard/")
                target = ASSETS / name
                if "/" in name or "\\" in name or target.suffix not in {".js", ".css", ".html"} or not target.is_file():
                    self.send_error(404)
                    return
                self.send(target.read_bytes(), (mimetypes.guess_type(name)[0] or "application/octet-stream") + "; charset=utf-8")
            else:
                self.send_error(404)

        def do_POST(self):
            if urlsplit(self.path).path != "/action":
                self.send_error(404)
                return
            payload = json.loads(self.rfile.read(min(32768, int(self.headers.get("Content-Length", 0)))))
            if payload.get("action") in ("test_account", "cloud_check", "cloud_repair", "pause", "kill"):
                # Never perform actual cloud operations in a screenshot fixture.
                self.send(b'{"status":"error","data":{"code":"sdk_unavailable"}}', "application/json", 409)
                return
            from test_web_panel_multi_provider import FakeRequest
            self.reply(loop.run_until_complete(test.panel.handle_action(FakeRequest("POST", payload))))

        def log_message(self, *_):
            pass

    try:
        with HTTPServer(("127.0.0.1", port), Handler) as host:
            print(f"Panel QA on 127.0.0.1:{port} ({density})", flush=True)
            host.serve_forever()
    finally:
        loop.run_until_complete(test.asyncTearDown())
        test.doCleanups()
        loop.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18724)
    parser.add_argument("--density", choices=("empty", "few", "many"), default="many")
    options = parser.parse_args()
    run(options.port, options.density)
