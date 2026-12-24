"""เทสต์ "เสนอแล้วเจ้าของกดยืนยัน" ของตัวเชื่อม MCP (mcp_write.py + ตัวทำจริงใน app.py)

ยึดไว้ 4 อย่าง:
  1) propose_* ไม่แก้ข้อมูลจริงเลย จนกว่าเจ้าของจะใส่รหัสแล้วกดยืนยัน
  2) ใบเสนอทำได้ครั้งเดียว (กดซ้ำ/สองแท็บ ไม่ทำซ้ำ) · ไม่ยืนยันก็ต้องใช้รหัส · หมดอายุ 24 ชม.
  3) ตัวทำจริงใช้กติกาเดิมของบอท (กันจองซ้ำ · กันบิลซ้ำ · ตัดบิลเจ้าหนี้)
  4) ไม่มีตัวทำจริง = ไม่โชว์เครื่องมือนั้น (เช่น POS ยังไม่ตั้ง POS_WRITE_DATABASE_URL)
"""
import json
import os
import time
import unittest
from datetime import datetime, timedelta

from flask import Flask

import test_payable  # noqa: F401 — ตั้ง env + cwd ชั่วคราวก่อน import app
import app
import mcp_server
import mcp_pos
from test_mcp_pos import DOC as POS_DOC

BASE = "https://bot.test"
PW = "owner-pass-123"


class McpWriteTest(unittest.TestCase):
    def setUp(self):
        os.chdir(test_payable._tmpdir.name)
        app._init_done = False
        app.init_db()
        self.pushed = []
        self._orig = (app._push, app.STAFF_GROUP_ID, app.BAR_GROUP_ID)
        app._push = lambda grp, msg: self.pushed.append((grp, msg))
        app.STAFF_GROUP_ID, app.BAR_GROUP_ID = "Gstaff", "Gbar"
        with app._db() as conn:
            for t in ("reservations", "payable_bills", "payable_payments", "mcp_change"):
                conn.execute(f"DELETE FROM {t}")
            conn.commit()
        self.menu_calls = []

    def tearDown(self):
        app._push, app.STAFF_GROUP_ID, app.BAR_GROUP_ID = self._orig

    def make(self, pos_menu=False):
        self.clock = [time.time()]
        appliers = {"resv_add": app._mcp_resv_add, "resv_update": app._mcp_resv_update,
                    "resv_cancel": app._mcp_resv_cancel, "payable_bill": app._mcp_payable_bill,
                    "payable_payment": app._mcp_payable_payment}
        if pos_menu:
            appliers["pos_menu"] = lambda p: self.menu_calls.append(p) or "แก้แล้ว"
        self.srv = mcp_server.McpServer(
            db=app._db, tz=app.TZ, use_pg=False, storage_desc="sqlite test", sync_url="",
            slip_groups=lambda: [], payable_groups=app._mcp_payable_groups,
            payable_outstanding=app._payable_outstanding, enabled=True, password=PW, base_url=BASE,
            now=lambda: self.clock[0], fetch=None, appliers=appliers,
            pos=mcp_pos.PosTools(tz=app.TZ, now=lambda: self.clock[0],
                                 loader=lambda keys: {k: POS_DOC.get(k) for k in keys}))
        fa = Flask("t")
        fa.register_blueprint(mcp_server.create_blueprint(self.srv))
        self.c = fa.test_client()
        return self.srv

    def tool(self, name, args):
        return self.srv.run_tool(name, args)

    def confirm(self, cid, decision="approve", pw=PW):
        return self.c.post(f"/mcp/confirm/{cid}", data={"decision": decision, "password": pw})

    def count(self, table):
        with app._db() as conn:
            return conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]

    def day(self, n=1):
        return (datetime.now(app.TZ).date() + timedelta(days=n)).isoformat()

    # ── 1) เสนอ ≠ ทำ ──
    def test_propose_writes_nothing_until_owner_confirms(self):
        self.make()
        out = self.tool("propose_reservation", {"customer": "คุณเอ", "people": 4, "date": self.day(),
                                                "time": "19:00", "table": "A3"})
        self.assertEqual(out["status"], "pending")
        self.assertTrue(out["confirm_url"].startswith(BASE + "/mcp/confirm/"))
        self.assertEqual(self.count("reservations"), 0)
        self.assertEqual(self.pushed, [])
        r = self.c.get(f"/mcp/confirm/{out['change_id']}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("คุณเอ", r.get_data(as_text=True))
        self.assertIn("กำลังทำ", r.get_data(as_text=True))          # กดแล้วต้องเห็นว่ากำลังทำ ไม่ใช่หน้านิ่ง
        self.assertEqual(self.count("reservations"), 0)

    def test_wrong_password_does_nothing(self):
        self.make()
        cid = self.tool("propose_reservation", {"customer": "คุณบี", "people": 2, "date": self.day(),
                                                "time": "18:30"})["change_id"]
        self.assertEqual(self.confirm(cid, pw="ผิด").status_code, 401)
        self.assertEqual(self.count("reservations"), 0)
        self.assertEqual(self.tool("get_change_status", {"change_id": cid})["status"], "pending")

    def test_reject_needs_password_and_writes_nothing(self):
        self.make()
        cid = self.tool("propose_reservation", {"customer": "คุณซี", "people": 2, "date": self.day(),
                                                "time": "18:30"})["change_id"]
        self.assertEqual(self.confirm(cid, "reject", pw="").status_code, 401)
        self.assertEqual(self.tool("get_change_status", {"change_id": cid})["status"], "pending")
        self.confirm(cid, "reject")
        self.assertEqual(self.tool("get_change_status", {"change_id": cid})["status"], "rejected")
        self.assertEqual(self.confirm(cid).status_code, 200)        # กดยืนยันทีหลังก็ไม่ทำ
        self.assertEqual(self.count("reservations"), 0)

    # ── 2) ครั้งเดียว · หมดอายุ ──
    def test_confirm_applies_once(self):
        self.make()
        cid = self.tool("propose_reservation", {"customer": "คุณดี", "people": 6, "date": self.day(3),
                                                "time": "20:00", "table": "B1"})["change_id"]
        r = self.confirm(cid)
        self.assertEqual(r.status_code, 200)
        self.assertIn("ทำแล้ว", r.get_data(as_text=True))
        self.confirm(cid)
        self.srv.writes.decide(cid, True)
        self.assertEqual(self.count("reservations"), 1)
        st = self.tool("get_change_status", {"change_id": cid})
        self.assertEqual(st["status"], "applied")
        with app._db() as conn:
            row = dict(conn.execute("SELECT * FROM reservations").fetchone())
        self.assertEqual((row["customer"], row["people"], row["table_no"], row["status"]),
                         ("คุณดี", "6 ท่าน", "B1", "PENDING"))
        self.assertEqual(row["resv_date"], self.day(3))
        self.assertIn("20:00", row["resv_datetime"])
        self.assertEqual(self.pushed[0][0], "Gbar")                 # จองล่วงหน้า → กลุ่มบาร์น้ำคอนเฟิร์ม

    def test_expired_after_24h(self):
        self.make()
        cid = self.tool("propose_reservation", {"customer": "คุณอี", "people": 2, "date": self.day(),
                                                "time": "19:00"})["change_id"]
        self.clock[0] += 25 * 3600
        self.confirm(cid)
        self.assertEqual(self.count("reservations"), 0)
        self.assertEqual(self.tool("get_change_status", {"change_id": cid})["status"], "expired")

    def test_lockout_blocks_confirm(self):
        self.make()
        cid = self.tool("propose_reservation", {"customer": "คุณเอฟ", "people": 2, "date": self.day(),
                                                "time": "19:00"})["change_id"]
        for _ in range(5):
            self.confirm(cid, pw="ผิด")
        r = self.confirm(cid)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.count("reservations"), 0)

    # ── 3) กติกาเดิมของบอท ──
    def test_duplicate_reservation_fails_on_apply(self):
        self.make()
        a = {"customer": "คุณจี", "people": 5, "date": self.day(2), "time": "19:00", "table": "C2"}
        self.confirm(self.tool("propose_reservation", a)["change_id"])
        cid = self.tool("propose_reservation", a)["change_id"]
        self.confirm(cid)
        st = self.tool("get_change_status", {"change_id": cid})
        self.assertEqual(st["status"], "failed")
        self.assertIn("ซ้ำ", st["result"])
        self.assertEqual(self.count("reservations"), 1)

    def test_update_and_cancel(self):
        self.make()
        self.confirm(self.tool("propose_reservation", {"customer": "คุณเอช", "people": 3, "date": self.day(),
                                                       "time": "18:00"})["change_id"])
        with app._db() as conn:
            rid = conn.execute("SELECT id FROM reservations").fetchone()["id"]
        out = self.tool("propose_reservation_update", {"id": rid, "time": "21:30", "table": "D4"})
        self.assertTrue(any("ใหม่" in x and "21:30" in x for x in out["summary"]))
        self.confirm(out["change_id"])
        r = app.get_reservation(rid)
        self.assertEqual(r["table_no"], "D4")
        self.assertIn("21:30", r["resv_datetime"])
        self.assertEqual(r["resv_date"], self.day())
        self.assertEqual(r["customer"], "คุณเอช")                  # ช่องที่ไม่ได้แก้ต้องอยู่เหมือนเดิม
        cid = self.tool("propose_reservation_cancel", {"id": rid, "reason": "ลูกค้าโทรยกเลิก"})["change_id"]
        self.confirm(cid)
        self.assertEqual(app.get_reservation(rid)["status"], "CANCELLED")
        with self.assertRaises(ValueError):
            self.tool("propose_reservation_cancel", {"id": rid})

    def test_bad_reservation_input_rejected_at_propose(self):
        self.make()
        past = (datetime.now(app.TZ).date() - timedelta(days=1)).isoformat()
        for bad in ({"customer": "", "people": 2, "date": self.day(), "time": "19:00"},
                    {"customer": "x", "people": 0, "date": self.day(), "time": "19:00"},
                    {"customer": "x", "people": 2, "date": past, "time": "19:00"},
                    {"customer": "x", "people": 2, "date": self.day(), "time": "25:00"}):
            with self.assertRaises(ValueError):
                self.tool("propose_reservation", bad)
        self.assertEqual(self.count("mcp_change"), 0)

    def test_payable_bill_then_payment(self):
        self.make()
        d = datetime.now(app.TZ).date().isoformat()
        cid = self.tool("propose_payable_bill", {"account": "บัญชี 1", "amount": 1234.5, "date": d})["change_id"]
        self.assertEqual(self.count("payable_bills"), 0)
        self.confirm(cid)
        self.assertEqual(self.count("payable_bills"), 1)
        self.assertAlmostEqual(app._payable_outstanding("Gtest"), 1234.5 + app._payable_opening("Gtest"), 2)
        cid = self.tool("propose_payable_bill", {"account": "บัญชี 1", "amount": 1234.5, "date": d})["change_id"]
        self.confirm(cid)
        self.assertEqual(self.tool("get_change_status", {"change_id": cid})["status"], "failed")
        self.assertEqual(self.count("payable_bills"), 1)
        before = app._payable_outstanding("Gtest")
        cid = self.tool("propose_payable_payment", {"account": "บัญชี 1", "amount": 1234.5, "date": d})["change_id"]
        self.confirm(cid)
        st = self.tool("get_change_status", {"change_id": cid})
        self.assertEqual(st["status"], "applied", st)
        self.assertAlmostEqual(app._payable_outstanding("Gtest"), before - 1234.5, 2)
        with app._db() as conn:
            p = dict(conn.execute("SELECT * FROM payable_payments").fetchone())
        self.assertAlmostEqual(float(p["allocated"]), 1234.5, 2)

    def test_unknown_account_rejected(self):
        self.make()
        with self.assertRaises(ValueError):
            self.tool("propose_payable_bill", {"account": "บัญชี 9", "amount": 100})

    # ── 4) เครื่องมือตามตัวทำจริง ──
    def test_pos_menu_tool_only_when_writer_configured(self):
        names = [t["name"] for t in self.make().tool_list()]
        self.assertNotIn("propose_pos_menu", names)
        self.assertIn("propose_reservation", names)
        srv = self.make(pos_menu=True)
        tools = {t["name"]: t for t in srv.tool_list()}
        self.assertIn("propose_pos_menu", tools)
        self.assertFalse(tools["propose_pos_menu"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["pos_sales"]["annotations"]["readOnlyHint"])

    def test_pos_menu_propose_and_apply(self):
        self.make(pos_menu=True)
        item = next(m for m in POS_DOC["menu"] if not m.get("variants"))
        with self.assertRaises(ValueError):
            self.tool("propose_pos_menu", {"item_id": "ไม่มีจริง", "price": 100})
        with self.assertRaises(ValueError):
            self.tool("propose_pos_menu", {"item_id": item["id"]})
        out = self.tool("propose_pos_menu", {"item_id": item["id"], "price": 199, "sold_out": True})
        self.assertEqual(self.menu_calls, [])
        self.confirm(out["change_id"])
        self.assertEqual(self.menu_calls, [{"item_id": item["id"], "name": item["name"], "price": 199.0,
                                            "sold_out": True}])

    def test_system_error_is_reported_on_page(self):
        """ต่อฐาน POS ไม่ได้ (เคสจริง 10/12/2569: ชื่อฐานใน URL พิมพ์ผิด) → หน้าบอกเหตุผล + ให้เสนอใหม่"""
        srv = self.make(pos_menu=True)
        def boom(_p):
            raise RuntimeError('database "postgre" does not exist')
        srv.writes.appliers["pos_menu"] = boom
        item = next(m for m in POS_DOC["menu"] if not m.get("variants"))
        cid = self.tool("propose_pos_menu", {"item_id": item["id"], "sold_out": True})["change_id"]
        page = self.confirm(cid).get_data(as_text=True)
        self.assertIn("ทำไม่สำเร็จ", page)
        self.assertIn("postgre", page)
        self.assertIn("เสนอใหม่", page)
        self.assertEqual(self.tool("get_change_status", {"change_id": cid})["status"], "failed")

    def test_rpc_call_returns_confirm_url(self):
        self.make()
        out = self.srv.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "propose_reservation",
            "arguments": {"customer": "คุณไอ", "people": 2, "date": self.day(), "time": "19:00"}}})
        body = json.loads(out["result"]["content"][0]["text"])
        self.assertIn("/mcp/confirm/", body["confirm_url"])
        self.assertEqual(self.count("reservations"), 0)

    # ── 5) ชุดทดสอบของห้อง QA (เจ้าของ 14/12/2026 ข้อ 1): บันทึกแล้วลบเองได้ เฉพาะชื่อ [ชุดทดสอบ QA ──
    def make_qa(self):
        self.make()
        self.srv.writes.appliers["qa_resv_add"] = app._mcp_qa_resv_add
        return self.srv

    def test_qa_save_read_delete_cycle_sends_nothing(self):
        self.make_qa()
        name = "[ชุดทดสอบ QA 14-12] ทดสอบบันทึก"
        r = self.tool("write_qa_test_reservation", {"customer": name, "people": 2, "date": self.day(45), "time": "03:00"})
        self.assertTrue(r["saved"])
        self.assertEqual(self.pushed, [], "ชุดทดสอบต้องไม่ส่งการ์ด/ข้อความเข้ากลุ่ม")
        row = self.srv.writes._resv(r["id"])
        self.assertEqual(row["status"], "CONFIRMED", "ไม่ให้ตัวย้ำเตือน (PENDING) หยิบไปส่ง")
        self.assertFalse(row["notify_group_id"])
        listed = self.tool("list_qa_test_reservations", {})["reservations"]
        self.assertEqual([x["id"] for x in listed], [r["id"]])
        self.assertEqual(self.count("mcp_change"), 0, "ไม่ผ่านใบเสนอ")
        d = self.tool("delete_qa_test_reservation", {"id": r["id"]})
        self.assertTrue(d["deleted"])
        self.assertEqual(self.count("reservations"), 0)
        self.assertEqual(self.tool("list_qa_test_reservations", {})["count"], 0)

    def test_qa_tools_refuse_real_data(self):
        self.make_qa()
        with self.assertRaisesRegex(ValueError, "ข้อมูลจริง"):
            self.tool("write_qa_test_reservation", {"customer": "คุณไอ", "people": 2, "date": self.day(45), "time": "19:00"})
        with self.assertRaisesRegex(ValueError, "ข้อมูลจริง"):
            self.tool("write_qa_test_reservation", {"customer": "คุณไอ [ชุดทดสอบ QA]", "people": 2, "date": self.day(45), "time": "19:00"})
        with self.assertRaisesRegex(ValueError, "30 วัน"):
            self.tool("write_qa_test_reservation", {"customer": "[ชุดทดสอบ QA] ใกล้เกิน", "people": 2, "date": self.day(3), "time": "19:00"})
        rid = app.save_reservation("G1", "พนักงาน", {"customer": "คุณบี", "people": "4 ท่าน", "resv_date": self.day(2),
                                                     "time_hhmm": "19:00", "datetime": "19:00"}, "จอง", "Gstaff")
        with self.assertRaisesRegex(ValueError, "ข้อมูลจริง"):
            self.tool("delete_qa_test_reservation", {"id": rid})
        self.assertEqual(self.count("reservations"), 1, "ของจริงต้องยังอยู่")

    def test_qa_tools_listed_only_when_applier_wired(self):
        self.make()
        self.assertNotIn("delete_qa_test_reservation", [t["name"] for t in self.srv.tool_list()])
        self.make_qa()
        tools = {t["name"]: t for t in self.srv.tool_list()}
        self.assertTrue(tools["delete_qa_test_reservation"]["annotations"]["destructiveHint"])
        self.assertFalse(tools["write_qa_test_reservation"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["list_qa_test_reservations"]["annotations"]["readOnlyHint"])


if __name__ == "__main__":
    unittest.main()
