"""พนักงานตอบคำขอจองจาก LINE (29 ธ.ค. 69): การ์ดแจ้งเตือน + ปุ่ม ยืนยัน/แก้ไข/ปฏิเสธ + หน้าแก้ไขบนเว็บ

หลัก:
  - POS คือสมุดจองกลาง: กดปุ่ม → แก้ที่ POS ก่อน (ล็อกแถว ตรวจยกเลิก/โต๊ะซ้ำ/มัดจำในคราวเดียว) สำเร็จแล้วค่อยจดฝั่งบอท
    → POS ต่อไม่ได้ = บอกตรงๆ ว่ายังไม่ได้ยืนยัน ไม่หลอกว่าสำเร็จ
  - การ์ดใบแรก 1 ครั้ง + เตือนซ้ำ 1 ครั้งหลัง 15 นาที (push กินโควตา × จำนวนคนในกลุ่ม) · ตอบปุ่มใช้ reply (ฟรี)
  - หน้าแก้ไขเปิดด้วยลิงก์ที่เซ็นด้วยรหัสลับของบอท ใช้ได้ถึงสิ้นวันงาน
ไม่รู้จัก LINE SDK/Flask — คืนเป็น dict ('text' หรือ 'flex') ให้ผู้เรียกแปลง
"""
import hashlib
import hmac
import json
import re
from datetime import datetime, timedelta

REMIND_MIN = 15
MAX_TRIES = 5
PINK, GREEN, RED, GREY = "#C8226C", "#1B8A4B", "#B3261E", "#6B646C"
SRC = {"line": "LINE", "fb": "Facebook", "web": "ฟอร์มเว็บ", "online": "บัตรสมาชิก"}
_WD = ("จันทร์", "อังคาร", "พุธ", "พฤหัส", "ศุกร์", "เสาร์", "อาทิตย์")
_MON = ("ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค.")


def thai_day(s) -> str:
    try:
        d = datetime.strptime(str(s), "%Y-%m-%d")
    except ValueError:
        return str(s or "-")
    return f"{_WD[d.weekday()]} {d.day} {_MON[d.month - 1]} {(d.year + 543) % 100}"


def _num(v) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _money(v) -> str:
    return f"฿{_num(v):,}"


def _phone(p) -> str:
    p = re.sub(r"\D", "", str(p or ""))
    return f"{p[:3]}-{p[3:6]}-{p[6:]}" if len(p) == 10 else p


SEAT = 4      # 1 โต๊ะนั่งได้ 4 คน (เจ้านายสั่ง 29/12/69 20:02 · ทุกโต๊ะเท่ากัน)


def seat_check(b) -> str:
    """จำนวนโต๊ะไม่พอดีกับคน → ข้อความเตือน · พอดี/ขอแบบโซน/ไม่ระบุ → '' """
    from booking_tables import parse_tables
    n, g = len(parse_tables(b.get("tables") or "")), _num(b.get("guests"))
    if not n or g < 1:
        return ""
    need = -(-g // SEAT)
    if n == need:
        return ""
    return f"⚠️ {g} คน {'ต้องใช้' if n < need else 'ใช้ได้'} {need} โต๊ะ (โต๊ะละ {SEAT} คน) · เลือกไว้ {n}"


def place(b) -> str:
    return b.get("tables") or b.get("zone") or "ให้ร้านเลือกให้"


def brief(b) -> str:
    return " · ".join(x for x in (b.get("name") or "ไม่ระบุชื่อ", f"{thai_day(b.get('date'))} {b.get('time') or ''}".strip(),
                                  f"{b.get('guests') or '?'} คน", place(b)) if x)


def _t(text, **kw):
    return {"type": "text", "text": str(text) or "-", "wrap": True, **kw}


def _btn(label, action, style="secondary", color=None):
    return {"type": "button", "style": style, "height": "sm", "action": {**action, "label": label}, **({"color": color} if color else {})}


def _pb(act, rid):
    return {"type": "postback", "data": f"bkst:{act}:{rid}"}


def _bubble(title, sub, body, footer, color=PINK):
    return {"type": "bubble", "header": {"type": "box", "layout": "vertical", "backgroundColor": color, "paddingAll": "14px", "contents": [
        _t(title, weight="bold", size="lg", color="#FFFFFF"), _t(sub, size="sm", color="#FFFFFF")]},
        "body": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "14px", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}}


class BookingStaff:
    def __init__(self, db, tz, pos_call, sync, push, edit_url="", secret="", log=print, now=None, chat_of=None):
        """push(กลุ่ม, [ข้อความ dict]) · sync = BookingSync (จดผลจาก POS + แจ้งลูกค้า) · edit_url = หน้าแก้ไขบนเว็บ (ว่าง = ไม่มีปุ่มแก้ไข)"""
        self.db, self.tz, self.pos_call, self.sync, self.push = db, tz, pos_call, sync, push
        self.edit_url, self.secret, self.log = edit_url, secret, log
        self.chat_of = chat_of or (lambda ref: {"l": "line", "f": "fb"}.get(str(ref or "")[:1]))
        self._clock = now or (lambda: datetime.now(tz))

    # ── ฐานข้อมูลบอท ──
    def _q(self, sql, args=()):
        with self.db() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def row(self, rid):
        r = self._q("SELECT * FROM reservations WHERE id=?", (rid,))
        return r[0] if r else None

    def _set(self, rid, **kw):
        with self.db() as c:
            c.execute(f"UPDATE reservations SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), rid))
            c.commit()

    # ── ลิงก์หน้าแก้ไข ──
    def token(self, rid) -> str:
        return f"{rid}-{hmac.new(self.secret.encode(), f'bkst:{rid}'.encode(), hashlib.sha256).hexdigest()[:32]}"

    def by_token(self, k):
        """รหัสถูกและยังไม่เลยวันงาน → แถวจอง · ไม่งั้น None"""
        m = re.fullmatch(r"(\d{1,12})-([0-9a-f]{32})", str(k or ""))
        if not (self.secret and m and hmac.compare_digest(self.token(int(m.group(1))), m.group(0))):
            return None
        r = self.row(int(m.group(1)))
        if not r or not r.get("pos_id") or (r.get("resv_date") or "") < self._clock().date().isoformat():
            return None
        return r

    # ── การ์ด ──
    def card(self, rid, b, title="คำขอจองใหม่", cancel_req=False):
        at = _num(b.get("at"))
        when = datetime.fromtimestamp(at / 1000, self.tz).strftime(" · ส่งมา %H:%M น.") if at else ""
        body = []
        for k, v in (("ชื่อ", b.get("name")), ("โทร", _phone(b.get("phone"))), ("วันเวลา", f"{thai_day(b.get('date'))} · {b.get('time') or '-'} น."),
                     ("จำนวน", f"{b.get('guests') or '?'} คน"), ("โต๊ะ", place(b)), ("หมายเหตุ", b.get("note"))):
            if not v:
                continue
            val = _t(v, weight="bold", flex=5)
            if k == "โทร":
                val.update(color="#17508F", decoration="underline", action={"type": "uri", "label": "โทร", "uri": "tel:" + re.sub(r"\D", "", b["phone"])})
            body.append({"type": "box", "layout": "baseline", "contents": [_t(k, size="sm", color=GREY, flex=2), val]})
        if seat_check(b):
            body.append(_t(seat_check(b), weight="bold", color=RED, size="sm"))
        dep = _num(b.get("deposit"))
        if dep:
            body.append(_t(f"มัดจำ {_money(dep)} · {'รับแล้ว' if b.get('depositPaid') else 'ยังไม่ได้รับ'}", weight="bold",
                           color=GREEN if b.get("depositPaid") else RED))
        items = b.get("items") or []
        if items:
            total = sum(float(i.get("price") or 0) * _num(i.get("qty")) for i in items)
            body += [{"type": "separator", "margin": "md"}, _t(f"เมนูล่วงหน้า {len(items)} รายการ · {_money(total)}", weight="bold", margin="md")]
            body += [_t(f"{_num(i.get('qty'))} × {i.get('name')}" + (f" ({i['note']})" if i.get("note") else ""), size="sm") for i in items[:15]]
            if len(items) > 15:
                body.append(_t(f"และอีก {len(items) - 15} รายการ ดูได้ใน POS", size="sm", color=GREY))
        if cancel_req:
            foot = [_btn("ยกเลิกตามที่ลูกค้าขอ", _pb("cx", rid), "primary", RED), _btn("ไม่ยกเลิก", _pb("keep", rid))]
        else:
            foot = [_btn("ยืนยันการจอง", _pb("ok", rid), "primary", GREEN)]
            if self.edit_url:
                foot.append(_btn("แก้ไข", {"type": "uri", "uri": f"{self.edit_url}/{self.token(rid)}"}))
            foot.append(_btn("ปฏิเสธ", _pb("no", rid)))
        return {"flex": _bubble(title, "มาจาก " + SRC.get(b.get("src"), "ร้าน") + when, body, foot, RED if cancel_req else PINK),
                "alt": f"{title}: {brief(b)}"[:390]}

    # ── แจ้งเตือน (เรียกทุกนาทีหลังรับข้อมูลจาก POS) ──
    def announce(self) -> int:
        now = self._clock()
        n = 0
        for r in self._q("SELECT * FROM reservations WHERE origin_group_id='pos' AND notify_group_id IS NOT NULL AND pos_id IS NOT NULL "
                         "AND resv_date >= ? AND COALESCE(staff_tries,0) < ? AND ((status='PENDING' AND COALESCE(staff_told,0) < 2) "
                         "OR (status='CONFIRMED' AND cxl_req IS NOT NULL AND COALESCE(cxl_told,'') != cxl_req)) ORDER BY id",
                         (now.date().isoformat(), MAX_TRIES)):
            cxl = r["status"] == "CONFIRMED"
            told = _num(r.get("staff_told"))
            if not cxl and told == 1:
                try:
                    if now - datetime.strptime(r["reminded_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=self.tz) < timedelta(minutes=REMIND_MIN):
                        continue
                except (TypeError, ValueError):
                    pass
            try:
                got = self.pos_call("bot_booking_get", [r["pos_id"]])
                b = got.get("booking") or {}
                if not got.get("ok") or b.get("cancelled") or (not cxl and b.get("status") != "request") or (cxl and not b.get("cancelReq")):
                    continue                 # เพิ่งเปลี่ยนใน POS รอบรับข้อมูลถัดไปจะจดเอง
                title = "ลูกค้าขอยกเลิก" if cxl else "ยังไม่มีใครตอบคำขอจองนี้" if told else "คำขอจองใหม่"
                self.push(r["notify_group_id"], [self.card(r["id"], b, title, cxl)])
            except Exception as e:  # noqa: BLE001 — ใบเดียวพังต้องไม่ขวางใบอื่น
                self._set(r["id"], staff_tries=_num(r.get("staff_tries")) + 1)
                self.log(f"[book-staff] แจ้งจอง #{r['id']} เข้ากลุ่มไม่ได้: {str(e)[:150]}")
                continue
            if cxl:
                self._set(r["id"], cxl_told=r["cxl_req"], staff_tries=0)
            else:
                self._set(r["id"], staff_told=told + 1, reminded_at=now.strftime("%Y-%m-%d %H:%M:%S"), staff_tries=0)
            n += 1
        return n

    # ── เขียน POS แล้วจดผลฝั่งบอท ──
    def _put(self, r, who, st, **opt):
        res = self.pos_call("bot_booking_put", [json.dumps({"ext": str(r["id"]), "id": r["pos_id"], "live": True, "by": who, "set": st, **opt}, ensure_ascii=False)])
        if res.get("ok"):
            self.sync.apply(res["booking"])
        return res

    def _chat(self, r):
        """แชทที่จะส่งผลให้ลูกค้า — อ่านจากฝั่งบอท เพราะลูกค้าผูกแชททีหลังได้ (ปุ่มรับผลในหน้าติดตาม)"""
        return self.chat_of((self.row(r["id"]) or r).get("ref"))

    def _told(self, b, r) -> str:
        return {"line": "ระบบกำลังส่งข้อความบอกลูกค้าใน LINE", "fb": "ระบบกำลังส่งข้อความบอกลูกค้าใน Facebook"}.get(
            self._chat(r), f"ลูกค้าไม่ได้จองผ่านแชท ช่วยโทรบอกลูกค้าที่ {_phone(b.get('phone')) or '-'}")

    @staticmethod
    def _refund(b) -> str:
        return f"\n⚠️ รับมัดจำ {_money(b.get('deposit'))} แล้ว ร้านเป็นฝ่ายยกเลิก ต้องคืนลูกค้าเต็มจำนวน" if b.get("depositPaid") and _num(b.get("deposit")) else ""

    def allowed(self, rid, group) -> bool:
        r = self.row(rid)
        return bool(r and group and group in (r.get("notify_group_id"), r.get("origin_group_id")))

    def press(self, act, rid, who):
        """กดปุ่มบนการ์ด → ข้อความตอบกลับ (dict) หรือ None = เงียบ (มีคนทำไปแล้ว)"""
        r = self.row(rid)
        if not r or not r.get("pos_id"):
            return {"text": f"ไม่พบการจอง #{rid}"}
        try:
            return self._press(act, r, who)
        except Exception as e:  # noqa: BLE001
            self.log(f"[book-staff] กด {act} จอง #{rid} ไม่สำเร็จ: {str(e)[:150]}")
            return {"text": "ต่อระบบ POS ไม่ได้ ยังไม่ได้บันทึก กดใหม่อีกครั้งใน 1 นาที"}

    def _press(self, act, r, who):
        rid = r["id"]
        got = self.pos_call("bot_booking_get", [r["pos_id"]])
        if not got.get("ok"):
            return {"text": "ไม่พบการจองนี้ใน POS แล้ว"}
        b = got["booking"]
        if b.get("cancelled"):
            return {"text": ("ลูกค้ายกเลิกหรือแก้คำขอนี้ไปแล้ว ดูการ์ดใบใหม่แทน" if b.get("cancelBy") == "ลูกค้า" else "การจองนี้ถูกยกเลิกไปแล้ว") + "\n" + brief(b)}
        done = b.get("status") != "request"
        if act in ("ok", "dep"):
            if done:
                return None                  # มีคนยืนยันไปแล้ว กดซ้ำ = เงียบ (กติกาเดิมของเจ้าของ กันข้อความรก)
            res = self._put(r, who, {"state": "C", **({"dep": True} if act == "dep" else {})}, needdep=True)
            if res.get("ok"):
                b = res["booking"]
                dep = "\nมัดจำรับแล้ว · แคชเชียร์อย่าลืมลงบัญชีใน POS หน้า จอง/เหมา" if act == "dep" else ""
                return {"text": f"✅ ยืนยันการจองแล้ว โดย {who}\n{brief(b)}{dep}\n{self._told(b, r)}"}
            if res.get("error") == "deposit":
                return {"flex": _bubble("ต้องรับมัดจำก่อน", brief(b), [_t(f"มัดจำ {_money(res.get('amount'))} ยังไม่ได้รับ", weight="bold"),
                        _t("กดปุ่มนี้เมื่อได้รับเงินจริงแล้วเท่านั้น", size="sm", color=GREY)], [_btn("รับมัดจำแล้ว ยืนยัน", _pb("dep", rid), "primary", GREEN)]),
                        "alt": "ต้องรับมัดจำก่อนยืนยัน"}
        elif act == "no":
            return {"flex": _bubble("ยกเลิกการจองที่ยืนยันแล้ว?" if done else "ปฏิเสธคำขอจองนี้?", brief(b),
                    [_t("ลูกค้าจะได้ข้อความว่าร้านรับการจองนี้ไม่ได้" if self._chat(r) else "ลูกค้าไม่ได้จองผ่านแชท ต้องโทรบอกเอง", size="sm")]
                    + ([_t(self._refund(b).strip(), weight="bold", color=RED)] if self._refund(b) else []),
                    [_btn("ใช่ ยกเลิก" if done else "ใช่ ปฏิเสธ", _pb("noyes", rid), "primary", RED)], RED), "alt": "ยืนยันการปฏิเสธคำขอจอง"}
        elif act == "noyes":
            res = self._put(r, who, {"state": "X"})
            if res.get("ok"):
                return {"text": f"❌ {'ยกเลิก' if done else 'ปฏิเสธ'}การจองแล้ว โดย {who}\n{brief(b)}\n{self._told(b, r)}{self._refund(b)}"}
        elif act in ("cx", "keep"):
            if not b.get("cancelReq"):
                return None
            res = self._put(r, who, {"state": "X"} if act == "cx" else {"keep": True}, **({"cust": True} if act == "cx" else {}))
            if res.get("ok"):
                if act == "keep":
                    return {"text": f"คงการจองไว้ โดย {who}\n{brief(b)}\nช่วยโทรคุยกับลูกค้าที่ {_phone(b.get('phone')) or '-'}"}
                keep = f"\nมัดจำ {_money(b.get('deposit'))} ไม่คืนตามกติการ้าน" if b.get("depositPaid") and _num(b.get("deposit")) else ""
                return {"text": f"❌ ยกเลิกตามที่ลูกค้าขอแล้ว โดย {who}\n{brief(b)}{keep}"}
        else:
            return None
        if res.get("error") == "cancelled":
            return {"text": "ลูกค้าเพิ่งยกเลิกหรือแก้คำขอนี้ ดูการ์ดใบใหม่แทน"}
        return {"text": f"บันทึกไม่สำเร็จ ({res.get('error')}) ลองใหม่หรือทำใน POS"}

    # ── หน้าแก้ไขบนเว็บ ──
    FIELDS = ("name", "phone", "date", "time", "guests", "tables", "zone", "note", "status", "cancelled", "deposit", "depositPaid", "items", "src")

    def view(self, k) -> dict:
        r = self.by_token(k)
        if not r:
            return {"ok": False, "error": "ลิงก์ไม่ถูกต้องหรือเลยวันงานแล้ว"}
        got = self.pos_call("bot_booking_get", [r["pos_id"]])
        if not got.get("ok"):
            return {"ok": False, "error": "ไม่พบการจองนี้ใน POS แล้ว"}
        return {"ok": True, "b": {x: got["booking"].get(x) for x in self.FIELDS}, "chat": bool(self._chat(r))}

    def save(self, k, p) -> dict:
        """p: {act: save|ok|dep, name, phone, date, time, guests, tables[], zone, note}"""
        r = self.by_token(k)
        if not r:
            return {"ok": False, "error": "ลิงก์ไม่ถูกต้องหรือเลยวันงานแล้ว"}
        bad = lambda m, **x: {"ok": False, "error": m, **x}  # noqa: E731
        if not isinstance(p, dict) or p.get("act") not in ("save", "ok", "dep"):
            return bad("คำสั่งไม่ถูกต้อง")
        name, phone = re.sub(r"\s+", " ", str(p.get("name") or "")).strip()[:60], re.sub(r"\D", "", str(p.get("phone") or ""))[:15]
        g, tb = _num(p.get("guests")), p.get("tables") or []
        if not name:
            return bad("กรุณาใส่ชื่อ")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(p.get("date") or "")) or p["date"] < self._clock().date().isoformat():
            return bad("วันที่ไม่ถูกต้องหรือผ่านไปแล้ว")
        try:
            datetime.strptime(p["date"], "%Y-%m-%d")
        except ValueError:
            return bad("วันที่ไม่ถูกต้อง")
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(p.get("time") or "")):
            return bad("เวลาไม่ถูกต้อง")
        if not 1 <= g <= 300:
            return bad("จำนวนคนไม่ถูกต้อง")
        if not isinstance(tb, list) or len(tb) > 60 or not all(re.fullmatch(r"[A-Za-z]{1,5}\d{1,3}", str(t)) for t in tb):
            return bad("โต๊ะไม่ถูกต้อง")
        st = {"name": name, "phone": phone, "date": p["date"], "time": p["time"], "guests": str(g), "tables": ", ".join(tb),
              "zone": "" if tb else str(p.get("zone") or "")[:60], "note": str(p.get("note") or "").strip()[:200]}
        was = self.pos_call("bot_booking_get", [r["pos_id"]]).get("booking") or {}
        if p["act"] != "save":
            st["state"] = "C"
        if p["act"] == "dep":
            st["dep"] = True
        res = self._put(r, "แก้ผ่านลิงก์", st, check=True, needdep=True)
        if res.get("ok"):
            b = res["booking"]
            if was.get("status") != "request" and any(str(was.get(x) or "") != str(b.get(x) or "") for x in ("date", "time", "guests", "tables", "zone")):
                self._set(r["id"], cust_told=None, cust_tries=0)      # ยืนยันไปแล้วและรายละเอียดเปลี่ยน → ส่งข้อความยืนยันฉบับใหม่ให้ลูกค้า
            return {"ok": True, "b": {x: b.get(x) for x in self.FIELDS}, "chat": bool(self._chat(r))}
        e = res.get("error")
        if e == "clash":
            t = res.get("tables") or []
            return bad("วันนั้นมีงานเหมาทั้งร้าน" if t == ["*"] else f"โต๊ะ {', '.join(t)} มีคนจองแล้ว เลือกโต๊ะอื่น")
        if e == "deposit":
            return bad(f"ต้องรับมัดจำ {_money(res.get('amount'))} ก่อนยืนยัน", needDeposit=_num(res.get("amount")))
        return bad("ลูกค้ายกเลิกหรือแก้คำขอนี้ไปแล้ว" if e == "cancelled" else "บันทึกไม่สำเร็จ ลองใหม่")
