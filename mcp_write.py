"""เครื่องมือ "เสนอแก้ข้อมูล" ของตัวเชื่อม MCP ร้านไส้ย่างซอย๔ (เจ้าของ 10/12/2026: "ทำ mcp ให้เขียนได้ทุกตัว"
→ เลือก "เสนอแล้วคุณกดยืนยันทุกครั้ง")

🔴 Claude ไม่เคยแก้ข้อมูลเอง: เครื่องมือ propose_* แค่บันทึก "ใบเสนอ" (ตาราง mcp_change) แล้วคืน confirm_url
   เจ้าของเปิดลิงก์ ดูรายการ ใส่รหัสเจ้าของ (MCP_OWNER_PASSWORD) แล้วกด "ยืนยัน" → ระบบถึงจะทำจริง
   · ใบเสนอใช้ได้ครั้งเดียว (status pending → applying แบบมีเงื่อนไข กันกดซ้ำ/สองแท็บ) · หมดอายุ 24 ชม.
   · ของที่ทำจริงคือ payload ที่บันทึกตอนเสนอ = สิ่งที่เจ้าของเห็นบนหน้ายืนยัน (ไม่มีการคิดใหม่ตอนกด)
   · ตัวทำจริง (appliers) มาจาก app.py ผ่าน DI — ใช้ฟังก์ชันเดิมของบอท (save_reservation · _payable_settle …)

ทำได้: จองโต๊ะ เพิ่ม/แก้/ยกเลิก · เจ้าหนี้ บันทึกบิล/บันทึกจ่าย · POS แก้ราคาเมนู/ตั้งของหมด
ทำไม่ได้ (ตั้งใจ): ใบเสร็จขาย · รหัสพนักงาน · ส่งข้อความหาลูกค้า · dashboard (ไฟล์ทั้งก้อนเขียนทับกับตัวนำเข้าตี 1)
"""
import html
import json
import re
import secrets
from datetime import datetime, timedelta

CHANGE_TTL = 24 * 60 * 60
# ชุดทดสอบของห้อง QA (เจ้าของ 14/12/2026 ข้อ 1: "ต้องทดสอบการบันทึกด้วย พอบันทึกเสร็จผ่านให้ลบด้วย")
# 🔴 ข้อยกเว้นเดียวที่ Claude บันทึก/ลบเองได้ทันที: การจองที่ชื่อลูกค้าขึ้นต้น [ชุดทดสอบ QA
#    · ไม่ส่งการ์ด/ข้อความเข้ากลุ่มใดเลย · สถานะ CONFIRMED (ไม่โดนย้ำเตือน) · วันจองห่างวันนี้ ≥ 30 วัน (ไม่โผล่ในสรุปจองของพนักงาน)
#    · ลบได้เฉพาะแถวที่ชื่อยังขึ้นต้นป้าย (ตรวจในคำสั่ง DELETE เดียวกัน) · ของจริงยังต้อง propose_* เหมือนเดิม
QA_PREFIX = "[ชุดทดสอบ QA"
QA_MIN_DAYS_AHEAD = 30
NOT_QA_TEXT = f"ไม่ใช่ชุดทดสอบของห้อง QA (ชื่อลูกค้าต้องขึ้นต้น {QA_PREFIX}) — ข้อมูลจริงบันทึก/ลบเองไม่ได้ ใช้ propose_*"


def is_qa_name(v):
    return isinstance(v, str) and v.lstrip().startswith(QA_PREFIX)
_HHMM = re.compile(r"^([01]?\d|2[0-3])[:.]([0-5]\d)$")


def create_tables(conn, use_pg):
    ts = "DOUBLE PRECISION" if use_pg else "REAL"
    conn.execute("CREATE TABLE IF NOT EXISTS mcp_change (id TEXT PRIMARY KEY, tool TEXT NOT NULL, "
                 f"payload TEXT NOT NULL, summary TEXT NOT NULL, status TEXT NOT NULL, created_at {ts} NOT NULL, "
                 f"decided_at {ts}, result TEXT)")


def _money(v, name="amount"):
    try:
        x = round(float(v), 2)
    except (TypeError, ValueError):
        raise ValueError(f"{name} ต้องเป็นตัวเลข")
    if not (0 < x < 10_000_000):
        raise ValueError(f"{name} ต้องมากกว่า 0")
    return x


def _text(v, name, maxlen=120, required=False):
    s = re.sub(r"\s+", " ", str(v or "")).strip()
    if required and not s:
        raise ValueError(f"ต้องใส่ {name}")
    if len(s) > maxlen:
        raise ValueError(f"{name} ยาวเกิน {maxlen} ตัวอักษร")
    return s


class WriteTools:
    """appliers = dict ชื่อ → ฟังก์ชัน(payload) คืนข้อความผล · โยน ValueError = ทำไม่ได้ (บอกเหตุผล)"""

    def __init__(self, *, db, tz, now, use_pg, base_url, payable_groups, pos, appliers):
        self.db, self.tz, self.now, self.use_pg = db, tz, now, use_pg
        self.base_url = (base_url or "").rstrip("/")
        self.payable_groups, self.pos, self.appliers = payable_groups, pos, appliers or {}

    def _today(self):
        return datetime.fromtimestamp(self.now(), self.tz).date()

    def _date(self, s, name="date", past_ok=True):
        try:
            d = datetime.strptime(str(s), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError(f"{name} ต้องเป็น YYYY-MM-DD (ค.ศ.)")
        t = self._today()
        if not past_ok and d < t:
            raise ValueError(f"{name} เป็นวันที่ผ่านมาแล้ว")
        if abs((d - t).days) > 400:
            raise ValueError(f"{name} ห่างจากวันนี้เกิน 400 วัน — ตรวจปีอีกครั้ง")
        return d.isoformat()

    # ── ใบเสนอ ──
    def _propose(self, tool, payload, lines):
        if tool not in self.appliers:
            raise RuntimeError("บอทยังไม่ได้เปิดการแก้ส่วนนี้")
        cid = secrets.token_urlsafe(16)
        with self.db() as conn:
            conn.execute("DELETE FROM mcp_change WHERE status='pending' AND created_at < ?",
                         (self.now() - 7 * CHANGE_TTL,))
            conn.execute("INSERT INTO mcp_change (id, tool, payload, summary, status, created_at) "
                         "VALUES (?,?,?,?,?,?)",
                         (cid, tool, json.dumps(payload, ensure_ascii=False),
                          json.dumps(lines, ensure_ascii=False), "pending", self.now()))
            conn.commit()
        return {"change_id": cid, "status": "pending", "confirm_url": f"{self.base_url}/mcp/confirm/{cid}",
                "summary": lines, "expires_in_hours": CHANGE_TTL // 3600,
                "note": "ยังไม่ได้แก้อะไร — ส่งลิงก์ confirm_url ให้เจ้าของเปิดแล้วกดยืนยันเอง · "
                        "ห้ามบอกว่าทำแล้วจนกว่า get_change_status จะตอบ applied"}

    def get(self, cid):
        with self.db() as conn:
            r = conn.execute("SELECT * FROM mcp_change WHERE id=?", (str(cid or ""),)).fetchone()
        if not r:
            return None
        c = dict(r)
        c["summary"] = json.loads(c["summary"])
        c["payload"] = json.loads(c["payload"])
        if c["status"] == "pending" and self.now() - float(c["created_at"]) > CHANGE_TTL:
            c["status"] = "expired"
        return c

    def decide(self, cid, approve):
        """คืน (status, result) · จองสถานะแบบมีเงื่อนไขก่อนทำ — สองคำขอพร้อมกันได้ทำแค่คำขอเดียว"""
        c = self.get(cid)
        if not c:
            return "missing", "ไม่พบใบเสนอนี้"
        if c["status"] != "pending":
            return c["status"], c.get("result") or ""
        nxt = "applying" if approve else "rejected"
        with self.db() as conn:
            cur = conn.execute("UPDATE mcp_change SET status=?, decided_at=? WHERE id=? AND status='pending'",
                               (nxt, self.now(), cid))
            conn.commit()
        if getattr(cur, "rowcount", 0) != 1:
            c = self.get(cid)
            return c["status"], c.get("result") or ""
        if not approve:
            return "rejected", "เจ้าของไม่ยืนยัน — ไม่ได้แก้อะไร"
        try:
            status, result = "applied", str(self.appliers[c["tool"]](c["payload"]) or "ทำแล้ว")
        except ValueError as e:
            status, result = "failed", f"ทำไม่ได้: {e}"
        except Exception as e:  # noqa: BLE001 — เก็บเหตุผลไว้ให้ Claude/เจ้าของเห็น
            status, result = "failed", (f"ระบบขัดข้อง ยังไม่ได้แก้อะไร: {str(e)[:200]} "
                                        "— แก้ต้นเหตุแล้วให้ Claude เสนอใหม่ (ใบนี้ใช้ไปแล้ว)")
        with self.db() as conn:
            conn.execute("UPDATE mcp_change SET status=?, result=? WHERE id=?", (status, result[:500], cid))
            conn.commit()
        print(f"[mcp] ใบเสนอ {c['tool']} → {status}: {result[:120]}", flush=True)
        return status, result

    # ── เครื่องมือ ──
    def t_status(self, a):
        c = self.get(a.get("change_id"))
        if not c:
            raise ValueError("ไม่พบ change_id นี้")
        return {"change_id": c["id"], "tool": c["tool"], "status": c["status"], "summary": c["summary"],
                "result": c.get("result")}

    def _resv(self, rid):
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            raise ValueError("id การจองต้องเป็นตัวเลข")
        with self.db() as conn:
            r = conn.execute("SELECT * FROM reservations WHERE id=?", (rid,)).fetchone()
        if not r:
            raise ValueError(f"ไม่พบการจอง #{rid}")
        return dict(r)

    def _resv_fields(self, a, required):
        out = {}
        if "customer" in a or required:
            out["customer"] = _text(a.get("customer"), "ชื่อลูกค้า", 80, required)
        if "people" in a or required:
            n = a.get("people")
            try:
                n = int(n)
            except (TypeError, ValueError):
                raise ValueError("people ต้องเป็นจำนวนคน (ตัวเลข)")
            if not 1 <= n <= 300:
                raise ValueError("people ต้องอยู่ระหว่าง 1–300")
            out["people"] = f"{n} ท่าน"
        if "date" in a or required:
            out["resv_date"] = self._date(a.get("date"), "date", past_ok=False)
        if "time" in a or required:
            m = _HHMM.match(str(a.get("time") or "").strip())
            if not m:
                raise ValueError("time ต้องเป็น HH:MM เช่น 19:00")
            out["time_hhmm"] = f"{int(m.group(1)):02d}:{m.group(2)}"
        for k, name in (("table", "โต๊ะ/โซน"), ("note", "หมายเหตุ")):
            if k in a:
                out[k] = _text(a.get(k), name, 120)
        return out

    @staticmethod
    def _resv_line(f):
        d = f.get("resv_date")
        dd = f"{int(d[8:10])}/{int(d[5:7])}/{d[:4]}" if d else "-"
        return (f"{f.get('customer') or '-'} · {f.get('people') or '-'} · {dd} {f.get('time_hhmm') or ''}"
                f" · โต๊ะ {f.get('table') or '-'}" + (f" · {f['note']}" if f.get("note") else ""))

    def t_resv_add(self, a):
        f = self._resv_fields(a, required=True)
        return self._propose("resv_add", f, ["เพิ่มการจองโต๊ะ", self._resv_line(f),
                                             "บอทจะส่งการ์ดให้กลุ่มที่คอนเฟิร์มจองตามปกติ"])

    def t_resv_update(self, a):
        r = self._resv(a.get("id"))
        if (r.get("status") or "") == "CANCELLED":
            raise ValueError(f"การจอง #{r['id']} ถูกยกเลิกแล้ว")
        f = self._resv_fields({k: v for k, v in a.items() if k != "id"}, required=False)
        if not f:
            raise ValueError("ไม่มีอะไรให้แก้")
        old = {"customer": r.get("customer"), "people": r.get("people"), "resv_date": r.get("resv_date"),
               "time_hhmm": (re.search(r"\d{1,2}[:.]\d{2}", r.get("resv_datetime") or "") or [None])[0],
               "table": r.get("table_no"), "note": r.get("note")}
        return self._propose("resv_update", {"id": r["id"], "fields": f},
                             [f"แก้การจอง #{r['id']}", "เดิม: " + self._resv_line(old),
                              "ใหม่: " + self._resv_line({**old, **f})])

    def t_resv_cancel(self, a):
        r = self._resv(a.get("id"))
        if (r.get("status") or "") == "CANCELLED":
            raise ValueError(f"การจอง #{r['id']} ถูกยกเลิกไปแล้ว")
        reason = _text(a.get("reason"), "เหตุผล", 120)
        return self._propose("resv_cancel", {"id": r["id"], "reason": reason},
                             [f"ยกเลิกการจอง #{r['id']}",
                              f"{r.get('customer') or '-'} · {r.get('people') or '-'} · {r.get('resv_datetime') or r.get('resv_date') or '-'}"
                              f" · โต๊ะ {r.get('table_no') or '-'}"] + ([f"เหตุผล: {reason}"] if reason else []))

    # ── ชุดทดสอบของห้อง QA: บันทึก/ลบทันที ไม่ผ่านหน้ายืนยัน ──
    def t_qa_resv_add(self, a):
        f = self._resv_fields(a, required=True)
        if not is_qa_name(f["customer"]):
            raise ValueError(NOT_QA_TEXT)
        if (datetime.strptime(f["resv_date"], "%Y-%m-%d").date() - self._today()).days < QA_MIN_DAYS_AHEAD:
            raise ValueError(f"วันจองของชุดทดสอบต้องห่างจากวันนี้อย่างน้อย {QA_MIN_DAYS_AHEAD} วัน "
                             "(ไม่ให้ไปโผล่ในสรุปจองของพนักงาน)")
        if "qa_resv_add" not in self.appliers:
            raise RuntimeError("บอทยังไม่ได้เปิดการบันทึกชุดทดสอบ")
        rid = int(self.appliers["qa_resv_add"](f))
        return {"saved": True, "id": rid, "customer": f["customer"], "resv_date": f["resv_date"],
                "note": "ชุดทดสอบ: ไม่ส่งการ์ดเข้ากลุ่ม · ลบด้วย delete_qa_test_reservation"}

    def t_qa_list(self, a):
        with self.db() as conn:
            rows = conn.execute(
                "SELECT id, resv_date, resv_datetime, customer, people, status FROM reservations "
                "WHERE substr(customer, 1, ?) = ? ORDER BY id", (len(QA_PREFIX), QA_PREFIX)).fetchall()
        return {"count": len(rows), "reservations": [dict(r) for r in rows]}

    def t_qa_resv_delete(self, a):
        r = self._resv(a.get("id"))
        if not is_qa_name(r.get("customer")):
            raise ValueError(NOT_QA_TEXT)
        with self.db() as conn:
            # 🔴 เงื่อนไขชื่ออยู่ในคำสั่ง DELETE เดียวกัน — ชื่อถูกแก้ระหว่างทางก็ไม่ลบของจริง
            n = conn.execute("DELETE FROM reservations WHERE id=? AND substr(customer, 1, ?) = ?",
                             (r["id"], len(QA_PREFIX), QA_PREFIX)).rowcount
            conn.commit()
        if n != 1:
            raise ValueError(f"ลบการจอง #{r['id']} ไม่ได้ (ได้ {n} แถว) — ยังไม่มีอะไรถูกลบ")
        print(f"[mcp] ลบชุดทดสอบ QA การจอง #{r['id']} (เจ้าของ 14/12/2026 ข้อ 1)", flush=True)
        return {"deleted": True, "id": r["id"], "customer": r.get("customer")}

    def _account(self, a):
        groups = self.payable_groups() or []
        m = re.search(r"\d+", str(a.get("account") or ""))
        i = int(m.group()) - 1 if m else -1
        if not 0 <= i < len(groups):
            raise ValueError(f"account ต้องเป็น 'บัญชี 1'…'บัญชี {len(groups)}' ตามที่ payables คืน")
        return i, groups[i]

    def t_payable_bill(self, a):
        i, _g = self._account(a)
        amt = _money(a.get("amount"))
        d = self._date(a.get("date") or self._today().isoformat())
        note = _text(a.get("note"), "หมายเหตุ", 80)
        return self._propose("payable_bill", {"account": i + 1, "date": d, "amount": amt, "note": note},
                             [f"บันทึกบิลเจ้าหนี้ บัญชี {i + 1}", f"วันที่บิล {d} · ยอด {amt:,.2f} บาท"
                              + (f" · {note}" if note else "")])

    def t_payable_payment(self, a):
        i, _g = self._account(a)
        amt = _money(a.get("amount"))
        d = self._date(a.get("date") or self._today().isoformat())
        fors = a.get("for_bill_dates") or []
        if not isinstance(fors, list):
            raise ValueError("for_bill_dates ต้องเป็นรายการวันที่")
        fors = [self._date(x, "for_bill_dates") for x in fors[:10]]
        return self._propose("payable_payment", {"account": i + 1, "date": d, "amount": amt, "for": fors},
                             [f"บันทึกจ่ายเจ้าหนี้ บัญชี {i + 1}", f"วันที่จ่าย {d} · ยอด {amt:,.2f} บาท",
                              ("ตัดบิลวันที่ " + ", ".join(fors)) if fors else
                              "ตัดบิลตามกติกาเดิมของบอท (ยอดตรงก่อน แล้วเก่าสุดก่อน · เลือกไม่ได้ = ไม่ตัด)"])

    def t_pos_menu(self, a):
        item = _text(a.get("item_id"), "item_id", 60, True)
        self.pos._need()
        menu = self.pos.loader(("menu",)).get("menu") or []
        m = next((x for x in menu if str(x.get("id")) == item), None)
        if not m:
            raise ValueError(f"ไม่พบเมนู id {item} (ดู pos_menu)")
        if a.get("price") is not None and m.get("variants"):
            raise ValueError(f"{m.get('name')} มีหลายแบบราคา (variants) — แก้ราคาที่หน้า POS")
        p = {"item_id": item, "name": m.get("name")}
        lines = [f"แก้เมนู POS: {m.get('name')} ({item})"]
        if a.get("price") is not None:
            p["price"] = _money(a.get("price"), "price")
            lines.append(f"ราคา {m.get('price')} → {p['price']:g} บาท (มีผลกับบิลใหม่เท่านั้น)")
        if a.get("sold_out") is not None:
            p["sold_out"] = bool(a.get("sold_out"))
            lines.append("ตั้งเป็น ของหมด" if p["sold_out"] else "ยกเลิก ของหมด (ขายได้)")
        if len(p) == 2:
            raise ValueError("ใส่ price หรือ sold_out อย่างน้อยหนึ่งอย่าง")
        return self._propose("pos_menu", p, lines)

    _RESV_PROPS = {"customer": {"type": "string"}, "people": {"type": "integer"},
                   "date": {"type": "string", "description": "YYYY-MM-DD"},
                   "time": {"type": "string", "description": "HH:MM"},
                   "table": {"type": "string", "description": "โต๊ะ/โซน"}, "note": {"type": "string"}}
    TOOLS = [
        ("propose_reservation", "t_resv_add", "เสนอเพิ่มการจองโต๊ะ — ได้ confirm_url ให้เจ้าของกดยืนยัน (ยังไม่บันทึก)",
         _RESV_PROPS),
        ("propose_reservation_update", "t_resv_update", "เสนอแก้การจองโต๊ะ (ใส่เฉพาะช่องที่จะแก้) — เจ้าของกดยืนยันก่อนมีผล",
         {"id": {"type": "integer"}, **_RESV_PROPS}),
        ("propose_reservation_cancel", "t_resv_cancel", "เสนอยกเลิกการจองโต๊ะ — เจ้าของกดยืนยันก่อนมีผล",
         {"id": {"type": "integer"}, "reason": {"type": "string"}}),
        ("propose_payable_bill", "t_payable_bill", "เสนอบันทึกบิลเจ้าหนี้ (account = 'บัญชี N' จาก payables) — เจ้าของกดยืนยันก่อนมีผล",
         {"account": {"type": "string"}, "amount": {"type": "number"},
          "date": {"type": "string", "description": "วันที่บิล YYYY-MM-DD (ค่าตั้งต้น วันนี้)"},
          "note": {"type": "string"}}),
        ("propose_payable_payment", "t_payable_payment", "เสนอบันทึกจ่ายเจ้าหนี้ ตัดบิลด้วยกติกาเดิมของบอท — เจ้าของกดยืนยันก่อนมีผล",
         {"account": {"type": "string"}, "amount": {"type": "number"},
          "date": {"type": "string", "description": "วันที่จ่าย YYYY-MM-DD (ค่าตั้งต้น วันนี้)"},
          "for_bill_dates": {"type": "array", "items": {"type": "string"},
                             "description": "วันที่บิลที่จ่าย (ถ้ารู้)"}}),
        ("propose_pos_menu", "t_pos_menu", "เสนอแก้ราคาเมนู POS และ/หรือ ตั้ง/ยกเลิกของหมด (item_id จาก pos_menu) — เจ้าของกดยืนยันก่อนมีผล",
         {"item_id": {"type": "string"}, "price": {"type": "number"}, "sold_out": {"type": "boolean"}}),
        ("write_qa_test_reservation", "t_qa_resv_add",
         "ชุดทดสอบของห้อง QA: บันทึกการจองทดสอบทันที — customer ต้องขึ้นต้น [ชุดทดสอบ QA · date ห่างวันนี้ ≥ 30 วัน · "
         "ไม่ส่งการ์ดเข้ากลุ่ม · ของจริงใช้ propose_reservation", _RESV_PROPS),
        ("list_qa_test_reservations", "t_qa_list", "รายการการจองทดสอบของห้อง QA ที่ยังค้าง (ชื่อขึ้นต้น [ชุดทดสอบ QA)", {}),
        ("delete_qa_test_reservation", "t_qa_resv_delete",
         "ชุดทดสอบของห้อง QA: ลบการจองทดสอบทันที — เฉพาะชื่อขึ้นต้น [ชุดทดสอบ QA · ของจริงลบไม่ได้",
         {"id": {"type": "integer"}}),
        ("get_change_status", "t_status", "สถานะใบเสนอ: pending / applied / rejected / failed / expired",
         {"change_id": {"type": "string"}}),
    ]

    _APPLIER_OF = {"propose_reservation": "resv_add", "propose_reservation_update": "resv_update",
                   "propose_reservation_cancel": "resv_cancel", "propose_payable_bill": "payable_bill",
                   "propose_payable_payment": "payable_payment", "propose_pos_menu": "pos_menu",
                   "write_qa_test_reservation": "qa_resv_add", "list_qa_test_reservations": "qa_resv_add",
                   "delete_qa_test_reservation": "qa_resv_add"}

    def has(self, tool_name):
        """โชว์เฉพาะเครื่องมือที่บอทมีตัวทำจริง (เช่น ไม่ตั้ง POS_WRITE_DATABASE_URL = ไม่มี propose_pos_menu)"""
        return self._APPLIER_OF.get(tool_name) in self.appliers

    # ── หน้ายืนยัน ──
    def page_body(self, c, err="", done=None):
        lines = "".join(f"<li>{html.escape(str(x))}</li>" for x in c["summary"])
        if done or c["status"] != "pending":
            st = {"applied": "✅ ทำแล้ว", "rejected": "ไม่ยืนยันแล้ว", "failed": "❌ ทำไม่สำเร็จ",
                  "expired": "หมดอายุ (เกิน 24 ชม.) — ให้ Claude เสนอใหม่", "applying": "กำลังทำ…"}.get(c["status"], c["status"])
            return (f"<h1>{html.escape(st)}</h1><ul>{lines}</ul>"
                    + (f"<p>{html.escape(c.get('result') or '')}</p>" if c.get("result") else ""))
        return (f"<h1>Claude เสนอแก้ข้อมูลร้าน</h1><ul>{lines}</ul>"
                + (f"<p class='err'>{html.escape(err)}</p>" if err else "")
                + "<form method='post' onsubmit=\"var b=this.querySelectorAll('button');"
                  "for(var i=0;i<b.length;i++)b[i].disabled=true;"
                  "this.querySelector('.wait').style.display='block'\">"
                  "<label>รหัสเจ้าของร้าน<br>"
                  "<input type='password' name='password' autocomplete='current-password' required></label>"
                  "<div class='row'><button class='ok' type='submit' name='decision' value='approve'>ยืนยัน ทำเลย</button>"
                  "<button type='submit' name='decision' value='reject' formnovalidate>ไม่ยืนยัน</button></div>"
                  "<p class='wait' style='display:none'>⏳ กำลังทำ… รอสักครู่ (ไม่เกินประมาณ 15 วินาที) อย่าปิดหน้านี้</p>"
                  "</form>"
                  "<p class='muted'>กดยืนยันแล้วระบบทำตามรายการด้านบนทันที · ใบนี้ใช้ได้ครั้งเดียว</p>")
