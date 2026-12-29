"""พนักงานตอบคำขอจองจากการ์ด LINE (29 ธ.ค. 69) — ฟังก์ชัน POS จริงบน Postgres ในเครื่อง (BOOK_TEST_PG=1)

เคสจริง: เจ้าของแจ้งว่า "บางทีไม่มีคนดูในระบบ POS" คำขอจากฟอร์มจึงค้างไม่มีใครตอบ
"""
import base64
import hashlib
import hmac
import json
import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest import mock

import test_payable  # noqa: F401
import app
import booking_customer as bc
import booking_staff as bf
import booking_sync as bs
from test_booking import FORM, Base, PgPos


def texts(x):
    """ข้อความทั้งหมดในการ์ด"""
    if isinstance(x, dict):
        return ([x["text"]] if isinstance(x.get("text"), str) else []) + [t for v in x.values() for t in texts(v)] + ([x["label"]] if "label" in x and "type" in x else [])
    return [t for v in x for t in texts(v)] if isinstance(x, list) else []


def datas(x):
    if isinstance(x, dict):
        return ([x["data"]] if x.get("type") == "postback" else []) + [t for v in x.values() for t in datas(v)]
    return [t for v in x for t in datas(v)] if isinstance(x, list) else []


@unittest.skipUnless(os.environ.get("BOOK_TEST_PG"), "ต้องมี Postgres ในเครื่อง")
class Staff(Base):
    def setUp(self):
        super().setUp()
        self.pos, self.told, self.pushed, self.logs = PgPos(), [], [], []
        self.now = datetime.now(app.TZ)
        self.chat = bc.BookingChat(db=app._db, form_url=FORM, send_line=lambda u, t: self.told.append((u, t)), shop_phone="094 618 6998", log=lambda m: None)
        self.sync = bs.BookingSync(db=app._db, tz=app.TZ, pos_call=self.pos, get_meta=app._get_meta, set_meta=app._set_meta,
                                   dest_group=lambda a: "Gbar" if a else "Gstaff", tell_customer=self.chat.tell, log=self.logs.append)
        self.f = bf.BookingStaff(db=app._db, tz=app.TZ, pos_call=self.pos, sync=self.sync, push=lambda g, m: self.pushed.append((g, m[0])),
                                 edit_url="https://shop.test/#/bks", secret="s3", log=self.logs.append, now=lambda: self.now)

    def book(self, tables="A1", guests=4, items=True, **kw):
        ref = self.chat.link_for("line", "Ucust").rsplit("/", 1)[1]
        it = [{"itemId": self.pos.q("select book_menu()->'menu'->0->>'id'"), "qty": 2, "v": 0, "c": self.pos.q("select book_menu()->'menu'->0->'choices'->>0"), "rawNote": "ไม่เผ็ด"}] if items else []
        r = self.pos.q("select book_request(%s::jsonb)", json.dumps({"name": "คุณแนน", "phone": "0812345678", "date": self.d1, "time": "19:00", "guests": guests,
                       "tables": tables, "note": "วันเกิด", "consent": True, "ref": ref, "items": it, **kw}))
        self.assertTrue(r["ok"], r)
        self.sync.run_once()
        self.rid = app._db().execute("SELECT MAX(id) m FROM reservations").fetchone()["m"]
        return r["key"]

    def b(self):
        return self.pos._all()[-1]

    def test_card_has_everything_and_goes_once(self):
        self.book()
        self.assertEqual((self.f.announce(), self.f.announce()), (1, 0))
        g, m = self.pushed[0]
        self.assertEqual(g, "Gbar")                       # จองล่วงหน้า = กลุ่มบาร์น้ำ ตามกติกาเดิม
        t = " ".join(texts(m["flex"]))
        for x in ("คุณแนน", "081-234-5678", "19:00", "4 คน", "A1", "วันเกิด", "เมนูล่วงหน้า 1 รายการ", "2 ×", "ไม่เผ็ด", "มาจาก LINE", bf.thai_day(self.d1), "ยืนยันการจอง", "แก้ไข", "ปฏิเสธ"):
            self.assertIn(x, t)
        self.assertEqual(datas(m["flex"]), [f"bkst:ok:{self.rid}", f"bkst:no:{self.rid}"])
        self.assertIn(f"#/bks/{self.f.token(self.rid)}", json.dumps(m["flex"]))
        app.FlexSendMessage(alt_text=m["alt"], contents=m["flex"]).as_json_dict()

    def test_today_goes_to_staff_group(self):
        late = (self.now + timedelta(minutes=5)).strftime("%H:%M")
        if not "11:00" <= late <= "23:30":
            self.skipTest("นอกเวลารับจองของวันนี้")
        self.book(date=self.now.date().isoformat(), time=late)
        self.f.announce()
        self.assertEqual(self.pushed[0][0], "Gstaff")

    def test_remind_once_after_15_min(self):
        self.book()
        self.f.announce()
        self.now += timedelta(minutes=14)
        self.assertEqual(self.f.announce(), 0)
        self.now += timedelta(minutes=2)
        self.assertEqual(self.f.announce(), 1)
        self.assertIn("ยังไม่มีใครตอบ", self.pushed[-1][1]["alt"])
        self.now += timedelta(hours=1)
        self.assertEqual(self.f.announce(), 0)

    def test_confirm_updates_pos_and_tells_customer_once(self):
        self.book()
        self.f.announce()
        m = self.f.press("ok", self.rid, "ดอย")
        self.assertIn("ยืนยันการจองแล้ว โดย ดอย", m["text"])
        self.assertEqual((self.b()["status"], self.b()["okBy"]), ("ok", "LINE: ดอย"))
        self.assertIsNone(self.f.press("ok", self.rid, "เมย์"))       # คนที่สองกด = เงียบ
        self.assertEqual(self.b()["okBy"], "LINE: ดอย")
        self.sync.run_once(); self.sync.run_once()
        self.assertEqual(len(self.told), 1)
        self.assertIn("ยืนยันการจองแล้ว", self.told[0][1])
        self.assertIn("เมนูล่วงหน้า: 1 รายการ", self.told[0][1])
        self.now += timedelta(hours=1)
        self.assertEqual(self.f.announce(), 0)

    def test_web_booking_linked_later_changes_what_staff_see(self):
        """จองจาก Facebook ไม่มีแชท → พนักงานถูกบอกให้โทร · ลูกค้ากดรับผลทาง LINE แล้ว → ระบบส่งเอง"""
        self.f.chat_of = self.chat.chat_of
        self.book(ref="")
        self.assertIn("โทรบอกลูกค้า", self.f.press("ok", self.rid, "ดอย")["text"])
        key = app.get_reservation(self.rid)["bkey"]
        self.assertIn("ยืนยันการจองแล้ว", self.chat.line_reply("U9", "รับผลการจอง " + key[:10]))
        self.sync.run_once()
        self.assertEqual(self.told, [])                       # บอกผลใน reply ไปแล้ว ไม่ส่งซ้ำ
        self.assertTrue(self.f.view(self.f.token(self.rid))["chat"])
        self.assertIn("ใน LINE", self.f.press("noyes", self.rid, "ดอย")["text"])
        self.sync.run_once()
        self.assertEqual(self.told[0][0], "U9")

    def test_card_warns_when_tables_do_not_fit_people(self):
        warn = lambda b: json.dumps(self.f.card(1, {"date": "2099-01-01", "time": "19:00", **b}), ensure_ascii=False)
        self.assertIn("8 คน ต้องใช้ 2 โต๊ะ (โต๊ะละ 4 คน) · เลือกไว้ 1", warn({"guests": 8, "tables": "A1"}))
        self.assertIn("2 คน ใช้ได้ 1 โต๊ะ (โต๊ะละ 4 คน) · เลือกไว้ 3", warn({"guests": 2, "tables": "B4-B6"}))
        for ok in ({"guests": 8, "tables": "A1, A2"}, {"guests": 4, "tables": "Bar1"}, {"guests": 30, "zone": "ห้องแอร์"}, {"guests": 12, "tables": ""}):
            self.assertNotIn("⚠️", warn(ok), ok)

    def test_reject_asks_first(self):
        self.book()
        m = self.f.press("no", self.rid, "ดอย")
        self.assertEqual(self.b()["status"], "request")
        self.assertEqual(datas(m["flex"]), [f"bkst:noyes:{self.rid}"])
        self.assertIn("ปฏิเสธการจองแล้ว", self.f.press("noyes", self.rid, "ดอย")["text"])
        self.assertTrue(self.b()["cancelled"])
        self.sync.run_once()
        self.assertIn("ร้านรับการจองนี้ไม่ได้", self.told[-1][1])

    def test_old_card_after_customer_cancelled_does_not_revive(self):
        """ลูกค้ายกเลิกไปแล้ว บอทยังไม่ทันรับข้อมูล แต่พนักงานกดยืนยันการ์ดเก่า"""
        k = self.book()
        self.f.announce()
        self.pos.q("select book_cancel(%s)", k)
        self.assertIn("ลูกค้ายกเลิก", self.f.press("ok", self.rid, "ดอย")["text"])
        self.assertTrue(self.b()["cancelled"])
        self.sync.run_once()
        self.assertEqual(self.told, [])

    def test_deposit_must_be_received_first(self):
        self.book(tables="", guests=20, zone="ห้องแอร์")   # 20 คนต้อง 5 โต๊ะ ผังทดสอบมีไม่พอ → ขอแบบโซน
        self.f.announce()
        self.assertIn("มัดจำ ฿2,000 · ยังไม่ได้รับ", " ".join(texts(self.pushed[0][1]["flex"])))
        m = self.f.press("ok", self.rid, "ดอย")
        self.assertEqual(datas(m["flex"]), [f"bkst:dep:{self.rid}"])
        self.assertEqual(self.b()["status"], "request")
        self.assertIn("ลงบัญชีใน POS", self.f.press("dep", self.rid, "ดอย")["text"])
        self.assertEqual((self.b()["status"], self.b()["depositPaid"], self.b()["depBy"]), ("ok", True, "LINE: ดอย"))
        self.assertIn("ต้องคืนลูกค้าเต็มจำนวน", " ".join(texts(self.f.press("no", self.rid, "ดอย")["flex"])))

    def test_customer_cancel_request_on_confirmed(self):
        k = self.book()
        self.f.press("ok", self.rid, "ดอย"); self.sync.run_once()
        self.pos.q("select book_cancel(%s)", k); self.sync.run_once()
        self.assertEqual((self.f.announce(), self.f.announce()), (1, 0))
        self.assertEqual(datas(self.pushed[-1][1]["flex"]), [f"bkst:cx:{self.rid}", f"bkst:keep:{self.rid}"])
        self.assertIn("ยกเลิกตามที่ลูกค้าขอ", self.f.press("cx", self.rid, "ดอย")["text"])
        self.assertEqual(self.b()["cancelBy"], "ลูกค้า")
        self.sync.run_once()
        self.assertEqual(len(self.told), 1)              # ลูกค้าขอเอง ไม่ส่ง "ร้านรับไม่ได้"

    def test_pos_down_never_claims_success(self):
        self.book()
        self.pos.down = True
        self.assertIn("ยังไม่ได้บันทึก", self.f.press("ok", self.rid, "ดอย")["text"])
        self.assertEqual(app.get_reservation(self.rid)["status"], "PENDING")
        self.assertEqual(self.f.announce(), 0)
        self.pos.down = False
        self.assertEqual(self.f.announce(), 1)

    def form(self, **kw):
        return {"act": "save", "name": "คุณแนน", "phone": "0812345678", "date": self.d1, "time": "19:30", "guests": 6, "tables": ["A1", "A2"], "note": "", **kw}

    def test_edit_page(self):
        self.book()
        k = self.f.token(self.rid)
        self.assertEqual(self.f.view(k)["b"]["tables"], "A1")
        self.assertTrue(self.f.save(k, self.form())["ok"])
        self.assertEqual((self.b()["tables"], self.b()["guests"], self.b()["time"], self.b()["status"]), ("A1, A2", 6, "19:30", "request"))
        self.assertTrue(self.f.save(k, self.form(act="ok", time="20:00"))["ok"])
        self.sync.run_once()
        self.assertIn("20:00", self.told[-1][1])
        n = len(self.told)
        self.f.save(k, self.form(time="20:00")); self.sync.run_once()
        self.assertEqual(len(self.told), n)              # ไม่มีอะไรเปลี่ยน = ไม่ส่งซ้ำ
        self.f.save(k, self.form(time="21:00")); self.sync.run_once()
        self.assertIn("21:00", self.told[-1][1])         # แก้หลังยืนยัน = ลูกค้าได้รายละเอียดใหม่

    def test_edit_guards(self):
        self.book("B4")
        self.book("A1")
        k = self.f.token(self.rid)
        self.assertIn("B4", self.f.save(k, self.form(tables=["A1", "B4"]))["error"])
        self.assertEqual(self.f.save(k, self.form(act="ok", guests=25))["needDeposit"], 2500)
        self.assertEqual(self.b()["status"], "request")
        for bad in ({"name": " "}, {"date": "2020-01-01"}, {"date": "2027-13-45"}, {"time": "25:00"}, {"guests": 0}, {"tables": ["A1'; drop"]}, {"tables": "A1"}, {"act": "rm"}):
            self.assertFalse(self.f.save(k, self.form(**bad))["ok"], bad)
        for t in ("", None, f"{self.rid}-" + "0" * 32, self.f.token(self.rid + 1).replace(str(self.rid + 1), str(self.rid), 1), k[:-1]):
            self.assertFalse(self.f.view(t)["ok"], t)
        self.now += timedelta(days=3)
        self.assertFalse(self.f.view(k)["ok"])           # เลยวันงาน ลิงก์หมดอายุ

    def test_http_api_and_group_button(self):
        self.book()
        with mock.patch.multiple(app, _booking_staff=self.f, BOOK_SYNC=True, BOOK_FORM_URL=FORM):
            cl = app.app.test_client()
            r = cl.post("/book/staff", json={"k": self.f.token(self.rid)})
            self.assertEqual((r.get_json()["ok"], r.headers["Access-Control-Allow-Origin"]), (True, "https://shop.test"))
            self.assertFalse(cl.post("/book/staff", json={"k": "1-x"}).get_json()["ok"])
            self.assertEqual(cl.options("/book/staff").status_code, 200)
            self.assertEqual(cl.post("/book/staff", data="x").status_code, 400)
            self.pos.down = True
            self.assertEqual(cl.post("/book/staff", json={"k": self.f.token(self.rid)}).status_code, 503)
            self.pos.down = False
            api = mock.Mock()
            api.get_group_member_profile.return_value = NS(display_name="ดอย")
            with mock.patch.object(app, "line_bot_api", api):
                ev = lambda g: NS(postback=NS(data=f"bkst:ok:{self.rid}"), reply_token="rt", source=NS(type="group", group_id=g, user_id="Ux"))  # noqa: E731
                app.handle_postback(ev("Gother"))
                self.assertFalse(api.reply_message.called)      # กลุ่มอื่นกดไม่ได้
                app.handle_postback(ev("Gbar"))
                self.assertIn("ยืนยันการจองแล้ว โดย ดอย", api.reply_message.call_args[0][1].text)

    def test_loop_runs_at_once_when_poked(self):
        """เจ้าของแจ้งว่าดีเลย์: เดิมรอครบ 60 วินาทีทุกขั้น"""
        import threading, time  # noqa: E401
        runs, hit = [], threading.Event()

        def run():
            runs.append(time.time()); hit.set()
            if len(runs) >= 2:
                raise SystemExit
            return {}
        with mock.patch.multiple(app, BOOK_SYNC=True, BOOK_SYNC_SEC=60, BOOK_WAKE_GAP=0.05, _booking_sync=NS(run_once=run), _booking_staff=self.f,
                                 _in_deep_quiet=lambda: False), mock.patch.dict(os.environ, {"POS_WRITE_DATABASE_URL": "x"}):
            app._book_wake.clear()
            t = threading.Thread(target=app._booking_sync_loop, daemon=True); t.start()
            for n in (1, 2):
                t0 = time.time(); hit.clear()
                self.assertEqual(app.app.test_client().post("/book/poke").status_code, 204)
                self.assertTrue(hit.wait(3)); self.assertLess(time.time() - t0, 2); self.assertEqual(len(runs), n)
            t.join(2)
        app._book_wake.clear()


if __name__ == "__main__":
    unittest.main()
