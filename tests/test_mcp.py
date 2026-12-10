"""เทสต์ตัวเชื่อม MCP (mcp_server.py) — OAuth + เครื่องมืออ่านอย่างเดียว

วิธีรัน:  python3 -m unittest discover -s tests -v
ใช้ SQLite ชั่วคราวของ test_payable (import app ที่นั่นตั้ง env/cwd ให้แล้ว) และ dashboard ปลอม (ไม่ยิงเน็ต)
"""
import base64
import hashlib
import json
import os
import time
import unittest
from urllib.parse import urlparse, parse_qs

from flask import Flask

import test_payable  # noqa: F401 — ตั้ง env + cwd ชั่วคราวก่อน import app
import app
import mcp_server
import mcp_pos
from test_mcp_pos import DOC as POS_DOC

BASE = "https://bot.test"
PW = "owner-pass-123"
CB = mcp_server.CLAUDE_CALLBACK


class _Resp:
    def __init__(self, body, status=200):
        self._b, self.status_code = body, status

    def json(self):
        return self._b


DASH = {"ok": True, "updatedAt": 1765000000000, "data": [{
    "period": "ธันวาคม 2569", "total_sales": 50000, "total_expenses": 20000, "net_profit": 30000,
    "daily_totals": [{"date": "2026-12-01", "sales": 25000, "expenses": 9000, "profit": 16000, "bills": 80}],
    "payment_days": [{"date": "2026-12-01", "payments": {"เงินสด": 10000, "เงินโอน": 15000}}],
    "menu_items": [{"name": "ไส้ย่าง", "qty": 10, "amount": 500}, {"name": "เบียร์", "qty": 30, "amount": 3000}],
}]}


def _pkce():
    v = "v" * 50
    c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    return v, c


class McpTest(unittest.TestCase):
    def setUp(self):
        # test_payable คืน cwd ตอนจบโมดูลของมัน → ย้ายกลับไปโฟลเดอร์ชั่วคราว (DB_PATH เป็น relative)
        os.chdir(test_payable._tmpdir.name)
        app._init_done = False

    def make(self, enabled=True, dash=DASH):
        self.clock = [time.time()]
        srv = mcp_server.McpServer(
            db=app._db, tz=app.TZ, use_pg=False, storage_desc="sqlite test", sync_url="https://dash.test/exec",
            slip_groups=lambda: ["Gslip"], payable_groups=lambda: [],
            payable_outstanding=lambda g: 0.0, enabled=enabled, password=PW, base_url=BASE,
            now=lambda: self.clock[0], fetch=lambda url: _Resp(dash),
            pos=mcp_pos.PosTools(tz=app.TZ, now=lambda: self.clock[0],
                                 loader=lambda keys: {k: POS_DOC.get(k) for k in keys}))
        fa = Flask("t")
        fa.register_blueprint(mcp_server.create_blueprint(srv))
        self.c = fa.test_client()
        return srv

    def connect(self):
        r = self.c.post("/oauth/register", json={"redirect_uris": [CB], "client_name": "Claude"})
        self.assertEqual(r.status_code, 201)
        cid = r.get_json()["client_id"]
        v, ch = _pkce()
        q = {"client_id": cid, "redirect_uri": CB, "response_type": "code", "code_challenge": ch,
             "code_challenge_method": "S256", "state": "s1", "resource": BASE + "/mcp"}
        r = self.c.post("/oauth/authorize", data={**q, "decision": "allow", "password": PW})
        self.assertEqual(r.status_code, 302)
        code = parse_qs(urlparse(r.headers["Location"]).query)["code"][0]
        r = self.c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid,
                                              "redirect_uri": CB, "code_verifier": v})
        self.assertEqual(r.status_code, 200)
        return cid, r.get_json()

    def call(self, token, method, params=None, mid=1):
        r = self.c.post("/mcp", json={"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}},
                        headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    # ── ปิด = 404 ทุกเส้น ──
    def test_disabled_is_404(self):
        self.make(enabled=False)
        for path in ("/mcp", "/.well-known/oauth-authorization-server", "/oauth/register"):
            r = self.c.post(path) if path != "/.well-known/oauth-authorization-server" else self.c.get(path)
            self.assertEqual(r.status_code, 404, path)

    def test_no_password_stays_off(self):
        srv = mcp_server.McpServer(db=app._db, tz=app.TZ, use_pg=False, storage_desc="", sync_url="",
                                   slip_groups=list, payable_groups=list, payable_outstanding=lambda g: 0,
                                   enabled=True, password="", base_url=BASE)
        self.assertFalse(srv.on)

    def test_app_registers_disabled_by_default(self):
        r = app.app.test_client().post("/mcp")
        self.assertEqual(r.status_code, 404)

    # ── OAuth ──
    def test_register_rejects_foreign_redirect(self):
        self.make()
        r = self.c.post("/oauth/register", json={"redirect_uris": ["https://evil.test/cb"]})
        self.assertEqual(r.status_code, 400)

    def test_wrong_password_then_lockout(self):
        self.make()
        cid = self.c.post("/oauth/register", json={"redirect_uris": [CB]}).get_json()["client_id"]
        _v, ch = _pkce()
        q = {"client_id": cid, "redirect_uri": CB, "response_type": "code", "code_challenge": ch,
             "code_challenge_method": "S256"}
        self.assertEqual(self.c.get("/oauth/authorize", query_string=q).status_code, 200)
        for _ in range(5):
            r = self.c.post("/oauth/authorize", data={**q, "decision": "allow", "password": "nope"})
            self.assertEqual(r.status_code, 401)
        r = self.c.post("/oauth/authorize", data={**q, "decision": "allow", "password": PW})
        self.assertEqual(r.status_code, 401, "ล็อกแล้วรหัสถูกก็ต้องไม่ผ่าน")
        self.assertIn("15 นาที", r.get_data(as_text=True))
        self.clock[0] += mcp_server.LOCK_WINDOW + 1
        r = self.c.post("/oauth/authorize", data={**q, "decision": "allow", "password": PW})
        self.assertEqual(r.status_code, 302)

    def test_deny_returns_access_denied(self):
        self.make()
        cid = self.c.post("/oauth/register", json={"redirect_uris": [CB]}).get_json()["client_id"]
        _v, ch = _pkce()
        r = self.c.post("/oauth/authorize", data={"client_id": cid, "redirect_uri": CB, "response_type": "code",
                                                  "code_challenge": ch, "code_challenge_method": "S256",
                                                  "decision": "deny"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("error=access_denied", r.headers["Location"])

    def test_code_single_use_and_pkce(self):
        self.make()
        cid = self.c.post("/oauth/register", json={"redirect_uris": [CB]}).get_json()["client_id"]
        v, ch = _pkce()
        q = {"client_id": cid, "redirect_uri": CB, "response_type": "code", "code_challenge": ch,
             "code_challenge_method": "S256"}
        r = self.c.post("/oauth/authorize", data={**q, "decision": "allow", "password": PW})
        code = parse_qs(urlparse(r.headers["Location"]).query)["code"][0]
        tok = {"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": CB}
        self.assertEqual(self.c.post("/oauth/token", data={**tok, "code_verifier": "x" * 50}).status_code, 400)
        # code ถูกใช้ไปแล้วในครั้งที่ผิด → ใช้ซ้ำไม่ได้แม้ verifier ถูก
        self.assertEqual(self.c.post("/oauth/token", data={**tok, "code_verifier": v}).status_code, 400)

    def test_refresh_rotates(self):
        self.make()
        cid, t = self.connect()
        r = self.c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                              "client_id": cid})
        self.assertEqual(r.status_code, 200)
        r2 = self.c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                               "client_id": cid})
        self.assertEqual(r2.status_code, 400, "refresh เก่าใช้ซ้ำไม่ได้")

    def test_mcp_requires_token(self):
        self.make()
        r = self.c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(r.status_code, 401)
        self.assertIn("resource_metadata", r.headers["WWW-Authenticate"])
        r = self.c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        headers={"Authorization": "Bearer bogus"})
        self.assertEqual(r.status_code, 401)

    def test_access_expires(self):
        self.make()
        _cid, t = self.connect()
        self.clock[0] += mcp_server.ACCESS_TTL + 5
        r = self.c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        headers={"Authorization": f"Bearer {t['access_token']}"})
        self.assertEqual(r.status_code, 401)

    # ── JSON-RPC + เครื่องมือ ──
    def test_tools_all_read_only(self):
        """ไม่มีตัวทำจริง (appliers) = ไม่มีเครื่องมือเสนอแก้โผล่เลย — ทางเขียนทดสอบใน test_mcp_write"""
        self.make()
        _cid, t = self.connect()
        init = self.call(t["access_token"], "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        tools = self.call(t["access_token"], "tools/list")["result"]["tools"]
        self.assertGreaterEqual(len(tools), 13)
        self.assertTrue(all(x["annotations"]["readOnlyHint"] for x in tools))
        self.assertFalse(any(x["name"].startswith(("propose", "set", "delete", "create")) for x in tools))

    def test_every_tool_runs(self):
        self.make()
        _cid, t = self.connect()
        for x in self.call(t["access_token"], "tools/list")["result"]["tools"]:
            if x["name"] == "get_change_status":   # ต้องมี change_id — ทดสอบใน test_mcp_write
                continue
            out = self.call(t["access_token"], "tools/call", {"name": x["name"], "arguments": {}})
            self.assertFalse(out["result"]["isError"], (x["name"], out))

    def test_sales_day_and_slips(self):
        self.make()
        _cid, t = self.connect()
        with app._db() as conn:
            conn.execute("DELETE FROM slips WHERE slip_date='2026-12-01'")
            for amt, verdict, g in ((500, "PASS", "Gslip"), (300, "WARN", "Gslip"),
                                    (999, "FAIL", "Gslip"), (7777, "PASS", "Gother")):
                conn.execute("INSERT INTO slips (group_id, slip_date, sender, amount, verdict) VALUES (?,?,?,?,?)",
                             (g, "2026-12-01", "ลูกค้า", amt, verdict))
        out = self.call(t["access_token"], "tools/call",
                        {"name": "sales_day", "arguments": {"date": "2026-12-01"}})["result"]["structuredContent"]
        self.assertEqual(out["dashboard"]["sales"], 25000)
        self.assertEqual(out["payments"]["เงินโอน"], 15000)
        self.assertEqual(out["slips"], {"amount": 800.0, "count": 2, "rejected": 1})
        ls = self.call(t["access_token"], "tools/call",
                       {"name": "list_slips", "arguments": {"date": "2026-12-01"}})["result"]["structuredContent"]
        self.assertEqual((ls["count"], ls["total"]), (2, 800.0))
        m = self.call(t["access_token"], "tools/call",
                      {"name": "sales_months", "arguments": {"period": "ธันวาคม 2569", "top_menu": 1}})
        m = m["result"]["structuredContent"]
        self.assertEqual([x["name"] for x in m["menu_items_top"]], ["เบียร์"])

    def test_bad_input_is_tool_error_not_crash(self):
        self.make()
        _cid, t = self.connect()
        out = self.call(t["access_token"], "tools/call", {"name": "sales_day", "arguments": {"date": "1/12"}})
        self.assertTrue(out["result"]["isError"])
        out = self.call(t["access_token"], "tools/call", {"name": "nope"})
        self.assertEqual(out["error"]["code"], -32602)

    def test_dashboard_down_reported(self):
        self.make(dash={"ok": False})
        _cid, t = self.connect()
        st = self.call(t["access_token"], "tools/call", {"name": "system_status"})["result"]["structuredContent"]
        self.assertFalse(st["dashboard_ok"])
        self.assertTrue(st["db_ok"])

    def test_notification_gets_202(self):
        self.make()
        _cid, t = self.connect()
        r = self.c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                        headers={"Authorization": f"Bearer {t['access_token']}"})
        self.assertEqual(r.status_code, 202)


if __name__ == "__main__":
    unittest.main()
