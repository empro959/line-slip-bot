"""เทสต์ regression: สลิป Scan to Pay ที่ ref เป็น 'รหัสร้านค้า' ต้องไม่ถูกเตือนว่าซ้ำ

เคสจริง 20/12/26: สลิป MAKE by KBank 708 บาท (ตรงบิล B15) ได้ ref=EMPKB000001944107005
ซึ่งเป็นรหัสธุรกรรมของร้าน (ซ้ำทุกใบ) → ชนใบ 419 บาทของลูกค้าอีกคน → WARN 'เลขอ้างอิงซ้ำ ยอดไม่ตรง'

วิธีรัน:  python3 -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest

os.environ.pop("DATABASE_URL", None)
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "dummy-token")
os.environ.setdefault("LINE_CHANNEL_SECRET", "dummy-secret")
os.environ.setdefault("GEMINI_API_KEY", "dummy-key")

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO_ROOT)
_tmpdir = tempfile.TemporaryDirectory(prefix="line_slip_test_ref_")
_prev_cwd = os.getcwd()
os.chdir(_tmpdir.name)

import app  # noqa: E402

G = "Gref"


def setUpModule():
    app.DB_PATH = os.path.join(_tmpdir.name, "test.db")
    app.init_db()


def tearDownModule():
    os.chdir(_prev_cwd)
    _tmpdir.cleanup()


def _check(info):
    """ทำตามลำดับเดียวกับ _process_image_event: normalize → clean → เช็คซ้ำ → verdict → บันทึก"""
    if info.get("ref_number"):
        info["ref_number"] = "".join(str(info["ref_number"]).upper().split())
    app._clean_ref_number(info)
    dup, prev_amt, prev = app.find_duplicate(G, info)
    v = app.build_verdict(info, {}, dup, prev_amt, prev)
    app.save_slip(G, info, v["status"])
    return info, dup, v


class MerchantRefTest(unittest.TestCase):
    def setUp(self):
        with app._db() as conn:
            conn.execute("DELETE FROM slips WHERE group_id=?", (G,))
            conn.commit()
        # ใบก่อนหน้า (ของเก่าในฐาน) — ref เป็นรหัสร้านเหมือนกัน
        with app._db() as conn:
            conn.execute(
                "INSERT INTO slips (group_id, slip_date, sender, amount, bank, ref_number, slip_datetime, verdict, recorded_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (G, "2026-12-19", "นาย กฤษฎากร ก.", 419.0, None, "EMPKB000001944107005",
                 "2026-12-19T19:47:41", "PASS", "2026-12-19T19:48:00"))
            conn.commit()

    def _info_708(self, **kw):
        d = {"is_slip": True, "sender": None, "amount": 708.0, "datetime": "2026-12-20T18:38:00",
             "bank": None, "receiver": "ไส้ย่างซอย๔", "receiver_account": "xxx-x-xxxxx3150-x",
             "ref_number": "EMPKB000001944107005", "txn_no": "0463545o9evghta4DAe1",
             "fraud_score": 0, "fraud_reasons": []}
        d.update(kw)
        return d

    def test_make_slip_uses_txn_no_and_passes(self):
        info, dup, v = _check(self._info_708())
        self.assertEqual(info["ref_number"], "0463545O9EVGHTA4DAE1")
        self.assertIsNone(dup)
        self.assertNotIn("เลขอ้างอิงซ้ำ", v.get("group_msg") or "")

    def test_same_make_slip_sent_twice_still_caught(self):
        _check(self._info_708(sender="ศุภกานต์ ศ"))
        _, dup, v = _check(self._info_708(sender="ศุภกานต์ ศ"))
        self.assertEqual(dup, "ref")
        self.assertEqual(v["status"], "FAIL")

    def test_merchant_ref_without_txn_dropped(self):
        info, dup, _ = _check(self._info_708(txn_no=None))
        self.assertIsNone(info["ref_number"])
        self.assertIsNone(dup)

    def test_scb_merchant_ref_dropped(self):
        info, dup, _ = _check(self._info_708(ref_number="KPS004KB000001944107", txn_no=None, amount=398.0))
        self.assertIsNone(info["ref_number"])
        self.assertIsNone(dup)

    def test_normal_ref_untouched(self):
        info, _, _ = _check(self._info_708(ref_number="016354160247AQR01979", txn_no=None, amount=1068.0))
        self.assertEqual(info["ref_number"], "016354160247AQR01979")


if __name__ == "__main__":
    unittest.main()
