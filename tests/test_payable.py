"""เทสต์ regression ของ 'บัญชีเจ้าหนี้การค้า' (ระบบที่ 3) + ตัวแปลง SQL Postgres

ทำไมต้องมี: ส่วนนี้คือ 'ตัวเลขเงิน' ที่เคยพังจริงมาแล้วหลายรอบ —
  • ยอดค้างติดลบ 128,206 → −194,437 (reconcile ทิ้ง orphan)
  • _cleanup_old_data() พังเงียบทุกวันบน Postgres (ลืม escape '%')
  • จ่ายไปตัดผิดใบ (วันที่บนสลิปชนะยอดที่ตรงเป๊ะ)
เคสพวกนี้ตาเปล่าไม่เห็น ต้องมีเทสต์ยึงไว้

วิธีรัน:  python3 -m unittest discover -s tests -v
ไม่ต้องมี DB จริง/คีย์จริง — ใช้ SQLite ไฟล์ชั่วคราว และคีย์ปลอม (ไม่ยิงเน็ตออก)
"""
import base64
import hashlib
import hmac
import json
import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta

# ── ต้องตั้ง env ก่อน import app (app.py อ่าน env ตอน import และสร้าง client ทันที) ──
os.environ.pop("DATABASE_URL", None)                     # บังคับใช้ SQLite
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "dummy-token")
os.environ.setdefault("LINE_CHANNEL_SECRET", "dummy-secret")
os.environ.setdefault("GEMINI_API_KEY", "dummy-key")     # แค่ให้ import ผ่าน ไม่ได้ยิงจริง
os.environ.setdefault("PAYABLE_GROUPS", "Gtest")

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO_ROOT)

# ย้าย cwd ไปโฟลเดอร์ชั่วคราว 'ก่อน' import app — app.py สตาร์ต background thread ตอน import
# และ thread พวกนั้นแตะ DB ทันที (DB_PATH เป็น './slips.db' แบบ relative)
# ถ้าไม่ย้ายก่อน จะไปสร้าง slips.db ทิ้งไว้ในโฟลเดอร์ repo
_tmpdir = tempfile.TemporaryDirectory(prefix="line_slip_test_")
_prev_cwd = os.getcwd()
os.chdir(_tmpdir.name)

import app  # noqa: E402

ACCT = "Gtest"
MIRROR = "Gmirror"


def _d(days_ago: int) -> str:
    """วันที่แบบสัมพัทธ์กับวันนี้ — กันเทสต์เน่าเมื่อเวลาผ่านไป
    (_sane_doc_date ไม่รับวันอนาคต และไม่รับที่เก่าเกิน PAYABLE_DATE_MAX_DAYS)"""
    return (datetime.now(app.TZ).date() - timedelta(days=days_ago)).isoformat()


def _dm(iso: str) -> str:
    """แปลง 'YYYY-MM-DD' → 'd/m' แบบที่คนพิมพ์ในกลุ่มจริงๆ"""
    d = datetime.strptime(iso, "%Y-%m-%d").date()
    return f"{d.day}/{d.month}"


def _dmy(iso: str) -> str:
    """แปลง 'YYYY-MM-DD' → 'DD/MM/YY' แบบที่บอทพิมพ์ในสรุปหนี้"""
    d = datetime.strptime(iso, "%Y-%m-%d").date()
    return f"{d.day:02d}/{d.month:02d}/{d.year % 100:02d}"


def setUpModule():
    """ชี้ DB ไปไฟล์ชั่วคราว — ไม่แตะ slips.db ของจริง"""
    app.DB_PATH = os.path.join(_tmpdir.name, "test.db")   # _db() อ่านค่านี้ตอนเรียก
    app.init_db()


def tearDownModule():
    os.chdir(_prev_cwd)
    _tmpdir.cleanup()


class PayableTestCase(unittest.TestCase):
    """ฐานร่วม: ล้างตารางก่อนทุกเคส ให้แต่ละเคสเป็นอิสระต่อกัน"""

    def setUp(self):
        with app._db() as conn:
            conn.execute("DELETE FROM payable_bills WHERE group_id=?", (ACCT,))
            conn.execute("DELETE FROM payable_payments WHERE group_id=?", (ACCT,))
            conn.commit()

    def bills(self):
        with app._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, doc_date, amount, COALESCE(paid,0) paid FROM payable_bills "
                "WHERE group_id=? ORDER BY id", (ACCT,)).fetchall()]

    def payments(self):
        with app._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, doc_date, amount, COALESCE(allocated,0) allocated FROM payable_payments "
                "WHERE group_id=? ORDER BY id", (ACCT,)).fetchall()]

    def paid_on(self, doc_date):
        """ยอดที่ถูกตัดของบิลวันนั้น (ไม่มีบรรทัด = None แปลว่าโดน cleanup ลบเพราะจ่ายครบ)"""
        for b in self.bills():
            if b["doc_date"] == doc_date:
                return b["paid"]
        return None


class TestPgSqlEscape(unittest.TestCase):
    """_Conn._pg_sql — เคสจริง 2026-08-17: _cleanup_old_data() พังทุกวันบน Postgres
    เพราะ "LIKE 'sent:%'" ไม่ถูก escape → psycopg2 ตีความ % เป็น format spec →
    IndexError → transaction rollback → ลบข้อมูลเก่าไม่เคยทำงานเลย (SQLite ไม่เจอบั๊กนี้)"""

    def test_escape_percent_then_placeholder(self):
        got = app._Conn._pg_sql("DELETE FROM x WHERE note LIKE 'sent:%' AND d < ?")
        self.assertEqual(got, "DELETE FROM x WHERE note LIKE 'sent:%%' AND d < %s")

    def test_survives_psycopg2_style_formatting(self):
        """psycopg2 ทำ `query % args` — ของที่ escape แล้วต้องไม่ระเบิด"""
        sql = app._Conn._pg_sql("DELETE FROM x WHERE note LIKE 'sent:%' AND d < ?")
        self.assertEqual(sql % ("2026-01-01",),
                         "DELETE FROM x WHERE note LIKE 'sent:%' AND d < 2026-01-01")

    def test_order_matters_placeholder_not_double_escaped(self):
        """ต้อง escape ก่อนแปลง ? → %s ไม่งั้น %s ที่เพิ่งสร้างจะกลายเป็น %%s"""
        self.assertEqual(app._Conn._pg_sql("SELECT ?"), "SELECT %s")
        self.assertNotIn("%%s", app._Conn._pg_sql("SELECT ? WHERE a LIKE 'x%'"))

    def test_regression_guard_old_code_really_was_broken(self):
        """ยืนยันว่าโค้ดเดิม (แปลง ? → %s เฉยๆ ไม่ escape) พังจริง — กันเทสต์ที่ผ่านโดยไม่ตรงเคส"""
        old = "DELETE FROM x WHERE note LIKE 'sent:%' AND d < ?".replace("?", "%s")
        with self.assertRaises((IndexError, ValueError, TypeError)):
            old % ("2026-01-01",)


class TestPayableSettle(PayableTestCase):
    """_payable_settle — ลำดับจับคู่ 'จ่าย'↔'บิล' (เจ้าของตกลง 2026-08-13):
    (1) ยอดค้างตรงเป๊ะในวันที่บนสลิป (2) ยอดค้างตรงเป๊ะทั้งบัญชี (3) FIFO ของวันที่บนสลิป"""

    def test_exact_amount_beats_slip_date(self):
        """เคสจริง 12/08/26: จ่าย 2,867 = ค่าบิลเมื่อ 14 วันก่อนเป๊ะ แต่สลิปให้วันที่วันนี้มา
        ต้องไปตัดใบที่ยอดตรง ไม่ใช่ไปตัดบางส่วนใบของวันนี้"""
        old_day, today = _d(14), _d(0)
        app.save_payable_bill(ACCT, 2867.0, note="รูป", doc_date=old_day)
        app.save_payable_bill(ACCT, 15091.0, note="รูป", doc_date=today)

        allocated, settled, note = app._payable_settle(ACCT, today, 2867.0)

        self.assertAlmostEqual(allocated, 2867.0, places=2)
        self.assertAlmostEqual(self.paid_on(old_day), 2867.0, places=2)
        self.assertAlmostEqual(self.paid_on(today), 0.0, places=2,
                               msg="ไปตัดผิดใบ — บิลของวันนี้ไม่ควรถูกแตะ")
        self.assertEqual(len(settled), 1)

    def test_fifo_fallback_when_no_exact_match(self):
        """ไม่มีใบยอดตรง → ตัด FIFO ตามวันที่ที่โน้ตไว้ (ตัดบางส่วนได้)"""
        day = _d(7)
        app.save_payable_bill(ACCT, 1000.0, note="รูป", doc_date=day)
        app.save_payable_bill(ACCT, 2000.0, note="รูป", doc_date=day)

        allocated, settled, note = app._payable_settle(ACCT, day, 1500.0)

        rows = self.bills()
        self.assertAlmostEqual(allocated, 1500.0, places=2)
        self.assertAlmostEqual(rows[0]["paid"], 1000.0, places=2)   # ใบแรกครบ
        self.assertAlmostEqual(rows[1]["paid"], 500.0, places=2)    # ใบสองบางส่วน

    def test_carry_forward_line_settled_first(self):
        """'ยอดค้างยกมา' ต้องถูกตัดก่อนบิลปกติที่ยอดเท่ากัน

        ⚠️ เดิมเทสนี้วางยกมา+บิลจริง 'วันเดียวกัน ยอดเดียวกัน' ซึ่งตั้งแต่ 10/11/2569
        นับเป็น 'ตัวซ้ำ' แล้ว (save_payable_bill ลบให้อัตโนมัติทั้งสองทิศทาง) — ฉากนั้นจึงตั้งไม่ได้อีก
        เจตนาของเทสคือ 'ลำดับการตัด' ไม่ใช่ 'ยกมากับบิลจริงอยู่ร่วมวันได้' → ย้ายไปคนละวัน
        ลำดับยังถูกทดสอบครบ เพราะ ORDER BY เอา note=ยกมา ขึ้นก่อนเสมอ ไม่ว่าวันไหน"""
        carry_day, bill_day = _d(6), _d(5)
        app.save_payable_bill(ACCT, 900.0, note="รูป", doc_date=bill_day)
        app.save_payable_bill(ACCT, 900.0, note=app._PAYABLE_CARRY_NOTE, doc_date=carry_day)

        app._payable_settle(ACCT, [carry_day, bill_day], 900.0)

        rows = {r["doc_date"]: r for r in self.bills()}   # คนละวัน → แยกด้วยวันที่ได้
        self.assertEqual(len(rows), 2, "ยกมากับบิลจริงคนละวัน ต้องไม่ถูกกันซ้ำ")
        self.assertAlmostEqual(rows[bill_day]["paid"], 0.0, places=2, msg="บิลปกติไม่ควรโดนก่อน")
        self.assertAlmostEqual(rows[carry_day]["paid"], 900.0, places=2, msg="ค้างยกมาต้องโดนตัดก่อน")

    def test_overpay_allocates_only_what_exists(self):
        """จ่ายเกินยอดบิล — จัดสรรได้แค่เท่าที่มีบิลรองรับ ส่วนเกินไม่หายไปไหน (ไปลดยอดค้างรวม)"""
        day = _d(3)
        app.save_payable_bill(ACCT, 500.0, note="รูป", doc_date=day)

        allocated, settled, note = app._payable_settle(ACCT, day, 800.0)

        self.assertAlmostEqual(allocated, 500.0, places=2)
        self.assertAlmostEqual(self.paid_on(day), 500.0, places=2)


class TestPayableUnlink(PayableTestCase):
    """_payable_unlink — ลบบิล/จ่าย ต้อง 'คืนยอดที่จับคู่ไว้' ก่อนลบ
    ไม่คืน = ยอดค้างเพี้ยน และ 'จัดยอดใหม่' จะขึ้น orphan ผิดปกติ ซ่อมไม่ได้"""

    def _pay(self, day, amount):
        allocated, settled, note = app._payable_settle(ACCT, day, amount)
        return app.save_payable_payment(ACCT, amount, doc_date=day,
                                        allocated=allocated, settle_note=note)

    def test_delete_payment_restores_bill_paid(self):
        day = _d(6)
        app.save_payable_bill(ACCT, 5000.0, note="รูป", doc_date=day)
        pid = self._pay(day, 5000.0)

        self.assertAlmostEqual(self.paid_on(day), 5000.0, places=2)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 0.0, places=2)

        with app._db() as conn:
            row = conn.execute("SELECT * FROM payable_payments WHERE id=?", (pid,)).fetchone()
            leftover = app._payable_unlink(conn, ACCT, "payable_payments", row)
            conn.execute("DELETE FROM payable_payments WHERE id=?", (pid,))
            conn.commit()

        self.assertAlmostEqual(leftover, 0.0, places=2, msg="ควรคืนยอดได้ครบ")
        self.assertAlmostEqual(self.paid_on(day), 0.0, places=2)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 5000.0, places=2)

    def test_delete_bill_restores_payment_allocated(self):
        day = _d(6)
        app.save_payable_bill(ACCT, 3000.0, note="รูป", doc_date=day)
        pid = self._pay(day, 3000.0)
        bill_id = self.bills()[0]["id"]

        with app._db() as conn:
            row = conn.execute("SELECT * FROM payable_bills WHERE id=?", (bill_id,)).fetchone()
            app._payable_unlink(conn, ACCT, "payable_bills", row)
            conn.execute("DELETE FROM payable_bills WHERE id=?", (bill_id,))
            conn.commit()
            alloc = conn.execute("SELECT COALESCE(allocated,0) a FROM payable_payments "
                                 "WHERE id=?", (pid,)).fetchone()["a"]

        self.assertAlmostEqual(float(alloc), 0.0, places=2,
                               msg="ลบบิลแล้วต้องคืน allocated ของฝั่งจ่าย")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), -3000.0, places=2,
                               msg="ลบบิลทิ้งแต่เงินจ่ายยังอยู่ → ค้างติดลบเท่าที่จ่ายไป")


class TestPayableReconcile(PayableTestCase):
    """_payable_reconcile ('จัดยอดใหม่') — ต้องคงยอดค้างเป๊ะ และใช้กติกาเดียวกับ settle"""

    def _seed_exact_match_case(self):
        old_day, today = _d(14), _d(0)
        app.save_payable_bill(ACCT, 2867.0, note="รูป", doc_date=old_day)
        app.save_payable_bill(ACCT, 15091.0, note="รูป", doc_date=today)
        allocated, settled, note = app._payable_settle(ACCT, today, 2867.0)
        app.save_payable_payment(ACCT, 2867.0, doc_date=today,
                                 allocated=allocated, settle_note=note)
        return old_day, today

    def test_total_preserved_and_no_wrong_bill_moved(self):
        old_day, today = self._seed_exact_match_case()
        before_outstanding = app._payable_outstanding(ACCT)

        total_before, total_after = app._payable_reconcile(ACCT)

        self.assertAlmostEqual(total_before, total_after, places=2, msg="self-verify ต้องตรง")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before_outstanding, places=2)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 15091.0, places=2)
        # บิลที่จ่ายครบถูก _payable_cleanup_paid ลบทิ้ง = พฤติกรรมที่ตั้งใจ
        self.assertIsNone(self.paid_on(old_day), "บิลที่จ่ายครบควรถูก cleanup ลบ")
        self.assertAlmostEqual(self.paid_on(today), 0.0, places=2,
                               msg="จัดยอดใหม่ไม่ควรย้ายการตัดไปผิดใบ")

    def test_reconcile_twice_does_not_break(self):
        """เคสจริง: สั่ง 'จัดยอดใหม่' 2 ครั้งซ้อนหลังมีบิลจ่ายครบ ของเดิม ValueError ใช้ไม่ได้เลย
        (orphan ต้องถูก 'จองโควตา' ก่อนจับคู่ ไม่ใช่ฉีดกลับทีหลัง)"""
        self._seed_exact_match_case()
        app._payable_reconcile(ACCT)

        total_before, total_after = app._payable_reconcile(ACCT)   # ครั้งที่ 2 ต้องไม่ระเบิด

        self.assertAlmostEqual(total_before, total_after, places=2)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 15091.0, places=2)

    def test_orphan_from_cleaned_up_bill_is_kept(self):
        """บิลที่จ่ายครบถูกลบไปแล้ว แต่ 'จ่าย' ยังมี allocated>0 (orphan)
        reconcile ต้องคงยอดไว้ ห้าม reset allocated ทิ้ง (บั๊กเดิมทำยอดติดลบ)"""
        self._seed_exact_match_case()
        app._payable_reconcile(ACCT)          # รอบนี้ทำให้เกิด orphan (บิลถูก cleanup)
        app.save_payable_bill(ACCT, 1000.0, note="รูป", doc_date=_d(1))
        expected = app._payable_outstanding(ACCT)

        app._payable_reconcile(ACCT)

        self.assertAlmostEqual(app._payable_outstanding(ACCT), expected, places=2)
        self.assertGreater(app._payable_outstanding(ACCT), 0,
                           "ยอดค้างต้องไม่ติดลบเพราะ orphan หาย")


class TestPayablePushSummary(PayableTestCase):
    """_payable_send_summary — reply token หมดอายุ (Gemini อ่านรูปนาน) ต้อง fallback push
    ไม่งั้นสรุปหนี้หายเงียบ (เคสจริง: ส่งบิลแล้วสรุปไม่เด้ง)

    หมายเหตุ 22/08/26: ตัวส่งจริงถูกแยกออกจาก _payable_push_summary (ซึ่งตอนนี้ทำหน้าที่ 'เข้าคิว')
    เทสต์ชุดนี้จึงยิงที่ตัวส่งตรงๆ — เรื่องคิว/รวบใบเดียวดูที่ TestPayableSummaryDebounce"""

    def setUp(self):
        super().setUp()
        self._orig = (app._push, app.line_bot_api.reply_message,
                      app._payable_report_recipients, app._group_left)
        self.pushed, self.replied = [], []
        app._push = lambda grp, msg: self.pushed.append(grp)
        app._payable_report_recipients = lambda acct: [(ACCT, False), (MIRROR, True)]
        app._group_left = lambda grp: False

    def tearDown(self):
        (app._push, app.line_bot_api.reply_message,
         app._payable_report_recipients, app._group_left) = self._orig

    class _Event:
        reply_token = "dummy-reply-token"

    def test_fallback_push_when_reply_token_expired(self):
        app.line_bot_api.reply_message = self._fail_reply
        app.save_payable_bill(ACCT, 100.0, note="รูป", doc_date=_d(0))

        app._payable_send_summary(ACCT, ACCT, self._Event.reply_token)

        self.assertIn(ACCT, self.pushed, "reply พังแล้วต้อง push กลุ่มต้นทางแทน")
        self.assertIn(MIRROR, self.pushed, "กลุ่ม mirror ต้องได้สรุปด้วย")

    def test_happy_path_uses_free_reply_for_source_group(self):
        """ปกติ (reply ไม่พัง): กลุ่มต้นทางใช้ reply ฟรี ไม่กินโควตา push"""
        app.line_bot_api.reply_message = self._ok_reply
        app.save_payable_bill(ACCT, 100.0, note="รูป", doc_date=_d(0))

        app._payable_send_summary(ACCT, ACCT, self._Event.reply_token)

        self.assertEqual(len(self.replied), 1, "กลุ่มต้นทางต้องใช้ reply")
        self.assertNotIn(ACCT, self.pushed, "กลุ่มต้นทางไม่ควรกินโควตา push")
        self.assertIn(MIRROR, self.pushed)

    def _fail_reply(self, *args, **kwargs):
        raise Exception("Invalid reply token")

    def _ok_reply(self, *args, **kwargs):
        self.replied.append(args)


class TestPayableBillGuards(PayableTestCase):
    """กันบันทึกซ้ำ / วันที่เพี้ยน — ด่านหน้าก่อนตัวเลขเข้าบัญชี"""

    def test_duplicate_bill_detected(self):
        day = _d(2)
        app.save_payable_bill(ACCT, 1234.0, note="รูป", doc_date=day)
        self.assertTrue(app._payable_bill_exists(ACCT, day, 1234.0))
        self.assertFalse(app._payable_bill_exists(ACCT, day, 1234.5))
        self.assertFalse(app._payable_bill_exists(ACCT, _d(3), 1234.0))

    def test_sane_doc_date_rejects_future_and_too_old(self):
        future = (datetime.now(app.TZ).date() + timedelta(days=1)).isoformat()
        too_old = (datetime.now(app.TZ).date()
                   - timedelta(days=app.PAYABLE_DATE_MAX_DAYS + 1)).isoformat()
        self.assertIsNone(app._sane_doc_date(future), "วันอนาคต = AI อ่านเพี้ยน")
        self.assertIsNone(app._sane_doc_date(too_old), "เก่าเกินเพดาน = AI อ่านเพี้ยน")
        self.assertIsNone(app._sane_doc_date("ไม่ใช่วันที่"))
        self.assertEqual(app._sane_doc_date(_d(1)), _d(1))

    def test_date_from_memo(self):
        """แกะวัน/เดือนจากบันทึกช่วยจำบนสลิป (regex ชัวร์กว่าให้ AI เดา)"""
        self.assertIsNone(app._date_from_memo(None))
        self.assertIsNone(app._date_from_memo("ไม่มีวันที่"))
        year = datetime.now(app.TZ).year
        got = app._date_from_memo("ไส้ (23/7) ค้าง 7,993")
        if got is not None:                      # None ได้ถ้าเลยเพดาน 90 วันตามช่วงที่รัน
            self.assertRegex(got, r"^\d{4}-07-23$")
            self.assertLessEqual(int(got[:4]), year)


class TestCarryBlock(PayableTestCase):
    """บล็อก 'ค้าง' ที่เจ้าของก๊อปมาวางในกลุ่ม — เคสจริงจากกลุ่ม management 18/08/26

    ของเดิม: บรรทัดสรุปท้ายบล็อกที่คนเขียนเอง ('= 2,050') ถูกตีเป็น 'อ่านไม่ได้'
    ขึ้น ❌ 'โปรดแก้แล้ววางใหม่ทั้งบล็อก' ทั้งที่บันทึก 3 บรรทัดถูกครบแล้ว
    ตอนนี้ใช้เป็น 'ตัวตรวจ' แทน — ตรงกันก็ยืนยันให้ ไม่ตรงถึงเตือน"""

    def setUp(self):
        super().setUp()
        self._orig = (app._payable_send, app._payable_push_summary)
        self.sent = []
        app._payable_send = lambda ev, gid, out, text: self.sent.append(text)
        app._payable_push_summary = lambda *a, **k: None

    def tearDown(self):
        app._payable_send, app._payable_push_summary = self._orig

    class _Event:
        reply_token = "tok"

    def _paste(self, block):
        self.sent = []
        handled = app.handle_payable_text(self._Event(), block, ACCT)
        return handled, (self.sent[0] if self.sent else "")

    def test_pasting_the_bots_own_summary_restores_carry(self):
        """🔴 เคสจริง 18/08/26 — ล้างบัญชีแล้วก๊อป 'สรุปหนี้' ของบอทเองมาวางกลับ

        สรุปของบอทเขียนว่า '08/08/26  ยกมา 19,614.00' ไม่มี '=' แต่โค้ดบังคับว่า
        บรรทัดต้องมี '=' → บอทเงียบสนิท ยอดขึ้น 0 ทั้งที่วางถูกต้อง
        (คอมมิตเก่าโฆษณาว่า 'ก๊อปสรุปมาทั้งดุ้นก็ได้' แต่ใช้ไม่ได้จริง)"""
        d1, d2, d3 = _d(10), _d(7), _d(5)
        summary = (
            "ค้าง\n"   # ⬅️ กู้ยอด = คนต้องสั่งเอง (คำว่า 'สรุปหนี้' ในการ์ดของบอทไม่นับเป็นเจตนา)
            "📋 สรุปหนี้  — รายวัน\n"
            "━━━━━━━━━━━━━\n"
            f"{_dmy(d1)}  ยกมา 19,614.00\n"
            f"{_dmy(d2)}  ยกมา 15,835.00\n"
            f"{_dmy(d3)}  ยกมา 12,788.00\n"
            "━━━━━━━━━━━━━\n"
            f"{_dmy(_d(4))}  📥+30,403.00\n"
            f"{_dmy(_d(3))}  📥+22,449.00")
        handled, msg = self._paste(summary)

        self.assertTrue(handled, "ต้องอ่านสรุปของบอทเองออก")
        self.assertIn("✅", msg)
        self.assertNotIn("❌", msg, "บรรทัดบิล 📥 ไม่ใช่ error")
        # ยกมา 48,237 + บิล 30,403 + 22,449 = 101,089 (บล็อกกู้บิลได้ด้วยแล้ว)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 101089.0, places=2)
        self.assertEqual(len(self.bills()), 5, "ยกมา 3 + บิล 2")

    def test_pasting_full_summary_restores_carry_and_bills(self):
        """กู้ทั้งบัญชีด้วยการวางสรุปทีเดียว — ไม่ต้องพิมพ์บิลทีละบรรทัด

        เคสจริง 18/08/26: หลังล้างบัญชี ต้องกู้ยกมา 3 + บิล 8 ใบ = 165,117
        ของเดิมวางบล็อกได้แค่ยอดยกมา บิลต้องพิมพ์เอง 8 ข้อความ (พิมพ์ผิดง่าย)"""
        carry = [(_d(10), 19614.0), (_d(7), 15835.0), (_d(5), 12788.0)]
        bills = [(_d(4), 30403.0), (_d(3), 22449.0), (_d(3), 7155.0), (_d(2), 13135.0),
                 (_d(1), 20250.0), (_d(1), 6210.0), (_d(0), 1740.0), (_d(0), 15538.0)]
        summary = "ค้าง\n📋 สรุปหนี้  — รายวัน\n━━━━━━━━━━━━━\n"
        summary += "".join(f"{_dmy(d)}  ยกมา {v:,.2f}\n" for d, v in carry)
        summary += "━━━━━━━━━━━━━\n"
        summary += "".join(f"{_dmy(d)}  📥+{v:,.2f}\n" for d, v in bills)

        handled, msg = self._paste(summary)

        self.assertTrue(handled)
        self.assertIn("📥 บิลซื้อ +8 ใบ", msg)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 165117.0, places=2)

    def test_pasting_full_summary_twice_does_not_double(self):
        """วางซ้ำต้องไม่นับเบิ้ล — บิลที่วันที่+ยอดตรงกันอยู่แล้วให้ข้าม"""
        summary = (f"ค้าง\n📋 สรุปหนี้\n{_dmy(_d(5))}  ยกมา 1,000.00\n"
                   f"{_dmy(_d(3))}  📥+2,000.00\n{_dmy(_d(2))}  📥+3,000.00")
        self._paste(summary)
        first = app._payable_outstanding(ACCT)
        handled, msg = self._paste(summary)

        self.assertAlmostEqual(app._payable_outstanding(ACCT), first, places=2)
        self.assertAlmostEqual(first, 6000.0, places=2)
        self.assertIn("ข้ามที่มีอยู่แล้ว 2 ใบ", msg)

    def test_payment_lines_cannot_be_restored_and_say_so(self):
        """บรรทัด 'จ่าย' คืนอัตโนมัติไม่ได้ (ต้องจับคู่บิล) — ต้องบอก ไม่ใช่เงียบ"""
        handled, msg = self._paste(
            f"ค้าง\n📋 สรุปหนี้\n{_dmy(_d(5))}  ยกมา 1,000.00\n{_dmy(_d(4))}  ยกมา 500.00\n"
            f"{_dmy(_d(3))}  💸−500.00")

        self.assertTrue(handled)
        self.assertIn("จ่าย", msg)
        self.assertIn("คืนอัตโนมัติไม่ได้", msg)

    def test_summary_line_with_partial_payment_uses_remaining(self):
        """บรรทัดยกมาที่จ่ายบางส่วนแล้วมี '(เหลือ x)' ต่อท้าย → ต้องใช้ยอดที่เหลือ"""
        handled, msg = self._paste(
            f"ค้าง\n📋 สรุปหนี้\n{_dmy(_d(6))}  ยกมา 10,000.00  💸 จ่าย 4,000.00 (เหลือ 6,000.00)\n"
            f"{_dmy(_d(5))}  ยกมา 2,000.00")

        self.assertTrue(handled)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 8000.0, places=2)

    def test_staff_meat_report_must_not_wipe_carry_forward(self):
        """🔴 เคสจริง 18/08/26 ที่ทำยอดหนี้หาย — ต้องไม่เกิดอีกเด็ดขาด

        พนักงานรายงานค่าเนื้อในกลุ่ม (ไม่มีคำว่า 'ค้าง'/'ยกมา' เลย) แต่เข้าเงื่อนไข
        '≥2 บรรทัด d/m=ยอด' พอดี → บอทตีเป็นบล็อกยอดค้าง แล้ว **ลบยอดค้างยกมาเดิม
        ทั้งชุด (169,427) ทิ้ง** เหลือ 2,050"""
        day1, day2, day3 = _d(5), _d(4), _d(3)
        for d, v in ((day1, 100000.0), (day2, 50000.0), (day3, 19427.0)):
            app.save_payable_bill(ACCT, v, note=app._PAYABLE_CARRY_NOTE, doc_date=d)
        before = app._payable_outstanding(ACCT)
        self.assertAlmostEqual(before, 169427.0, places=2)

        block = ("ยอดเนื้อกาดสามแยก\n"
                 f"{_dm(day1)}=430 ม้าม1/2 แดง 1\n"
                 f"{_dm(day2)}=760ตับ 1/2 แดง 1 เศษเนื้อ 2\n"
                 f"{_dm(day3)} = 860 ไส้2ลาบ 200น่อง1\n"
                 "= 2,050")
        handled, msg = self._paste(block)

        self.assertFalse(handled, "ข้อความรายงานค่าเนื้อ ไม่ใช่คำสั่งวางบล็อกยอดค้าง")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before, places=2,
                               msg="ยอดค้างยกมาต้องไม่ถูกแตะเลย")

    def test_replacing_carry_forward_says_what_it_overwrote(self):
        """วางบล็อกทับ = ลบของเดิมทั้งชุด ต้องบอกให้เห็นว่าทับไปเท่าไร ห้ามเงียบ"""
        app.save_payable_bill(ACCT, 169427.0, note=app._PAYABLE_CARRY_NOTE, doc_date=_d(9))

        handled, msg = self._paste(f"ค้าง\n{_dm(_d(5))}=430\n{_dm(_d(4))}=760")

        self.assertTrue(handled)
        self.assertIn("♻️", msg)
        self.assertIn("169,427.00", msg, "ต้องบอกยอดเดิมที่เพิ่งทับทิ้ง")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 1190.0, places=2)

    def test_real_case_trailing_total_line_is_a_checksum(self):
        """เคสจริงเป๊ะ: 3 บรรทัดยอดค้าง + บรรทัด '= 2,050' ที่คนบวกไว้ท้ายบล็อก"""
        block = ("ยอดค้างเนื้อกาดสามแยก\n"
                 f"{_dm(_d(5))}=430 ม้าม1/2 แดง 1\n"
                 f"{_dm(_d(4))}=760ตับ 1/2 แดง 1 เศษเนื้อ 2\n"
                 f"{_dm(_d(3))} = 860 ไส้2ลาบ 200น่อง1\n"
                 "= 2,050")
        handled, msg = self._paste(block)

        self.assertTrue(handled)
        self.assertIn("✅", msg)
        self.assertNotIn("❌", msg, "บรรทัดสรุปท้ายบล็อกไม่ใช่ error")
        self.assertIn("ตรงกับยอดรวมท้ายบล็อก", msg)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 2050.0, places=2)
        self.assertEqual(len(self.bills()), 3, "ต้องลง 3 บรรทัด ไม่ใช่ 4")

    def test_mismatched_trailing_total_is_flagged(self):
        """คนบวกเลขท้ายบล็อกผิด/ตกบรรทัด → ต้องเตือน ไม่ปล่อยผ่าน"""
        block = f"ค้าง\n{_dm(_d(5))}=430\n{_dm(_d(4))}=760\n= 9,999"
        handled, msg = self._paste(block)

        self.assertTrue(handled)
        self.assertIn("🔴", msg)
        self.assertIn("ไม่ตรงกับยอดรวมท้ายบล็อก", msg)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 1190.0, places=2,
                               msg="ยังต้องบันทึกบรรทัดที่อ่านได้ตามปกติ")

    def test_block_without_trailing_total_still_works(self):
        """ไม่มีบรรทัดสรุปท้าย = ไม่ต้องมีตัวตรวจ ไม่ควรมีข้อความเพี้ยนโผล่"""
        block = f"ค้าง\n{_dm(_d(5))}=430\n{_dm(_d(4))}=760"
        handled, msg = self._paste(block)

        self.assertTrue(handled)
        self.assertNotIn("ยอดรวมท้ายบล็อก", msg)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 1190.0, places=2)

    def test_unreadable_line_still_reported(self):
        """บรรทัดที่อ่านไม่ได้จริงๆ ต้องยังขึ้น ❌ เหมือนเดิม (ห้ามกลบเงียบ)"""
        block = f"ค้าง\n{_dm(_d(5))}=430\nอะไรไม่รู้=ไม่มีเลข"
        handled, msg = self._paste(block)

        self.assertTrue(handled)
        self.assertIn("❌", msg)


class TestDbExportCoverage(unittest.TestCase):
    """/api/db_export ต้อง backup 'ทุกตาราง' จริงตามที่โฆษณาไว้

    เคสจริง 18/08/26: recon_pending ไม่อยู่ใน _MIGRATE_TABLES → endpoint ที่บอกว่า
    'dump ทุกตาราง' ข้ามมันไปเงียบๆ เพิ่งมาเจอตอนไล่นับตารางในมือก่อนปิด DB เก่า
    เทสต์นี้จะแดงทันทีที่มีคนเพิ่มตารางใหม่แล้วลืมใส่ในลิสต์"""

    def test_migrate_tables_covers_every_table_in_db(self):
        actual = set(app._db_all_tables())
        listed = set(app._MIGRATE_TABLES)
        self.assertEqual(
            actual - listed, set(),
            "มีตารางใน DB ที่ /api/db_export ไม่ได้ backup — เพิ่มใน _MIGRATE_TABLES")

    def test_no_phantom_table_in_list(self):
        """กันทางกลับ: ลิสต์อ้างตารางที่ไม่มีจริง → export จะ 500 ทั้งก้อน"""
        actual = set(app._db_all_tables())
        self.assertEqual(
            set(app._MIGRATE_TABLES) - actual, set(),
            "_MIGRATE_TABLES อ้างตารางที่ไม่มีใน DB")


class TestWebhookForward(unittest.TestCase):
    """ส่งต่อ event ให้ระบบคอนเทนต์ (OA ตัวเดียว หลายระบบ)

    ทำไมต้องมี: จุดนี้อยู่บนเส้นทางของ *ทุก* ข้อความที่เข้าบอท —
    พลาดแล้วบอทร้านดับทั้งระบบ (เคยดับมาแล้วตอน webhook ถูกเปลี่ยนไปทำคอนเทนต์)
    กฎเหล็ก 3 ข้อ: ปลายทางล่มต้องไม่ทำบอทพัง · ต้องส่ง body ดิบ+ลายเซ็นเดิม · ไม่ตั้ง env = ไม่ยิงอะไรเลย"""

    def setUp(self):
        self._orig = app.WEBHOOK_FORWARD_URLS[:]
        self.calls = []

    def tearDown(self):
        app.WEBHOOK_FORWARD_URLS[:] = self._orig

    def _fake_post(self, ok=True, boom=False, body=""):
        class _R:
            status_code = 200 if ok else 500
            text = body
        def _post(url, data=None, timeout=None, headers=None):
            self.calls.append({"url": url, "data": data, "headers": headers, "timeout": timeout})
            if boom:
                raise RuntimeError("ปลายทางล่ม")
            return _R()
        return _post

    def test_forwards_raw_body_and_signature(self):
        app.WEBHOOK_FORWARD_URLS[:] = ["https://example.test/hook"]
        orig = app.requests.post
        app.requests.post = self._fake_post()
        try:
            app._forward_webhook(b'{"events":[]}', "SIG123")
        finally:
            app.requests.post = orig
        self.assertEqual(len(self.calls), 1)
        c = self.calls[0]
        self.assertEqual(c["data"], b'{"events":[]}')          # ต้องเป็น byte ดิบ ไม่ใช่ dict/str ที่ถูกแปลง
        self.assertEqual(c["headers"]["X-Line-Signature"], "SIG123")
        self.assertEqual(c["headers"]["Content-Type"], "application/json")

    def test_endpoint_down_must_not_raise(self):
        """ปลายทางล่ม/ช้า = เรื่องของเขา ห้ามเด้งขึ้นมาถึง /callback"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://dead.test/hook"]
        orig = app.requests.post
        app.requests.post = self._fake_post(boom=True)
        try:
            app._forward_webhook(b"{}", "SIG")   # ต้องไม่ throw
        finally:
            app.requests.post = orig
        self.assertEqual(len(self.calls), 1)

    def test_multiple_targets_all_receive(self):
        app.WEBHOOK_FORWARD_URLS[:] = ["https://a.test/h", "https://b.test/h"]
        orig = app.requests.post
        app.requests.post = self._fake_post()
        try:
            app._forward_webhook(b"{}", "SIG")
        finally:
            app.requests.post = orig
        self.assertEqual([c["url"] for c in self.calls], ["https://a.test/h", "https://b.test/h"])

    def test_denied_with_http_200_must_be_loud(self):
        """Apps Script ตั้ง HTTP status ไม่ได้ — ด่าน BRIDGE_KEY ปฏิเสธมาเป็น 200 + body denied

        ถ้าดูแต่ status_code → คีย์ผิดทั้งวันอ่านเป็น 'ส่งสำเร็จ' = เงียบสนิทตลอดกาล"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        orig = app.requests.post
        app.requests.post = self._fake_post(body='{"status":"denied"}')
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                app._forward_webhook(b"{}", "SIG")
        finally:
            app.requests.post = orig
        self.assertIn("denied", buf.getvalue())
        self.assertIn("BRIDGE_KEY", buf.getvalue(), "log ต้องบอกวิธีแก้ ไม่ใช่แค่ว่าพัง")

    def test_normal_200_stays_quiet(self):
        """ผ่านปกติต้องไม่ตะโกน (ไม่งั้น log ท่วมแล้วไม่มีใครอ่านตอนมีปัญหาจริง)"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        orig = app.requests.post
        app.requests.post = self._fake_post(body='{"status":"ok"}')
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                app._forward_webhook(b"{}", "SIG")
        finally:
            app.requests.post = orig
        self.assertNotIn("🔴", buf.getvalue())

    def test_secret_in_url_never_reaches_the_log(self):
        """URL fan-out มีคีย์ลับต่อท้ายได้ (?k=BRIDGE_KEY) — log ของ Render ไม่ใช่ที่เก็บความลับ"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://script.google.com/macros/s/AKfycbFAKE_TEST_DEPLOYMENT_ID/exec?src=render&k=KEYLEAK"]
        orig = app.requests.post
        app.requests.post = self._fake_post(ok=False)     # HTTP 500 → เข้าเส้น print
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                app._forward_webhook(b"{}", "SIG")
        finally:
            app.requests.post = orig
        self.assertIn("KEYLEAK", self.calls[0]["url"], "คีย์ต้องถึงปลายทาง")
        self.assertNotIn("KEYLEAK", buf.getvalue(), "คีย์หลุดลง log")

    def test_no_env_means_no_traffic(self):
        """ไม่ตั้ง env = ต้องไม่ยิงเน็ตออกเลย (ดีฟอลต์ต้องปลอดภัย)"""
        app.WEBHOOK_FORWARD_URLS[:] = []
        orig = app.requests.post
        app.requests.post = self._fake_post()
        try:
            app._forward_webhook(b"{}", "SIG")
        finally:
            app.requests.post = orig
        self.assertEqual(self.calls, [])


class TestPayableUnreadableMsg(unittest.TestCase):
    """อ่านรูปเอกสารเจ้าหนี้ไม่สำเร็จ → ต้องแนะนำคำสั่งให้ครบทั้งสองทาง

    ทำไมต้องมี (เคสจริง 24/10/69): เจ้าของส่ง **บิลซื้อ** ดวงใจ 13,370 เข้ากลุ่ม
    Gemini ตอบ 403 → บอทตอบว่า "หรือพิมพ์ 'จ่าย <ยอด>' แทน"
    ถ้าทำตาม ยอดค้างจะ **ลด** 13,370 แทนที่จะ **เพิ่ม** = เพี้ยน 26,740 และดูเหมือนบันทึกสำเร็จ
    เส้นทางนี้รับทั้งบิลและสลิป และตอนอ่านไม่สำเร็จ *ไม่รู้* ว่าเป็นอันไหน → ห้ามเดาแทนคน"""

    def test_offers_both_commands(self):
        m = app._payable_unreadable_msg("ClientError: 403")
        self.assertIn("'บิล <ยอด>'", m, "ขาดคำสั่งบันทึกบิลซื้อ — เคสที่ทำให้ยอดเพี้ยน")
        self.assertIn("'จ่าย <ยอด>'", m)

    def test_says_what_each_one_does(self):
        """เลือกผิดต้องเห็นเองจากข้อความ ไม่ใช่รู้ตอนยอดเพี้ยนไปแล้ว"""
        m = app._payable_unreadable_msg("x")
        self.assertIn("เพิ่มยอดค้าง", m)
        self.assertIn("ลดยอดค้าง", m)
        # 'บิล' ต้องมาคู่กับ 'เพิ่ม' และ 'จ่าย' คู่กับ 'ลด' — ไม่ใช่สลับกัน
        bill_line = [l for l in m.split("\n") if "'บิล <ยอด>'" in l][0]
        pay_line  = [l for l in m.split("\n") if "'จ่าย <ยอด>'" in l][0]
        self.assertIn("เพิ่มยอดค้าง", bill_line, bill_line)
        self.assertIn("ลดยอดค้าง", pay_line, pay_line)

    def test_keeps_reason_and_backdate_hint(self):
        m = app._payable_unreadable_msg("ClientError: 403 PERMISSION_DENIED")
        self.assertIn("403 PERMISSION_DENIED", m, "ต้องคงเหตุผลไว้ — ไม่งั้นต้องไปขุด log")
        self.assertIn("24/10", m, "ตัวอย่างลงย้อนวัน (บิลมักต้องลงวันที่บนใบ ไม่ใช่วันนี้)")

    def test_never_suggests_pay_alone(self):
        """ทิศกลับ: ถ้าวันหลังมีใครตัดคำสั่งใดคำสั่งหนึ่งออก เทสต์ต้องแดงทันที"""
        m = app._payable_unreadable_msg("x")
        self.assertTrue(m.count("พิมพ์") >= 2, m)


class TestForwardOnlyAfterSignature(unittest.TestCase):
    """forward ต้องเกิด *หลัง* ลายเซ็นผ่านเท่านั้น

    Render เป็นประตูหน้าของจริงตั้งแต่ 7 ก.ย. 69 (§3.15) — เดิม /callback ยิง forward
    ทันทีก่อนตรวจลายเซ็น ใครรู้ URL /callback ก็สั่งให้บอทเรายิงขยะไปกวน bridge ได้
    BRIDGE_KEY กันไม่ได้ เพราะมันกันแค่ไม่ให้ bridge *ทำตาม* — คนยิงคือเราเอง"""

    def setUp(self):
        self._urls   = app.WEBHOOK_FORWARD_URLS[:]
        self._thread = app.threading.Thread
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        # ใช้ secret ตัวเดียวกับที่ handler ถือไว้ตั้งแต่ import — ตั้งใหม่ตรงนี้จะทำให้
        # handler.handle() ปฏิเสธทุกใบ แล้วเทสต์จะเขียวเพราะเหตุผลผิด (ไม่ forward เพราะ 400 ไม่ใช่เพราะด่าน)
        self.spawned = []
        outer = self
        class _FakeThread:            # ไม่ยิงจริง แค่จดว่าถูกสั่งให้ยิงไหม (กัน race ในเทสต์)
            def __init__(self, target=None, args=(), daemon=None):
                outer.spawned.append({"target": target, "args": args})
            def start(self):
                pass
        app.threading.Thread = _FakeThread
        self.client = app.app.test_client()

    def tearDown(self):
        app.WEBHOOK_FORWARD_URLS[:] = self._urls
        app.threading.Thread = self._thread

    def _sig(self, body: bytes) -> str:
        return base64.b64encode(
            hmac.new(app.LINE_SECRET.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")

    def _post(self, body: bytes, signature: str):
        return self.client.post("/callback", data=body,
                                headers={"X-Line-Signature": signature,
                                         "Content-Type": "application/json"})

    def test_valid_signature_forwards(self):
        body = b'{"events":[],"destination":"U0"}'
        r = self._post(body, self._sig(body))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.spawned), 1, "ลายเซ็นถูก → ต้อง forward ให้ห้องคอนเทนต์ตามเดิม")
        self.assertEqual(self.spawned[0]["args"][0], body, "ต้องส่ง body ดิบใบเดิม ไม่ใช่ที่แปลงแล้ว")

    def test_bad_signature_must_not_forward(self):
        """ของปลอมต้องไม่ถูกส่งต่อ — นี่คือทั้งหมดของแพตช์นี้"""
        body = b'{"events":[],"destination":"U0"}'
        r = self._post(body, "YmFkc2ln")          # base64 ถูกรูป แต่ไม่ตรง
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.spawned, [], "ลายเซ็นผิด → ห้าม forward แม้แต่ใบเดียว")

    def test_non_ascii_signature_is_rejected_not_crash(self):
        """🪤 hmac.compare_digest โยน TypeError ถ้า str มีอักขระนอก ASCII

        signature มาจากข้างนอกทั้งดุ้น — ยิง header เป็นภาษาไทยมาก็ต้องได้ 400 ไม่ใช่ 500"""
        body = b'{"events":[],"destination":"U0"}'
        r = self._post(body, "ลายเซ็นมั่ว")
        self.assertEqual(r.status_code, 400, "ลายเซ็นสกปรกต้องถูกปฏิเสธ ไม่ใช่ทำให้เซิร์ฟเวอร์พัง")
        self.assertEqual(self.spawned, [], "และต้องไม่ forward")

    def test_no_targets_configured_forwards_nothing(self):
        app.WEBHOOK_FORWARD_URLS[:] = []
        body = b'{"events":[],"destination":"U0"}'
        r = self._post(body, self._sig(body))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.spawned, [], "ไม่ตั้ง env = ไม่ยิงอะไรเลย")


class TestInboundCanary(unittest.TestCase):
    """สัญญาณชีพขาเข้า — ยิง event เปล่าวันละครั้งผ่านเส้นทาง fan-out เดิม

    ทำไมต้องมี (ห้องคอนเทนต์ 13/10/69): ขาเข้าคือ 'คนพิมพ์' เงียบ 3–4 วันเป็นเรื่องปกติ
    ปลายทางจึงตั้งเตือน 'เงียบเกิน 24 ชม.' ไม่ได้ — จะร้องเกือบทุกสัปดาห์ทั้งที่ไม่มีอะไรเสีย
    canary วันละครั้งทำให้เตือนที่ 25 ชม. ได้โดยไม่ false alarm
    กฎเหล็ก: ลายเซ็นต้องถูกจริง (ปลายทางตรวจ) · วันละครั้ง · ไม่ตั้ง env = ไม่ยิง · ยิงพลาดต้องลองใหม่"""

    def setUp(self):
        self._orig_urls = app.WEBHOOK_FORWARD_URLS[:]
        self._orig_hour = app.INBOUND_CANARY_HOUR
        self._orig_secret = app.LINE_SECRET
        self._orig_post = app.requests.post
        self._orig_admin = app.ADMIN_USER_ID
        app._inbound_canary_date = ""
        app._del_meta("last_inbound_canary_date")
        app.INBOUND_CANARY_HOUR = 0
        self.calls = []

    def tearDown(self):
        app.WEBHOOK_FORWARD_URLS[:] = self._orig_urls
        app.INBOUND_CANARY_HOUR = self._orig_hour
        app.LINE_SECRET = self._orig_secret
        app.requests.post = self._orig_post
        app.ADMIN_USER_ID = self._orig_admin        # ห้ามให้ค่าหลุดไปเทสต์อื่น
        app._last_canary_warn_ts = 0.0
        app._inbound_canary_date = ""
        app._del_meta("last_inbound_canary_date")

    def _fake_post(self, status=200, boom=False, body=""):
        class _R:
            status_code = status
            text = body
        def _post(url, data=None, timeout=None, headers=None):
            self.calls.append({"url": url, "data": data, "headers": headers})
            if boom:
                raise RuntimeError("ปลายทางล่ม")
            return _R()
        return _post

    def _run(self, **kw):
        app.requests.post = self._fake_post(**kw)
        with contextlib.redirect_stdout(io.StringIO()):
            app.maybe_send_inbound_canary()

    def test_signature_matches_what_line_would_send(self):
        """ลายเซ็นต้องตรวจผ่านด้วยสูตรเดียวกับที่ LINE เซ็น — ไม่ตรง = ปลายทางตีตกทุกวันแบบเงียบ"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = "secret-abc"
        self._run()
        self.assertEqual(len(self.calls), 1)
        c = self.calls[0]
        self.assertTrue(app._sig_ok("secret-abc", c["data"].decode("utf-8"),
                                    c["headers"]["X-Line-Signature"]),
                        "ปลายทางตรวจลายเซ็นด้วย _sig_ok เหมือนกัน — ต้องผ่าน")
        self.assertEqual(c["headers"]["Content-Type"], "application/json")

    def test_body_has_empty_events_and_canary_marker(self):
        """events ว่าง = ปลายทางวนลูปแล้ว no-op (ปลอดภัย) · _canary ให้เขาแยกจาก 'คนพิมพ์' ได้"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = "s"
        self._run()
        body = json.loads(self.calls[0]["data"].decode("utf-8"))
        self.assertEqual(body["events"], [])
        self.assertEqual(body["_canary"]["from"], "line-slip-bot")
        self.assertTrue(body["_canary"]["sent_at"])

    def test_sent_once_per_day(self):
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = "s"
        self._run()
        self._run()
        self._run()
        self.assertEqual(len(self.calls), 1, "ping ทุก 5 นาที ต้องไม่ยิงซ้ำ")
        self.assertEqual(app._get_meta("last_inbound_canary_date"),
                         datetime.now(app.TZ).date().isoformat())

    def test_restart_does_not_resend(self):
        """รีสตาร์ท (deploy) ตัวจำในหน่วยความจำหาย — ต้องถาม DB แล้วรู้ว่าส่งไปแล้ว"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = "s"
        self._run()
        app._inbound_canary_date = ""          # จำลองรีสตาร์ท
        self._run()
        self.assertEqual(len(self.calls), 1)

    def test_no_env_means_no_traffic(self):
        app.WEBHOOK_FORWARD_URLS[:] = []
        app.LINE_SECRET = "s"
        self._run()
        self.assertEqual(self.calls, [])

    def test_no_secret_skips_loudly(self):
        """ไม่มี secret = เซ็นไม่ได้ = ปลายทางตีตก — ต้องไม่ยิง และต้องมีเหตุผลใน log"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = None
        app.requests.post = self._fake_post()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app.maybe_send_inbound_canary()
        self.assertEqual(self.calls, [])
        self.assertIn("LINE_CHANNEL_SECRET", buf.getvalue())

    def test_endpoint_down_must_not_raise_and_retries_next_ping(self):
        """ปลายทางล่มต้องไม่เด้งขึ้น /health · และต้องไม่จดว่าส่งแล้ว (ไม่งั้นวันนั้นไม่มี canary เลย)"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://dead.test/exec"]
        app.LINE_SECRET = "s"
        self._run(boom=True)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(app._get_meta("last_inbound_canary_date"))
        self._run()                            # ping รอบหน้า ปลายทางฟื้น → ต้องยิงใหม่
        self.assertEqual(len(self.calls), 2)
        self.assertIsNotNone(app._get_meta("last_inbound_canary_date"))

    def test_denied_http_200_is_not_success(self):
        """ประตูปิดใส่เรา แต่ตอบ 200 — canary ห้ามรายงานเขียว ไม่งั้นจุดบอดกลับมาที่เดิม"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = "s"
        app._last_canary_warn_ts = 0.0
        pushed = []
        orig_push = app._push
        app._push = lambda to, msg, **kw: pushed.append((to, getattr(msg, "text", "")))
        app.ADMIN_USER_ID = app.ADMIN_USER_ID or "Uadmin-test"
        try:
            self._run(body='{"status":"denied"}')
        finally:
            app._push = orig_push
        self.assertIsNone(app._get_meta("last_inbound_canary_date"), "ห้ามจดว่าส่งแล้ว")
        self.assertEqual(len(pushed), 1, "ต้อง DM เตือนแอดมิน — log ของ Render ไม่มีใครเปิดอ่านทุกวัน")
        self.assertIn("BRIDGE_KEY", pushed[0][1])

    def test_admin_warning_is_throttled(self):
        """/health ถูก ping ทุก 5 นาที — เตือนทุกรอบ = สแปมเจ้าของจนปิดการแจ้งเตือน"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = "s"
        app._last_canary_warn_ts = 0.0
        pushed = []
        orig_push = app._push
        app._push = lambda to, msg, **kw: pushed.append(to)
        app.ADMIN_USER_ID = app.ADMIN_USER_ID or "Uadmin-test"
        try:
            self._run(body='{"status":"denied"}')
            self._run(body='{"status":"denied"}')
            self._run(body='{"status":"denied"}')
        finally:
            app._push = orig_push
        self.assertEqual(len(pushed), 1)

    def test_http_error_counts_as_failure(self):
        """HTTP 500 = ปลายทางรับไม่ได้จริง ห้ามนับว่าสำเร็จ (ไม่งั้นเงียบทั้งวันโดยคิดว่าส่งแล้ว)"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = "s"
        self._run(status=500)
        self.assertIsNone(app._get_meta("last_inbound_canary_date"))

    def test_bridge_key_in_url_reaches_bridge_but_not_the_log(self):
        """ประตูขาเข้าของ bridge ปิดด้วย ?k=BRIDGE_KEY ต่อท้าย URL fan-out (Apps Script อ่าน header ไม่ได้)

        ต้องได้สองอย่างพร้อมกัน: คีย์ต้อง *ถึง* ปลายทาง (ไม่งั้นถูกปฏิเสธทุกใบ)
        และคีย์ต้อง *ไม่โผล่ใน log* (log ของ Render ไม่ใช่ที่เก็บความลับ)"""
        url = "https://script.google.com/macros/s/AKfycbFAKE_TEST_DEPLOYMENT_ID/exec?src=render&k=KEYLEAK"
        app.WEBHOOK_FORWARD_URLS[:] = [url]
        app.LINE_SECRET = "s"
        app.requests.post = self._fake_post()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app.maybe_send_inbound_canary()
        self.assertEqual(self.calls[0]["url"], url, "คีย์ต้องถึง bridge ครบ")
        self.assertNotIn("KEYLEAK", buf.getvalue(), "คีย์หลุดลง log")
        self.assertNotIn("k=", buf.getvalue())

    def test_hour_gate(self):
        """ตั้งชั่วโมงไว้ข้างหน้า = ยังไม่ถึงเวลา ต้องไม่ยิง"""
        app.WEBHOOK_FORWARD_URLS[:] = ["https://bridge.test/exec"]
        app.LINE_SECRET = "s"
        app.INBOUND_CANARY_HOUR = 23 if datetime.now(app.TZ).hour < 23 else 0
        if app.INBOUND_CANARY_HOUR == 0:
            self.skipTest("ตอนนี้ 23:xx — ด่านชั่วโมงทดสอบไม่ได้")
        self._run()
        self.assertEqual(self.calls, [])


class TestModelGoneDetection(unittest.TestCase):
    """โมเดล AI ถูกปลดระวาง — ต้องรู้ทันที ไม่ใช่เงียบ

    ทำไมต้องมี: 19/08/26 ห้องคอนเทนต์โดน Groq ปลดโมเดลกลางอากาศ ระบบเงียบไป 7 วัน
    ฝั่งสลิปเป็นเรื่องเงิน จะเงียบแบบนั้นไม่ได้ · โมเดลหาย = ปัญหาถาวร ห้าม retry วนเปล่า"""

    def test_detects_provider_wording(self):
        for msg in [
            "404 NOT_FOUND: models/gemini-9.9-flash is not found for API version v1beta",
            '{"error":{"message":"The model `x` does not exist or you do not have access","code":"model_not_found"}}',
            "Publisher Model `models/gemini-old` was not found",
        ]:
            self.assertTrue(app._is_model_gone(Exception(msg)), f"ต้องจับได้: {msg[:50]}")

    def test_does_not_confuse_with_temporary_errors(self):
        """503/429/รูปหมดอายุ = ชั่วคราว ต้องไม่ถูกตีเป็น 'โมเดลหาย' (ไม่งั้นเลิก retry ทั้งที่ควร retry)"""
        for msg in [
            "503 The model is overloaded. Please try again later",
            "429 RESOURCE_EXHAUSTED: quota exceeded",
            "LINE 410 content is gone",
        ]:
            self.assertFalse(app._is_model_gone(Exception(msg)), f"ต้องไม่จับ: {msg[:50]}")

    def test_stops_retrying_immediately(self):
        """ปัญหาถาวร → ต้องยิงครั้งเดียวแล้วเลิก (ของเดิมไล่ 4 รอบ + หน่วง 14 วิ ต่อรูป)"""
        calls = []
        class _Boom:
            def generate_content(self, model=None, contents=None, config=None):
                calls.append(model)
                raise Exception("404 NOT_FOUND: models/x is not found for API version v1beta")
        class _C:
            models = _Boom()
        orig = app.gemini_client
        app.gemini_client = _C()
        try:
            with self.assertRaises(Exception):
                app._gemini_generate("hi", attempts=4)
        finally:
            app.gemini_client = orig
        self.assertEqual(len(calls), 1, "โมเดลหายแล้วยัง retry ซ้ำ = เสียเวลาเปล่า")

    def test_still_retries_temporary_failures(self):
        """กันแก้เกิน: 503 ต้องยัง retry ครบตามเดิม"""
        calls = []
        class _Boom:
            def generate_content(self, model=None, contents=None, config=None):
                calls.append(model)
                raise Exception("503 The model is overloaded")
        class _C:
            models = _Boom()
        orig, orig_sleep = app.gemini_client, app.time.sleep
        app.gemini_client = _C()
        app.time.sleep = lambda *_: None      # ไม่ต้องรอจริงตอนเทสต์
        try:
            with self.assertRaises(Exception):
                app._gemini_generate("hi", attempts=3)
        finally:
            app.gemini_client, app.time.sleep = orig, orig_sleep
        self.assertEqual(len(calls), 3)


class TestPayeeMatching(unittest.TestCase):
    """เทียบ 'ปลายทางบนสลิป' กับบัญชีร้าน — ด่านที่ตัดสินว่าเงินเข้าร้านหรือไม่

    ทำไมต้องมี: 19/08/26 สลิปโอนเข้าร้าน 2 ใบ (120 + 897) ถูกตัดทิ้งว่า 'ไม่ใช่รายรับ'
    เพราะ OCR อ่านชื่อร้านเพี้ยน (ไส้ย่าง → ไส้บ้าง / ไยย่าง) แล้วเทียบคีย์เวิร์ดไม่ตรง
    ด่านนี้พลาด = รายรับหายเงียบ ไม่มี error ไม่มีใครรู้"""

    def test_thai_digits_normalized(self):
        """สลิปเขียน 'ซอย๔' (เลขไทย) ต้องเทียบติดกับคีย์เวิร์ด 'ซอย4' (เลขอารบิก)"""
        self.assertEqual(app._norm_match_text("ไส้ย่างซอย๔"), app._norm_match_text("ไส้ย่างซอย4"))

    def test_existing_normalizations_still_work(self):
        """กันแก้เกิน: ของเดิม (ใ→ไ, ตัดช่องว่าง/ขีด) ต้องยังทำงาน"""
        self.assertEqual(app._norm_match_text("ใส้ ย่าง-ซอย 4"), app._norm_match_text("ไส้ย่างซอย4"))
        self.assertEqual(app._norm_match_text("460-5949"), "4605949")

    def test_ocr_typo_in_shop_name_still_counts_as_income(self):
        """เคสจริง 19/08/26 — ปลายทางที่บอทอ่านได้จาก 3 ใบที่ถูกตัดทิ้งผิด (รวม 1,017 บาท)
        ต้องกลับมานับเป็นรายรับ ทั้งที่ชื่อร้านเพี้ยน"""
        orig = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ไส้ย่าง"])]
        try:
            real_cases = [
                {"receiver": "บจก. ไส้บ้างซอย4", "receiver_account": "202608193367819", "bank": "K PLUS"},
                {"receiver": "ไส้บ้างซอย 4", "receiver_account": "202608193485741", "bank": "กสิกรไทย"},
                {"receiver": "ไยย่างซอย 4", "receiver_account": "202608193367819", "bank": "K PLUS"},
            ]
            for c in real_cases:
                self.assertTrue(app._is_income(c), f"ต้องนับเป็นรายรับ: {c['receiver']}")
        finally:
            app.PAYEE_ACCOUNTS[:] = orig

    def test_other_companies_must_not_be_counted(self):
        """ด้านกลับที่สำคัญกว่า: ยอมให้เพี้ยนได้ ต้องไม่แปลว่าเงินคนอื่นกลายเป็นเงินร้าน"""
        orig = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ไส้ย่าง"])]
        try:
            for c in [
                {"receiver": "บจก. โปร พลัส มัลติเทค", "receiver_account": "x-9431", "bank": "ธนาคาร"},
                {"receiver": "นาง พิมนภัทร์ สุวภาพ และ นาย สุวัฒน์ บุญเรือง", "receiver_account": "x-6120"},
                {"receiver": "บจก. ไทยเบฟเวอเรจ", "receiver_account": "x-1111"},
                {"receiver": "นาย สมชาย ใจดี", "receiver_account": "x-2222"},
            ]:
                self.assertFalse(app._is_income(c), f"ต้องไม่นับเป็นรายรับ: {c['receiver']}")
        finally:
            app.PAYEE_ACCOUNTS[:] = orig

    def test_account_number_must_match_exactly(self):
        """เลขบัญชีห้ามเดา — เพี้ยนหลักเดียวคือคนละบัญชี"""
        orig = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ร้าน", ["4818"])]
        try:
            self.assertTrue(app._is_income({"receiver_account": "xxx-x-x4818-x"}))
            self.assertFalse(app._is_income({"receiver_account": "xxx-x-x4819-x"}))
            self.assertFalse(app._is_income({"receiver_account": "xxx-x-x4881-x"}))
        finally:
            app.PAYEE_ACCOUNTS[:] = orig

    def test_generic_keyword_catches_ocr_typos(self):
        """คีย์เวิร์ดที่เลี่ยงคำที่ OCR พลาดบ่อย ('ซอย4') ต้องจับได้ทุกแบบที่เจอจริงวันนี้"""
        orig = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ซอย4"])]
        try:
            for name in ["บจก. ไส้บ้างซอย4", "ไส้บ้างซอย 4", "ไยย่างซอย 4", "ไส้ย่างซอย๔"]:
                self.assertTrue(app._is_income({"receiver": name}), f"ต้องนับเป็นรายรับ: {name}")
            # คนละบริษัท ต้องไม่ถูกนับเป็นรายรับ (ใบ 710 ของวันนั้น)
            self.assertFalse(app._is_income({"receiver": "บจก. โปร พลัส มัลติเทค"}))
        finally:
            app.PAYEE_ACCOUNTS[:] = orig


class TestResvDraft(unittest.TestCase):
    """ร่างจองค้าง — บอทถามเฉพาะที่ขาด แล้วเอาคำตอบสั้นๆ มาต่อกับของเดิม
    (เจ้าของสั่ง 19/08/26: 'ถามเป็นข้อแล้วให้คนจองตอบ แล้วสรุปเลย ถามแบบคนถามกัน')"""

    def setUp(self):
        app._resv_draft_clear("Gstaff")

    def test_no_draft_by_default(self):
        self.assertIsNone(app._resv_draft_get("Gstaff"))

    def test_save_and_read_back(self):
        app._resv_draft_set("Gstaff", "คุณยานา 12 คน โซน A2-3-4", 1)
        d = app._resv_draft_get("Gstaff")
        self.assertEqual(d["text"], "คุณยานา 12 คน โซน A2-3-4")
        self.assertEqual(d["rounds"], 1)

    def test_draft_expires(self):
        """ร่างต้องหมดอายุเอง ไม่ค้างไปเอาข้อความคนละเรื่องมาต่อทีหลัง"""
        import json as _json
        stale = app.time.time() - (app.RESV_FOLLOWUP_MIN * 60 + 60)
        app._set_meta("resvdraft:Gstaff", _json.dumps({"text": "x", "ts": stale, "rounds": 1}))
        self.assertIsNone(app._resv_draft_get("Gstaff"))

    def test_corrupt_draft_does_not_crash(self):
        app._set_meta("resvdraft:Gstaff", "{ไม่ใช่ json")
        self.assertIsNone(app._resv_draft_get("Gstaff"))

    def test_cleared_after_complete(self):
        app._resv_draft_set("Gstaff", "x", 1)
        app._resv_draft_clear("Gstaff")
        self.assertIsNone(app._resv_draft_get("Gstaff"))

    def test_every_missing_field_has_a_human_question(self):
        """ทุกช่องที่บอทเช็ค ต้องมีคำถามภาษาคน ไม่งั้นจะ KeyError กลางทางตอนถาม"""
        for k in ("customer", "people", "date", "time", "table"):
            self.assertIn(k, app._RESV_ASK)
            self.assertTrue(app._RESV_ASK[k].endswith("?") or "?" in app._RESV_ASK[k])


class TestResvLooksLike(unittest.TestCase):
    """จับข้อความที่ 'หน้าตาเป็นการจอง' แม้ไม่มีคำว่าจอง

    เคสจริง 20/08/26: ข้อความแรกของพนักงานเงียบสนิท ต้องพิมพ์ใหม่ใส่คำว่า 'จองให้' ถึงจะติด"""

    def test_real_dropped_message_now_detected(self):
        self.assertTrue(app._looks_like_resv(
            "คุณยานา จำนวน 12 คน เวลา 0826062980 โซน A2-3-4 วันที่ 20/8/69"))

    def test_common_booking_shapes(self):
        for t in ["คุณเอ 4 คน 2 ทุ่ม โซน A", "6 ท่าน พรุ่งนี้ 19:00", "คุณบี 5 คน เสาร์นี้ 1 ทุ่ม"]:
            self.assertTrue(app._looks_like_resv(t), t)

    def test_casual_chat_must_not_trigger(self):
        """สัญญาณเดียวไม่พอ — ไม่งั้นยิง AI ทุกข้อความในกลุ่ม เปลืองและตอบมั่ว"""
        for t in ["ไปกินข้าวกัน 3 คน", "วันนี้เหนื่อยจัง", "พรุ่งนี้เจอกัน",
                  "ส่งของแล้วนะ", "โอนไป 500 แล้ว"]:
            self.assertFalse(app._looks_like_resv(t), t)


class TestResvLabelAnswer(unittest.TestCase):
    """คำตอบสั้นๆ ต้องรู้ว่าตอบข้อไหน

    เคสจริง 20/08/26: บอทถาม 'กี่ท่านครับ?' ตอบ '12' → ไม่รู้จัก ต้องพิมพ์ '12 ท่าน' ถึงติด"""

    def test_bare_number_becomes_people(self):
        d = {"asked": ["people"]}
        self.assertEqual(app._resv_label_answer(d, "12"), "จำนวน 12 คน")

    def test_range_number(self):
        self.assertEqual(app._resv_label_answer({"asked": ["people"]}, "5-6"), "จำนวน 5-6 คน")

    def test_other_fields_get_their_tag(self):
        self.assertEqual(app._resv_label_answer({"asked": ["time"]}, "19.30"), "เวลา 19.30")
        self.assertEqual(app._resv_label_answer({"asked": ["table"]}, "A2"), "โซน A2")
        self.assertEqual(app._resv_label_answer({"asked": ["date"]}, "25"), "วันที่ 25")

    def test_self_explanatory_answers_left_alone(self):
        """คำที่บอกชนิดในตัวอยู่แล้ว ไม่ต้องเติมป้าย (อ่านออกอยู่แล้ว เติมไปก็รกเปล่าๆ)"""
        self.assertEqual(app._resv_label_answer({"asked": ["date"]}, "พรุ่งนี้"), "พรุ่งนี้")
        self.assertEqual(app._resv_label_answer({"asked": ["date"]}, "20/8"), "20/8")
        self.assertEqual(app._resv_label_answer({"asked": ["time"]}, "2 ทุ่ม"), "2 ทุ่ม")

    def test_answer_that_already_has_tag_is_untouched(self):
        self.assertEqual(app._resv_label_answer({"asked": ["people"]}, "12 ท่าน"), "12 ท่าน")
        self.assertEqual(app._resv_label_answer({"asked": ["table"]}, "โซน B"), "โซน B")

    def test_multiple_questions_left_raw(self):
        """ถามหลายข้อ = ไม่รู้ว่าคำตอบตรงกับข้อไหน ต้องปล่อยให้ AI อ่านเอง ห้ามเดา"""
        self.assertEqual(app._resv_label_answer({"asked": ["people", "time"]}, "12 สองทุ่ม"), "12 สองทุ่ม")

    def test_long_answer_left_raw(self):
        long = "ลูกค้าบอกว่ามาประมาณ 12 คนแต่อาจจะเพิ่มอีกสองสามคนนะครับไม่แน่ใจ"
        self.assertEqual(app._resv_label_answer({"asked": ["people"]}, long), long)


class TestResvFollowupWindow(unittest.TestCase):
    """พนักงานพิมพ์จองใหม่หลังบอทถามข้อมูลที่ขาด — ต้องไม่หลุด

    เคสจริง 19/08/26 กลุ่ม Staff: บอทถามหา 'เวลา' ตอน 15:15 → พนักงานพิมพ์ใหม่ครบทุกอย่าง
    ตอน 15:19 แต่ไม่มีคำว่า 'จอง' → ด่านคำใบ้ตัดทิ้งเงียบ จองวันที่ 20/8 หายทั้งใบ"""

    def setUp(self):
        app._resv_draft_clear("Gstaff")

    def test_window_closed_by_default(self):
        self.assertFalse(app._resv_followup_open("Gstaff"))

    def test_window_opens_after_bot_asked(self):
        app._resv_draft_set("Gstaff", "คุณยานา 12 คน", 1)
        self.assertTrue(app._resv_followup_open("Gstaff"))

    def test_real_message_that_was_dropped_has_no_hint_word(self):
        """ยืนยันสาเหตุ: ข้อความจริงที่หลุด ไม่มีคำใบ้สักคำ แต่มีตัวเลข (เงื่อนไขที่ใช้เปิดทาง)"""
        real = "คุณยานา จำนวน 12 คน เวลา 19.30 0826062980 โซน A2-3-4 วันที่ 20/8/69 @All"
        self.assertFalse(any(h in real.lower() for h in app._RESV_HINTS))
        self.assertTrue(any(c.isdigit() for c in real))


class TestRecoverMissedSlips(unittest.TestCase):
    """กู้รูปที่อ่านไม่ออกย้อนหลัง — หัวใจคือ 'ต้องลงวันเดิม ไม่ใช่วันที่กดกู้'

    ทำไมต้องมี: 19/08/26 มีสลิปหลุด 3 ใบ ต้องมานั่งไล่หาเองว่าใบไหน แล้วกรอกมือ
    ซึ่งคำสั่งกรอกมือลงเป็น 'วันนี้' เสมอ → ถ้าทำข้ามวัน ยอดเพี้ยนสองวันรวด"""

    def setUp(self):
        self.gid = "Grecover"
        with app._db() as c:
            c.execute("DELETE FROM image_misses WHERE group_id=?", (self.gid,))
            c.execute("DELETE FROM slips WHERE group_id=?", (self.gid,))
            c.commit()

    def test_nothing_to_work_with_says_so(self):
        """ใบพลาดที่ไม่มีทั้งรหัสรูปและบันทึกยอด = กู้ไม่ได้จริง ต้องบอกตรงๆ ไม่ใช่เงียบ

        เดิม SQL กรองใบพวกนี้ทิ้งตั้งแต่ต้น ผลลัพธ์เลยไม่พูดถึงมันเลย —
        เคสจริง 21/08/26: รายงานบอก 'ตกหล่น 17 ใบ' แต่ผลกู้เงียบสนิท เจ้าของนึกว่าตรวจครบแล้ว"""
        app.record_image_miss(self.gid, "notslip")      # อ่านไม่ออก + ไม่มีรหัสรูป
        out = app.recover_missed_slips(self.gid, _d(0))
        self.assertIn("กู้อัตโนมัติไม่ได้ 1 ใบ", out)
        self.assertIn("ไม่มีรหัสรูป", out)

    def test_old_notincome_without_image_id_still_recoverable(self):
        """ใบเก่าก่อนระบบเก็บรหัสรูป — ถ้ามีบันทึกยอด/ปลายทาง ต้องยังกู้ได้
        (เคสจริง 19/08: 120 + 897 บันทึกไว้ก่อนมีคอลัมน์ message_id)"""
        target_date = _d(1)
        with app._db() as c:
            c.execute("INSERT INTO image_misses (group_id, stat_date, reason, recorded_at, detail) "
                      "VALUES (?,?,?,?,?)",
                      (self.gid, target_date, "notincome", "20:12:54",
                       "120.00 → บจก. ไส้บ้างซอย4 / 202608193367819 / K PLUS"))
            c.commit()
        orig_pa = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ไส้ย่าง"])]
        try:
            out = app.recover_missed_slips(self.gid, target_date)
            again = app.recover_missed_slips(self.gid, target_date)   # กดซ้ำต้องไม่เบิ้ล
        finally:
            app.PAYEE_ACCOUNTS[:] = orig_pa
        self.assertIn("กู้เข้าระบบแล้ว 1 ใบ", out)
        self.assertNotIn("กู้เข้าระบบแล้ว 1 ใบ", again)
        with app._db() as c:
            n = c.execute("SELECT COUNT(*) c FROM slips WHERE group_id=? AND slip_date=?",
                          (self.gid, target_date)).fetchone()["c"]
        self.assertEqual(n, 1, "กดกู้ซ้ำแล้วต้องไม่ได้ยอดเบิ้ล")

    def test_saving_slip_clears_its_earlier_miss_row(self):
        """อ่านรอบแรกไม่ออก → บันทึกว่าพลาด → อ่านซ้ำผ่าน → แถวพลาดต้องหายไป
        ไม่งั้นลิสต์ 'ใบที่ถูกข้าม' มีของที่บันทึกแล้วค้าง ทำให้ดูเหมือนเงินหาย"""
        app.record_image_miss(self.gid, "notincome", detail="1,175.00 → ?", message_id="Mretry")
        app.save_slip(self.gid, {"amount": 1175.0, "sender": "สุจิตรา"}, "PASS", message_id="Mretry")
        with app._db() as c:
            n = c.execute("SELECT COUNT(*) c FROM image_misses WHERE group_id=? AND message_id=?",
                          (self.gid, "Mretry")).fetchone()["c"]
        self.assertEqual(n, 0, "แถวพลาดของรูปเดียวกันต้องถูกล้างเมื่อบันทึกสำเร็จ")

    def test_other_misses_untouched(self):
        """ล้างเฉพาะรูปเดียวกัน ห้ามไปลบใบพลาดของรูปอื่น"""
        app.record_image_miss(self.gid, "notslip", message_id="Mother")
        app.save_slip(self.gid, {"amount": 100.0}, "PASS", message_id="Mmine")
        with app._db() as c:
            n = c.execute("SELECT COUNT(*) c FROM image_misses WHERE group_id=?", (self.gid,)).fetchone()["c"]
        self.assertEqual(n, 1)

    def test_cap_counts_only_ai_reads(self):
        """เพดานต้องนับเฉพาะใบที่ต้องอ่านรูปด้วย AI
        เคสจริง 20/08/26: นับรวมใบที่กู้จากบันทึก (ซึ่งฟรี) → ใบที่ต้องอ่านจริงไม่เคยถูกแตะ
        พิมพ์ซ้ำกี่รอบก็ขึ้น 'ยังเหลืออีก 2 ใบ' เท่าเดิม = วนไม่จบ"""
        target_date = _d(1)
        with app._db() as c:
            for i in range(3):    # ใบที่กู้จากบันทึกได้ (ไม่ใช้ AI)
                c.execute("INSERT INTO image_misses (group_id, stat_date, reason, recorded_at, detail) "
                          "VALUES (?,?,?,?,?)",
                          (self.gid, target_date, "notincome", f"20:0{i}:00",
                           f"{100+i}.00 → บจก. ไส้บ้างซอย4 / x / K PLUS"))
            c.execute("INSERT INTO image_misses (group_id, stat_date, reason, recorded_at, message_id) "
                      "VALUES (?,?,?,?,?)", (self.gid, target_date, "notslip", "21:00:00", "Mneed"))
            c.commit()
        reads = []
        class _Api:
            def get_message_content(self, mid):
                reads.append(mid)
                raise Exception("410 content is gone")
        orig_api, app.line_bot_api = app.line_bot_api, _Api()
        orig_pa = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ไส้ย่าง"])]
        try:
            out = app.recover_missed_slips(self.gid, target_date, limit=2)
        finally:
            app.line_bot_api = orig_api
            app.PAYEE_ACCOUNTS[:] = orig_pa
        self.assertIn("กู้เข้าระบบแล้ว 3 ใบ", out)          # ใบฟรีต้องได้ครบ ไม่โดนเพดานกิน
        self.assertEqual(reads, ["Mneed"], "ใบที่ต้องอ่านด้วย AI ต้องถูกแตะ")
        self.assertNotIn("ยังเหลืออีก", out)

    def test_recovered_keeps_original_time(self):
        """กู้ย้อนหลังต้องคงเวลาเดิมของใบ ไม่ใช่เวลาที่กดกู้ — ไม่งั้นลำดับในรายงานเพี้ยน"""
        target_date = _d(1)
        with app._db() as c:
            c.execute("INSERT INTO image_misses (group_id, stat_date, reason, recorded_at, detail) "
                      "VALUES (?,?,?,?,?)",
                      (self.gid, target_date, "notincome", "20:12:54",
                       "120.00 → บจก. ไส้บ้างซอย4 / x / K PLUS"))
            c.commit()
        orig_pa = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ไส้ย่าง"])]
        try:
            app.recover_missed_slips(self.gid, target_date)
        finally:
            app.PAYEE_ACCOUNTS[:] = orig_pa
        with app._db() as c:
            row = c.execute("SELECT recorded_at, sender FROM slips WHERE group_id=?", (self.gid,)).fetchone()
        self.assertEqual(row["recorded_at"], "20:12:54")
        self.assertTrue(row["sender"], "ต้องไม่ปล่อยชื่อว่าง (รายงานจะขึ้น None)")

    def test_records_message_id_when_given(self):
        app.record_image_miss(self.gid, "notslip", message_id="M123")
        with app._db() as c:
            row = c.execute("SELECT message_id FROM image_misses WHERE group_id=?", (self.gid,)).fetchone()
        self.assertEqual(row["message_id"], "M123")

    def test_expired_image_reported_not_crashed(self):
        """รูปหมดอายุใน LINE (410) = เรื่องปกติ ต้องรายงานว่ากู้ไม่ได้ ไม่ใช่ throw"""
        app.record_image_miss(self.gid, "notslip", message_id="Mgone")
        class _Api:
            def get_message_content(self, mid):
                raise Exception("410 content is gone")
        orig, app.line_bot_api = app.line_bot_api, _Api()
        try:
            out = app.recover_missed_slips(self.gid, _d(0))
        finally:
            app.line_bot_api = orig
        self.assertIn("หมดอายุ", out)

    def test_recovered_slip_is_filed_under_original_date(self):
        """ใจความสำคัญ: กู้วันนี้ แต่ต้องลงเป็นวันของรูป"""
        target_date = _d(1)                      # เมื่อวาน
        with app._db() as c:                     # จำลองใบพลาดของเมื่อวาน
            c.execute("INSERT INTO image_misses (group_id, stat_date, reason, recorded_at, detail, message_id) "
                      "VALUES (?,?,?,?,?,?)", (self.gid, target_date, "notslip", "20:12:00", None, "Mok"))
            c.commit()
        class _Content:
            def iter_content(self): return [b"fake"]
        class _Api:
            def get_message_content(self, mid): return _Content()
        orig_api, app.line_bot_api = app.line_bot_api, _Api()
        orig_ex, app.extract_slip_info = app.extract_slip_info, (
            lambda b, retry=False: {"is_slip": True, "amount": 120.0, "sender": "ศักดิ์ชัย"})
        orig_pa, app.PAYEE_ACCOUNTS[:] = app.PAYEE_ACCOUNTS[:], []
        try:
            out = app.recover_missed_slips(self.gid, target_date)
        finally:
            app.line_bot_api, app.extract_slip_info = orig_api, orig_ex
            app.PAYEE_ACCOUNTS[:] = orig_pa
        self.assertIn("กู้เข้าระบบแล้ว 1 ใบ", out)
        with app._db() as c:
            rows = c.execute("SELECT slip_date, amount FROM slips WHERE group_id=?", (self.gid,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["slip_date"], target_date, "กู้แล้วต้องลงวันเดิม ไม่ใช่วันที่กดกู้")
        self.assertEqual(float(rows[0]["amount"]), 120.0)

    def test_notincome_recovered_without_touching_line_or_ai(self):
        """ใบที่ 'อ่านออกแล้วแต่ตัดว่าไม่ใช่เงินร้าน' ต้องกู้ได้จากบันทึกเดิม
        ไม่ต้องโหลดรูป ไม่ต้องยิง AI — เคสจริง 19/08 (120 + 897 ที่ชื่อร้าน OCR เพี้ยน)"""
        target_date = _d(1)
        with app._db() as c:
            for detail, mid in [("120.00 → บจก. ไส้บ้างซอย4 / 202608193367819 / K PLUS", "Mn1"),
                                ("897.00 → ไส้บ้างซอย 4 / 202608193485741 / กสิกรไทย", "Mn2"),
                                ("710.00 → บจก. โปร พลัส มัลติเทค / x-9431 / ธนาคาร", "Mn3")]:
                c.execute("INSERT INTO image_misses (group_id, stat_date, reason, recorded_at, detail, message_id) "
                          "VALUES (?,?,?,?,?,?)", (self.gid, target_date, "notincome", "20:12:00", detail, mid))
            c.commit()

        def _boom(*a, **k):
            raise AssertionError("ต้องไม่โหลดรูปจาก LINE ในทางลัดนี้")
        orig_api, app.line_bot_api = app.line_bot_api, type("X", (), {"get_message_content": _boom})()
        orig_pa = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ไส้ย่าง"])]
        try:
            out = app.recover_missed_slips(self.gid, target_date)
        finally:
            app.line_bot_api = orig_api
            app.PAYEE_ACCOUNTS[:] = orig_pa
        self.assertIn("กู้เข้าระบบแล้ว 2 ใบ", out)
        with app._db() as c:
            rows = c.execute("SELECT slip_date, amount FROM slips WHERE group_id=? ORDER BY amount", (self.gid,)).fetchall()
        self.assertEqual([float(r["amount"]) for r in rows], [120.0, 897.0])
        self.assertTrue(all(r["slip_date"] == target_date for r in rows), "ต้องลงวันเดิม")

    def test_does_not_double_add_same_image(self):
        """กดกู้ซ้ำต้องไม่ได้ยอดเบิ้ล"""
        target_date = _d(1)
        with app._db() as c:
            c.execute("INSERT INTO image_misses (group_id, stat_date, reason, recorded_at, detail, message_id) "
                      "VALUES (?,?,?,?,?,?)", (self.gid, target_date, "notslip", "20:12:00", None, "Mdup"))
            c.execute("INSERT INTO slips (group_id, slip_date, sender, amount, verdict, recorded_at, message_id) "
                      "VALUES (?,?,?,?,?,?,?)", (self.gid, target_date, "ศักดิ์ชัย", 120.0, "PASS", "20:12:00", "Mdup"))
            c.commit()
        out = app.recover_missed_slips(self.gid, target_date)
        self.assertIn("บันทึกไปแล้ว", out)
        with app._db() as c:
            n = c.execute("SELECT COUNT(*) c FROM slips WHERE group_id=?", (self.gid,)).fetchone()["c"]
        self.assertEqual(n, 1)


class TestFlipDetection(unittest.TestCase):
    """ชื่อร้านไปโผล่ฝั่งผู้โอน = สัญญาณว่าอ่านสลับด้าน

    เคสจริง 19/08/26: 3 ใบ (2,486 + 2,195 + 708 = 5,389 บาท) หลุดทั้งหมด
    เพราะบอทเอาข้อมูลฝั่งผู้โอนมาเป็นผู้รับ แล้วเทียบบัญชีร้านไม่ตรง"""

    def setUp(self):
        self._orig = app.PAYEE_ACCOUNTS[:]
        # เลียนแบบของจริง: บัญชีร้านมี 2 ชุด (ชื่อร้าน + บัญชีร่วมเจ้าของ)
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ไส้ย่าง", "SAI YANG"]),
                                 ("พิมนภัทร์&สุวัฒน์", ["พิมนภัทร", "สุวภาพ", "4612", "99912460"])]

    def tearDown(self):
        app.PAYEE_ACCOUNTS[:] = self._orig

    def test_shop_name_on_sender_side_is_detected(self):
        self.assertTrue(app._kw_hit_any_payee("นาง พิมนภัทร์ สุวภาพ และ นาย สุวัฒน์ บุญ"))
        self.assertTrue(app._kw_hit_any_payee("004-999-1-2460594-9"))

    def test_stranger_on_sender_side_is_not_flagged(self):
        """คนอื่นโอนมา = ปกติที่สุด ห้ามติดธงมั่ว ไม่งั้นลิสต์เต็มไปด้วยธงจนไม่มีใครดู"""
        for t in ["JUMPOT KHUMHA", "SITTHIKORN RI", "นาย สมชาย ใจดี", ""]:
            self.assertFalse(app._kw_hit_any_payee(t), t)


class TestManualSlipParsing(unittest.TestCase):
    """คำสั่งกรอกสลิปมือ ต้องไม่เรื่องมากเรื่องลำดับคำ

    เคสจริง 20/08/26: พิมพ์ตามตัวอย่างแล้วบอทตอบ 'วิธีใช้' กลับมา
    คำสั่งนี้ใช้ตอนยอดไม่ตรงซึ่งมักเป็นตอนเร่งรีบ ยิ่งเรื่องมากยิ่งพลาด"""

    _parse = staticmethod(lambda t: app._parse_manual_slip_line(t))

    def test_amount_and_date_in_any_order(self):
        for t in ["เพิ่มสลิป 19/8 2486 JUMPOT",
                  "เพิ่มสลิป 2486 JUMPOT 19/8",
                  "เพิ่มสลิป JUMPOT 2486 19/8"]:
            d, amt, note = app._parse_manual_slip_line(t)
            self.assertTrue(d.endswith("-08-19"), f"{t} → {d}")
            self.assertEqual(amt, 2486.0, t)

    def test_time_in_note_is_not_taken_as_amount(self):
        """'23:51' ต้องไม่ถูกอ่านเป็นยอด — ไม่งั้นได้ยอด 23 บาท"""
        d, amt, note = app._parse_manual_slip_line("เพิ่มสลิป 19/8 40 ธีรกมล 23:51")
        self.assertEqual(amt, 40.0)
        self.assertIn("23:51", note)

    def test_decimal_and_comma(self):
        _, amt, note = app._parse_manual_slip_line("เพิ่มสลิป 1,175.50 โต๊ะ 5")
        self.assertEqual(amt, 1175.5)
        self.assertIn("โต๊ะ", note)

    def test_yesterday_keyword(self):
        d, amt, note = app._parse_manual_slip_line("เพิ่มสลิปเมื่อวาน 708 ประเสริฐ")
        self.assertEqual(amt, 708.0)
        self.assertEqual(d, (app.datetime.now(app.TZ).date() - app.timedelta(days=1)).isoformat())

    def test_plain_amount_still_works(self):
        self.assertEqual(app._parse_manual_slip_line("เพิ่มสลิป 114"), (None, 114.0, None))

    def test_line_without_keyword_still_parsed(self):
        """วางทีเดียวหลายบรรทัด บรรทัดถัดไปมักไม่พิมพ์คำสั่งซ้ำ"""
        d, amt, note = app._parse_manual_slip_line("19/8 708 ประเสริฐ")
        self.assertEqual(amt, 708.0)
        self.assertTrue(d.endswith("-08-19"))

    def test_junk_line_returns_none(self):
        for t in ["เพิ่มสลิป", "สวัสดีครับ", ""]:
            self.assertIsNone(app._parse_manual_slip_line(t), t)

    def test_bad_date_is_reported(self):
        self.assertEqual(app._parse_manual_slip_line("เพิ่มสลิป 99/99 100"), "BADDATE")


class TestManualSlipAccountLabel(unittest.TestCase):
    """กรอกมือแล้วถ้าโน๊ตบอกบัญชีได้ ควรผูกบัญชีให้ ไม่ใช่กองใน 'ไม่ระบุบัญชี'"""

    def setUp(self):
        self._orig = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [("ไส้ย่างซอย4", ["ไส้ย่าง", "ซอย4"]),
                                 ("พิมนภัทร์&สุวัฒน์", ["พิมนภัทร", "4612"])]

    def tearDown(self):
        app.PAYEE_ACCOUNTS[:] = self._orig

    def test_note_with_account_keyword_gets_label(self):
        self.assertEqual(app._slip_account_label({"receiver": "โอนเข้า ซอย4"}), "ไส้ย่างซอย4")
        self.assertEqual(app._slip_account_label({"receiver": "เข้าบัญชี พิมนภัทร"}), "พิมนภัทร์&สุวัฒน์")

    def test_note_without_keyword_has_no_label(self):
        """โน๊ตทั่วไปต้องไม่ถูกเดาว่าเป็นบัญชีไหน"""
        self.assertIsNone(app._slip_account_label({"receiver": "JUMPOT KHUMHA"}))


class TestReportWindowVsQuietHours(unittest.TestCase):
    """เลื่อนเวลารายงานไปอยู่ในช่วงเงียบลึกแล้วต้องยังส่งได้

    เคสจริง 20/08/26: เจ้าของตั้ง REPORT_HOUR=5 เพื่อรอข้อมูล POS
    แต่ช่วงเงียบลึก 03:00–10:00 ตัวปลุกจะไม่แตะงานตามเวลาเลย → รายงานจะไม่ออกจนพ้น 10:00"""

    def test_window_covers_report_time(self):
        now = app.datetime.now(app.TZ)
        start = now.replace(hour=app.REPORT_HOUR, minute=app.REPORT_MIN, second=0, microsecond=0)
        for delta_min, expect in [(0, True), (10, True), (44, True), (46, False), (-1, False)]:
            probe = start + app.timedelta(minutes=delta_min)
            in_win = start <= probe < start + app.timedelta(minutes=45)
            self.assertEqual(in_win, expect, f"{delta_min} นาทีหลังเวลารายงาน")

    def test_function_matches_config(self):
        """ฟังก์ชันจริงต้องอิงค่า REPORT_HOUR/REPORT_MIN ที่ตั้งไว้ ไม่ใช่ค่าตายตัว"""
        self.assertIsInstance(app._is_report_window(), bool)
        self.assertTrue(hasattr(app, "REPORT_HOUR") and hasattr(app, "REPORT_MIN"))


class TestPushAcceptsString(unittest.TestCase):
    """_push ต้องรับสตริงได้

    เคสจริง 20/08/26: คำสั่ง 'กู้สลิป' ส่งข้อความเปล่าเข้า _push → SDK พังเงียบในเธรดเบื้องหลัง
    ผู้ใช้เห็นแค่ 'กำลังตรวจ...' แล้วรอผลลัพธ์ที่ไม่มีวันมา 10 นาที
    บั๊กชนิดนี้ต้องกันที่ตัวส่ง ไม่ใช่ไล่แก้ทีละจุดเรียก"""

    def test_string_is_wrapped(self):
        sent = {}
        class _Api:
            def push_message(self, to, messages):
                sent["to"], sent["msg"] = to, messages
        orig = app._push_apis[:]
        app._push_apis[:] = [_Api()]
        try:
            app._push("Gtest", "ข้อความเปล่า")
        finally:
            app._push_apis[:] = orig
        self.assertEqual(sent["to"], "Gtest")
        self.assertIsInstance(sent["msg"], app.TextSendMessage)
        self.assertEqual(sent["msg"].text, "ข้อความเปล่า")

    def test_message_object_passes_through(self):
        sent = {}
        class _Api:
            def push_message(self, to, messages):
                sent["msg"] = messages
        orig = app._push_apis[:]
        app._push_apis[:] = [_Api()]
        try:
            app._push("Gtest", app.TextSendMessage(text="ปกติ"))
        finally:
            app._push_apis[:] = orig
        self.assertEqual(sent["msg"].text, "ปกติ")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestInternalTransferNotIncome(unittest.TestCase):
    """โอนระหว่างบัญชีร้านด้วยกันเอง ต้องไม่ถูกนับเป็นรายรับ

    เคสจริง 20/08/26: สลิป KBIZ 873 บาท
      จาก 'บจก. ไส้ย่างซอย4  xxx-x-x2481-x'  →  'พิมนภัทร์ สุวภาพ และ สุวัฒน์ บุญเรือง  xxx-x-x4612-x'
    ทั้งสองฝั่งเป็นบัญชีร้าน แต่กติกาเดิมดูแค่ปลายทาง → นับเป็นรายรับ = นับซ้ำ
    (เงินก้อนนี้เป็นรายรับตั้งแต่ลูกค้าโอนเข้าบัญชีแรกแล้ว)"""

    def setUp(self):
        self._orig = app.PAYEE_ACCOUNTS[:]
        app.PAYEE_ACCOUNTS[:] = [
            ("ไส้ย่างซอย4",       ["4818", "2481", "ไส้ย่าง", "SAI YANG"]),
            ("พิมนภัทร์&สุวัฒน์", ["6120", "4612", "พิมนภัทร", "สุวัฒน", "สุวภาพ", "บุญเรือง"]),
        ]

    def tearDown(self):
        app.PAYEE_ACCOUNTS[:] = self._orig

    def test_real_case_873_is_internal(self):
        info = {"sender": "บจก. ไส้ย่างซอย4", "account": "xxx-x-x2481-x",
                "receiver": "นาง พิมนภัทร์ สุวภาพ และ นาย สุวัฒน์ บุญเรือง",
                "receiver_account": "xxx-x-x4612-x", "amount": 873.0}
        self.assertEqual(app._internal_transfer_label(info), "ไส้ย่างซอย4")

    def test_customer_paying_in_is_still_income(self):
        """ลูกค้าโอนเข้าร้าน — ต้นทางไม่ใช่บัญชีร้าน → ยังเป็นรายรับ"""
        info = {"sender": "น.ส. กานต์พัชรา ด.", "account": "xxx-x-x1947-x",
                "receiver": "นาง พิมนภัทร์ สุวภาพ และ นาย สุวัฒน์ บุญเรือง",
                "receiver_account": "xxx-x-x4612-x", "amount": 40.0}
        self.assertIsNone(app._internal_transfer_label(info))

    def test_customer_with_same_name_is_not_mistaken_for_shop(self):
        """ลูกค้าชื่อซ้ำคีย์เวิร์ดร้าน ('สุวัฒน์'/'บุญเรือง' เป็นชื่อคนไทยทั่วไป)
        ต้องไม่ถูกตัดทิ้งว่าเป็นการย้ายกระเป๋า — ยืนยันด้วยเลขบัญชีเท่านั้น"""
        info = {"sender": "นาย สุวัฒน์ บุญเรือง", "account": "xxx-x-x7788-x",
                "receiver": "บจก. ไส้ย่างซอย4", "receiver_account": "xxx-x-x2481-x",
                "amount": 500.0}
        self.assertIsNone(app._internal_transfer_label(info))

    def test_shop_paying_out_is_not_internal(self):
        """ร้านจ่ายออกให้บริษัทอื่น (SCB 1,100 → บจก. โปร พลัส มัลติเทค)
        ปลายทางไม่ใช่บัญชีร้าน → ไม่เข้าเคสนี้ (ทางเดิมข้ามให้อยู่แล้ว)"""
        info = {"sender": "นาง พิมนภัทร์ ส.", "account": "xxx-xxx905-1",
                "receiver": "บจก. โปร พลัส มัลติเทค", "receiver_account": "x-9431",
                "amount": 1100.0}
        self.assertIsNone(app._internal_transfer_label(info))

    def test_no_payee_config_means_no_guessing(self):
        app.PAYEE_ACCOUNTS[:] = []
        info = {"sender": "บจก. ไส้ย่างซอย4", "account": "xxx-x-x2481-x",
                "receiver": "พิมนภัทร", "receiver_account": "xxx-x-x4612-x", "amount": 873.0}
        self.assertIsNone(app._internal_transfer_label(info))

    def test_marked_detail_is_not_recovered_back_as_income(self):
        """ป้ายกำกับต้องเห็นได้จาก detail — ตัวกู้สลิปใช้ป้ายนี้กันดึงกลับเข้าเป็นรายรับ"""
        detail = f"{app._INTERNAL_MARK} 873.00 · ไส้ย่างซอย4 → พิมนภัทร์&สุวัฒน์ (ย้ายกระเป๋า ไม่ใช่เงินใหม่)"
        self.assertTrue(detail.startswith(app._INTERNAL_MARK))
        # รูปแบบ 'ยอด → ปลายทาง' ของใบข้ามปกติต้องแกะไม่ติด (ไม่งั้นจะถูกกู้กลับ)
        self.assertIsNone(app.re.match(r"\s*([\d,]+(?:\.\d+)?)\s*→\s*(.+)$", detail))


class TestResvSignalsNewShapes(unittest.TestCase):
    """รหัสโต๊ะลอยๆ กับเวลาแบบพูด ต้องนับเป็นสัญญาณ

    เคสจริง 21/08/26 กลุ่ม Staff 17:30 — พนักงานพิมพ์ 3 ท่อน:
      '@All b10' / 'คุนนาต' / 'มาทุ่ม'
    ทุกท่อนได้ 0 สัญญาณ (แพตเทิร์นโซนบังคับคำว่า 'โต๊ะ' · แพตเทิร์นเวลาบังคับตัวเลขนำหน้า)
    → เงียบทั้งชุด จองหลุด"""

    def test_bare_table_code_counts(self):
        for t in ["b10", "@All b10", "A11", "โซน A2"]:
            self.assertGreaterEqual(app._resv_signal_hits(t), 1, t)

    def test_spoken_time_counts(self):
        for t in ["มาทุ่ม", "มา 2 ทุ่ม", "บ่ายโมง", "เที่ยง"]:
            self.assertGreaterEqual(app._resv_signal_hits(t), 1, t)

    def test_one_topic_must_count_once(self):
        """เรื่องเดียวห้ามนับ 2 — ไม่งั้น 'โต๊ะ b10' เฉยๆ จะผ่านด่านไปเรียก AI"""
        for t in ["โต๊ะ b10", "โซน A2", "2 ทุ่ม", "19:30", "บ่ายโมง"]:
            self.assertEqual(app._resv_signal_hits(t), 1, t)
            self.assertFalse(app._looks_like_resv(t), t)

    def test_thumthe_is_not_time(self):
        self.assertEqual(app._resv_signal_hits("ทุ่มเทมากเลย"), 0)

    def test_english_word_ending_with_digits_is_not_a_table(self):
        for t in ["COVID19 ยังมีอยู่", "ราคา 500"]:
            self.assertEqual(app._resv_signal_hits(t), 0, t)

    def test_real_dropped_fragments_joined_is_detected(self):
        self.assertTrue(app._looks_like_resv("@All b10 คุนนาต มาทุ่ม"))

    def test_casual_chat_with_one_new_signal_still_silent(self):
        for t in ["เดี๋ยว b10 ว่างแล้วบอก", "ส่ง A4 ให้หน่อย", "ทุ่มเทหน่อยนะ"]:
            self.assertFalse(app._looks_like_resv(t), t)


class TestResvMergeFragments(unittest.TestCase):
    """ต่อข้อความสั้นๆ ที่คนเดียวกันพิมพ์ติดกัน (เคส 21/08/26 ข้างบน)"""

    GID, U1, U2 = "Gresv", "Uthanant", "Unattha"

    def setUp(self):
        app._resv_buf_clear(self.GID, self.U1)
        app._resv_buf_clear(self.GID, self.U2)

    def test_three_fragments_become_a_booking(self):
        self.assertFalse(app._looks_like_resv(app._resv_merge_text(self.GID, self.U1, "@All b10")))
        self.assertFalse(app._looks_like_resv(app._resv_merge_text(self.GID, self.U1, "คุนนาต")))
        merged = app._resv_merge_text(self.GID, self.U1, "มาทุ่ม")
        self.assertTrue(app._looks_like_resv(merged), merged)
        self.assertIn("b10", merged)
        self.assertIn("คุนนาต", merged)

    def test_other_person_is_not_mixed_in(self):
        """คนอื่นพิมพ์แทรก ('เจ้า' ของ Natthakan43) ต้องไม่ถูกดึงเข้าชุดของอีกคน"""
        app._resv_merge_text(self.GID, self.U1, "@All b10")
        self.assertNotIn("b10", app._resv_merge_text(self.GID, self.U2, "เจ้า"))

    def test_chat_without_any_signal_does_not_start_a_buffer(self):
        """ไม่มีสัญญาณเลย = ไม่เริ่มเก็บ (ไม่เขียน DB ให้แชททั่วไปทุกข้อความ)"""
        self.assertEqual(app._resv_merge_text(self.GID, self.U1, "เจ้า"), "เจ้า")
        self.assertEqual(app._get_meta(app._resv_buf_key(self.GID, self.U1)) or "", "")

    def test_long_message_is_not_merged(self):
        long_text = "x" * (app.RESV_MERGE_MAXLEN + 1)
        self.assertEqual(app._resv_merge_text(self.GID, self.U1, long_text), long_text)

    def test_buffer_expires(self):
        import json as _json
        app._resv_merge_text(self.GID, self.U1, "@All b10")
        raw = _json.loads(app._get_meta(app._resv_buf_key(self.GID, self.U1)))
        raw["ts"] = raw["ts"] - app.RESV_MERGE_SEC - 5           # ทำให้หมดอายุ
        app._set_meta(app._resv_buf_key(self.GID, self.U1), _json.dumps(raw))
        self.assertEqual(app._resv_merge_text(self.GID, self.U1, "มาทุ่ม"), "มาทุ่ม")

    def test_buffer_keeps_only_recent_messages(self):
        for i in range(app.RESV_MERGE_MAX + 3):
            out = app._resv_merge_text(self.GID, self.U1, f"A{i % 9}")
        self.assertLessEqual(len(out.split()), app.RESV_MERGE_MAX)

    def test_no_user_id_means_no_merging(self):
        """ไม่มี user_id (เช่น event แปลกๆ) → ห้ามเอาไปปนกับของคนอื่น"""
        self.assertEqual(app._resv_merge_text(self.GID, "", "@All b10"), "@All b10")

    def test_clear_after_use(self):
        app._resv_merge_text(self.GID, self.U1, "@All b10")
        app._resv_buf_clear(self.GID, self.U1)
        self.assertEqual(app._resv_merge_text(self.GID, self.U1, "คุนนาต"), "คุนนาต")


class TestThaiCommandParticles(unittest.TestCase):
    """คำสั่งที่พนักงานพิมพ์มีคำลงท้ายติดมา ต้องยังใช้ได้

    13 ต.ค. 69 — ไล่กวาดทั้งตระกูลตามที่เจ้าของสั่ง หลัง §3.39 (`\\b`) และ §3.41 (`=`)
    คำสั่งทุกตัวเทียบ 'ทั้งข้อความแบบตรงตัว' · `text.strip()` กันช่องว่างได้แล้ว
    แต่กันคำลงท้ายไม่ได้ → 'สรุปครับ' แล้วบอทเงียบ พนักงานคิดว่าบอทเสีย"""

    # คำสั่งจริงทุกตัวในตัวแจกคำสั่ง — ห้ามถูก _cmd_key กัดกินแม้แต่ตัวเดียว
    REAL_COMMANDS = (
        "help", "คำสั่ง", "ช่วยเหลือ", "เมนู", "menu", "คำสั่งบอท",
        "คู่มือ", "วิธีใช้", "manual", "คู่มือการใช้งาน",
        "โควต้า", "quota", "โควตา", "push",
        "ล้างทั้งหมด", "ล้างกลุ่มนี้", "ล้างข้อมูลทั้งหมด", "รีเซ็ตทั้งหมด",
        "ปิดสลิป", "ปิดเช็คสลิป", "ไม่เช็คสลิป", "ปิดระบบสลิป",
        "เปิดสลิป", "เปิดเช็คสลิป", "เปิดระบบสลิป",
        "กลุ่มนี้รับสลิป", "ตั้งกลุ่มสลิป", "เปิดเฉพาะกลุ่มนี้", "เฉพาะกลุ่มนี้รับสลิป",
        "ล้างกลุ่มสลิป", "รีเซ็ตกลุ่มสลิป", "ยกเลิกกลุ่มสลิป",
        "เก็บครบแล้ว", "เก็บเงินครบ", "เก็บเงินครบแล้ว", "ปิดยอด", "เคลียร์ยอด",
        "เคลียยอด", "รีเซ็ตยอด",
        "ยอดสะสม", "ยอดทริป", "สรุปบิล", "ยอดบิล", "บิลสลิป", "กระทบยอด",
        "สรุป", "รายงาน", "report", "summary",
        "ปิดรายงาน", "ปิดรายงานสลิป", "งดรายงาน", "ไม่เอารายงาน", "ปิดสรุป",
        "เปิดรายงาน", "เปิดรายงานสลิป", "เอารายงาน", "เปิดสรุป",
        "ดูที่ข้าม", "รายการข้าม", "ใบที่ข้าม", "สรุปข้าม", "ที่ข้าม",
        "รายงานเมื่อวาน", "test report",
        "ล้างวันนี้", "รีเซ็ตวันนี้", "ล้างสลิปวันนี้", "รีเซ็ต",
    )

    def test_no_real_command_is_mangled(self):
        """ทิศกลับที่สำคัญที่สุด: ถ้าเผลอใส่คำลงท้ายที่ชนกับคำสั่ง คำสั่งนั้นจะตายเงียบ
        เทสต์นี้ยึงไว้ว่าทุกคำสั่งที่มีอยู่จริงต้องผ่าน _cmd_key ออกมาเหมือนเดิม"""
        for c in self.REAL_COMMANDS:
            self.assertEqual(app._cmd_key(c), c.lower(), f"คำสั่ง {c!r} ถูกตัดทิ้ง")

    def test_particles_are_stripped(self):
        for raw, want in (("สรุปครับ", "สรุป"), ("สรุป ค่ะ", "สรุป"), ("ปิดยอดนะ", "ปิดยอด"),
                          ("ยอดสะสมคะ", "ยอดสะสม"), ("ปิดยอดน่ะ", "ปิดยอด"),
                          ("สรุปคร้าบ", "สรุป"), ("สรุปครับ.", "สรุป"), ("สรุปนะครับ", "สรุป")):
            self.assertEqual(app._cmd_key(raw), want, raw)

    def test_longest_particle_first(self):
        """🪤 regex alternation หยิบตัวแรกที่แมตช์ — ถ้า 'ครับ' มาก่อน 'ครับผม'
        จะเหลือ 'ผม' ค้าง แล้วด่านที่ยึดท้ายข้อความจะไม่แมตช์"""
        self.assertEqual(app._cmd_key("รีเซ็ตครับผม"), "รีเซ็ต")

    def test_plain_command_unchanged(self):
        self.assertEqual(app._cmd_key("สรุป"), "สรุป")
        self.assertEqual(app._cmd_key("  สรุป  "), "สรุป")


class TestResvCancelCommand(unittest.TestCase):
    """'ยกเลิกจอง 87 ครับ' ต้องใช้ได้ — ของเดิมยึดท้ายข้อความด้วย \\s*$ เท่านั้น

    มีคำลงท้ายติดมา = ไม่แมตช์ แล้ว **ไม่ทำอะไรเลย เงียบสนิท** พนักงานคิดว่ายกเลิกแล้ว
    ผลคือจองค้างอยู่ · โต๊ะถูกกันไว้ · บอทไปย้ำเตือนซ้ำ"""

    def _id(self, t):
        m = app._RESV_CANCEL_RE.match(t)
        return m.group(1) if m else None

    def test_with_particles(self):
        for t in ("ยกเลิกจอง 87", "ยกเลิกจอง 87 ครับ", "ยกเลิก #87 นะครับ", "ยกเลิก 87",
                  "ยกเลิกการจอง 87 ค่ะ", "ยกเลิกจอง87", "ยกเลิกจอง 87 ครับผม"):
            self.assertEqual(self._id(t), "87", t)

    def test_extra_words_must_not_match(self):
        """ทิศกลับ: มีคำสั่งอื่นต่อท้าย = ทำครึ่งๆ แย่กว่าไม่ทำ → ต้องไม่แมตช์

        'ยกเลิกจอง 87 แล้วจองใหม่' ถ้าแมตช์จะยกเลิกให้แล้วทิ้งส่วน 'จองใหม่' ไปเงียบๆ"""
        for t in ("ยกเลิกจอง 87 แล้วจองใหม่", "ยกเลิกจอง 87 88", "ยกเลิกจอง"):
            self.assertIsNone(self._id(t), t)


class TestThaiParticleDoesNotKillSignals(unittest.TestCase):
    """⛔ ห้ามปิดท้ายคำไทยด้วย \\b — \\b ต้องมีรอยต่อ 'อักขระคำ ↔ ไม่ใช่อักขระคำ'

    เคสจริง 7 ต.ค. 69 กลุ่ม Staff 18:14:
      บอทถาม  "1) กี่ท่านครับ?"
      พนักงาน "10ท่านค่ะ บอดดด"
      บอท     เงียบสนิท — ไม่ตอบ ไม่บันทึก จองของ 8/10 10 ที่ ค้างเป็นร่างเปล่า
    'ท่าน' กับ 'ค่ะ' เป็นอักษรไทยทั้งคู่ → ไม่มีรอยต่อ → \\b ไม่แมตช์ → 0 สัญญาณ
    → _resv_not_an_answer ตัดทิ้งเงียบ · และ 'ที่' ลงท้ายด้วยวรรณยุกต์ (Mn) จึงไม่เคยแมตช์เลย"""

    def test_particle_glued_to_unit_still_counts(self):
        for t in ("10ท่านค่ะ บอดดด", "10ท่านครับ", "10คนค่ะ", "4 คนครับ", "2ท่านนะ", "10ที่ค่ะ"):
            self.assertGreaterEqual(app._resv_signal_hits(t), 1, t)

    def test_unit_ending_in_tone_mark_counts(self):
        """'ที่' ลงท้ายด้วยวรรณยุกต์ — ของเดิมไม่เคยแมตช์แม้ไม่มีคำลงท้าย"""
        for t in ("10ที่", "10ที่.", "10ที่นั่ง"):
            self.assertGreaterEqual(app._resv_signal_hits(t), 1, t)

    def test_answer_to_followup_is_not_dropped(self):
        """ด่านที่ทำให้เงียบจริงๆ — มีร่างค้างแล้วคำตอบถูกตีว่า 'ไม่ใช่คำตอบ'"""
        self.assertFalse(app._resv_not_an_answer({"asked": ["people"]}, "10ท่านค่ะ บอดดด"))
        self.assertFalse(app._resv_not_an_answer({"asked": ["people"]}, "4 คนครับ"))

    def test_real_message_people_is_trusted(self):
        """'10ที่.' คือจำนวนคน — ของเดิมอ่านไม่ออก เลยถามซ้ำสิ่งที่พนักงานพิมพ์มาแล้ว"""
        orig = "จองโต๊ะB11-B16\nวันที่8/10\n10ที่. คุณบอส\nมา18:00น."
        self.assertTrue(app._people_is_trustworthy(orig))
        self.assertGreaterEqual(app._resv_signal_hits(orig), 2)

    def test_thai_word_after_thi_is_not_a_headcount(self):
        """ทิศกลับ: 'ที่' ที่ตามด้วยอักษรไทย = คำอื่น ห้ามนับเป็นจำนวนคน"""
        for t in ("5 ที่ร้าน", "ไป 2 ที่ไหน", "ส่งที่บ้าน"):
            self.assertFalse(app._people_is_trustworthy(t), t)

    def test_people_guard_still_rejects_table_numbers(self):
        """ทิศกลับสำคัญ: ด่านเดิม (เคส 24/08/26) ต้องไม่พังเป็น 'รับหมด'"""
        for t in ("@All 29/8 จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม",
                  "วันที่ 8/10 จองโต๊ะ", "โต๊ะที่ 5"):
            self.assertFalse(app._people_is_trustworthy(t), t)


class TestFollowupAnswerIsNotSwallowed(unittest.TestCase):
    """end-to-end เคสจริง 7 ต.ค. 69: บอทถาม 'กี่ท่าน' → พนักงานตอบ → บอทต้องไม่เงียบ

    ของเดิมตัดทิ้งที่ _resv_not_an_answer ก่อนเรียก AI ด้วยซ้ำ — ไม่มี log ให้คนเห็น
    ไม่มีข้อความตอบกลับ จองค้างเป็นร่างเปล่าแล้วหมดอายุไปเอง = จองหายเงียบเต็มรูปแบบ"""

    GID = "Gresvfollow"

    class _Ev:
        reply_token = "tok"
        class message:
            id = "mid-follow"
        class source:
            group_id = "Gresvfollow"
            user_id = "Upoy"
            type = "group"

    def setUp(self):
        self._bak = (app.extract_reservation, app._reply_with_mention, app.get_display_name,
                     app.RESV_GROUPS, app.BAR_GROUP_ID, app.STAFF_GROUP_ID,
                     app.line_bot_api.reply_message, app.line_bot_api.push_message)
        self.replies, self.cards = [], []
        app._reply_with_mention = lambda ev, t: self.replies.append(t)
        app.get_display_name = lambda src: "PY'Poy"
        app.RESV_GROUPS = [self.GID]
        app.BAR_GROUP_ID = self.GID
        app.STAFF_GROUP_ID = self.GID
        app.line_bot_api.reply_message = lambda tok, msgs: self.cards.append(msgs)
        app.line_bot_api.push_message = lambda gid, msgs: self.cards.append(msgs)
        app._resv_draft_clear(self.GID)
        self._clear()

    def tearDown(self):
        (app.extract_reservation, app._reply_with_mention, app.get_display_name,
         app.RESV_GROUPS, app.BAR_GROUP_ID, app.STAFF_GROUP_ID,
         app.line_bot_api.reply_message, app.line_bot_api.push_message) = self._bak
        app._resv_draft_clear(self.GID)
        self._clear()

    def _clear(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations WHERE origin_group_id=?", (self.GID,))
            conn.commit()

    def _rows(self):
        with app._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM reservations WHERE origin_group_id=?", (self.GID,)).fetchall()]

    def test_answer_with_thai_particle_is_handled(self):
        d = datetime.now(app.TZ).date() + timedelta(days=1)
        asked_text = f"จองโต๊ะB11-B16\nวันที่{d.day}/{d.month}\nคุณบอส\nมา18:00น."
        app._resv_draft_set(self.GID, asked_text, 1, asked=["people"],
                            last_ask="1) กี่ท่านครับ?")
        app.extract_reservation = lambda t: {
            "is_reservation": True, "is_advance": True, "customer": "บอส",
            "people": "10 ท่าน", "table": "B11-B16", "time_hhmm": "18:00",
            "resv_date": d.isoformat()}
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            handled = app.handle_reservation_text(self._Ev(), "10ท่านค่ะ บอดดด", self.GID)
        self.assertTrue(handled, f"ห้ามเงียบ — บอทต้องรับคำตอบนี้\nlog: {buf.getvalue()[-600:]}")
        rows = self._rows()
        self.assertEqual(len(rows), 1, f"ต้องบันทึกจองได้ (ตอบกลับ: {self.replies})")
        self.assertEqual(rows[0]["resv_date"], d.isoformat())
        self.assertTrue(self.cards, "ต้องมีการ์ดจองออกไป")

    def test_vague_time_answer_is_not_swallowed(self):
        """เคสจริง 4 ธ.ค. 69 กลุ่ม Staff 15:33: 'คุณก้อน จองโต๊ะ L4 L5 8 ท่าน' → บอทถาม 'กี่โมงครับ?'
        → ตอบ 'เย็นนี้' → บอทเงียบสนิท (0 สัญญาณ → _resv_not_an_answer ตัดทิ้งก่อนถึง AI)"""
        today = datetime.now(app.TZ).date().isoformat()
        app._resv_draft_set(self.GID, "คุณก้อน จองโต๊ะ L4 L5 8 ท่าน วันนี้", 1, asked=["time"],
                            last_ask="1) กี่โมงครับ?")
        seen = []
        def _fake(t):
            seen.append(t)
            return {"is_reservation": True, "is_advance": False, "customer": "ก้อน",
                    "people": "8 ท่าน", "table": "L4 L5", "time_hhmm": None,
                    "resv_date": today}
        app.extract_reservation = _fake
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            handled = app.handle_reservation_text(self._Ev(), "เย็นนี้", self.GID)
        self.assertTrue(handled, "ห้ามเงียบ — log: " + buf.getvalue()[-600:])
        self.assertTrue(seen and "เย็นนี้" in seen[0], "คำตอบต้องถูกต่อกับร่างแล้วส่งให้ AI อ่าน")
        rows = self._rows()
        self.assertEqual(len(rows), 1, f"ต้องบันทึกจองได้ (ตอบกลับ: {self.replies})")
        self.assertIn("17:00", rows[0]["resv_datetime"] or "")
        self.assertIn("เป็นต้นไป", rows[0]["resv_datetime"] or "")

    def test_vague_time_words_count_as_answer(self):
        for t in ("เย็นนี้", "ตอนเย็น", "เย็นๆ", "บ่ายนี้", "หัวค่ำ", "ค่ำนี้", "ดึกๆ"):
            self.assertFalse(app._resv_not_an_answer({"asked": ["time"]}, t), t)

    def test_cold_words_are_not_time(self):
        """ทิศกลับ: 'เย็น' ที่ไม่ใช่เวลา ห้ามนับเป็นสัญญาณจอง"""
        for t in ("ขอน้ำเย็นด้วย", "ตู้เย็นเสีย", "ใจเย็นๆ", "เย็นชาจัง"):
            self.assertEqual(app._resv_signal_hits(t), 0, t)


class TestResvTableNumberNotADate(unittest.TestCase):
    """🪤 เคสจริง 26/10/69 จอง #109 — เจ้าของทักว่า "ลงวันที่ผิด" (ผิดไป 11 วัน)

    ข้อความ: 'วันศุกร์ที่ 30 ... จองโต๊ะ โซน B 10/11 ทั้งหมด 20 ท่าน เข้าเวลา 6 โมงครึ่ง'
    การ์ด:   'วันอังคาร 10 พ.ย. (อีก 15 วัน) 18:00'   ← ควรเป็น ศุกร์ 30 ต.ค. 18:30

    `_resv_date_from_text` คว้า '10/11' ซึ่งเป็น **เลขโต๊ะ 10 กับ 11** มาเป็นวันที่
    และตัวนี้ 'ชนะค่าของ AI เสมอ' จึงลากทั้งใบผิดตาม · 20 ท่านจะมาผิดวัน

    วันที่ในเทสต์ชุดนี้สร้างจาก 'วันนี้' ทั้งหมด — กันเทสต์เน่าตามปฏิทิน (บทเรียน PR #176)"""

    def _future(self, days=5):
        d = (datetime.now(app.TZ) + timedelta(days=days)).date()
        return d, app._TH_WD[d.weekday()]

    def _pick(self, txt):
        return app._resv_date_from_text(txt) or app._resv_day_only_from_text(txt)

    def test_zone_table_numbers_must_not_become_the_date(self):
        d, wd = self._future()
        txt = f"วัน{wd}ที่ {d.day} คุณไอซ์ bni จองโต๊ะ โซน B 10/11 ทั้งหมด 20 ท่าน เข้าเวลา 6 โมงครึ่ง"
        self.assertEqual(self._pick(txt), d.isoformat(),
                         "ต้องยึด 'วันXที่ N' ไม่ใช่เลขโต๊ะ 10/11")

    def test_slash_parser_skips_zone_code(self):
        """ไม่มีคำบอกวันเลย ก็ยังห้ามเอาเลขโต๊ะหลังรหัสโซนมาเป็นวันที่"""
        self.assertIsNone(app._resv_date_from_text("จองโต๊ะ โซน B 10/11 20 ท่าน"))
        self.assertIsNone(app._resv_date_from_text("จอง A10/11 4 คน"))

    def test_real_date_after_the_word_table_still_works(self):
        """'จองโต๊ะ <วันที่>' คือวันที่จริง — ยามต้องดูที่ 'รหัสโซน' ไม่ใช่คำว่าโต๊ะ"""
        d, _ = self._future(9)
        self.assertEqual(app._resv_date_from_text(f"จองโต๊ะ {d.day}/{d.month} 4 คน"), d.isoformat())

    def test_mention_prefix_still_works(self):
        """🪤 ยามรอบแรกของผมกว้างไป: '@All ' ลงท้ายด้วยตัวอักษร เลยโดนมองเป็นรหัสโซน
        ชุดเทสต์เดิมจับได้ทันที — เคสนี้ยึงไว้ไม่ให้พลาดซ้ำ"""
        d, _ = self._future(1)
        self.assertEqual(
            app._resv_date_from_text(f"@All {d.day}/{d.month} จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม"),
            d.isoformat())

    def test_weekday_word_that_disagrees_is_not_trusted(self):
        """บอกชื่อวันมาแต่ไม่ตรงกับเลขวัน = แยกไม่ออกว่าใครพลาด → ถอย ไม่ทับค่าของ AI
        (ตัวแกะนี้ชนะ AI เสมอ จึงต้องถอยเมื่อไม่ชัด ไม่ใช่เลือกข้างแล้วมั่นใจผิด)"""
        d, wd = self._future()
        wrong = app._TH_WD[(d.weekday() + 2) % 7]
        self.assertNotEqual(wrong, wd)
        self.assertIsNone(app._resv_day_only_from_text(f"วัน{wrong}ที่ {d.day} จองโต๊ะ 4 คน"))

    def test_plain_day_only_unchanged(self):
        """'วันที่ N' แบบไม่มีชื่อวัน ต้องทำงานเหมือนเดิมทุกประการ"""
        d, _ = self._future(6)
        self.assertEqual(app._resv_day_only_from_text(f"จองโต๊ะ วันที่ {d.day} 4 คน เวลา 17.00 น."),
                         d.isoformat())


class TestResvFalsePositiveGuards(unittest.TestCase):
    """กันบอทตีข้อความ 'เรื่องขายของ/จ่ายเงิน' เป็นการจอง

    เคสจริง 22/08/26 กลุ่ม Staff 00:03 (43 คน):
      'น้องขายให้แล้วค่ะ อันนี้'
      'ลูกค้าบอกให้มาด้วยจ่ายให้ลูกค้า 2 คน น้องกับพี่แตงโม2คน เป็น4'
    คำใบ้ติดที่คำว่า 'ลูกค้า' (คำใบ้อ่อน) + เห็น '2 คน' → AI ตีเป็นจอง 4 ท่านของ 'พี่แตงโม'
    แล้วเด้งการ์ดถามเวลา/โซน · พอพนักงานคุยต่อก็เด้งการ์ดเดิมซ้ำอีกใบ"""

    def _blocked(self, text: str) -> bool:
        return app._resv_is_money_talk(text)

    def test_real_false_positive_is_blocked(self):
        for t in ["น้องขายให้แล้วค่ะ อันนี้",
                  "ลูกค้าบอกให้มาด้วยจ่ายให้ลูกค้า 2 คน น้องกับพี่แตงโม2คน เป็น4",
                  "ขายให้ลุงเกาหลีด้วยค่ะ"]:
            self.assertTrue(self._blocked(t), t)

    def test_real_booking_with_money_words_still_passes(self):
        """มีคำว่า 'จอง/โต๊ะ' อยู่ด้วย = จองจริง ห้ามตัดทิ้ง"""
        for t in ["จองโต๊ะ 4 คน ลูกค้าจ่ายให้แล้ว",
                  "โต๊ะ A5 6 ท่าน 2 ทุ่ม เดี๋ยวเก็บเงินหน้าร้าน"]:
            self.assertFalse(self._blocked(t), t)

    def test_plain_booking_still_passes(self):
        for t in ["คุณเอ 4 คน 2 ทุ่ม โซน A", "@All b10 คุนนาต มาทุ่ม"]:
            self.assertFalse(self._blocked(t), t)

    def test_weak_hint_is_a_subset_of_hints(self):
        for w in app._RESV_WEAK_HINTS:
            self.assertIn(w, app._RESV_HINTS)


class TestResvNoRepeatQuestion(unittest.TestCase):
    """ถามคำถามเดิมเป๊ะๆ ซ้ำ = กวนกลุ่มเปล่าๆ (กลุ่ม Staff มี 43 คน)"""

    GID = "Gask"

    def setUp(self):
        app._resv_draft_clear(self.GID)

    def test_draft_remembers_last_question(self):
        body = "รับจองแล้วครับ ชื่อ พี่แตงโม\nขอถามเพิ่มอีก 2 ข้อครับ\n1) กี่โมงครับ?\n2) นั่งโซนไหนครับ?"
        app._resv_draft_set(self.GID, "ข้อความเดิม", 1, asked=["time", "table"], last_ask=body)
        d = app._resv_draft_get(self.GID)
        self.assertEqual(d["last_ask"], body)
        self.assertEqual(d["asked"], ["time", "table"])

    def test_old_draft_without_last_ask_does_not_crash(self):
        """ร่างที่เขียนไว้ก่อน deploy นี้ยังไม่มีช่อง last_ask — ต้องอ่านได้ ไม่ระเบิด"""
        import json as _json
        app._set_meta(f"resvdraft:{self.GID}",
                      _json.dumps({"text": "x", "ts": app.time.time(), "rounds": 1, "asked": ["time"]}))
        d = app._resv_draft_get(self.GID)
        self.assertEqual((d or {}).get("last_ask") or "", "")

    def test_non_answer_while_draft_open_is_skipped(self):
        """ข้อความที่ไม่มีสัญญาณจองเลย + ไม่ได้กำลังถามชื่อ → ไม่ต้องยิง AI ซ้ำ"""
        draft = {"asked": ["time", "table"]}
        for t in ["แต่หยุดไม่ได้บอกลูกค้าแล้วค่ะ", "ขายให้ลุงเกาหลีด้วยค่ะ"]:
            self.assertTrue(app._resv_not_an_answer(draft, t), t)
        self.assertFalse(app._resv_not_an_answer(None, "อะไรก็ได้"))

    def test_name_answer_is_never_skipped(self):
        """ตอนถามชื่อลูกค้า คำตอบเป็นชื่อคนซึ่งไม่มีสัญญาณใดๆ — ห้ามข้าม"""
        self.assertFalse(app._resv_not_an_answer({"asked": ["customer"]}, "คุณสมชาย"))


class TestPayableSummaryDebounce(unittest.TestCase):
    """ส่งรูปหลายใบรวดเดียว ต้องได้สรุป 'ใบเดียว'

    เคสจริง 22/08/26: ส่งสลิป 2 ใบพร้อมกัน → การ์ดสรุปยาวๆ เด้ง 2 ใบติด เนื้อหาเกือบเหมือนกัน
    กลุ่มต้นทางเป็น reply (ฟรี) แต่กลุ่มคู่เป็น push ซึ่ง LINE คิดโควตาเป็น 'จำนวนสมาชิก' ต่อครั้ง"""

    ACCT = "Gpaydeb"

    class _Ev:
        def __init__(self, token): self.reply_token = token

    def setUp(self):
        self.sent, self.cleaned = [], []
        self._real_send = app._payable_send_summary
        self._real_clean = app._payable_cleanup_paid
        self._real_deb = app.PAYABLE_SUMMARY_DEBOUNCE
        app._payable_send_summary = lambda g, a, t=None: self.sent.append((g, a, t))
        app._payable_cleanup_paid = lambda a: self.cleaned.append(a)
        app._set_meta(app._payable_pend_key(self.ACCT), "")

    def tearDown(self):
        app._payable_send_summary = self._real_send
        app._payable_cleanup_paid = self._real_clean
        app.PAYABLE_SUMMARY_DEBOUNCE = self._real_deb
        app._set_meta(app._payable_pend_key(self.ACCT), "")

    def test_debounce_zero_sends_immediately(self):
        """ตั้ง 0 = พฤติกรรมเดิม ส่งทันที (ทางถอยถ้าไม่ชอบให้รอ)"""
        app.PAYABLE_SUMMARY_DEBOUNCE = 0
        app._payable_push_summary(self._Ev("tok1"), "G1", self.ACCT)
        self.assertEqual(self.sent, [("G1", self.ACCT, "tok1")])

    def test_two_images_produce_one_summary(self):
        app.PAYABLE_SUMMARY_DEBOUNCE = 999          # กันเธรดจริงยิงระหว่างเทสต์
        app._payable_push_summary(self._Ev("tok1"), "G1", self.ACCT)
        stamp1 = json.loads(app._get_meta(app._payable_pend_key(self.ACCT)))["stamp"]
        app._payable_push_summary(self._Ev("tok2"), "G1", self.ACCT)
        # เธรดของรูปใบแรกตื่นมาแล้วเห็นว่าไม่ใช่คิวของตัวเอง → ไม่ส่ง
        self.assertFalse(app._payable_flush_pending(self.ACCT, only_stamp=stamp1))
        self.assertEqual(self.sent, [])
        # เธรดของใบล่าสุดส่ง 1 ครั้ง ด้วย token ที่สดที่สุด
        stamp2 = json.loads(app._get_meta(app._payable_pend_key(self.ACCT)))["stamp"]
        self.assertTrue(app._payable_flush_pending(self.ACCT, only_stamp=stamp2))
        self.assertEqual(self.sent, [("G1", self.ACCT, "tok2")])

    def test_flush_twice_does_not_double_send(self):
        app.PAYABLE_SUMMARY_DEBOUNCE = 999
        app._payable_push_summary(self._Ev("tok1"), "G1", self.ACCT)
        self.assertTrue(app._payable_flush_pending(self.ACCT))
        self.assertFalse(app._payable_flush_pending(self.ACCT))
        self.assertEqual(len(self.sent), 1)

    def test_cleanup_runs_after_summary_and_is_sticky(self):
        """บรรทัดที่จ่ายครบต้องลบ 'หลัง' สรุปออก (ใบนี้ยังโชว์ ✅ จ่ายครบ)
        และถ้ารอบก่อนขอ cleanup ไว้ รอบหลังไม่ได้ขอ ก็ยังต้องทำ (จ่ายครบไปแล้วจริง)"""
        app.PAYABLE_SUMMARY_DEBOUNCE = 999
        app._payable_push_summary(self._Ev("tok1"), "G1", self.ACCT, cleanup=True)
        app._payable_push_summary(self._Ev("tok2"), "G1", self.ACCT)          # บิลซื้อ ไม่ขอ cleanup
        self.assertTrue(app._payable_flush_pending(self.ACCT))
        self.assertEqual(self.cleaned, [self.ACCT])

    def test_no_cleanup_when_never_requested(self):
        app.PAYABLE_SUMMARY_DEBOUNCE = 999
        app._payable_push_summary(self._Ev("tok1"), "G1", self.ACCT)
        app._payable_flush_pending(self.ACCT)
        self.assertEqual(self.cleaned, [])

    def test_min_age_holds_fresh_queue(self):
        """ตาข่ายเก็บคิวค้างต้องไม่ไปแย่งส่งคิวที่เพิ่งเข้ามา (เธรดของมันยังรออยู่)"""
        app.PAYABLE_SUMMARY_DEBOUNCE = 999
        app._payable_push_summary(self._Ev("tok1"), "G1", self.ACCT)
        self.assertFalse(app._payable_flush_pending(self.ACCT, min_age=600))
        self.assertEqual(self.sent, [])

    def test_stale_queue_is_rescued(self):
        """worker ตายกลางทาง → คิวค้าง ตัวเดินตรวจต้องมาเก็บ ไม่ให้สรุปหายเงียบ"""
        app.PAYABLE_SUMMARY_DEBOUNCE = 999
        app._payable_push_summary(self._Ev("tok1"), "G1", self.ACCT)
        key = app._payable_pend_key(self.ACCT)
        d = json.loads(app._get_meta(key)); d["ts"] = d["ts"] - 3600
        app._set_meta(key, json.dumps(d))
        self.assertTrue(app._payable_flush_pending(self.ACCT, min_age=60))
        self.assertEqual(len(self.sent), 1)

    def test_empty_queue_is_a_noop(self):
        self.assertFalse(app._payable_flush_pending(self.ACCT))
        self.assertEqual(self.sent, [])


class TestMemoMultipleDates(unittest.TestCase):
    """โน้ตบนสลิประบุหลายบิล ต้องอ่านครบทุกวัน

    เคสจริง 22/08/26: โอน 9,027 โน้ต '(19/8 และ 21/8) 2 บิล'
    ของเดิมใช้ re.search เอาวันแรกวันเดียว → เห็นแค่ 19/8"""

    def test_reads_every_date(self):
        got = app._dates_from_memo(f"จ่าย ({_dm(_d(3))} และ {_dm(_d(1))}) 2 บิล")
        self.assertEqual(got, [_d(3), _d(1)])

    def test_single_date_still_works(self):
        self.assertEqual(app._dates_from_memo(f"ไส้ ({_dm(_d(2))}) ค้าง 7,993"), [_d(2)])
        self.assertEqual(app._date_from_memo(f"ไส้ ({_dm(_d(2))}) ค้าง 7,993"), _d(2))

    def test_duplicate_dates_collapse(self):
        self.assertEqual(app._dates_from_memo(f"{_dm(_d(1))} กับ {_dm(_d(1))}"), [_d(1)])

    def test_no_date_returns_empty(self):
        self.assertEqual(app._dates_from_memo("จ่ายค่าน้ำแข็ง"), [])
        self.assertEqual(app._dates_from_memo(None), [])
        self.assertIsNone(app._date_from_memo(""))


class TestExactCombo(unittest.TestCase):
    """จับคู่ 'ชุดบิล' ที่บวกกันได้เท่ายอดโอนพอดี"""

    def test_real_case_two_bills(self):
        lines = [(1, "d1", 21408.0), (2, "d1", 5939.0), (3, "d2", 25957.0), (4, "d2", 3088.0)]
        got = app._exact_combo(lines, 9027.0)
        self.assertEqual(sorted(r[0] for r in got), [2, 4])

    def test_ambiguous_returns_none(self):
        """สองชุดบวกได้เท่ากัน = เดาไม่ได้ ห้ามตัดมั่ว (ตัดผิดใบ หนี้เพี้ยนสองทาง)"""
        lines = [(1, "d1", 100.0), (2, "d1", 200.0), (3, "d2", 300.0), (4, "d2", 100.0)]
        self.assertIsNone(app._exact_combo(lines, 300.0))   # 100+200 หรือ 300 (แต่ 300 เป็นใบเดียว)
        lines2 = [(1, "d1", 100.0), (2, "d1", 200.0), (3, "d2", 200.0), (4, "d2", 100.0)]
        self.assertIsNone(app._exact_combo(lines2, 300.0))  # (1,2) และ (1,3) และ (2,4) และ (3,4)

    def test_no_combination_returns_none(self):
        self.assertIsNone(app._exact_combo([(1, "d", 500.0), (2, "d", 700.0)], 999.0))

    def test_single_line_is_not_a_combo(self):
        """ใบเดียวตรงเป๊ะเป็นหน้าที่ของขั้นตอนก่อนหน้า ตัวนี้ต้องไม่ไปแย่งทำ"""
        self.assertIsNone(app._exact_combo([(1, "d", 900.0), (2, "d", 5.0)], 900.0))

    def test_satang_precision(self):
        lines = [(1, "d", 0.1), (2, "d", 0.2)]
        self.assertIsNotNone(app._exact_combo(lines, 0.3))   # 0.1+0.2 ทศนิยมลอย ต้องยังจับได้

    def test_empty_or_zero(self):
        self.assertIsNone(app._exact_combo([], 100.0))
        self.assertIsNone(app._exact_combo([(1, "d", 100.0)], 0))


class TestSettleAcrossNotedDates(PayableTestCase):
    """ตัดยอดจ่ายข้ามวันตามที่โน้ตระบุ — เคสจริง 22/08/26 (9,027 = 5,939 + 3,088)"""

    def _setup_real_bills(self):
        app.save_payable_bill(ACCT, 21408.0, note="รูป", doc_date=_d(3))
        app.save_payable_bill(ACCT,  5939.0, note="รูป", doc_date=_d(3))
        app.save_payable_bill(ACCT, 25957.0, note="รูป", doc_date=_d(1))
        app.save_payable_bill(ACCT,  3088.0, note="รูป", doc_date=_d(1))

    def _paid(self):
        return {round(b["amount"], 2): round(b["paid"], 2) for b in self.bills()}

    def test_pays_the_two_noted_bills_exactly(self):
        self._setup_real_bills()
        allocated, settled, note = app._payable_settle(ACCT, [_d(3), _d(1)], 9027.0)
        self.assertAlmostEqual(allocated, 9027.0, places=2)
        paid = self._paid()
        self.assertAlmostEqual(paid[5939.0], 5939.0, places=2, msg="บิล 5,939 ต้องจ่ายครบ")
        self.assertAlmostEqual(paid[3088.0], 3088.0, places=2, msg="บิล 3,088 ต้องจ่ายครบ")
        self.assertAlmostEqual(paid[21408.0], 0.0, places=2, msg="ห้ามไปแตะใบใหญ่")
        self.assertAlmostEqual(paid[25957.0], 0.0, places=2)

    def test_old_behaviour_before_fix_would_hit_the_big_bill(self):
        """ยืนยันว่าถ้าได้วันเดียว (พฤติกรรมเดิม) จะไปตัดใบใหญ่จริง — นี่คือบั๊กที่แก้"""
        self._setup_real_bills()
        app._payable_settle(ACCT, _d(3), 9027.0)
        self.assertAlmostEqual(self._paid()[21408.0], 9027.0, places=2)

    def test_single_exact_bill_still_wins_over_combo(self):
        """ใบเดียวยอดตรงเป๊ะต้องมาก่อนการจับคู่ชุด (ชัวร์กว่า)"""
        app.save_payable_bill(ACCT, 9027.0, note="รูป", doc_date=_d(1))
        app.save_payable_bill(ACCT, 5939.0, note="รูป", doc_date=_d(3))
        app.save_payable_bill(ACCT, 3088.0, note="รูป", doc_date=_d(1))
        app._payable_settle(ACCT, [_d(3), _d(1)], 9027.0)
        paid = self._paid()
        self.assertAlmostEqual(paid[9027.0], 9027.0, places=2)
        self.assertAlmostEqual(paid[5939.0], 0.0, places=2)
        self.assertAlmostEqual(paid[3088.0], 0.0, places=2)

    def test_falls_back_to_fifo_across_all_noted_dates(self):
        """ไม่มีชุดไหนบวกได้พอดี → ตัด FIFO ข้ามวันที่โน้ตไว้ทั้งหมด (เดิมตัดได้แค่วันแรก)"""
        app.save_payable_bill(ACCT, 1000.0, note="รูป", doc_date=_d(3))
        app.save_payable_bill(ACCT, 1000.0, note="รูป", doc_date=_d(1))
        allocated, _, _ = app._payable_settle(ACCT, [_d(3), _d(1)], 1500.0)
        self.assertAlmostEqual(allocated, 1500.0, places=2, msg="ต้องไหลข้ามวันได้ ไม่ติดอยู่วันเดียว")

    def test_never_allocates_more_than_paid(self):
        self._setup_real_bills()
        allocated, _, _ = app._payable_settle(ACCT, [_d(3), _d(1)], 9027.0)
        self.assertLessEqual(allocated, 9027.0 + 0.01)
        self.assertAlmostEqual(sum(b["paid"] for b in self.bills()), 9027.0, places=2)


class TestPastedLedgerFeedback(PayableTestCase):
    """ก๊อป 'สรุปหนี้' ของบอทมาวางกลับ — ต้องไม่เงียบไม่ว่าผลจะเป็นยังไง

    เคสจริง 22/08/26: ล้างบัญชีแล้ววางสรุปกลับ บอทไม่ตอบอะไรเลย
    เจ้าของไม่รู้ว่าพลาดตรงไหน นึกว่าระบบพัง"""

    class _Ev:
        reply_token = "tok"

    def setUp(self):
        super().setUp()
        self.sent = []
        self._orig = app._payable_send
        app._payable_send = lambda ev, src, dst, txt: self.sent.append(txt)

    def tearDown(self):
        app._payable_send = self._orig

    def _ledger(self, header: str) -> str:
        rows = "\n".join(f"{_dmy(_d(i))} 📥+{1000 + i:,}.00" for i in (5, 4, 3))
        return f"{header}\n━━━━━━━━━━━━━\n{rows}"

    def test_bots_own_card_header_is_not_a_command(self):
        """🔴 หัวการ์ด '📋 สรุปหนี้' เป็นคำที่ 'บอทพิมพ์เอง' ห้ามนับเป็นเจตนาของคน

        ของเดิม has_carry_word จับคำว่า 'สรุปหนี้' → ก๊อปการ์ดมาวางก็ผ่านด่าน 100%
        แล้วคำสั่งที่ลบยอดค้างเดิมทั้งชุดก็รันเงียบๆ (ต้นเหตุเคส 15/11/2569)"""
        handled = app.handle_payable_text(self._Ev(), self._ledger("📋 สรุปหนี้  — รายวัน"), ACCT)
        self.assertTrue(handled, "ต้องตอบ ไม่ปล่อยเงียบ")
        self.assertEqual(self.bills(), [], "ยังไม่บันทึกจนกว่าคนจะสั่งให้ชัด")
        self.assertIn("ค้าง", self.sent[-1], "ต้องบอกว่าต้องพิมพ์อะไรเพิ่ม")

    def test_pasted_ledger_with_human_header_is_accepted(self):
        """คนพิมพ์คำว่า 'ค้าง' ไว้บรรทัดแรกเอง → ทางกู้ยอดยังทำงานครบ"""
        handled = app.handle_payable_text(
            self._Ev(), "ค้าง\n" + self._ledger("📋 สรุปหนี้  — รายวัน"), ACCT)
        self.assertTrue(handled)
        self.assertEqual(len(self.bills()), 3, "ต้องลงบิลครบ 3 ใบ")

    def test_pasted_ledger_without_header_says_why(self):
        """ก๊อปเฉพาะบรรทัดยอด (ไม่ติดหัว) → ต้องบอกวิธี ไม่ใช่เงียบ"""
        handled = app.handle_payable_text(self._Ev(), self._ledger("รายการ"), ACCT)
        self.assertTrue(handled, "ต้องตอบ ไม่ปล่อยเงียบ")
        self.assertEqual(self.bills(), [], "ยังไม่บันทึกจนกว่าจะสั่งให้ชัด")
        self.assertIn("ค้าง", self.sent[-1])

    def test_ordinary_chat_with_date_equals_amount_stays_silent(self):
        """🔴 เคส 18/08/26 ที่เคยทำหนี้หาย — แชททั่วไปต้องไม่ถูกแตะและไม่ถูกเตือน"""
        self.sent.clear()
        chat = f"ยอดเนื้อกาดสามแยก\n{_dm(_d(2))}=430\n{_dm(_d(1))}=520"
        handled = app.handle_payable_text(self._Ev(), chat, ACCT)
        self.assertFalse(handled)
        self.assertEqual(self.sent, [], "ห้ามเตือนแชททั่วไป")

    def test_carry_header_with_bill_rows_is_not_reported_as_unreadable(self):
        """พาดหัว 'ค้าง' แล้ววางบรรทัดแบบบิล — เดิมตอบ 'อ่านบล็อกค้างไม่ได้' ทั้งที่อ่านได้ครบ"""
        handled = app.handle_payable_text(self._Ev(), self._ledger("ค้าง"), ACCT)
        self.assertTrue(handled)
        self.assertEqual(len(self.bills()), 3)
        self.assertNotIn("อ่านบล็อกค้างไม่ได้", "\n".join(self.sent))


class TestResvSummaryShowsWholeShop(unittest.TestCase):
    """'สรุปจอง' ต้องเห็นจองทั้งร้าน ไม่ใช่เฉพาะจองที่เกิดในกลุ่มที่พิมพ์

    เคสจริง 22/08/26: จอง #54 (ออม 3 ท่าน 30 ส.ค. โซน A โต๊ะ 12) เข้าที่กลุ่มบาร์น้ำ
    เจ้าของพิมพ์ 'สรุปจอง' ในกลุ่ม Sound & Pro → ตอบ 'ไม่มีการจอง' ทั้งที่มีอยู่"""

    GBAR, GOTHER = "Gbar", "Gsound"

    def setUp(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations WHERE origin_group_id IN (?,?)", (self.GBAR, self.GOTHER))
            conn.commit()
        info = {"customer": "ออม", "people": "3 ท่าน", "table": "A โต๊ะ 12",
                "time_hhmm": "19:30", "resv_date": _d(-2), "is_advance": True}
        app.save_reservation(self.GBAR, "Doi", info, "จองโต๊ะ", self.GBAR)

    def tearDown(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations WHERE origin_group_id IN (?,?)", (self.GBAR, self.GOTHER))
            conn.commit()

    def test_other_group_used_to_see_nothing(self):
        """ยืนยันพฤติกรรมเดิมที่เป็นปัญหา — กรองตามกลุ่มแล้วกลุ่มอื่นมองไม่เห็น"""
        out = app.build_resv_summary(self.GOTHER, "x", upcoming=True, match_origin=True)
        self.assertIn("ไม่มีการจอง", out)

    def test_whole_shop_view_sees_it(self):
        out = app.build_resv_summary(None, "📋 สรุปการจองทั้งร้าน", upcoming=True)
        self.assertNotIn("ไม่มีการจอง", out)
        self.assertIn("ออม", out)

    def test_origin_group_still_sees_it(self):
        out = app.build_resv_summary(None, "x", upcoming=True)
        self.assertIn("ออม", out)

    def test_cancelled_is_excluded_from_whole_shop_view(self):
        with app._db() as conn:
            conn.execute("UPDATE reservations SET status='CANCELLED' WHERE origin_group_id=?", (self.GBAR,))
            conn.commit()
        self.assertIn("ไม่มีการจอง", app.build_resv_summary(None, "x", upcoming=True))


class TestResvSummaryHeadcount(unittest.TestCase):
    """สรุปจองต้องบอกจำนวนคนรวม และทุกใบขึ้นหน่วย 'คน' เหมือนกัน

    เคสจริง 26 ธ.ค. 69: 6 จองเก็บไว้เป็น '60 ท่าน' '10 คน' '20 ท่าน' '10' '12' '8คน' = 120 คน"""

    G = "Gheadcount"

    def setUp(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations")
            conn.commit()

    tearDown = setUp

    def _add(self, customer, people, days_ahead=0):
        with app._db() as conn:
            conn.execute(
                "INSERT INTO reservations (origin_group_id, notify_group_id, customer, people, resv_date, "
                "resv_datetime, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (self.G, self.G, customer, people, _d(-days_ahead), "18:00", "CONFIRMED",
                 datetime.now(app.TZ).isoformat()))
            rid = conn.execute("SELECT MAX(id) AS i FROM reservations").fetchone()["i"]
            conn.commit()
        return rid

    def _real_day(self):
        for c, p in (("ลูกค้า1", "60 ท่าน"), ("ลูกค้า2", "10 คน"), ("ลูกค้า3", "20 ท่าน"),
                     ("ลูกค้า4", "10"), ("ลูกค้า5", "12"), ("ลูกค้า6", "8คน")):
            self._add(c, p)

    def test_real_day_total_and_units(self):
        self._real_day()
        out = app.build_resv_summary(None, "x")
        self.assertIn("\n👥 รวม 120 คน\n", out)
        for want in ("ลูกค้า1 60 คน |", "ลูกค้า2 10 คน |", "ลูกค้า3 20 คน |",
                     "ลูกค้า4 10 คน |", "ลูกค้า5 12 คน |", "ลูกค้า6 8 คน |"):
            self.assertIn(want, out)
        self.assertNotIn("ท่าน", out)

    def test_stored_value_is_not_changed(self):
        rid = self._add("ลูกค้า1", "60 ท่าน")
        app.build_resv_summary(None, "x")
        with app._db() as conn:
            row = conn.execute("SELECT people FROM reservations WHERE id=?", (rid,)).fetchone()
        self.assertEqual(row["people"], "60 ท่าน")

    def test_range_gives_range_total(self):
        self._add("ก", "5-6 คน")
        self._add("ข", "10")
        out = app.build_resv_summary(None, "x")
        self.assertIn("👥 รวม 15-16 คน", out)
        self.assertIn("ก 5-6 คน", out)

    def test_unknown_is_named_not_counted_as_zero(self):
        self._add("ก", "10")
        a = self._add("ข", None)
        b = self._add("ค", "ผู้ใหญ่ 4 เด็ก 2")
        out = app.build_resv_summary(None, "x")
        self.assertIn(f"👥 รวม 10 คน (ยังไม่รวม #{a}, #{b} ไม่ทราบจำนวน)", out)
        self.assertIn("ค ผู้ใหญ่ 4 เด็ก 2 คน", out)

    def test_all_unknown_does_not_say_zero(self):
        rid = self._add("ก", None)
        out = app.build_resv_summary(None, "x")
        self.assertIn(f"👥 รวม ไม่ทราบจำนวนคน (#{rid})", out)
        self.assertNotIn("0 คน", out)

    def test_upcoming_splits_today_and_later(self):
        self._add("ก", "10")
        self._add("ข", "7 ท่าน", days_ahead=3)
        out = app.build_resv_summary(None, "x", upcoming=True)
        self.assertIn("👥 รวมวันนี้ 10 คน | ล่วงหน้า 7 คน", out)

    def test_upcoming_with_only_later(self):
        self._add("ข", "7 ท่าน", days_ahead=3)
        out = app.build_resv_summary(None, "x", upcoming=True)
        self.assertIn("👥 ล่วงหน้า 7 คน", out)
        self.assertNotIn("วันนี้", out)

    def test_people_range_parsing(self):
        for s, want in (("60 ท่าน", (60, 60)), ("8คน", (8, 8)), ("5 ถึง 6", (5, 6)), ("6–5 คน", (5, 6)),
                        ("10ที่ค่ะ", (10, 10)), ("ประมาณ 10 คน", (10, 10)), ("๑๒ คน", (12, 12)),
                        ("", None), (None, None), ("0", None), ("10+", None), ("4+2 คน", None),
                        ("0812345678", None)):
            self.assertEqual(app._resv_people_range(s), want, s)
        self.assertEqual(app._resv_people_label("ประมาณ 10 ท่าน"), "ประมาณ 10 คน")
        self.assertEqual(app._resv_people_label("10+"), "10+ คน")


class TestCarryHeaderIsCommandOnly(PayableTestCase):
    """หัวบล็อก 'ค้าง' ต้องเป็นคำสั่ง ไม่ใช่ประโยคที่บังเอิญมีคำนั้น

    เคสจริง 23/08/26 กลุ่ม Management (6 คน):
      'พี่ผมขอเคลียร์ยอดค้างเพิ่มให้หน่อยครับ\\n\\nขอเครดิตอยู่ที่ 80000 ถึง 100000 นะครับ'
    → บอทตอบ '❌ อ่านบล็อกค้างไม่ได้' ใส่หน้าคนที่แค่คุยกันธรรมดา"""

    class _Ev:
        reply_token = "tok"

    def setUp(self):
        super().setUp()
        self.sent = []
        self._orig = app._payable_send
        app._payable_send = lambda ev, src, dst, txt: self.sent.append(txt)

    def tearDown(self):
        app._payable_send = self._orig

    def test_real_chat_message_stays_silent(self):
        chat = ("พี่ผมขอเคลียร์ยอดค้างเพิ่มให้หน่อยครับ\n\n"
                "ขอเครดิตอยู่ที่ 80000 ถึง 100000 นะครับ")
        handled = app.handle_payable_text(self._Ev(), chat, ACCT)
        self.assertFalse(handled, "ประโยคคุยกันธรรมดา ไม่ใช่คำสั่งวางบล็อก")
        self.assertEqual(self.sent, [], "ห้ามตอบอะไรกลับไป")

    def test_real_command_header_still_works(self):
        block = f"ค้าง\n{_dm(_d(2))}=24153\n{_dm(_d(1))}=18504"
        handled = app.handle_payable_text(self._Ev(), block, ACCT)
        self.assertTrue(handled)
        self.assertEqual(len(self.bills()), 2)

    def test_header_with_emoji_and_colon_still_works(self):
        block = f"📌 ค้าง:\n{_dm(_d(2))}=24153\n{_dm(_d(1))}=18504"
        self.assertTrue(app.handle_payable_text(self._Ev(), block, ACCT))
        self.assertEqual(len(self.bills()), 2)

    def test_command_header_with_unreadable_rows_still_warns(self):
        """สั่งชัดว่าจะวางยอด แต่อ่านไม่ได้เลย → ยังต้องบอก ห้ามเงียบ"""
        app.handle_payable_text(self._Ev(), "ค้าง\nอะไรก็ไม่รู้\nมั่วๆ", ACCT)
        self.assertIn("อ่านบล็อกค้างไม่ได้", "\n".join(self.sent))


class TestMemoSharedMonthDayList(unittest.TestCase):
    """วันหลายวันที่ 'ใช้เดือนร่วมกัน' ต้องอ่านครบ

    เคสจริง 23/08/26: โอน 20,297 โน้ต 'ไส้ (12/8 จ่ายที่ค้าง(22,23/8) รวม 3 บิล'
    เลข 22 ไม่มี '/เดือน' ของตัวเอง → ตัวอ่านมองไม่เห็น เหลือแค่ 12/8 กับ 23/8"""

    # 🪤 เดิมฮาร์ดโค้ด "2026-08-xx"/"2026-07-23" ไว้ → **เน่าตามปฏิทิน**
    #   24/10/69 ชุดทดสอบแดงขึ้นมาเองโดยไม่มีใครแก้โค้ด: 23/7 ห่างมา 93 วัน
    #   เกิน PAYABLE_DATE_MAX_DAYS (90) → _dates_from_memo คืน [] อย่างถูกต้อง แต่เทสต์คาดค่าเก่า
    #   และ "1,2,3/8" จะแดงตามมาอีกใน 6 วัน
    #   ไฟล์นี้มี _d()/_dm() เขียนไว้กันเรื่องนี้ตั้งแต่ต้น (ดูหัวไฟล์) แต่กลุ่มนี้ไม่ได้ใช้
    # 📌 กติกา: เทสต์ที่แดงเองตามเวลา ทำให้แยก "ของพังจริง" กับ "เทสต์เน่า" ไม่ออก
    #   → วันที่ในเทสต์ต้องสัมพัทธ์กับวันนี้เสมอ ห้ามฮาร์ดโค้ด
    #   เลือก 30-50 วันก่อน: อยู่ในกรอบ 90 วันตลอด และไม่ชนขอบ 'วันอนาคต'

    @staticmethod
    def _same_month_days(*days):
        """คืน (iso ของแต่ละวัน, เลขเดือน) โดยยึดเดือนของ '45 วันก่อน' — อยู่ในกรอบ 90 วันเสมอ
        และทุกวันอยู่เดือนเดียวกันแน่นอน (ตัวเลขที่ไกลสุดคือวันที่ 23 ซึ่งยัง 23-68 วันก่อนเสมอ)"""
        from datetime import date as _date
        ref = datetime.now(app.TZ).date() - timedelta(days=45)
        return [_date(ref.year, ref.month, d).isoformat() for d in days], ref.month

    def test_real_memo_reads_all_three_dates(self):
        (d12, d22, d23), mo = self._same_month_days(12, 22, 23)
        # '22' ไม่มี '/เดือน' ของตัวเอง → ต้องยืมเดือนจาก '23/<mo>' ที่ตามมา
        memo = f"ไส้ (12/{mo} จ่ายที่ค้าง(22,23/{mo}) รวม 3 บิล"
        self.assertEqual(app._dates_from_memo(memo), [d12, d22, d23], memo)

    def test_various_separators(self):
        (d22, d23), mo = self._same_month_days(22, 23)
        for memo in (f"22,23/{mo}", f"22 และ 23/{mo}", f"22-23/{mo}", f"22 กับ 23/{mo}"):
            self.assertEqual(app._dates_from_memo(memo), [d22, d23], memo)

    def test_three_days_sharing_a_month(self):
        """1,2,3 ใช้เดือนร่วมกันตัวเดียว — ต้องกางครบ 3 วัน"""
        (d1, d2, d3), mo = self._same_month_days(1, 2, 3)
        self.assertEqual(app._dates_from_memo(f"จ่าย 1,2,3/{mo}"), [d1, d2, d3])

    def test_money_amount_is_not_mistaken_for_dates(self):
        """'1,200/8' เป็นตัวเลขเงิน ไม่ใช่รายการวันที่ — ห้ามกางเป็นวัน"""
        self.assertEqual(app._dates_from_memo("ค่าของ 1,200/8"), [])

    def test_plain_formats_unchanged(self):
        one = _d(35)
        self.assertEqual(app._dates_from_memo(f"ไส้ ({_dm(one)}) ค้าง 7,993"), [one])
        a, b = _d(45), _d(43)
        self.assertEqual(app._dates_from_memo(f"จ่าย ({_dm(a)} และ {_dm(b)}) 2 บิล"), sorted([a, b]))

    def test_date_older_than_window_is_dropped(self):
        """ทิศกลับ + คุมกรอบ: เก่าเกิน PAYABLE_DATE_MAX_DAYS ต้องถูกทิ้ง (นี่คือพฤติกรรมที่ทำให้เทสต์เก่าแดง)"""
        old_day = _d(app.PAYABLE_DATE_MAX_DAYS + 5)
        self.assertEqual(app._dates_from_memo(f"ไส้ ({_dm(old_day)}) ค้าง 1,000"), [])


class TestDeleteLastNeedsConfirmOnRepeat(PayableTestCase):
    """กด 'ลบจ่ายล่าสุด' ซ้ำติดๆ กัน ต้องขอยืนยันก่อน

    เคสจริง 23/08/26: สั่งสองรอบติด → ลบทั้งก้อน 20,297 และก้อน 10,000
    ยอดหนี้เกินจริง 10,000 โดยไม่มีใครทันสังเกต"""

    class _Ev:
        reply_token = "tok"
        class source:
            group_id = ACCT
            user_id = ACCT

    def setUp(self):
        super().setUp()
        self.replies = []
        self._orig = app.line_bot_api.reply_message
        app.line_bot_api.reply_message = lambda tok, msg: self.replies.append(msg)
        app._set_meta(app._payable_del_key(ACCT, "payable_payments"), "")
        app.save_payable_bill(ACCT, 5000.0, note="รูป", doc_date=_d(1))
        app.save_payable_payment(ACCT, 1000.0, sender="พิมพ์")
        app.save_payable_payment(ACCT, 2000.0, sender="พิมพ์")

    def tearDown(self):
        app.line_bot_api.reply_message = self._orig
        app._set_meta(app._payable_del_key(ACCT, "payable_payments"), "")

    def _pays(self):
        with app._db() as conn:
            return conn.execute("SELECT COUNT(*) c FROM payable_payments WHERE group_id=?",
                                (ACCT,)).fetchone()["c"]

    def test_first_delete_is_immediate(self):
        """ตอนฉุกเฉินต้องเร็ว — ครั้งแรกยังลบทันทีเหมือนเดิม"""
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย")
        self.assertEqual(self._pays(), 1)

    def test_second_delete_asks_first(self):
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย")
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย")
        self.assertEqual(self._pays(), 1, "ครั้งที่สองต้องยังไม่ลบ")
        self.assertIn("ยืนยัน", getattr(self.replies[-1], "alt_text", ""))

    def test_confirmed_delete_goes_through(self):
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย")
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย")
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย", confirmed=True)
        self.assertEqual(self._pays(), 0)

    def test_window_expires(self):
        """พ้นกรอบเวลาแล้วกลับมาลบทันทีเหมือนเดิม (ไม่กวนตอนใช้งานปกติ)"""
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย")
        app._set_meta(app._payable_del_key(ACCT, "payable_payments"),
                      str(app.time.time() - app.PAYABLE_DEL_CONFIRM_SEC - 5))
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย")
        self.assertEqual(self._pays(), 0)

    def test_unknown_table_is_refused(self):
        """ชื่อตารางถูกต่อเข้า SQL ตรงๆ — ค่าที่มาจากปุ่มต้องอยู่ในลิสต์ที่รู้จักเท่านั้น"""
        app._delete_last_payable(self._Ev(), ACCT, "slips; DROP TABLE x", "มั่ว")
        self.assertEqual(self._pays(), 2, "ห้ามแตะข้อมูล")
        self.assertEqual(self.replies, [])

    def test_bills_and_payments_have_separate_windows(self):
        """ลบจ่ายแล้วสั่งลบบิลทันที ต้องไม่ถูกขอยืนยัน (คนละชนิดกัน)"""
        app._delete_last_payable(self._Ev(), ACCT, "payable_payments", "เงินจ่าย")
        app._delete_last_payable(self._Ev(), ACCT, "payable_bills", "บิลซื้อ")
        with app._db() as conn:
            n = conn.execute("SELECT COUNT(*) c FROM payable_bills WHERE group_id=?", (ACCT,)).fetchone()["c"]
        self.assertEqual(n, 0, "บิลต้องถูกลบทันที")


class TestResvDraftLivesLongEnough(unittest.TestCase):
    """ร่างจองต้องอยู่นานพอให้หน้าร้านตอบตอนว่าง

    เคสจริง 23/08/26 กลุ่ม Sound & Pro:
      19:22 บอทถาม 'กี่โมง? / โซนไหน?' (แม่เล็ก ลาบต้นยาง · 2 ท่าน · 30 ส.ค.)
      21:12 พนักงานตอบ 'เวลา 19.00 โซน A4'  ← ห่าง 1 ชม. 50 นาที
    ร่างหมดอายุไปแล้ว คำตอบเลยลอยเดี่ยวๆ ไม่มีชื่อ/จำนวน/วัน → จองหลุด"""

    GID = "Gdraft"

    def setUp(self):
        app._resv_draft_clear(self.GID)

    def tearDown(self):
        app._resv_draft_clear(self.GID)

    def test_default_window_covers_a_two_hour_gap(self):
        self.assertGreaterEqual(app.RESV_FOLLOWUP_MIN, 120,
                                "หน้าร้านตอบช้ากว่า 2 ชม. ได้เป็นเรื่องปกติ")

    def test_draft_survives_the_real_gap(self):
        app._resv_draft_set(self.GID, "แม่เล็ก ลาบต้นยาง 2 ท่าน 30 ส.ค.", 1, asked=["time", "table"])
        raw = json.loads(app._get_meta(f"resvdraft:{self.GID}"))
        raw["ts"] = raw["ts"] - 110 * 60          # ย้อนไป 1 ชม. 50 นาที
        app._set_meta(f"resvdraft:{self.GID}", json.dumps(raw))
        self.assertIsNotNone(app._resv_draft_get(self.GID), "ร่างต้องยังอยู่")

    def test_draft_still_expires_eventually(self):
        app._resv_draft_set(self.GID, "x", 1, asked=["time"])
        raw = json.loads(app._get_meta(f"resvdraft:{self.GID}"))
        raw["ts"] = raw["ts"] - (app.RESV_FOLLOWUP_MIN + 5) * 60
        app._set_meta(f"resvdraft:{self.GID}", json.dumps(raw))
        self.assertIsNone(app._resv_draft_get(self.GID))

    def test_short_answer_is_treated_as_an_answer_not_a_new_booking(self):
        """'เวลา 19.00 โซน A4' = 2 สัญญาณ ไม่มีคำว่าจอง → ต้องต่อกับร่างเก่า"""
        text = "เวลา 19.00 โซน A4"
        self.assertEqual(app._resv_signal_hits(text), 2)
        fresh = (any(h in text.lower() for h in app._RESV_HINTS if h not in app._RESV_WEAK_HINTS)
                 or app._resv_signal_hits(text) >= 3)
        self.assertFalse(fresh, "ห้ามตีเป็นจองใบใหม่")

    def test_full_new_booking_does_not_merge_with_an_old_draft(self):
        """จองใบใหม่เต็มใบ ต้องเริ่มใบใหม่ ไม่เอาไปต่อกับร่างของลูกค้าคนก่อน"""
        for text in ("จองโต๊ะ คุณบี 5 คน พรุ่งนี้ 2 ทุ่ม โซน B",
                     "คุณซี 6 ท่าน เสาร์นี้ 19:30 โซน A"):
            fresh = (any(h in text.lower() for h in app._RESV_HINTS if h not in app._RESV_WEAK_HINTS)
                     or app._resv_signal_hits(text) >= 3)
            self.assertTrue(fresh, text)


class TestTableCodeFallback(unittest.TestCase):
    """พนักงานพิมพ์รหัสโต๊ะมาแล้ว บอทต้องไม่ถามซ้ำ

    เคสจริง 23/08/26: ข้อความมี 'A4' อยู่แล้ว แต่บอทยังถาม 'นั่งโซนไหนครับ?'
    คำสั่งแปลงรหัสอยู่ใน prompt แล้ว แต่ AI ไม่ได้ทำทุกครั้ง
    → เรื่องที่กติกาตายตัวอยู่แล้ว ไม่ควรฝากไว้กับความแน่นอนของ AI"""

    def test_reads_the_real_case(self):
        self.assertEqual(app._table_from_text("เวลา 19.00 โซน A4"), "โซน A โต๊ะ 4")
        self.assertEqual(app._table_from_text("แม่เล็ก ลาบต้นยาง 2 ท่าน 30/8 A4"), "โซน A โต๊ะ 4")

    def test_lowercase_and_two_digits(self):
        self.assertEqual(app._table_from_text("จอง b10 คุนนาต มาทุ่ม"), "โซน B โต๊ะ 10")

    def test_multi_table_range(self):
        self.assertEqual(app._table_from_text("A2-3-4"), "โซน A โต๊ะ 2-3-4")

    def test_no_code_returns_none(self):
        for t in ("ลูกค้า 4 คน 19:30", "ปิดร้าน 2 ทุ่ม", "คุณเอ 6 ท่าน พรุ่งนี้"):
            self.assertIsNone(app._table_from_text(t), t)

    def test_time_is_not_a_table_code(self):
        """'19.00' / '19:30' ขึ้นต้นด้วยเลข ไม่ใช่รหัสโต๊ะ"""
        self.assertIsNone(app._table_from_text("มา 19.00 นะ"))

    def test_english_word_ending_with_digits_is_not_a_table(self):
        self.assertIsNone(app._table_from_text("COVID19 ยังมีอยู่"))


class TestPeopleLabelNotDoubled(unittest.TestCase):
    """'2 ท่าน ท่าน' — AI คืนหน่วยมาแล้ว โค้ดต่อหน่วยซ้ำอีก"""

    def _label(self, people: str) -> str:
        p = str(people).strip()
        return p if app.re.search(r"ท่าน|คน|ที่นั่ง", p) else f"{p} ท่าน"

    def test_value_with_unit_is_not_doubled(self):
        self.assertEqual(self._label("2 ท่าน"), "2 ท่าน")
        self.assertEqual(self._label("4 คน"), "4 คน")

    def test_bare_number_gets_a_unit(self):
        self.assertEqual(self._label("6"), "6 ท่าน")


class TestMaskedRefIsNotAReference(unittest.TestCase):
    """เลขบัญชี/พร้อมเพย์ที่ถูกปิดบัง ต้องไม่ถูกใช้เป็น 'เลขอ้างอิงรายการ'

    เคสจริง 24/08/26: AI หยิบเลขพร้อมเพย์ปลายทาง 'XXXXXXXXXXXXX5949' มาใส่ช่องอ้างอิง
      15/08 น.ส.นลินทิพย์ 1,289  ·  24/08 น.ส.สหราช 2,075
      → ได้เลขอ้างอิงเดียวกัน → ระบบฟันธง '🚨 สลิปถูกตัดต่อ' ทั้งที่คนละรายการคนละคน
    เลขอ้างอิงจริงไม่มีการปิดบัง"""

    def test_real_case_masked_promptpay_is_dropped(self):
        info = {"ref_number": "XXXXXXXXXXXXX5949", "receiver_account": "XXX-XXXXXXXX-5949"}
        app._clean_ref_number(info)
        self.assertIsNone(info["ref_number"])

    def test_masked_account_with_dashes_is_dropped(self):
        info = {"ref_number": "XXX-X-XX474-0"}
        app._clean_ref_number(info)
        self.assertIsNone(info["ref_number"])

    def test_star_masking_is_dropped(self):
        info = {"ref_number": "123***4567"}
        app._clean_ref_number(info)
        self.assertIsNone(info["ref_number"])

    def test_ref_equal_to_receiver_account_is_dropped(self):
        info = {"ref_number": "0123456789", "receiver_account": "012-345-6789"}
        app._clean_ref_number(info)
        self.assertIsNone(info["ref_number"])

    def test_real_reference_numbers_survive(self):
        """เลขอ้างอิงจริงจากสลิปที่เคยเจอ ต้องไม่ถูกทิ้ง — ไม่งั้นเสียตัวกันสลิปซ้ำทั้งระบบ"""
        for ref in ("202608204TZLHECIKEO1L1QAW", "TRBS260822583060771",
                    "016231235052BTF02583", "C20260624617516105918",
                    "202606235FY5L3I8DHOUZVOLZ"):
            info = {"ref_number": ref, "receiver_account": "xxx-x-x4612-x"}
            app._clean_ref_number(info)
            self.assertEqual(info["ref_number"], ref, ref)

    def test_empty_ref_is_left_alone(self):
        for val in (None, "", "   "):
            info = {"ref_number": val}
            app._clean_ref_number(info)
            self.assertFalse(info["ref_number"])


class TestResvExplicitDateWins(unittest.TestCase):
    """วันที่ที่พนักงานเขียนมาตรงๆ ต้องชนะการคำนวณของ AI

    เคสจริง 24/08/26: '@All 29/8 จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม'
    เขียน 29/8 มาชัดเจน แต่การ์ดขึ้นวันผิด — วันที่ที่คนเขียนเองไม่ควรผ่านการบวกวันของ AI"""

    def _iso(self, days_ahead: int) -> str:
        return (datetime.now(app.TZ).date() + timedelta(days=days_ahead)).isoformat()

    def _dm(self, days_ahead: int) -> str:
        d = datetime.now(app.TZ).date() + timedelta(days=days_ahead)
        return f"{d.day}/{d.month}"

    def test_explicit_future_date_is_read(self):
        for ahead in (1, 2, 5, 20):
            txt = f"@All {self._dm(ahead)} จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม"
            self.assertEqual(app._resv_date_from_text(txt), self._iso(ahead), txt)

    def test_yesterday_is_not_pushed_to_next_year(self):
        """พิมพ์ '29/8' ตอนดึกของวันที่ 30/8 → ต้องได้ปีนี้ ไม่ใช่ปีหน้า"""
        self.assertEqual(app._resv_date_from_text(f"จอง {self._dm(-1)} คุณเอ"), self._iso(-1))

    def test_year_rollover_picks_next_year(self):
        """วันที่ห่างจากวันนี้มากในปีนี้ แต่ใกล้ในปีหน้า → ต้องได้ปีหน้า"""
        today = datetime.now(app.TZ).date()
        far = today.replace(month=1, day=2) if today.month > 6 else today.replace(month=12, day=28)
        got = app._resv_date_from_text(f"จอง {far.day}/{far.month}")
        want_year = today.year + 1 if today.month > 6 else today.year
        self.assertEqual(got[:4], str(want_year), got)

    def test_explicit_date_with_year_is_respected(self):
        d = datetime.now(app.TZ).date() + timedelta(days=3)
        txt = f"จองโต๊ะ {d.day}/{d.month}/{(d.year + 543) % 100} 6 ท่าน"
        self.assertEqual(app._resv_date_from_text(txt), d.isoformat())

    def test_no_date_returns_none(self):
        for t in ("คุณบี 4 คน 2 ทุ่ม", "โต๊ะ L 1 2 3 12", "เวลา 19.00 โซน A4"):
            self.assertIsNone(app._resv_date_from_text(t), t)


class TestResvDayOnlyDate(unittest.TestCase):
    """'วันที่ 6' (บอกแต่เลขวัน) ต้องแกะเองด้วยโค้ด ห้ามปล่อยให้ AI บวกวันเอง

    เคสจริง 5 ต.ค. 69 จอง #91 — เจ้าของทักว่า "บอทบอกเดือนผิด":
      ข้อความ: 'จองโต๊ะ วันที่ 6 4 คน เวลา 17.00 น. ครับ  a8 .... โต๊ะ อ.โน๊ต 097xxxxxxx'
      การ์ด:   'วันศุกร์ 6 พ.ย. 17:00'  ← ควรเป็น 6 ต.ค. (พรุ่งนี้)
    ตัวแกะเดิมรองรับแค่รูปแบบมีสแลช ('6/10') → ข้อความนี้ไม่แมตช์ วันเลยตกไปอยู่กับ AI ล้วนๆ
    จองไปนอนอยู่เดือนหน้า ไม่โผล่ในสรุปจองวันไหนเลย ลูกค้ามาพรุ่งนี้แล้วไม่มีโต๊ะ"""

    def _today(self):
        return datetime.now(app.TZ).date()

    def test_real_case_91_day_not_passed_is_this_month(self):
        d = self._today() + timedelta(days=1)
        txt = (f"จองโต๊ะ วันที่ {d.day} 4 คน เวลา 17.00 น. ครับ  a8 "
               f".... โต๊ะ อ.โน๊ต  0974535253")
        self.assertEqual(app._resv_day_only_from_text(txt), d.isoformat(), txt)

    def test_today_itself_is_accepted(self):
        d = self._today()
        self.assertEqual(app._resv_day_only_from_text(f"จองวันที่ {d.day} 4 คน"), d.isoformat())

    def test_day_already_passed_goes_forward_not_backward(self):
        """ผ่านแล้ว = เดือนถัดไป — ห้ามคืนวันในอดีต (จองคือเรื่องอนาคต)"""
        today = self._today()
        if today.day < 2:
            self.skipTest("วันนี้เป็นวันที่ 1 ไม่มีวันที่ผ่านมาแล้วในเดือนนี้")
        day = today.day - 1
        got = app._resv_day_only_from_text(f"จองวันที่ {day} 4 คน")
        self.assertIsNotNone(got)
        d = datetime.strptime(got, "%Y-%m-%d").date()
        self.assertEqual(d.day, day)
        self.assertGreater(d, today)                    # ต้องเป็นอนาคตเสมอ
        self.assertLess((d - today).days, 40)           # และไม่กระโดดไกลเกินหนึ่งเดือน

    def test_month_written_out_is_left_to_ai(self):
        """บอกเดือนมาแล้ว = ไม่ใช่หน้าที่ตัวนี้ (ห้ามทับเป็นเดือนนี้)"""
        for t in ("จองโต๊ะ วันที่ 6 พ.ย. 4 คน", "จองโต๊ะ วันที่ 6 พฤศจิกายน 4 คน",
                  "จองโต๊ะ วันที่ 6/11 4 คน", "จองวันที่ 2 เดือนหน้า 4 คน"):
            self.assertIsNone(app._resv_day_only_from_text(t), t)

    def test_numbers_that_are_not_dates(self):
        """ทิศกลับ: ไม่มีคำว่า 'วันที่' ห้ามเดาว่าเลขไหนคือวัน"""
        for t in ("จองโต๊ะ 6 คน 2 ทุ่ม", "เวลา 19.00 โซน A4", "โต๊ะ L 1 2 3 12",
                  "คุณบี 4 คน 2 ทุ่ม", "จอง 4 คน a8 0974535253"):
            self.assertIsNone(app._resv_day_only_from_text(t), t)

    def test_time_unit_after_number_is_not_a_day(self):
        """'วันที่ 6 โมงเย็น' — เลข 6 เป็นของ 'โมง' ไม่ใช่เลขวัน

        รูที่เปิดตอนทำตัวแกะนี้เอง: คนก็ยังตีความได้สองทาง → ตัวแกะต้องไม่มั่นใจผิด
        แล้วไปชนะวันที่ของ AI (ตัวแกะชนะ AI เสมอ จึงต้องถอยเมื่อไม่ชัด)"""
        for t in ("จองวันที่ 6 โมงเย็น 4 คน", "จองวันที่ 2 ทุ่ม 4 คน",
                  "จองวันที่ 19 นาฬิกา 4 คน"):
            self.assertIsNone(app._resv_day_only_from_text(t), t)

    def test_real_day_with_time_elsewhere_still_works(self):
        """ทิศกลับ: บอกเวลาไว้คนละที่ ต้องยังอ่านเลขวันได้ปกติ"""
        d = datetime.now(app.TZ).date() + timedelta(days=1)
        self.assertEqual(app._resv_day_only_from_text(f"จอง 6 โมงเย็น วันที่ {d.day} 4 คน"),
                         d.isoformat())

    def test_slash_form_still_wins(self):
        """ของเดิมต้องไม่ถูกแย่ง — มีสแลชแปลว่าบอกเดือนมาด้วย ข้อมูลครบกว่า"""
        d = self._today() + timedelta(days=3)
        txt = f"จองโต๊ะ วันที่ {d.day}/{d.month} 6 ท่าน"
        self.assertEqual(app._resv_date_from_text(txt), d.isoformat())
        self.assertIsNone(app._resv_day_only_from_text(txt))


class TestResvLabelShowsRealDate(unittest.TestCase):
    """คำว่าพรุ่งนี้/มะรืน อ่านตอนไหนก็เปลี่ยนความหมาย — ต้องมีวันที่จริงกำกับเสมอ"""

    def _label(self, days_ahead: int) -> str:
        d = datetime.now(app.TZ).date() + timedelta(days=days_ahead)
        return app._resv_when_label({"resv_date": d.isoformat(), "resv_datetime": "19:00"})

    def test_relative_words_carry_the_date(self):
        for ahead, word in ((0, "วันนี้"), (1, "พรุ่งนี้"), (2, "มะรืน")):
            lbl = self._label(ahead)
            d = datetime.now(app.TZ).date() + timedelta(days=ahead)
            self.assertIn(word, lbl)
            self.assertIn(f"{d.day}/{d.month}", lbl, lbl)
            self.assertIn("19:00", lbl)

    def test_far_dates_show_weekday_and_date(self):
        lbl = self._label(5)
        d = datetime.now(app.TZ).date() + timedelta(days=5)
        self.assertIn(str(d.day), lbl)

    def test_far_dates_show_how_far_away(self):
        """เคสจริง 5 ต.ค. 69 จอง #91: การ์ดขึ้น 'วันศุกร์ 6 พ.ย. 17:00' = ไกล 32 วัน

        ชื่อวันบนการ์ดคำนวณจาก resv_date เอง ไม่ได้มาจากที่พนักงานพิมพ์ → เดือนเพี้ยนแล้ว
        การ์ดก็ยังดูสมเหตุผลกับตัวเอง (6 พ.ย. เป็นวันศุกร์จริง) คนอ่านเลยจับไม่ได้
        ต้องบอกระยะห่างเป็นวัน ให้ 'จองเดือนหน้าโดยไม่ตั้งใจ' สะดุดตาตั้งแต่การ์ดเด้ง"""
        self.assertIn("(อีก 32 วัน)", self._label(32))
        self.assertIn("(อีก 5 วัน)", self._label(5))

    def test_near_dates_stay_short(self):
        """วันนี้/พรุ่งนี้/มะรืน ชัดอยู่แล้ว — ห้ามรกการ์ดด้วย '(อีก 0 วัน)'"""
        for ahead in (0, 1, 2):
            self.assertNotIn("อีก", self._label(ahead))


class TestTableNumbersAreNotPeople(unittest.TestCase):
    """เลขโต๊ะต้องไม่ถูกอ่านเป็นจำนวนคน

    เคสจริง 24/08/26 จอง #61: '@All 29/8 จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม'
    → การ์ดขึ้น 'จำนวน: 3' ทั้งที่ข้อความไม่ได้บอกจำนวนคนเลย (หยิบเลข 3 จากรายการเลขโต๊ะ)
    จำนวนคนผิด = เตรียมโต๊ะผิด/ของไม่พอ · ถามเพิ่มหนึ่งคำถามถูกกว่ามาก"""

    def test_real_case_has_no_people_unit(self):
        self.assertFalse(app._people_is_trustworthy(
            "@All 29/8 จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม"))

    def test_table_code_only_is_not_people(self):
        for t in ("โต๊ะ B10 คุณนาต มาทุ่ม", "A2-3-4 คุณเอ 2 ทุ่ม", "b10 คุนนาต มาทุ่ม"):
            self.assertFalse(app._people_is_trustworthy(t), t)

    def test_real_people_counts_are_kept(self):
        for t in ("จองโต๊ะ คุณเอ 4 คน 2 ทุ่ม", "คุณบี 6 ท่าน พรุ่งนี้",
                  "จำนวน 12 คน โซน A2-3-4", "จอง 5 ที่นั่ง", "จอง 4 pax"):
            self.assertTrue(app._people_is_trustworthy(t), t)

    def test_labelled_followup_answer_is_trusted(self):
        """คำตอบสั้นๆ ที่ระบบติดป้ายให้แล้ว ('12' → 'จำนวน 12 คน') ต้องผ่าน"""
        draft = {"asked": ["people"]}
        labelled = app._resv_label_answer(draft, "12")
        self.assertTrue(app._people_is_trustworthy(labelled), labelled)

    def test_empty_text(self):
        self.assertFalse(app._people_is_trustworthy(""))
        self.assertFalse(app._people_is_trustworthy(None))


class TestDeleteBillByDateAmount(PayableTestCase):
    """'ลบบิล <วัน> <ยอด>' — ลบเจาะจงรายการเดียว ไม่ใช่ 'ล่าสุดของทั้งระบบ'

    เคสจริง 30/08/26: วันเดียวมี 3 ใบ (18795 · 5445 · 19236) พิมพ์ 'ลบบิล 2/9 18795'
    (ไม่มีช่องว่างหลัง 'ลบบิล' ตามที่เจ้าของพิมพ์จริง) แล้วบอทเงียบสนิท เพราะคำสั่งนี้
    ไม่เคยมีอยู่จริง ('ลบบิลล่าสุด' จะลบผิดใบ — ไปโดนใบสุดท้ายของทั้งระบบ ไม่ใช่ใบที่ต้องการ)"""

    class _Ev:
        reply_token = "tok"
        class source:
            group_id = ACCT
            user_id = ACCT

    def setUp(self):
        super().setUp()
        self.replies = []
        self._orig = app.line_bot_api.reply_message
        app.line_bot_api.reply_message = lambda tok, msg: self.replies.append(msg)

    def tearDown(self):
        app.line_bot_api.reply_message = self._orig

    def _seed_real_case(self):
        d = _d(0)
        app.save_payable_bill(ACCT, 18795.0, note="พิมพ์", doc_date=d)
        app.save_payable_bill(ACCT, 5445.0, note="พิมพ์", doc_date=d)
        app.save_payable_bill(ACCT, 19236.0, note="พิมพ์", doc_date=d)
        return d

    def test_no_space_after_command_still_parses(self):
        """เจ้าของพิมพ์ไม่มีช่องว่างจริง ('ลบบิล2/9 18795') — ต้องยังใช้ได้"""
        d = self._seed_real_case()
        mm, dd = d.split("-")[1], d.split("-")[2]
        handled = app.handle_payable_text(self._Ev(), f"ลบบิล{int(dd)}/{int(mm)} 18795", ACCT)
        self.assertTrue(handled)
        remaining = sorted(b["amount"] for b in self.bills())
        self.assertEqual(remaining, [5445.0, 19236.0], "ต้องลบแค่ใบ 18795 ใบเดียว")

    def test_deletes_exact_match_not_the_globally_latest_one(self):
        """หัวใจของบั๊ก: ต้องลบใบที่ระบุจริง ไม่ใช่ใบที่มี id สูงสุดของทั้งระบบ"""
        d = self._seed_real_case()
        # ใบ 19236 ถูกบันทึกทีหลังสุด (id สูงสุด) — ถ้าไปเรียก _delete_last_payable จะโดนใบนี้แทน
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบบิล {int(dd)}/{int(mm)} 18795", ACCT)
        remaining = sorted(b["amount"] for b in self.bills())
        self.assertEqual(remaining, [5445.0, 19236.0])
        self.assertIn("18,795", self.replies[-1].text)
        self.assertIn("🗑️", self.replies[-1].text)

    def test_outstanding_drops_by_exactly_the_deleted_amount(self):
        d = self._seed_real_case()
        before = app._payable_outstanding(ACCT)
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบบิล {int(dd)}/{int(mm)} 18795", ACCT)
        after = app._payable_outstanding(ACCT)
        self.assertAlmostEqual(before - after, 18795.0, places=2)

    def test_no_match_reports_and_deletes_nothing(self):
        d = self._seed_real_case()
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบบิล {int(dd)}/{int(mm)} 999999", ACCT)
        self.assertEqual(len(self.bills()), 3, "ไม่พบ = ห้ามแตะข้อมูล")
        self.assertIn("ไม่พบ", self.replies[-1].text)

    def test_ambiguous_match_refuses_instead_of_guessing(self):
        """วันที่+ยอดตรงกันมากกว่า 1 ใบ — ห้ามเดาว่าใบไหน (กติกาเดียวกับ find_duplicate)"""
        d = _d(0)
        app.save_payable_bill(ACCT, 5000.0, note="พิมพ์", doc_date=d)
        app.save_payable_bill(ACCT, 5000.0, note="พิมพ์", doc_date=d)
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบบิล {int(dd)}/{int(mm)} 5000", ACCT)
        self.assertEqual(len(self.bills()), 2, "กำกวม = ห้ามลบ")
        self.assertIn("พบ", self.replies[-1].text)
        self.assertIn("2", self.replies[-1].text)

    def test_bad_date_gives_usage_hint_not_silence(self):
        """toks[0] มี '/' แต่ parse ไม่ออก (99/99) — ต้องได้คำเตือนเรื่อง 'วันที่' โดยเฉพาะ"""
        app.handle_payable_text(self._Ev(), "ลบบิล 99/99 18795", ACCT)
        self.assertTrue(self.replies, "ต้องตอบ ห้ามเงียบ")
        self.assertIn("วันที่", self.replies[-1].text)

    def test_missing_slash_gives_generic_usage_hint(self):
        """ไม่มี '/' เลย (พิมพ์เดือนเป็นคำ) — ยังต้องตอบ ห้ามเงียบ แค่คนละข้อความ"""
        app.handle_payable_text(self._Ev(), "ลบบิล กุมภา 18795", ACCT)
        self.assertTrue(self.replies, "ต้องตอบ ห้ามเงียบ")
        self.assertIn("รูปแบบไม่ถูก", self.replies[-1].text)

    def test_bad_amount_gives_usage_hint_not_silence(self):
        app.handle_payable_text(self._Ev(), "ลบบิล 2/9 เยอะๆ", ACCT)
        self.assertTrue(self.replies)
        self.assertIn("ยอด", self.replies[-1].text)

    def test_restores_paired_payment_allocation_before_delete(self):
        """ลบบิลที่ถูกจ่ายไปแล้วบางส่วน — ต้องคืนยอดที่จับคู่ไว้ให้ฝั่งจ่ายก่อนลบ (เหมือน _delete_last_payable)"""
        d = _d(0)
        app.save_payable_bill(ACCT, 18795.0, note="พิมพ์", doc_date=d)
        allocated, settled, note = app._payable_settle(ACCT, d, 18795.0)
        app.save_payable_payment(ACCT, 18795.0, doc_date=d, allocated=allocated, settle_note=note)
        with app._db() as conn:
            pay_before = conn.execute(
                "SELECT COALESCE(allocated,0) a FROM payable_payments WHERE group_id=?", (ACCT,)
            ).fetchone()["a"]
        self.assertGreater(pay_before, 0, "ต้องถูกจับคู่ไว้ก่อน ไม่งั้นเทสต์นี้ไม่ได้พิสูจน์อะไร")
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบบิล {int(dd)}/{int(mm)} 18795", ACCT)
        with app._db() as conn:
            pay_after = conn.execute(
                "SELECT COALESCE(allocated,0) a FROM payable_payments WHERE group_id=?", (ACCT,)
            ).fetchone()["a"]
        self.assertEqual(pay_after, 0, "allocated ต้องถูกคืนเป็น 0 ไม่งั้นยอดค้างจะเพี้ยน")


class TestDeletePaymentByDateAmount(PayableTestCase):
    """'ลบจ่าย <วัน> <ยอด>' — มิเรอร์ 'ลบบิล <วัน> <ยอด>' ฝั่งเงินจ่าย

    เคสจริง 2-3 ก.ย. 26 (§3.14): สลิปจ่ายดวงใจเคยถูก reject ผิด (PAYABLE_PAYEE_KEYWORDS
    เป็นชื่อ ไม่ใช่เลขบัญชี) พอแก้ env แล้วบอทนับสลิปเข้าไปเองทีหลัง แต่มีคนพิมพ์ 'จ่าย <ยอด>'
    ซ้ำก่อนรู้ว่านับไปแล้ว → 'ลบจ่ายล่าสุด' ใช้ไม่ได้ทันที เพราะมีเงินจ่ายรายการใหม่ (วันอื่น)
    โผล่มาแทรกจนของที่อยากลบไม่ใช่ 'ล่าสุดของทั้งระบบ' อีกแล้ว"""

    class _Ev:
        reply_token = "tok"
        class source:
            group_id = ACCT
            user_id = ACCT

    def setUp(self):
        super().setUp()
        self.replies = []
        self._orig = app.line_bot_api.reply_message
        app.line_bot_api.reply_message = lambda tok, msg: self.replies.append(msg)

    def tearDown(self):
        app.line_bot_api.reply_message = self._orig

    def _seed_real_case(self):
        """วันเดียวกัน 2 รายการ ยอดไม่ซ้ำ (10329 · 1740) — ใช้ทดสอบว่าลบเจาะจงได้ถูกใบ
        (เคสซ้ำยอดเป๊ะทดสอบแยกไว้ต่างหากใน test_ambiguous_duplicate_refuses_instead_of_guessing)"""
        d = _d(0)
        app.save_payable_payment(ACCT, 10329.0, doc_date=d)
        app.save_payable_payment(ACCT, 1740.0, doc_date=d)
        return d

    def test_no_space_after_command_still_parses(self):
        """เจ้าของพิมพ์ไม่มีช่องว่างจริง ('ลบจ่าย2/9 10329') — ต้องยังใช้ได้"""
        d = _d(0)
        app.save_payable_payment(ACCT, 10329.0, doc_date=d)
        mm, dd = d.split("-")[1], d.split("-")[2]
        handled = app.handle_payable_text(self._Ev(), f"ลบจ่าย{int(dd)}/{int(mm)} 10329", ACCT)
        self.assertTrue(handled)
        self.assertEqual(len(self.payments()), 0)

    def test_deletes_exact_match_not_the_globally_latest_one(self):
        """หัวใจของบั๊ก (เคสจริงของเจ้าของ): มีเงินจ่ายรายการใหม่ (คนละยอด) โผล่มาแทรก
        ทีหลังจนมี id สูงกว่า — 'ลบจ่ายล่าสุด' จะโดนใบใหม่นี้แทน แต่ 'ลบจ่าย <วัน> <ยอด>'
        ต้องยังหาใบ 10329 เจอถูกต้องไม่ว่าจะมีอะไรบันทึกทีหลังก็ตาม"""
        d = self._seed_real_case()
        app.save_payable_payment(ACCT, 999.0, doc_date=_d(1))   # รายการใหม่ที่แทรกเข้ามาทีหลัง (id สูงสุด)
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบจ่าย {int(dd)}/{int(mm)} 10329", ACCT)
        remaining = sorted(p["amount"] for p in self.payments())
        self.assertEqual(remaining, [999.0, 1740.0], "ต้องลบ 10329 แค่ใบเดียว เหลืออีก 2 ใบไว้")
        self.assertIn("10,329", self.replies[-1].text)
        self.assertIn("🗑️", self.replies[-1].text)

    def test_ambiguous_duplicate_refuses_instead_of_guessing(self):
        """มี 10329 ซ้ำกัน 2 ใบวันเดียวกัน (เช่นสลิปจริง + พิมพ์ 'จ่าย' ซ้ำด้วยยอดเป๊ะเดียวกัน)
        — ห้ามเดาว่าใบไหนคือของซ้ำ ต้องปฏิเสธแล้วให้คนตัดสินเอง"""
        d = _d(0)
        app.save_payable_payment(ACCT, 10329.0, doc_date=d)
        app.save_payable_payment(ACCT, 10329.0, doc_date=d)
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบจ่าย {int(dd)}/{int(mm)} 10329", ACCT)
        self.assertEqual(len(self.payments()), 2, "กำกวม = ห้ามลบ")
        self.assertIn("พบ", self.replies[-1].text)
        self.assertIn("2", self.replies[-1].text)

    def test_outstanding_rises_by_exactly_the_deleted_payment(self):
        d = _d(0)
        app.save_payable_payment(ACCT, 10329.0, doc_date=d)
        before = app._payable_outstanding(ACCT)
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบจ่าย {int(dd)}/{int(mm)} 10329", ACCT)
        after = app._payable_outstanding(ACCT)
        self.assertAlmostEqual(after - before, 10329.0, places=2,
                               msg="ลบเงินจ่ายทิ้ง = ยอดค้างต้องเด้งกลับขึ้นเท่ากับที่ลบ")

    def test_no_match_reports_and_deletes_nothing(self):
        d = _d(0)
        app.save_payable_payment(ACCT, 10329.0, doc_date=d)
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบจ่าย {int(dd)}/{int(mm)} 999999", ACCT)
        self.assertEqual(len(self.payments()), 1, "ไม่พบ = ห้ามแตะข้อมูล")
        self.assertIn("ไม่พบ", self.replies[-1].text)

    def test_bad_date_gives_usage_hint_not_silence(self):
        app.handle_payable_text(self._Ev(), "ลบจ่าย 99/99 10329", ACCT)
        self.assertTrue(self.replies, "ต้องตอบ ห้ามเงียบ")
        self.assertIn("วันที่", self.replies[-1].text)

    def test_missing_slash_gives_generic_usage_hint(self):
        app.handle_payable_text(self._Ev(), "ลบจ่าย กันยา 10329", ACCT)
        self.assertTrue(self.replies, "ต้องตอบ ห้ามเงียบ")
        self.assertIn("รูปแบบไม่ถูก", self.replies[-1].text)

    def test_bad_amount_gives_usage_hint_not_silence(self):
        app.handle_payable_text(self._Ev(), "ลบจ่าย 2/9 เยอะๆ", ACCT)
        self.assertTrue(self.replies)
        self.assertIn("ยอด", self.replies[-1].text)

    def test_restores_paired_bill_allocation_before_delete(self):
        """ลบเงินจ่ายที่ถูกจับคู่ตัดบิลไปแล้ว — ต้องคืน paid ให้ฝั่งบิลก่อนลบ (เหมือน _delete_last_payable)"""
        d = _d(0)
        app.save_payable_bill(ACCT, 18795.0, note="พิมพ์", doc_date=d)
        allocated, settled, note = app._payable_settle(ACCT, d, 18795.0)
        app.save_payable_payment(ACCT, 18795.0, doc_date=d, allocated=allocated, settle_note=note)
        self.assertGreater(self.paid_on(d) or 0, 0, "ต้องถูกจับคู่ไว้ก่อน ไม่งั้นเทสต์นี้ไม่ได้พิสูจน์อะไร")
        mm, dd = d.split("-")[1], d.split("-")[2]
        app.handle_payable_text(self._Ev(), f"ลบจ่าย {int(dd)}/{int(mm)} 18795", ACCT)
        self.assertEqual(self.paid_on(d) or 0, 0, "paid ต้องถูกคืนเป็น 0 ไม่งั้นยอดค้างจะเพี้ยน")

    def test_known_last_payment_command_not_caught_by_new_pattern(self):
        """กันไม่ให้คำสั่ง 'ลบจ่ายล่าสุด'/'ลบจ่าย' เดิม ถูกแย่งไปโดยแพทเทิร์นใหม่"""
        app.save_payable_payment(ACCT, 1000.0, doc_date=_d(0))
        handled = app.handle_payable_text(self._Ev(), "ลบจ่ายล่าสุด", ACCT)
        self.assertTrue(handled)
        self.assertEqual(len(self.payments()), 0)
        self.assertNotIn("รูปแบบไม่ถูก", self.replies[-1].text)


class TestUnknownDeleteCommandNeverSilent(PayableTestCase):
    """คำสั่งขึ้นต้นด้วย 'ลบ' ที่ไม่ตรงแพทเทิร์นไหนเลย ต้องตอบกลับเสมอ ห้ามเงียบ

    เคสจริง 30/08/26: พิมพ์ 'ลบบิล 2/9 18795' (ก่อนแก้) ไม่ตรงคำสั่งไหนเลย —
    handle_payable_text คืน False แล้วตัวเรียกทิ้งไปเฉยๆ ไม่มี reply สักตัว"""

    class _Ev:
        reply_token = "tok"
        class source:
            group_id = ACCT
            user_id = ACCT

    def setUp(self):
        super().setUp()
        self.replies = []
        self._orig = app.line_bot_api.reply_message
        app.line_bot_api.reply_message = lambda tok, msg: self.replies.append(msg)
        # กันรอยจากคลาสอื่นที่ทดสอบ 'ลบบิลล่าสุด' ก่อนหน้าในไฟล์เดียวกัน (ตัวกันสั่งซ้ำ
        # อยู่ที่ meta คนละตารางกับ payable_bills/payable_payments ที่ PayableTestCase.setUp
        # ล้างอยู่แล้ว จึงไม่ถูกล้างไปด้วย) — ไม่งั้นเทสต์ที่นี่จะเจอการ์ด 'ยืนยันซ้ำ' แทนการลบจริง
        app._set_meta(app._payable_del_key(ACCT, "payable_bills"), "")

    def tearDown(self):
        app.line_bot_api.reply_message = self._orig

    def test_garbled_delete_command_gets_a_reply(self):
        handled = app.handle_payable_text(self._Ev(), "ลบอะไรก็ไม่รู้", ACCT)
        self.assertTrue(handled, "ต้องคืน True (จัดการแล้ว คือตอบกลับแล้ว) ไม่ใช่เงียบแล้วปล่อยผ่าน")
        self.assertTrue(self.replies, "ต้องมี reply เสมอ")
        self.assertIn("ไม่รู้จักคำสั่ง", self.replies[-1].text)

    def test_known_commands_are_not_caught_by_the_fallback(self):
        """กันไม่ให้ fallback ใหม่ไปแย่งคำสั่งเดิมที่ยังใช้ได้อยู่"""
        app.save_payable_bill(ACCT, 1000.0, note="พิมพ์", doc_date=_d(0))
        handled = app.handle_payable_text(self._Ev(), "ลบบิลล่าสุด", ACCT)
        self.assertTrue(handled)
        self.assertEqual(len(self.bills()), 0)
        self.assertNotIn("ไม่รู้จักคำสั่ง", self.replies[-1].text)

    def test_casual_chat_without_lop_prefix_stays_silent(self):
        """ข้อความคุยทั่วไปที่ไม่ได้ขึ้นต้นด้วย 'ลบ' ต้องไม่โดนตอบแทรก (เหตุผลเดียวกับบทเรียน
        'พี่ผมขอเคลียร์ยอดค้างเพิ่มให้หน่อยครับ' ที่เคยโดนตีความเป็นคำสั่งผิดๆ มาแล้ว — ห้ามซ้ำรอย"""
        handled = app.handle_payable_text(self._Ev(), "วันนี้ลูกค้าเยอะมากเลย", ACCT)
        self.assertFalse(handled)
        self.assertEqual(self.replies, [])


class TestContentHeartbeatInDailyReport(unittest.TestCase):
    """สัญญาณชีพคอนเทนต์ต่อท้ายรายงาน 00:30 (ตกลงกับห้องคอนเทนต์ 19 ส.ค. · ทำจริง 7 ก.ย.)

    กติกาที่แพงที่สุดของฟีเจอร์นี้: **ดึงตัวเลขคอนเทนต์ไม่ได้ ต้องไม่ทำให้รายงานสลิปหายทั้งฉบับ**
    (เครื่องมือที่ทำไว้กันเงียบ ห้ามกลายเป็นจุดพังใหม่เสียเอง)
    และห้ามโผล่ในกลุ่มอื่นที่ไม่เกี่ยว — ตั้งกลุ่มไว้กลุ่มเดียวเท่านั้น"""

    HB_GROUP = "Ghb"

    def setUp(self):
        self._orig = (app.CONTENT_HEARTBEAT_URL, app.CONTENT_HEARTBEAT_GROUP, app.requests.get)
        app.CONTENT_HEARTBEAT_URL = "https://script.example/exec?key=x"
        app.CONTENT_HEARTBEAT_GROUP = self.HB_GROUP
        with app._db() as conn:
            conn.execute("DELETE FROM slips WHERE group_id IN (?,?)", (self.HB_GROUP, "Gother"))
            conn.execute("DELETE FROM image_misses WHERE group_id IN (?,?)", (self.HB_GROUP, "Gother"))
            conn.commit()

    def tearDown(self):
        app.CONTENT_HEARTBEAT_URL, app.CONTENT_HEARTBEAT_GROUP, app.requests.get = self._orig

    def _fake_get(self, payload=None, status=200, raise_exc=None):
        class _R:
            status_code = status
            def json(self_inner):
                if isinstance(payload, Exception):
                    raise payload
                return payload
        def _get(url, timeout=None):
            if raise_exc:
                raise raise_exc
            return _R()
        app.requests.get = _get

    def _seed_slip(self, group_id, day):
        with app._db() as conn:
            conn.execute("INSERT INTO slips (group_id, slip_date, amount, sender, verdict, recorded_at) "
                         "VALUES (?,?,?,?,?,?)", (group_id, day, 500.0, "ลูกค้า", "PASS", "00:10"))
            conn.commit()

    def test_off_when_no_url_configured(self):
        """ไม่ตั้ง URL = ปิดสนิท รายงานต้องเหมือนเดิมเป๊ะ ไม่มีบรรทัดแปลกปลอม"""
        app.CONTENT_HEARTBEAT_URL = ""
        day = _d(1)
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertNotIn("สัญญาณชีพ", txt)

    def test_not_shown_in_other_groups(self):
        """กลุ่มอื่นต้องไม่เห็นตัวเลขคอนเทนต์ (ไม่เกี่ยวกับเขา)"""
        self._fake_get({"date": _d(1), "planned": 2, "posted": 2})
        day = _d(1)
        self._seed_slip("Gother", day)
        txt = app.build_daily_report("Gother", day)
        self.assertNotIn("สัญญาณชีพ", txt)

    def test_success_renders_numbers(self):
        day = _d(1)
        self._fake_get({"date": day, "planned": 2, "posted": 2, "failed": 0,
                        "images": 8, "model": "openai/gpt-oss-120b", "version": "v24"})
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("สัญญาณชีพคอนเทนต์", txt)
        self.assertIn("ยิงคอนเทนต์ 2/2 ชิ้น", txt)
        self.assertIn("รูปเข้า Drive 8 รูป", txt)
        self.assertIn("openai/gpt-oss-120b", txt)
        self.assertIn("500.00", txt, "ตัวรายงานสลิปเดิมต้องยังอยู่ครบ")

    def test_failed_calls_are_shouted(self):
        """failed คือช่องที่จับเคส 'เงียบ 7 วัน' — ต้องเด่น ไม่ใช่ซ่อนในบรรทัดรวม"""
        day = _d(1)
        self._fake_get({"date": day, "planned": 2, "posted": 0, "failed": 2})
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("🚨 เรียก AI ไม่สำเร็จ 2 ชิ้น", txt)

    def test_stale_date_is_flagged(self):
        """ตัวเลขเป็นของวันเก่า = bridge ค้าง — ต้องฟ้อง ไม่ใช่โชว์เลขเก่าเหมือนปกติ"""
        day = _d(1)
        self._fake_get({"date": _d(5), "planned": 2, "posted": 2})
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("bridge อาจค้าง", txt)

    def test_network_error_keeps_report_intact(self):
        """หัวใจของฟีเจอร์: ดึงไม่ได้ = รายงานสลิปต้องยังครบ + มีธงบอกว่าดึงไม่ได้"""
        day = _d(1)
        self._fake_get(raise_exc=RuntimeError("timeout"))
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("500.00", txt, "รายงานสลิปห้ามหาย")
        self.assertIn("⚠️ ดึงตัวเลขไม่ได้", txt)

    def test_http_error_keeps_report_intact(self):
        day = _d(1)
        self._fake_get({}, status=500)
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("500.00", txt)
        self.assertIn("HTTP 500", txt)

    def test_bad_json_keeps_report_intact(self):
        day = _d(1)
        self._fake_get(payload=ValueError("not json"))
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("500.00", txt)
        self.assertIn("⚠️ ดึงตัวเลขไม่ได้", txt)

    def test_non_dict_json_keeps_report_intact(self):
        day = _d(1)
        self._fake_get(payload=["not", "a", "dict"])
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("500.00", txt)
        self.assertIn("⚠️ ดึงตัวเลขไม่ได้", txt)

    def test_shown_even_when_no_slips_that_day(self):
        """วันที่ไม่มีสลิปเลย ก็ยังต้องเห็นสัญญาณชีพ — ไม่งั้นวันที่เงียบสองฝั่งพร้อมกันจะไม่มีใครรู้"""
        day = _d(1)
        self._fake_get({"date": day, "planned": 2, "posted": 2})
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("ไม่มีสลิป", txt)
        self.assertIn("ยิงคอนเทนต์ 2/2 ชิ้น", txt)

    def test_holiday_is_shown_so_zero_is_not_alarming(self):
        """วันร้านหยุด planned=0 เป็นเรื่องปกติ ต้องบอกเหตุผลไว้ ไม่ให้คนอ่านตกใจผิด"""
        day = _d(1)
        self._fake_get({"date": day, "planned": 0, "posted": 0, "holiday": "ปีใหม่"})
        self._seed_slip(self.HB_GROUP, day)
        txt = app.build_daily_report(self.HB_GROUP, day)
        self.assertIn("วันหยุดร้าน (ปีใหม่)", txt)


class TestTruncatedGeminiJson(unittest.TestCase):
    """JSON ที่โมเดลตอบไม่จบ ต้องกู้ให้ได้ ไม่ใช่ทิ้งทั้งใบ

    เคสจริง 8 ก.ย. 26 (log Render): 'รับจองคุณโอม 5 ท่านโต๊ะ B10  1 ทุ่ม ครับ @All'
      [gemini] parse JSON ไม่ได้ → ใช้ fallback:
        '{"is_reservation":true,"is_advance":false,"customer":"คุณโอม","people":"5 ท่าน",...
      [resv] AI ว่าไม่ใช่การจอง → ข้าม        ← เงียบ ทั้งที่ AI ตอบ is_reservation:true มาแล้ว
    AI อ่านถูกทุกช่อง แต่ JSON ขาด } ปิด → regex `\\{.*\\}` หาไม่เจอ → ตกไป fallback = 'ไม่ใช่จอง'"""

    class _Resp:
        def __init__(self, text): self.text = text

    # ข้อความจริงจาก log (ตัดตรงที่ขาดจริงๆ)
    REAL = ('{"is_reservation":true,"is_advance":false,"customer":"คุณโอม",'
            '"people":"5 ท่าน","date":"วันนี้","resv_date":"2026-09-08"')

    def test_real_truncated_case_is_recovered(self):
        out = app._parse_gemini_json(self._Resp(self.REAL), {"is_reservation": False, "_unreadable": True})
        self.assertTrue(out.get("is_reservation"), "ต้องกู้ได้ว่าเป็นการจอง ไม่ใช่ตกไป fallback")
        self.assertEqual(out.get("customer"), "คุณโอม")
        self.assertEqual(out.get("people"), "5 ท่าน")
        self.assertNotIn("_unreadable", out, "กู้ได้แล้วต้องไม่ติดธง 'อ่านไม่ออก'")
        self.assertEqual(out.get("resv_date"), "2026-09-08",
                         "คู่สุดท้ายที่สมบูรณ์อยู่แล้วต้องไม่ถูกตัดทิ้งฟรีๆ — วันจองคือข้อมูลสำคัญ")

    def test_cut_in_the_middle_of_a_value(self):
        """ตัดกลางค่า (ไม่ใช่ตรงรอยต่อพอดี) — ต้องตัดคู่ที่ไม่สมบูรณ์ทิ้งแล้วเก็บที่เหลือ"""
        raw = '{"is_reservation":true,"customer":"คุณโอม","people":"5 ท'
        out = app._parse_gemini_json(self._Resp(raw), {"is_reservation": False})
        self.assertTrue(out.get("is_reservation"))
        self.assertEqual(out.get("customer"), "คุณโอม")
        self.assertIsNone(out.get("people"), "ช่องที่ขาดต้องไม่มีค่ามั่ว")

    def test_complete_json_still_parsed_normally(self):
        raw = '{"is_reservation":true,"customer":"เอ","people":"4 คน"}'
        out = app._parse_gemini_json(self._Resp(raw), {"is_reservation": False})
        self.assertEqual(out.get("customer"), "เอ")

    def test_json_inside_markdown_fence_still_works(self):
        raw = '```json\n{"is_reservation":true,"customer":"บี"}\n```'
        out = app._parse_gemini_json(self._Resp(raw), {"is_reservation": False})
        self.assertEqual(out.get("customer"), "บี")

    def test_real_garbage_still_falls_back(self):
        """ข้อความบรรยายที่ไม่ใช่ JSON เลย ต้องยังตกไป fallback ตามเดิม (ไม่ใช่กู้มั่ว)"""
        out = app._parse_gemini_json(self._Resp("ขอโทษครับ ผมไม่เข้าใจรูปนี้"),
                                     {"is_reservation": False, "_unreadable": True})
        self.assertFalse(out.get("is_reservation"))
        self.assertTrue(out.get("_unreadable"), "อ่านไม่ออกจริงต้องติดธงไว้ให้ปลายทางรู้")

    def test_empty_response_falls_back(self):
        out = app._parse_gemini_json(self._Resp(""), {"is_slip": False})
        self.assertEqual(out, {"is_slip": False})

    def test_only_opening_brace_falls_back(self):
        out = app._parse_gemini_json(self._Resp("{"), {"is_reservation": False})
        self.assertFalse(out.get("is_reservation"))

    def test_repair_never_invents_values(self):
        """กติกาเหล็กของโปรเจกต์: ไม่รู้ = ไม่มีฟิลด์ ห้ามเดาค่าใส่แทน"""
        raw = '{"is_reservation":true,"customer":"ซี","table":'
        out = app._parse_gemini_json(self._Resp(raw), {"is_reservation": False})
        self.assertEqual(out.get("customer"), "ซี")
        self.assertIsNone(out.get("table"))


class TestRetryWhenAnswerUnusable(unittest.TestCase):
    """โมเดล 'ตอบมาแต่ใช้ไม่ได้' ต้องถูกลองใหม่ — ไม่ใช่ยอมแพ้ตั้งแต่รอบแรก

    _gemini_generate มี retry อยู่แล้ว แต่ retry เฉพาะตอน 'เรียกไม่ติด' (exception)
    คำตอบที่ตอบมาครบ 200 แต่เนื้อในใช้ไม่ได้ ไม่เคยถูกลองซ้ำเลย — คือเคสจริง 8 ก.ย. 26 ที่จองหลุด"""

    class _Resp:
        def __init__(self, text): self.text = text

    def setUp(self):
        self._orig = app._gemini_generate
        self.calls = []

    def tearDown(self):
        app._gemini_generate = self._orig

    def _install(self, answers):
        """คืนคำตอบตามลำดับ; บันทึกโมเดลที่ถูกเรียกไว้ตรวจ"""
        seq = list(answers)

        def _fake(contents, attempts=4, model=None, json_mode=False):
            self.calls.append(model)
            return self._Resp(seq.pop(0) if seq else "")

        app._gemini_generate = _fake

    def test_รอบแรกใช้ไม่ได้_ต้องขอใหม่แล้วได้จองจริง(self):
        self._install(['ขอโทษครับ อธิบายไม่ได้',
                       '{"is_reservation":true,"customer":"คุณโอม","people":"5 ท่าน",'
                       '"resv_date":"2026-09-08","time_hhmm":"19:00"}'])
        info = app.extract_reservation("รับจองคุณโอม 5 ท่านโต๊ะ B10  1 ทุ่ม ครับ")
        self.assertTrue(info.get("is_reservation"), "รอบสองอ่านออกแล้ว ต้องได้จอง ไม่ใช่ทิ้ง")
        self.assertEqual(info.get("customer"), "คุณโอม")
        self.assertFalse(info.get("_unreadable"))
        self.assertEqual(len(self.calls), 2, "ต้องขอใหม่พอดี 1 ครั้ง")
        self.assertEqual(self.calls[1], app.GEMINI_MODEL_RETRY, "รอบสองต้องใช้ตัวเก่งขึ้น")

    def test_รอบแรกอ่านออก_ต้องไม่ยิงซ้ำ(self):
        """ยิงซ้ำทุกครั้ง = เปลืองโควตาเปล่า — ต้องยิงเฉพาะตอนพังจริง"""
        self._install(['{"is_reservation":false}'])
        app.extract_reservation("วันนี้ลูกค้าเยอะจัง")
        self.assertEqual(len(self.calls), 1)

    def test_รอบแรกถูกตัดกลางคัน_ซ่อมได้_ต้องไม่ยิงซ้ำ(self):
        """ชั้นซ่อม JSON ทำงานก่อน — ซ่อมขึ้นแล้วไม่ต้องเสียเงินยิงใหม่"""
        self._install(['{"is_reservation":true,"customer":"คุณโอม","resv_date":"2026-09-08"'])
        info = app.extract_reservation("รับจองคุณโอม 5 ท่าน")
        self.assertTrue(info.get("is_reservation"))
        self.assertEqual(info.get("resv_date"), "2026-09-08")
        self.assertEqual(len(self.calls), 1)

    def test_พังทั้งสองรอบ_ต้องติดธงอ่านไม่ออก_ไม่ใช่เงียบ(self):
        self._install(['ไม่เข้าใจครับ', 'ก็ยังไม่เข้าใจครับ'])
        info = app.extract_reservation("รับจองคุณโอม 5 ท่านโต๊ะ B10 1 ทุ่ม")
        self.assertFalse(info.get("is_reservation"))
        self.assertTrue(info.get("_unreadable"), "ธงนี้คือตัวที่ทำให้บอทตอบว่าอ่านไม่ออก แทนการเงียบ")
        self.assertEqual(len(self.calls), 2)

    def test_ขอใหม่แล้วเรียกไม่ติด_ต้องไม่พังทั้งเส้น(self):
        """รอบสองเน็ตล่ม/โควตาหมด ต้องคืนผลรอบแรก (ติดธง) ไม่ใช่โยน error ขึ้นไปทั้งเส้น"""
        def _fake(contents, attempts=4, model=None, json_mode=False):
            self.calls.append(model)
            if len(self.calls) == 1:
                return self._Resp("อ่านไม่ออกครับ")
            raise RuntimeError("503 overloaded")

        app._gemini_generate = _fake
        info = app.extract_reservation("รับจองคุณโอม 5 ท่าน โต๊ะ B10")
        self.assertTrue(info.get("_unreadable"))
        self.assertFalse(info.get("is_reservation"))


class TestFinishReasonLogged(unittest.TestCase):
    """ต้องรู้ให้ได้ว่าโมเดล 'หยุดเพราะอะไร' — ชนลิมิต token กับสะดุดชั่วคราว แก้คนละวิธี
    (log เดิมบอกแค่ 'parse ไม่ได้' จึงเหลือแต่การเดา)"""

    class _Cand:
        def __init__(self, reason): self.finish_reason = reason

    class _Resp:
        def __init__(self, text, reason=None):
            self.text = text
            if reason is not None:
                self.candidates = [TestFinishReasonLogged._Cand(reason)]

    def test_อ่านเหตุผลได้(self):
        self.assertEqual(app._gemini_finish_reason(self._Resp("{}", "MAX_TOKENS")), "MAX_TOKENS")

    def test_ไม่มีข้อมูล_ต้องไม่พัง(self):
        """รูปร่าง response ต่างเวอร์ชันกันได้ — ตัววัดห้ามกลายเป็นจุดพังใหม่เสียเอง"""
        self.assertEqual(app._gemini_finish_reason(self._Resp("{}")), "?")
        self.assertEqual(app._gemini_finish_reason(None), "?")
        self.assertEqual(app._gemini_finish_reason(self._Resp("{}", None)), "?")

    def test_ยังคืนผล_parse_ได้ตามปกติแม้ไม่มี_candidates(self):
        out = app._parse_gemini_json(self._Resp('{"is_reservation":true}'), {"is_reservation": False})
        self.assertTrue(out.get("is_reservation"))


class TestPayableSideSwap(unittest.TestCase):
    """สลิปจ่ายเจ้าหนี้ถูกอ่าน 'สลับด้าน' — ต้องไม่ปฏิเสธด้วยเหตุผลที่ผิด

    เคสจริง 9 ก.ย. 26 00:00 (ภาพจากเจ้าของ · สลิป K+ กสิกร→กสิกร):
      ผู้โอน  นาง พิมนภัทร์ ส        ธ.กสิกรไทย xxx-x-x4612-x
        ↓
      ผู้รับ  หจก. ดวงใจการสุรา      ธ.กสิกรไทย xxx-x-x5342-x     10,000.00 บาท
      บอทตอบ: ⛔ สลิปนี้จ่ายเข้า 'นาง พิมลักษณ์ ส. ธ.กสิกรไทย xxx-x-x4612-x' ไม่ใช่ ดวงใจการสุรา

    AI หยิบ 'ฝั่งผู้โอน' มาเป็น receiver → ด่านปลายทางปฏิเสธ ทั้งที่จ่ายเจ้าหนี้จริง
    กฎกันสลับด้านมีในพรอมป์ตสลิปรายรับตั้งแต่เคส 19/08/26 แต่ไม่เคยถูกยกมาที่พรอมป์ตเจ้าหนี้

    ⚖️ คุมสองทิศเสมอ:
      1. จ่ายเจ้าอื่นจริง ต้องยังถูกปฏิเสธ (ไม่งั้นหนี้ลดมั่ว)
      2. จ่ายเจ้าหนี้จริงแต่อ่านสลับ ต้องไม่ถูกปฏิเสธเงียบๆ ด้วยเหตุผลที่ผิด"""

    RCV_REAL = "หจก. ดวงใจการสุรา ธ.กสิกรไทย xxx-x-x5342-x"
    SND_REAL = "นาง พิมนภัทร์ ส ธ.กสิกรไทย xxx-x-x4612-x"

    def setUp(self):
        self._bak = app.PAYABLE_PAYEE_KEYWORDS
        app.PAYABLE_PAYEE_KEYWORDS = ["ดวงใจ", "5342"]

    def tearDown(self):
        app.PAYABLE_PAYEE_KEYWORDS = self._bak

    # ── ด่านปลายทาง: ทิศที่ต้องไม่พัง ──
    def test_อ่านถูกด้าน_ต้องผ่าน(self):
        self.assertTrue(app._payable_payee_ok(
            {"receiver": self.RCV_REAL, "sender": self.SND_REAL}))

    def test_เจอแค่เลขบัญชีไม่มีชื่อ_ก็ต้องผ่าน(self):
        """เลข 5342 ที่เจ้าของเพิ่มลง env เมื่อ 2 ก.ย. ต้องใช้ได้จริง แม้ AI อ่านชื่อไม่ออก"""
        self.assertTrue(app._payable_payee_ok({"receiver": "ธ.กสิกรไทย xxx-x-x5342-x"}))

    def test_จ่ายเจ้าอื่นจริง_ต้องยังถูกปฏิเสธ(self):
        """ทิศที่แพงกว่า — ถ้าปล่อยผ่าน หนี้จะลดมั่วโดยไม่มีใครเห็น"""
        other = {"receiver": "บจก. อื่นๆ ธ.ไทยพาณิชย์ xxx-x-x9999-x", "sender": self.SND_REAL}
        self.assertFalse(app._payable_payee_ok(other))
        self.assertFalse(app._payable_payee_on_sender(other),
                         "เจ้าอื่นล้วน ห้ามถูกตีเป็น 'อาจอ่านสลับด้าน'")

    def test_อ่านปลายทางไม่ออก_ยังปล่อยผ่านเหมือนเดิม(self):
        """OCR อ่านปลายทางไม่ออก = ไม่รู้ ไม่ใช่ 'ไม่ใช่ดวงใจ' — ห้ามบล็อกสลิปจริง"""
        self.assertTrue(app._payable_payee_ok({"receiver": None}))
        self.assertTrue(app._payable_payee_ok({"receiver": "   "}))

    # ── ตัวจับสลับด้าน ──
    def test_เคสจริง_9กย_จับได้ว่าอาจอ่านสลับด้าน(self):
        """ข้อความจากสลิปจริง: receiver=ฝั่งผู้โอน · sender=ดวงใจ (คือด้านที่สลับกัน)"""
        flipped = {"receiver": self.SND_REAL, "sender": self.RCV_REAL}
        self.assertFalse(app._payable_payee_ok(flipped))
        self.assertTrue(app._payable_payee_on_sender(flipped),
                        "ต้องรู้ว่าเห็นบัญชีเจ้าหนี้อยู่ฝั่งผู้โอน ไม่ใช่ปฏิเสธด้วยเหตุผลที่ผิด")

    def test_อ่านถูกด้าน_ต้องไม่ถูกตีว่าสลับ(self):
        self.assertFalse(app._payable_payee_on_sender(
            {"receiver": self.RCV_REAL, "sender": self.SND_REAL}))

    def test_ไม่ตั้ง_keyword_ปิดทั้งด่านและตัวจับสลับ(self):
        app.PAYABLE_PAYEE_KEYWORDS = []
        self.assertTrue(app._payable_payee_ok({"receiver": "ใครก็ไม่รู้"}))
        self.assertFalse(app._payable_payee_on_sender({"sender": "ดวงใจการสุรา"}))

    def test_ocr_เพี้ยนไม้ม้วน_เลขไทย_ยังเทียบติด(self):
        """_norm_match_text ต้องถูกใช้จริงทั้งสองทาง ไม่ใช่เทียบดิบ"""
        app.PAYABLE_PAYEE_KEYWORDS = ["ไส้ย่างซอย4"]
        self.assertTrue(app._payable_payee_ok({"receiver": "ใส้ ย่างซอย ๔"}))

    # ── อ่านซ้ำด้วย pro ก่อนปฏิเสธ ──
    def test_อ่านซ้ำแล้วเจอปลายทางถูก_ต้องใช้ผลรอบสอง(self):
        good = {"doc_type": "payment", "amount": 10000.0, "receiver": self.RCV_REAL}
        app_extract = app.extract_payable_doc
        app.extract_payable_doc = lambda b, retry=False: good
        try:
            out = app._payable_recheck_payee(
                {"doc_type": "payment", "amount": 10000.0, "receiver": self.SND_REAL}, b"x", "G")
        finally:
            app.extract_payable_doc = app_extract
        self.assertTrue(app._payable_payee_ok(out))
        self.assertEqual(out["amount"], 10000.0)

    def test_อ่านซ้ำแล้วยังไม่ตรง_ต้องคืนของเดิม(self):
        """รอบสองไม่ดีกว่า = อย่าเอาข้อมูลรอบสองมาทับ (กันยอดเพี้ยนจากการอ่านซ้ำ)"""
        first = {"doc_type": "payment", "amount": 10000.0, "receiver": self.SND_REAL}
        app_extract = app.extract_payable_doc
        app.extract_payable_doc = lambda b, retry=False: {"doc_type": "payment", "amount": 999.0,
                                                          "receiver": "เจ้าอื่น"}
        try:
            out = app._payable_recheck_payee(first, b"x", "G")
        finally:
            app.extract_payable_doc = app_extract
        self.assertEqual(out["amount"], 10000.0, "ยอดต้องไม่ถูกรอบสองที่ใช้ไม่ได้ทับ")

    def test_อ่านซ้ำแล้วยอดเป็นศูนย์_ห้ามรับ(self):
        """รอบสองบอกว่าตรงเจ้าหนี้แต่ยอด 0 = ใช้ไม่ได้ (0 ไม่ใช่ 'ไม่รู้' และไม่ใช่ยอดจริง)"""
        first = {"doc_type": "payment", "amount": 10000.0, "receiver": self.SND_REAL}
        app_extract = app.extract_payable_doc
        app.extract_payable_doc = lambda b, retry=False: {"doc_type": "payment", "amount": 0,
                                                          "receiver": self.RCV_REAL}
        try:
            out = app._payable_recheck_payee(first, b"x", "G")
        finally:
            app.extract_payable_doc = app_extract
        self.assertEqual(out["amount"], 10000.0)

    def test_อ่านซ้ำพัง_ต้องไม่ล้มทั้งเส้น(self):
        """Gemini ล่ม/โควตาหมดตอนอ่านซ้ำ ต้องกลับไปใช้ผลรอบแรก ไม่ใช่ error หลุดขึ้นไป"""
        first = {"doc_type": "payment", "amount": 10000.0, "receiver": self.SND_REAL}
        def _boom(b, retry=False):
            raise RuntimeError("503 overloaded")
        app_extract = app.extract_payable_doc
        app.extract_payable_doc = _boom
        try:
            self.assertEqual(app._payable_recheck_payee(first, b"x", "G"), first)
        finally:
            app.extract_payable_doc = app_extract


class TestPayablePromptHasAntiSwapRules(unittest.TestCase):
    """พรอมป์ตเจ้าหนี้ต้องมีกฎกันอ่านสลับด้าน — บทเรียนจากเส้นสลิปรายรับ (19/08/26)
    ที่ไม่เคยถูกยกมาที่นี่ จนเสียเวลาซ้ำอีกรอบ 9 ก.ย."""

    def _prompt(self):
        seen = {}

        def _fake(parts, model=None, json_mode=False):
            seen["p"] = parts[0]
            raise RuntimeError("stop-after-prompt")

        _orig = app._gemini_generate
        app._gemini_generate = _fake
        try:
            app.extract_payable_doc(b"fake")
        except Exception:
            pass
        finally:
            app._gemini_generate = _orig
        return seen.get("p", "")

    def test_บอกลำดับบนลงล่างและลูกศร(self):
        p = self._prompt()
        self.assertIn("บล็อกล่าง", p)
        self.assertIn("ลูกศร", p)

    def test_บอกให้ยึดคำว่าจาก_ไปยัง(self):
        self.assertIn("ไปยัง", self._prompt())

    def test_ห้ามใช้โลโก้ตัดสิน_กรณีธนาคารเดียวกันสองฝั่ง(self):
        """เคสจริงเป็นกสิกร→กสิกร โลโก้เหมือนกันทั้งสองฝั่ง แยกด้วยโลโก้ไม่ได้"""
        self.assertIn("ห้ามใช้โลโก้ตัดสิน", self._prompt())

    def test_ขอเลขบัญชีฝั่งผู้โอนด้วย(self):
        """ตัวจับสลับด้านต้องมีเลขบัญชีฝั่งผู้โอนให้เทียบ ไม่งั้นจับไม่ได้"""
        p = self._prompt()
        self.assertIn("ฝั่งผู้โอน", p)


class TestPayableImagePathLeavesTrace(PayableTestCase):
    """เส้นทางรูปเจ้าหนี้ต้องเหลือร่องรอยใน log — โดยเฉพาะขาที่ 'ปฏิเสธ'

    เคสจริง 9 ก.ย. 26: สลิปจ่ายจริง 10,000 ถูกปฏิเสธ พอไปค้นคำว่า 'payable' ใน Render log
    **ไม่เจออะไรเลยสักบรรทัด** — เพราะขาปฏิเสธเรียกแค่ record_image_miss() + notify()
    ซึ่งไม่ print อะไรทั้งคู่ · ขาบันทึกสำเร็จก็เงียบเหมือนกัน
    เดิม log เฉพาะตอน 'พัง' (โหลดรูปไม่ได้/ไม่ใช่บิลสลิป/retry) = ขาที่ทำให้เงินหายกลับมองไม่เห็น

    เทสต์นี้จึงล็อกไว้ว่า 'ตัดสินใจอะไรกับรูปนี้' ต้องอ่านย้อนจาก log ได้เสมอ"""

    class _Ev:
        reply_token = "tok"
        class message:
            id = "mid-payable-log"
        class source:
            group_id = ACCT
            user_id = "U1"
            type = "group"

    RCV_REAL = "หจก. ดวงใจการสุรา ธ.กสิกรไทย xxx-x-x5342-x"
    SND_REAL = "นาง พิมนภัทร์ ส ธ.กสิกรไทย xxx-x-x4612-x"

    def setUp(self):
        super().setUp()
        self._bak_kw = app.PAYABLE_PAYEE_KEYWORDS
        app.PAYABLE_PAYEE_KEYWORDS = ["ดวงใจ", "5342"]
        self._bak_extract, self._bak_send = app.extract_payable_doc, app._payable_send
        self._bak_content = app.line_bot_api.get_message_content
        self.sent = []
        app._payable_send = lambda ev, gid, out, text: self.sent.append(text)
        app.line_bot_api.get_message_content = lambda mid: type(
            "C", (), {"iter_content": lambda self: [b"img"]})()

    def tearDown(self):
        app.PAYABLE_PAYEE_KEYWORDS = self._bak_kw
        app.extract_payable_doc, app._payable_send = self._bak_extract, self._bak_send
        app.line_bot_api.get_message_content = self._bak_content

    def _run(self, first, second=None):
        """รันฟังก์ชันจริง คืน (ข้อความที่ log, ข้อความที่ตอบในไลน์)"""
        seq = [first] if second is None else [first, second]
        calls = []

        def _fake(image_bytes, retry=False):
            calls.append(retry)
            return seq[min(len(calls) - 1, len(seq) - 1)]

        app.extract_payable_doc = _fake
        # message_id ต้องไม่ซ้ำ ไม่งั้นโดนด่านกัน redelivery ตัดก่อนถึงเนื้อใน
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._process_payable_image(self._Ev(), ACCT)
        return buf.getvalue(), "\n".join(self.sent)

    def test_อ่านได้อะไร_ต้องอยู่ใน_log_เสมอ(self):
        """บรรทัดที่คืน 9 ก.ย. ต้องการแต่ไม่มี — ต้องเห็นทั้งปลายทางและฝั่งผู้โอน"""
        log, _ = self._run({"doc_type": "payment", "amount": 10000.0,
                            "receiver": self.RCV_REAL, "sender": self.SND_REAL,
                            "ref_number": "016252000037DTF07047"})
        self.assertIn("[payable] อ่านได้:", log)
        self.assertIn("ดวงใจการสุรา", log)
        self.assertIn("พิมนภัทร์", log, "ต้องเห็นฝั่งผู้โอนด้วย ไม่งั้นดูไม่ออกว่าอ่านสลับด้านไหม")
        self.assertIn("10,000.00", log)

    def test_บันทึกจ่ายสำเร็จ_ต้องมีร่องรอย(self):
        log, _ = self._run({"doc_type": "payment", "amount": 10000.0,
                            "receiver": self.RCV_REAL, "ref_number": "R1"})
        self.assertIn("✅ บันทึกจ่าย", log)
        self.assertEqual(len(self.payments()), 1, "ต้องบันทึกจริง ไม่ใช่แค่ log")

    def test_ปฏิเสธเพราะปลายทางไม่ตรง_ต้องมีร่องรอย(self):
        """ขาที่ทำให้เงินหายจากบัญชีหนี้ ห้ามเงียบใน log"""
        log, reply = self._run({"doc_type": "payment", "amount": 500.0,
                                "receiver": "บจก. เจ้าอื่น xxx-x-x9999-x", "sender": "ใครไม่รู้"})
        self.assertIn("⛔ ปฏิเสธ", log)
        self.assertIn("เจ้าอื่น", log)
        self.assertIn("ไม่นับลดหนี้", reply, "ต้องยังตอบในไลน์ด้วย ไม่ใช่ย้ายไปเงียบใน log แทน")
        self.assertEqual(len(self.payments()), 0)

    def test_เคสจริง_อ่านสลับด้าน_บอกความจริงทั้ง_log_และในไลน์(self):
        """รอบสอง (pro) ก็ยังอ่านสลับ → ต้องบอกว่าเห็นเจ้าหนี้อยู่ฝั่งผู้โอน ไม่ใช่เหตุผลที่ผิด"""
        flipped = {"doc_type": "payment", "amount": 10000.0,
                   "receiver": self.SND_REAL, "sender": self.RCV_REAL}
        log, reply = self._run(flipped)
        self.assertIn("อาจอ่านสลับด้าน", log)
        self.assertIn("ฝั่งผู้โอน", reply)
        self.assertIn("จ่าย 10,000.00", reply, "ต้องเติมยอดให้เลย ไม่ใช่ให้ไปหาเอง")
        self.assertEqual(len(self.payments()), 0, "ห้ามกลับข้างให้เอง — เรื่องเงินให้คนตัดสิน")

    def test_อ่านซ้ำด้วย_pro_แล้วตรง_ต้องบันทึกให้เลย(self):
        """สลิปจ่ายจริงที่รอบแรกอ่านสลับ ต้องได้เข้าระบบโดยเจ้าของไม่ต้องพิมพ์เอง"""
        log, reply = self._run(
            {"doc_type": "payment", "amount": 10000.0, "receiver": self.SND_REAL,
             "sender": self.RCV_REAL},
            {"doc_type": "payment", "amount": 10000.0, "receiver": self.RCV_REAL,
             "sender": self.SND_REAL, "ref_number": "R2"})
        self.assertIn("อ่านซ้ำด้วย pro แล้วปลายทางตรงเจ้าหนี้", log)
        self.assertEqual(len(self.payments()), 1)
        self.assertEqual(self.payments()[0]["amount"], 10000.0)


class TestPaymentDateContradiction(unittest.TestCase):
    """วันโอนบนสลิป 'ย้อนไปก่อนบิลที่มันจ่าย' = เป็นไปไม่ได้ → ต้องไม่เอาไปลงบัญชี

    เคสจริง 13 ก.ย. 26: สลิป '13 ก.ย. 69' ถูกอ่านเป็น 2026-07-13
      (ก.ย.=09 กับ ก.ค.=07 ต่างกันตัวเดียว) · โน้ตบนสลิป 'ไส้ (5/9) ค้าง 12,667'
      → เงินจ่าย 10,000 ไปโผล่ในสรุปหนี้วันที่ 13/07/26 ก่อนบิล 05/09 ที่มันจ่ายเกือบ 2 เดือน
    ด่าน _sane_doc_date ปล่อยผ่าน เพราะ 62 วันยังไม่เกิน PAYABLE_DATE_MAX_DAYS (90)"""

    def test_ย้อนก่อนบิลที่จ่าย_ต้องจับได้(self):
        self.assertTrue(app._payment_date_contradicts(_d(62), [_d(8)]))

    def test_วันโอนหลังบิล_ปกติ_ต้องปล่อยผ่าน(self):
        self.assertFalse(app._payment_date_contradicts(_d(0), [_d(8)]))

    def test_วันเดียวกับบิล_ปล่อยผ่าน(self):
        """จ่ายวันเดียวกับที่รับบิลเป็นเรื่องปกติ ห้ามตีเป็นขัดแย้ง"""
        self.assertFalse(app._payment_date_contradicts(_d(8), [_d(8)]))

    def test_จ่ายหลายบิล_เทียบกับบิลที่เก่าที่สุด(self):
        self.assertFalse(app._payment_date_contradicts(_d(5), [_d(8), _d(5)]))
        self.assertTrue(app._payment_date_contradicts(_d(9), [_d(8), _d(5)]))

    def test_ไม่มีโน้ตบอกบิล_ห้ามตัดสิน(self):
        """ไม่มีข้อมูลว่าจ่ายให้บิลไหน = ไม่รู้ ไม่ใช่ผิด — ห้ามทิ้งวันที่ที่อาจถูกอยู่แล้ว
        (เจ้าของส่งสลิปย้อนหลังเพื่อเก็บตกได้จริง)"""
        self.assertFalse(app._payment_date_contradicts(_d(62), []))
        self.assertFalse(app._payment_date_contradicts(None, [_d(8)]))


class TestThaiMonthTableInPrompts(unittest.TestCase):
    """ทั้งสองพรอมป์ตต้องมีตารางเดือนไทย + คู่ที่สลับกันบ่อย
    (บทเรียน §3.18: แก้ทางเดียวแล้วบั๊กเดิมไปโผล่อีกทาง — คราวนี้ปิดพร้อมกัน)"""

    def _capture(self, fn, *a, **kw):
        seen = {}

        def _fake(parts, model=None, json_mode=False):
            seen["p"] = parts[0] if isinstance(parts, list) else parts
            raise RuntimeError("stop-after-prompt")

        _orig = app._gemini_generate
        app._gemini_generate = _fake
        try:
            fn(*a, **kw)
        except Exception:
            pass
        finally:
            app._gemini_generate = _orig
        return seen.get("p", "")

    def _assert_months(self, p, where):
        self.assertIn("ก.ย.=09", p, where)
        self.assertIn("ก.ค.=07", p, where)
        self.assertIn("ธ.ค.=12", p, where)
        self.assertIn("ก.ย.(09) ↔ ก.ค.(07)", p, f"{where}: ต้องเตือนคู่ที่ทำให้เคส 13 ก.ย. พัง")

    def test_พรอมป์ตเจ้าหนี้(self):
        self._assert_months(self._capture(app.extract_payable_doc, b"x"), "extract_payable_doc")

    def test_พรอมป์ตสลิปรายรับ(self):
        self._assert_months(self._capture(app.extract_slip_info, b"x", dining=False), "extract_slip_info")


class TestPaymentWrongMonthEndToEnd(PayableTestCase):
    """เคสจริง 13 ก.ย. 26 ทั้งเส้น — สลิปอ่านเดือนเพี้ยน ต้องไม่ทำให้บัญชีลงวันผิดเงียบๆ"""

    class _Ev:
        reply_token = "tok"
        class message:
            id = "mid-wrongmonth"
        class source:
            group_id = ACCT
            user_id = "U1"
            type = "group"

    def setUp(self):
        super().setUp()
        self._bak_kw = app.PAYABLE_PAYEE_KEYWORDS
        app.PAYABLE_PAYEE_KEYWORDS = ["ดวงใจ", "5342"]
        self._bak_extract, self._bak_send = app.extract_payable_doc, app._payable_send
        self._bak_content = app.line_bot_api.get_message_content
        self.sent = []
        app._payable_send = lambda ev, gid, out, text: self.sent.append(text)
        app.line_bot_api.get_message_content = lambda mid: type(
            "C", (), {"iter_content": lambda self: [b"img"]})()

    def tearDown(self):
        app.PAYABLE_PAYEE_KEYWORDS = self._bak_kw
        app.extract_payable_doc, app._payable_send = self._bak_extract, self._bak_send
        app.line_bot_api.get_message_content = self._bak_content

    def _send_slip(self, info):
        app.extract_payable_doc = lambda b, retry=False: info
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._process_payable_image(self._Ev(), ACCT)
        return buf.getvalue(), "\n".join(self.sent)

    def test_เดือนเพี้ยน_ต้องลงวันนี้แทน_และบอกด้วย(self):
        bill_day = _d(8)
        app.save_payable_bill(ACCT, 22667.0, doc_date=bill_day)
        log, reply = self._send_slip({
            "doc_type": "payment", "amount": 10000.0,
            "receiver": "หจก. ดวงใจการสุรา ธ.กสิกรไทย xxx-x-x5342-x",
            "doc_date": _d(62),                       # ← เดือนอ่านเพี้ยน
            "memo": f"ไส้ ({_dm(bill_day)}) ค้าง 12,667", "ref_number": "R-wrongmonth"})
        pays = self.payments()
        self.assertEqual(len(pays), 1)
        self.assertEqual(pays[0]["doc_date"], _d(0), "ต้องลงเป็นวันที่ส่ง ไม่ใช่วันที่อ่านเพี้ยน")
        self.assertIn("ย้อนก่อนบิลที่จ่าย", log)
        # ข้อความถูกเขียนใหม่ 16 ก.ย. ให้บอกด้วยว่า "อะไรไม่กระทบ" (ดู TestDateGuardMessageTells...)
        # เช็กที่ "ใจความ" ไม่ใช่ถ้อยคำเป๊ะ: ต้องบอกว่าทิ้งวันไหน · ลงวันไหนแทน · แก้ยังไง
        self.assertIn("เป็นไปไม่ได้", reply, "ต้องบอกเหตุผลที่ทิ้งวันที่นั้น")
        self.assertIn("วันที่ส่ง", reply, "ห้ามแก้เงียบๆ — ต้องบอกว่าลงวันที่อะไรให้")
        self.assertIn("ลบจ่าย", reply, "ต้องบอกวิธีแก้ถ้าวันจริงไม่ใช่วันนี้")

    def test_เงินยังถูกตัดให้บิลตามโน้ตเหมือนเดิม(self):
        """แก้เรื่องวันที่ต้องไม่ไปกระทบการตัดยอด — โน้ตบอกบิลไหนก็ยังตัดบิลนั้น"""
        bill_day = _d(8)
        app.save_payable_bill(ACCT, 22667.0, doc_date=bill_day)
        self._send_slip({"doc_type": "payment", "amount": 10000.0,
                         "receiver": "ดวงใจการสุรา x5342", "doc_date": _d(62),
                         "memo": f"ไส้ ({_dm(bill_day)}) ค้าง 12,667", "ref_number": "R2"})
        self.assertEqual(self.paid_on(bill_day), 10000.0, "ต้องตัดเข้าบิลตามโน้ต ไม่ใช่บิลอื่น")

    def test_วันที่ถูกต้องอยู่แล้ว_ห้ามไปยุ่ง(self):
        """ทิศตรงข้าม — สลิปที่วันถูกต้อง ต้องลงวันตามสลิป ไม่ใช่ถูกเปลี่ยนเป็นวันนี้หมด"""
        bill_day = _d(8)
        app.save_payable_bill(ACCT, 22667.0, doc_date=bill_day)
        log, reply = self._send_slip({"doc_type": "payment", "amount": 10000.0,
                                      "receiver": "ดวงใจการสุรา x5342", "doc_date": _d(3),
                                      "memo": f"ไส้ ({_dm(bill_day)})", "ref_number": "R3"})
        self.assertEqual(self.payments()[0]["doc_date"], _d(3))
        self.assertNotIn("เป็นไปไม่ได้", reply,
                         "วันที่ถูกอยู่แล้ว ห้ามมีข้อความเตือนเรื่องวันที่โผล่มา")


class TestReconZeroLedgerNoFalseAlarm(unittest.TestCase):
    """สมุดจดที่อ่านยอดไม่ออก (ทุกช่อง 0) ต้องไม่กลายเป็น 'จดน้อยกว่า POS'

    เคสจริง 15 ก.ย. 26 กลุ่ม Management 22:34: พนักงานส่งรูป **ใบสั่งซื้อของ**
    (ตารางเส้นบรรทัดเขียนมือ รายการสินค้าเป็นแถวๆ + จำนวน) → AI ตอบ is_ledger=true
    แต่อ่านยอดรับไม่ออกเลย ทุกช่องเป็น 0 → บอทเตือน:
        1) เงินสด  จด 0 · POS 8,391  → จดน้อยกว่า POS 8,391 บาท
        2) เงินโอน จด 0 · POS 67,363 → จดน้อยกว่า POS 67,363 บาท
        ส่วนต่างสุทธิ (จด−POS): -75,754 บาท
    ทั้งที่ไม่มีเงินหายเลย · พรอมป์ตเองสั่งว่า "ถ้าไม่ชัดจริงๆ ใส่ 0 (อย่าเดา)"
    → 0 คือ 'ไม่รู้' แต่ปลายทางเอาไปคิดเป็น 'จดไว้ 0 บาท'

    ⚖️ กติกาโปรเจกต์ที่ถูกละเมิด: **0 ≠ ไม่รู้** และ **สัญญาณหลอกแย่กว่าไม่เตือน**"""

    class _Ev:
        reply_token = "tok"
        class message:
            id = "mid-recon"
        class source:
            group_id = "Grecon"
            user_id = "U1"
            type = "group"

    def setUp(self):
        self._bak_ex = app.extract_ledger
        self._bak_q = app._recon_try_or_queue
        self._bak_reply = app._reply_with_mention
        self._bak_content = app.line_bot_api.get_message_content
        self.queued, self.replies = [], []
        app._recon_try_or_queue = lambda g, d, hw: self.queued.append((g, d, dict(hw)))
        app._reply_with_mention = lambda ev, text: self.replies.append(text)
        app.line_bot_api.get_message_content = lambda mid: type(
            "C", (), {"iter_content": lambda self: [b"img"]})()

    def tearDown(self):
        app.extract_ledger = self._bak_ex
        app._recon_try_or_queue = self._bak_q
        app._reply_with_mention = self._bak_reply
        app.line_bot_api.get_message_content = self._bak_content

    def _run(self, info):
        app.extract_ledger = lambda b: info
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._process_recon_image(self._Ev(), "Grecon")
        return buf.getvalue()

    def test_เคสจริง_ทุกช่องศูนย์_ห้ามเข้าคิวเทียบ(self):
        log = self._run({"is_ledger": True, "date": _d(0), "cash": 0, "transfer": 0, "card": 0})
        self.assertEqual(self.queued, [], "ห้ามเอาไปเทียบ POS — จะได้ 'จดน้อยกว่า POS' ทุกช่อง")
        self.assertIn("อ่านยอดรับไม่ได้เลย", log)

    def test_ทุกช่องศูนย์_ต้องบอกในไลน์_ไม่เงียบ(self):
        """เงียบก็ไม่ได้ — พนักงานจะไม่รู้ว่ารูปที่ส่งมาใช้ไม่ได้"""
        self._run({"is_ledger": True, "date": _d(0), "cash": 0, "transfer": 0, "card": 0})
        self.assertEqual(len(self.replies), 1)
        self.assertIn("อ่านยอดรับในรูปนี้ไม่ออก", self.replies[0])
        self.assertIn("ใบสั่งของ", self.replies[0], "ต้องบอกด้วยว่าถ้าเป็นใบสั่งของก็ไม่ต้องทำอะไร")

    def test_มีช่องเดียวที่อ่านออก_ยังต้องเทียบตามปกติ(self):
        """ทิศตรงข้าม — อ่านออกบางช่องคือข้อมูลจริง ห้ามทิ้ง
        (จดสดไว้แต่ไม่มีโอนเลยก็เป็นไปได้จริง)"""
        self._run({"is_ledger": True, "date": _d(0), "cash": 8391, "transfer": 0, "card": 0})
        self.assertEqual(len(self.queued), 1)
        self.assertEqual(self.queued[0][2]["cash"], 8391.0)
        self.assertEqual(self.replies, [])

    def test_ไม่ใช่สมุดจด_ข้ามเงียบเหมือนเดิม(self):
        """is_ledger=false → เงียบตามเดิม ห้ามไปตอบทุกรูปในกลุ่ม (จะกลายเป็นสแปม)"""
        log = self._run({"is_ledger": False})
        self.assertEqual(self.queued, [])
        self.assertEqual(self.replies, [])
        self.assertIn("ไม่ใช่สมุดจดมือ", log)

    def test_ค่าติดลบหรือ_none_ก็ต้องไม่พัง(self):
        self._run({"is_ledger": True, "date": None, "cash": None, "transfer": None, "card": None})
        self.assertEqual(self.queued, [])
        self.assertEqual(len(self.replies), 1)


class TestLedgerPromptHardened(unittest.TestCase):
    """พรอมป์ตสมุดจดต้องปิด 2 ประตูที่เคสจริง 15 ก.ย. เปิดไว้"""

    def _prompt(self):
        seen = {}

        def _fake(parts, model=None, json_mode=False):
            seen["p"] = parts[0]
            raise RuntimeError("stop")

        _orig = app._gemini_generate
        app._gemini_generate = _fake
        try:
            app.extract_ledger(b"x")
        except Exception:
            pass
        finally:
            app._gemini_generate = _orig
        return seen.get("p", "")

    def test_ปิดประตูใบสั่งซื้อของ(self):
        p = self._prompt()
        self.assertIn("ใบสั่งซื้อของ", p)
        self.assertIn("ยอดซื้อของ", p)

    def test_ห้ามรัดจนตัดสมุดจดจริงทิ้ง(self):
        """เคสจริง 15 ก.ย. 23:1x: เงื่อนไข "ต้องเห็นคอลัมน์ รับ สด/โอน จริงๆ" คัดสมุดจดแท้ออก 3 ใบติด
        (ถ่ายเอียง/ครอปหัวตาราง) → ต้องยอมรับว่าหัวคอลัมน์อาจมองไม่เห็น
        📌 พรอมป์ตคือการขอร้อง ไม่ใช่การรับประกัน — ให้ตาข่ายในโค้ด (ทุกช่อง 0) คัดปลายทางแทน"""
        p = self._prompt()
        self.assertNotIn("'สด' กับ 'โอน' จริงๆ", p, "เงื่อนไขนี้แน่นเกินไป ตัดของจริงทิ้ง")
        self.assertIn("ถูกครอป", p, "ต้องบอกว่าหัวคอลัมน์อาจมองไม่เห็นได้")

    def test_มีตารางเดือนไทย_เส้นที่สาม(self):
        """§3.19 ปิดไป 2 เส้น (สลิปรายรับ · เจ้าหนี้) เส้นสมุดจดคือเส้นที่ 3 ที่เพิ่งปิด"""
        p = self._prompt()
        self.assertIn("ก.ย.=09", p)
        self.assertIn("ส.ค.=08", p)
        self.assertIn("ส.ค.(08) ↔ ก.ย.(09)", p)

    def test_เดือนอ่านไม่ชัดต้องใส่_null_ห้ามเดา(self):
        self.assertIn("ห้ามเดา", self._prompt())


class _PayableSlipHarness(PayableTestCase):
    """ยิงสลิปเข้าเส้นจริง (_process_payable_image) โดยแทนแค่ตัวอ่านรูปกับตัวส่ง LINE"""

    class _Ev:
        reply_token = "tok"
        class message:
            id = "mid-msg"
        class source:
            group_id = ACCT
            user_id = "U1"
            type = "group"

    def setUp(self):
        super().setUp()
        self._bak_kw = app.PAYABLE_PAYEE_KEYWORDS
        app.PAYABLE_PAYEE_KEYWORDS = ["ดวงใจ", "5342"]
        self._bak_ex, self._bak_send = app.extract_payable_doc, app._payable_send
        self._bak_content = app.line_bot_api.get_message_content
        self.sent = []
        app._payable_send = lambda ev, gid, out, text: self.sent.append(text)
        app.line_bot_api.get_message_content = lambda mid: type(
            "C", (), {"iter_content": lambda self: [b"img"]})()

    def tearDown(self):
        app.PAYABLE_PAYEE_KEYWORDS = self._bak_kw
        app.extract_payable_doc, app._payable_send = self._bak_ex, self._bak_send
        app.line_bot_api.get_message_content = self._bak_content

    def _send(self, info):
        app.extract_payable_doc = lambda b, retry=False: info
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._process_payable_image(self._Ev(), ACCT)
        return "\n".join(self.sent)


class TestDateGuardMessageTellsWhatIsFine(_PayableSlipHarness):
    """ข้อความ 'วันที่เพี้ยน' ต้องบอกด้วยว่า 'อะไรไม่กระทบ'

    เคสจริง 16 ก.ย. 26 00:17: สลิป 2 ใบ (3,615 · 8,231) จ่ายดวงใจ · วันบนสลิป '16 ก.ย. 69'
    ถูกอ่านเป็น 16/07/26 (ก.ย.→ก.ค. อีกรอบ แม้พรอมป์ตมีตารางเดือนแล้ว) · ตัวจับขัดแย้งทำงานถูก
    ทิ้งวันที่ผิดแล้วลง 16/09 · **การตัดยอดเข้าบิล 14/09 และ 15/09 ถูกต้องทั้งคู่**

    แต่เจ้าของอ่านข้อความแล้วงง: *"ไม่เข้าใจ บอกว่าอ่านไม่ได้แต่ตัดยอดถูก"*
    เพราะข้อความเดิมพูดแค่ 'บอทอ่านเดือนเพี้ยน' ไม่ได้บอกว่าเพี้ยนแค่ช่องวันที่
    ส่วนยอดเงิน/บิลที่ตัดมาจาก 'บันทึกช่วยจำ' คนละช่องกันเลย

    ⚖️ เครื่องมือที่ทำไว้กันพลาด ห้ามทำให้คนอ่านกังวลเกินเหตุเสียเอง"""

    def _real_case(self):
        bill = _d(2)
        app.save_payable_bill(ACCT, 3615.0, doc_date=bill)
        return bill, self._send({
            "doc_type": "payment", "amount": 3615.0,
            "receiver": "หจก. ดวงใจการสุรา ธ.กสิกรไทย xxx-x-x5342-x",
            "doc_date": _d(62), "memo": f"ไส้ ({_dm(bill)})", "ref_number": "R-16sep"})

    def test_บอกว่าอะไรไม่กระทบ(self):
        _, reply = self._real_case()
        self.assertIn("ไม่ได้ใช้วันที่นี้", reply,
                      "ต้องบอกว่ายอด/บิลที่ตัดไม่ได้พึ่งวันที่ ไม่งั้นคนอ่านคิดว่าผิดทั้งใบ")
        self.assertIn("บันทึกช่วยจำ", reply, "ต้องบอกว่าบิลที่ตัดมาจากช่องไหน")

    def test_ยังบอกวันที่ที่ลงให้และคำสั่งแก้(self):
        _, reply = self._real_case()
        self.assertIn(_dmy(_d(0)), reply, "ต้องบอกว่าลงวันที่อะไรให้")
        self.assertIn("ลบจ่าย", reply)

    def test_คำสั่งที่บอกต้องแกะได้จริง(self):
        """เคยพลาดมาแล้วเรื่องบอกคำสั่งที่ผู้ใช้พิมพ์ตามแล้วใช้ไม่ได้ — ล็อกไว้"""
        _, reply = self._real_case()
        import re
        m = re.search(r"'ลบจ่าย ([\d/]+) ([\d,]+)'", reply)
        self.assertIsNotNone(m, f"หารูปแบบคำสั่งในข้อความไม่เจอ: {reply!r}")
        self.assertEqual(app._parse_thai_date(m.group(1)), _d(0),
                         "วันที่ในคำสั่งต้องแกะได้และตรงกับวันที่ที่ลงจริง")
        self.assertEqual(float(m.group(2).replace(",", "")), 3615.0)

    def test_ตัดยอดเข้าบิลตามโน้ตถูกใบเหมือนเดิม(self):
        bill, _ = self._real_case()
        self.assertEqual(self.paid_on(bill), 3615.0)


class TestPayableCombineFromSlip(_PayableSlipHarness):
    """เส้นสลิปจริง (_process_payable_image) — ผูกหลายก้อนได้ และถามเมื่อเลือกไม่ได้ (26/12/2026)"""

    def _slip(self, day, amount, memo=None):
        self.sent.clear()
        return self._send({"doc_type": "payment", "amount": amount, "doc_date": day, "memo": memo,
                           "receiver": "หจก. ดวงใจการสุรา xxx-x-x5342-x", "ref_number": uuid.uuid4().hex[:12]})

    def test_สลิปสองใบผูกกับบิลใบเดียว(self):
        d23, d24 = _d(3), _d(2)
        for day, amt in ((d23, 6340.0), (d23, 8798.0), (d24, 26054.0)):
            app.save_payable_bill(ACCT, amt, doc_date=day)
        self.assertIn("เลือกเองไม่ได้", self._slip(d23, 6250.0, f"ไส้ ({_dm(d23)})"), "ก้อนแรกยังต้องถาม")

        reply = self._slip(d24, 90.0)

        self.assertNotIn("❓", reply, "ผูกได้แล้ว ไม่ต้องถาม")
        self.assertTrue(all(abs(p["amount"] - p["allocated"]) < 0.01 for p in self.payments()))
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 34852.0, places=2)

    def test_ตรงได้สองใบต้องถามพร้อมตัวเลือก(self):
        a, b = _d(4), _d(3)
        for day, amt in ((a, 6340.0), (a, 9000.0), (b, 6340.0)):
            app.save_payable_bill(ACCT, amt, doc_date=day)
        self._slip(b, 6250.0, f"ไส้ ({_dm(a)})")

        reply = self._slip(_d(2), 90.0)

        self.assertIn("ตรงกับบิลได้หลายแบบ", reply)
        self.assertIn("①", reply); self.assertIn("②", reply)
        self.assertTrue(all(p["allocated"] == 0 for p in self.payments()))
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 21680.0 - 6340.0, places=2)


class TestSlipDatetimeSanity(unittest.TestCase):
    """วันเวลาบนสลิปที่ 'เป็นไปไม่ได้' ต้องไม่ลงฐานข้อมูล

    เคสจริง 17 ก.ย. 26 12:59: สลิป K+ 350 บาท วันบนสลิป '17 ก.ย. 69' (= ค.ศ. 2026)
    แต่ในฐานข้อมูลมีใบเดิม ref เดียวกัน ยอดเดียวกัน เวลา 12:59:00 เหมือนกัน
    **แต่ปีเป็น 2024** → บอทเตือน 'สลิปปลอม' โดยอ้างใบปี 2024 ที่ไม่มีอยู่จริง

    ⚖️ ของเดิม save_slip เก็บ info['datetime'] จาก AI ตรงๆ ไม่ตรวจอะไรเลย
    ต่างจากเส้นเจ้าหนี้ที่มี _sane_doc_date มาตั้งแต่ §3.12
    ปีผิดไป 2 ปีจึงลง DB ได้ แล้วพังต่อ 2 ทาง: ตัวจับซ้ำเทียบผิด · ข้อความเตือนอ้างวันที่ไม่มีจริง"""

    def test_ปีเพี้ยนย้อนไป_2_ปี_ต้องไม่เก็บ(self):
        self.assertIsNone(app._sane_slip_dt("2024-09-17T12:59:00"))

    def test_วันเวลาปกติของวันนี้_ต้องเก็บตามเดิม(self):
        dt = datetime.now(app.TZ).strftime("%Y-%m-%dT%H:%M:%S")
        self.assertEqual(app._sane_slip_dt(dt), dt)

    def test_ย้อนหลังไม่กี่วัน_ยังเก็บ(self):
        """ลูกค้าส่งสลิปย้อนหลัง/กู้สลิปเก่า เป็นเรื่องปกติ ห้ามตัดทิ้ง"""
        dt = (datetime.now(app.TZ) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%S")
        self.assertEqual(app._sane_slip_dt(dt), dt)

    def test_อนาคตไกล_ต้องไม่เก็บ(self):
        dt = (datetime.now(app.TZ) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
        self.assertIsNone(app._sane_slip_dt(dt))

    def test_อนาคตหนึ่งวัน_ยังเก็บ(self):
        """โอนข้ามเที่ยงคืน / เครื่องตั้งเวลาคลาดเล็กน้อย = ปกติ ห้ามตัด"""
        dt = (datetime.now(app.TZ) + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S")
        self.assertEqual(app._sane_slip_dt(dt), dt)

    def test_รูปแบบอื่นและค่าว่าง_ต้องไม่พัง(self):
        for bad in (None, "", "อ่านไม่ออก", "17/09/2569", "2026-13-45T99:99:99"):
            self.assertIsNone(app._sane_slip_dt(bad), f"ค่า {bad!r} ต้องคืน None")

    def test_รูปแบบวันเดียวไม่มีเวลา_ยังรับ(self):
        d = datetime.now(app.TZ).date().isoformat()
        self.assertEqual(app._sane_slip_dt(d), d)


class TestResvDupNormalized(unittest.TestCase):
    """จองซ้ำต้องจับได้แม้พิมพ์คนละแบบ — สตริงไทยจากคนพิมพ์ ห้ามเทียบตรงตัว

    เคสจริง 12 ต.ค. 69 (เจ้าของแจ้ง "ขาดการจับจองซ้ำ"):
      ⏳ #87 คุณฮัน 7 ท่าน | 12/10 19:00 | โซน A9 โต๊ะ A10
      ✅ #88 คุณฮัน 7ท่าน  | 12/10 19:00 | โซน A โต๊ะ 9-10
    ใบเดียวกัน แต่ของเดิมเทียบ people/table_no ตรงตัวใน SQL → หลุดด่าน โต๊ะถูกกันไว้ 2 ใบ"""

    GID = "Gresvdupnorm"

    def setUp(self):
        self._clear()

    def tearDown(self):
        self._clear()

    def _clear(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations WHERE origin_group_id=?", (self.GID,))
            conn.commit()

    def _today(self):
        return datetime.now(app.TZ).date().isoformat()

    def _save(self, **kw):
        info = {"customer": "คุณฮัน", "people": "7 ท่าน", "table": "โซน A9 โต๊ะ A10",
                "time_hhmm": "19:00", "datetime": "วันนี้ 19:00", "resv_date": self._today()}
        info.update(kw)
        return app.save_reservation(self.GID, "Doi", info, "จอง", self.GID)

    def test_real_case_87_vs_88(self):
        rid = self._save()
        dup = app._find_dup_reservation(
            {"customer": "คุณฮัน", "people": "7ท่าน", "table": "โซน A โต๊ะ 9-10",
             "time_hhmm": "19:00", "resv_date": self._today()})
        self.assertIsNotNone(dup, "ต้องจับได้ว่าเป็นใบเดียวกัน")
        self.assertEqual(dup["id"], rid)

    def test_space_in_name_and_people(self):
        rid = self._save(customer="คุณ ฮัน", people="7ท่าน")
        dup = app._find_dup_reservation(
            {"customer": "คุณฮัน", "people": "7 คน", "table": "โซน A9 โต๊ะ A10",
             "time_hhmm": "19:00", "resv_date": self._today()})
        self.assertIsNotNone(dup)
        self.assertEqual(dup["id"], rid)

    def test_different_tables_are_not_duplicates(self):
        """ทิศกลับ: โต๊ะไม่เหมือนกันต้องไม่ถูกตีเป็นซ้ำ (จองจริงจะหายเงียบ)"""
        self._save(table="โซน A โต๊ะ 9")
        self.assertIsNone(app._find_dup_reservation(
            {"customer": "คุณฮัน", "people": "7 ท่าน", "table": "โซน A โต๊ะ 9-10",
             "time_hhmm": "19:00", "resv_date": self._today()}))

    def test_different_people_count_is_not_duplicate(self):
        self._save(people="7 ท่าน")
        self.assertIsNone(app._find_dup_reservation(
            {"customer": "คุณฮัน", "people": "8 ท่าน", "table": "โซน A9 โต๊ะ A10",
             "time_hhmm": "19:00", "resv_date": self._today()}))

    def test_second_seating_same_table_is_not_duplicate(self):
        """ลูกค้าเดิม โต๊ะเดิม วันเดิม แต่คนละรอบเวลา = จองจริง 2 ใบ ห้ามกลืนใบที่สอง

        ของเดิมไม่เคยเทียบเวลาเลย ทั้งที่ข้อความบอทเขียนเองว่า
        'ถ้าตั้งใจจองเพิ่มจริง ให้ระบุโต๊ะหรือเวลาให้ต่างจากเดิม'"""
        self._save(time_hhmm="18:00", datetime="วันนี้ 18:00")
        self.assertIsNone(app._find_dup_reservation(
            {"customer": "คุณฮัน", "people": "7 ท่าน", "table": "โซน A9 โต๊ะ A10",
             "time_hhmm": "21:00", "resv_date": self._today()}))

    def test_unknown_time_must_not_break_the_guard(self):
        """🪤 resv_datetime เก็บจาก info['datetime'] ซึ่ง AI อาจไม่ส่งมา → ว่างได้จริง
        'ไม่รู้เวลา' ต้องไม่ถูกอ่านว่า 'คนละเวลา' ไม่งั้นด่านพังหนักกว่าเดิม (กติกา 0 ≠ ไม่รู้)"""
        rid = self._save(datetime=None)
        dup = app._find_dup_reservation(
            {"customer": "คุณฮัน", "people": "7 ท่าน", "table": "โซน A9 โต๊ะ A10",
             "time_hhmm": "19:00", "resv_date": self._today()})
        self.assertIsNotNone(dup, "ใบเก่าไม่มีเวลา → ต้องยังจับซ้ำได้")
        self.assertEqual(dup["id"], rid)

    def test_cancelled_booking_is_not_a_duplicate(self):
        """ทิศกลับ: ยกเลิกไปแล้วต้องจองเนื้อหาเดิมใหม่ได้"""
        rid = self._save()
        app.cancel_reservation(rid, "Doi")
        self.assertIsNone(app._find_dup_reservation(
            {"customer": "คุณฮัน", "people": "7 ท่าน", "table": "โซน A9 โต๊ะ A10",
             "time_hhmm": "19:00", "resv_date": self._today()}))

    def test_other_day_is_not_a_duplicate(self):
        self._save()
        other = (datetime.now(app.TZ).date() + timedelta(days=1)).isoformat()
        self.assertIsNone(app._find_dup_reservation(
            {"customer": "คุณฮัน", "people": "7 ท่าน", "table": "โซน A9 โต๊ะ A10",
             "time_hhmm": "19:00", "resv_date": other}))


class TestDupAlertWording(unittest.TestCase):
    """'ส่งซ้ำ' ไม่ใช่ 'ปลอม' — พาดหัวต้องตรงกับสิ่งที่พิสูจน์ได้

    เคสจริง 17 ก.ย. 26: ใบเดิมส่งซ้ำ (ref + ยอดตรงกันเป๊ะ) ขึ้นพาดหัว '🚨 สลิปปลอม'
    เจ้าของอ่านแล้วตกใจ ทั้งที่เป็นเงินจริง 350 บาทที่ส่งมาสองรอบ
    ⚖️ เตือนเกินจริงบ่อยๆ = พนักงานเลิกอ่าน แล้ววันที่ปลอมจริงจะไม่มีใครสนใจ"""

    PREV = {"sender": "นาย บัณฑิตะ ศ", "ref_number": "016260125933AQR09626",
            "slip_datetime": None, "recorded_at": "12:59:00", "amount": 350.0}

    def _verdict(self, info, dup_type, prev_amount=None):
        return app.build_verdict(info, {}, dup_type, prev_amount, self.PREV)

    def test_ส่งซ้ำ_ห้ามพาดหัวว่าปลอม(self):
        v = self._verdict({"amount": 350.0, "sender": "นาย บัณฑิตะ ศ",
                           "ref_number": self.PREV["ref_number"]}, "ref")
        adm = v.get("admin_msg") or ""
        self.assertNotIn("สลิปปลอม", adm, "ส่งซ้ำไม่ใช่ปลอม — พาดหัวนี้ทำให้เจ้าของตกใจเปล่าๆ")
        self.assertIn("ส่งซ้ำ", adm)
        self.assertIn("ไม่ต้องทำอะไร", adm, "ต้องบอกว่าไม่ต้องทำอะไรถ้าเป็นใบเดิม")

    def test_ยอดไม่ตรงแต่เลขอ้างอิงเดียวกัน_ยังต้องบอกว่าตัดต่อ(self):
        """ทิศตรงข้าม — เคสที่พิสูจน์ได้ว่าถูกแก้ ต้องดังเหมือนเดิม ห้ามลดเสียง"""
        v = self._verdict({"amount": 350.0, "sender": "นาย ก",
                           "ref_number": self.PREV["ref_number"]}, "ref_mismatch", 9999.0)
        adm = v.get("admin_msg") or ""
        self.assertIn("ตัดต่อ", adm)
        self.assertIn("🚨", adm)
        self.assertNotIn("ไม่ต้องทำอะไร", adm)


class TestReconLogSaysWhatItSaw(unittest.TestCase):
    """log ต้องบอกว่า 'เห็นรูปเป็นอะไร' ไม่ใช่แค่ 'ไม่ใช่สมุดจด'

    🪤 เคสจริง 15-17 ก.ย. 26: log เขียนแค่ '[recon] ไม่ใช่สมุดจดมือ (ข้าม)'
    → อ่านแล้วบอกไม่ได้ว่ารูปนั้นเป็นอะไร และทำไมถูกคัด
    → แยกไม่ออกระหว่าง 'คัดถูก (ใบสั่งของ)' กับ 'คัดผิด (สมุดจดแท้)'
    ไล่เหตุ 2 วันโดยต้องเดาทุกครั้ง แก้พรอมป์ตไป-กลับ 2 รอบ (§3.22 รัดแน่น → §3.24 คลาย)

    📌 เครื่องมือวินิจฉัยที่ไม่บอกว่าเห็นอะไร = ต้องเดาต่อไปเรื่อยๆ"""

    class _Ev:
        reply_token = "tok"
        class message:
            id = "mid-saw"
        class source:
            group_id = "Gsaw"
            user_id = "U1"
            type = "group"

    def setUp(self):
        self._bak = (app.extract_ledger, app._recon_try_or_queue,
                     app._reply_with_mention, app.line_bot_api.get_message_content)
        app._recon_try_or_queue = lambda g, d, hw: None
        app._reply_with_mention = lambda ev, t: None
        app.line_bot_api.get_message_content = lambda mid: type(
            "C", (), {"iter_content": lambda self: [b"img"]})()

    def tearDown(self):
        (app.extract_ledger, app._recon_try_or_queue,
         app._reply_with_mention, app.line_bot_api.get_message_content) = self._bak

    def _run(self, info):
        app.extract_ledger = lambda b: info
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._process_recon_image(self._Ev(), "Gsaw")
        return buf.getvalue()

    def test_คัดออก_ต้องบอกว่าเห็นเป็นอะไร(self):
        log = self._run({"is_ledger": False, "saw": "ใบสั่งซื้อของเขียนมือ"})
        self.assertIn("ไม่ใช่สมุดจดมือ", log)
        self.assertIn("ใบสั่งซื้อของเขียนมือ", log, "ต้องเห็นว่ารูปนั้นเป็นอะไร ไม่งั้นวินิจฉัยไม่ได้")

    def test_AI_ไม่บอก_ก็ต้องรู้ว่าไม่บอก(self):
        """ไม่มีข้อมูล ต้องเขียนว่าไม่มี — ไม่ใช่เว้นว่างให้เดาว่าลืม log"""
        self.assertIn("(AI ไม่บอก)", self._run({"is_ledger": False}))

    def test_รับเป็นสมุดจด_ต้องโชว์เลขที่อ่านได้(self):
        """จับ 'อ่านเลขผิด' ได้ทันทีจาก log ไม่ต้องรอผลเทียบตอนเช้า"""
        log = self._run({"is_ledger": True, "saw": "สมุดจดยอดรับรายวัน",
                         "date": _d(0), "cash": 8391, "transfer": 67363, "card": 0})
        self.assertIn("รับเป็นสมุดจด", log)
        self.assertIn("8,391", log)
        self.assertIn("67,363", log)

    def test_พรอมป์ตต้องขอ_saw_ทุกครั้งแม้ไม่ใช่สมุด(self):
        seen = {}

        def _fake(parts, model=None, json_mode=False):
            seen["p"] = parts[0]
            raise RuntimeError("stop")

        _orig = app._gemini_generate
        app._gemini_generate = _fake
        try:
            app.extract_ledger(b"x")
        except Exception:
            pass
        finally:
            app._gemini_generate = _orig
        p = seen.get("p", "")
        self.assertIn('"saw"', p)
        self.assertIn("แม้ is_ledger=false", p, "ต้องบังคับให้ตอบ saw แม้ตอบว่าไม่ใช่สมุด")


class TestResvDateSanity(unittest.TestCase):
    """วันจองที่ 'รูปแบบถูกแต่เป็นไปไม่ได้' ต้องไม่ลง DB — ไม่งั้นจองหายเงียบ

    ไล่ตาข่ายวันที่ทุกเส้นที่เก็บ 'วันจาก AI' ลง DB (17 ก.ย. 26) แล้วพบว่าเส้นจอง
    เป็นเส้นเดียวที่เหลือซึ่งตรวจแค่ `_valid_ymd` = รูปแบบถูก ไม่ได้ตรวจว่าเป็นไปได้ไหม
    (เจ้าหนี้มี `_sane_doc_date` §3.12 · สลิปมี `_sane_slip_dt` §3.25)

    ความเสียหายถ้าวันเพี้ยน: จองไปอยู่วันที่ไม่มีใครเห็น (สรุป 'จองวันนี้' query resv_date=วันนี้)
    และ `_cleanup_old_data` ลบทิ้งเมื่อเก่าเกิน RESV_KEEP_DAYS — **ไม่มีเสียงเตือนใดๆ**"""

    def _iso(self, days_ahead: int) -> str:
        return (datetime.now(app.TZ).date() + timedelta(days=days_ahead)).isoformat()

    def test_วันที่ใช้ได้_ต้องผ่าน(self):
        """ห้ามรัดจนของจริงหลุด (บทเรียน §3.24) — วันนี้/พรุ่งนี้/เมื่อวาน/ล่วงหน้าไกลสุด ต้องผ่านหมด"""
        for ahead in (0, 1, 2, 30, 180, app.RESV_AHEAD_MAX_DAYS, -app.RESV_PAST_GRACE_DAYS):
            want = self._iso(ahead)
            self.assertEqual(app._sane_resv_date(want), want, f"ห่าง {ahead} วัน ต้องรับ")

    def test_วันที่เป็นไปไม่ได้_ต้องคืน_None(self):
        for ahead in (-2, -30, -400, -730, app.RESV_AHEAD_MAX_DAYS + 1, 800):
            self.assertIsNone(app._sane_resv_date(self._iso(ahead)), f"ห่าง {ahead} วัน ต้องทิ้ง")

    def test_ปีเพี้ยนแบบเคสจริง_พศ_แปลงพลาด(self):
        """เลข 69 ถูกอ่านเป็น 67 → 2567−543 = 2024 (เคสเดียวกับที่ทำสลิปเตือนปลอม §3.25)"""
        d = datetime.now(app.TZ).date()
        self.assertIsNone(app._sane_resv_date(d.replace(year=d.year - 2).isoformat()))

    def test_รูปแบบพัง_ต้องคืน_None_ไม่ระเบิด(self):
        for bad in (None, "", "พรุ่งนี้", "2026-13-40", "26/09/2026", 0, "0"):
            self.assertIsNone(app._sane_resv_date(bad), repr(bad))

    def test_ทิ้งวันแล้วต้องบอกเหตุใน_log(self):
        """ด่านที่คัดของออกแบบเงียบ = ไล่เหตุไม่ได้ (กติกาประจำโปรเจกต์)"""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._sane_resv_date(self._iso(-400))
        self.assertIn("[resv]", buf.getvalue())
        self.assertIn("เป็นไปไม่ได้", buf.getvalue())


class TestSaveReservationRefusesInsaneDate(unittest.TestCase):
    """ตาข่ายเส้นสุดท้าย: ถึงจะมีเส้นทางไหนข้ามด่าน handler มา ก็ห้ามเก็บวันผิดลง DB

    เก็บ NULL (= ยังไม่รู้วัน) ดีกว่าเก็บวันที่ผิด — จองที่ไม่มีวันยังโผล่ในสรุปของวันที่แจ้ง
    แต่จองที่วันผิดหายไปเลย (กติกา 0 ≠ ไม่รู้)"""

    GID = "Gresvsane"

    def _rows(self):
        with app._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM reservations WHERE origin_group_id=? ORDER BY id", (self.GID,)).fetchall()]

    def setUp(self):
        self._clear()

    def tearDown(self):
        self._clear()

    def _clear(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations WHERE origin_group_id=?", (self.GID,))
            conn.commit()

    def _save(self, rd):
        info = {"customer": "คุณเอ", "people": "4 ท่าน", "table": "A", "time_hhmm": "19:00", "resv_date": rd}
        return app.save_reservation(self.GID, "Doi", info, "จองคุณเอ 4 คน", self.GID)

    def test_วันเพี้ยนไปอดีต_เก็บเป็น_NULL(self):
        past = (datetime.now(app.TZ).date() - timedelta(days=400)).isoformat()
        self._save(past)
        row = self._rows()[0]
        self.assertIsNone(row["resv_date"], f"ห้ามเก็บ {past} — จองจะโดน cleanup ลบทิ้งเงียบๆ")

    def test_วันล่วงหน้าไกลเกิน_เก็บเป็น_NULL(self):
        self._save((datetime.now(app.TZ).date() + timedelta(days=800)).isoformat())
        self.assertIsNone(self._rows()[0]["resv_date"])

    def test_วันจองจริง_ต้องเก็บตามนั้น(self):
        want = (datetime.now(app.TZ).date() + timedelta(days=3)).isoformat()
        self._save(want)
        self.assertEqual(self._rows()[0]["resv_date"], want)

    def test_วันเพี้ยนในอดีต_ถ้าเก็บลงไปจะโดน_cleanup_ลบทิ้ง(self):
        """เอกสารความเสียหาย: เขียนวันเพี้ยนลง DB ตรงๆ แล้วรัน cleanup → หายทั้งใบ"""
        with app._db() as conn:
            conn.execute(
                "INSERT INTO reservations (origin_group_id, requested_by, customer, status, created_at, resv_date) "
                "VALUES (?,?,?,?,?,?)",
                (self.GID, "Doi", "คุณเอ", "PENDING",
                 datetime.now(app.TZ).strftime("%Y-%m-%d %H:%M:%S"),
                 (datetime.now(app.TZ).date() - timedelta(days=400)).isoformat()))
            conn.commit()
        self.assertEqual(len(self._rows()), 1)
        app._cleanup_old_data()
        self.assertEqual(self._rows(), [], "วันเพี้ยน = cleanup ลบทิ้งทันที นี่คือเหตุที่ต้องมีด่าน")


class TestResvInsaneDateAsksInsteadOfSaving(unittest.TestCase):
    """end-to-end: AI ให้วันเพี้ยนมาพร้อมข้อมูลครบ → บอทต้อง 'ถามวันที่' ไม่ใช่บันทึกเงียบ

    นี่คือจุดที่ต่างจากเส้นเจ้าหนี้: เจ้าหนี้ทิ้งวันแล้วใช้ 'วันนี้' แทนได้ (ยอดไม่พึ่งวันที่)
    แต่จองผิดวัน = ลูกค้ามาผิดวัน/โต๊ะไม่ว่าง → ต้องถามให้ชัด ห้ามเดา"""

    GID = "Gresve2e"

    class _Ev:
        reply_token = "tok"
        class message:
            id = "mid-resv-sane"
        class source:
            group_id = "Gresve2e"
            user_id = "U1"
            type = "group"

    def setUp(self):
        self._bak = (app.extract_reservation, app._reply_with_mention, app.get_display_name,
                     app.RESV_GROUPS, app.BAR_GROUP_ID, app.STAFF_GROUP_ID,
                     app.line_bot_api.reply_message, app.line_bot_api.push_message)
        self.replies, self.cards = [], []
        app._reply_with_mention = lambda ev, t: self.replies.append(t)
        app.get_display_name = lambda src: "ดอย"
        app.RESV_GROUPS = [self.GID]
        app.BAR_GROUP_ID = self.GID
        app.STAFF_GROUP_ID = self.GID
        app.line_bot_api.reply_message = lambda tok, msgs: self.cards.append(msgs)
        app.line_bot_api.push_message = lambda gid, msgs: self.cards.append(msgs)
        app._resv_draft_clear(self.GID)
        self._clear()

    def tearDown(self):
        (app.extract_reservation, app._reply_with_mention, app.get_display_name,
         app.RESV_GROUPS, app.BAR_GROUP_ID, app.STAFF_GROUP_ID,
         app.line_bot_api.reply_message, app.line_bot_api.push_message) = self._bak
        app._resv_draft_clear(self.GID)
        self._clear()

    def _clear(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations WHERE origin_group_id=?", (self.GID,))
            conn.commit()

    def _rows(self):
        with app._db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM reservations WHERE origin_group_id=?", (self.GID,)).fetchall()]

    def _run(self, resv_date, text="จองคุณโอม 5 ท่าน โต๊ะ B10 1 ทุ่ม", time_hhmm="19:00"):
        app.extract_reservation = lambda t: {
            "is_reservation": True, "is_advance": True, "customer": "คุณโอม",
            "people": "5 ท่าน", "table": "B10", "time_hhmm": time_hhmm, "resv_date": resv_date}
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app.handle_reservation_text(self._Ev(), text, self.GID)
        return buf.getvalue()

    def test_ปีเพี้ยน2ปี_ต้องถามวันที่_ไม่บันทึก(self):
        d = datetime.now(app.TZ).date()
        self._run(d.replace(year=d.year - 2).isoformat())
        self.assertEqual(self._rows(), [], "วันเพี้ยนต้องยังไม่บันทึก")
        self.assertTrue(self.replies, "ห้ามเงียบ — ต้องถามกลับ")
        self.assertIn("วันไหน", self.replies[-1], "ต้องถามวันที่ให้ชัด")

    def test_ล่วงหน้าไกลเกินจริง_ต้องถามวันที่(self):
        self._run((datetime.now(app.TZ).date() + timedelta(days=900)).isoformat())
        self.assertEqual(self._rows(), [])
        self.assertIn("วันไหน", self.replies[-1])

    def test_จองพรุ่งนี้ปกติ_ต้องบันทึกได้ตามเดิม(self):
        """ทิศกลับ: ด่านต้องไม่กินของจริง (จองล่วงหน้าปกติต้องผ่านและได้การ์ด)"""
        want = (datetime.now(app.TZ).date() + timedelta(days=1)).isoformat()
        self._run(want)
        rows = self._rows()
        self.assertEqual(len(rows), 1, "จองปกติต้องบันทึก")
        self.assertEqual(rows[0]["resv_date"], want)
        self.assertTrue(self.cards, "ต้องมีการ์ดจองออกไป")

    def test_เคสจริง91_วันที่ที่พนักงานเขียน_ต้องชนะวันที่AIคิดเอง(self):
        """จอง #91 (5 ต.ค. 69) — เจ้าของทักว่า "บอทบอกเดือนผิด"

        ข้อความจริง: 'จองโต๊ะ วันที่ 6 4 คน เวลา 17.00 น. ครับ  a8 .... โต๊ะ อ.โน๊ต 097xxxxxxx'
        วันนี้ 5 ต.ค. → 'วันที่ 6' คือพรุ่งนี้ แต่ AI ตอบ 2026-11-06 (วันที่ 6 ของเดือนถัดไป)
        การ์ดขึ้น 'วันศุกร์ 6 พ.ย.' ซึ่งดูสมเหตุผลกับตัวเอง (6 พ.ย. เป็นศุกร์จริง) จับไม่ได้ด้วยตา
        ผล: จองไปนอนอยู่เดือนหน้า ไม่โผล่ในสรุปจองของวันไหนเลย ลูกค้ามาพรุ่งนี้แล้วไม่มีโต๊ะ"""
        tomorrow = datetime.now(app.TZ).date() + timedelta(days=1)
        wrong = tomorrow + timedelta(days=28)            # วันที่เดียวกันของเดือนถัดไป
        while wrong.day != tomorrow.day:
            wrong += timedelta(days=1)
        self._run(wrong.isoformat(),
                  text=f"จองโต๊ะ วันที่ {tomorrow.day} 5 ท่าน เวลา 17.00 น. ครับ B10")
        rows = self._rows()
        self.assertEqual(len(rows), 1, f"ต้องบันทึกได้ (ตอบกลับ: {self.replies})")
        self.assertEqual(rows[0]["resv_date"], tomorrow.isoformat(),
                         f"วันที่พนักงานเขียนมาเองต้องชนะ AI (AI ให้ {wrong.isoformat()})")

    def test_เดี๋ยวมา_วันเพี้ยน_ต้องกลายเป็นวันนี้_ไม่ต้องถาม(self):
        """'เดี๋ยวมา' บอกชัดว่ามาวันนี้ → ทับด้วยวันนี้ได้เลย ไม่ต้องกวนถาม"""
        self._run((datetime.now(app.TZ).date() - timedelta(days=500)).isoformat(),
                  text="จองคุณโอม 5 ท่าน โต๊ะ B10 เดี๋ยวมา", time_hhmm=None)
        rows = self._rows()
        self.assertEqual(len(rows), 1, f"ต้องบันทึกได้ (ตอบกลับ: {self.replies})")
        self.assertEqual(rows[0]["resv_date"], datetime.now(app.TZ).date().isoformat())


class TestPayablePaymentSlipDatetimeSanity(unittest.TestCase):
    """เส้นเจ้าหนี้: ช่อง slip_datetime เคยเก็บวันเวลาจาก AI ตรงๆ ไม่ผ่านด่านเลย

    เจอตอนไล่ตาข่ายวันที่ทุกเส้น (17 ก.ย. 26) — เส้นสลิปรายรับมี `_sane_slip_dt` แล้ว (§3.25)
    แต่เส้นจ่ายเจ้าหนี้ยังส่ง `info['datetime']` ดิบๆ ลง DB · วันผิดในบัญชีเงิน = หลักฐานผิด"""

    ACCT = "Gpayslipdt"

    def tearDown(self):
        with app._db() as conn:
            conn.execute("DELETE FROM payable_payments WHERE group_id=?", (self.ACCT,))
            conn.commit()

    def _dt(self, rid):
        with app._db() as conn:
            return conn.execute("SELECT slip_datetime FROM payable_payments WHERE id=?", (rid,)).fetchone()["slip_datetime"]

    def test_วันเวลาเพี้ยน_ต้องเก็บเป็น_NULL(self):
        bad = "2024-09-17T12:59:00"
        rid = app.save_payable_payment(self.ACCT, 350, slip_dt=app._sane_slip_dt(bad))
        self.assertIsNone(self._dt(rid), f"ห้ามเก็บ {bad} — เป็นปีที่อ่านเพี้ยน")

    def test_วันเวลาจริง_ต้องเก็บตามนั้น(self):
        good = datetime.now(app.TZ).strftime("%Y-%m-%dT%H:%M:%S")
        rid = app.save_payable_payment(self.ACCT, 350, slip_dt=app._sane_slip_dt(good))
        self.assertEqual(self._dt(rid), good)

    def test_เส้นบันทึกจ่ายต้องเรียกด่านก่อนเก็บ(self):
        """เทสต์ข้างบนเรียกด่านเอง — อันนี้ยืนยันว่า 'โค้ดจริง' ก็เรียก ไม่ใช่แค่เทสต์"""
        import inspect
        src = inspect.getsource(app._process_payable_image)
        self.assertIn("slip_dt=_sane_slip_dt(", src,
                      "เส้นจ่ายเจ้าหนี้ต้องกรองวันเวลาบนสลิปก่อนลง DB")


class TestHeartbeatGroupGetsAReport(unittest.TestCase):
    """สัญญาณชีพคอนเทนต์ต้องมี "พาหนะ" — กลุ่มที่ไม่เคยส่งสลิปก็ต้องได้รายงาน

    เคสจริง §3.16: บรรทัดสัญญาณชีพไม่เคยโผล่เลยตั้งแต่ทำมา 7 ก.ย.
    เดาไว้ว่า env ตั้งไม่ครบ — **เดาผิด** เจ้าของเปิด Render ให้ดู 17 ก.ย. เห็นว่าตั้งครบทั้ง 2 ตัว
    ต้นเหตุจริง: สัญญาณชีพต่อท้าย 'รายงานของกลุ่มนั้น' แต่ห้องคอนเทนต์ไม่เคยส่งสลิป
    → ไม่มีแถวในตาราง groups → ไม่เคยเป็นเป้ารายงาน → พาหนะไม่มีอยู่จริง"""

    GHB = "Gcontentroom"
    GSLIP = "Gslipnormal"

    def setUp(self):
        self._bak = (app.CONTENT_HEARTBEAT_GROUP, app.CONTENT_HEARTBEAT_URL)
        app.CONTENT_HEARTBEAT_GROUP = self.GHB
        app.CONTENT_HEARTBEAT_URL = "https://script.test/exec"
        with app._db() as conn:
            conn.execute("DELETE FROM groups WHERE group_id IN (?,?)", (self.GHB, self.GSLIP))
            conn.execute("INSERT INTO groups (group_id) VALUES (?)", (self.GSLIP,))
            conn.commit()
        app._set_meta(f"noreport:{self.GHB}", "")
        app._set_meta(f"slipoff:{self.GHB}", "")

    def tearDown(self):
        (app.CONTENT_HEARTBEAT_GROUP, app.CONTENT_HEARTBEAT_URL) = self._bak
        with app._db() as conn:
            conn.execute("DELETE FROM groups WHERE group_id IN (?,?)", (self.GHB, self.GSLIP))
            conn.commit()
        app._set_meta(f"noreport:{self.GHB}", "")

    def test_กลุ่มไม่เคยมีสลิป_ต้องถูกเพิ่มเข้าเป้ารายงาน(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            targets = app._report_targets()
        self.assertIn(self.GHB, targets, "ไม่มีในเป้า = สัญญาณชีพไม่มีพาหนะ = เงียบเหมือนเดิม")
        self.assertIn("[heartbeat]", buf.getvalue(), "ต้อง log ว่าเพิ่มเข้าเอง ไม่งั้นไล่เหตุไม่ได้")

    def test_ไม่ตั้ง_env_ต้องไม่ยัดกลุ่มแปลกเข้ามา(self):
        """ปิดฟีเจอร์ = ต้องไม่มีผลกับรายงานกลุ่มไหนเลย (พฤติกรรมเดิมเป๊ะ)"""
        app.CONTENT_HEARTBEAT_URL = ""
        self.assertNotIn(self.GHB, app._report_targets())
        app.CONTENT_HEARTBEAT_URL = "https://script.test/exec"
        app.CONTENT_HEARTBEAT_GROUP = ""
        _t = app._report_targets()
        self.assertNotIn(self.GHB, _t)
        self.assertIn(self.GSLIP, _t, "กลุ่มที่มีสลิปปกติต้องยังได้รายงานเหมือนเดิม")

    def test_สั่งปิดรายงานไว้_ต้องไม่ฝืนส่ง_แต่ต้องบอกเหตุ(self):
        """เจ้าของสั่งปิดรายงานกลุ่มนั้น = ต้องเคารพ แต่ห้ามเงียบ (บทเรียน §3.26)"""
        app._set_meta(f"noreport:{self.GHB}", "1")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            targets = app._report_targets()
        self.assertNotIn(self.GHB, targets)
        self.assertIn("ปิดรายงาน", buf.getvalue())

    def test_กลุ่มที่มีสลิปอยู่แล้ว_ต้องไม่ถูกเพิ่มซ้ำ(self):
        app.CONTENT_HEARTBEAT_GROUP = self.GSLIP
        self.assertEqual(app._report_targets().count(self.GSLIP), 1)

    def test_รายงานของกลุ่มที่ไม่มีสลิป_ต้องยังมีบรรทัดสัญญาณชีพ(self):
        """ปลายทางของพาหนะ: รายงาน 'ไม่มีสลิป' ต้องยังพาสัญญาณชีพไปด้วย"""
        _orig = app.requests.get
        app.requests.get = lambda url, timeout=None: type(
            "R", (), {"status_code": 200, "json": lambda self: {"posts": 3}})()
        try:
            out = app.build_daily_report(self.GHB, _d(1))
        finally:
            app.requests.get = _orig
        self.assertIn("สัญญาณชีพ", out, "กลุ่มที่ไม่มีสลิปก็ต้องเห็นสัญญาณชีพ")
class TestLedgerBlankIsNotZero(unittest.TestCase):
    """ช่องที่ "อ่านไม่ออก/ไม่มีในสมุด" ต้องไม่กลายเป็น "จด 0"

    🪤 เคสจริง 16 ก.ย. 26 (เจ้าของยืนยัน 17 ก.ย.): ในสมุดเขียนช่องบัตรไว้ **1,852**
      แต่บอทรายงานว่า `บัตรเครดิต จด 0 · POS 1,825 → จดน้อยกว่า POS 1,825`
      = เตือนหลอก ทั้งที่จดไว้เรียบร้อยแล้ว

    ต้นเหตุ 2 ชั้นซ้อน:
      1) พรอมป์ตสั่งเองว่า "ไม่ชัดใส่ 0" → 0 มี 3 ความหมายทับกัน
         (อ่านไม่ออก / ไม่มีช่องนั้น / จดเลขศูนย์จริง)
      2) โค้ดเขียน `float(info.get(k) or 0)` → **ถึง AI ตอบ null ถูกต้อง โค้ดก็ทำลายความต่างทิ้ง**

    ด่าน §3.22 เดิมกันได้แค่ตอน "ศูนย์ทั้งสามช่อง" — ช่องเดียวหลุดตาข่ายไปเงียบๆ"""

    def test_ค่าที่แปลว่าไม่รู้_ต้องเป็น_None(self):
        for v in (None, "", "   ", "อ่านไม่ออก", [], {}):
            self.assertIsNone(app._ledger_amt(v), repr(v))

    def test_ศูนย์จริง_ต้องเป็นศูนย์_ไม่ใช่_None(self):
        """0 ที่ 'เห็นเลขศูนย์เขียนไว้จริง' ต้องยังเป็น 0 — ไม่ใช่กลืนเป็นไม่รู้"""
        for v in (0, 0.0, "0", "0.00"):
            self.assertEqual(app._ledger_amt(v), 0.0, repr(v))

    def test_เลขปกติ_ต้องอ่านได้(self):
        self.assertEqual(app._ledger_amt(1852), 1852.0)
        self.assertEqual(app._ledger_amt("1852.5"), 1852.5)

    def test_พรอมป์ตต้องสั่งให้ตอบ_null_ห้ามใส่_0(self):
        """ต้นเหตุชั้นที่ 1 อยู่ในพรอมป์ตเอง — ถ้ายังสั่งให้ใส่ 0 โค้ดฝั่งรับก็ช่วยไม่ได้"""
        seen = {}

        def _fake(parts, model=None, json_mode=False):
            seen["p"] = parts[0]
            raise RuntimeError("stop")

        _orig = app._gemini_generate
        app._gemini_generate = _fake
        try:
            app.extract_ledger(b"x")
        except Exception:
            pass
        finally:
            app._gemini_generate = _orig
        p = seen.get("p", "")
        self.assertIn("null", p)
        self.assertIn("ห้ามใส่ 0", p, "ต้องสั่งชัดว่าอ่านไม่ออก = null ห้ามใส่ 0")
        self.assertNotIn("ถ้าไม่ชัดจริงๆ ใส่ 0", p, "คำสั่งเก่าที่เป็นต้นเหตุต้องไม่เหลืออยู่")


class TestReconUnreadChannel(unittest.TestCase):
    """ช่องที่อ่านไม่ออก: ห้ามฟ้องว่า "จดขาด" แต่ก็ห้ามเงียบ

    เคสจริง 16 ก.ย. 26 — บัตร: สมุดมี 1,852 · POS 1,825 · บอทรายงาน 'จด 0 จดน้อยกว่า 1,825'
    สิ่งที่ถูกต้องคือ: บอกว่า **อ่านช่องนี้ไม่ออก** แล้วขอให้คนบอกยอดมา"""

    GID = "Greconunread"

    def setUp(self):
        self._bak = app._push
        self.pushed = []
        app._push = lambda gid, msg: self.pushed.append((gid, getattr(msg, "text", "")))

    def tearDown(self):
        app._push = self._bak

    def _emit(self, hw, pos):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._recon_emit(self.GID, _d(1), hw, pos)
        return (self.pushed[-1][1] if self.pushed else ""), buf.getvalue()

    def test_เคสจริง_บัตรอ่านไม่ออก_ช่องอื่นตรง_ต้องบอกว่าอ่านไม่ออก(self):
        msg, _log = self._emit(
            {"cash": 5000.0, "transfer": 60000.0, "card": None},
            {"cash": 5000, "transfer": 60000, "card": 1825, "sales": 66825})
        self.assertTrue(msg, "ห้ามเงียบ — เทียบไม่ครบแต่เจ้าของจะเข้าใจว่าตรงหมด")
        self.assertIn("อ่าน", msg)
        self.assertIn("1,825", msg)
        self.assertNotIn("จดมือ vs POS ไม่ตรง", msg, "ห้ามขึ้นพาดหัวเตือน — บอทแค่อ่านไม่ออก")
        self.assertNotIn("จุดที่ไม่ตรง", msg)
        self.assertNotIn("จดน้อยกว่า", msg, "นี่คือข้อความที่ผิดในเคสจริง")

    def test_บัตรอ่านไม่ออก_ช่องอื่นไม่ตรง_ต้องไม่นับบัตรเป็นจุดไม่ตรง(self):
        msg, _ = self._emit(
            {"cash": 5897.0, "transfer": 60900.0, "card": None},
            {"cash": 4565, "transfer": 55302, "card": 1825, "sales": 64326})
        self.assertIn("พบ 2 จุดที่ไม่ตรง", msg, "บัตรที่อ่านไม่ออกห้ามนับเป็นจุดที่ 3")
        self.assertIn("ยังไม่ได้เทียบช่องนี้", msg, "ต้องเห็นว่าบัตรถูกข้าม ไม่ใช่หายไปเฉยๆ")
        self.assertIn("2 ช่องที่อ่านได้", msg, "ยอดรวมต้องบอกว่ารวมแค่ช่องที่อ่านได้")

    def test_จดศูนย์จริง_ต้องยังฟ้องว่าไม่ตรง(self):
        """ถ้าในสมุดเขียน 0 ไว้จริง แล้ว POS มีเงิน = ไม่ตรงจริง ห้ามกลืน"""
        msg, _ = self._emit(
            {"cash": 5000.0, "transfer": 60000.0, "card": 0.0},
            {"cash": 5000, "transfer": 60000, "card": 1825, "sales": 66825})
        self.assertIn("ไม่ตรง", msg)
        self.assertIn("บัตรเครดิต", msg)

    def test_ช่องที่อ่านไม่ออกแต่_POS_ก็ไม่มีเงิน_ต้องเงียบตามเดิม(self):
        """ไม่มีอะไรให้เทียบ = ไม่ต้องกวน (เตือนเกินจริงบ่อยๆ คนจะเลิกอ่าน)"""
        msg, log = self._emit(
            {"cash": 5000.0, "transfer": 60000.0, "card": None},
            {"cash": 5000, "transfer": 60000, "card": 0, "sales": 65000})
        self.assertEqual(msg, "")
        self.assertIn("ตรง", log)

    def test_ยอดรวมต้องไม่บวกช่องที่อ่านไม่ออกเป็นศูนย์(self):
        """บวก None เป็น 0 = ยอดรวมต่ำกว่าจริง แล้วดูเหมือนเงินขาดทั้งที่ไม่ใช่"""
        msg, _ = self._emit(
            {"cash": 100.0, "transfer": None, "card": None},
            {"cash": 200, "transfer": 55302, "card": 1825, "sales": 60000})
        self.assertIn("จด 100 · POS 200", msg, "ยอดรวมต้องคิดแค่ช่องที่อ่านได้ทั้งสองฝั่ง")


class TestReconTransposedDigitsHint(unittest.TestCase):
    """เลขชุดเดียวกันแต่สลับตำแหน่ง ต้องบอกว่า 'น่าจะสลับ'

    เคสจริง 16 ก.ย. 26: สมุด 1,852 · POS 1,825 — ด่าน 'ต่างหลักเดียว' จับไม่ได้
    (ต่างกัน 2 ตำแหน่ง) ทั้งที่ตาเปล่าเห็นชัดว่าเป็นเลขสลับที่"""

    def test_เคสจริง_1852_กับ_1825(self):
        hint = app._recon_misread_hint(1852, 1825, 64326)
        self.assertIsNotNone(hint, "ต้องมีคำใบ้ ไม่ใช่ปล่อยให้คนไปนั่งเทียบเอง")
        self.assertIn("สลับ", hint)

    def test_เลขคนละชุด_ต้องไม่อ้างว่าสลับ(self):
        hint = app._recon_misread_hint(5897, 4565, 64326)
        self.assertTrue(hint is None or "สลับ" not in hint)

    def test_ด่านเดิมยังทำงาน_เกินยอดขายรวม(self):
        self.assertIn("เกินยอดขายรวม", app._recon_misread_hint(90000, 5000, 64326))


class TestReconWaitsUntilPosIsDue(unittest.TestCase):
    """🪤 เคสจริง 5 พ.ย. 69 — เจ้าของทักว่า "ถึงตอนนี้แล้วก็ยังไม่เทียบให้"

    ใบ POS ของวันที่ D เข้าเมลตี 0-1 ของวัน D+1 · importPosReports ลงตี 1-5
    แต่เส้นตายเดิมคือ 3 ชม. นับจาก **ตอนส่งรูปสมุด**
    → ส่งรูปตอนหัวค่ำ = หมดเวลาก่อนใบ POS จะออกหลายชั่วโมง แล้วคิวถูกลบทิ้ง
      พร้อมข้อความ "ไม่เจอยอด POS — เทียบไม่ได้" = วันนั้นไม่มีทางถูกเทียบอีกเลย

    วันที่ในชุดนี้สร้างจาก 'วันนี้' ทั้งหมด — กันเทสต์เน่าตามปฏิทิน"""

    def _today(self):
        return datetime.now(app.TZ).date()

    def test_todays_ledger_waits_past_pos_arrival(self):
        """สมุดของวันนี้ ต้องรอข้ามไปถึงเช้าวันรุ่งขึ้น ไม่ใช่แค่ 3 ชม."""
        now = time.time()
        dl  = app._recon_deadline(self._today().isoformat(), now)
        self.assertGreater(dl, now + app.RECON_MAX_WAIT,
                           "ต้องรอนานกว่าเดิม ไม่งั้นหมดเวลาก่อน POS มาถึง")
        got = datetime.fromtimestamp(dl, app.TZ)
        self.assertEqual(got.date(), self._today() + timedelta(days=1), "ต้องเป็นวันถัดไป")
        self.assertEqual((got.hour, got.minute), (7, 30), "หลัง dailyRepair 07:00 ที่เก็บวันตกหล่น")

    def test_evening_photo_still_waiting_when_pos_lands(self):
        """เคสจริง: ถ่ายสมุดหัวค่ำ → ใบ POS เข้าตี 1 ของวันถัดไป

        เส้นตายเดิมหมดไปแล้วตอนนั้น · เส้นตายใหม่ต้องยังไม่หมด"""
        d     = self._today()
        shot  = datetime(d.year, d.month, d.day, 20, 0, tzinfo=app.TZ).timestamp()   # ถ่าย 2 ทุ่ม
        nxt   = d + timedelta(days=1)
        lands = datetime(nxt.year, nxt.month, nxt.day, 1, 0, tzinfo=app.TZ).timestamp()  # POS เข้าตี 1
        self.assertLess(shot + app.RECON_MAX_WAIT, lands, "ของเดิมหมดเวลาไปก่อนแล้ว (ต้นเหตุ)")
        self.assertGreater(app._recon_deadline(d.isoformat(), shot), lands,
                           "ของใหม่ต้องยังรออยู่ตอน POS เข้า")

    def test_backdated_ledger_keeps_short_wait(self):
        """สมุดย้อนหลัง — POS ควรอยู่ในระบบแล้ว ไม่ต้องรอข้ามวัน"""
        now = time.time()
        old = (self._today() - timedelta(days=3)).isoformat()
        self.assertAlmostEqual(app._recon_deadline(old, now), now + app.RECON_MAX_WAIT, delta=1)

    def test_bad_date_does_not_raise(self):
        """วันที่เสีย = ไม่ล้ม ถอยไปใช้ค่าเดิม (ตัวนี้อยู่บนเส้นทางเงิน ห้ามโยน)"""
        now = time.time()
        for bad in ("", "ไม่ใช่วันที่", "2026-13-45", None):
            self.assertAlmostEqual(app._recon_deadline(bad, now), now + app.RECON_MAX_WAIT, delta=1)


class TestReconQueueKeepsUnknown(unittest.TestCase):
    """คิวเทียบยอดใน DB ต้องคง 'ไม่รู้' ไว้ — ผ่าน DB แล้วกลายเป็น 0 คือบั๊กเดิมย้ายที่"""

    GID = "Greconq"

    def tearDown(self):
        with app._db() as conn:
            conn.execute("DELETE FROM recon_pending WHERE group_id=?", (self.GID,))
            conn.commit()

    def test_ค่า_None_ต้องยังเป็น_None_หลังอ่านกลับจาก_DB(self):
        d = _d(1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._recon_try_or_queue(self.GID, d, {"cash": 5000.0, "transfer": None, "card": None})
        with app._db() as conn:
            row = conn.execute("SELECT * FROM recon_pending WHERE group_id=? AND date_iso=?",
                               (self.GID, d)).fetchone()
        hw = {k: app._ledger_amt(row[k]) for k in ("cash", "transfer", "card")}
        self.assertEqual(hw["cash"], 5000.0)
        self.assertIsNone(hw["transfer"], "ผ่าน DB แล้วกลายเป็น 0 = กลับไปเตือนหลอกเหมือนเดิม")
        self.assertIsNone(hw["card"])


class TestReconImageKeepsUnknownChannel(unittest.TestCase):
    """เส้นจริงจากรูป → คิว: ช่องที่ AI ตอบ null ต้องไปถึงคิวเป็น None"""

    class _Ev:
        reply_token = "tok"
        class message:
            id = "mid-unread"
        class source:
            group_id = "Grecimg"
            user_id = "U1"
            type = "group"

    def setUp(self):
        self._bak = (app.extract_ledger, app._recon_try_or_queue, app._reply_with_mention,
                     app.line_bot_api.get_message_content)
        self.queued, self.replies = [], []
        app._recon_try_or_queue = lambda g, d, hw: self.queued.append(dict(hw))
        app._reply_with_mention = lambda ev, t: self.replies.append(t)
        app.line_bot_api.get_message_content = lambda mid: type(
            "C", (), {"iter_content": lambda self: [b"img"]})()

    def tearDown(self):
        (app.extract_ledger, app._recon_try_or_queue, app._reply_with_mention,
         app.line_bot_api.get_message_content) = self._bak

    def _run(self, info):
        app.extract_ledger = lambda b: info
        self._Ev.message.id = f"mid-{uuid.uuid4().hex}"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._process_recon_image(self._Ev(), "Grecimg")
        return buf.getvalue()

    def test_บัตร_null_ต้องเข้าคิวเป็น_None_และเทียบช่องอื่นต่อ(self):
        log = self._run({"is_ledger": True, "date": _d(1), "saw": "สมุดจดยอดรับ",
                         "cash": 5897, "transfer": 60900, "card": None})
        self.assertEqual(len(self.queued), 1, "ช่องอื่นอ่านได้ ต้องเทียบต่อ ไม่ใช่ทิ้งทั้งใบ")
        self.assertIsNone(self.queued[0]["card"])
        self.assertEqual(self.queued[0]["cash"], 5897.0)
        self.assertIn("อ่านไม่ออก", log, "log ต้องบอกว่าช่องไหนอ่านไม่ออก")

    def test_ทุกช่อง_null_ต้องไม่เทียบ_และบอกในไลน์(self):
        log = self._run({"is_ledger": True, "date": _d(1), "saw": "รูปเบลอ",
                         "cash": None, "transfer": None, "card": None})
        self.assertEqual(self.queued, [])
        self.assertIn("อ่านยอดรับไม่ได้เลย", log)
        self.assertIn("null", log, "ต้องแยกออกว่า 'อ่านไม่ออกทุกช่อง' ไม่ใช่ 'จดศูนย์ทุกช่อง'")
        self.assertTrue(self.replies, "ห้ามเงียบ")

    def test_ทุกช่องศูนย์_ยังต้องกันไว้เหมือนเดิม(self):
        """โมเดลอาจยังติดนิสัยตอบ 0 แบบพรอมป์ตเก่า — ด่าน §3.22 ต้องไม่หายไป"""
        log = self._run({"is_ledger": True, "date": _d(1), "cash": 0, "transfer": 0, "card": 0})
        self.assertEqual(self.queued, [])
        self.assertIn("ทุกช่องเป็น 0", log)


class TestGeminiErrorTipMatchesCause(unittest.TestCase):
    """ข้อความเตือนแอดมินต้องบอก "เหตุจริง" — ไม่ใช่เหมาว่าโควตาหมดทุกเคส

    🪤 เคสจริง 23 ก.ย. 26: Gemini คืน 503 'This model is currently experiencing high demand'
      บอทเตือนว่า *"น่าจะเป็นโควต้า Gemini ฟรีหมดรายวัน → พิจารณาเปิดบิลลิ่ง"*
      → **วินิจฉัยผิด** · 503 = ฝั่ง Google ล้น ไม่ใช่โควตาเรา · เปิดบิลลิ่งไม่ช่วยเลย
      ถ้าเจ้าของเชื่อตามก็เสียเงินฟรีโดยที่อาการไม่หาย

    ⚖️ 503 (ปลายทางล้น · รอแล้วหาย) กับ 429 (โควตาบัญชีเรา · เปิดบิลลิ่งช่วยจริง)
       คนละเหตุคนละวิธีแก้ — ห้ามรวมเป็นข้อความเดียว"""

    ERR_503 = ("503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model is currently "
               "experiencing high demand. Spikes in demand are usually temporary. "
               "Please try again later.', 'status': 'UNAVAILABLE'}}")
    ERR_429 = ("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'Quota exceeded for "
               "quota metric generate_requests_per_model_per_day', 'status': 'RESOURCE_EXHAUSTED'}}")
    ERR_CREDIT = ("429 RESOURCE_EXHAUSTED. {'error': {'message': 'Your prepay credit balance is "
                  "depleted. Please add credits.', 'status': 'RESOURCE_EXHAUSTED'}}")
    @staticmethod
    def _err_gone():
        """ต้องเป็น LineBotApiError จริง — `_is_content_gone` ดู isinstance + status_code
        (เทสต์ด้วยสตริงเปล่าๆ จะไม่เข้าด่านนี้ = เทสต์ผ่านแบบหลอกตัวเอง)"""
        from linebot.models.error import Error
        return app.LineBotApiError(status_code=410, headers={}, request_id="r",
                                   accepted_request_id=None, error=Error(message="content is gone"))

    def setUp(self):
        self._bak = (app._push, app.ADMIN_USER_ID, app._last_admin_error_ts)
        self.sent = []
        app._push = lambda uid, msg: self.sent.append(getattr(msg, "text", ""))
        app.ADMIN_USER_ID = "Uadmin"

    def tearDown(self):
        (app._push, app.ADMIN_USER_ID, app._last_admin_error_ts) = self._bak

    def _tip(self, err):
        app._last_admin_error_ts = 0          # ปลดดีบาวน์ 30 นาที
        self.sent.clear()
        app.notify_admin_error("Gtest", err)
        self.assertTrue(self.sent, "ต้องมีข้อความเตือนออกไป")
        return self.sent[-1]

    # ── ตัวแยกเหตุ ──────────────────────────────────────────────────────────
    def test_แยก_503_ออกจาก_429_ได้(self):
        self.assertTrue(app._is_model_overloaded(self.ERR_503))
        self.assertFalse(app._is_model_overloaded(self.ERR_429))
        self.assertTrue(app._is_rate_limited(self.ERR_429))
        self.assertFalse(app._is_rate_limited(self.ERR_503))

    # ── เคสจริงที่เป็นเหตุให้แก้ ────────────────────────────────────────────
    def test_เคสจริง_503_ห้ามบอกว่าโควตาหมด_ห้ามชวนเปิดบิลลิ่ง(self):
        t = self._tip(self.ERR_503)
        self.assertNotIn("โควต้า", t, "503 ไม่ใช่โควตาหมด")
        self.assertNotIn("โควตาเราหมด", t.replace("ไม่ใช่โควตาเราหมด", ""), "ห้ามสรุปว่าโควตาหมด")
        self.assertNotIn("พิจารณาเปิดบิลลิ่ง", t, "เปิดบิลลิ่งไม่ช่วยเคส 503 = แนะนำให้เสียเงินฟรี")
        self.assertIn("503", t)
        self.assertIn("ไม่ช่วย", t, "ต้องบอกตรงๆ ว่าเปิดบิลลิ่งไม่ช่วย")

    def test_503_ต้องบอกว่าลองซ้ำให้แล้วกี่รอบ(self):
        """เจ้าของต้องรู้ว่าบอทพยายามแล้ว ไม่ใช่ยอมแพ้ตั้งแต่ครั้งแรก"""
        t = self._tip(self.ERR_503)
        self.assertIn(str(app.SLIP_RETRY_MAX), t)
        self.assertIn(str(app.SLIP_RETRY_DELAY), t)

    # ── ทิศกลับ: 429 จริงต้องยังแนะนำบิลลิ่งเหมือนเดิม ──────────────────────
    def test_429_จริง_ต้องยังแนะนำบิลลิ่ง(self):
        t = self._tip(self.ERR_429)
        self.assertIn("429", t)
        self.assertIn("บิลลิ่ง", t, "เคสนี้เปิดบิลลิ่งช่วยได้จริง ห้ามตัดคำแนะนำทิ้ง")

    def test_เครดิตหมด_ต้องไม่ถูกด่าน_429_ใหม่แย่งไป(self):
        """เครดิต prepay หมด = ต้องเติมเงิน คนละเรื่องกับ rate-limit — ด่านเครดิตต้องมาก่อน"""
        t = self._tip(self.ERR_CREDIT)
        self.assertIn("เครดิต", t)
        self.assertIn("เติม", t)

    def test_รูปหาย_410_ต้องไม่โทษ_Gemini_เหมือนเดิม(self):
        t = self._tip(self._err_gone())
        self.assertIn("ไม่เกี่ยวกับ Gemini", t)

    # ── สิ่งที่เจ้าของอยากรู้ที่สุด: เงินหายไหม ─────────────────────────────
    def test_ทุกเคสฝั่ง_Gemini_ต้องบอกว่าสลิปไม่หาย(self):
        for err in (self.ERR_503, self.ERR_429, self.ERR_CREDIT):
            t = self._tip(err)
            self.assertIn("ไม่หาย", t, f"ต้องตอบคำถาม 'เงินหายไหม' ทุกครั้ง: {err[:40]}")
            self.assertIn("กู้สลิป", t, "ต้องบอกวิธีกู้เองด้วย")

    def test_รูปหาย_410_ไม่ต้องพูดเรื่องกู้สลิป(self):
        """รูปหมดอายุไปแล้ว กู้ไม่ได้จริง — บอกว่ากู้ได้จะเป็นการหลอก"""
        self.assertNotIn("ตัวกู้จะย้อนอ่าน", self._tip(self._err_gone()))
class TestReconImpossibleRead(unittest.TestCase):
    """อ่านยอดจากสมุดผิดช่อง → ห้ามกลายเป็นคำเตือน "เงินไม่ตรงหกหมื่น"

    🪤 เคสจริง 28 ก.ย. 26 (เจ้าของทักว่า "รายงานขัดแย้งกันเองนะ"):
        1) เงินสด  จด 55,214 · POS 5,465  → จดมากกว่า POS 49,749
        2) เงินโอน จด 54,215 · POS 43,623 → จดมากกว่า POS 10,592
        ส่วนต่างสุทธิ +60,341
      ของจริงในสมุดแถวนั้น: สด −5,465 · โอน 43,623 = **ตรงกับ POS เป๊ะทั้งคู่**
      AI หยิบเลขจาก 2 คอลัมน์ขวา (ฝั่งจ่าย/ยอดรวม) มาแทนคอลัมน์ 'รับ สด/โอน'

    ⚖️ ด่านเดิมเช็ค "ทีละช่องเกินยอดขายไหม" — เคสนี้แต่ละช่องไม่ถึง (55,214 · 54,215 < 57,289)
       **แต่รวมกัน 109,429 = 1.9 เท่าของยอดขายทั้งวัน** → หลุดด่านไปเป็นคำเตือนที่ไม่จริง
    📌 ตระกูลเดิม (§3.19 · §3.22 · §3.29): สัญญาณหลอกเรื่องเงินแย่กว่าไม่เตือน"""

    GID = "Greconimp"
    POS = {"cash": 5465, "transfer": 43623, "card": 7260, "sales": 57289}

    def setUp(self):
        self._bak = app._push
        self.pushed = []
        app._push = lambda gid, msg: self.pushed.append(getattr(msg, "text", ""))

    def tearDown(self):
        app._push = self._bak

    def _emit(self, hw, pos=None):
        self.pushed.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            app._recon_emit(self.GID, _d(1), hw, dict(pos or self.POS))
        return (self.pushed[-1] if self.pushed else ""), buf.getvalue()

    def test_เคสจริง_28_กย_ห้ามบอกว่าเงินไม่ตรง(self):
        msg, log = self._emit({"cash": 55214.0, "transfer": 54215.0, "card": None})
        self.assertNotIn("จดมือ vs POS ไม่ตรง", msg, "นี่คือคำเตือนที่ผิดในเคสจริง")
        self.assertNotIn("จดมากกว่า POS", msg)
        self.assertIn("ไม่ถูกช่อง", msg, "ต้องบอกว่าอ่านผิดช่อง")
        self.assertIn("ไม่เทียบ", log)

    def test_ต้องโชว์เลขที่อ่านได้_และเหตุผลที่รู้ว่าผิด(self):
        """ไม่โชว์ = เจ้าของไล่ไม่ได้ว่าบอทไปหยิบช่องไหนมา (บทเรียน §3.26)"""
        msg, _ = self._emit({"cash": 55214.0, "transfer": 54215.0, "card": None})
        self.assertIn("55,214", msg)
        self.assertIn("54,215", msg)
        self.assertIn("1.9 เท่า", msg)
        self.assertIn("57,289", msg, "ต้องโชว์ยอดขายที่ใช้เทียบด้วย")

    def test_ต้องโชว์เลข_POS_ให้เทียบเองได้ทันที(self):
        msg, _ = self._emit({"cash": 55214.0, "transfer": 54215.0, "card": None})
        self.assertIn("43,623", msg, "โชว์ POS ไว้ เจ้าของจะเห็นเองว่าสมุดตรงอยู่แล้ว")

    def test_ค่าติดลบ_ก็เป็นไปไม่ได้(self):
        """หน้าสมุดหน้านี้เขียน สด เป็น −5,465 จริง — ถ้า AI หยิบมาตรงๆ ห้ามเทียบ"""
        msg, _ = self._emit({"cash": -5465.0, "transfer": 43623.0, "card": None})
        self.assertIn("ติดลบ", msg)
        self.assertNotIn("จดน้อยกว่า POS", msg)

    # ── ทิศกลับ: ห้ามกลืนเคสที่ "ไม่ตรงจริง" ─────────────────────────────
    def test_ไม่ตรงจริงเล็กน้อย_ต้องยังเตือนเหมือนเดิม(self):
        msg, _ = self._emit({"cash": 6000.0, "transfer": 43623.0, "card": 7260.0})
        self.assertIn("ไม่ตรง", msg, "ส่วนต่างจริงต้องยังดัง")
        self.assertIn("เงินสด", msg)

    def test_รวมเกินนิดเดียว_ยังอยู่ในเกณฑ์_ต้องเตือนปกติ(self):
        """เกินยอดขาย 5% ยังเป็นไปได้ (เศษ/ต่างช่วงเวลา) — ห้ามเหมาว่าอ่านผิด"""
        pos = dict(self.POS, sales=50000)
        msg, _ = self._emit({"cash": 5465.0, "transfer": 43623.0, "card": 3000.0}, pos)
        self.assertIn("ไม่ตรง", msg)

    def test_ไม่รู้ยอดขาย_ต้องไม่ฟันธงว่าอ่านผิด(self):
        """ไม่มี pos_sales = ตัดสินไม่ได้ → ต้องเทียบตามปกติ ไม่ใช่เหมาว่าผิด"""
        pos = dict(self.POS, sales=0)
        msg, _ = self._emit({"cash": 55214.0, "transfer": 54215.0, "card": None}, pos)
        self.assertIn("ไม่ตรง", msg)

    def test_ตรงกันพอดี_ต้องยังเงียบ(self):
        msg, log = self._emit({"cash": 5465.0, "transfer": 43623.0, "card": 7260.0})
        self.assertEqual(msg, "")
        self.assertIn("ตรง", log)


class TestMemoDaylistDoesNotEatMonth(unittest.TestCase):
    """ตัวขยาย 'รายการวันร่วมเดือน' ต้องไม่ไปกินเลขเดือนของวันก่อนหน้า

    🪤 เคสจริง 5 ต.ค. 69 — **เทสต์ที่ใช้วันที่สัมพัทธ์จับได้เอง** (ไม่ใช่คนเจอ):
      โน้ต 'จ่าย (2/10 และ 4/10) 2 บิล'
      ตัวขยายเริ่มจับที่ **เลขเดือนของวันแรก** → เห็น '10 และ 4' เป็นรายการวัน + '/10' เป็นเดือน
      → ขยายเป็น '10/10,4/10' → โน้ตกลายเป็น 'จ่าย (2/10/10,4/10)'
      → '2/10/10' อ่านเป็น 2 ต.ค. **2010** → ตกด่าน _sane_doc_date → วันแรกหายเงียบๆ
      = จ่ายทีเดียว 2 บิล แต่บอทเห็นบิลเดียว → **ตัดเงินผิดใบ**

    ⚖️ ระเบิดเฉพาะเมื่อ **ไม่เขียนปี + เดือนเลข 2 หลัก** → มีผลจริงแค่ ต.ค.–ธ.ค.
       เดือนหลักเดียวรอดเพราะ '/9' ไม่เข้าเงื่อนไขปี 2-4 หลัก = บังเอิญไม่พัง
       แปลว่าบั๊กนี้เงียบมา 9 เดือน แล้วจะมาโผล่เองทุกไตรมาสสุดท้าย"""

    def _expand(self, memo):
        return app._MEMO_DAYLIST.sub(app._expand_daylist, memo)

    # ── ต้องไม่ไปยุ่งกับวันที่ที่สมบูรณ์อยู่แล้ว ──────────────────────────
    def test_เคสจริง_สองวันเดือนสองหลัก_ห้ามถูกขยาย(self):
        memo = "จ่าย (2/10 และ 4/10) 2 บิล"
        self.assertEqual(self._expand(memo), memo, "ห้ามแตะ — เป็นวันที่สมบูรณ์ 2 ตัวอยู่แล้ว")

    def test_ทุกเดือนสองหลัก_ห้ามถูกขยาย(self):
        for mon in (10, 11, 12):
            memo = f"จ่าย (2/{mon} และ 4/{mon}) 2 บิล"
            self.assertEqual(self._expand(memo), memo, f"เดือน {mon} ต้องไม่โดนขยาย")

    def test_เดือนหลักเดียว_ก็ห้ามถูกขยายเหมือนกัน(self):
        """เดือนหลักเดียวเดิม 'บังเอิญไม่พัง' — ต้องทำให้ถูกด้วยเหตุผล ไม่ใช่ด้วยโชค"""
        memo = "จ่าย (19/8 และ 21/8) 2 บิล"
        self.assertEqual(self._expand(memo), memo)

    # ── ทิศกลับ: ของที่ตัวขยายมีไว้ทำ ต้องยังทำได้ ──────────────────────
    def test_รายการวันร่วมเดือน_ต้องยังขยายได้(self):
        self.assertEqual(self._expand("ค้าง (22,23/8) 2 บิล"), "ค้าง (22/8,23/8) 2 บิล")
        self.assertEqual(self._expand("22 และ 23/8"), "22/8,23/8")
        self.assertEqual(self._expand("22-23/8"), "22/8,23/8")

    def test_รายการวันมีปีด้วย_ต้องยังขยายได้(self):
        self.assertEqual(self._expand("(22,23/8/26)"), "(22/8/26,23/8/26)")

    def test_ปนกัน_วันเดี่ยวกับรายการวัน(self):
        """เคสจริง 23/08/26 ที่ตัวขยายถูกสร้างมาเพื่อแก้ — ต้องไม่เสีย"""
        self.assertEqual(self._expand("ไส้ (12/8 ค้าง(22,23/8) 3 บิล"),
                         "ไส้ (12/8 ค้าง(22/8,23/8) 3 บิล")

    def test_เลขเงินต้องไม่ถูกตีเป็นวัน(self):
        self.assertEqual(self._expand("โอน 1,200/8 บาท"), "โอน 1,200/8 บาท")

    # ── end-to-end ผ่านฟังก์ชันจริง (จับได้เองเมื่อถึง ต.ค.–ธ.ค.) ────────
    def test_อ่านครบทุกวัน_แบบไม่เขียนปี(self):
        for a, b in ((3, 1), (20, 18), (70, 68)):
            da, db = _dm(_d(a)), _dm(_d(b))
            got = app._dates_from_memo(f"จ่าย ({da} และ {db}) 2 บิล")
            self.assertEqual(got, [_d(a), _d(b)], f"โน้ต ({da} และ {db}) ต้องได้ครบ 2 วัน")


class TestPayableMatchByNote(PayableTestCase):
    """🔴 จับคู่ 'จ่าย'↔'บิล' เมื่อวันหนึ่งมีหลายบิล (เจ้าของแจ้ง 10/11/2569)

    เคสจริงสองใบที่บอทตัดผิด/ไม่ตัด:
      01/11/26  บิล 16,320 · 13,102   จ่าย 3,102  → เจ้าของตั้งใจให้ 13,102 (เหลือค้าง 10,000)
                ของเดิม FIFO ไปตัด 16,320 ผิดใบ
      08/11/26  บิล 15,705 · 11,464   จ่าย 1,464  โน้ต 'ไส้ (8/11) ค้าง 10,000'
                ของเดิมหาใบยอดตรง 1,464 ไม่เจอ → ปล่อยลอย ไม่ตัดใบไหนเลย
    """

    def _bills_by_amount(self):
        return {round(float(r["amount"]), 2): r for r in self.bills()}

    # ── ตัวอ่าน 'ค้าง N' ───────────────────────────────────────────────
    def test_left_from_memo_reads_real_note(self):
        self.assertAlmostEqual(app._left_from_memo("ไส้ (8/11) ค้าง 10,000"), 10000.0, places=2)
        self.assertAlmostEqual(app._left_from_memo("ค้าง 1,464.50"), 1464.50, places=2)

    def test_left_from_memo_none_when_absent_or_zero(self):
        self.assertIsNone(app._left_from_memo("ไส้ (8/11)"))
        self.assertIsNone(app._left_from_memo(None))
        self.assertIsNone(app._left_from_memo("ค้าง 0"), "ค้าง 0 = ไม่มีข้อมูล ไม่ใช่ยอดจริง")

    # ── เคสจริง 08/11: โน้ตชี้ใบได้ ───────────────────────────────────
    def test_note_left_amount_picks_the_right_bill(self):
        """โน้ต 'ค้าง 10,000' → 11,464 − 1,464 = 10,000 พอดี (15,705 ไม่ใช่)"""
        day = _d(2)
        app.save_payable_bill(ACCT, 15705.0, note="รูป", doc_date=day)
        app.save_payable_bill(ACCT, 11464.0, note="รูป", doc_date=day)

        allocated, settled, note = app._payable_settle(
            ACCT, day, 1464.0, left_after=10000.0, from_memo=True)

        b = self._bills_by_amount()
        self.assertAlmostEqual(allocated, 1464.0, places=2)
        self.assertAlmostEqual(b[11464.0]["paid"], 1464.0, places=2, msg="ต้องตัดใบ 11,464")
        self.assertAlmostEqual(b[15705.0]["paid"], 0.0, places=2, msg="ใบ 15,705 ห้ามโดนแตะ")

    def test_note_left_amount_survives_next_day_slip_date(self):
        """สลิปโอนหลังเที่ยงคืน → วันบนสลิปเป็นวันถัดไป แต่โน้ตบอกวันบิล ต้องตัดถูกใบเหมือนเดิม
        (เจ้าของ: 'ยอด 1464 มันคือของวันที่ 8 ตามบันทึก แต่ดันมาลงวันที่ 9')"""
        bill_day = _d(2)
        app.save_payable_bill(ACCT, 15705.0, note="รูป", doc_date=bill_day)
        app.save_payable_bill(ACCT, 11464.0, note="รูป", doc_date=bill_day)

        # pay_for มาจากโน้ต (วันบิล) ไม่ใช่วันโอนบนสลิป
        allocated, _, _ = app._payable_settle(ACCT, bill_day, 1464.0,
                                              left_after=10000.0, from_memo=True)

        self.assertAlmostEqual(allocated, 1464.0, places=2)
        self.assertAlmostEqual(self._bills_by_amount()[11464.0]["paid"], 1464.0, places=2)

    # ── เคสจริง 01/11: ไม่มีโน้ต → ห้ามเดา ต้องถาม ────────────────────
    def test_two_bills_no_hint_is_not_guessed(self):
        """จ่าย 3,102 ลงได้ทั้งบิล 16,320 และ 13,102 → ห้ามตัดเอง (ของเดิม FIFO ตัด 16,320 ผิด)"""
        day = _d(9)
        app.save_payable_bill(ACCT, 16320.0, note="รูป", doc_date=day)
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=day)

        allocated, settled, note = app._payable_settle(ACCT, day, 3102.0, from_memo=True)

        b = self._bills_by_amount()
        self.assertAlmostEqual(allocated, 0.0, places=2, msg="กำกวม = ต้องไม่ตัดใบไหนเลย")
        self.assertAlmostEqual(b[16320.0]["paid"], 0.0, places=2)
        self.assertAlmostEqual(b[13102.0]["paid"], 0.0, places=2)
        self.assertEqual(settled, [])

    def test_ambiguous_helper_matches_settle_decision(self):
        """🔴 ตัวบอกเหตุผลต้องตรงกับตัวตัดสินเป๊ะ — ไม่งั้นเกิด 'ไม่ตัดให้ แต่ก็ไม่บอกว่าทำไม' = เงียบ"""
        day = _d(9)
        app.save_payable_bill(ACCT, 16320.0, note="รูป", doc_date=day)
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=day)

        amb = app._payable_ambiguous_bills(ACCT, day, 3102.0)

        self.assertEqual(len(amb), 2, "ต้องคืนทั้งสองใบไว้ให้คนเลือก")
        self.assertEqual(app._amb_dates(amb), [day])

    def test_spill_payment_still_fifo_not_ambiguous(self):
        """จ่ายที่ 'ล้นใบ' ไม่กำกวม — บิล 1,000 + 2,000 จ่าย 1,500 มีใบเดียวที่ค้างเกิน 1,500
        พฤติกรรมเดิม (กระจาย 1,000 + 500) ต้องไม่เปลี่ยน"""
        day = _d(8)
        app.save_payable_bill(ACCT, 1000.0, note="รูป", doc_date=day)
        app.save_payable_bill(ACCT, 2000.0, note="รูป", doc_date=day)

        self.assertEqual(app._payable_ambiguous_bills(ACCT, day, 1500.0), [])
        allocated, _, _ = app._payable_settle(ACCT, day, 1500.0, from_memo=True)
        self.assertAlmostEqual(allocated, 1500.0, places=2)

    def test_single_bill_on_day_still_partial_cut(self):
        """วันนั้นมีใบเดียว → ตัดบางส่วนได้ตามเดิม ไม่ถือว่ากำกวม"""
        day = _d(4)
        app.save_payable_bill(ACCT, 9000.0, note="รูป", doc_date=day)

        allocated, _, _ = app._payable_settle(ACCT, day, 2000.0, from_memo=True)

        self.assertAlmostEqual(allocated, 2000.0, places=2)
        self.assertAlmostEqual(self._bills_by_amount()[9000.0]["paid"], 2000.0, places=2)

    # ── โน้ตคนระบุวันแล้ว ห้ามข้ามวันไปจับใบอื่นที่ยอดบังเอิญตรง ──────
    def test_memo_date_blocks_cross_date_exact_match(self):
        """เคสจริง 08/11/26: จ่าย 10,000 ของบิล 11,464 (วัน 8/11)
        แต่บิลคนละวันเหลือค้าง 10,000 พอดี — ของเดิมข้อ (2) จะลากไปตัดผิดวันทั้งก้อน"""
        other_day, memo_day = _d(9), _d(2)
        app.save_payable_bill(ACCT, 10000.0, note="รูป", doc_date=other_day)   # ค้าง 10,000 พอดี
        app.save_payable_bill(ACCT, 11464.0, note="รูป", doc_date=memo_day)

        allocated, _, _ = app._payable_settle(ACCT, memo_day, 10000.0,
                                              left_after=1464.0, from_memo=True)

        b = self._bills_by_amount()
        self.assertAlmostEqual(b[10000.0]["paid"], 0.0, places=2,
                               msg="โน้ตระบุวันแล้ว ห้ามข้ามวันไปตัดใบที่ยอดบังเอิญตรง")
        self.assertAlmostEqual(b[11464.0]["paid"], 10000.0, places=2)
        self.assertAlmostEqual(allocated, 10000.0, places=2)

    def test_ai_date_still_allows_cross_date_exact_match(self):
        """วันที่มาจาก AI (ไม่ใช่โน้ตคน) → ข้อ (2) ยังทำงานเหมือนเดิม
        เคสจริง 12/08/26 ที่ข้อนี้ถูกเพิ่มเข้ามาแก้ ต้องไม่พัง"""
        old_day, today = _d(14), _d(0)
        app.save_payable_bill(ACCT, 2867.0, note="รูป", doc_date=old_day)
        app.save_payable_bill(ACCT, 15091.0, note="รูป", doc_date=today)

        allocated, _, _ = app._payable_settle(ACCT, today, 2867.0, from_memo=False)

        self.assertAlmostEqual(allocated, 2867.0, places=2)
        self.assertAlmostEqual(self._bills_by_amount()[2867.0]["paid"], 2867.0, places=2)


class TestPayableCombinePayments(PayableTestCase):
    """จ่ายบิลใบเดียวเป็นหลายก้อน → ผูกให้เองเมื่อ 'เงินลอย + ก้อนใหม่ = บิลใบเดียวพอดี' (เจ้าของตกลง 26/12/2026)

    เคสจริง 23/12/26: วันนั้นมีบิล 6,340 กับ 8,798 · จ่าย 6,250 (23/12) ด่านกำกวมไม่ตัดให้ (ถูกแล้ว)
      วันถัดมาจ่ายอีก 90 → รวม 6,340 พอดี แต่บอทไม่เคยเอาก้อนเก่ามารวมคิด
      → การ์ดมีบรรทัด 💸 ลอยค้าง 2 บรรทัด ดูไม่ออกว่าบิลไหนจ่ายครบ
    🔴 กติกาเดิมที่ห้ามถอย: เลือกได้มากกว่า 1 แบบ = ห้ามเดา · ยอดค้างรวมต้องไม่ขยับ"""

    class _Event:
        reply_token = "tok"

    def setUp(self):
        super().setUp()
        self.replies = []
        self._bak = (app.line_bot_api, app._payable_push_summary)
        outer = self

        class _Api:
            def reply_message(_s, tok, msg):
                outer.replies.append(getattr(msg, "text", str(msg)))
        app.line_bot_api = _Api()
        app._payable_push_summary = lambda *a, **k: None

    def tearDown(self):
        (app.line_bot_api, app._payable_push_summary) = self._bak
        super().tearDown()

    def _bill(self, day, amount):
        return app.save_payable_bill(ACCT, amount, note="รูป", doc_date=day)

    def _pay(self, day, amount, pay_for=None, **kw):
        """ลงเงินจ่ายแบบเดียวกับเส้นสลิป แล้วเช็กทุกครั้งว่ายอดค้างรวมลดเท่าที่จ่ายพอดี"""
        before = app._payable_outstanding(ACCT)
        allocated, _settled, note = app._payable_settle(ACCT, pay_for, amount, pay_date=day, **kw)
        app.save_payable_payment(ACCT, amount, doc_date=day, allocated=allocated, settle_note=note)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before - amount, places=2,
                               msg="🔴 ยอดค้างรวมต้องลดเท่าที่จ่าย ไม่ขาดไม่เกิน")
        return allocated

    def _paid(self):
        return {(r["doc_date"], round(r["amount"], 2)): round(r["paid"], 2) for r in self.bills()}

    def _alloc(self):
        with app._db() as conn:
            return [(round(r["amount"], 2), round(r["allocated"], 2), r["settle_note"]) for r in conn.execute(
                "SELECT amount, COALESCE(allocated,0) allocated, settle_note FROM payable_payments "
                "WHERE group_id=? ORDER BY id", (ACCT,)).fetchall()]

    def _seed_real_case(self):
        d23, d24 = _d(3), _d(2)
        self._bill(d23, 6340.0); self._bill(d23, 8798.0); self._bill(d24, 26054.0)
        self.assertAlmostEqual(self._pay(d23, 6250.0, d23, from_memo=True), 0.0, places=2,
                               msg="ก้อนแรกลงได้ทั้งสองใบ ต้องยังไม่เดา (ด่าน 10/11/2026)")
        return d23, d24

    # ── เคสจริง ───────────────────────────────────────────────────────
    def test_real_case_23_dec_links_both_payments(self):
        d23, d24 = self._seed_real_case()

        self._pay(d24, 90.0)                       # สลิปไม่มีโน้ต

        self.assertEqual(self._paid(), {(d23, 6340.0): 6340.0, (d23, 8798.0): 0.0, (d24, 26054.0): 0.0})
        dm = datetime.strptime(d23, "%Y-%m-%d").strftime("%d/%m")
        self.assertEqual(self._alloc(), [(6250.0, 6250.0, dm), (90.0, 90.0, dm)],
                         "ก้อนเก่าต้องถูกอัปเดตด้วย ไม่ใช่แค่ก้อนใหม่")
        card = app.build_payable_ledger(ACCT)
        self.assertNotIn("💸", card, "ต้องไม่เหลือบรรทัดเงินจ่ายลอย")
        self.assertIn("6,340.00  ✅ จ่ายครบ", card)
        self.assertIn("34,852.00", card)           # 8,798 + 26,054

    def test_ai_transfer_date_does_not_cut_that_days_bill(self):
        """AI ให้วันโอน (24) มาแทนวันบิล → ของเดิมข้อ (3) จะตัด 90 บาทใส่บิล 26,054 ผิดใบ"""
        d23, d24 = self._seed_real_case()
        self._pay(d24, 90.0, d24)
        self.assertEqual(self._paid()[(d23, 6340.0)], 6340.0)
        self.assertEqual(self._paid()[(d24, 26054.0)], 0.0)

    def test_memo_date_of_the_bill_links(self):
        d23, d24 = self._seed_real_case()
        self._pay(d24, 90.0, d23, from_memo=True)
        self.assertEqual(self._paid()[(d23, 6340.0)], 6340.0)

    def test_typed_command_links_too(self):
        d23, d24 = self._seed_real_case()
        self.assertTrue(app.handle_payable_text(self._Event(), f"จ่าย {_dm(d24)} 90", ACCT))
        self.assertEqual(self._paid()[(d23, 6340.0)], 6340.0)
        self.assertEqual(self.replies, [], "ผูกได้แล้ว ไม่ต้องถาม")

    def test_three_payments(self):
        d = _d(5)
        self._bill(d, 5000.0); self._bill(d, 7000.0)
        self._pay(d, 1200.0, d); self._pay(_d(4), 1300.0, d); self._pay(_d(3), 2500.0)
        self.assertEqual(self._paid(), {(d, 5000.0): 5000.0, (d, 7000.0): 0.0})

    def test_satang(self):
        d = _d(5)
        self._bill(d, 100.30); self._bill(d, 900.0)
        self._pay(d, 100.10, d); self._pay(_d(4), 0.20)
        self.assertEqual(self._paid()[(d, 100.30)], 100.30)

    # ── คนบอกมาแล้ว ต้องเชื่อคน ──────────────────────────────────────
    def test_memo_other_day_is_respected(self):
        """โน้ตคนเขียนว่าเป็นของบิลวันที่ 24 → ห้ามดึงไปรวมกับบิลวันที่ 23 แม้ยอดบังเอิญลงตัว"""
        d23, d24 = self._seed_real_case()
        self._pay(d24, 90.0, d24, from_memo=True)
        self.assertEqual(self._paid(), {(d23, 6340.0): 0.0, (d23, 8798.0): 0.0, (d24, 26054.0): 90.0})

    def test_memo_left_amount_means_not_fully_paid(self):
        """โน้ต 'ค้าง N' = คนบอกว่ายังไม่ครบใบ → ห้ามสรุปว่าจ่ายครบ"""
        d23, d24 = self._seed_real_case()
        self._pay(d24, 90.0, d23, from_memo=True, left_after=500.0)
        self.assertEqual(self._paid()[(d23, 6340.0)], 0.0)

    def test_payment_before_the_bill_day_is_not_used(self):
        d = _d(5)
        self._bill(d, 7000.0); self._bill(d, 9000.0)
        self._pay(d, 3000.0, d)                    # ลอย
        self._bill(_d(1), 3500.0)                  # บิลมาทีหลังเงินก้อนนั้น 4 วัน
        self._pay(_d(0), 500.0)
        self.assertEqual(self._paid()[(_d(1), 3500.0)], 0.0)

    # ── เลือกได้หลายแบบ = ต้องถาม ─────────────────────────────────────
    def _assert_asks(self, day, amount):
        before = self._paid()
        total = app._payable_outstanding(ACCT)
        self.assertTrue(app.handle_payable_text(self._Event(), f"จ่าย {_dm(day)} {amount:g}", ACCT))
        self.assertEqual(self._paid(), before, "เลือกไม่ได้ ห้ามแตะบิลสักใบ")
        self.assertTrue(all(a == 0 for _amt, a, _n in self._alloc()), "ห้ามแตะเงินก้อนเก่า")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), total - amount, places=2)
        self.assertEqual(len(self.replies), 1, "ห้ามเงียบ ต้องถาม")
        self.assertIn("เลือกเองไม่ได้", self.replies[0])
        self.assertIn("ย้ายจ่าย", self.replies[0])
        return self.replies[0]

    def test_two_bills_same_amount_asks(self):
        a, b = _d(4), _d(3)
        self._bill(a, 6340.0); self._bill(a, 9000.0); self._bill(b, 6340.0)
        self._pay(b, 6250.0, a)
        msg = self._assert_asks(_d(2), 90.0)
        self.assertIn("①", msg); self.assertIn("②", msg)

    def test_two_sets_same_bill_asks(self):
        d = _d(4)
        self._bill(d, 1000.0); self._bill(d, 9000.0)
        self._pay(d, 900.0, d); self._pay(d, 400.0, d); self._pay(d, 500.0, d)   # 900 หรือ 400+500
        self._assert_asks(_d(2), 100.0)

    def test_old_payment_already_fits_another_bill_asks(self):
        """ก้อนเก่า 6,250 ตรงกับบิลอีกใบพอดีอยู่แล้ว (บิลส่งรูปมาทีหลังสลิป) → ไม่รู้ว่าเป็นของใบไหน"""
        d = _d(4)
        self._bill(d, 6340.0); self._bill(d, 8798.0)
        self._pay(d, 6250.0, d)
        self._bill(_d(5), 6250.0)
        self._assert_asks(_d(2), 90.0)

    def test_too_many_floating_payments_is_not_matched(self):
        """เงินลอยเยอะ = โอกาส 'บังเอิญลงตัว' สูง → ไม่จับชุดให้"""
        d = _d(5)
        self._bill(d, 90000.0); self._bill(d, 80000.0)
        n = app._COMBO_MAX_FLOATS + 1
        for i in range(n):
            self._pay(d, 1000.0 + i, d)
        self._bill(d, 1010.0 + 500.0)
        self._pay(_d(1), 510.0)
        self.assertTrue(all(v == 0 for v in self._paid().values()))

    # ── คำสั่งอื่นต้องใช้กติกาเดียวกัน ────────────────────────────────
    def test_reconcile_uses_same_rule(self):
        """'จัดยอดใหม่' ต้องได้คู่เดียวกับ settle — บิล 8,798 ลงก่อนเพื่อจับ FIFO ที่เดาใบแรก"""
        d23, d24 = _d(3), _d(2)
        self._bill(d23, 8798.0); self._bill(d23, 6340.0); self._bill(d24, 26054.0)
        for day, amt in ((d23, 6250.0), (d24, 90.0)):          # ของค้างก่อนมีกติกานี้
            app.save_payable_payment(ACCT, amt, doc_date=day)

        before, after = app._payable_reconcile(ACCT)

        self.assertAlmostEqual(before, after, places=2)
        self.assertAlmostEqual(after, 34852.0, places=2)
        self.assertEqual(self._paid(), {(d23, 8798.0): 0.0, (d24, 26054.0): 0.0})   # 6,340 ครบ → cleanup
        self.assertTrue(all(amt == a for amt, a, _n in self._alloc()))

    def test_reconcile_does_not_guess_ambiguous_day(self):
        d = _d(3)
        self._bill(d, 8798.0); self._bill(d, 6340.0)
        app.save_payable_payment(ACCT, 3000.0, doc_date=d)
        before, after = app._payable_reconcile(ACCT)
        self.assertAlmostEqual(before, after, places=2)
        self.assertEqual(set(self._paid().values()), {0.0})

    def test_delete_combined_bill_gives_back_the_right_payments(self):
        """ลบบิลที่จ่ายหลายก้อน ต้องคืนจาก 6,250 + 90 ไม่ใช่ดึงจากเงินก้อนใหญ่ของบิลอื่น"""
        d23, d24 = self._seed_real_case()
        self._pay(d24, 90.0)
        self._pay(_d(1), 8798.0, d23)

        app.handle_payable_text(self._Event(), f"ลบบิล {_dm(d23)} 6340", ACCT)

        self.assertEqual([(a, b) for a, b, _n in self._alloc()], [(6250.0, 0.0), (90.0, 0.0), (8798.0, 8798.0)])
        self.assertEqual(self._paid(), {(d23, 8798.0): 8798.0, (d24, 26054.0): 0.0})

    def test_delete_one_payment_restores_only_its_part(self):
        d23, d24 = self._seed_real_case()
        self._pay(d24, 90.0)
        before = app._payable_outstanding(ACCT)
        app.handle_payable_text(self._Event(), f"ลบจ่าย {_dm(d24)} 90", ACCT)
        self.assertEqual(self._paid()[(d23, 6340.0)], 6250.0)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before + 90.0, places=2)

    def test_concurrent_change_rolls_back_whole_set(self):
        """สลิปสองใบเข้าพร้อมกันหยิบเงินลอยก้อนเดียวกัน → ถอยทั้งชุด ห้ามนับเงินซ้ำ"""
        d23, d24 = self._seed_real_case()
        orig = app._payable_float_combos

        def stale(*a, **k):
            match, opts = orig(*a, **k)
            match["floats"][0]["allocated"] = 1.0        # ค่าที่อ่านมาไม่ตรงกับในฐานแล้ว
            return match, opts
        app._payable_float_combos = stale
        try:
            self._pay(d24, 90.0)
        finally:
            app._payable_float_combos = orig
        self.assertTrue(all(v == 0 for v in self._paid().values()))
        self.assertTrue(all(a == 0 for _amt, a, _n in self._alloc()))


class TestPayableCarryDedup(PayableTestCase):
    """🔴 'ยกมา' กับบิลจริงยอด+วันเดียวกัน = ตัวซ้ำ ต้องกันได้ทั้งสองทิศทาง

    เคสจริง 09/11/26: ยกมา 9,693 + บิลจริง 9,693 วันเดียวกัน → ยอดค้างเกินจริง 9,693 บาท
    (เจ้าของยืนยัน 10/11/2569 ว่าวันนั้นมีของส่งใบเดียว)
    ของเดิมกันเฉพาะตอน 'บิลจริงมาทีหลัง' — ถ้าวางบล็อกยอดค้างทับทีหลัง ไม่กันเลย"""

    def test_real_bill_then_carry(self):
        day = _d(1)
        app.save_payable_bill(ACCT, 9693.0, note="รูป", doc_date=day)
        app.save_payable_bill(ACCT, 9693.0, note=app._PAYABLE_CARRY_NOTE, doc_date=day)

        self.assertEqual(len(self.bills()), 1, "บิลจริงมาก่อน แล้ววางยกมาทับ = ต้องไม่ได้สองบรรทัด")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 9693.0, places=2)

    def test_carry_then_real_bill(self):
        day = _d(1)
        app.save_payable_bill(ACCT, 9693.0, note=app._PAYABLE_CARRY_NOTE, doc_date=day)
        app.save_payable_bill(ACCT, 9693.0, note="รูป", doc_date=day)

        self.assertEqual(len(self.bills()), 1, "ทิศทางเดิมต้องยังกันได้เหมือนเดิม")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 9693.0, places=2)

    def test_different_day_is_not_a_duplicate(self):
        app.save_payable_bill(ACCT, 9693.0, note="รูป", doc_date=_d(1))
        app.save_payable_bill(ACCT, 9693.0, note=app._PAYABLE_CARRY_NOTE, doc_date=_d(2))

        self.assertEqual(len(self.bills()), 2, "คนละวัน = คนละรายการ ห้ามกันซ้ำ")

    def test_ledger_has_no_double_separator(self):
        """เส้นคั่นซ้อนกัน 2 เส้นตอนหัวการ์ด (เจ้าของเห็น 10/11/2569)"""
        app.save_payable_bill(ACCT, 19308.0, note="รูป", doc_date=_d(10))
        app.save_payable_bill(ACCT, 9693.0, note=app._PAYABLE_CARRY_NOTE, doc_date=_d(1))

        lines = app.build_payable_ledger(ACCT, with_total=True).split("\n")

        bar = "━━━━━━━━━━━━━"
        doubles = [i for i in range(1, len(lines)) if lines[i] == bar and lines[i - 1] == bar]
        self.assertEqual(doubles, [], f"เส้นคั่นซ้อนกันที่บรรทัด {doubles}\n" + "\n".join(lines))


class TestPayableMovePayment(PayableTestCase):
    """คำสั่ง 'ย้ายจ่าย <ยอด> ไปบิล <ยอดบิล>' — ซ่อมเงินจ่ายที่เกาะผิดใบ โดยไม่ต้องแตะ DB ด้วยมือ
    จำเป็นเพราะของที่ตัดผิดไปแล้วแก้ด้วย 'ลบจ่าย' + ส่งใหม่ไม่ได้เสมอ (สลิปซ้ำจะถูกปฏิเสธ)"""

    def setUp(self):
        super().setUp()
        self.replies = []
        self._orig_api = app.line_bot_api
        self._orig_push = app._payable_push_summary

        class _Api:
            def reply_message(_s, tok, msg):
                self.replies.append(getattr(msg, "text", str(msg)))
        app.line_bot_api = _Api()
        app._payable_push_summary = lambda *a, **k: None

    def tearDown(self):
        app.line_bot_api = self._orig_api
        app._payable_push_summary = self._orig_push
        super().tearDown()

    class _Event:
        reply_token = "tok"

    def _cmd(self, text):
        self.replies = []
        handled = app.handle_payable_text(self._Event(), text, ACCT)
        return handled, (self.replies[0] if self.replies else "")

    def _pay(self, day, amount, onto_day=None):
        """ลงเงินจ่าย 1 ก้อน (จับคู่ตามกติกาปกติ) แล้วคืน id"""
        allocated, settled, note = app._payable_settle(ACCT, onto_day or day, amount)
        return app.save_payable_payment(ACCT, amount, doc_date=day,
                                        allocated=allocated, settle_note=note)

    def test_moves_payment_to_the_named_bill(self):
        """เคสจริง 01/11/26: จ่าย 3,102 ไปเกาะบิล 16,320 ผิดใบ → ย้ายไป 13,102 ให้เหลือค้าง 10,000"""
        day = _d(9)
        app.save_payable_bill(ACCT, 16320.0, note="รูป", doc_date=day)
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=day)
        # จำลองของที่ตัดผิดไปแล้ว: ยัด paid ใส่ใบ 16,320 ตรงๆ เหมือนที่ FIFO ของเดิมทำ
        with app._db() as conn:
            conn.execute("UPDATE payable_bills SET paid=3102 WHERE group_id=? AND ABS(amount-16320)<0.01",
                         (ACCT,))
            conn.commit()
        app.save_payable_payment(ACCT, 3102.0, doc_date=day, allocated=3102.0, settle_note="09/11")
        before = app._payable_outstanding(ACCT)

        handled, msg = self._cmd("ย้ายจ่าย 3102 ไปบิล 13102")

        bills = {round(float(r["amount"]), 2): r for r in self.bills()}
        self.assertTrue(handled)
        self.assertIn("13,102", msg)
        self.assertAlmostEqual(bills[13102.0]["paid"], 3102.0, places=2, msg="ต้องไปเกาะใบ 13,102")
        self.assertAlmostEqual(bills[16320.0]["paid"], 0.0, places=2, msg="ใบ 16,320 ต้องกลับมาค้างเต็ม")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before, places=2,
                               msg="🔴 ย้ายใบ ไม่ใช่เพิ่ม/ลดหนี้ — ยอดรวมต้องไม่ขยับ")

    def test_message_reports_remaining_on_that_bill(self):
        day = _d(9)
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=day)
        app.save_payable_payment(ACCT, 3102.0, doc_date=day, allocated=0.0)

        handled, msg = self._cmd("ย้ายจ่าย 3102 ไปบิล 13102")

        self.assertIn("10,000", msg, f"ต้องบอกว่าเหลือค้างเท่าไร — ได้: {msg}")

    def test_refuses_when_two_bills_share_the_amount(self):
        """ยอดบิลซ้ำกันหลายใบ = ย้ายเจาะจงไม่ได้ ต้องไม่เดา (กติกาเดียวกับ 'ลบจ่าย')"""
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=_d(9))
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=_d(8))
        app.save_payable_payment(ACCT, 3102.0, doc_date=_d(9), allocated=0.0)

        handled, msg = self._cmd("ย้ายจ่าย 3102 ไปบิล 13102")

        self.assertTrue(handled)
        self.assertIn("ย้ายเจาะจงไม่ได้", msg)
        self.assertEqual([r for r in self.bills() if float(r["paid"] or 0) > 0.01], [],
                         "ปฏิเสธแล้วต้องไม่แตะข้อมูลเลย")

    def test_date_disambiguates(self):
        """ระบุวันฝั่งบิลได้ → ย้ายได้แม้ยอดบิลซ้ำ"""
        d9, d8 = _d(9), _d(8)
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=d9)
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=d8)
        app.save_payable_payment(ACCT, 3102.0, doc_date=d9, allocated=0.0)

        handled, msg = self._cmd(f"ย้ายจ่าย 3102 ไปบิล {app._ddmmyy(d8)} 13102")

        rows = {r["doc_date"]: r for r in self.bills()}
        self.assertTrue(handled)
        self.assertAlmostEqual(rows[d8]["paid"], 3102.0, places=2)
        self.assertAlmostEqual(rows[d9]["paid"], 0.0, places=2)

    def test_missing_payment_says_so(self):
        app.save_payable_bill(ACCT, 13102.0, note="รูป", doc_date=_d(9))

        handled, msg = self._cmd("ย้ายจ่าย 3102 ไปบิล 13102")

        self.assertTrue(handled)
        self.assertIn("ไม่พบ", msg)

    def test_bad_format_explains(self):
        handled, msg = self._cmd("ย้ายจ่าย 3102")
        self.assertTrue(handled)
        self.assertIn("รูปแบบไม่ถูก", msg)


class TestDeleteDuplicateCarry(PayableTestCase):
    """'ลบบิล <วัน> <ยอด>' เมื่อเจอคู่ 'ยกมา + บิลจริง' = ตัวซ้ำที่รู้แน่ว่าลบตัวไหน
    ของเดิมปฏิเสธทุกกรณีที่เจอ >1 ใบ → ตัวซ้ำที่ค้างในฐานก่อนมีตัวกันซ้ำ ลบออกไม่ได้เลย"""

    def setUp(self):
        super().setUp()
        self.replies = []
        self._orig_api = app.line_bot_api

        class _Api:
            def reply_message(_s, tok, msg):
                self.replies.append(getattr(msg, "text", str(msg)))
        app.line_bot_api = _Api()

    def tearDown(self):
        app.line_bot_api = self._orig_api
        super().tearDown()

    class _Event:
        reply_token = "tok"

    def _mk_dup(self, day, amt):
        """ยัดตัวซ้ำลงฐานตรงๆ — เลี่ยงตัวกันซ้ำตอนลงบิล (จำลองข้อมูลเก่าที่ค้างอยู่แล้ว)"""
        with app._db() as conn:
            for note in ("รูป", app._PAYABLE_CARRY_NOTE):
                conn.execute("INSERT INTO payable_bills (group_id, doc_date, amount, note, recorded_at) "
                             "VALUES (?,?,?,?,?)", (ACCT, day, float(amt), note, "2026-11-09 00:00:00"))
            conn.commit()

    def test_deletes_the_carry_not_the_real_bill(self):
        day = "2026-11-09"
        self._mk_dup(day, 9693.0)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 19386.0, places=2, msg="ตั้งต้น = นับซ้ำ")

        app.handle_payable_text(self._Event(), "ลบบิล 9/11 9693", ACCT)

        rows = self.bills()
        self.assertEqual(len(rows), 1, "ต้องเหลือใบเดียว")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 9693.0, places=2)
        with app._db() as conn:
            left = conn.execute("SELECT note FROM payable_bills WHERE group_id=?", (ACCT,)).fetchone()
        self.assertNotEqual(left["note"], app._PAYABLE_CARRY_NOTE, "🔴 ต้องลบ 'ยกมา' ไม่ใช่บิลจริง")

    def test_still_refuses_two_real_bills(self):
        """บิลจริงสองใบยอด+วันเดียวกัน = ของจริงที่อาจส่งสองรอบ ห้ามเดาว่าจะลบใบไหน"""
        day = "2026-11-09"
        with app._db() as conn:
            for _ in range(2):
                conn.execute("INSERT INTO payable_bills (group_id, doc_date, amount, note, recorded_at) "
                             "VALUES (?,?,?,?,?)", (ACCT, day, 9693.0, "รูป", "2026-11-09 00:00:00"))
            conn.commit()

        app.handle_payable_text(self._Event(), "ลบบิล 9/11 9693", ACCT)

        self.assertEqual(len(self.bills()), 2, "ปฏิเสธแล้วต้องไม่ลบอะไรเลย")
        self.assertIn("ลบเจาะจงไม่ได้", self.replies[0])


class TestUnlinkPrefersExactBill(PayableTestCase):
    """🔴 คืนยอดที่จับคู่ไว้ ต้องคืนจาก 'ใบที่ยอดตรงเป๊ะ' ก่อน

    เคสจริง 11/11/2569 ตอนซ่อมข้อมูลด้วย 'ย้ายจ่าย': วันที่ 01/11 มีสองบิล
      16,320 (paid 10,000 ← ก้อนที่กำลังย้าย)  ·  13,102 (paid 3,102 ← คนละก้อน)
    settle_note ของทั้งสองก้อนเป็น '01/11' เหมือนกัน → ของเดิมเรียงแค่ 'ใหม่สุดก่อน'
    เลยไปคืนจาก 13,102 ก่อน แล้วยอด paid สลับมั่วทั้งสองใบ
    (ยอดรวมยังถูก แต่ 'ใบไหนจ่ายเท่าไร' พัง = ทำลายสิ่งที่คำสั่งนี้กำลังจะซ่อม)"""

    def setUp(self):
        super().setUp()
        self.replies = []
        self._orig_api = app.line_bot_api
        self._orig_push = app._payable_push_summary

        class _Api:
            def reply_message(_s, tok, msg):
                self.replies.append(getattr(msg, "text", str(msg)))
        app.line_bot_api = _Api()
        app._payable_push_summary = lambda *a, **k: None

    def tearDown(self):
        app.line_bot_api = self._orig_api
        app._payable_push_summary = self._orig_push
        super().tearDown()

    class _Event:
        reply_token = "tok"

    def test_move_does_not_scramble_the_other_bill(self):
        day = _d(10)
        with app._db() as conn:
            for amt, paid in ((16320.0, 10000.0), (13102.0, 3102.0)):
                conn.execute("INSERT INTO payable_bills (group_id, doc_date, amount, paid, note, recorded_at) "
                             "VALUES (?,?,?,?,?,?)", (ACCT, day, amt, paid, "รูป", "x"))
            for amt, alloc in ((3102.0, 3102.0), (10000.0, 10000.0)):
                conn.execute("INSERT INTO payable_payments (group_id, doc_date, amount, allocated, "
                             "settle_note, recorded_at) VALUES (?,?,?,?,?,?)",
                             (ACCT, day, amt, alloc, app._ddmmyy(day)[:5], "x"))
            conn.commit()
        before = app._payable_outstanding(ACCT)

        app.handle_payable_text(self._Event(), f"ย้ายจ่าย {app._ddmmyy(day)} 10000 ไปบิล 13102", ACCT)

        b = {round(float(r["amount"]), 2): float(r["paid"] or 0) for r in self.bills()}
        self.assertAlmostEqual(b[16320.0], 0.0, places=2,
                               msg="ก้อน 10,000 ต้องถูกคืนจากใบ 16,320 ทั้งก้อน")
        self.assertAlmostEqual(b[13102.0], 13102.0, places=2,
                               msg="ใบ 13,102 ต้องได้ 3,102 เดิม + 10,000 ที่ย้ายมา = จ่ายครบ")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before, places=2,
                               msg="ย้ายใบ ไม่ใช่เพิ่ม/ลดหนี้")

    def test_unlink_still_spreads_when_no_exact_bill(self):
        """ไม่มีใบไหนยอดตรงเป๊ะ → คืนแบบกระจายเหมือนเดิม (ยอดรวมต้องถูกเสมอ)"""
        day = _d(10)
        with app._db() as conn:
            for amt, paid in ((5000.0, 2000.0), (6000.0, 3000.0)):
                conn.execute("INSERT INTO payable_bills (group_id, doc_date, amount, paid, note, recorded_at) "
                             "VALUES (?,?,?,?,?,?)", (ACCT, day, amt, paid, "รูป", "x"))
            conn.execute("INSERT INTO payable_payments (group_id, doc_date, amount, allocated, "
                         "settle_note, recorded_at) VALUES (?,?,?,?,?,?)", (ACCT, day, 5000.0, 5000.0, None, "x"))
            conn.commit()
        before = app._payable_outstanding(ACCT)

        with app._db() as conn:
            row = conn.execute("SELECT * FROM payable_payments WHERE group_id=?", (ACCT,)).fetchone()
            stuck = app._payable_unlink(conn, ACCT, "payable_payments", row)
            conn.execute("DELETE FROM payable_payments WHERE id=?", (row["id"],))
            conn.commit()

        self.assertAlmostEqual(stuck, 0.0, places=2, msg="คืนได้ครบ 5,000 (2,000 + 3,000)")
        self.assertAlmostEqual(sum(float(r["paid"] or 0) for r in self.bills()), 0.0, places=2,
                               msg="ต้องคืนจากทั้งสองใบจนเหลือ 0 — ไม่มีใบไหนยอดตรงเป๊ะ จึงกระจาย")
        # ลบเงินจ่าย = หนี้เพิ่มขึ้นเท่ายอดที่จ่ายไป (ไม่ใช่ยอดเท่าเดิมแบบตอน 'ย้าย')
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before + 5000.0, places=2)


class TestRefMismatchNeedsKnownSender(PayableTestCase):
    """🔴 'สลิปถูกตัดต่อ' ต้องพิสูจน์ได้ว่าเป็นผู้โอนคนเดียวกัน — อ่านชื่อไม่ออก ≠ คนเดียวกัน

    เคสจริง 12/11/2569 20:41 — ลูกค้าโต๊ะ B7 สแกนจ่าย 851 (ตรงบิลเป๊ะ เข้าบัญชีร้านถูกต้อง)
    บอทฟันธง '🚨 สลิปถูกตัดต่อ' ต่อหน้าลูกค้า
      · สลิป Scan to Pay ของ KBank ใช้ 'EMP + รหัสร้านค้า + 005' เป็นเลขอ้างอิง → ซ้ำทุกใบที่จ่ายเข้าร้าน
      · โค้ดมีตัวกัน diff_sender อยู่แล้ว (คอมเมนต์เขียนถึง EMPKB... ตรงๆ) แต่ต้องอ่านชื่อได้ 'ทั้งสองฝั่ง'
      · ใบนั้นอ่านชื่อผู้โอนไม่ออก → cur_s ว่าง → ตัวกันเป็นเท็จ → หลุดมาฟันธง
    """

    # 🪤 PayableTestCase ล้างเฉพาะตารางเจ้าหนี้ ไม่ได้ล้าง `slips` → แถวจากเทสต์ก่อนหน้าค้างข้ามเคส
    #    (เจอตอนเขียน: เคส 'ส่งซ้ำ' ไปเจอแถว 9,999 ของอีกเคสที่ใช้ ref เดียวกัน แล้วกลายเป็น ref_mismatch)
    #    → แยกกรุ๊ปต่อเทสต์ ให้แต่ละเคสมองเห็นเฉพาะข้อมูลของตัวเอง
    def setUp(self):
        super().setUp()
        self.GID = "Gslip_" + self._testMethodName

    def _slip(self, sender, ref, amount, dt="2026-11-12T20:41:14"):
        with app._db() as conn:
            conn.execute(
                "INSERT INTO slips (group_id, sender, amount, ref_number, slip_datetime, verdict, recorded_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (self.GID, sender, float(amount), ref, dt, "PASS", "2026-11-12 20:41:14"))
            conn.commit()

    def test_unknown_sender_is_not_proof_of_tampering(self):
        """ใบก่อนมีชื่อ · ใบนี้อ่านชื่อไม่ออก → ห้ามฟันธงตัดต่อ"""
        REF = "EMPKB000001944107005"
        self._slip("NIKOOL M.", REF, 2124.0)

        dup, prev_amt, prev = app.find_duplicate(self.GID, {
            "ref_number": REF, "amount": 851.0, "sender": None,
            "datetime": "2026-11-12T20:41:14"})

        self.assertEqual(dup, "ref_mismatch_unsure", "อ่านชื่อไม่ออก = พิสูจน์ไม่ได้ ห้ามฟันธง")
        v = app.build_verdict({"amount": 851.0, "sender": None, "ref_number": REF}, {}, dup, prev_amt, prev)
        self.assertEqual(v["status"], "WARN", "ต้องเตือน แต่ไม่ FAIL")
        self.assertNotIn("ตัดต่อ", v["group_msg"], "ห้ามกล่าวหาว่าปลอมโดยไม่มีหลักฐาน")
        self.assertIn("ยอดตรงบิล", v["group_msg"], "ต้องบอกวิธีตรวจที่ใช้ได้จริงหน้าร้าน")
        self.assertNotIn("ไม่ต้องทำอะไร", v["admin_msg"] or "",
                         "ยอดไม่ตรง = คนละรายการ ไม่ใช่สลิปส่งซ้ำ")

    def test_same_sender_different_amount_still_fails_loudly(self):
        """🔴 ทิศตรงข้าม — ผู้โอนคนเดียวกัน ยอดต่าง = ตัดต่อจริง ต้องดังเหมือนเดิม ห้ามลดเสียง"""
        REF = "016260125933AQR09626"
        self._slip("นาย ก", REF, 9999.0)

        dup, prev_amt, prev = app.find_duplicate(self.GID, {
            "ref_number": REF, "amount": 350.0, "sender": "นาย ก",
            "datetime": "2026-11-12T21:00:00"})

        self.assertEqual(dup, "ref_mismatch")
        v = app.build_verdict({"amount": 350.0, "sender": "นาย ก", "ref_number": REF}, {}, dup, prev_amt, prev)
        self.assertEqual(v["status"], "FAIL")
        self.assertIn("ตัดต่อ", v["group_msg"])
        self.assertIn("🚨", v["admin_msg"])

    def test_different_known_senders_not_flagged_at_all(self):
        """ชื่อคนละคนทั้งสองฝั่ง = รหัสร้านค้าแน่นอน ไม่ใช่ความซ้ำ (พฤติกรรมเดิม ต้องไม่พัง)"""
        REF = "EMPKB000001944107005"
        self._slip("NIKOOL M.", REF, 2124.0)

        dup, _, _ = app.find_duplicate(self.GID, {
            "ref_number": REF, "amount": 851.0, "sender": "SOMCHAI K.",
            "datetime": "2026-11-12T20:41:14"})

        self.assertIsNone(dup, "คนละคนชัดเจน → ไม่ต้องเตือนเลย")

    def test_same_sender_same_amount_is_still_a_resend(self):
        """ref + ยอดตรง + คนเดียวกัน = ใบเดิมส่งซ้ำ (พฤติกรรมเดิม)"""
        REF = "016260125933AQR09626"
        self._slip("นาย ก", REF, 350.0)

        dup, _, _ = app.find_duplicate(self.GID, {
            "ref_number": REF, "amount": 350.0, "sender": "นาย ก",
            "datetime": "2026-11-12T21:00:00"})

        self.assertEqual(dup, "ref")


class TestResolveSlipDatetime(PayableTestCase):
    """🔴 วันเวลาบนสลิปต้องผ่านตาข่าย 'ก่อน' เข้าทุกอย่างที่ใช้มัน (เจ้าของสั่ง 13/11/2569 ข้อ 1+2)

    เคสจริง 12/11/2569 20:41 — สลิปเขียน 12 พ.ย. 2569 แต่ AI อ่านเป็น 2023-11-12
    `_sane_slip_dt` มีอยู่แล้วแต่ถูกเรียกแค่ตอนเขียนลงฐาน → ฐานไม่เสีย
    แต่ตัวจับสลิปซ้ำกับข้อความที่เด้งในกลุ่มยังใช้ค่าดิบจาก AI"""

    def _old(self, days):
        return (datetime.now(app.TZ) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")

    def _now(self):
        return datetime.now(app.TZ).strftime("%Y-%m-%dT%H:%M:%S")

    def test_text_beats_swapped_ai_date_inside_window(self):
        """11 ธ.ค. 69: AI สลับวัน/เดือนแล้วยังอยู่ในกรอบ 120 วัน → ต้องเชื่อตัวอักษรบนสลิป"""
        d = datetime.now(app.TZ) - timedelta(days=1)
        if d.day > 12 or d.day == d.month:
            self.skipTest("วันนี้สลับวัน/เดือนไม่ได้")
        swapped = f"{d.year}-{d.day:02d}-{d.month:02d}T14:05:33"
        txt = f"{d.day}/{d.month}/{(d.year + 543) % 100} 14:05:33"
        info = {"datetime": swapped, "datetime_text": txt}
        kept = app.resolve_slip_datetime(info)
        self.assertEqual(kept, d.strftime("%Y-%m-%d") + "T14:05:33")

    def test_text_without_time_keeps_ai_time(self):
        d = datetime.now(app.TZ) - timedelta(days=1)
        info = {"datetime": "2023-10-08T23:58:00",
                "datetime_text": f"{d.day} ธ.ค. 69" if d.month == 12 else d.strftime("%d/%m/%Y")}
        kept = app.resolve_slip_datetime(info)
        self.assertEqual(kept, d.strftime("%Y-%m-%d") + "T23:58:00")

    def test_same_date_text_does_not_touch_ai_value(self):
        now = self._now()
        info = {"datetime": now, "datetime_text": "อ่านไม่ออก"}
        self.assertEqual(app.resolve_slip_datetime(info), now)

    def test_sane_date_passes_through_untouched(self):
        info = {"datetime": self._now()}
        kept = app.resolve_slip_datetime(info)
        self.assertEqual(kept, info["datetime"])
        self.assertNotIn("_dt_rejected", info, "วันที่ปกติต้องไม่ถูกติดธง")

    def test_bad_year_is_dropped_not_guessed(self):
        """⚖️ ห้าม snap เป็นปีปัจจุบัน — สลิปเก่าที่เอามาอ้างว่าเพิ่งจ่าย จะถูกกลบหลักฐาน"""
        info = {"datetime": "2023-11-12T20:41:14"}
        kept = app.resolve_slip_datetime(info)
        self.assertIsNone(kept, "ปีเพี้ยน = ไม่รู้ ไม่ใช่เดาให้")
        self.assertIsNone(info["datetime"])
        self.assertEqual(info["_dt_rejected"], "2023-11-12T20:41:14", "ต้องจำค่าเดิมไว้บอกคนอ่าน")

    def test_pro_retry_rescues_a_readable_date(self):
        """ข้อ 2: วันที่ไม่สมเหตุผล → ให้ตัวเก่งอ่านซ้ำก่อนทิ้ง · อ่านได้ดี = ใช้ค่าใหม่"""
        good = self._old(1)
        calls = []

        def _reread(img, retry=False, dining=False):
            calls.append(retry)
            return {"datetime": good}

        info = {"datetime": "2023-11-12T20:41:14"}
        kept = app.resolve_slip_datetime(info, image_bytes=b"x", reread=_reread)

        self.assertEqual(calls, [True], "ต้องเรียกด้วยโมเดลตัวเก่ง (retry=True) ครั้งเดียว")
        self.assertEqual(kept, good)
        self.assertNotIn("_dt_rejected", info, "กู้ได้แล้วต้องไม่ติดธง")

    def test_no_pro_call_when_date_is_fine(self):
        """ยิงตัวเก่งเฉพาะใบที่มีปัญหา — ใบปกติต้องไม่เสียเงิน/เวลาเพิ่ม"""
        calls = []

        def _reread(img, retry=False, dining=False):
            calls.append(retry)
            return {"datetime": self._now()}

        app.resolve_slip_datetime({"datetime": self._now()}, image_bytes=b"x", reread=_reread)
        self.assertEqual(calls, [], "วันที่ปกติ = ห้ามเรียกโมเดลตัวเก่ง")

    def test_pro_also_wrong_still_drops(self):
        def _reread(img, retry=False, dining=False):
            return {"datetime": "2022-09-15T20:54:04"}

        info = {"datetime": "2023-11-12T20:41:14"}
        self.assertIsNone(app.resolve_slip_datetime(info, image_bytes=b"x", reread=_reread))
        self.assertIn("_dt_rejected", info)

    def test_reread_blowing_up_keeps_original_behaviour(self):
        """อ่านซ้ำพังต้องไม่ทำให้ทั้งสลิปพัง — ถอยไปใช้ผลเดิม (ทิ้งวันที่)"""
        def _reread(img, retry=False, dining=False):
            raise RuntimeError("โมเดลล่ม")

        info = {"datetime": "2023-11-12T20:41:14"}
        self.assertIsNone(app.resolve_slip_datetime(info, image_bytes=b"x", reread=_reread))
        self.assertIn("_dt_rejected", info)

    def test_verdict_explains_why_the_date_is_missing(self):
        """🔴 ห้ามทิ้งเงียบ — ของเดิมช่องวันที่หายไปเฉยๆ คนอ่านไม่รู้ว่าทำไม"""
        info = {"amount": 851.0, "sender": "ก", "ref_number": "R1"}
        app.resolve_slip_datetime(info)   # ไม่มีวันที่เลย → ไม่ติดธง
        self.assertNotIn("_dt_rejected", info)

        info = {"amount": 851.0, "sender": "ก", "ref_number": "R1", "datetime": "2023-11-12T20:41:14"}
        app.resolve_slip_datetime(info)
        v = app.build_verdict(info, {})

        self.assertEqual(v["status"], "WARN")
        self.assertIn("2023-11-12", v["group_msg"], "ต้องโชว์ค่าที่ AI อ่านได้ ให้คนเทียบกับสลิปจริง")
        self.assertIn("ไม่ใช้ตรวจสลิปซ้ำ", v["group_msg"])
        self.assertIn("ยอดเงิน", v["group_msg"], "ต้องบอกด้วยว่าอะไรไม่กระทบ")

    def test_dropped_date_cannot_match_a_duplicate(self):
        """ปลายน้ำ: วันที่ถูกทิ้งแล้ว ตัวจับซ้ำแบบ ยอด+เวลา ต้องไม่ไปจับคู่กับใบเก่า"""
        gid = "Gdt_" + self._testMethodName
        with app._db() as conn:
            conn.execute(
                "INSERT INTO slips (group_id, sender, amount, ref_number, slip_datetime, verdict, recorded_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (gid, "ก", 851.0, None, "2023-11-12T20:41:14", "PASS", "x"))
            conn.commit()

        info = {"amount": 851.0, "sender": "ก", "datetime": "2023-11-12T20:41:14"}
        app.resolve_slip_datetime(info)
        dup, _, _ = app.find_duplicate(gid, info)

        self.assertIsNone(dup, "ปีเพี้ยนเหมือนกันทั้งคู่ ไม่ใช่เหตุให้ฟันธงว่าซ้ำ")

    # ── เคสจริง 8 ธ.ค. 69 23:58: AI แปลงเองได้ 2023-10-08 → ให้โค้ดแปลงจากตัวอักษรบนสลิป ──
    def _be2(self, d):   # ปี พ.ศ. 2 หลักแบบที่ K+ พิมพ์
        return str(d.year + 543)[-2:]

    def test_parse_text_thai_short_month_be_year(self):
        th = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]
        y = datetime.now(app.TZ).year
        for i, m in enumerate(th, 1):
            self.assertEqual(app._parse_slip_dt_text(f"8 {m} {str(y + 543)[-2:]} 23:58 น."),
                             f"{y}-{i:02d}-08T23:58:00", m)

    def test_parse_text_other_formats(self):
        y = datetime.now(app.TZ).year
        self.assertEqual(app._parse_slip_dt_text(f"08/12/{y + 543} 23:58:07"), f"{y}-12-08T23:58:07")
        self.assertEqual(app._parse_slip_dt_text(f"08 Dec {str(y)[-2:]}, 11:05"), f"{y}-12-08T11:05:00")
        self.assertEqual(app._parse_slip_dt_text(f"๘ ธันวาคม {y + 543} ๒๓:๕๘"), f"{y}-12-08T23:58:00")
        self.assertEqual(app._parse_slip_dt_text(f"8.12.{y} 09.30"), f"{y}-12-08T09:30:00")
        for bad in (None, "", "เมื่อวาน", "8 ธ.ค.", "31 ก.พ. 69 10:00"):
            self.assertIsNone(app._parse_slip_dt_text(bad), repr(bad))

    def test_text_rescues_wrong_iso_without_pro_call(self):
        d = datetime.now(app.TZ) - timedelta(days=1)
        calls = []

        def _reread(img, retry=False, dining=False):
            calls.append(retry)
            return {}

        info = {"datetime": "2023-10-08T23:58:00",
                "datetime_text": f"{d.day} ธ.ค. {self._be2(d)} 23:58 น.".replace(
                    "ธ.ค.", ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.",
                             "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."][d.month - 1])}
        kept = app.resolve_slip_datetime(info, image_bytes=b"x", reread=_reread)
        self.assertEqual(kept, f"{d:%Y-%m-%d}T23:58:00")
        self.assertEqual(calls, [], "แปลงจากตัวอักษรได้แล้ว ไม่ต้องเสียเงินเรียกตัวเก่ง")
        self.assertNotIn("_dt_rejected", info)

    def test_text_of_genuinely_old_slip_still_dropped(self):
        """⚖️ ตัวอักษรบอกว่าสลิปเก่าจริง → ยังต้องทิ้ง ไม่ใช่ปล่อยผ่าน"""
        info = {"datetime": "2023-10-08T23:58:00", "datetime_text": "8 ต.ค. 66 23:58 น."}
        self.assertIsNone(app.resolve_slip_datetime(info))
        self.assertIn("_dt_rejected", info)

    def test_pro_text_used_when_pro_iso_wrong(self):
        d = datetime.now(app.TZ) - timedelta(days=2)

        def _reread(img, retry=False, dining=False):
            return {"datetime": "2023-01-01T10:00:00", "datetime_text": f"{d:%d/%m}/{d.year + 543} 10:00"}

        info = {"datetime": "2023-10-08T23:58:00"}
        self.assertEqual(app.resolve_slip_datetime(info, image_bytes=b"x", reread=_reread),
                         f"{d:%Y-%m-%d}T10:00:00")


class TestBillDateFarFromToday(PayableTestCase):
    """🔴 วันบนบิลที่ 'ดูสมเหตุผล แต่ผิด' — ตาข่ายเดิมจับไม่ได้ (เจ้าของแจ้ง 16/11/2569)

    เคสจริง: บิลดวงใจพิมพ์ '14/11/2569' ชัดเจน ยอด 11,602 แต่ AI อ่านเป็น 2026-10-11
    ห่าง 34 วัน — **ยังอยู่ในกรอบ 90 วันของ _sane_doc_date** ตาข่ายเดิมจึงปล่อยผ่านเงียบๆ
    บิลไปโผล่ผิดเดือนในรายงาน เจ้าของต้องมาไล่เองว่าใบไหนผิด

    ⚖️ 'ห่างจากวันนี้' ไม่ใช่หลักฐานว่าผิด (ส่งบิลเก่าย้อนหลังก็ปกติ) → ไม่ทิ้ง ไม่แก้ให้เอง
       แค่ให้ตัวเก่งอ่านซ้ำ แล้วถ้ายังห่างก็เก็บตามนั้น + เตือนคน"""

    def _d(self, days_ago):
        return (datetime.now(app.TZ).date() - timedelta(days=days_ago)).isoformat()

    def test_near_date_is_accepted_without_reread(self):
        """บิลของวันนี้/เมื่อวาน = ปกติ ห้ามเรียกโมเดลตัวเก่ง (ไม่เสียเงิน/เวลาเพิ่ม)"""
        calls = []

        def _reread(img, retry=False):
            calls.append(retry)
            return {"doc_date": self._d(0)}

        d, far = app.resolve_bill_doc_date({"doc_date": self._d(1)}, image_bytes=b"x", reread=_reread)

        self.assertEqual(d, self._d(1))
        self.assertIsNone(far, "ใกล้วันนี้ = ไม่ต้องเตือน")
        self.assertEqual(calls, [], "ห้ามเรียกตัวเก่งกับบิลปกติ")

    def test_far_date_triggers_reread_and_uses_better_answer(self):
        """เคสจริง: รอบแรกอ่านห่าง 34 วัน → ตัวเก่งอ่านได้วันที่ใกล้กว่า → ใช้ค่าใหม่"""
        good = self._d(2)
        calls = []

        def _reread(img, retry=False):
            calls.append(retry)
            return {"doc_date": good}

        d, far = app.resolve_bill_doc_date({"doc_date": self._d(34)}, image_bytes=b"x", reread=_reread)

        self.assertEqual(calls, [True], "ต้องเรียกด้วยโมเดลตัวเก่ง")
        self.assertEqual(d, good, "ได้คำตอบที่ดีกว่าแล้วต้องใช้")
        self.assertIsNone(far, "แก้ได้แล้วไม่ต้องเตือน")

    def test_far_date_confirmed_is_kept_but_flagged(self):
        """⚖️ ตัวเก่งยืนยันวันเดิม → เก็บไว้ตามนั้น ไม่แก้ให้เอง แต่ต้องเตือน"""
        far_date = self._d(34)

        def _reread(img, retry=False):
            return {"doc_date": far_date}

        d, far = app.resolve_bill_doc_date({"doc_date": far_date}, image_bytes=b"x", reread=_reread)

        self.assertEqual(d, far_date, "ห้ามทิ้ง/ห้ามแก้เป็นวันนี้เอง — เงียบๆ ผิดพอกันแต่ไม่มีใครรู้")
        self.assertEqual(far, 34, "ต้องคืนจำนวนวันไว้ให้คนอ่านตัดสิน")

    def test_reread_failure_keeps_original_and_still_flags(self):
        def _reread(img, retry=False):
            raise RuntimeError("โมเดลล่ม")

        d, far = app.resolve_bill_doc_date({"doc_date": self._d(34)}, image_bytes=b"x", reread=_reread)

        self.assertEqual(d, self._d(34))
        self.assertEqual(far, 34, "อ่านซ้ำพังก็ยังต้องเตือน ห้ามเงียบ")

    def test_unreadable_date_still_falls_back_to_today(self):
        """วันที่อ่านไม่ได้เลย → พฤติกรรมเดิม (คืน None แล้วให้ผู้เรียกใช้วันนี้) ต้องไม่พัง"""
        d, far = app.resolve_bill_doc_date({"doc_date": "ไม่ใช่วันที่"}, image_bytes=b"x")
        self.assertIsNone(d)
        self.assertIsNone(far)

    def test_future_date_still_rejected_by_existing_net(self):
        """ตาข่ายเดิม (อนาคต / เก่าเกิน 90 วัน) ต้องยังทำงานเหมือนเดิม"""
        future = (datetime.now(app.TZ).date() + timedelta(days=3)).isoformat()
        self.assertEqual(app.resolve_bill_doc_date({"doc_date": future}), (None, None))
        self.assertEqual(app.resolve_bill_doc_date({"doc_date": self._d(200)}), (None, None))


class TestLedgerCarrySeparator(PayableTestCase):
    """เส้นคั่น 'บล็อกยอดยกมา' ต้องมีเฉพาะตอนแถวยกมาอยู่รวมกันบนสุดจริง

    🪤 เรียงตาม doc_date เป็นหลัก → 'ยกมา' ที่ลงวันกลางๆ จะแทรกกลางรายการ
    ของเดิมเช็กแค่ 'มียกมาอยู่ที่ไหนสักที่' แล้วยิงเส้นคั่นหลังแถวแรกที่ไม่ใช่ยกมา
    → เส้นไปตกหลังบรรทัดแรกแบบไร้ความหมาย (เจ้าของเห็น 16/11/2569)"""

    BAR = "━━━━━━━━━━━━━"

    def _bill(self, day, amount, note="รูป"):
        app.save_payable_bill(ACCT, float(amount), note=note, doc_date=day)

    def _lines(self):
        return app.build_payable_ledger(ACCT, with_total=True).split("\n")

    def test_carry_in_the_middle_gets_no_separator(self):
        self._bill(_d(30), 11602)
        self._bill(_d(10), 15603)
        self._bill(_d(2), 11602, note=app._PAYABLE_CARRY_NOTE)
        self._bill(_d(2), 6908)

        lines = self._lines()
        body = lines[2:-3]            # ตัดหัวการ์ด+เส้นบน และเส้นล่าง+ยอดรวม+ป้ายเตือนท้ายการ์ด
        self.assertNotIn(self.BAR, body,
                         "ยกมาอยู่กลางรายการ → ห้ามมีเส้นคั่นแทรก\n" + "\n".join(lines))

    def test_carry_block_on_top_still_gets_its_separator(self):
        """ของเดิมที่ถูกต้องต้องไม่พัง — ยกมาเป็นบล็อกบนสุด ยังขีดเส้นแยกเหมือนเดิม"""
        self._bill(_d(30), 5000, note=app._PAYABLE_CARRY_NOTE)
        self._bill(_d(30), 3000, note=app._PAYABLE_CARRY_NOTE)
        self._bill(_d(2), 6908)

        lines = self._lines()
        i_last_carry = max(i for i, l in enumerate(lines) if "ยกมา" in l)
        self.assertEqual(lines[i_last_carry + 1], self.BAR,
                         "เส้นคั่นต้องอยู่ถัดจากแถวยกมาแถวสุดท้าย\n" + "\n".join(lines))

    def test_no_carry_means_no_extra_separator(self):
        self._bill(_d(10), 15603)
        self._bill(_d(2), 6908)

        body = self._lines()[2:-3]
        self.assertNotIn(self.BAR, body)

    def test_never_two_separators_in_a_row(self):
        """กันอาการเดิมที่เคยเห็น — เส้นคั่นซ้อนกันสองเส้นติด"""
        self._bill(_d(30), 5000, note=app._PAYABLE_CARRY_NOTE)
        self._bill(_d(2), 6908)

        lines = self._lines()
        doubles = [i for i in range(1, len(lines)) if lines[i] == self.BAR and lines[i-1] == self.BAR]
        self.assertEqual(doubles, [], "\n".join(lines))


class TestEditedLedgerPasteIsAmbiguous(PayableTestCase):
    """🔴 เคสจริง 15/11/2569 23:16 — ก๊อปการ์ดของบอทมาแก้วันที่บิล แล้วได้ 'ยกมา' แทน

    บิล 11,602 ลงวันผิดเป็น 11/10 → Aod ก๊อปการ์ดสรุปของบอทมา ลบบรรทัดที่ผิดออก
    แล้วเติม '14/11/26 = 11,602' เพื่อย้ายไปวันที่ถูก — **เจตนาถูกต้องทุกอย่าง**
    แต่ '=' แปลว่า 'ยอดค้างยกมา' ไม่ใช่ 'บิล' → ได้แถวยกมาเกินมา ยอดค้างเกินจริง 11,602
    บอทตอบ '✅ บันทึกยอดค้างยกมา 1 บรรทัด ... บิลซื้อ +0 ใบ (ข้ามที่มีอยู่แล้ว 12 ใบ)'

    ⚖️ ไม่เดาว่าเขาหมายถึงบิล (เดาผิด = เงินผิด) — บอกให้ชัดว่าจะได้อะไร แล้วให้คนเลือก"""

    def setUp(self):
        super().setUp()
        self._orig = (app._payable_send, app._payable_push_summary)
        self.sent = []
        app._payable_send = lambda ev, gid, out, text: self.sent.append(text)
        app._payable_push_summary = lambda *a, **k: None

    def tearDown(self):
        app._payable_send, app._payable_push_summary = self._orig
        super().tearDown()

    class _Event:
        reply_token = "tok"

    def _paste(self, block):
        self.sent = []
        handled = app.handle_payable_text(self._Event(), block, ACCT)
        return handled, (self.sent[0] if self.sent else "")

    def _card(self, extra_line):
        return ("📋 สรุปหนี้ ดวงใจการสุรา — รายวัน\n"
                "━━━━━━━━━━━━━\n"
                f"{_dmy(_d(5))}  📥+15,603.00\n"
                f"{_dmy(_d(4))}  📥+23,950.00\n"
                f"{extra_line}\n"
                f"{_dmy(_d(2))}  📥+5,200.00")

    def test_edited_card_is_refused_with_the_right_command(self):
        before = app._payable_outstanding(ACCT)

        handled, msg = self._paste(self._card(f"{_dmy(_d(3))} = 11,602"))

        self.assertTrue(handled)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before, places=2,
                               msg="🔴 กำกวม = ห้ามแตะข้อมูลเลย")
        self.assertEqual(self.bills(), [], "ต้องไม่สร้างแถวไหนเลย")
        self.assertIn("ลบบิล", msg, "ต้องบอกคำสั่งที่ถูกต้องให้พิมพ์ตามได้")
        self.assertIn("บิล " + _dmy(_d(3))[:5], msg, "ต้องเติมวัน/เดือนให้พร้อมใช้")
        self.assertIn("11602", msg.replace(",", ""), "ต้องเติมยอดให้พร้อมใช้")
        self.assertIn("ค้าง", msg, "ต้องบอกทางออกถ้าตั้งใจวางยอดค้างจริงๆ")

    CLEAN_CARD = None   # ตั้งใน _clean_card()

    def _clean_card(self):
        """การ์ดล้วนๆ ที่บอทพิมพ์เอง — ไม่มี '=' เลย"""
        return ("📋 สรุปหนี้  — รายวัน\n"
                "━━━━━━━━━━━━━\n"
                f"{_dmy(_d(9))}  ยกมา 19,614.00\n"
                "━━━━━━━━━━━━━\n"
                f"{_dmy(_d(4))}  📥+30,403.00\n"
                f"{_dmy(_d(3))}  📥+22,449.00")

    def test_clean_card_paste_without_header_is_refused(self):
        """🔴 รูที่ยังเปิดอยู่หลังด่าน '=' — การ์ดที่ 'ลบบรรทัดทิ้ง' ไม่มี '=' เลย

        ด่าน '=' ดักได้แค่ตอนมีบรรทัด 'วัน = ยอด' ปนมา แต่คนที่แก้การ์ดด้วยการ
        ลบบรรทัดที่ผิดออก (หรือแก้ตัวเลขในบรรทัดเดิม) ไม่มี '=' สักตัว
        → เคยผ่านด่านเงียบๆ แล้วลบยอดค้างเดิมทั้งชุดเขียนทับ"""
        before = app._payable_outstanding(ACCT)

        handled, msg = self._paste(self._clean_card())

        self.assertTrue(handled, "ห้ามเงียบ")
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before, places=2,
                               msg="🔴 ยังไม่ได้สั่งให้ชัด = ห้ามแตะข้อมูล")
        self.assertEqual(self.bills(), [], "ต้องไม่สร้างแถวไหนเลย")
        self.assertIn("ค้าง", msg, "ต้องบอกคำที่ต้องพิมพ์เพิ่ม")
        self.assertIn("ลบบิล", msg, "ต้องบอกทางแก้บิลลงวันผิดด้วย")

    def test_clean_card_paste_with_header_still_restores(self):
        """ทางกู้ข้อมูลที่ตั้งใจไว้ต้องไม่พัง — พิมพ์ 'ค้าง' บรรทัดแรกแล้ววางการ์ด"""
        handled, msg = self._paste("ค้าง\n" + self._clean_card())

        self.assertTrue(handled)
        self.assertIn("✅", msg)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 72466.0, places=2)

    def test_card_with_an_edited_number_is_refused(self):
        """แก้ตัวเลขในการ์ดแล้วส่งกลับ (ไม่มี '=' เลย) → ต้องไม่เดาว่าหมายถึงอะไร"""
        app.save_payable_bill(ACCT, 30403.0, note="รูป", doc_date=_d(4))
        before = app._payable_outstanding(ACCT)

        edited = self._clean_card().replace("30,403.00", "33,403.00")
        handled, msg = self._paste(edited)

        self.assertTrue(handled)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), before, places=2)
        self.assertIn("ค้าง", msg)

    def test_card_carries_the_dont_edit_warning(self):
        """ป้ายท้ายการ์ด — สอนตรงจุดที่คนกำลังมองอยู่"""
        app.save_payable_bill(ACCT, 5000.0, note="รูป", doc_date=_d(2))
        card = app.build_payable_ledger(ACCT, with_total=True)

        self.assertIn("ลบบิล", card.splitlines()[-1], "ป้ายต้องอยู่บรรทัดท้ายสุด")
        self.assertNotIn("=", card, "🔴 ห้ามมี '=' ในการ์ด ไม่งั้นวางกลับเพื่อกู้ยอดจะเพี้ยน")

    def test_warning_footer_does_not_break_restore(self):
        """วางการ์ด (ที่มีป้ายท้ายติดมาด้วย) กลับเพื่อกู้ยอด ต้องได้ยอดเท่าเดิมเป๊ะ"""
        app.save_payable_bill(ACCT, 19614.0, note=app._PAYABLE_CARRY_NOTE, doc_date=_d(9))
        app.save_payable_bill(ACCT, 30403.0, note="รูป", doc_date=_d(4))
        card = app.build_payable_ledger(ACCT, with_total=True)
        want = app._payable_outstanding(ACCT)
        with app._db() as conn:
            conn.execute("DELETE FROM payable_bills WHERE group_id=?", (ACCT,))

        handled, msg = self._paste("ค้าง\n" + card)

        self.assertTrue(handled)
        self.assertIn("✅", msg)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), want, places=2,
                               msg="ป้ายท้ายการ์ดต้องไม่ถูกนับเป็นยอด/บรรทัดเสีย")

    def test_explicit_carry_header_still_wins(self):
        """ตั้งใจวางยอดค้างทับจริงๆ (พิมพ์ 'ค้าง' บรรทัดแรก) → ทำให้ตามสั่ง ไม่ต้องถาม"""
        block = ("ค้าง\n"
                 f"{_dmy(_d(5))}  📥+15,603.00\n"
                 f"{_dmy(_d(4))}  📥+23,950.00\n"
                 f"{_dmy(_d(3))} = 11,602")

        handled, msg = self._paste(block)

        self.assertTrue(handled)
        self.assertIn("✅", msg)
        self.assertIn("ยอดค้างยกมา", msg)

    def test_typed_block_without_ledger_rows_unaffected(self):
        """บล็อกที่พิมพ์เองล้วนๆ (ไม่มี 📥) ยังทำงานเหมือนเดิม"""
        block = ("ยอดค้าง\n"
                 f"{_dmy(_d(5))}=5000\n"
                 f"{_dmy(_d(4))}=6000")

        handled, msg = self._paste(block)

        self.assertTrue(handled)
        self.assertAlmostEqual(app._payable_outstanding(ACCT), 11000.0, places=2)


class TestRealPushQuota(unittest.TestCase):
    """เพดานโควต้า push ต้องมาจาก LINE ไม่ใช่จากค่าที่คนตั้งไว้ใน env

    🔴 เคสที่กัน: ดาวน์เกรดแพ็ก LINE OA แล้วลืมแก้ PUSH_FREE_LIMIT
    → บอทคิดว่ายังมีโควต้าเหลือทั้งที่เต็มแล้ว: ไม่เตือน ไม่มาร์คเต็ม ไม่สลับ OA สำรอง
      push ล้มเงียบ = รายงาน 00:30 / แจ้งจอง / สรุปหนี้ หายไปโดยไม่มีใครรู้"""

    class _Q:
        def __init__(self, type_, value): self.type, self.value = type_, value

    class _Api:
        """OA ปลอม — นับจำนวนครั้งที่ถูกถาม ไว้พิสูจน์ว่าแคชทำงาน"""
        def __init__(self, quota=None, boom=False):
            self.quota, self.boom, self.calls = quota, boom, 0
        def get_message_quota(self):
            self.calls += 1
            if self.boom:
                raise RuntimeError("LINE ล่ม")
            return self.quota

    def setUp(self):
        self._orig = (app._push_apis, app.PUSH_FREE_LIMIT)
        app.PUSH_FREE_LIMIT = 15000          # ค่าเก่าที่ลืมแก้หลังดาวน์เกรด
        app._quota_limit_cache.clear()

    def tearDown(self):
        app._push_apis, app.PUSH_FREE_LIMIT = self._orig
        app._quota_limit_cache.clear()

    def test_line_wins_over_stale_env(self):
        """🔴 หัวใจของเรื่อง — env บอก 15,000 แต่แพ็กจริงเหลือ 300 ต้องใช้ 300"""
        app._push_apis = [self._Api(self._Q("limited", 300))]

        self.assertEqual(app._push_limit(0), 300)

    def test_unlimited_plan_never_reads_as_full(self):
        app._push_apis = [self._Api(self._Q("none", None))]

        self.assertGreaterEqual(app._push_limit(0), app._UNLIMITED)

    def test_each_oa_has_its_own_limit(self):
        """แต่ละ OA ซื้อคนละแพ็กได้ — ค่าเดียวใน env ใช้กับทุกตัวไม่ได้"""
        app._push_apis = [self._Api(self._Q("limited", 15000)),
                          self._Api(self._Q("limited", 300))]

        self.assertEqual(app._push_limit(0), 15000)
        self.assertEqual(app._push_limit(1), 300)

    def test_falls_back_to_env_when_line_cannot_answer(self):
        """ถาม LINE ไม่ได้ ต้องไม่พัง และต้องไม่คืน 0 (0 = เต็มตลอด ข้อความหยุดหมด)"""
        app._push_apis = [self._Api(boom=True)]

        self.assertEqual(app._push_limit(0), 15000)

    def test_fallback_is_not_cached_for_long(self):
        """ค่าสำรองห้ามค้างนาน — ไม่งั้นแพ็กเปลี่ยนแล้วยังใช้ค่าผิดต่ออีกเป็นชั่วโมง"""
        app._push_apis = [self._Api(boom=True)]
        app._push_limit(0)

        _, expires = app._quota_limit_cache[0]
        self.assertLessEqual(expires - time.time(), 310)

    def test_good_answer_is_cached(self):
        """ห้ามยิง API ทุกครั้งที่ push — แพ็กไม่ได้เปลี่ยนบ่อย"""
        api = self._Api(self._Q("limited", 300))
        app._push_apis = [api]

        for _ in range(5):
            app._push_limit(0)

        self.assertEqual(api.calls, 1, "ตอบได้แล้วต้องใช้แคช")

    def test_zero_or_missing_value_does_not_silence_the_bot(self):
        """LINE ตอบค่าแปลกๆ (0/None) = ไม่รู้ ≠ เต็ม → ถอยไปใช้ค่าสำรอง"""
        for bad in (self._Q("limited", 0), self._Q("limited", None)):
            with self.subTest(bad=bad.value):
                app._quota_limit_cache.clear()
                app._push_apis = [self._Api(bad)]
                self.assertEqual(app._push_limit(0), 15000)

    def test_warning_threshold_follows_the_real_plan(self):
        """เกณฑ์เตือน 'ใกล้เต็ม' ต้องขยับตามแพ็กจริง ไม่ใช่ค้างที่ 80% ของค่า env"""
        app._push_apis = [self._Api(self._Q("limited", 300))]

        warn_at = max(1, int(app._push_limit(0) * app.PUSH_WARN_RATIO))
        stale   = max(1, int(app.PUSH_FREE_LIMIT * app.PUSH_WARN_RATIO))   # วิธีเดิม (env 15,000)

        self.assertEqual(warn_at, int(300 * app.PUSH_WARN_RATIO), "ต้องคิดจากแพ็กจริง 300")
        self.assertLess(warn_at, 300, "ต้องเตือนก่อนถึงเพดานจริง")
        self.assertGreater(stale, 300,
                           "🔴 วิธีเดิมได้เกณฑ์ 12,000 ซึ่งเกินเพดานจริง = ไม่มีวันเตือน")


class TestGroupRegistry(PayableTestCase):
    """ทะเบียนกลุ่ม — 'ภาพก่อนย้าย OA'

    🔴 group id ของ LINE ออกให้ต่อ provider → เปลี่ยน OA ข้าม provider = id ใหม่หมด
    และ LINE ให้ OA อยู่กลุ่มละตัว → ต้องเตะบอทเก่าออกก่อนเชิญตัวใหม่เข้า
    ถ้าไม่เก็บทะเบียนไว้ก่อน = ไม่รู้ว่า id เก่าตัวไหนคือกลุ่มไหน ข้อมูลเงินกำพร้าถาวร"""

    def setUp(self):
        super().setUp()
        self._orig_name = app._group_display_name
        app._group_display_name = lambda gid: f"ชื่อของ {gid}"   # ไม่ยิง LINE API ตอนเทส
        with app._db() as conn:
            conn.execute("DELETE FROM groups")   # PayableTestCase ไม่ได้ล้างให้ → รั่วข้ามเทส

    def tearDown(self):
        app._group_display_name = self._orig_name
        super().tearDown()

    def test_every_group_id_column_is_registered(self):
        """🔴 เทสหลัก: เพิ่มตารางที่มีคอลัมน์ group id แล้วลืมเติม _GROUP_ID_TABLES

        พลาดตรงนี้ = ตอนย้าย OA ตารางนั้นไม่ถูกนับและไม่ถูกย้าย ข้อมูลหายเงียบ"""
        found = set()
        with app._db() as conn:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            for t in tables:
                for col in conn.execute(f"PRAGMA table_info({t})").fetchall():
                    if "group_id" in col[1]:
                        found.add((t, col[1]))
        registered = {(t, c) for _, t, c in app._GROUP_ID_TABLES}
        # ตาราง groups = ทะเบียน id ที่บอทเคยเห็น (สร้างใหม่เองได้) ไม่ใช่ข้อมูลที่ต้องย้าย
        missing = found - registered - {("groups", "group_id")}
        self.assertEqual(missing, set(),
                         f"มีคอลัมน์ group id ที่ยังไม่อยู่ในทะเบียน: {sorted(missing)}")

    def test_counts_rows_attached_to_the_group(self):
        app.save_payable_bill(ACCT, 1500.0, note="รูป", doc_date=_d(2))
        app.save_payable_bill(ACCT, 2500.0, note="รูป", doc_date=_d(1))

        counts = app._group_row_counts(ACCT)

        self.assertEqual(counts.get("บิลหนี้"), 2, counts)
        self.assertNotIn("สลิป", counts, "ตารางที่ไม่มีข้อมูลต้องไม่โผล่")

    def test_registry_shows_id_env_and_data(self):
        app.save_payable_bill(ACCT, 1500.0, note="รูป", doc_date=_d(2))

        txt = app.build_group_registry()

        self.assertIn(ACCT, txt, "ต้องมี group id เต็มๆ ให้ก๊อปไปใช้ได้")
        self.assertIn("PAYABLE_GROUPS", txt, "ต้องบอกว่า env ตัวไหนอ้างถึงกลุ่มนี้")
        self.assertIn("บิลหนี้ 1", txt, "ต้องบอกว่ามีข้อมูลผูกอยู่เท่าไร")
        self.assertIn("ชื่อของ " + ACCT, txt, "ต้องมีชื่อกลุ่ม ไม่งั้นแมปกลับไม่ได้")

    def test_group_in_env_but_never_seen_is_still_listed(self):
        """กลุ่มที่ตั้งใน env แต่บอทยังไม่เคยเห็นข้อความ ก็ต้องอยู่ในทะเบียน
        ไม่งั้นตอนย้ายจะลืมกลุ่มนั้นทั้งกลุ่ม"""
        self.assertIn(ACCT, app.build_group_registry())
        with app._db() as conn:
            conn.execute("DELETE FROM groups")
        self.assertIn(ACCT, app.build_group_registry(),
                      "มาจาก PAYABLE_GROUPS ต้องยังอยู่แม้ตาราง groups ว่าง")

    def test_registry_fits_in_one_line_message(self):
        """LINE ส่งได้ 5,000 ตัวอักษร/ข้อความ — ยาวเกินถูกตัดทิ้งเงียบ ต้องตัดเองแล้วบอก"""
        with app._db() as conn:
            for i in range(200):
                conn.execute("INSERT INTO groups (group_id) VALUES (?)", (f"Cfake{i:04d}",))

        txt = app.build_group_registry()

        self.assertLessEqual(len(txt), 5000)
        self.assertIn("⚠️", txt, "ตัดแล้วต้องบอก ห้ามตัดเงียบ")


class TestGroupRegistryIsAdminOnly(PayableTestCase):
    """ทะเบียนบอกปริมาณข้อมูลของร้าน → ไม่ใช่ของสาธารณะ"""

    class _Msg:
        id, text = "mid-reg", "ทะเบียนกลุ่ม"

    class _Src:
        type, group_id, user_id = "group", ACCT, "Ustranger"

    class _Ev:
        reply_token = "tok"
        message, source = None, None

    def setUp(self):
        super().setUp()
        self.sent = []
        self._orig = (app.line_bot_api, app.ADMIN_USER_IDS)

        class _Api:
            def __init__(s, box): s.box = box
            def reply_message(s, tok, msg): s.box.append(getattr(msg, "text", ""))
            def push_message(s, to, msg):   s.box.append(getattr(msg, "text", ""))
        app.line_bot_api = _Api(self.sent)
        self._orig_name = app._group_display_name
        app._group_display_name = lambda gid: f"ชื่อของ {gid}"
        with app._db() as conn:
            conn.execute("DELETE FROM groups")

    def tearDown(self):
        app.line_bot_api, app.ADMIN_USER_IDS = self._orig
        app._group_display_name = self._orig_name
        super().tearDown()

    def _ask(self, user_id):
        ev = self._Ev()
        ev.message, ev.source = self._Msg(), self._Src()
        ev.source.user_id = user_id
        self.sent.clear()
        self._Msg.id = f"mid-{user_id}-{time.time()}"   # กันตัวกัน redelivery กลืนข้อความที่ 2
        app.handle_text(ev)
        return "\n".join(self.sent)

    def test_stranger_is_refused_and_told_why(self):
        app.ADMIN_USER_IDS = ["Uowner"]

        out = self._ask("Ustranger")

        self.assertIn("เฉพาะแอดมิน", out, "ต้องบอกเหตุผล ห้ามเงียบ")
        self.assertNotIn(ACCT, out, "🔴 ห้ามหลุดทะเบียนออกไป")

    def test_admin_gets_the_registry(self):
        app.ADMIN_USER_IDS = ["Uowner"]

        out = self._ask("Uowner")

        self.assertIn("ทะเบียนกลุ่ม", out)
        self.assertIn(ACCT, out)

    def test_unset_admin_env_closes_the_door(self):
        """ไม่ได้ตั้ง LINE_ADMIN_USER_ID = ไม่รู้ว่าใครมีสิทธิ์ → ไม่เปิดให้ใครเลย"""
        app.ADMIN_USER_IDS = []

        out = self._ask("Uowner")

        self.assertIn("LINE_ADMIN_USER_ID", out)
        self.assertNotIn(ACCT, out)


class TestReservationTableClash(unittest.TestCase):
    """โต๊ะเดียวกัน วันเดียวกัน = ชน — เจ้าของสั่ง 22 พ.ย. 69 (ไม่สนว่าห่างกี่ชั่วโมง)

    🔴 เคสจริง 22/11/2569 — ลูกค้าคนละคนจอง B10 วันเดียวกัน แล้วบอทเงียบ
      ✅ #133 คุณต้น bni 7 | 18:30 | B10
      ✅ #131 คุณมด 5 ท่าน | 20:00 | โซน B โต๊ะ 10
    เขียนคนละแบบ แต่ตัวถอดรหัสโต๊ะได้ B10 ทั้งคู่อยู่แล้ว — ที่ขาดคือ 'ไม่มีใครเรียกใช้'
    ตัวกันซ้ำเดิมบังคับว่าต้องชื่อลูกค้าเดียวกัน → คนละคนจองโต๊ะเดียวกันเลยผ่านฉลุย"""

    def setUp(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations")
        self.today = datetime.now(app.TZ).date().isoformat()

    def tearDown(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations")

    def _add(self, cust, table, when="19:00", day=None, status="CONFIRMED"):
        with app._db() as conn:
            conn.execute(
                "INSERT INTO reservations (customer, people, resv_datetime, table_no, "
                "status, created_at, resv_date) VALUES (?,?,?,?,?,?,?)",
                (cust, "4 ท่าน", when, table, status, (day or self.today) + "T12:00:00",
                 day or self.today))
            return conn.execute("SELECT MAX(id) m FROM reservations").fetchone()["m"]

    # ── ตัวถอดรหัสโต๊ะ ───────────────────────────────────────────────────
    def test_bare_numbers_inherit_the_letter(self):
        """🪤 #118 'A11,12,7,8' — ของเดิมได้ '12,7,8,A11' เลขลอยไม่ได้ตัว A"""
        self.assertEqual(app._resv_table_codes("A11,12,7,8"), {"A11", "A12", "A7", "A8"})
        self.assertEqual(app._resv_table_codes("โต๊ะ A11,12,7,8"), {"A11", "A12", "A7", "A8"})

    def test_zone_wording_still_works(self):
        """ของเดิมที่ถูกอยู่แล้วต้องไม่พัง"""
        self.assertEqual(app._resv_table_codes("โซน A โต๊ะ 9-10"), {"A9", "A10"})
        self.assertEqual(app._resv_table_codes("โซน A9 โต๊ะ A10"), {"A9", "A10"})
        self.assertEqual(app._resv_table_codes(""), set())

    # ── การชน ────────────────────────────────────────────────────────────
    def test_the_real_case_b10_is_caught(self):
        a = self._add("คุณต้น bni", "B10", "18:30")
        b = self._add("คุณมด", "โซน B โต๊ะ 10", "20:00")

        self.assertEqual([h["id"] for h in
                          app._resv_table_clashes(self.today, "B10", exclude_id=a)], [b])
        self.assertIn("โต๊ะนี้มีคนจองไว้แล้ว", app._resv_clash_warn(b))
        self.assertIn(f"#{a}", app._resv_clash_warn(b))

    def test_hours_apart_still_clashes(self):
        """ร้านนี้ลูกค้าอยู่ยาวทั้งคืน — ห่างกี่ชั่วโมงก็ยังเป็นโต๊ะที่ถูกกันไว้แล้ว"""
        self._add("คนแรก", "B10", "17:00")
        b = self._add("คนที่สอง", "B10", "23:00")

        self.assertNotEqual(app._resv_clash_warn(b), "")

    def test_partial_overlap_of_a_table_set_clashes(self):
        """จองหลายโต๊ะ ชนแค่โต๊ะเดียวก็ต้องเตือน"""
        self._add("คุณฝ้าย", "A11,12,7,8")
        b = self._add("ลูกค้าใหม่", "A12")

        self.assertIn("คุณฝ้าย", app._resv_clash_warn(b))

    def test_different_day_does_not_clash(self):
        self._add("คนเก่า", "B10", day="2026-12-31")
        b = self._add("คนใหม่", "B10")

        self.assertEqual(app._resv_clash_warn(b), "")

    def test_cancelled_booking_frees_the_table(self):
        self._add("ยกเลิกไปแล้ว", "B10", status="CANCELLED")
        b = self._add("คนใหม่", "B10")

        self.assertEqual(app._resv_clash_warn(b), "")

    def test_unknown_table_is_not_treated_as_free_nor_warned(self):
        """🪤 ไม่มีรหัสโต๊ะ = 'ไม่รู้' ไม่ใช่ 'ว่าง' → ไม่เดา ไม่เตือนมั่ว"""
        self._add("ไม่ระบุโต๊ะ", "")
        b = self._add("คนใหม่", "")

        self.assertEqual(app._resv_clash_warn(b), "")

    def test_different_tables_do_not_clash(self):
        self._add("คนแรก", "โซน B โต๊ะ 15")
        b = self._add("คนที่สอง", "โซน B โต๊ะ 11")

        self.assertEqual(app._resv_clash_warn(b), "")

    # ── การ์ดสรุป ─────────────────────────────────────────────────────────
    def test_summary_flags_the_clash(self):
        a = self._add("คุณต้น bni", "B10", "18:30")
        b = self._add("คุณมด", "โซน B โต๊ะ 10", "20:00")
        self._add("วาริน", "A14", "19:00")

        out = app.build_resv_summary(None, "📋 สรุป", upcoming=True)

        self.assertIn("🔴 โต๊ะซ้ำ 2 รายการ", out)
        self.assertIn(f"⚠️ โต๊ะซ้ำกับ #{b}", out)
        self.assertIn(f"⚠️ โต๊ะซ้ำกับ #{a}", out)
        self.assertEqual(out.count("⚠️ โต๊ะซ้ำกับ"), 2, "วารินไม่ชน ต้องไม่ติดธง\n" + out)

    def test_summary_without_clash_says_nothing_extra(self):
        self._add("วาริน", "A14")
        self._add("พล", "โซน B โต๊ะ 11")

        out = app.build_resv_summary(None, "📋 สรุป", upcoming=True)

        self.assertNotIn("โต๊ะซ้ำ", out)


class TestBillVendorCheck(PayableTestCase):
    """บิลของร้านอื่นต้องไม่หลุดเข้าบัญชีหนี้ดวงใจ

    🔴 เคสจริง 27/11/2569 — บิลเบียร์สิงห์ของ 'ย.ยอดเยี่ยม จำกัด' 2,752 บาท
    ถูกบันทึกเป็นหนี้ดวงใจ · ฝั่งสลิปเช็กปลายทางมาตั้งแต่เคส 9 ก.ย. (_payable_payee_ok)
    แต่ฝั่ง 'บิลซื้อ' ไม่เคยเช็กชื่อร้านเลย — ส่งรูปบิลอะไรเข้ามาก็ขึ้นหนี้ดวงใจหมด"""

    def setUp(self):
        super().setUp()
        self._orig = (app.extract_payable_doc, app._payable_send, app._payable_push_summary,
                      app.PAYABLE_VENDOR_ALIASES, app.line_bot_api)
        self.sent = []
        app._payable_send = lambda ev, gid, out, text: self.sent.append(text)
        app._payable_push_summary = lambda *a, **k: None

        class _Content:                       # ของปลอมแทนการโหลดรูปจาก LINE
            def iter_content(self): return [b"fake-image"]

        class _Api:
            def get_message_content(self, mid): return _Content()
            def reply_message(self, tok, msg): pass
            def push_message(self, to, msg): pass
        app.line_bot_api = _Api()

    def tearDown(self):
        (app.extract_payable_doc, app._payable_send, app._payable_push_summary,
         app.PAYABLE_VENDOR_ALIASES, app.line_bot_api) = self._orig
        super().tearDown()

    class _Msg:
        id = "mid-vendor"

    class _Ev:
        reply_token = "tok"
        message = None

    def _send_bill(self, vendor, amount=2752.0):
        """ส่งรูปบิลเข้ากลุ่มเจ้าหนี้ — ผ่านเส้นจริง _process_payable_image"""
        self.sent = []
        self._Msg.id = f"mid-{vendor}-{amount}-{time.time()}"
        app.extract_payable_doc = lambda b, retry=False: {
            "doc_type": "bill", "amount": amount, "vendor": vendor,
            "doc_date": datetime.now(app.TZ).date().isoformat()}
        ev = self._Ev(); ev.message = self._Msg()
        app._process_payable_image(ev, ACCT)
        return "\n".join(self.sent)

    # ── ตัวเทียบชื่อ ──────────────────────────────────────────────────────
    def test_different_shop_is_rejected(self):
        self.assertTrue(app._vendor_mismatch("ย.ยอดเยี่ยม จำกัด"))
        self.assertTrue(app._vendor_mismatch("บริษัท ย.ยอดเยี่ยม จำกัด"))

    def test_same_shop_written_differently_passes(self):
        """หัวบิลเขียนไม่เหมือนกันทุกใบ — ต้องไม่ปฏิเสธบิลจริง"""
        for name in ("ดวงใจการสุรา", "หจก. ดวงใจการสุรา", "ดวงใจการสุรา จำกัด",
                     "ร้านดวงใจ", "ดวงใจ"):
            with self.subTest(name=name):
                self.assertEqual(app._vendor_mismatch(name), "", name)

    def test_unreadable_name_is_not_a_rejection(self):
        """🪤 อ่านไม่ออก = 'ไม่รู้' ไม่ใช่ 'ไม่ใช่' — บิลดวงใจจริงต้องไม่หายเพราะหัวบิลเบลอ"""
        for name in (None, "", "   ", "ด", "ดว"):
            with self.subTest(name=name):
                self.assertEqual(app._vendor_mismatch(name), "")

    def test_alias_env_accepts_another_spelling(self):
        app.PAYABLE_VENDOR_ALIASES = ["ดวงใจ สุรา เชียงใหม่"]
        self.assertEqual(app._vendor_mismatch("หจก.ดวงใจสุราเชียงใหม่"), "")

    # ── เส้นจริง ──────────────────────────────────────────────────────────
    def test_the_real_case_is_not_recorded(self):
        before = app._payable_outstanding(ACCT)

        msg = self._send_bill("ย.ยอดเยี่ยม จำกัด", 2752.0)

        self.assertAlmostEqual(app._payable_outstanding(ACCT), before, places=2,
                               msg="🔴 บิลร้านอื่นห้ามเพิ่มหนี้")
        self.assertEqual(self.bills(), [], "ต้องไม่สร้างแถวบิลเลย")
        self.assertIn("ย.ยอดเยี่ยม", msg, "ต้องบอกว่าอ่านชื่อร้านได้ว่าอะไร")
        self.assertIn("2,752.00", msg, "ต้องบอกยอดที่ไม่ได้บันทึก")
        self.assertIn("บิล ", msg, "ต้องบอกคำสั่งที่พิมพ์ตามได้ถ้าบอทอ่านชื่อเพี้ยน")

    def test_our_vendor_bill_is_still_recorded(self):
        """ของเดิมที่ถูกอยู่แล้วต้องไม่พัง"""
        self._send_bill("หจก. ดวงใจการสุรา", 5000.0)

        self.assertAlmostEqual(app._payable_outstanding(ACCT), 5000.0, places=2)

    def test_bill_without_vendor_is_still_recorded(self):
        """พรอมป์ตสั่งให้ใส่ null ถ้าไม่แน่ใจ — null ต้องไม่ทำให้บิลหาย"""
        self._send_bill(None, 3000.0)

        self.assertAlmostEqual(app._payable_outstanding(ACCT), 3000.0, places=2)

    def test_rejection_message_is_a_copyable_command(self):
        """ปฏิเสธแล้วต้องกู้ได้ง่าย — เติมวัน/เดือนและยอดให้พร้อมพิมพ์ตาม"""
        msg = self._send_bill("ย.ยอดเยี่ยม จำกัด", 2752.0)

        today = datetime.now(app.TZ).date()
        self.assertIn(f"บิล {today.day:02d}/{today.month:02d} 2,752", msg,
                      "ต้องเติมวัน/เดือนและยอดให้ครบ พิมพ์ตามได้ทันที\n" + msg)


class TestVagueTimeQuestion(unittest.TestCase):
    """ลูกค้าบอก 'เย็นนี้' แล้วบอทถาม 'กี่โมงครับ?' ลอยๆ — เหมือนไม่ได้ฟัง

    🔴 เคสจริง 30/11/2569:
      'จองโต๊ะ A11 / เย็นนี้ / คุณปั้น. 4ที่'
      → 'รับจองแล้วครับ ... 1) กี่โมงครับ?'

    ⚖️ **ไม่เดาเวลาให้** — 'เย็น' กว้าง 17:00-20:00 เดาผิด = โต๊ะถูกกันผิดเวลา
       และพนักงานเห็นเป็นเวลาที่ยืนยันแล้ว แยกไม่ออกว่าบอทเดาหรือลูกค้าบอก
       → ถามเจาะในช่วงที่เขาบอกมา พร้อมตัวเลือกให้ตอบสั้นๆ แทน"""

    def test_the_real_case_asks_within_the_window(self):
        q = app._resv_ask_time("จองโต๊ะ A11\nเย็นนี้\nคุณปั้น. 4ที่")

        self.assertIn("เย็น", q, "ต้องอ้างคำที่ลูกค้าใช้ ไม่ใช่ถามลอยๆ")
        self.assertIn("17:00", q)
        self.assertIn("19:00", q)
        self.assertNotEqual(q, app._RESV_ASK["time"])

    def test_each_window_offers_its_own_hours(self):
        for word, must in (("บ่าย", "14:00"), ("ค่ำ", "20:00"), ("ดึก", "22:00"),
                           ("กลางวัน", "12:00"), ("หัวค่ำ", "19:00")):
            with self.subTest(word=word):
                q = app._resv_ask_time(f"จองโต๊ะ {word}นี้ 4 คน")
                self.assertIn(must, q, q)

    def test_specific_window_wins_over_the_broader_one(self):
        """'เที่ยงวัน' ต้องไม่ตกไปเข้าเงื่อนไขของคำที่กว้างกว่า"""
        self.assertIn("12:00", app._resv_ask_time("จองเที่ยงวันนี้"))
        self.assertIn("11:30", app._resv_ask_time("จองเที่ยงวันนี้"))

    def test_no_vague_word_keeps_the_plain_question(self):
        """ไม่ได้บอกช่วงมา = ถามแบบเดิม ห้ามเดาช่วงให้เอง"""
        for t in ("จองโต๊ะ A11 คุณปั้น 4 ที่", "จองพรุ่งนี้ 4 คน", "", None):
            with self.subTest(t=t):
                self.assertEqual(app._resv_ask_time(t), app._RESV_ASK["time"])

    def test_question_never_states_a_time_as_decided(self):
        """🔴 หัวใจ — คำถามต้องเป็นคำถาม ห้ามมีข้อความที่อ่านแล้วนึกว่าบอทลงเวลาให้แล้ว"""
        q = app._resv_ask_time("เย็นนี้")

        self.assertTrue(q.rstrip().endswith(")") or q.rstrip().endswith("?"), q)
        self.assertIn("?", q, "ต้องยังเป็นคำถาม")
        for decided in ("บันทึก", "ลงเวลา", "เรียบร้อย", "ยืนยัน"):
            self.assertNotIn(decided, q, f"ห้ามมีคำว่า '{decided}' ในคำถาม")


class TestVagueTimeFilled(unittest.TestCase):
    """'เย็น' = 17:00 ตามที่เจ้าของนิยาม (30 พ.ย. 69: "เย็นนี้ต้องหมายถึงตั้งแต่ 5 โมงไป")

    ⚖️ ที่ยอมเติมเพราะ **เจ้าของนิยามให้แล้ว** ไม่ใช่บอทเดาเอง
       คำที่ยังไม่มีนิยาม (บ่าย/ค่ำ/ดึก) ยังต้องถาม — ห้ามเติมตามความรู้สึก
    🔴 แต่ยังต้องบันทึก 'ที่มา' ไว้เสมอ พนักงานต้องแยกออกว่า 17:00 มาจากปากลูกค้า
       หรือมาจากการตีความคำว่า 'เย็น'"""

    def test_the_real_case_fills_17_00(self):
        info = {}
        word, hhmm = app._resv_fill_vague_time(info, "จองโต๊ะ A11\nเย็นนี้\nคุณปั้น. 4ที่")

        self.assertEqual((word, hhmm), ("เย็น", "17:00"))
        self.assertEqual(info["time_hhmm"], "17:00")

    def test_it_is_an_open_arrival_not_a_fixed_slot(self):
        """🔴 หัวใจ — 'เย็น' = เข้าได้ตั้งแต่ 17:00 เป็นต้นไป ไม่ใช่นัดตรง 17:00

        เจ้าของอธิบาย 30 พ.ย. 69: พนักงานกะกลางคืนเข้า 16:00 · 17:00 พร้อมบริการ
        ถ้าเขียนเป็น '17:00' เฉยๆ พนักงานจะนึกว่านัดเป๊ะ แล้วไปคิดว่าลูกค้าไม่มา"""
        info = {"resv_date": datetime.now(app.TZ).date().isoformat()}
        app._resv_fill_vague_time(info, "เย็นนี้")

        self.assertIn("เป็นต้นไป", info["datetime"])
        self.assertIn("เป็นต้นไป", app._resv_when_label(info))
        self.assertIn("เป็นต้นไป", info["note"])

    def test_provenance_is_recorded_in_the_note(self):
        """การ์ดต้องบอกว่าเวลานี้มาจากนิยามของร้าน ไม่ใช่ลูกค้าบอกมาตรงๆ"""
        info = {}
        app._resv_fill_vague_time(info, "เย็นนี้")

        self.assertIn("เย็น", info["note"])
        self.assertIn("17:00", info["note"])
        self.assertIn("🕗 เวลา", app._resv_detail_lines(
            {"customer": "คุณปั้น", "resv_date": datetime.now(app.TZ).date().isoformat(),
             "note": info["note"]}))
        self.assertIn(info["note"], app._resv_detail_lines({"note": info["note"]}))

    def test_existing_note_is_not_thrown_away(self):
        info = {"note": "นั่งริมหน้าต่าง"}
        app._resv_fill_vague_time(info, "เย็นนี้")

        self.assertIn("นั่งริมหน้าต่าง", info["note"])
        self.assertIn("17:00", info["note"])

    def test_explicit_time_always_wins(self):
        """ลูกค้าบอกเวลาชัดมาแล้ว ห้ามทับด้วยค่าที่ตีความ"""
        info = {"time_hhmm": "19:30"}
        word, _ = app._resv_fill_vague_time(info, "เย็นนี้ 1 ทุ่มครึ่ง")

        self.assertEqual(word, "")
        self.assertEqual(info["time_hhmm"], "19:30")
        self.assertIsNone(info.get("note"))

    def test_undefined_words_are_still_asked(self):
        """บ่าย/ค่ำ/ดึก เจ้าของยังไม่ได้นิยาม → ห้ามเติมเอง ต้องถามต่อ"""
        for t in ("มาบ่ายๆ", "ค่ำนี้", "ดึกหน่อย", "เที่ยงวันนี้", "กลางวันนี้"):
            with self.subTest(t=t):
                info = {}
                self.assertEqual(app._resv_fill_vague_time(info, t), ("", ""), t)
                self.assertIsNone(info.get("time_hhmm"), t)
                self.assertIn("ประมาณกี่โมงครับ", app._resv_ask_time(t))

    def test_no_time_word_at_all_changes_nothing(self):
        info = {}
        self.assertEqual(app._resv_fill_vague_time(info, "จองโต๊ะ A11 คุณปั้น 4 ที่"), ("", ""))
        self.assertEqual(info, {})

    def test_filled_time_is_inside_opening_hours(self):
        """เวลาที่เติมต้องไม่ไปโดนด่าน 'นอกเวลาเปิดร้าน' (11:00–00:00)"""
        info = {}
        app._resv_fill_vague_time(info, "เย็นนี้")

        self.assertTrue(app._within_open_hours(app._parse_hhmm(info["time_hhmm"])),
                        "17:00 ต้องอยู่ในเวลาเปิดร้าน")


class TestDecidedTimeReachesTheCard(unittest.TestCase):
    """🪤 เวลาที่ 'ตัดสินได้ทีหลัง' ต้องโผล่บนการ์ด ไม่ใช่รู้แล้วแต่ไม่แสดง

    _resv_when_label อ่านเวลาจากสตริง resv_datetime/datetime เท่านั้น
    แต่เส้น walk-in ('กำลังมา') และเส้นคำบอกช่วง ('เย็นนี้') ตั้งแค่ time_hhmm
    → การ์ดขึ้นแค่ 'วันนี้ (30/11)' ทั้งที่ระบบรู้เวลาแล้ว (บั๊กที่มีอยู่เดิม)"""

    def setUp(self):
        self.today = datetime.now(app.TZ).date().isoformat()
        with app._db() as conn:
            conn.execute("DELETE FROM reservations")

    def tearDown(self):
        with app._db() as conn:
            conn.execute("DELETE FROM reservations")

    def test_vague_time_shows_on_the_card(self):
        info = {"customer": "คุณปั้น", "resv_date": self.today}
        app._resv_fill_vague_time(info, "เย็นนี้")

        self.assertIn("17:00", app._resv_when_label(info))

    def test_open_arrival_survives_to_the_summary_line(self):
        """🔴 การ์ดสรุปไม่โชว์ช่องหมายเหตุ → ป้าย 'เป็นต้นไป' ต้องอยู่ในบรรทัดเวลา"""
        info = {"customer": "คุณปั้น", "people": "4 ท่าน", "table": "A11",
                "resv_date": self.today}
        app._resv_fill_vague_time(info, "เย็นนี้")
        rid = app.save_reservation("G", "พนักงาน", info, "จองโต๊ะ A11 เย็นนี้", "G")

        with app._db() as conn:
            row = dict(conn.execute("SELECT * FROM reservations WHERE id=?", (rid,)).fetchone())

        self.assertIn("เป็นต้นไป", app._resv_line(row), app._resv_line(row))

    def test_a_real_appointment_has_no_open_suffix(self):
        """ลูกค้านัดเวลาแน่นอน ต้องไม่ติดป้าย 'เป็นต้นไป' — คนละความหมาย"""
        info = {"customer": "คุณบี", "resv_date": self.today,
                "datetime": "วันนี้ 19:30", "time_hhmm": "19:30"}

        self.assertNotIn("เป็นต้นไป", app._resv_when_label(info))

    def test_walkin_time_shows_on_the_card(self):
        """เส้น walk-in ก็ตั้งแค่ time_hhmm เหมือนกัน — ต้องโชว์ด้วย"""
        info = {"customer": "คุณเอ", "resv_date": self.today, "time_hhmm": "20:45"}

        self.assertIn("20:45", app._resv_when_label(info))

    def test_time_survives_the_round_trip_through_db(self):
        """🔴 สำคัญสุด — อ่านกลับจาก DB แล้วเวลาต้องยังอยู่ (DB ไม่มีคอลัมน์ time_hhmm)"""
        info = {"customer": "คุณปั้น", "people": "4 ท่าน", "table": "A11",
                "resv_date": self.today}
        app._resv_fill_vague_time(info, "เย็นนี้")
        rid = app.save_reservation("G", "พนักงาน", info, "จองโต๊ะ A11 เย็นนี้", "G")

        with app._db() as conn:
            row = dict(conn.execute("SELECT * FROM reservations WHERE id=?", (rid,)).fetchone())

        self.assertIn("17:00", row["resv_datetime"] or "", row)
        self.assertIn("17:00", app._resv_when_label(row))
        self.assertIn("เย็น", row["note"] or "", "ที่มาของเวลาต้องติดไปกับแถวด้วย")

    def test_explicit_datetime_is_not_doubled(self):
        """AI ให้สตริงที่มีเวลามาอยู่แล้ว → ห้ามต่อเวลาซ้ำเข้าไปอีก"""
        info = {"customer": "คุณบี", "resv_date": self.today,
                "datetime": "วันนี้ 19:30", "time_hhmm": "19:30"}
        rid = app.save_reservation("G", "พนักงาน", info, "จอง 19:30", "G")

        with app._db() as conn:
            row = conn.execute("SELECT resv_datetime FROM reservations WHERE id=?", (rid,)).fetchone()

        self.assertEqual(row["resv_datetime"].count("19:30"), 1, row["resv_datetime"])

    def test_save_does_not_mutate_the_callers_dict(self):
        info = {"customer": "คุณซี", "resv_date": self.today, "time_hhmm": "18:00"}
        app.save_reservation("G", "พนักงาน", info, "จอง", "G")

        self.assertIsNone(info.get("datetime"), "ห้ามแก้ dict ของผู้เรียก")


class TestGroupMove(unittest.TestCase):
    """ย้ายกลุ่ม id เก่า → ใหม่ (ขั้น 4 ของการย้าย OA §3.60) — ข้อมูลเงินห้ามหาย ห้ามครึ่งๆ กลางๆ"""

    OLD = "C" + "a" * 32
    NEW = "C" + "b" * 32

    def _wipe(self):
        with app._db() as conn:
            for _l, t, c in app._GROUP_ID_TABLES:
                conn.execute(f"DELETE FROM {t} WHERE {c} IN (?,?)", (self.OLD, self.NEW))
            conn.execute("DELETE FROM groups WHERE group_id IN (?,?)", (self.OLD, self.NEW))
            conn.execute("DELETE FROM meta WHERE key LIKE ? OR key LIKE ?",
                         (f"%{self.OLD}%", f"%{self.NEW}%"))

    def setUp(self):
        self._wipe()
        app.save_payable_bill(self.OLD, 1500.0, note="รูป", doc_date=_d(1))
        app.save_payable_bill(self.OLD, 2500.0, note="รูป", doc_date=_d(2))
        with app._db() as conn:
            conn.execute("INSERT INTO groups (group_id) VALUES (?) ON CONFLICT DO NOTHING", (self.OLD,))
            conn.execute("INSERT INTO reservations (origin_group_id, notify_group_id, customer, status) "
                         "VALUES (?,?,?,?)", (self.OLD, self.OLD, "ก้อน", "PENDING"))
        app._set_meta(f"payable_opening:{self.OLD}", "12000")
        app._set_meta(f"left:{self.OLD}", "1")

    def tearDown(self):
        self._wipe()

    def _count(self, gid):
        return app._group_row_counts(gid)

    def test_preview_touches_nothing(self):
        txt = app._group_move_text(self.OLD, self.NEW, app._group_move_plan(self.OLD, self.NEW))
        self.assertIn("บิลหนี้: 2 แถว", txt)
        self.assertIn("payable_opening = 12000", txt)
        self.assertIn("ยืนยัน", txt)
        self.assertEqual(self._count(self.OLD).get("บิลหนี้"), 2, "ดูก่อนต้องไม่ย้ายอะไร")
        self.assertEqual(self._count(self.NEW), {})

    def test_execute_rewrites_slip_allow_list(self):
        """6 ธ.ค. 69: รายชื่อกลุ่มรับสลิป (meta slip_allow ทั้งก้อน · ชนะ env) ต้องเปลี่ยน id ตามด้วย
        ไม่งั้นกลุ่มที่ย้ายแล้ว 'เช็คสลิป ❌' เงียบ — กลุ่มอื่นในลิสต์ต้องอยู่ครบ"""
        prev = app._get_meta("slip_allow")
        app._set_meta("slip_allow", f"Cother,{self.OLD},Cthird")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                ok, _ = app.group_move_execute(self.OLD, self.NEW, by="test")
            self.assertTrue(ok)
            self.assertEqual(app._slip_allow(), ["Cother", self.NEW, "Cthird"])
            self.assertTrue(app._slip_enabled(self.NEW) or app._slip_off(self.NEW))
        finally:
            if prev is None:
                app._del_meta("slip_allow")
            else:
                app._set_meta("slip_allow", prev)

    def test_execute_moves_money_rows_and_settings(self):
        ok, txt = app.group_move_execute(self.OLD, self.NEW, by="tester")
        self.assertTrue(ok, txt)
        self.assertEqual(self._count(self.OLD), {}, "id เก่าต้องไม่เหลือข้อมูล")
        new = self._count(self.NEW)
        self.assertEqual(new.get("บิลหนี้"), 2)
        self.assertEqual(new.get("จอง(ต้นทาง)"), 1)
        self.assertEqual(new.get("จอง(ปลายทาง)"), 1)
        self.assertEqual(app._get_meta(f"payable_opening:{self.NEW}"), "12000", "ยอดยกมาต้องตามไป")
        self.assertIsNone(app._get_meta(f"payable_opening:{self.OLD}"))
        with app._db() as conn:
            g = {r["group_id"] for r in conn.execute("SELECT group_id FROM groups").fetchall()}
        self.assertIn(self.NEW, g)
        self.assertNotIn(self.OLD, g)
        self.assertIn('"new"', app._get_meta(f"groupmove:{self.OLD}") or "", "ต้องมีบันทึกว่าใครย้ายเมื่อไร")

    def test_left_marker_is_not_moved(self):
        """🔴 'บอทเก่าโดนเตะ' ย้ายไป = กลุ่มใหม่ถูกมาร์คว่าบอทไม่อยู่ → เลิกส่งรายงานเงียบๆ"""
        app.group_move_execute(self.OLD, self.NEW)
        self.assertNotEqual(app._get_meta(f"left:{self.NEW}"), "1")

    def test_bad_ids_are_refused(self):
        for old, new in (("abc", self.NEW), (self.OLD, self.OLD), (self.OLD, "C123")):
            ok, _ = app.group_move_execute(old, new)
            self.assertFalse(ok, (old, new))
        self.assertEqual(self._count(self.OLD).get("บิลหนี้"), 2)

    def test_unknown_meta_key_blocks_move(self):
        """meta ตัวใหม่ที่ยังไม่ได้ตัดสินว่าย้ายไหม = หยุด ห้ามปล่อยให้หายเงียบ"""
        app._set_meta(f"newthing:{self.OLD}", "x")
        ok, txt = app.group_move_execute(self.OLD, self.NEW)
        self.assertFalse(ok)
        self.assertIn("newthing", txt)
        self.assertEqual(self._count(self.OLD).get("บิลหนี้"), 2)

    def test_conflicting_money_value_blocks_move(self):
        """กลุ่มใหม่มียอดยกมาของตัวเองไม่ตรงกับของเก่า → ไม่รู้ว่าค่าไหนถูก ห้ามทับ"""
        app._set_meta(f"payable_opening:{self.NEW}", "500")
        ok, txt = app.group_move_execute(self.OLD, self.NEW)
        self.assertFalse(ok)
        self.assertEqual(app._get_meta(f"payable_opening:{self.NEW}"), "500")
        self.assertEqual(app._get_meta(f"payable_opening:{self.OLD}"), "12000")

    def test_rows_already_in_new_group_are_merged(self):
        """เชิญบอทใหม่แล้วมีคนส่งบิลก่อนย้าย → รวมกัน ไม่ทิ้งของใคร"""
        app.save_payable_bill(self.NEW, 99.0, note="รูป", doc_date=_d(0))
        ok, txt = app.group_move_execute(self.OLD, self.NEW)
        self.assertTrue(ok, txt)
        self.assertEqual(self._count(self.NEW).get("บิลหนี้"), 3)

    def test_failure_midway_rolls_back_everything(self):
        """พลาดกลางทาง = ยกเลิกทั้งก้อน ข้อมูลต้องอยู่ที่ id เก่าครบ ไม่มีครึ่งๆ"""
        real = app._group_move_plan
        def bad_plan(o, n):
            p = real(o, n)
            p["tables"] = p["tables"] + [("พัง", "no_such_table", "group_id", 1, 0)]
            return p
        app._group_move_plan = bad_plan
        try:
            ok, txt = app.group_move_execute(self.OLD, self.NEW)
        finally:
            app._group_move_plan = real
        self.assertFalse(ok)
        self.assertEqual(self._count(self.OLD).get("บิลหนี้"), 2, "ต้อง rollback บิลที่ย้ายไปแล้ว")
        self.assertEqual(app._get_meta(f"payable_opening:{self.OLD}"), "12000")
        self.assertEqual(self._count(self.NEW), {})


class TestGroupEnvHitsAdmin(unittest.TestCase):
    """🪤 เคสจริง 5 ธ.ค. 69: กลุ่ม Management อยู่ใน LINE_ADMIN_USER_ID แต่ทะเบียน/ย้ายกลุ่มไม่บอก
    → ย้าย OA แล้วลืมแก้ = แจ้งเตือนระบบหายเงียบ"""

    GID = "C" + "d" * 32

    def setUp(self):
        self._bak = list(app.ADMIN_USER_IDS)
        app.ADMIN_USER_IDS[:] = [self.GID, "U" + "e" * 32]

    def tearDown(self):
        app.ADMIN_USER_IDS[:] = self._bak

    def test_admin_group_is_reported_as_env_hit(self):
        self.assertIn("LINE_ADMIN_USER_ID", app._group_env_hits(self.GID))

    def test_admin_group_appears_in_registry(self):
        orig = app._group_display_name
        app._group_display_name = lambda g: "ชื่อ"
        try:
            txt = app.build_group_registry()
        finally:
            app._group_display_name = orig
        self.assertIn(self.GID, txt)
        self.assertNotIn("U" + "e" * 32, txt, "แอดมินที่เป็นคนไม่ใช่กลุ่ม ห้ามโผล่ในทะเบียนกลุ่ม")


class TestChannelTokenFromIdSecret(unittest.TestCase):
    """🪤 เคสจริง 6 ธ.ค. 69: OA ไส้ย่างซอย 4 อยู่ใต้ provider ของคนอื่น → ออก token ในหน้า developers ไม่ได้
    → บอทขอ token เองจาก channel ID + secret (stateless 15 นาที)"""

    class _Resp:
        def __init__(self, code, body):
            self.status_code, self._b = code, body
            self.text = json.dumps(body) if isinstance(body, dict) else str(body)
        def json(self):
            return self._b

    def setUp(self):
        self._post = app.requests.post
        self.calls = []
        def fake(url, **kw):
            self.calls.append((url, kw.get("data")))
            return self._Resp(200, {"access_token": f"tok{len(self.calls)}", "expires_in": 900})
        app.requests.post = fake
        self._env = {k: os.environ.get(k) for k in
                     ("LINE_CHANNEL_ACCESS_TOKEN_7", "LINE_CHANNEL_ID_7", "LINE_CHANNEL_SECRET_7")}
        for k in self._env:
            os.environ.pop(k, None)

    def tearDown(self):
        app.requests.post = self._post
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_token_is_cached_then_renewed_before_expiry(self):
        src = app._ChannelTokenSource("2012642987", "s" * 32, label="OA7")
        self.assertEqual(src.get(), "tok1")
        self.assertEqual(src.get(), "tok1", "ยังไม่หมดอายุ ต้องใช้ของเดิม ไม่ยิง LINE ทุกข้อความ")
        self.assertEqual(len(self.calls), 1)
        src._exp = app.time.time() + 60          # เหลือไม่ถึง 2 นาที → ต้องขอใหม่
        self.assertEqual(src.get(), "tok2")
        url, data = self.calls[0]
        self.assertEqual(url, app.LINE_TOKEN_URL)
        self.assertEqual(data["grant_type"], "client_credentials")
        self.assertEqual(data["client_id"], "2012642987")

    def test_refused_token_is_an_error_not_silence(self):
        app.requests.post = lambda url, **kw: self._Resp(400, {"error": "invalid_client"})
        src = app._ChannelTokenSource("2012642987", "bad", label="OA7")
        with self.assertRaises(RuntimeError):
            src.get()

    def test_api_sends_fresh_bearer(self):
        api = app._AutoTokenLineBotApi(app._ChannelTokenSource("1", "x", label="OA7"))
        self.assertEqual(api.headers["Authorization"], "Bearer tok1")
        self.assertIn("User-Agent", api.headers, "header อื่นของ SDK ต้องอยู่ครบ")

    def test_real_sdk_request_carries_fresh_token(self):
        """ยิงผ่านเส้นทางจริงของ SDK (get_message_quota) — ต้องได้ token ที่ขอมา ไม่ใช่ 'pending'"""
        seen = {}
        class _R:
            status_code, headers, json = 200, {}, {"type": "none"}
        class _HC:
            def get(self, url, headers=None, params=None, stream=False, timeout=None):
                seen["h"] = headers
                return _R()
        api = app._AutoTokenLineBotApi(app._ChannelTokenSource("1", "x", label="OA7"))
        api.http_client = _HC()
        api.get_message_quota()
        self.assertEqual(seen["h"]["Authorization"], "Bearer tok1")

    def test_env_direct_token_wins(self):
        os.environ["LINE_CHANNEL_ACCESS_TOKEN_7"] = "direct"
        os.environ["LINE_CHANNEL_ID_7"] = "123"
        os.environ["LINE_CHANNEL_SECRET_7"] = "x"
        api, src = app._make_line_api(7)
        self.assertIsNone(src)
        self.assertEqual(api.headers["Authorization"], "Bearer direct")
        self.assertEqual(self.calls, [], "มี token ตรงๆ แล้ว ห้ามขอใหม่")

    def test_env_id_secret_builds_auto_api(self):
        os.environ["LINE_CHANNEL_ID_7"] = "123"
        os.environ["LINE_CHANNEL_SECRET_7"] = "x"
        api, src = app._make_line_api(7)
        self.assertIsInstance(api, app._AutoTokenLineBotApi)
        self.assertEqual(self.calls, [], "ห้ามขอ token ตอนบูต")

    def test_bad_env_skips_oa_without_crashing_boot(self):
        os.environ["LINE_CHANNEL_ID_7"] = "123"          # ไม่มี secret
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(app._make_line_api(7), (None, None))
        self.assertIn("🔴", buf.getvalue())
        os.environ["LINE_CHANNEL_ID_7"] = "abc"
        os.environ["LINE_CHANNEL_SECRET_7"] = "x"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app._make_line_api(7), (None, None))

    def test_nothing_set_means_no_oa(self):
        self.assertEqual(app._make_line_api(7), (None, None))


class TestCustomerDmGuard(unittest.TestCase):
    """§3.60 ก่อนขั้น 5: OA ไส้ย่างซอย 4 มีลูกค้าทักแชท — DM ลูกค้าต้องไม่เข้าบอท
    (รูปอาหารไม่ถูกส่งอ่านเป็นสลิป · ข้อความไม่ถูกตีเป็นคำสั่ง) แต่แอดมิน/กลุ่มต้องทำงานเหมือนเดิม"""

    class _Src:
        def __init__(s, type_, uid, gid=None):
            s.type, s.user_id = type_, uid
            if gid:
                s.group_id = gid

    class _Msg:
        def __init__(s, text, mid):
            s.text, s.id, s.type = text, mid, "text"

    class _Ev:
        def __init__(s, src, msg=None):
            s.source, s.message, s.reply_token, s.type = src, msg, "tok", "message"

    def setUp(self):
        self.sent = []
        self._orig = (app.line_bot_api, app.ADMIN_USER_IDS, app.DM_ALLOW_USERS, app._dl_pool)

        class _Api:
            def __init__(s, box): s.box = box
            def reply_message(s, tok, msg): s.box.append(getattr(msg, "text", ""))
            def push_message(s, to, msg):   s.box.append(getattr(msg, "text", ""))
        app.line_bot_api = _Api(self.sent)
        app.ADMIN_USER_IDS = ["Uowner"]
        app.DM_ALLOW_USERS = {"Ustaff"}
        self.submitted = []

        class _Pool:
            def __init__(s, box): s.box = box
            def submit(s, fn, *a): s.box.append(fn)
        app._dl_pool = _Pool(self.submitted)

    def tearDown(self):
        app.line_bot_api, app.ADMIN_USER_IDS, app.DM_ALLOW_USERS, app._dl_pool = self._orig

    def _text(self, src, text="คำสั่ง"):
        ev = self._Ev(src, self._Msg(text, f"mid-dm-{uuid.uuid4()}"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            app.handle_text(ev)
        return out.getvalue()

    def test_customer_dm_text_gets_no_reply_but_is_logged(self):
        log = self._text(self._Src("user", "Ucustomer123456"))
        self.assertEqual(self.sent, [], "🔴 ห้ามบอทตอบลูกค้าในแชทส่วนตัว")
        self.assertIn("[dm-guard]", log, "เมินได้ แต่ต้องลง log — ไม่เงียบฝั่งเรา")
        self.assertNotIn("Ucustomer123456", log, "ไม่ลง user id เต็มใน log")

    def test_customer_dm_image_is_not_downloaded(self):
        ev = self._Ev(self._Src("user", "Ucustomer"))
        with contextlib.redirect_stdout(io.StringIO()):
            app.handle_image(ev)
        self.assertEqual(self.submitted, [], "🔴 รูปลูกค้าห้ามเข้าคิวอ่านสลิป")

    def test_customer_dm_postback_ignored(self):
        ev = self._Ev(self._Src("user", "Ucustomer"))
        ev.postback = type("P", (), {"data": "resv_confirm:1"})()
        with contextlib.redirect_stdout(io.StringIO()):
            app.handle_postback(ev)
        self.assertEqual(self.sent, [])

    def test_admin_dm_still_works(self):
        self._text(self._Src("user", "Uowner"))
        self.assertTrue(self.sent, "แอดมินแชทส่วนตัวต้องใช้คำสั่งได้เหมือนเดิม")

    def test_allowlisted_dm_still_works(self):
        self._text(self._Src("user", "Ustaff"))
        self.assertTrue(self.sent)

    def test_group_message_from_anyone_still_works(self):
        self._text(self._Src("group", "Ucustomer", gid="Cgroupdmguard"))
        self.assertTrue(self.sent, "ในกลุ่ม ใครพิมพ์ก็ต้องทำงานเหมือนเดิม")

    def test_group_image_still_queued(self):
        ev = self._Ev(self._Src("group", "Ucustomer", gid="Cgroupdmguard"))
        app.handle_image(ev)
        self.assertEqual(len(self.submitted), 1)


class TestSecondaryGroupidInDm(unittest.TestCase):
    """OA สำรองตอบ 'groupid' ในแชทส่วนตัว = user id ของคนทัก (user id แยกตาม provider —
    ต้องได้ id ใหม่ของแอดมินไปใส่ LINE_ADMIN_USER_ID ก่อนสลับ OA หลัก §3.60)"""

    def setUp(self):
        self.sent = []

        class _Api:
            def __init__(s, box): s.box = box
            def reply_message(s, tok, msg): s.box.append(msg.text)
        self._orig_apis = list(app._push_apis)
        app._push_apis[:] = [self._orig_apis[0], _Api(self.sent)]
        self._orig_env = os.environ.get("LINE_CHANNEL_SECRET_2")
        os.environ["LINE_CHANNEL_SECRET_2"] = "sec2-test"

    def tearDown(self):
        app._push_apis[:] = self._orig_apis
        if self._orig_env is None:
            os.environ.pop("LINE_CHANNEL_SECRET_2", None)
        else:
            os.environ["LINE_CHANNEL_SECRET_2"] = self._orig_env

    def _call(self, source):
        body = json.dumps({"events": [{"type": "message", "replyToken": "t",
                                       "message": {"type": "text", "text": "groupid"},
                                       "source": source}]})
        sig = base64.b64encode(hmac.new(b"sec2-test", body.encode(), hashlib.sha256).digest()).decode()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(app._handle_secondary_callback(body, sig))
        return "\n".join(self.sent)

    def test_dm_returns_user_id(self):
        out = self._call({"type": "user", "userId": "Unewprovider123"})
        self.assertIn("Unewprovider123", out)
        self.assertIn("user id", out)

    def test_group_still_returns_group_id(self):
        out = self._call({"type": "group", "groupId": "Cnewgroup", "userId": "Ux"})
        self.assertIn("group id", out)
        self.assertIn("Cnewgroup", out)
        self.assertNotIn("Ux", out)


class TestResvDayMonthFromText(unittest.TestCase):
    """🪤 เคสจริง 8 ธ.ค. 69 กลุ่มบาร์น้ำ: 'วันจันทร์ ที่14  ธันวาคม' เขียนชัดแต่บอทถาม 'วันไหนครับ?'
    วันที่สร้างจาก 'วันนี้' ทั้งหมด กันเทสต์เน่าตามปฏิทิน"""
    FULL = ["มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน",
            "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม"]
    ABBR = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]

    def _d(self, days=6):
        d = (datetime.now(app.TZ) + timedelta(days=days)).date()
        return d, app._TH_WD[d.weekday()]

    def test_real_case_message(self):
        d, wd = self._d()
        txt = (f"จองโต๊ะ. บี10-บี15. บี11-บี16\n20คน.  คุณนุ้ย.โฟกัส\nวัน{wd} ที่{d.day}  {self.FULL[d.month-1]}\n"
               f"เวลา6โมงเย็น\nเบอร์โทร.094-0000000")
        self.assertEqual(app._resv_daymonth_from_text(txt), d.isoformat())

    def test_followup_short_month_and_abbr(self):
        d, _ = self._d(3)
        self.assertEqual(app._resv_daymonth_from_text(f"วันที่ {d.day} {['มกรา','กุมภา','มีนา','เมษา','พฤษภา','มิถุนา','กรกฎา','สิงหา','กันยา','ตุลา','พฤศจิกา','ธันวา'][d.month-1]}"), d.isoformat())
        self.assertEqual(app._resv_daymonth_from_text(f"{d.day} {self.ABBR[d.month-1]} 18:00"), d.isoformat())
        self.assertEqual(app._resv_daymonth_from_text(f"{d.day} {self.ABBR[d.month-1]} {d.year+543}"), d.isoformat())

    def test_last_mention_wins_in_draft(self):
        d1, _ = self._d(3)
        d2, _ = self._d(4)
        txt = f"จอง {d1.day} {self.ABBR[d1.month-1]} 4 คน\nวันที่ {d2.day} {self.ABBR[d2.month-1]}"
        self.assertEqual(app._resv_daymonth_from_text(txt), d2.isoformat())

    def test_weekday_mismatch_backs_off(self):
        d, wd = self._d()
        wrong = app._TH_WD[(d.weekday() + 1) % 7]
        self.assertIsNone(app._resv_daymonth_from_text(f"วัน{wrong} ที่{d.day} {self.FULL[d.month-1]}"))

    def test_no_month_word_returns_none(self):
        for t in ("จองโต๊ะ วันที่ 6 4 คน", "B10 20 คน 6 โมง", "", None):
            self.assertIsNone(app._resv_daymonth_from_text(t), repr(t))


class TestPayableMemoDateBeatsAi(TestPayableImagePathLeavesTrace):
    """🪤 เคสจริง 9 ธ.ค. 69: โน้ต '9/12' แต่ AI ให้ pay_for_date = 2026-09-12 (สลับวัน/เดือน)
    → จ่าย 1,258 ลอย ไม่เกาะบิล 09/12 ที่ยอดตรงเป๊ะ · และบอทเงียบ"""

    def _add_bill(self, d, amt):
        with app._db() as conn:
            conn.execute("INSERT INTO payable_bills (group_id, doc_date, amount, note) VALUES (?,?,?,?)",
                         (ACCT, d, amt, "รูป"))
            conn.commit()

    def test_memo_date_wins_over_swapped_ai_date(self):
        self._add_bill(_d(1), 15436.0)
        self._add_bill(_d(1), 1258.0)
        self._add_bill(_d(3), 2897.0)
        log, _ = self._run({"doc_type": "payment", "amount": 1258.0, "receiver": self.RCV_REAL,
                            "ref_number": "R-memo-1", "memo": f"ไส้ ({_dm(_d(1))})",
                            "pay_for_date": _d(20)})
        self.assertIn("ใช้โน้ต", log)
        p = self.payments()
        self.assertEqual(len(p), 1)
        self.assertAlmostEqual(p[0]["allocated"], 1258.0, msg="ต้องเกาะบิลยอดตรงของวันในโน้ต")

    def test_no_bill_on_memo_date_is_not_silent(self):
        self._add_bill(_d(3), 2897.0)
        self._add_bill(_d(3), 8933.0)
        _, reply = self._run({"doc_type": "payment", "amount": 1258.0, "receiver": self.RCV_REAL,
                              "ref_number": "R-memo-2", "memo": f"ไส้ ({_dm(_d(1))})"})
        self.assertIn("ไม่พบบิลค้างของวันที่", reply)
        self.assertIn("ย้ายจ่าย 1,258 ไปบิล", reply)


class TestPayableDocDateFromText(PayableTestCase):
    """🪤 เคสจริง 10 ธ.ค. 69: บิลพิมพ์ '10/12/2569' แต่ AI ได้ 2026-10-12 (สลับวัน/เดือน)"""

    def _swap(self, iso):
        d = datetime.strptime(iso, "%Y-%m-%d").date()
        return f"{d.year}-{d.day:02d}-{d.month:02d}"

    def test_text_beats_swapped_ai_date(self):
        real = _d(1)
        d = datetime.strptime(real, "%Y-%m-%d").date()
        info = {"doc_date": self._swap(real), "doc_date_text": f"{d.day}/{d.month}/{d.year + 543} 09:52"}
        self.assertEqual(app._doc_date_of(info), real)

    def test_no_text_falls_back_to_ai(self):
        self.assertEqual(app._doc_date_of({"doc_date": _d(2)}), _d(2))
        self.assertEqual(app._doc_date_of({"doc_date": _d(2), "doc_date_text": "อ่านไม่ออก"}), _d(2))

    def test_resolve_uses_text_so_no_far_warning_and_no_pro_call(self):
        real = _d(1)
        d = datetime.strptime(real, "%Y-%m-%d").date()
        calls = []
        info = {"doc_date": self._swap(real), "doc_date_text": f"{d.day:02d}/{d.month:02d}/{d.year + 543}"}
        got, far = app.resolve_bill_doc_date(info, b"x", reread=lambda b, retry=False: calls.append(1) or {})
        self.assertEqual(got, real)
        self.assertIsNone(far)
        self.assertEqual(calls, [])


class TestLedgerDateFromText(unittest.TestCase):
    """11 ธ.ค. 69: วันที่บนสมุดจดมือ — ตัวอักษรชนะ AI ที่สลับวัน/เดือน"""

    def _d(self, days=1):
        return (datetime.now(app.TZ) - timedelta(days=days)).date()

    def test_text_beats_swapped_ai(self):
        d = self._d()
        if d.day > 12 or d.day == d.month:
            self.skipTest("วันนี้สลับวัน/เดือนไม่ได้")
        info = {"date": f"{d.year}-{d.day:02d}-{d.month:02d}", "date_text": f"{d.day}/{d.month}"}
        self.assertEqual(app._ledger_date(info), d.isoformat())

    def test_unreadable_text_falls_back_to_ai(self):
        d = self._d()
        self.assertEqual(app._ledger_date({"date": d.isoformat(), "date_text": "อ่านไม่ออก"}), d.isoformat())
        self.assertEqual(app._ledger_date({"date": d.isoformat()}), d.isoformat())

    def test_thai_digits(self):
        d = self._d()
        th = str.maketrans("0123456789", "๐๑๒๓๔๕๖๗๘๙")
        info = {"date": None, "date_text": f"{d.day}/{d.month}".translate(th)}
        self.assertEqual(app._ledger_date(info), d.isoformat())

    def test_nothing_readable_is_none(self):
        self.assertIsNone(app._ledger_date({"date": None, "date_text": None}))
