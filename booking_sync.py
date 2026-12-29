"""เชื่อมการจองสองทาง: บอท (ตาราง reservations) ↔ POS ร้าน (bookings) + แจ้งผลลูกค้าที่จองผ่านลิงก์

หลัก:
  - บอทยังบันทึกจองลงฐานตัวเองเหมือนเดิมทุกอย่าง ตัวเชื่อมนี้เดินตามหลัง (POS ล่ม/ปิด = จองในกลุ่มใช้ได้ปกติ)
  - ไม่ต้องไปแก้ทุกจุดที่แก้/ยกเลิก/คอนเฟิร์มจอง: เทียบ 'ค่าตอนนี้' กับ 'ค่าที่ตรงกันล่าสุด' (loc_base/pos_base)
    แล้วส่งเฉพาะช่องที่เปลี่ยน → สองฝั่งแก้คนละช่องพร้อมกันได้ทั้งคู่ ไม่ทับกัน
  - ส่งซ้ำกี่รอบก็ไม่เกิดใบซ้ำ: POS จับคู่ด้วย ext = เลขจองของบอท
ไม่รู้จัก LINE/Flask/psycopg2 — ผู้เรียกฉีดเข้ามา (ทดสอบได้ด้วย sqlite)
"""
import json
import re
import threading
from datetime import datetime, timedelta

from booking_tables import area_of, parse_tables, tidy_place

COLUMNS = ("phone TEXT", "pos_id TEXT", "pos_base TEXT", "loc_base TEXT", "ref TEXT", "bkey TEXT",
           "cust_told TEXT", "cust_tries INTEGER DEFAULT 0", "pre_n INTEGER",
           "staff_told INTEGER DEFAULT 0", "staff_tries INTEGER DEFAULT 0", "cxl_req TEXT", "cxl_told TEXT")
STATE = {"PENDING": "P", "CONFIRMED": "C", "CANCELLED": "X"}
STATUS = {v: k for k, v in STATE.items()}
QA_PREFIX = "[ชุดทดสอบ QA"
MAX_TRIES = 5


def _s(v):
    return re.sub(r"\s+", " ", str(v or "")).strip()


def _guests(v):
    nums = [int(n) for n in re.findall(r"\d+", str(v or ""))]
    return max(nums) if nums else 0        # '5-6 คน' → เตรียมที่ 6


def canon_local(r) -> dict:
    """แถวในฐานบอท → ช่องที่ใช้ร่วมกับ POS"""
    codes = parse_tables(r.get("table_no"))
    m = re.search(r"(\d{1,2})[:.](\d{2})", str(r.get("resv_datetime") or ""))
    return {"name": _s(r.get("customer")), "phone": re.sub(r"\D", "", r.get("phone") or ""),
            "guests": _guests(r.get("people")),
            "date": r.get("resv_date") or (r.get("created_at") or "")[:10],
            "time": f"{int(m.group(1)):02d}:{m.group(2)}" if m else "",
            "tables": ", ".join(codes),
            "zone": "" if codes else (area_of(r.get("table_no")) or _s(tidy_place(r.get("table_no")))[:40]),
            "note": _s(r.get("note"))[:200], "state": STATE.get(r.get("status") or "PENDING", "P")}


def canon_pos(b) -> dict:
    """ใบจองใน POS → ช่องเดียวกัน"""
    codes = parse_tables(b.get("tables")) if (b.get("kind") or "table") == "table" else []
    zone = _s(b.get("zone")) if not codes else ""
    if b.get("kind") == "all":
        zone = "เหมาทั้งร้าน"
    elif b.get("kind") == "zone":
        zone = f"เหมาโซน {zone}"
    return {"name": _s(b.get("name")), "phone": re.sub(r"\D", "", str(b.get("phone") or "")),
            "guests": _guests(b.get("guests")), "date": b.get("date") or "", "time": b.get("time") or "",
            "tables": ", ".join(codes), "zone": zone, "note": _s(b.get("note"))[:200],
            "state": "X" if b.get("cancelled") else "P" if b.get("status") == "request" else "C"}


def diff(now: dict, base: dict) -> dict:
    return {k: v for k, v in now.items() if base.get(k) != v}


def _load(s):
    try:
        return json.loads(s) if s else {}
    except ValueError:
        return {}


def _dump(d):
    return json.dumps(d, ensure_ascii=False, sort_keys=True)


class BookingSync:
    def __init__(self, db, tz, pos_call, get_meta, set_meta, dest_group, tell_customer=None, log=print):
        """pos_call(fn, args:list) → dict · dest_group(is_advance) → กลุ่มที่สรุปจองใช้
        tell_customer(ref, state, row) → True ส่งแล้ว/ไม่ต้องส่ง · False ลองใหม่รอบหน้า"""
        self.db, self.tz, self.pos_call = db, tz, pos_call
        self.get_meta, self.set_meta, self.dest_group = get_meta, set_meta, dest_group
        self.tell_customer, self.log = tell_customer, log
        self.lock = threading.RLock()     # รอบเชื่อมทุกนาที กับพนักงานกดการ์ด ห้ามจดแถวเดียวกันพร้อมกัน

    def _now(self):
        return datetime.now(self.tz)

    def _q(self, sql, args=()):
        with self.db() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def _set(self, rid, **kw):
        with self.db() as c:
            c.execute(f"UPDATE reservations SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), rid))
            c.commit()

    # ── บอท → POS ──────────────────────────────────────────────────────────
    def push(self) -> int:
        day = (self._now().date() - timedelta(days=1)).isoformat()
        n = 0
        for r in self._q("SELECT * FROM reservations WHERE COALESCE(resv_date, substr(created_at,1,10)) >= ? "
                         "ORDER BY id", (day,)):
            if str(r.get("customer") or "").startswith(QA_PREFIX):
                continue
            now = canon_local(r)
            ch = diff(now, _load(r.get("loc_base")))
            if not ch or (not r.get("pos_id") and now["state"] == "X"):
                continue                  # ไม่เปลี่ยน · หรือยกเลิกไปก่อนเคยส่ง = ไม่ต้องสร้างใน POS
            by = _s(r.get("confirmed_by") if now["state"] != "P" else r.get("requested_by"))[:60]
            res = self.pos_call("bot_booking_put", [_dump({"ext": str(r["id"]), "id": r.get("pos_id") or None,
                                                          "set": ch, "by": by})])
            if not res.get("ok"):
                # ใบถูกลบ/ข้อมูลผิดรูป: จดไว้แล้วไปใบถัดไป ใบเดียวพังต้องไม่ขวางทั้งคิว
                self.log(f"[book-sync] จอง #{r['id']} เข้า POS ไม่ได้: {res.get('error')}")
                continue
            got = canon_pos(res["booking"])
            if r.get("pos_id"):
                # จดเฉพาะช่องที่เราเพิ่งส่ง — ช่องอื่นที่แคชเชียร์แก้ไว้ก่อนหน้า ต้องให้ pull เห็นว่า 'เปลี่ยน'
                got = {**_load(r.get("pos_base")), **{k: got[k] for k in ch}}
            self._set(r["id"], pos_id=res["id"], loc_base=_dump(now), pos_base=_dump(got))
            n += 1
        return n

    # ── POS → บอท ──────────────────────────────────────────────────────────
    def pull(self) -> int:
        rev = int(self.get_meta("book_sync_rev") or 0)
        res = self.pos_call("bot_bookings_pull", [rev, self.get_meta("book_sync_sig") or ""])
        if not res.get("ok"):
            return 0
        if res.get("same"):               # ไม่มีการจองเปลี่ยน — จำ rev ไว้ รอบหน้า POS ไม่ต้องเปิดก้อนข้อมูล
            if res["rev"] != rev:
                self.set_meta("book_sync_rev", str(res["rev"]))
            return 0
        n = 0
        for b in res.get("bookings") or []:
            n += 1 if self._apply(b) else 0
        self.set_meta("book_sync_rev", str(res["rev"]))
        self.set_meta("book_sync_sig", res.get("sig") or "")
        return n

    def _apply(self, b) -> bool:
        c = canon_pos(b)
        rows = self._q("SELECT * FROM reservations WHERE pos_id=?", (b["id"],))
        if not rows and b.get("ext"):
            # ส่งเข้า POS สำเร็จแต่ฝั่งเราจดเลขไม่ทัน (เน็ตหลุดตอนตอบกลับ) → จับคู่คืน
            rows = self._q("SELECT * FROM reservations WHERE id=? AND pos_id IS NULL", (int(b["ext"]),))
            if not rows:
                return False              # ใบของบอทที่ถูกลบไปแล้ว ไม่สร้างใหม่
        if not rows:
            return False if c["state"] == "X" else self._insert(b, c)
        r = rows[0]
        ch = diff(c, _load(r.get("pos_base")))
        mine = diff(canon_local(r), _load(r.get("loc_base")))
        ch = {k: v for k, v in ch.items() if k not in mine}    # ฝั่งเราเพิ่งแก้ช่องนี้และยังไม่ได้ส่ง = รอส่งก่อน
        kw = {}
        if (b.get("pre") or 0) != (r.get("pre_n") or 0):
            kw["pre_n"] = b.get("pre") or 0
        cxl = str(b["cancelReq"]) if b.get("cancelReq") and not b.get("cancelled") else None
        if cxl != r.get("cxl_req"):
            kw["cxl_req"] = cxl            # ลูกค้าขอยกเลิกใบที่ยืนยันแล้ว → แจ้งพนักงานในกลุ่ม
        for k, col in (("name", "customer"), ("phone", "phone"), ("note", "note")):
            if k in ch:
                kw[col] = ch[k] or None
        if "guests" in ch:
            kw["people"] = f"{ch['guests']} คน" if ch["guests"] else None
        if "date" in ch or "time" in ch:
            kw["resv_date"], kw["resv_datetime"] = c["date"], self._dt(c)
        if "tables" in ch or "zone" in ch:
            kw["table_no"] = c["tables"] or c["zone"] or None
        if "state" in ch:
            kw["status"] = STATUS[c["state"]]
            if c["state"] != "P":
                kw["confirmed_by"] = _s(b.get("cancelBy") if c["state"] == "X" else b.get("okBy")) or "POS"
                kw["confirmed_at"] = self._now().strftime("%Y-%m-%d %H:%M:%S")
        if c["state"] == "X" and (b.get("cancelBy") == "ลูกค้า" or b.get("status") == "noshow") \
                and r.get("cust_told") != "CANCELLED":
            kw["cust_told"] = "CANCELLED"   # ลูกค้ายกเลิกเอง/ไม่มาตามนัด ไม่ต้องส่งข้อความ
        if kw or r.get("pos_id") != b["id"]:
            after = {**r, **kw}
            keep = {**canon_local(after), **{k: _load(r.get("loc_base")).get(k) for k in mine}}
            self._set(r["id"], **kw, pos_id=b["id"], pos_base=_dump(c), loc_base=_dump(keep))
            return True
        return False

    def apply(self, b):
        """จดผลจาก POS ทันที (หลังพนักงานกดการ์ด/แก้บนเว็บ) ไม่ต้องรอรอบถัดไป"""
        with self.lock:
            b = dict(b)
            if "pre" not in b:
                b["pre"] = len(b["items"]) if isinstance(b.get("items"), list) else 0
            return self._apply(b)

    @staticmethod
    def _dt(c):
        try:
            d = datetime.strptime(c["date"], "%Y-%m-%d")
            return f"{d.day}/{d.month} {c['time']}".strip()
        except ValueError:
            return c["time"]

    def _insert(self, b, c) -> bool:
        now = self._now()
        if c["date"] < now.date().isoformat():
            return False
        row = {"origin_group_id": "pos", "requested_by": {"web": "ฟอร์มจอง", "line": "ฟอร์มจอง (LINE)",
               "fb": "ฟอร์มจอง (Facebook)", "online": "บัตรสมาชิก"}.get(b.get("src"), "POS"),
               "customer": c["name"] or None, "phone": c["phone"] or None,
               "people": f"{c['guests']} คน" if c["guests"] else None, "resv_datetime": self._dt(c),
               "table_no": c["tables"] or c["zone"] or None, "note": c["note"] or None, "raw_text": "(จาก POS)",
               "status": STATUS[c["state"]], "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
               "resv_date": c["date"], "notify_group_id": self.dest_group(c["date"] > now.date().isoformat()) or None,
               "pos_id": b["id"], "ref": b.get("ref") or None, "bkey": b.get("key") or None, "pre_n": b.get("pre") or None}
        if c["state"] == "C":
            row["confirmed_by"] = _s(b.get("okBy")) or "POS"
        row["pos_base"], row["loc_base"] = _dump(c), _dump(canon_local(row))
        with self.db() as conn:
            conn.insert_returning_id(f"INSERT INTO reservations ({', '.join(row)}) VALUES ({','.join('?' * len(row))})",
                                     tuple(row.values()))
            conn.commit()
        return True

    # ── แจ้งผลลูกค้า (เฉพาะคนที่เข้าฟอร์มผ่านลิงก์ในแชท) ─────────────────────
    def notify(self) -> int:
        if not self.tell_customer:
            return 0
        n = 0
        for r in self._q("SELECT * FROM reservations WHERE ref IS NOT NULL AND status IN ('CONFIRMED','CANCELLED') "
                         "AND COALESCE(cust_told,'') != status AND COALESCE(cust_tries,0) < ? AND resv_date >= ?",
                         (MAX_TRIES, self._now().date().isoformat())):
            try:
                ok = self.tell_customer(r["ref"], r["status"], r)
            except Exception as e:  # noqa: BLE001
                self.log(f"[book-sync] แจ้งลูกค้าจอง #{r['id']} ไม่ได้: {str(e)[:120]}")
                ok = False
            if ok:
                self._set(r["id"], cust_told=r["status"], cust_tries=0)
                n += 1
            else:
                self._set(r["id"], cust_tries=int(r.get("cust_tries") or 0) + 1)
        return n

    def run_once(self):
        """ส่งของเราก่อน แล้วค่อยรับ — แต่ละขั้นพังแยกกัน"""
        with self.lock:
            return self._run()

    def _run(self):
        out = {}
        for name, fn in (("push", self.push), ("pull", self.pull), ("notify", self.notify)):
            try:
                out[name] = fn()
            except Exception as e:  # noqa: BLE001
                out[name] = f"error: {str(e)[:150]}"
                self.log(f"[book-sync] {name} ไม่สำเร็จ (ลองใหม่รอบหน้า): {str(e)[:150]}")
        return out
