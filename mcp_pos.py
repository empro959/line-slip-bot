"""เครื่องมือ POS ของตัวเชื่อม MCP (POS ไส้ย่างซอย๔ · saiyangsoi4.pages.dev · repo saiyangsoi-sketch/saiyangsoi4-pos)

อ่านอย่างเดียวจากฐาน Supabase ของ POS ผ่าน env POS_DATABASE_URL (แนะนำ role อ่านอย่างเดียว — ดู
saiyangsoi4-pos/supabase/mcp-reader.sql) · ไม่ตั้ง = เครื่องมือ POS ตอบว่า "ยังไม่ได้เชื่อม POS" ไม่ล้ม

🔴 กติกาเงินต้นฉบับอยู่ที่โค้ด POS (src/store.js · src/rpt.js) — ไฟล์นี้ถอดมาให้ผลเท่ากันทุกบาท:
   payNet    = amount + Σ delta ของใบปรับปรุง          (store.js payNet)
   payMethod = ปลายทางของการ "เปลี่ยนวิธีจ่าย" ล่าสุด  (store.js payMethod)
   payVoided = มีใบปรับปรุงชนิด void                  (store.js payVoided)
   ยอดรายเมนู = ราคา×จำนวน × (sub−disc)/sub ปัด 2 ตำแหน่ง · ตัดบิลยกเลิก/รายการที่คืนเงิน/โหมดฝึก (rpt.js buildData)
   ตาข่าย: tests/test_mcp_pos.py เทียบกับ tests/fixtures/pos_doc.json ซึ่งสร้างด้วยโค้ด POS ตัวจริง
   (saiyangsoi4-pos/tools/mcp-fixture.mjs) — แก้กติกาฝั่ง POS แล้วต้องสร้าง fixture ใหม่ และเทสต์ต้องเขียว
"""
import json
from datetime import datetime, timedelta

METHOD_TH = {"cash": "เงินสด", "promptpay": "PromptPay", "credit": "ค้างชำระ", "wallet": "บัตรสมาชิก"}
TYPE_TH = {"dine": "หน้าร้าน", "staff": "บิลพนักงาน", "grab": "Grab", "lineman": "LINE MAN",
           "takeaway": "กลับบ้าน", "event": "งานเหมา", "debtor": "ลงบิล"}
DOC_KEYS = ("payments", "adjustments", "menu", "shifts")   # ห้ามดึง users (มี PIN) หรือทั้งเอกสาร


def iso_day(y) -> str:
    s = str(y or "")
    return f"20{s[0:2]}-{s[2:4]}-{s[4:6]}" if len(s) == 6 and s.isdigit() else s


def _r2(x) -> float:
    return round(float(x) + 0.0, 2)


class PosRules:
    """ตัวคิดล้วน (ไม่มี I/O) — รับ payments + adjustments แบบที่อยู่ใน pos_doc"""

    def __init__(self, payments, adjustments):
        self.payments = [p for p in payments or [] if isinstance(p, dict)]
        self.adj = {}
        for a in adjustments or []:
            if isinstance(a, dict):
                self.adj.setdefault(a.get("payId"), []).append(a)

    def adj_of(self, p):
        return self.adj.get(p.get("id"), [])

    def net(self, p):
        return (p.get("amount") or 0) + sum((a.get("delta") or 0) for a in self.adj_of(p))

    def method(self, p):
        m = [a for a in self.adj_of(p) if a.get("kind") == "method"]
        return m[-1].get("to") if m else p.get("method")

    def voided(self, p):
        return any(a.get("kind") == "void" for a in self.adj_of(p))

    def refunded_ids(self, p):
        return {i for a in self.adj_of(p) for i in (a.get("lineIds") or [])}

    def counted(self, d_from, d_to):
        """ใบที่นับยอด: ไม่ใช่โหมดฝึก และวันธุรกิจอยู่ในช่วง"""
        return [p for p in self.payments if not p.get("training") and d_from <= iso_day(p.get("day")) <= d_to]

    def days(self, d_from, d_to):
        out = {}
        for p in self.counted(d_from, d_to):
            d = out.setdefault(iso_day(p.get("day")), {"bills": 0, "voided": 0, "net": 0, "by_method": {}})
            if self.voided(p):
                d["voided"] += 1
                continue
            n, m = self.net(p), self.method(p)
            d["bills"] += 1
            d["net"] += n
            d["by_method"][m] = d["by_method"].get(m, 0) + n
        return dict(sorted(out.items()))

    def items(self, d_from, d_to):
        out = {}
        for p in self.counted(d_from, d_to):
            if self.voided(p):
                continue
            sub = p.get("sub") or 0
            share = (sub - (p.get("disc") or 0)) / sub if sub > 0 else 1
            ref = self.refunded_ids(p)
            for ln in p.get("lines") or []:
                if ln.get("id") in ref:
                    continue
                g = (ln.get("price") or 0) * (ln.get("qty") or 0)
                x = out.setdefault(ln.get("name"), {"qty": 0, "net": 0})
                x["qty"] += ln.get("qty") or 0
                x["net"] = _r2(x["net"] + round(g * share * 100) / 100)
        return out


class PosTools:
    """ห่อ I/O: loader(keys) → dict ของคีย์ใน pos_doc · archive(d_from, d_to) → ใบเสร็จที่ย้ายเข้าคลังเก่า"""

    def __init__(self, *, tz, now, loader=None, archive=None, easypos=None):
        self.tz, self.now = tz, now
        self.loader, self.archive = loader, archive
        self.easypos = easypos   # easypos(d_from, d_to) → บิลขายจาก Easy POS (เครื่องคิดเงินหลักของร้าน) · None = ไม่แสดง

    def _ep(self, d_from, d_to):
        """บิลขายจาก Easy POS (ตาราง easypos_sale ที่ตัวดึงบน POS-SV ส่งเข้ามา) · พังแล้วไม่ล้มเครื่องมือ POS"""
        if not self.easypos:
            return None, None
        try:
            return list(self.easypos(d_from, d_to)), None
        except Exception as e:  # noqa: BLE001
            return None, f"อ่านบิล Easy POS ไม่ได้: {e}"

    @staticmethod
    def _ep_sum(rows):
        out = {}
        for r in rows:
            d = out.setdefault(str(r.get("biz_date")), {"bills": 0, "net": 0, "by_method": {}})
            d["bills"] += 1
            d["net"] = _r2(d["net"] + float(r.get("total") or 0))
            for pm in r.get("payments") or []:
                if pm.get("active") is False:
                    continue
                m = str(pm.get("method") or "ไม่ระบุ").strip()
                d["by_method"][m] = _r2(d["by_method"].get(m, 0) + float(pm.get("amount") or 0))
        return out

    @property
    def on(self):
        return self.loader is not None

    def _need(self):
        if not self.on:
            raise RuntimeError("ยังไม่ได้เชื่อม POS — ตั้ง POS_DATABASE_URL ที่ Render ก่อน (ดู PR ของตัวเชื่อม)")

    def _today(self):
        return datetime.fromtimestamp(self.now(), self.tz).date()

    @staticmethod
    def _iso(s, name):
        try:
            return datetime.strptime(str(s), "%Y-%m-%d").date().isoformat()
        except ValueError:
            raise ValueError(f"{name} ต้องเป็น YYYY-MM-DD (ค.ศ.)")

    def _range(self, a, default_days):
        d_to = self._iso(a.get("date_to") or self._today().isoformat(), "date_to")
        d_from = self._iso(a.get("date_from") or (datetime.strptime(d_to, "%Y-%m-%d").date()
                                                 - timedelta(days=default_days)).isoformat(), "date_from")
        if d_from > d_to:
            raise ValueError("date_from ต้องไม่เกิน date_to")
        if (datetime.strptime(d_to, "%Y-%m-%d") - datetime.strptime(d_from, "%Y-%m-%d")).days > 400:
            raise ValueError("ช่วงวันยาวเกิน 400 วัน")
        return d_from, d_to

    def _rules(self, d_from=None, d_to=None):
        doc = self.loader(("payments", "adjustments"))
        pays = list(doc.get("payments") or [])
        if d_from and self.archive:
            have = {p.get("id") for p in pays}
            pays += [p for p in self.archive(d_from, d_to) if p.get("id") not in have]
        return PosRules(pays, doc.get("adjustments") or [])

    def _when(self, ms):
        try:
            return datetime.fromtimestamp(float(ms) / 1000, self.tz).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            return None

    # ── เครื่องมือ ──
    def sales(self, a):
        self._need()
        d_from, d_to = self._range(a, 6)
        days = self._rules(d_from, d_to).days(d_from, d_to)
        tot = {"bills": 0, "voided": 0, "net": 0, "by_method": {}}
        for d in days.values():
            tot["bills"] += d["bills"]
            tot["voided"] += d["voided"]
            tot["net"] += d["net"]
            for m, v in d["by_method"].items():
                tot["by_method"][m] = tot["by_method"].get(m, 0) + v
        out = {"date_from": d_from, "date_to": d_to, "days": days, "total": tot, "methods": METHOD_TH,
               "note": "วัน = วันธุรกิจของ POS (ตัดรอบตามเวลาปิดกะ) · net = ยอดสุทธิหลังใบปรับปรุง (รวมค่าบริการ/VAT) "
                       "· ไม่นับบิลยกเลิกและโหมดฝึก · วันที่ไม่มีบิล = ไม่มีในรายการ"}
        ep, err = self._ep(d_from, d_to)
        if err:
            out["easypos_error"] = err
        elif ep is not None:
            eps = self._ep_sum(ep)
            et = {"bills": 0, "net": 0, "by_method": {}}
            for day, e in eps.items():
                days.setdefault(day, {"bills": 0, "voided": 0, "net": 0, "by_method": {}})["easypos"] = e
                et["bills"] += e["bills"]
                et["net"] = _r2(et["net"] + e["net"])
                for m, v in e["by_method"].items():
                    et["by_method"][m] = _r2(et["by_method"].get(m, 0) + v)
            tot["easypos"] = et
            out["days"] = dict(sorted(days.items()))
            out["note"] += (" · ร้านคิดเงินด้วย Easy POS เป็นหลัก: ยอดขายจริงของร้านดูที่ easypos (บิลขายที่ไม่ยกเลิก "
                            "จากเครื่อง POS-SV ตัดวันตี 3) ส่วน bills/net ด้านนอกคือบิลที่ออกจาก POS ร้านเอง")
        return out

    def receipts(self, a):
        self._need()
        day = self._iso(a.get("date") or self._today().isoformat(), "date")
        r = self._rules(day, day)
        rows = []
        for p in sorted((p for p in r.payments if iso_day(p.get("day")) == day
                         and (a.get("include_training") or not p.get("training"))), key=lambda p: p.get("at") or 0):
            rows.append({"receipt_no": p.get("receiptNo"), "time": self._when(p.get("at")), "table": p.get("name"),
                         "channel": TYPE_TH.get(p.get("type"), p.get("type")), "cashier": p.get("by"),
                         "amount": p.get("amount"), "net": r.net(p), "method": r.method(p), "voided": r.voided(p),
                         "training": bool(p.get("training")),
                         "adjustments": [{"no": x.get("no"), "kind": x.get("kind"), "delta": x.get("delta"),
                                          "reason": x.get("reason"), "approver": x.get("approver")} for x in r.adj_of(p)],
                         "lines": [{"name": ln.get("name"), "qty": ln.get("qty"), "price": ln.get("price")}
                                   for ln in p.get("lines") or []] if a.get("with_lines") else None})
        out = {"date": day, "count": len(rows), "receipts": rows}
        ep, err = self._ep(day, day)
        if err:
            out["easypos_error"] = err
        elif ep is not None:
            out["easypos_count"] = len(ep)
            out["easypos_receipts"] = [
                {"receipt_no": r.get("sale_num"), "time": (str(r.get("sale_time")) if r.get("sale_time") else None),
                 "table": r.get("table_name"), "net": _r2(float(r.get("total") or 0)),
                 "methods": [{"method": pm.get("method"), "amount": pm.get("amount")}
                             for pm in r.get("payments") or [] if pm.get("active") is not False]}
                for r in sorted(ep, key=lambda r: str(r.get("sale_time") or ""))]
            out["note"] = "receipts = บิลจาก POS ร้าน · easypos_receipts = บิลจาก Easy POS (เครื่องคิดเงินหลักของร้าน)"
        return out

    def top_items(self, a):
        self._need()
        d_from, d_to = self._range(a, 6)
        items = self._rules(d_from, d_to).items(d_from, d_to)
        by = "qty" if a.get("sort") == "qty" else "net"
        top = sorted(({"name": k, **v} for k, v in items.items()), key=lambda x: -x[by])
        n = max(1, min(int(a.get("limit") or 30), 300))
        return {"date_from": d_from, "date_to": d_to, "count": len(top), "items": top[:n],
                "note": "net = ยอดขายสุทธิหลังส่วนลดท้ายบิล (ไม่รวมค่าบริการ/VAT) · ตัดบิลยกเลิก รายการที่คืนเงิน โหมดฝึก"}

    def shifts(self, a):
        self._need()
        n = max(1, min(int(a.get("limit") or 14), 100))
        sh = sorted(self.loader(("shifts",)).get("shifts") or [], key=lambda x: -(x.get("openedAt") or 0))[:n]
        keep = ("float", "expected", "counted", "diff", "cash", "qr", "credit", "wallet", "bills", "adj", "out", "inn", "auto")
        return {"shifts": [{"opened": self._when(x.get("openedAt")), "opened_by": x.get("openedBy"),
                            "closed": self._when(x.get("closedAt")), "closed_by": x.get("closedBy"),
                            **{k: x.get(k) for k in keep}} for x in sh],
                "note": "closed = null คือกะที่เปิดอยู่ · counted = null คือปิดอัตโนมัติ ยังไม่ได้นับเงิน · diff = นับจริง − ที่ควรมี"}

    def menu(self, a):
        self._need()
        q = str(a.get("search") or "").strip().lower()
        rows = []
        for m in self.loader(("menu",)).get("menu") or []:
            if q and q not in str(m.get("name") or "").lower():
                continue
            rows.append({"id": m.get("id"), "name": m.get("name"), "no": m.get("no"), "cat": m.get("cat"), "price": m.get("price"),
                         "variants": m.get("variants"), "sold_out": bool(m.get("soldOut")), "off": bool(m.get("off"))})
        return {"count": len(rows), "menu": rows[:500]}

    TOOLS = [
        ("pos_sales", "sales", "POS: ยอดขายรายวันจากใบเสร็จจริง (จำนวนบิล ยอดสุทธิ แยกวิธีจ่าย บิลยกเลิก) ช่วงวัน (ค่าตั้งต้น 7 วันล่าสุด)",
         {"date_from": {"type": "string", "description": "YYYY-MM-DD"}, "date_to": {"type": "string", "description": "YYYY-MM-DD"}}),
        ("pos_receipts", "receipts", "POS: ใบเสร็จทุกใบของวันหนึ่ง (เวลา โต๊ะ ยอด วิธีจ่าย ใบปรับปรุง/ยกเลิก)",
         {"date": {"type": "string", "description": "YYYY-MM-DD (ค่าตั้งต้น วันนี้)"},
          "with_lines": {"type": "boolean", "description": "แนบรายการอาหารในบิล"},
          "include_training": {"type": "boolean", "description": "รวมบิลโหมดฝึก"}}),
        ("pos_top_items", "top_items", "POS: เมนูขายดี (จำนวน + ยอดสุทธิ) ช่วงวัน",
         {"date_from": {"type": "string"}, "date_to": {"type": "string"},
          "sort": {"type": "string", "enum": ["net", "qty"]}, "limit": {"type": "integer"}}),
        ("pos_shifts", "shifts", "POS: กะแคชเชียร์ล่าสุด (เงินทอน ยอดที่ควรมี นับได้ ขาด/เกิน)",
         {"limit": {"type": "integer", "description": "จำนวนกะ (ค่าตั้งต้น 14)"}}),
        ("pos_menu", "menu", "POS: รายการเมนู ราคา ของหมด", {"search": {"type": "string"}}),
    ]


def pg_source(url, psycopg2):
    """ตัวอ่านจริง (Postgres ของ POS) — ดึงเฉพาะคีย์ที่ต้องใช้ ไม่โหลดทั้งเอกสาร"""
    def connect():
        return psycopg2.connect(url, connect_timeout=10, options="-c statement_timeout=15000 "
                                                                 "-c default_transaction_read_only=on")

    def loader(keys):
        keys = [k for k in keys if k in DOC_KEYS]
        cols = ", ".join(f"data->'{k}'" for k in keys)
        c = connect()
        try:
            with c.cursor() as cur:
                cur.execute(f"SELECT {cols} FROM pos_doc WHERE key = 'main'")
                row = cur.fetchone()
        finally:
            c.close()
        if not row:
            raise RuntimeError("ไม่พบข้อมูล POS (pos_doc main)")
        return {k: (json.loads(v) if isinstance(v, str) else v) for k, v in zip(keys, row)}

    def archive(d_from, d_to):
        c = connect()
        try:
            with c.cursor() as cur:
                cur.execute("SELECT data FROM pos_archive WHERE kind = 'payment' AND day BETWEEN %s AND %s",
                            (d_from, d_to))
                return [r[0] if isinstance(r[0], dict) else json.loads(r[0]) for r in cur.fetchall()]
        finally:
            c.close()

    return loader, archive


def pg_easypos(url, psycopg2):
    """บิลขายจาก Easy POS ในฐาน POS (ตาราง easypos_sale · ต้องให้สิทธิ์ mcp_reader อ่าน — saiyangsoi4-pos/supabase/mcp-reader-easypos.sql)"""
    def fetch(d_from, d_to):
        c = psycopg2.connect(url, connect_timeout=10, options="-c statement_timeout=15000 "
                                                             "-c default_transaction_read_only=on")
        try:
            with c.cursor() as cur:
                cur.execute("SELECT sale_num, biz_date::text, to_char(sale_date AT TIME ZONE 'Asia/Bangkok', "
                            "'YYYY-MM-DD HH24:MI'), total, table_name, payments FROM easypos_sale "
                            "WHERE kind = 'sale' AND active AND NOT gone AND biz_date BETWEEN %s AND %s",
                            (d_from, d_to))
                return [{"sale_num": r[0], "biz_date": r[1], "sale_time": r[2], "total": float(r[3]),
                         "table_name": r[4], "payments": r[5] if isinstance(r[5], list) else json.loads(r[5] or "[]")}
                        for r in cur.fetchall()]
        finally:
            c.close()
    return fetch


def pg_menu_writer(url, psycopg2):
    """ตัวทำจริงของ propose_pos_menu — เรียกฟังก์ชัน public.mcp_menu_set ในฐาน POS
    (saiyangsoi4-pos/supabase/mcp-writer.sql · role mcp_writer เรียกได้แค่ฟังก์ชันนี้ตัวเดียว)
    ฟังก์ชันล็อกแถว pos_doc (FOR UPDATE) แก้เฉพาะเมนูตัวนั้น เพิ่ม rev + ลง pos_audit
    → เครื่อง POS ที่เปิดอยู่เห็น rev เปลี่ยนแล้วดึงใหม่เองภายใน ~2 วินาที (store.js) · คิวค้างในเครื่องเล่นซ้ำบนข้อมูลใหม่"""
    def apply(p):
        c = psycopg2.connect(url, connect_timeout=10, options="-c statement_timeout=15000")
        try:
            with c.cursor() as cur:
                cur.execute("SELECT public.mcp_menu_set(%s, %s, %s, %s)",
                            (p["item_id"], p.get("price"), p.get("sold_out"), "Claude (เจ้าของยืนยัน)"))
                r = cur.fetchone()[0]
            c.commit()
        finally:
            c.close()
        r = r if isinstance(r, dict) else json.loads(r)
        if not r.get("ok"):
            raise ValueError({"not_found": "ไม่พบเมนูนี้ใน POS แล้ว", "variants": "เมนูนี้มีหลายแบบราคา แก้ที่หน้า POS",
                              "bad_price": "ราคาไม่ถูกต้อง", "nothing": "ไม่มีอะไรให้แก้"}.get(r.get("error"), str(r.get("error"))))
        return f"แก้เมนู {r.get('name')} ใน POS แล้ว ({r.get('detail')})"
    return apply
