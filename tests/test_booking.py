"""จองโต๊ะออนไลน์ (29 ธ.ค. 69): อ่านช่วงโต๊ะ/เบอร์ · ลิงก์ในแชท · Messenger · เชื่อม POS สองทาง

ชุดเชื่อม POS ใช้ POS จำลองในหน่วยความจำ · ถ้าตั้ง BOOK_TEST_PG=1 จะยิงฟังก์ชันจริง (patch-booking-1.sql) บน Postgres ในเครื่อง
"""
import copy
import hashlib
import hmac
import json
import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest import mock

import test_payable  # noqa: F401 — ตั้ง env + cwd ชั่วคราวก่อน import app
import app
import booking_customer as bc
import booking_sync as bs
import booking_tables as bt

FORM = "https://shop.test/#/book"


class Tables(unittest.TestCase):
    def test_every_table_in_a_range(self):
        """🪤 ของเดิมอ่าน 'A1-A4' ได้แค่ A1,A4 → จอง A2 ซ้ำแล้วไม่เตือน"""
        for text, want in {
            "B11-B16": "B11 B12 B13 B14 B15 B16", "B10-B15, B11-B16": "B10 B11 B12 B13 B14 B15 B16",
            "บี10-บี15, บี11-บี16": "B10 B11 B12 B13 B14 B15 B16", "A1-A4": "A1 A2 A3 A4", "โซน B โต๊ะ 4-6": "B4 B5 B6",
            "โซน A โต๊ะ 10-12": "A10 A11 A12", "โซน B โต๊ะ 7-8-9": "B7 B8 B9", "โต๊ะ L 1 2 3": "L1 L2 L3", "โซนบี14": "B14",
            "Bar1-2": "Bar1 Bar2", "บาร์1": "Bar1", "S1-S4": "S1 S2 S3 S4", "A4-B2": "A4 B2", "โซน B 10/11": "B10 B11",
            "โซน C โต๊ะ 2, โซน D โต๊ะ 3": "C2 D3", "ห้องแอร์": "", "": "",
        }.items():
            with self.subTest(text):
                self.assertEqual(bt.parse_tables(text), want.split())

    def test_zone_names(self):
        self.assertEqual(bt.area_of("ตรงลานจอด ชุดโต๊ะ-เก้าอี้ธรรมดา"), "โซนลาน")
        self.assertEqual(bt.tidy_place("โซนลานจอดรถ"), "โซนลาน")
        self.assertEqual(bt.table_key("ลานจอด"), bt.table_key("โซนลาน"))
        self.assertEqual(bt.area_of("โซนสวน"), "โซนสวน")

    def test_phone(self):
        self.assertEqual(bt.find_phone("จำนวน 12 คน เวลา 0826062980 โซน A2-3-4"), "0826062980")
        self.assertEqual(bt.find_phone("โทร 094-618-6998"), "0946186998")
        self.assertEqual(bt.find_phone("12/12/2569 19:00 20 คน"), "")


class Base(unittest.TestCase):
    def setUp(self):
        os.chdir(test_payable._tmpdir.name)
        app._init_done = False
        app.init_db()
        with app._db() as c:
            c.execute("DELETE FROM reservations")
            c.execute("DELETE FROM booking_links")
            c.execute("DELETE FROM meta WHERE key IN ('book_sync_rev','book_sync_sig')")
            c.commit()
        self.d1 = (datetime.now(app.TZ).date() + timedelta(days=1)).isoformat()

    def save(self, name="คุณต้น", table="A1-A4", people="8 คน", hhmm="19:00", raw="", **kw):
        return app.save_reservation("Gsrc", "เมย์", {"customer": name, "people": people, "table": table, "resv_date": self.d1,
                                                     "time_hhmm": hhmm, **kw}, raw, "Gbar")


class BotBooking(Base):
    def test_middle_of_range_now_warns(self):
        a = self.save()
        b = self.save("คุณฝน", "A2")
        self.assertIn(f"#{a}", app._resv_clash_warn(b))

    def test_phone_saved_shown_but_not_broadcast(self):
        rid = self.save(raw="จองคุณต้น 8 คน 081-234-5678 A1-A4")
        r = app.get_reservation(rid)
        self.assertEqual(r["phone"], "0812345678")
        d = app._resv_detail_lines(r)
        self.assertIn("0812345678", d)
        sent = []
        with mock.patch.object(app, "_push", lambda g, m: sent.append(m.text)), mock.patch.object(app, "RESV_INFO_GROUPS", ["Gsound"]):
            app._resv_broadcast_info(rid, "จอง", d)
        self.assertTrue(sent and "0812345678" not in sent[0])

    def test_parking_becomes_zone_lan(self):
        self.assertEqual(app.get_reservation(self.save(table="ลานจอด"))["table_no"], "โซนลาน")


class FakePos:
    """กติกาย่อของ patch-booking-1.sql"""
    def __init__(self):
        self.rev, self.b, self.down = 1, [], False

    def __call__(self, fn, args):
        if self.down:
            raise ConnectionError("POS ล่ม")
        if fn == "bot_bookings_pull":
            return {"ok": True, "same": True, "rev": self.rev} if args[0] == self.rev else \
                {"ok": True, "rev": self.rev, "bookings": copy.deepcopy(self.b)}
        p = json.loads(args[0])
        x = next((b for b in self.b if b["id"] == p.get("id") or b.get("ext") == p["ext"]), None)
        if not x:
            if p.get("id"):
                return {"ok": False, "error": "not_found"}
            x = {"id": "bl" + p["ext"], "ext": p["ext"], "src": "bot", "kind": "table", "status": "request"}
            self.b.append(x)
        s = dict(p["set"])
        st = s.pop("state", None)
        x.update(s)
        if st:
            x["cancelled"] = st == "X"
            x["status"] = "request" if st == "P" else "ok" if st == "C" else x["status"]
        self.rev += 1
        return {"ok": True, "id": x["id"], "booking": copy.deepcopy(x)}

    def edit(self, bid, **kw):
        next(b for b in self.b if b["id"] == bid).update(kw)
        self.rev += 1

    def add(self, **kw):
        self.b.append({"id": "bkweb", "src": "web", "kind": "table", "date": kw.pop("date"), "time": "19:00", "name": "คุณเว็บ", "phone": "0899999999",
                       "guests": 4, "zone": "", "tables": "B1", "note": "", "status": "request", **kw})
        self.rev += 1

    def get(self, bid):
        return next(b for b in self.b if b["id"] == bid)


class PgPos(FakePos):
    """ฟังก์ชันจริงบน Postgres ในเครื่อง"""
    def __init__(self):
        super().__init__()
        import psycopg2
        self.c = psycopg2.connect(host="/tmp", port=5433, user="postgres", dbname="bktest")
        self.c.autocommit = True
        self.q("update pos_doc set data = jsonb_set(data, '{bookings}', '[]'), rev = rev + 1 where key='main'")

    def q(self, sql, *a):
        with self.c.cursor() as k:
            k.execute(sql, a)
            return k.fetchone()[0] if k.description else None

    def __call__(self, fn, args):
        if self.down:
            raise ConnectionError("POS ล่ม")
        self.q("set role mcp_writer")
        try:
            return self.q(f"select public.{fn}({ {'bot_booking_put': '%s::jsonb', 'bot_booking_get': '%s'}.get(fn, '%s, %s') })", *args)
        finally:
            self.q("reset role")

    def _put(self, b):
        self.q("update pos_doc set data = jsonb_set(data, '{bookings}', %s::jsonb), rev = rev + 1 where key='main'", json.dumps(b))

    def _all(self):
        return self.q("select data->'bookings' from pos_doc where key='main'")

    def edit(self, bid, **kw):
        b = self._all()
        next(x for x in b if x["id"] == bid).update(kw)
        self._put(b)

    def add(self, **kw):
        self.b = self._all()
        super().add(**kw)
        self._put(self.b)

    def get(self, bid):
        return next(b for b in self._all() if b["id"] == bid)


class Sync(Base):
    def setUp(self):
        super().setUp()
        self.pos = PgPos() if os.environ.get("BOOK_TEST_PG") else FakePos()
        self.told = []
        self.tell_ok = True

        def tell(ref, status, row):
            self.told.append((ref, status))
            return self.tell_ok
        self.s = bs.BookingSync(db=app._db, tz=app.TZ, pos_call=self.pos, get_meta=app._get_meta, set_meta=app._set_meta,
                                dest_group=lambda adv: "Gbar" if adv else "Gstaff", tell_customer=tell, log=lambda m: None)

    def test_bot_booking_reaches_pos_once(self):
        rid = self.save(raw="0812345678")
        self.s.run_once()
        b = self.pos.get(f"bl{rid}")
        self.assertEqual((b["name"], b["tables"], b["guests"], b["phone"], b["time"], b["status"]),
                         ("คุณต้น", "A1, A2, A3, A4", 8, "0812345678", "19:00", "request"))
        self.assertEqual(self.s.push(), 0)      # ไม่มีอะไรเปลี่ยน = ไม่ส่งซ้ำ
        self.assertEqual(self.s.run_once(), {"push": 0, "pull": 0, "notify": 0})   # ไม่วิ่งวนไปมา

    def test_confirm_and_cancel_from_line(self):
        rid = self.save()
        self.s.run_once()
        app.mark_reservation_confirmed(rid, "บาส")
        self.s.run_once()
        self.assertEqual(self.pos.get(f"bl{rid}")["status"], "ok")
        app.cancel_reservation(rid, "บาส")
        self.s.run_once()
        self.assertTrue(self.pos.get(f"bl{rid}")["cancelled"])

    def test_pos_down_keeps_bot_working_then_catches_up(self):
        self.pos.down = True
        rid = self.save()
        out = self.s.run_once()
        self.assertTrue(str(out["push"]).startswith("error"))
        self.assertEqual(app.get_reservation(rid)["status"], "PENDING")
        self.pos.down = False
        self.s.run_once()
        self.assertEqual(self.pos.get(f"bl{rid}")["name"], "คุณต้น")

    def test_lost_reply_does_not_duplicate(self):
        rid = self.save()
        self.s.push()
        with app._db() as c:
            c.execute("UPDATE reservations SET pos_id=NULL, pos_base=NULL, loc_base=NULL WHERE id=?", (rid,))
            c.commit()
        self.s.run_once()
        with app._db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) n FROM reservations").fetchone()["n"], 1)
        self.assertEqual(app.get_reservation(rid)["pos_id"], f"bl{rid}")

    def test_both_sides_edit_different_fields(self):
        rid = self.save()
        self.s.run_once()
        self.pos.edit(f"bl{rid}", tables="B1, B2")           # แคชเชียร์ย้ายโต๊ะ
        with app._db() as c:
            c.execute("UPDATE reservations SET people='12 คน' WHERE id=?", (rid,))   # LINE แก้จำนวน
            c.commit()
        self.s.run_once()
        r, b = app.get_reservation(rid), self.pos.get(f"bl{rid}")
        self.assertEqual((r["table_no"], r["people"]), ("B1, B2", "12 คน"))
        self.assertEqual((b["tables"], b["guests"]), ("B1, B2", 12))

    def test_web_booking_joins_bot_summary_and_clash(self):
        self.pos.add(date=self.d1, ref="l0123456789abcdef", src="line")
        self.s.run_once()
        self.assertIn("คุณเว็บ", app.build_resv_summary("Gbar", upcoming=True))
        rid = self.save("คุณซ้ำ", "B1")
        self.assertIn("คุณเว็บ", app._resv_clash_warn(rid))
        with app._db() as c:
            r = dict(c.execute("SELECT * FROM reservations WHERE pos_id='bkweb'").fetchone())
        self.assertFalse(app._resv_remind_due(r, datetime.now(app.TZ) + timedelta(minutes=40), 30))   # ไม่ตื๊อในกลุ่ม

    def test_customer_told_once_and_retry_limited(self):
        self.pos.add(date=self.d1, ref="l0123456789abcdef", src="line")
        self.s.run_once()
        self.assertEqual(self.told, [])
        self.tell_ok = False
        self.pos.edit("bkweb", status="ok", okBy="แคชเชียร์")
        for _ in range(8):
            self.s.run_once()
        self.assertEqual(len(self.told), bs.MAX_TRIES)
        self.told.clear()
        with app._db() as c:
            c.execute("UPDATE reservations SET cust_tries=0")
            c.commit()
        self.tell_ok = True
        self.s.run_once()
        self.s.run_once()
        self.assertEqual(self.told, [("l0123456789abcdef", "CONFIRMED")])

    def test_customer_own_cancel_and_noshow_not_messaged(self):
        self.pos.add(date=self.d1, ref="l0123456789abcdef", src="line")
        self.s.run_once()
        self.pos.edit("bkweb", cancelled=True, cancelBy="ลูกค้า")
        self.s.run_once()
        self.assertEqual(self.told, [])

    def test_noshow_not_messaged(self):
        self.pos.add(date=self.d1, ref="l0123456789abcdef", src="line", status="ok")
        self.s.run_once()
        self.told.clear()
        self.pos.edit("bkweb", cancelled=True, cancelBy="แคชเชียร์", status="noshow")
        self.s.run_once()
        self.assertEqual(self.told, [])

    def test_qa_rows_stay_out(self):
        self.save("[ชุดทดสอบ QA] x")
        self.assertEqual(self.s.push(), 0)


class Chat(Base):
    def setUp(self):
        super().setUp()
        self.t = [1_800_000_000.0]
        self.line, self.fb = [], []
        self.c = bc.BookingChat(db=app._db, form_url=FORM, send_line=lambda u, x: self.line.append((u, x)),
                                send_fb=lambda u, x: self.fb.append((u, x)), shop_phone="094 618 6998", now=lambda: self.t[0], log=lambda m: None)

    def msg(self, text, psid="P1"):
        return self.c.fb_event({"sender": {"id": psid}, "message": {"text": text, "mid": "m"}})

    def test_line_only_answers_the_button(self):
        self.assertIn(FORM + "/l", self.c.line_reply("U1", "จองโต๊ะ"))
        self.assertEqual(self.c.line_reply("U1", "จองโต๊ะครับ"), self.c.line_reply("U1", "จองโต๊ะ"))   # ลิงก์เดิม ไม่ออกใหม่ทุกครั้ง
        self.assertNotIn("U1", self.c.line_reply("U1", "จองโต๊ะ").split(FORM)[1])
        for t in ("📅 จองโต๊ะ", "สนใจจองโต๊ะค่ะ", "จอง", "จองที่นั่ง", "สำรองที่นั่ง", "สำรองโต๊ะ"):
            self.assertIsNotNone(self.c.line_reply("U1", t), t)
        for t in ("จองไว้แล้ว", "จองคิว", "จองวงดนตรี", "สวัสดีครับ", "ยกเลิกจองโต๊ะ", "จองโต๊ะไว้ 5 คน กี่โมงนะ", "ขอเมนูหน่อย"):
            self.assertIsNone(self.c.line_reply("U1", t), t)

    def test_line_off_until_configured(self):
        self.c.form_url = ""
        self.assertIsNone(self.c.line_reply("U1", "จองโต๊ะ"))

    def test_dm_guard_replies_link_but_still_blocks_customer(self):
        sent = []
        ev = NS(source=NS(type="user", user_id="Ucust"), message=NS(type="text", text="จองโต๊ะ"), reply_token="r")
        with mock.patch.object(app, "_booking_chat", self.c), mock.patch.object(app.line_bot_api, "reply_message", lambda t, m: sent.append(m.text)):
            self.assertTrue(app._is_customer_dm(ev))
            ev.message.text = "ร้านเปิดกี่โมง"
            self.assertTrue(app._is_customer_dm(ev))
        self.assertEqual(len(sent), 1)

    def test_fb_topics(self):
        self.assertEqual(self.msg("จองโต๊ะ"), "faq")               # ปุ่มสำเร็จรูปของ Meta ตอบแล้ว
        self.assertEqual(self.msg("ขอจองโต๊ะ 10 คน พรุ่งนี้ค่ะ"), "link")
        for t in ("ร้านเปิดกี่โมง", "ขอยกเลิกจอง", "มีที่จอดรถไหม"):
            self.assertEqual(self.msg(t), "ignore", t)
        self.assertEqual(len(self.fb), 1)

    def test_fb_quiet_after_staff_reply(self):
        self.assertEqual(self.c.fb_event({"recipient": {"id": "P1"}, "message": {"is_echo": True, "text": "สักครู่นะคะ"}}), "muted")
        self.assertEqual(self.msg("ขอจองโต๊ะ 4 คน"), "staff")
        self.t[0] += 13 * 3600
        self.assertEqual(self.msg("ขอจองโต๊ะ 4 คน"), "link")

    def test_fb_own_echo_does_not_mute(self):
        self.msg("ขอจองโต๊ะ 4 คน")
        self.assertEqual(self.c.fb_event({"recipient": {"id": "P1"}, "message": {"is_echo": True, "text": self.fb[0][1]}}), "own")
        self.assertEqual(self.msg("อยากจองอีกโต๊ะ"), "link")

    def test_fb_testers_only(self):
        self.c.fb_testers = {"P9"}
        self.assertEqual(self.msg("ขอจองโต๊ะ 4 คน"), "not-tester")
        self.assertEqual(self.msg("ขอจองโต๊ะ 4 คน", "P9"), "link")

    def test_result_goes_back_to_same_chat(self):
        ref = self.c.line_reply("U1", "จองโต๊ะ").split(FORM + "/")[1].split()[0]
        row = {"customer": "คุณเอ", "resv_date": "2026-12-31", "resv_datetime": "31/12 19:00", "people": "8 คน", "table_no": "B4, B5", "bkey": "k" * 20}
        self.assertTrue(self.c.tell(ref, "CONFIRMED", row))
        u, text = self.line[0]
        self.assertEqual(u, "U1")
        for x in ("31 ธ.ค. 2569", "19:00 น.", "B4, B5", "https://shop.test/#/bk/" + "k" * 20, "094 618 6998"):
            self.assertIn(x, text)

    def test_fb_window_24h(self):
        self.msg("ขอจองโต๊ะ 4 คน")
        ref = self.fb[0][1].split(FORM + "/")[1].split()[0]
        self.t[0] += 25 * 3600
        self.assertTrue(self.c.tell(ref, "CONFIRMED", {}))
        self.assertEqual(len(self.fb), 1)

    def test_webhook_signature(self):
        cl = app.app.test_client()
        body = json.dumps({"entry": []}).encode()
        self.assertEqual(cl.post("/fb/webhook", data=body).status_code, 404)        # ยังไม่ตั้งค่า = ปิด
        sig = "sha256=" + hmac.new(b"sec", body, hashlib.sha256).hexdigest()
        with mock.patch.object(app, "FB_PAGE_TOKEN", "t"), mock.patch.object(app, "FB_APP_SECRET", "sec"), mock.patch.object(app, "FB_VERIFY_TOKEN", "v"):
            self.assertEqual(cl.post("/fb/webhook", data=body, headers={"X-Hub-Signature-256": "sha256=0"}).status_code, 403)
            self.assertEqual(cl.post("/fb/webhook", data=body, headers={"X-Hub-Signature-256": sig}, content_type="application/json").status_code, 200)
            self.assertEqual(cl.get("/fb/webhook?hub.mode=subscribe&hub.verify_token=v&hub.challenge=77").data, b"77")
            self.assertEqual(cl.get("/fb/webhook?hub.mode=subscribe&hub.verify_token=x&hub.challenge=77").status_code, 403)


class Claim(Chat):
    """จองจาก Facebook/เว็บ แล้วกดปุ่มขอรับผลใน LINE หรือ Messenger (เจ้านายสั่ง 29 ธ.ค. 69)"""
    KEY = "1a2b3c4d5e" + "f" * 10

    def add(self, status="PENDING", key=None, by=None):
        with app._db() as c:
            c.insert_returning_id("INSERT INTO reservations (origin_group_id,customer,people,resv_datetime,resv_date,table_no,status,created_at,bkey,confirmed_by) "
                                  "VALUES ('pos','คุณเอ','4 คน','31/12 19:00','2099-12-31','B4',?,?,?,?)", (status, "2026-12-29 10:00:00", key or self.KEY, by))
            c.commit()

    def row(self):
        return dict(app._db().execute("SELECT * FROM reservations ORDER BY id DESC LIMIT 1").fetchone())

    def test_claim_then_result_arrives_in_line(self):
        self.add()
        self.assertEqual(self.c.link_state(self.KEY), {"ok": True, "ready": True, "linked": None, "ref": None, "code": "1a2b3c4d5e", "fb": True})
        self.assertIn("แจ้งผลในแชทนี้", self.c.line_reply("U7", "รับผลการจอง 1a2b3c4d5e"))
        s = self.c.link_state(self.KEY)
        self.assertEqual(s["linked"], "line")
        self.assertRegex(s["ref"], r"^l[0-9a-f]{16}$")        # แก้คำขอใหม่ ฟอร์มส่ง ref นี้ต่อ ไม่ต้องกดซ้ำ
        self.assertTrue(self.c.tell(self.row()["ref"], "CONFIRMED", self.row()))
        self.assertEqual(self.line[0][0], "U7")

    def test_claim_after_shop_answered_gives_result_at_once_no_repeat(self):
        self.add("CONFIRMED", by="LINE: ดอย")
        self.assertIn("ยืนยันการจองแล้ว", self.c.line_reply("U7", "รับผลการจอง 1a2b3c4d5e"))
        self.assertEqual(self.row()["cust_told"], "CONFIRMED")
        self.add("CANCELLED", key="aaaaaaaaaabbbbbbbbbb", by="ลูกค้า")
        self.assertIn("ยกเลิกไปแล้ว", self.c.line_reply("U7", "รับผลการจอง aaaaaaaaaa"))

    def test_wrong_code_and_fetch_first(self):
        self.assertIn("ไม่พบ", self.c.line_reply("U7", "รับผลการจอง 1a2b3c4d5e"))
        self.c.refresh = self.add                             # กดเร็วกว่ารอบเชื่อม → ไปรับจาก POS ก่อน
        self.assertIn("แจ้งผลในแชทนี้", self.c.line_reply("U7", "รับผลการจอง 1a2b3c4d5e"))
        for t in ("รับผลการจอง", "รับผลการจอง 1a2b", "รับผลการจอง %%%%%%%%%%", "รับผลการจอง " + "a" * 20):
            self.assertIsNone(self.c.line_reply("U7", t), t)
        for k in ("", None, "1a2b3c4d5e", "%" * 20, 5, ["x"]):
            self.assertFalse(self.c.link_state(k)["ok"], k)

    def test_messenger_button_existing_new_and_standby(self):
        self.add()
        rf = {"ref": "bk_1a2b3c4d5e", "source": "SHORTLINK", "type": "OPEN_THREAD"}
        self.c.fb_answer = False
        for i, (ev, sb) in enumerate((({"referral": rf}, False), ({"postback": {"payload": "start", "referral": rf}}, False), ({"referral": rf}, True),
                                      ({"message": {"text": "รับผลการจอง 1a2b3c4d5e"}}, False))):
            self.assertEqual(self.c.fb_event({"sender": {"id": f"P{i}"}, **ev}, sb), "claim")
            self.assertEqual((self.fb[-1][0], self.c.link_state(self.KEY)["linked"]), (f"P{i}", "fb"))
        n = len(self.fb)
        self.assertEqual(self.msg("ขอจองโต๊ะ 4 คน"), "listen")      # AI ของ Meta ตอบอยู่ บอทไม่ตอบซ้ำ
        self.assertEqual(self.c.fb_event({"sender": {"id": "P1"}, "referral": {"ref": "promo"}}), "ignore")
        self.assertEqual(len(self.fb), n)

    def test_messenger_book_button(self):
        self.c.fb_answer = False
        ev = {"sender": {"id": "P5"}, "postback": {"title": "จองโต๊ะ", "payload": "book"}}
        self.assertEqual(self.c.fb_event(ev), "link")
        ref = self.fb[-1][1].split(FORM + "/")[1].split()[0]
        self.t[0] += 23 * 3600
        self.assertEqual(self.c.fb_event(ev, True), "link")
        self.t[0] += 2 * 3600                                  # กดปุ่มซ้ำ = ต่อเวลา 24 ชม. ผลยังส่งถึง
        n = len(self.fb)
        self.assertTrue(self.c.tell(ref, "CONFIRMED", {}))
        self.assertEqual((len(self.fb), self.fb[-1][0]), (n + 1, "P5"))
        self.assertEqual(self.c.fb_event({"sender": {"id": "P5"}, "postback": {"payload": "start"}}), "ignore")

    def test_fb_buttons_hidden_until_turned_on(self):
        calls, code = [], [200]
        def rq(how):
            def f(url, headers, json, timeout):
                calls.append((how, url.rsplit("/", 1)[1], json))
                return NS(status_code=code[0], json=lambda: {"error": {"message": "bad"}})
            return f
        self.assertIn("ไม่ครบ", app._fb_setup())
        self.c.fb_public = lambda: app._get_meta("fb_book_public") == "1"
        see = lambda: self.c.link_state(self.KEY)["fb"]
        with mock.patch.multiple(app, FB_PAGE_TOKEN="t", FB_APP_SECRET="s", FB_VERIFY_TOKEN="v"), \
                mock.patch.object(app.requests, "post", rq("post")), mock.patch.object(app.requests, "delete", rq("delete")), \
                mock.patch.object(app.requests, "get", lambda url, **k: NS(status_code=200, json=lambda: {"data": {"is_valid": True, "type": "PAGE", "profile_id": "77", "scopes": ["pages_messaging", "pages_manage_metadata"], "expires_at": 0}})):
            out = app._fb_setup()
            self.assertEqual(out.count("✅"), 4)
            self.assertIn("เลขเพจ 77", out)
            sub = calls[0][2]
            self.assertEqual((sub["object"], sub["verify_token"]), ("page", "v"))
            self.assertTrue(sub["callback_url"].startswith("https://") and sub["callback_url"].endswith("/fb/webhook"))
            self.assertNotIn("จองโต๊ะ", str(calls))               # ผูกเพจแล้วลูกค้ายังไม่เห็นปุ่ม
            self.assertFalse(see())
            code[0] = 400
            self.assertIn("bad", app._fb_setup("on"))
            self.assertFalse(see())
            code[0] = 200
            self.assertEqual(app._fb_setup("on").count("✅"), 3)
            self.assertTrue(see())
            app._fb_setup("off")
            self.assertEqual(calls[-1][0], "delete")
            self.assertFalse(see())

    def test_fb_bad_page_token_stops_early(self):
        bad = NS(status_code=400, json=lambda: {"error": {"message": "expired"}})
        with mock.patch.multiple(app, FB_PAGE_TOKEN="tok", FB_APP_SECRET="s", FB_VERIFY_TOKEN="v"), \
                mock.patch.object(app.requests, "get", lambda *a, **k: bad), mock.patch.object(app.requests, "post", side_effect=AssertionError):
            self.assertIn("expired", app._fb_setup())

    def test_fb_auto_setup_once_per_token_set(self):
        n = []
        with mock.patch.multiple(app, FB_PAGE_TOKEN="a", FB_APP_SECRET="SEC", FB_VERIFY_TOKEN="VER"):
            with mock.patch.object(app, "_fb_setup", lambda a: n.append(a) or "❌ x"):
                app._fb_auto_setup(0); app._fb_auto_setup(0)
            self.assertEqual(n, ["link", "link"])                 # ไม่ผ่าน = ลองใหม่
            with mock.patch.object(app, "_fb_setup", lambda a: n.append(a) or "✅ เพจ: ร้าน"):
                app._fb_auto_setup(0); app._fb_auto_setup(0)
            self.assertEqual(len(n), 3)
            r = app.app.test_client().get("/fb/status")
        self.assertEqual((r.get_json()["setup"], r.get_json()["public"]), (["✅ เพจ: ร้าน"], False))
        self.assertNotIn("SEC", r.get_data(as_text=True))
        self.assertEqual(app._fb_auto_setup(0), "off")

    def test_admin_group_counts_as_admin(self):
        with mock.patch.object(app, "ADMIN_USER_IDS", ["Cmgmt"]):
            self.assertTrue(app._is_admin_event(NS(source=NS(user_id="U1", group_id="Cmgmt"))))
            self.assertFalse(app._is_admin_event(NS(source=NS(user_id="U1", group_id="Cother"))))
            self.assertFalse(app._is_admin_event(NS(source=NS(user_id=None))))

    def test_plain_book_command_always_answered(self):
        self.c.fb_skip = set()
        self.c.fb_event({"recipient": {"id": "P1"}, "message": {"is_echo": True, "text": "กี่ท่านครับ"}})   # พนักงานเพิ่งตอบ
        self.assertEqual(self.msg("ขอจองโต๊ะ 4 คน"), "staff")
        for t in ("จอง", "จองโต๊ะ"):
            self.assertEqual(self.msg(t), "link", t)
        ev = {"sender": {"id": "P1"}, "message": {"text": "จองโต๊ะ"}}
        self.assertEqual(self.c.fb_event(ev, True), "link")
        self.assertEqual(self.c.fb_event({"sender": {"id": "P1"}, "message": {"text": "อยากจอง 5 คน"}}, True), "listen")
        self.c.fb_app_id = "77"
        self.assertEqual(self.c.fb_event({"recipient": {"id": "P2"}, "message": {"is_echo": True, "app_id": 77}}), "own")

    def test_fb_link_sent_as_button_with_fallback(self):
        sent, code = [], [200]
        def post(url, json, **k):
            sent.append(json["message"])
            return NS(status_code=code[0] if "attachment" in json["message"] else 200, text="x")
        with mock.patch.object(app, "BOOK_FORM_URL", FORM), mock.patch.object(app.requests, "post", post):
            text = self.c.link_text(FORM + "/f" + "a" * 16)
            app._fb_send("P1", text)
            p = sent[0]["attachment"]["payload"]
            self.assertEqual((p["buttons"][0]["title"], p["buttons"][0]["url"]), ("จองโต๊ะ", FORM + "/f" + "a" * 16))
            self.assertNotIn("http", p["text"])
            code[0] = 400
            app._fb_send("P1", text)
            self.assertEqual(sent[-1]["text"], text)
            app._fb_send("P1", "ยืนยันแล้ว")
            self.assertEqual(sent[-1]["text"], "ยืนยันแล้ว")

    def test_try_link_before_public(self):
        self.assertEqual(self.c.fb_event({"sender": {"id": "P8"}, "referral": {"ref": "book"}}), "link")   # m.me/...?ref=book
        self.assertIn(FORM + "/f", self.fb[-1][1])

    def test_owner_can_claim_too(self):
        self.add()
        sent = []
        ev = NS(source=NS(type="user", user_id="Uadmin"), message=NS(type="text", text="รับผลการจอง 1a2b3c4d5e"), reply_token="r")
        with mock.patch.object(app, "_booking_chat", self.c), mock.patch.object(app, "ADMIN_USER_IDS", {"Uadmin"}), \
                mock.patch.object(app.line_bot_api, "reply_message", lambda t, m: sent.append(m.text)):
            self.assertTrue(app._is_customer_dm(ev))
            ev.message.text = "จองโต๊ะ"
            self.assertFalse(app._is_customer_dm(ev))          # คำสั่งแอดมินอื่นเดินทางเดิม
        self.assertEqual(len(sent), 1)

    def test_http_state(self):
        self.add()
        with mock.patch.multiple(app, _booking_chat=self.c, BOOK_SYNC=True, BOOK_FORM_URL=FORM):
            cl = app.app.test_client()
            self.assertTrue(cl.post("/book/chat", json={"k": self.KEY}).get_json()["ready"])
            self.assertEqual(cl.options("/book/chat").status_code, 200)
            for bad in ("x", [], None):
                self.assertFalse(cl.post("/book/chat", json=bad).get_json()["ok"])


if __name__ == "__main__":
    unittest.main()
