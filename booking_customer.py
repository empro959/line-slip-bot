"""ฝั่งลูกค้าของระบบจองโต๊ะ: แจกลิงก์ฟอร์มในแชท LINE/Messenger และส่งผลยืนยันกลับแชทเดิม

- ตอบเฉพาะเรื่องจองโต๊ะ เรื่องอื่นเงียบ ปล่อยให้พนักงานตอบเหมือนเดิม
- ลิงก์มีรหัสสุ่ม (ref) แทนตัวลูกค้า — ไม่เอา LINE/Facebook id ใส่ลิงก์ และไม่ส่ง id ไปเก็บใน POS
- LINE: ตอบกลับทันที (reply ฟรี) · ตอนร้านยืนยันส่ง push 1 ข้อความ/จอง
- Messenger: ส่งได้ภายใน 24 ชม. หลังลูกค้าทักล่าสุด (กติกา Meta) เกินนั้นไม่ส่ง ลูกค้าดูผลที่หน้าลิงก์ได้
ไม่รู้จัก LINE SDK/Flask — ผู้เรียกฉีดตัวส่งเข้ามา
"""
import hashlib
import hmac
import re
import secrets
import time

TABLE_SQL = ("CREATE TABLE IF NOT EXISTS booking_links (ref TEXT PRIMARY KEY, channel TEXT, uid TEXT, "
             "created_at {real}, last_in {real}, muted_until {real} DEFAULT 0)")
LINK_REUSE_SEC = 12 * 3600      # คนเดิมถามซ้ำในช่วงนี้ = ลิงก์เดิม
FB_WINDOW_SEC = 24 * 3600 - 300
LINK_KEEP_SEC = 120 * 86400

_CMD = re.compile(r"^(?:ขอ|อยาก|สนใจ)?\s*(?:จอง\s*โต๊ะ|(?:จอง|สำรอง)\s*(?:ที่นั่ง|ที่)|สำรอง\s*โต๊ะ|จอง\s*โต๊ะ\s*/\s*ที่นั่ง|จอง(?=\s*$)|book(?:ing)?(?: a)? table|table booking)"
                  r"\s*(?:ออนไลน์)?\s*(?:ครับ|ค่ะ|คะ|คับ|จ้า|หน่อย|ได้ไหม|ได้มั้ย|please|\s|[.!?🙏])*$", re.I)
_WANT = re.compile(r"จอง|book(?:ing)?\b|reserv", re.I)
_NOT_WANT = re.compile(r"ยกเลิก|เลื่อน|cancel|จองไว้|จองแล้ว|วงดนตรี|สมัครงาน", re.I)


_CLAIM = re.compile(r"รับผลการจอง\s*[:#]?\s*([0-9a-f]{10})(?![0-9a-f])", re.I)
_CLAIM_REF = re.compile(r"^bk_([0-9a-f]{10})$")
CLAIM_LEN = 10
FB_BOOK = "book"      # payload ของปุ่ม 'จองโต๊ะ' ใน Messenger


def claim_code(text):
    """'รับผลการจอง 1a2b3c4d5e' (ปุ่มในหน้าติดตามการจองพิมพ์ให้) → รหัส 10 ตัวแรกของกุญแจใบจอง (สั้นเกินจะใช้เปิดใบจองได้)"""
    m = _CLAIM.search(str(text or ""))
    return m.group(1).lower() if m else None


def is_book_command(text) -> bool:
    """'จองโต๊ะ' ลอยๆ (ปุ่มเมนู/พิมพ์สั้น) — ใช้กับ LINE ที่พนักงานตอบแชทอยู่ จึงไม่แทรกประโยคอื่น"""
    return bool(_CMD.match(re.sub(r"^[^\w\u0E00-\u0E7F]+", "", str(text or ""))))     # ปุ่มเมนูมักมีไอคอนนำหน้า


def wants_booking(text) -> bool:
    """Messenger: ประโยคที่ตั้งใจจองใหม่ ('ขอจองโต๊ะ 10 คนพรุ่งนี้') — ยกเลิก/เลื่อนให้พนักงานตอบ"""
    t = str(text or "")
    return len(t) <= 400 and bool(_WANT.search(t)) and not _NOT_WANT.search(t)


def fb_signature_ok(secret: str, body: bytes, header: str) -> bool:
    if not secret or not header:
        return False
    want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want.encode(), str(header).encode("utf-8"))


class BookingChat:
    def __init__(self, db, form_url, send_line=None, send_fb=None, shop_phone="", fb_skip=("จองโต๊ะ",),
                 fb_testers=(), fb_quiet_sec=12 * 3600, now=time.time, log=print, refresh=None, fb_answer=True, fb_public=lambda: True, fb_app_id=""):
        """send_line(uid, text) · send_fb(psid, text) → โยน error ถ้าส่งไม่ได้
        fb_skip = ข้อความของปุ่มสำเร็จรูป (แบบ ก) ที่ Meta ตอบให้แล้ว บอทไม่ตอบซ้ำ
        refresh() = ไปรับการจองล่าสุดจาก POS เดี๋ยวนี้ (ลูกค้ากดปุ่มเร็วกว่ารอบเชื่อม)
        fb_answer = ตอบข้อความเรื่องจองใน Messenger เองไหม · False = ปล่อยให้ AI ของ Meta ตอบ บอทส่งแค่ผลการจอง
        fb_testers = ถ้าใส่ จะตอบเฉพาะคนในรายชื่อ (ช่วงทดลองกับทีมร้าน)"""
        self.db, self.form_url = db, (form_url or "").strip()
        self.send_line, self.send_fb, self.shop_phone = send_line, send_fb, shop_phone
        self.fb_skip = {self._norm(x) for x in fb_skip if x}
        self.fb_testers, self.fb_quiet_sec = set(fb_testers), fb_quiet_sec
        self.now, self.log = now, log
        self.refresh, self.fb_answer = refresh, fb_answer
        self.fb_app_id = str(fb_app_id or "")
        self.fb_public = fb_public      # แอป Meta เผยแพร่แล้วหรือยัง · ยัง = ลูกค้าไม่เห็นปุ่ม Messenger

    @staticmethod
    def _norm(s):
        return re.sub(r"\s+", "", str(s or "")).lower()

    def _one(self, sql, args):
        with self.db() as c:
            r = c.execute(sql, args).fetchone()
        return dict(r) if r else None

    def _do(self, sql, args):
        with self.db() as c:
            c.execute(sql, args)
            c.commit()

    # ── ลิงก์ ──
    def link_for(self, channel, uid) -> str:
        t = self.now()
        r = self._one("SELECT ref FROM booking_links WHERE channel=? AND uid=? AND created_at>? "
                      "ORDER BY created_at DESC LIMIT 1", (channel, uid, t - LINK_REUSE_SEC))
        ref = r["ref"] if r else secrets.token_hex(8)
        if r:
            self._do("UPDATE booking_links SET last_in=? WHERE ref=?", (t, ref))
        else:
            self._do("INSERT INTO booking_links (ref, channel, uid, created_at, last_in, muted_until) "
                     "VALUES (?,?,?,?,?,0)", (ref, channel, uid, t, t))
        return f"{self.form_url}/{'l' if channel == 'line' else 'f'}{ref}"

    def link_text(self, url) -> str:
        return ("จองโต๊ะ ไส้ย่างซอย ๔ เลือกวัน เวลา โต๊ะจากผังร้าน และสั่งเมนูล่วงหน้าได้ที่ลิงก์นี้ค่ะ\n" + url +
                "\n\nจองสำเร็จเมื่อร้านยืนยันกลับมาในแชทนี้แล้วเท่านั้นค่ะ")

    def cleanup(self):
        self._do("DELETE FROM booking_links WHERE created_at<?", (self.now() - LINK_KEEP_SEC,))

    # ── จองจากที่อื่น (Facebook/เว็บ) แล้วขอรับผลในแชทนี้ ──
    def _by_code(self, code):
        with self.db() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM reservations WHERE bkey LIKE ? ORDER BY id DESC LIMIT 5", (code + "%",)).fetchall()]
        rows = [r for r in rows if str(r.get("bkey") or "").startswith(code)]
        return rows[0] if len(rows) == 1 else None

    def claim(self, channel, uid, code) -> str:
        """ผูกแชทนี้กับใบจอง → ข้อความตอบ (ตอบไปแล้ว = บอกผลเลย ไม่ต้องรอส่งอีกรอบ)"""
        r = self._by_code(code)
        if not r and self.refresh:
            self.refresh()
            r = self._by_code(code)
        if not r:
            return "ไม่พบการจองนี้ค่ะ ลองเปิดหน้าติดตามการจองแล้วกดปุ่มรับผลอีกครั้ง" + (f" หรือโทร {self.shop_phone}" if self.shop_phone else "")
        ref = self.link_for(channel, uid).rsplit("/", 1)[1]
        self._do("UPDATE reservations SET ref=?, cust_tries=0 WHERE id=?", (ref, r["id"]))
        st = r.get("status")
        if st in ("CONFIRMED", "CANCELLED"):
            # เทียบสถานะเดิม: ถ้าร้านเพิ่งเปลี่ยนระหว่างนี้ ปล่อยให้รอบแจ้งผลส่งของใหม่ให้
            self._do("UPDATE reservations SET cust_told=? WHERE id=? AND status=?", (st, r["id"], st))
            return "การจองนี้ยกเลิกไปแล้วค่ะ" if st == "CANCELLED" and r.get("confirmed_by") == "ลูกค้า" else self.result_text(st, r)
        self._do("UPDATE reservations SET cust_told=NULL WHERE id=? AND status=?", (r["id"], st))
        when = " ".join(x for x in (self._thai_date(r.get("resv_date")), self._hhmm(r.get("resv_datetime"))) if x)
        return (f"ได้รับแล้วค่ะ การจองของ {r.get('customer') or 'ลูกค้า'}\n{when} · {r.get('people') or ''}".rstrip(" ·")
                + "\n\nตอนนี้รอร้านยืนยัน เมื่อร้านตอบจะแจ้งผลในแชทนี้ค่ะ")

    def chat_of(self, ref):
        """ref ของใบจอง → 'line' / 'fb' / None (ไม่มีแชทให้ส่งผล)"""
        r = self._one("SELECT channel FROM booking_links WHERE ref=?", (re.sub(r"^[lf](?=[0-9a-f]{16}$)", "", ref or ""),)) if ref else None
        return r["channel"] if r else None

    def link_state(self, key) -> dict:
        """หน้าติดตามการจองถามว่าใบนี้มีแชทรับผลหรือยัง (ต้องมีกุญแจเต็ม)"""
        if not re.fullmatch(r"[0-9a-f]{16,40}", str(key or "")):
            return {"ok": False}
        r = self._one("SELECT ref FROM reservations WHERE bkey=? LIMIT 1", (key,))
        ch = self.chat_of(r["ref"]) if r else None
        return {"ok": True, "ready": bool(r), "linked": ch, "ref": r["ref"] if ch else None, "code": key[:CLAIM_LEN],
                "fb": bool(self.send_fb and not self.fb_testers and self.fb_public())}

    # ── LINE ──
    def line_reply(self, uid, text):
        """ข้อความที่จะ reply (ฟรี) หรือ None = เงียบ"""
        if self.form_url and uid and claim_code(text):
            return self.claim("line", uid, claim_code(text))
        if not self.form_url or not uid or not is_book_command(text):
            return None
        return self.link_text(self.link_for("line", uid))

    # ── Messenger ──
    def fb_event(self, ev, standby=False) -> str:
        """หนึ่ง messaging event → ทำอะไรไป (ไว้ log/เทสต์) · standby = AI ของ Meta/คนอื่นถือแชทอยู่ เราแค่ฟัง"""
        msg = ev.get("message") or {}
        text = msg.get("text") or ""
        who = (ev.get("sender") or {}).get("id")
        if who and self.form_url and self.send_fb and not msg.get("is_echo"):
            # กดปุ่ม 'รับผลทาง Messenger' (m.me?ref=bk_...) : แชทเดิม = referral · แชทใหม่ = postback เริ่มต้นใช้งาน
            rf = (ev.get("referral") or (ev.get("postback") or {}).get("referral") or msg.get("referral") or {}).get("ref")
            m = _CLAIM_REF.match(str(rf or ""))
            code = m.group(1) if m else claim_code(text)
            if code:
                self.send_fb(who, self.claim("fb", who, code))
                return "claim"
            if FB_BOOK in ((ev.get("postback") or {}).get("payload"), rf) and not (self.fb_testers and who not in self.fb_testers):
                # ปุ่ม 'จองโต๊ะ' ในแชท (คำถามเริ่มแชท/เมนู): ลูกค้ากดเองชัดเจน ตอบเสมอแม้ AI ของ Meta ตอบแชทอยู่ · ลิงก์ผูกแชทนี้ ผลจึงกลับมาเอง
                self.send_fb(who, self.link_text(self.link_for("fb", who)))
                self._do("UPDATE booking_links SET last_in=? WHERE channel='fb' AND uid=?", (self.now(), who))
                return "link"
        if msg.get("is_echo"):
            # ข้อความที่เพจส่งออก: มีลิงก์ฟอร์ม = บอท/ปุ่มสำเร็จรูปส่ง · นอกนั้น = พนักงานตอบเอง → บอทหยุด
            psid = (ev.get("recipient") or {}).get("id")
            if not psid or not self.form_url or self.form_url in text or msg.get("metadata") == "syp4-book" \
                    or (self.fb_app_id and str(msg.get("app_id") or "") == self.fb_app_id):
                return "own"
            self._mute(psid)
            return "muted"
        psid = (ev.get("sender") or {}).get("id")
        if not psid or not text or not self.form_url:
            return "ignore"
        self._do("UPDATE booking_links SET last_in=? WHERE channel='fb' AND uid=?", (self.now(), psid))
        cmd = is_book_command(text)          # 'จองโต๊ะ' ลอยๆ = ขอลิงก์ชัดเจน ตอบเสมอ แม้พนักงาน/AI ของ Meta คุยอยู่
        if not self.fb_answer or (standby and not cmd):
            return "listen"
        if self.fb_testers and psid not in self.fb_testers:
            return "not-tester"
        if self._norm(text) in self.fb_skip:
            return "faq"
        if not wants_booking(text):
            return "ignore"
        r = self._one("SELECT MAX(muted_until) m FROM booking_links WHERE channel='fb' AND uid=?", (psid,))
        if r and (r["m"] or 0) > self.now() and not cmd:
            return "staff"
        self.send_fb(psid, self.link_text(self.link_for("fb", psid)))
        return "link"

    def _mute(self, psid):
        if not self._one("SELECT ref FROM booking_links WHERE channel='fb' AND uid=? LIMIT 1", (psid,)):
            # ยังไม่เคยแจกลิงก์: จดแถวไว้ให้รู้ว่าพนักงานคุยอยู่ (last_in=0 เพราะนี่ไม่ใช่ลูกค้าทัก)
            self._do("INSERT INTO booking_links (ref, channel, uid, created_at, last_in, muted_until) "
                     "VALUES (?,?,?,?,0,0)", (secrets.token_hex(8), "fb", psid, self.now()))
        self._do("UPDATE booking_links SET muted_until=? WHERE channel='fb' AND uid=?",
                 (self.now() + self.fb_quiet_sec, psid))

    # ── ผลการจอง → ลูกค้า ──
    def tell(self, ref, status, row) -> bool:
        r = self._one("SELECT * FROM booking_links WHERE ref=?", (re.sub(r"^[lf](?=[0-9a-f]{16}$)", "", ref or ""),))
        if not r:
            return True                       # ลิงก์กลาง (ไม่ได้มาจากแชท) ไม่มีที่ให้ส่ง ลูกค้าดูผลที่หน้าเว็บ
        text = self.result_text(status, row)
        if r["channel"] == "fb":
            if not self.send_fb:
                return False
            if self.now() - (r["last_in"] or 0) > FB_WINDOW_SEC:
                self.log(f"[book-chat] เกิน 24 ชม. ส่ง Messenger ไม่ได้ ref=…{r['ref'][-4:]}")
                return True
            self.send_fb(r["uid"], text)
        else:
            if not self.send_line:
                return False
            self.send_line(r["uid"], text)
        return True

    def result_text(self, status, row) -> str:
        when = " ".join(x for x in (self._thai_date(row.get("resv_date")), self._hhmm(row.get("resv_datetime"))) if x)
        lines = ["✅ ยืนยันการจองแล้วค่ะ" if status == "CONFIRMED" else "ขออภัยค่ะ ร้านรับการจองนี้ไม่ได้"]
        if row.get("customer"):
            lines.append(f"ชื่อ: {row['customer']}")
        lines.append(f"วันเวลา: {when}")
        if row.get("people"):
            lines.append(f"จำนวน: {row['people']}")
        if status == "CONFIRMED" and row.get("table_no"):
            lines.append(f"ที่นั่ง: {row['table_no']}")
        if status == "CONFIRMED" and row.get("pre_n"):
            lines.append(f"เมนูล่วงหน้า: {row['pre_n']} รายการ")
        if row.get("bkey") and self.form_url:
            lines.append(f"ดูการจอง: {self.form_url.replace('#/book', '#/bk')}/{row['bkey']}")
        if self.shop_phone:
            lines.append(f"ติดต่อร้าน: {self.shop_phone}")
        return "\n".join(lines)

    @staticmethod
    def _hhmm(s):
        m = re.search(r"\d{1,2}:\d{2}", str(s or ""))
        return f"{m.group(0)} น." if m else ""

    @staticmethod
    def _thai_date(s):
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})$", str(s or ""))
        if not m:
            return ""
        mon = ("ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")
        return f"{int(m.group(3))} {mon[int(m.group(2)) - 1]} {int(m.group(1)) + 543}"
