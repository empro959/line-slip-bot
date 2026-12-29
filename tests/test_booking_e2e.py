"""ลูกค้าทักแชท → ลิงก์ → ฟอร์ม (ฟังก์ชัน POS จริงบน Postgres ในเครื่อง) → แคชเชียร์ยืนยัน → ข้อความกลับแชทเดิม

LINE/Meta เป็นเซิร์ฟเวอร์จำลองในเครื่อง รับ HTTP จริงจาก SDK/requests · รันเมื่อ BOOK_TEST_PG=1 เท่านั้น
"""
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import test_payable  # noqa: F401
import app
import booking_customer as bc
from booking_tables import parse_tables
import booking_sync as bs
from test_booking import FORM, Base, PgPos

SECRET, FBSEC = "line-secret", "fb-secret"


class Api(BaseHTTPRequestHandler):
    got = []

    def _do(self):
        n = int(self.headers.get("content-length") or 0)
        Api.got.append((self.path, json.loads(self.rfile.read(n) or b"{}"), self.headers.get("authorization")))
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"name": "ไส้ย่างซอย 4"}).encode())

    do_POST = do_GET = _do

    def log_message(self, *a):
        pass


@unittest.skipUnless(os.environ.get("BOOK_TEST_PG"), "ต้องมี Postgres ในเครื่อง")
class E2E(Base):
    def setUp(self):
        super().setUp()
        Api.got = []
        self.srv = HTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        self.pos = PgPos()
        self.chat = bc.BookingChat(db=app._db, form_url=FORM, send_line=lambda u, t: app._push(u, app.TextSendMessage(text=t)),
                                   send_fb=app._fb_send, shop_phone="094 618 6998", log=lambda m: None)
        self.sync = bs.BookingSync(db=app._db, tz=app.TZ, pos_call=self.pos, get_meta=app._get_meta, set_meta=app._set_meta,
                                   dest_group=lambda a: "Gbar", tell_customer=self.chat.tell, log=lambda m: None)
        api = app.LineBotApi("tok", endpoint=self.url)
        self.ps = [mock.patch.object(app, k, v) for k, v in dict(
            line_bot_api=api, _push_apis=[api], _booking_chat=self.chat, LINE_SECRET=SECRET, FB_GRAPH=self.url, FB_PAGE_TOKEN="PT",
            FB_APP_SECRET=FBSEC, FB_VERIFY_TOKEN="v", BOOK_FORM_URL=FORM, BOOK_SYNC=True, _pos_book_call=self.pos).items()]
        self.ps.append(mock.patch.object(app.handler.parser.signature_validator, "channel_secret", SECRET.encode()))
        for p in self.ps:
            p.start()
        self.cl = app.app.test_client()

    def tearDown(self):
        for p in self.ps:
            p.stop()
        self.srv.shutdown()
        self.srv.server_close()

    def line_says(self, text, uid="U" + "a" * 32, mid="1", secret=SECRET):
        body = json.dumps({"destination": "x", "events": [{"type": "message", "mode": "active", "timestamp": 1, "webhookEventId": "w" + mid,
                           "deliveryContext": {"isRedelivery": False}, "replyToken": "rt", "source": {"type": "user", "userId": uid},
                           "message": {"id": mid, "type": "text", "text": text}}]}).encode()
        return self.cl.post("/callback", data=body, headers={"X-Line-Signature": base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()})

    def fb_says(self, text, psid="PS1", mid="m1", echo=False, **more):
        a, b = ({"id": "PAGE"}, {"id": psid}) if echo else ({"id": psid}, {"id": "PAGE"})
        body = json.dumps({"object": "page", "entry": [{"messaging": [{"sender": a, "recipient": b, "message": {"mid": mid, **({"text": text} if text else {}), **({"is_echo": True} if echo else {}), **more}}]}]}).encode()
        r = self.cl.post("/fb/webhook", data=body, content_type="application/json", headers={"X-Hub-Signature-256": "sha256=" + hmac.new(FBSEC.encode(), body, hashlib.sha256).hexdigest()})
        time.sleep(0.25)
        return r

    def book(self, ref, table):
        r = self.pos.q("select book_request(%s::jsonb)", json.dumps({"name": "คุณลูกค้า", "phone": "0812345678", "date": self.d1, "time": "19:00", "guests": 4 * len(parse_tables(table)),   # โต๊ะละ 4 คน
                       "tables": table, "consent": True, "ref": ref, "items": [{"itemId": self.pos.q("select book_menu()->'menu'->0->>'id'"), "qty": 2, "v": 0, "c": self.pos.q("select book_menu()->'menu'->0->'choices'->>0")}]}))
        self.assertTrue(r["ok"], r)
        return r["key"]

    def confirm(self, key):
        b = next(x for x in self.pos._all() if x.get("key") == key)
        self.pos.edit(b["id"], status="ok", okBy="แคชเชียร์")

    @staticmethod
    def ref(text):
        return re.search(re.escape(FORM) + r"/([lf][0-9a-f]{16})", text).group(1)

    def test_line_whole_path(self):
        self.assertEqual(self.line_says("จองโต๊ะ").status_code, 200)
        path, body, _ = Api.got[-1]
        self.assertEqual(path, "/v2/bot/message/reply")        # ตอบแบบ reply = ไม่กินโควตา
        key = self.book(self.ref(body["messages"][0]["text"]), "A1")
        self.sync.run_once()
        n = len(Api.got)
        self.confirm(key)
        self.sync.run_once()
        self.sync.run_once()
        out = [x for x in Api.got[n:] if "quota" not in x[0]]      # อ่านโควตา ไม่ใช่การส่ง
        self.assertEqual([x[0] for x in out], ["/v2/bot/message/push"])       # ส่งครั้งเดียว
        self.assertEqual(out[0][1]["to"], "U" + "a" * 32)
        t = out[0][1]["messages"][0]["text"]
        for x in ("ยืนยันการจองแล้ว", "A1", "เมนูล่วงหน้า: 1 รายการ", "#/bk/" + key):
            self.assertIn(x, t)

    def test_line_other_chat_untouched_and_forged_rejected(self):
        self.line_says("ร้านเปิดกี่โมงคะ", mid="2")
        self.assertEqual(Api.got, [])
        self.assertEqual(self.line_says("จองโต๊ะ", mid="3", secret="ปลอม").status_code, 400)
        self.assertEqual(Api.got, [])

    def test_messenger_whole_path(self):
        self.fb_says("ขอจองโต๊ะ 4 คนพรุ่งนี้ค่ะ")
        path, body, auth = Api.got[-1]
        self.assertEqual((path, body["recipient"]["id"], auth), ("/me/messages", "PS1", "Bearer PT"))
        n = len(Api.got)
        self.fb_says("ขอจองโต๊ะ 4 คนพรุ่งนี้ค่ะ")          # Meta ส่งซ้ำ
        self.fb_says(None, mid="m2", echo=True, app_id=int(app.FB_APP_ID), attachments=[{"type": "template"}])     # ปุ่มที่บอทส่งเอง ไม่ใช่พนักงานตอบ
        self.assertEqual(len(Api.got), n)
        key = self.book(self.ref(json.dumps(body["message"])), "A2")
        self.sync.run_once()
        self.confirm(key)
        self.sync.run_once()
        self.assertEqual(Api.got[-1][1]["recipient"]["id"], "PS1")
        self.assertIn("ยืนยันการจองแล้ว", Api.got[-1][1]["message"]["text"])

    def test_two_channels_same_table_only_first_wins(self):
        self.line_says("จองโต๊ะ", mid="5")
        a = self.ref(Api.got[-1][1]["messages"][0]["text"])
        self.fb_says("ขอจองโต๊ะค่ะ พรุ่งนี้", mid="m9")
        b = self.ref(json.dumps(Api.got[-1][1]["message"]))
        self.book(a, "B4-B6")
        r = self.pos.q("select book_request(%s::jsonb)", json.dumps({"name": "x", "phone": "0899999999", "date": self.d1, "time": "12:00", "guests": 2, "tables": "B5", "consent": True, "ref": b}))
        self.assertFalse(r["ok"])

    def test_health_command(self):
        with mock.patch.object(app, "ADMIN_USER_IDS", ["U" + "b" * 32]):
            self.line_says("เช็คระบบจอง", uid="U" + "b" * 32, mid="7")
        t = Api.got[-1][1]["messages"][0]["text"]
        for x in ("✅ ลิงก์ฟอร์ม", "✅ เชื่อม POS", "✅ Facebook: เพจ"):
            self.assertIn(x, t)
        self.assertNotIn("PT", t)
