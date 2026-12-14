"""เทสต์เครื่องมือ POS ของตัวเชื่อม MCP (mcp_pos.py)

fixtures/pos_doc.json สร้างด้วยโค้ด POS ตัวจริง (saiyangsoi4-pos/tools/mcp-fixture.mjs):
บิลเงินสด · PromptPay+ส่วนลด · ยกเลิกทั้งใบ · คืนเงินบางรายการ · เปลี่ยนวิธีจ่าย · ปรับยอด · โหมดฝึก
expected = ตัวเลขที่ POS คิดเอง (payNet/payMethod/payVoided/buildData) → ฝั่ง Python ต้องได้เท่ากันทุกตัว
"""
import json
import os
import time
import unittest
from zoneinfo import ZoneInfo

import mcp_pos

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "pos_doc.json"), encoding="utf-8"))
DOC, EXP = FIX["doc"], FIX["expected"]
DAY = next(iter(EXP["days"]))
TZ = ZoneInfo("Asia/Bangkok")


def tools(doc=DOC, archive=None):
    return mcp_pos.PosTools(tz=TZ, now=time.time, loader=lambda keys: {k: doc.get(k) for k in keys},
                            archive=archive)


class PosRulesMatchPosCode(unittest.TestCase):
    def test_receipts_net_method_void(self):
        r = mcp_pos.PosRules(DOC["payments"], DOC["adjustments"])
        got = [{"receiptNo": p["receiptNo"], "net": r.net(p), "method": r.method(p), "voided": r.voided(p),
                "training": bool(p.get("training"))} for p in DOC["payments"]]
        self.assertEqual(got, EXP["receipts"])

    def test_days(self):
        self.assertEqual(mcp_pos.PosRules(DOC["payments"], DOC["adjustments"]).days(DAY, DAY), EXP["days"])

    def test_items(self):
        self.assertEqual(mcp_pos.PosRules(DOC["payments"], DOC["adjustments"]).items(DAY, DAY), EXP["items"])

    def test_iso_day(self):
        self.assertEqual(mcp_pos.iso_day("261210"), "2026-12-10")
        self.assertEqual(mcp_pos.iso_day("2026-12-10"), "2026-12-10")


class PosToolsTest(unittest.TestCase):
    def test_sales_total(self):
        out = tools().sales({"date_from": DAY, "date_to": DAY})
        self.assertEqual(out["total"]["net"], EXP["days"][DAY]["net"])
        self.assertEqual(out["total"]["voided"], 1)

    def test_receipts_exclude_training_by_default(self):
        out = tools().receipts({"date": DAY})
        self.assertFalse(any(x["training"] for x in out["receipts"]))
        self.assertEqual(out["count"], 6)
        void = next(x for x in out["receipts"] if x["voided"])
        self.assertEqual(void["adjustments"][0]["kind"], "void")
        self.assertIsNone(void["lines"])
        self.assertEqual(tools().receipts({"date": DAY, "include_training": True})["count"], 7)

    def test_top_items_sorted(self):
        out = tools().top_items({"date_from": DAY, "date_to": DAY, "limit": 1})
        self.assertEqual(out["items"], [{"name": "ไส้ย่าง", **EXP["items"]["ไส้ย่าง"]}])
        self.assertEqual(tools().top_items({"date_from": DAY, "date_to": DAY, "sort": "qty"})["count"], 3)

    def test_archive_merged_without_double_count(self):
        p = DOC["payments"][0]
        old = dict(p, id="old1", receiptNo="R-OLD", day="261101", adjustments=None)
        out = tools(archive=lambda a, b: [old, p]).sales({"date_from": "2026-11-01", "date_to": DAY})
        self.assertEqual(out["total"]["net"], EXP["days"][DAY]["net"] + p["amount"])

    def test_shifts_and_menu(self):
        self.assertEqual(len(tools().shifts({})["shifts"]), 1)
        self.assertEqual(tools().menu({})["count"], 5)

    def test_not_connected_is_clear_error(self):
        t = mcp_pos.PosTools(tz=TZ, now=time.time)
        self.assertFalse(t.on)
        with self.assertRaisesRegex(RuntimeError, "POS_DATABASE_URL"):
            t.sales({})

    def test_bad_range(self):
        with self.assertRaises(ValueError):
            tools().sales({"date_from": "2026-12-10", "date_to": "2026-12-01"})
        with self.assertRaises(ValueError):
            tools().sales({"date_from": "2024-01-01", "date_to": "2026-12-01"})

    def test_loader_never_asked_for_users(self):
        asked = []
        t = mcp_pos.PosTools(tz=TZ, now=time.time, loader=lambda keys: asked.extend(keys) or {k: DOC.get(k) for k in keys})
        for f in ("sales", "receipts", "top_items", "shifts", "menu"):
            getattr(t, f)({})
        self.assertTrue(set(asked) <= set(mcp_pos.DOC_KEYS))


class EasyPosBillsTest(unittest.TestCase):
    """บิลจาก Easy POS (เครื่องคิดเงินหลักของร้าน) ต้องโผล่ใน pos_sales/pos_receipts แยกจากบิล POS ร้าน"""
    EP = [{"sale_num": "131226001", "biz_date": "2026-12-13", "sale_time": "2026-12-13 18:05", "total": 1000.0,
           "table_name": "A1", "payments": [{"method": "เงินสด", "amount": 400}, {"method": "เงินโอน", "amount": 600}]},
          {"sale_num": "131226002", "biz_date": "2026-12-13", "sale_time": "2026-12-13 19:10", "total": 245.0,
           "table_name": "B2", "payments": [{"method": "เงินโอน", "amount": 245},
                                             {"method": "เงินสด", "amount": 99, "active": False}]}]

    def t(self, ep):
        return mcp_pos.PosTools(tz=TZ, now=time.time, loader=lambda keys: {k: DOC.get(k) for k in keys}, easypos=ep)

    def test_sales_adds_easypos_without_touching_pos_numbers(self):
        plain = tools().sales({"date_from": "2026-12-13", "date_to": "2026-12-13"})
        out = self.t(lambda a, b: self.EP).sales({"date_from": "2026-12-13", "date_to": "2026-12-13"})
        e = out["days"]["2026-12-13"]["easypos"]
        self.assertEqual((e["bills"], e["net"]), (2, 1245.0))
        self.assertEqual(e["by_method"], {"เงินสด": 400.0, "เงินโอน": 845.0})
        self.assertEqual(out["total"]["easypos"]["bills"], 2)
        for k in ("bills", "voided", "net"):
            self.assertEqual(out["total"][k], plain["total"][k])

    def test_receipts_lists_easypos(self):
        out = self.t(lambda a, b: self.EP).receipts({"date": "2026-12-13"})
        self.assertEqual(out["easypos_count"], 2)
        self.assertEqual(out["easypos_receipts"][1]["receipt_no"], "131226002")
        self.assertEqual(len(out["easypos_receipts"][1]["methods"]), 1)

    def test_easypos_failure_does_not_break_pos(self):
        def boom(a, b):
            raise RuntimeError("permission denied")
        out = self.t(boom).sales({"date_from": "2026-12-13", "date_to": "2026-12-13"})
        self.assertIn("easypos_error", out)
        self.assertNotIn("easypos", out["total"])


if __name__ == "__main__":
    unittest.main()
