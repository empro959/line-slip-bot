"""ตัวเชื่อม MCP ให้ Claude อ่านข้อมูลร้านไส้ย่างซอย๔ (เจ้าของ 10/12/2026 "ทำ mcp กับ pos และ dashboard ของไส้ย่าง")

เปิดเมื่อตั้ง env ครบ 2 ตัว (ไม่ครบ = ทุกเส้น 404 · fail-closed เพราะ repo เป็น public):
  MCP_ENABLED=1
  MCP_OWNER_PASSWORD=<รหัสที่เจ้าของพิมพ์ตอนกด "อนุญาต" — ตั้งที่ Render เท่านั้น ห้ามใส่ในไฟล์>
  (MCP_BASE_URL ไม่ต้องตั้ง ถ้า Render มี RENDER_EXTERNAL_URL อยู่แล้ว)

ที่อยู่ที่ใส่ใน Claude (Custom connector): <โดเมนบอท>/mcp
  GET  /.well-known/oauth-protected-resource[/mcp]  (RFC 9728)
  GET  /.well-known/oauth-authorization-server       (RFC 8414)
  POST /oauth/register   (DCR · RFC 7591)
  GET  /oauth/authorize  → หน้ายินยอม (ใส่รหัสเจ้าของ)
  POST /oauth/authorize  → อนุญาต = 302 กลับ Claude พร้อม code
  POST /oauth/token      (authorization_code + PKCE S256 / refresh_token หมุนทุกครั้ง)
  POST /mcp              (Streamable HTTP · JSON-RPC 2.0 · ตอบ application/json)

🔴 อ่าน = ทำได้ทันที · แก้ = เครื่องมือ propose_* (mcp_write.py) แค่ "เสนอ" แล้วเจ้าของกดยืนยันที่
   GET/POST /mcp/confirm/<id> (ใส่รหัสเจ้าของ) ระบบถึงทำจริง — Claude ไม่มีทางแก้ข้อมูลเอง
🔴 เก็บแค่ hash ของ code/token · redirect รับเฉพาะของ Claude (กันเว็บอื่นหลอกขอ code)
"""
import hashlib
import hmac
import html
import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl

import requests
from flask import Blueprint, request, Response

CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CODE_TTL = 10 * 60
ACCESS_TTL = 60 * 60
REFRESH_TTL = 30 * 24 * 60 * 60
SCOPE = "saiyang"
PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
MAX_BODY = 1024 * 1024
# ด่านเดารหัส: ผิดเกิน 5 ครั้งใน 15 นาที = ล็อก 15 นาที (ทั้งระบบ — มีเจ้าของคนเดียว)
LOCK_FAILS, LOCK_WINDOW = 5, 15 * 60

INSTRUCTIONS = ("ร้านไส้ย่างซอย๔ · ยอดเงินเป็นบาท · วันที่เป็น ค.ศ. (YYYY-MM-DD) เวลาไทย · "
                "เรียก system_status ก่อนรายงานตัวเลข · pos_* = ใบเสร็จจริงจาก POS (สดที่สุด) · "
                "sales_* = dashboard การเงิน (ค่าใช้จ่าย/กำไร นำเข้าตี 1) · สลิป/เจ้าหนี้/จองโต๊ะมาจากบอท LINE ไส้ย่างซอย 4 · ไม่มีข้อมูล = บอกว่าไม่มี ห้ามเดาเป็น 0 · "
                "แก้ข้อมูล = เครื่องมือ propose_* ได้ confirm_url ให้เจ้าของเปิดแล้วกดยืนยันเอง "
                "ห้ามบอกว่าแก้แล้วจนกว่า get_change_status จะตอบ applied · "
                "ยกเว้น: การจองชุดทดสอบของห้อง QA (ชื่อขึ้นต้น [ชุดทดสอบ QA) บันทึก/ลบได้ทันทีด้วย "
                "write_qa_test_reservation / delete_qa_test_reservation")


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def hash_secret(s) -> str:
    return hashlib.sha256(str(s).encode("utf-8")).hexdigest()


def allowed_redirect(uri) -> bool:
    """redirect ที่ยอม: callback ของ Claude ตรงตัว · หรือ http://localhost|127.0.0.1:<พอร์ต>/callback (Claude Code)"""
    s = str(uri or "")
    if s == CLAUDE_CALLBACK:
        return True
    try:
        u = urlparse(s)
    except ValueError:
        return False
    return (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")
            and u.path == "/callback" and not u.username and not u.password)


def redirect_matches(registered, uri) -> bool:
    if not allowed_redirect(uri):
        return False

    def norm(x):
        u = urlparse(x)
        return f"http://{u.hostname}{u.path}" if u.scheme == "http" else x
    return any(norm(r) == norm(uri) for r in registered or [])


def pkce_ok(verifier, challenge) -> bool:
    import base64
    import re
    v = str(verifier or "")
    if not re.fullmatch(r"[A-Za-z0-9\-._~]{43,128}", v) or not challenge:
        return False
    d = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(d, str(challenge))


def _num(v):
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def create_tables(conn, use_pg):
    """idempotent · ใช้ได้ทั้ง PG/SQLite · app.init_db เรียกด้วย"""
    pk = "SERIAL PRIMARY KEY" if use_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    ts = "DOUBLE PRECISION" if use_pg else "REAL"   # 🪤 REAL ของ pg = 4 ไบต์ → epoch เพี้ยนเป็นนาที
    conn.execute("CREATE TABLE IF NOT EXISTS mcp_oauth_client (client_id TEXT PRIMARY KEY, "
                 "client_name TEXT, redirect_uris TEXT, created_at TEXT)")
    conn.execute(f"CREATE TABLE IF NOT EXISTS mcp_oauth_grant (id {pk}, kind TEXT NOT NULL, "
                 "token_hash TEXT NOT NULL UNIQUE, client_id TEXT NOT NULL, redirect_uri TEXT, "
                 f"code_challenge TEXT, expires_at {ts} NOT NULL, used_at {ts}, created_at {ts})")
    import mcp_write
    mcp_write.create_tables(conn, use_pg)


class McpServer:
    """ห่อทุกอย่างของตัวเชื่อม — รับของจาก app.py ผ่าน DI (ไม่ import app → ไม่วน)"""

    def __init__(self, *, db, tz, use_pg, storage_desc, sync_url, slip_groups, payable_groups,
                 payable_outstanding, enabled, password, base_url, now=time.time, fetch=None, pos=None,
                 appliers=None):
        self.db, self.tz, self.use_pg = db, tz, use_pg
        self.storage_desc, self.sync_url = storage_desc, (sync_url or "").strip()
        self.slip_groups, self.payable_groups = slip_groups, payable_groups
        self.payable_outstanding = payable_outstanding
        self.password = password or ""
        self.base_url = (base_url or "").rstrip("/")
        self.on = bool(enabled and self.password and self.base_url)
        self.now = now
        self.fetch = fetch or (lambda url: requests.get(url, timeout=25))
        self._fails = []
        self._lock = threading.Lock()
        self._dash_cache = (0.0, None)
        self._tables_ready = False
        from mcp_pos import PosTools
        self.pos = pos or PosTools(tz=tz, now=now)
        from mcp_write import WriteTools
        self.writes = WriteTools(db=db, tz=tz, now=now, use_pg=use_pg, base_url=self.base_url,
                                 payable_groups=payable_groups, pos=self.pos, appliers=appliers)

    # ── ตาราง OAuth (สร้างเองครั้งแรก · idempotent · ใช้ได้ทั้ง PG/SQLite) ──
    def _ensure_tables(self):
        if self._tables_ready:
            return
        with self.db() as conn:
            create_tables(conn, self.use_pg)
            conn.commit()
        self._tables_ready = True

    def _save_grant(self, kind, token, client_id, ttl, redirect_uri=None, challenge=None):
        t = self.now()
        with self.db() as conn:
            # เก็บกวาดของหมดอายุไปด้วย (ตารางไม่โตไม่จบ)
            conn.execute("DELETE FROM mcp_oauth_grant WHERE expires_at < ?", (t - 86400,))
            conn.execute("INSERT INTO mcp_oauth_grant (kind, token_hash, client_id, redirect_uri, code_challenge, "
                         "expires_at, created_at) VALUES (?,?,?,?,?,?,?)",
                         (kind, hash_secret(token), client_id, redirect_uri, challenge, t + ttl, t))

    def _take_grant(self, token, kind):
        """ใช้ได้ครั้งเดียว (code/refresh) — ตั้ง used_at แบบมีเงื่อนไข กันสองคำขอแย่งกันใช้"""
        t = self.now()
        with self.db() as conn:
            row = conn.execute("SELECT * FROM mcp_oauth_grant WHERE token_hash=? AND kind=?",
                               (hash_secret(token), kind)).fetchone()
            if not row or row["used_at"] is not None or float(row["expires_at"]) < t:
                return None
            cur = conn.execute("UPDATE mcp_oauth_grant SET used_at=? WHERE id=? AND used_at IS NULL", (t, row["id"]))
            if cur.rowcount != 1:
                return None
            return dict(row)

    def _get_access(self, token):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM mcp_oauth_grant WHERE token_hash=? AND kind='access'",
                               (hash_secret(token),)).fetchone()
        return bool(row) and float(row["expires_at"]) >= self.now()

    def _get_client(self, client_id):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM mcp_oauth_client WHERE client_id=?", (client_id or "",)).fetchone()
        if not row:
            return None
        c = dict(row)
        try:
            c["redirect_uris"] = json.loads(c.get("redirect_uris") or "[]")
        except ValueError:
            c["redirect_uris"] = []
        return c

    def _tokens(self, client_id):
        access, refresh = new_secret(), new_secret()
        self._save_grant("access", access, client_id, ACCESS_TTL)
        self._save_grant("refresh", refresh, client_id, REFRESH_TTL)
        return 200, {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
                     "refresh_token": refresh, "scope": SCOPE}

    # ── รหัสเจ้าของ + ด่านเดารหัส ──
    def _locked(self) -> bool:
        t = self.now()
        with self._lock:
            self._fails = [x for x in self._fails if t - x < LOCK_WINDOW]
            return len(self._fails) >= LOCK_FAILS

    def _check_password(self, given) -> bool:
        ok = hmac.compare_digest(hash_secret(given or ""), hash_secret(self.password))
        if not ok:
            with self._lock:
                self._fails.append(self.now())
        return ok

    # ══ ข้อมูล ══
    def _dashboard(self):
        """saisang_data.json ทั้งก้อนผ่าน Apps Script (?action=load) · แคช 2 นาที"""
        if not self.sync_url:
            raise RuntimeError("ยังไม่ได้ตั้ง SYNC_URL ที่บอท — อ่าน dashboard ไม่ได้")
        t, data = self._dash_cache
        if data is not None and self.now() - t < 120:
            return data
        r = self.fetch(self.sync_url + ("&" if "?" in self.sync_url else "?") + "action=load")
        if getattr(r, "status_code", 200) != 200:
            raise RuntimeError(f"dashboard ตอบ HTTP {r.status_code}")
        body = r.json()
        if not body.get("ok"):
            raise RuntimeError("dashboard ตอบไม่ ok")
        data = {"months": body.get("data") if isinstance(body.get("data"), list) else [],
                "updated_at": body.get("updatedAt")}
        self._dash_cache = (self.now(), data)
        return data

    def _today(self):
        return datetime.fromtimestamp(self.now(), self.tz).date()

    @staticmethod
    def _iso(s, name="date"):
        try:
            return datetime.strptime(str(s), "%Y-%m-%d").date().isoformat()
        except ValueError:
            raise ValueError(f"{name} ต้องเป็น YYYY-MM-DD (ค.ศ.)")

    def t_system_status(self, _a):
        out = {"server_time": datetime.fromtimestamp(self.now(), self.tz).isoformat(timespec="seconds"),
               "storage": self.storage_desc, "dashboard_configured": bool(self.sync_url)}
        try:
            with self.db() as conn:
                r = conn.execute("SELECT MAX(slip_date) d, COUNT(*) c FROM slips").fetchone()
            out.update(db_ok=True, latest_slip_date=r["d"], slips_total=int(r["c"] or 0))
        except Exception as e:  # noqa: BLE001
            out.update(db_ok=False, db_error=str(e)[:120])
        out["pos_connected"] = self.pos.on
        if self.pos.on:
            try:
                days = self.pos.sales({"date_from": (self._today() - timedelta(days=6)).isoformat()})["days"]
                out.update(pos_ok=True, pos_latest_day=max(days) if days else None)
            except Exception as e:  # noqa: BLE001
                out.update(pos_ok=False, pos_error=str(e)[:160])
        if self.sync_url:
            try:
                d = self._dashboard()
                dates = [x.get("date") for m in d["months"] for x in (m.get("daily_totals") or []) if x.get("date")]
                out.update(dashboard_ok=True, dashboard_latest_day=max(dates) if dates else None,
                           dashboard_months=[m.get("period") for m in d["months"]],
                           dashboard_updated_at=(datetime.fromtimestamp(d["updated_at"] / 1000, self.tz)
                                                 .isoformat(timespec="seconds") if d.get("updated_at") else None))
            except Exception as e:  # noqa: BLE001
                out.update(dashboard_ok=False, dashboard_error=str(e)[:160])
        return out

    def t_sales_months(self, a):
        months = self._dashboard()["months"]
        period = str(a.get("period") or "").strip()
        if not period:
            return {"months": [{"period": m.get("period"), "total_sales": _num(m.get("total_sales")),
                                "total_expenses": _num(m.get("total_expenses")),
                                "net_profit": _num(m.get("net_profit")),
                                "days": len(m.get("daily_totals") or [])} for m in months]}
        m = next((m for m in months if m.get("period") == period), None)
        if not m:
            return {"found": False, "periods": [x.get("period") for x in months]}
        top = int(a.get("top_menu") or 30)
        menu = sorted(m.get("menu_items") or [], key=lambda x: -(float(x.get("amount") or 0)))[:max(1, min(top, 200))]
        keep = ("period", "total_sales", "total_expenses", "net_profit", "expense_categories", "sales_categories",
                "payment_methods", "daily_totals", "zone_sales", "voids", "recon")
        out = {k: m.get(k) for k in keep if k in m}
        out.update(found=True, menu_items_top=menu, menu_items_count=len(m.get("menu_items") or []))
        return out

    def t_sales_day(self, a):
        day = self._iso(a.get("date") or self._today().isoformat())
        out = {"date": day, "dashboard": None, "payments": None}
        for m in self._dashboard()["months"]:
            for x in m.get("daily_totals") or []:
                if x.get("date") == day:
                    out["dashboard"] = x
                    out["period"] = m.get("period")
            for x in m.get("payment_days") or []:
                if x.get("date") == day:
                    out["payments"] = x.get("payments")
        s = self._slip_totals(day, day).get(day)
        out["slips"] = s
        if out["dashboard"] is None:
            out["note"] = "วันนี้ยังไม่มีในรายงาน POS (นำเข้าตี 1 ของวันถัดไป)"
        return out

    def _slip_totals(self, d_from, d_to):
        groups = self.slip_groups() or []
        where, params = "slip_date >= ? AND slip_date <= ?", [d_from, d_to]
        if groups:
            where += " AND group_id IN (%s)" % ",".join("?" * len(groups))
            params += list(groups)
        with self.db() as conn:
            rows = conn.execute(
                "SELECT slip_date, SUM(CASE WHEN verdict!='FAIL' THEN amount ELSE 0 END) amt, "
                "COUNT(CASE WHEN verdict!='FAIL' THEN 1 END) cnt, "
                "COUNT(CASE WHEN verdict='FAIL' THEN 1 END) fails "
                f"FROM slips WHERE {where} GROUP BY slip_date ORDER BY slip_date", tuple(params)).fetchall()
        return {r["slip_date"]: {"amount": _num(r["amt"] or 0), "count": int(r["cnt"] or 0),
                                 "rejected": int(r["fails"] or 0)} for r in rows}

    def t_list_slips(self, a):
        day = self._iso(a.get("date") or self._today().isoformat())
        groups = self.slip_groups() or []
        where, params = "slip_date = ?", [day]
        if groups:
            where += " AND group_id IN (%s)" % ",".join("?" * len(groups))
            params += list(groups)
        if not a.get("include_rejected"):
            where += " AND verdict != 'FAIL'"
        with self.db() as conn:
            rows = conn.execute(
                "SELECT slip_datetime, sender, amount, bank, account_label, verdict, ref_number "
                f"FROM slips WHERE {where} ORDER BY slip_datetime, id LIMIT 500", tuple(params)).fetchall()
        items = [{**dict(r), "amount": _num(r["amount"])} for r in rows]
        return {"date": day, "count": len(items), "total": _num(sum(x["amount"] or 0 for x in items)),
                "slips": items}

    def t_slip_totals(self, a):
        d_to = self._iso(a.get("date_to") or self._today().isoformat(), "date_to")
        d_from = self._iso(a.get("date_from") or (datetime.strptime(d_to, "%Y-%m-%d").date()
                                                 - timedelta(days=30)).isoformat(), "date_from")
        if d_from > d_to:
            raise ValueError("date_from ต้องไม่เกิน date_to")
        return {"date_from": d_from, "date_to": d_to, "daily": self._slip_totals(d_from, d_to),
                "note": "นับเฉพาะสลิปที่ผ่าน (ตัดปลอม/ซ้ำ) จากกลุ่มรับสลิปจริง"}

    def t_payables(self, a):
        accts = []
        for g in self.payable_groups() or []:
            with self.db() as conn:
                bills = conn.execute(
                    "SELECT doc_date, amount, COALESCE(paid,0) paid, note FROM payable_bills "
                    "WHERE group_id=? AND amount - COALESCE(paid,0) > 0.005 ORDER BY doc_date", (g,)).fetchall()
                pays = conn.execute(
                    "SELECT doc_date, amount, sender, settle_note FROM payable_payments WHERE group_id=? "
                    "ORDER BY doc_date DESC, id DESC LIMIT 10", (g,)).fetchall()
            accts.append({
                "account": f"บัญชี {len(accts) + 1}",
                "outstanding": _num(self.payable_outstanding(g)),
                "unpaid_bills": [{"date": b["doc_date"], "amount": _num(b["amount"]), "paid": _num(b["paid"]),
                                  "remaining": _num(float(b["amount"]) - float(b["paid"])), "note": b["note"]}
                                 for b in bills],
                "recent_payments": [{"date": p["doc_date"], "amount": _num(p["amount"]),
                                     "settled": p["settle_note"]} for p in pays],
            })
        if not accts:
            return {"accounts": [], "note": "ยังไม่ได้ตั้ง PAYABLE_GROUPS ที่บอท"}
        return {"accounts": accts, "note": "เจ้าหนี้การค้า (ร้านเหล้า) ที่บอทเอดบันทึกจากบิล/สลิปในกลุ่ม"}

    def t_reservations(self, a):
        d_from = self._iso(a.get("date_from") or self._today().isoformat(), "date_from")
        d_to = self._iso(a.get("date_to") or (datetime.strptime(d_from, "%Y-%m-%d").date()
                                             + timedelta(days=7)).isoformat(), "date_to")
        with self.db() as conn:
            rows = conn.execute(
                "SELECT id, resv_date, resv_datetime, customer, people, table_no, note, status, confirmed_by "
                "FROM reservations WHERE resv_date >= ? AND resv_date <= ? ORDER BY resv_date, id LIMIT 300",
                (d_from, d_to)).fetchall()
        return {"date_from": d_from, "date_to": d_to, "count": len(rows), "reservations": [dict(r) for r in rows]}

    def t_dining_gaps(self, a):
        days = max(1, min(int(a.get("days") or 30), 365))
        since = (self._today() - timedelta(days=days)).isoformat()
        with self.db() as conn:
            rows = conn.execute(
                "SELECT pair_date, table_no, bill_amount, slip_amount, diff, COALESCE(collected,0) collected "
                "FROM dining_pairs WHERE pair_date >= ? AND diff < -0.005 ORDER BY pair_date, id LIMIT 500",
                (since,)).fetchall()
        items = [dict(r) for r in rows]
        open_ = [x for x in items if not x["collected"]]
        return {"since": since, "short_count": len(items), "open_count": len(open_),
                "open_total": _num(sum(float(x["diff"]) for x in open_)), "items": items,
                "note": "diff = สลิป − บิล (ติดลบ = ลูกค้าโอนขาด) · collected=1 = พนักงานเก็บส่วนต่างแล้ว"}

    TOOLS = [
        ("system_status", "t_system_status", "สถานะระบบ: เวลาเซิร์ฟเวอร์ ฐานข้อมูลบอท dashboard ล่าสุดถึงวันไหน — เรียกก่อนรายงานตัวเลข", {}),
        ("sales_months", "t_sales_months", "ยอดขาย/ค่าใช้จ่าย/กำไรรายเดือนจาก dashboard · ไม่ใส่ period = สรุปทุกเดือน · ใส่ period (เช่น 'ธันวาคม 2569') = รายละเอียดเดือนนั้น (หมวด วิธีจ่าย รายวัน เมนูขายดี โซน ยกเลิก)",
         {"period": {"type": "string", "description": "ชื่อเดือนตามที่ sales_months คืน เช่น 'ธันวาคม 2569'"},
          "top_menu": {"type": "integer", "description": "จำนวนเมนูขายดีที่ต้องการ (ค่าตั้งต้น 30)"}}),
        ("sales_day", "t_sales_day", "ยอดของวันเดียว: ยอดขาย อาหาร/เครื่องดื่ม ต้นทุน กำไร จำนวนบิล วิธีจ่าย จาก POS + ยอดสลิปที่บอทรับของวันนั้น (ไว้เทียบเงินโอน)",
         {"date": {"type": "string", "description": "YYYY-MM-DD (ค่าตั้งต้น วันนี้)"}}),
        ("list_slips", "t_list_slips", "รายการสลิปโอนที่บอทเอดตรวจของวันหนึ่ง (เวลา ผู้โอน ยอด ธนาคาร ผลตรวจ)",
         {"date": {"type": "string", "description": "YYYY-MM-DD (ค่าตั้งต้น วันนี้)"},
          "include_rejected": {"type": "boolean", "description": "รวมสลิปที่ตีตก (ปลอม/ซ้ำ) ด้วย"}}),
        ("slip_totals", "t_slip_totals", "ยอดสลิปรวมรายวันช่วงหนึ่ง (ค่าตั้งต้น 30 วันล่าสุด)",
         {"date_from": {"type": "string"}, "date_to": {"type": "string"}}),
        ("payables", "t_payables", "เจ้าหนี้การค้า: ยอดค้างจ่าย บิลที่ยังไม่จ่าย การจ่ายล่าสุด", {}),
        ("reservations", "t_reservations", "การจองโต๊ะช่วงวัน (ค่าตั้งต้น วันนี้ถึงอีก 7 วัน)",
         {"date_from": {"type": "string"}, "date_to": {"type": "string"}}),
        ("dining_gaps", "t_dining_gaps", "โต๊ะที่ลูกค้าโอนขาด (บิลเทียบสลิป) ย้อนหลัง N วัน และที่ยังไม่ได้เก็บส่วนต่าง",
         {"days": {"type": "integer", "description": "ย้อนหลังกี่วัน (ค่าตั้งต้น 30)"}}),
    ]

    def _all_tools(self):
        return ([(n, getattr(self, f), d, p) for n, f, d, p in self.TOOLS]
                + [(n, getattr(self.pos, f), d, p) for n, f, d, p in self.pos.TOOLS]
                + [(n, getattr(self.writes, f), d, p) for n, f, d, p in self.writes.TOOLS
                   if f == "t_status" or self.writes.has(n)])

    def tool_list(self):
        return [{"name": n, "description": d,
                 "inputSchema": {"type": "object", "properties": p, "additionalProperties": False},
                 "annotations": {"readOnlyHint": not n.startswith(("propose_", "write_", "delete_")),
                                 "destructiveHint": n.startswith("delete_"),
                                 "openWorldHint": False}}
                for n, _f, d, p in self._all_tools()]

    def run_tool(self, name, args):
        fn = next((f for n, f, _d, _p in self._all_tools() if n == name), None)
        if not fn:
            raise LookupError(f"ไม่รู้จักเครื่องมือ {name}")
        return fn(args if isinstance(args, dict) else {})

    # ══ JSON-RPC ══
    def rpc(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        mid, method = msg.get("id"), msg["method"]
        is_note = "id" not in msg

        def reply(result):
            return {"jsonrpc": "2.0", "id": mid, "result": result}

        def fail(code, message):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}
        params = msg.get("params") or {}
        if method == "initialize":
            want = params.get("protocolVersion")
            return reply({"protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[1],
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "saiyangsoi4", "title": "ไส้ย่างซอย๔", "version": "0.1.0"},
                          "instructions": INSTRUCTIONS})
        if method == "ping":
            return reply({})
        if method == "tools/list":
            return reply({"tools": self.tool_list()})
        if method == "tools/call":
            try:
                out = self.run_tool(params.get("name"), params.get("arguments") or {})
            except LookupError as e:
                return fail(-32602, str(e))
            except Exception as e:  # noqa: BLE001 — ส่งเหตุผลกลับให้ Claude บอกผู้ใช้ ไม่ล้มทั้งคำขอ
                return reply({"content": [{"type": "text", "text": str(e)[:300]}], "isError": True})
            return reply({"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)}],
                          "structuredContent": out, "isError": False})
        if is_note or method.startswith("notifications/"):
            return None
        return fail(-32601, f"Method not found: {method}")


def _json(body, status=200, headers=None):
    h = {"Cache-Control": "no-store"}
    h.update(headers or {})
    return Response(json.dumps(body, ensure_ascii=False), status=status, mimetype="application/json", headers=h)


def _page(body_html, status=200):
    doc = ("<!doctype html><html lang='th'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1'><title>เชื่อม Claude · ไส้ย่างซอย๔</title>"
           "<style>body{font-family:system-ui,sans-serif;background:#f6f3ee;color:#2b2622;margin:0;padding:24px}"
           "main{max-width:520px;margin:auto;background:#fff;border:1px solid #e9e5de;border-radius:14px;padding:24px}"
           "h1{font-size:20px;margin:0 0 12px}ul{padding-left:20px;line-height:1.7}"
           "input{font-size:16px;padding:10px;width:100%;box-sizing:border-box;border:1px solid #c9bfb2;border-radius:10px}"
           ".row{display:flex;gap:10px;margin-top:16px}button{font-size:16px;padding:10px 18px;border-radius:10px;"
           "border:1px solid #c9bfb2;background:#fff;color:#2b2622;cursor:pointer}"
           "button.ok{background:#3d6049;border-color:#3d6049;color:#fff}.err{color:#a33}.muted{color:#6b6259;font-size:14px}"
           f"</style></head><body><main>{body_html}</main></body></html>")
    return Response(doc, status=status, mimetype="text/html",
                    headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                             "Content-Security-Policy": "frame-ancestors 'none'"})


def _redirect_with(uri, params):
    u = urlparse(uri)
    q = parse_qsl(u.query) + [(k, v) for k, v in params.items() if v]
    return Response(status=302, headers={"Location": urlunparse(u._replace(query=urlencode(q))),
                                         "Cache-Control": "no-store"})


def create_blueprint(srv: McpServer) -> Blueprint:
    bp = Blueprint("mcp", __name__)
    base = srv.base_url
    resource = f"{base}/mcp"
    prm = f"{base}/.well-known/oauth-protected-resource"

    def off():
        return _json({"error": "not_found", "error_description": "ตัวเชื่อม MCP ปิดอยู่"}, 404)

    @bp.route("/.well-known/oauth-protected-resource", methods=["GET"])
    @bp.route("/.well-known/oauth-protected-resource/mcp", methods=["GET"])
    def protected_resource():
        if not srv.on:
            return off()
        return _json({"resource": resource, "authorization_servers": [base], "scopes_supported": [SCOPE],
                      "bearer_methods_supported": ["header"], "resource_name": "ไส้ย่างซอย๔"})

    @bp.route("/.well-known/oauth-authorization-server", methods=["GET"])
    def auth_server():
        if not srv.on:
            return off()
        return _json({"issuer": base, "authorization_endpoint": f"{base}/oauth/authorize",
                      "token_endpoint": f"{base}/oauth/token", "registration_endpoint": f"{base}/oauth/register",
                      "scopes_supported": [SCOPE], "response_types_supported": ["code"],
                      "grant_types_supported": ["authorization_code", "refresh_token"],
                      "token_endpoint_auth_methods_supported": ["none"], "code_challenge_methods_supported": ["S256"]})

    @bp.route("/oauth/register", methods=["POST"])
    def register():
        if not srv.on:
            return off()
        srv._ensure_tables()
        b = request.get_json(silent=True)
        if not isinstance(b, dict):
            return _json({"error": "invalid_client_metadata", "error_description": "JSON body required"}, 400)
        uris = [str(u) for u in b.get("redirect_uris") or []] if isinstance(b.get("redirect_uris"), list) else []
        if not uris or any(not allowed_redirect(u) for u in uris):
            return _json({"error": "invalid_redirect_uri", "error_description": "redirect not allowed"}, 400)
        if (b.get("token_endpoint_auth_method") or "none") != "none":
            return _json({"error": "invalid_client_metadata", "error_description": "only public clients"}, 400)
        cid = "claude-" + new_secret()[:24]
        name = str(b.get("client_name") or "Claude")[:100]
        with srv.db() as conn:
            conn.execute("INSERT INTO mcp_oauth_client (client_id, client_name, redirect_uris, created_at) "
                         "VALUES (?,?,?,?)", (cid, name, json.dumps(uris[:10]),
                                              datetime.fromtimestamp(srv.now(), srv.tz).isoformat()))
        return _json({"client_id": cid, "client_name": name, "redirect_uris": uris[:10],
                      "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                      "response_types": ["code"], "client_id_issued_at": int(srv.now())}, 201)

    @bp.route("/oauth/authorize", methods=["GET", "POST"])
    def authorize():
        if not srv.on:
            return off()
        srv._ensure_tables()
        src = request.form if request.method == "POST" else request.args
        p = {k: str(src.get(k) or "") for k in ("client_id", "redirect_uri", "response_type", "code_challenge",
                                                  "code_challenge_method", "state", "scope", "resource")}
        client = srv._get_client(p["client_id"])
        if not client:
            return _page("<h1>เชื่อม Claude ไม่ได้</h1><p>ไม่รู้จักแอปที่ขอเชื่อม (client_id ไม่ถูกต้อง)</p>", 400)
        if not redirect_matches(client["redirect_uris"], p["redirect_uri"]):
            return _page("<h1>เชื่อม Claude ไม่ได้</h1><p>ที่อยู่ส่งกลับไม่ตรงกับที่ลงทะเบียน</p>", 400)
        if p["response_type"] != "code":
            return _redirect_with(p["redirect_uri"], {"error": "unsupported_response_type", "state": p["state"]})
        if not p["code_challenge"] or p["code_challenge_method"] != "S256":
            return _redirect_with(p["redirect_uri"], {"error": "invalid_request", "state": p["state"]})
        if p["resource"] and p["resource"].rstrip("/") != resource:
            return _redirect_with(p["redirect_uri"], {"error": "invalid_target", "state": p["state"]})

        err = ""
        if request.method == "POST":
            if request.form.get("decision") != "allow":
                return _redirect_with(p["redirect_uri"], {"error": "access_denied", "state": p["state"]})
            if srv._locked():
                err = "ใส่รหัสผิดหลายครั้ง — รอ 15 นาทีแล้วลองใหม่"
            elif srv._check_password(request.form.get("password")):
                code = new_secret()
                srv._save_grant("code", code, client["client_id"], CODE_TTL, p["redirect_uri"], p["code_challenge"])
                print(f"[mcp] เจ้าของอนุญาตให้ {client.get('client_name')} เชื่อมแล้ว", flush=True)
                return _redirect_with(p["redirect_uri"], {"code": code, "state": p["state"], "iss": base})
            else:
                err = "รหัสไม่ถูกต้อง"
        host = urlparse(p["redirect_uri"]).hostname or "?"
        hidden = "".join(f"<input type='hidden' name='{html.escape(k)}' value='{html.escape(v, quote=True)}'>"
                         for k, v in p.items())
        return _page(
            f"<h1>อนุญาตให้ {html.escape(client.get('client_name') or 'Claude')} อ่านข้อมูลร้านไส้ย่างซอย๔?</h1>"
            "<ul><li>อ่าน: ใบเสร็จ/ยอดขาย/เมนู/กะจาก POS · ยอดขาย-กำไรจาก dashboard · สลิปโอน · เจ้าหนี้ · จองโต๊ะ · โต๊ะโอนขาด</li>"
            "<li>แก้: เสนอได้อย่างเดียว (จองโต๊ะ · เจ้าหนี้ · ราคา/ของหมดในเมนู POS) — มีผลเมื่อคุณเปิดลิงก์แล้วกดยืนยันด้วยรหัสนี้ทุกครั้ง</li>"
            "<li>ทำไม่ได้: ใบเสร็จขาย รหัสพนักงาน ส่งข้อความหาลูกค้า</li></ul>"
            f"<p class='muted'>ส่งกลับไปที่ <b>{html.escape(host)}</b> · ใช้ได้ 30 วัน ต่ออายุเองเมื่อใช้งาน "
            "· เปลี่ยน MCP_OWNER_PASSWORD หรือปิด MCP_ENABLED ที่ Render = ตัดการเชื่อม</p>"
            + (f"<p class='err'>{html.escape(err)}</p>" if err else "")
            + f"<form method='post' action='/oauth/authorize'>{hidden}"
            "<label>รหัสเจ้าของร้าน<br><input type='password' name='password' autocomplete='current-password' required></label>"
            "<div class='row'><button class='ok' type='submit' name='decision' value='allow'>อนุญาต</button>"
            "<button type='submit' name='decision' value='deny' formnovalidate>ไม่อนุญาต</button></div></form>",
            401 if err else 200)

    @bp.route("/oauth/token", methods=["POST"])
    def token():
        if not srv.on:
            return off()
        srv._ensure_tables()
        f = request.get_json(silent=True) if request.is_json else request.form
        f = f or {}
        gt = f.get("grant_type")
        if gt == "authorization_code":
            g = srv._take_grant(f.get("code") or "", "code")
            if not g or g["client_id"] != f.get("client_id"):
                return _json({"error": "invalid_grant", "error_description": "code invalid, used or expired"}, 400)
            if g["redirect_uri"] != f.get("redirect_uri"):
                return _json({"error": "invalid_grant", "error_description": "redirect_uri mismatch"}, 400)
            if not pkce_ok(f.get("code_verifier"), g["code_challenge"]):
                return _json({"error": "invalid_grant", "error_description": "PKCE verification failed"}, 400)
            status, body = srv._tokens(g["client_id"])
            return _json(body, status)
        if gt == "refresh_token":
            g = srv._take_grant(f.get("refresh_token") or "", "refresh")
            if not g or (f.get("client_id") and g["client_id"] != f.get("client_id")):
                return _json({"error": "invalid_grant", "error_description": "refresh token invalid, used or expired"}, 400)
            status, body = srv._tokens(g["client_id"])
            return _json(body, status)
        return _json({"error": "unsupported_grant_type"}, 400)

    @bp.route("/mcp/confirm/<cid>", methods=["GET", "POST"])
    def confirm(cid):
        if not srv.on:
            return off()
        srv._ensure_tables()
        c = srv.writes.get(cid)
        if not c:
            return _page("<h1>ไม่พบใบเสนอนี้</h1><p>ลิงก์ผิดหรือถูกลบแล้ว</p>", 404)
        err = ""
        if request.method == "POST" and c["status"] == "pending":
            approve = request.form.get("decision") == "approve"
            if srv._locked():
                err = "ใส่รหัสผิดหลายครั้ง — รอ 15 นาทีแล้วลองใหม่"
            elif not srv._check_password(request.form.get("password")):
                # ไม่ยืนยันก็ต้องใช้รหัส — กันคนที่ได้ลิงก์ไปกดทิ้งใบของเจ้าของ
                err = "รหัสไม่ถูกต้อง"
            else:
                srv.writes.decide(cid, approve)
                return _page(srv.writes.page_body(srv.writes.get(cid), done=True))
        return _page(srv.writes.page_body(c, err), 401 if err else 200)

    @bp.route("/mcp", methods=["GET", "POST", "DELETE"])
    def mcp():
        if not srv.on:
            return off()
        srv._ensure_tables()
        auth = request.headers.get("Authorization", "")
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not tok or not srv._get_access(tok):
            why = "invalid_token" if tok else "unauthorized"
            extra = ', error="invalid_token"' if tok else ""
            return _json({"error": why}, 401,
                         {"WWW-Authenticate": f'Bearer resource_metadata="{prm}", scope="{SCOPE}"{extra}'})
        if request.method == "GET":
            return _json({"error": "SSE stream not offered"}, 405, {"Allow": "POST, DELETE"})
        if request.method == "DELETE":
            return Response(status=204)
        if (request.content_length or 0) > MAX_BODY:
            return _json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "body too large"}}, 413)
        try:
            msg = json.loads(request.get_data(as_text=True) or "")
        except ValueError:
            return _json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)
        batch = isinstance(msg, list)
        outs = [o for o in (srv.rpc(x) for x in (msg if batch else [msg])) if o is not None]
        if not outs:
            return Response(status=202)
        return _json(outs if batch else outs[0])

    return bp


def register(app, **deps):
    """เรียกจาก app.py — env อ่านที่นี่ที่เดียว"""
    from mcp_pos import PosTools, pg_source, pg_easypos
    pos_url = os.environ.get("POS_DATABASE_URL", "").strip()
    loader = archive = easypos = None
    if pos_url:
        import psycopg2
        loader, archive = pg_source(pos_url, psycopg2)
        easypos = pg_easypos(pos_url, psycopg2)
    deps.setdefault("pos", PosTools(tz=deps["tz"], now=time.time, loader=loader, archive=archive, easypos=easypos))
    pos_w = os.environ.get("POS_WRITE_DATABASE_URL", "").strip()
    if pos_w:
        import psycopg2
        from mcp_pos import pg_menu_writer
        deps.setdefault("appliers", {})["pos_menu"] = pg_menu_writer(pos_w, psycopg2)
    srv = McpServer(
        enabled=os.environ.get("MCP_ENABLED", "").strip() in ("1", "true", "yes"),
        password=os.environ.get("MCP_OWNER_PASSWORD", ""),
        base_url=(os.environ.get("MCP_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip(),
        **deps)
    app.register_blueprint(create_blueprint(srv))
    return srv
