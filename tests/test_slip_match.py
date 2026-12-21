"""เทสต์: จับคู่บิลพร้อมเพย์ (Easy POS) กับสลิป + ตัวแก้วันที่จากเลขอ้างอิง — slip_match.py (ไม่ต้องมี DB/คีย์/เน็ต)

ข้อมูลจริง 13–19 ธ.ค. 69 อยู่ใน fixtures/slip_match_dec2026.txt (ยอดพร้อมเพย์รวมตรงกับ Easy POS)
วิธีรัน:  python3 -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from collections import defaultdict
from datetime import date, datetime

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO_ROOT)
import slip_match as M  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "slip_match_dec2026.txt")


def load_fixture():
    bills, slips = defaultdict(list), defaultdict(list)
    with open(FIXTURE, encoding="utf-8") as f:
        for ln in f:
            p = ln.split()
            if not p or p[0].startswith("#"):
                continue
            if p[0] == "B":
                _, biz, no, t, tab, pp, *net = p
                bills[biz].append(dict(no=no, time=t.replace("T", " "), table=tab.replace("_", " "),
                                       pp=float(pp), net=float(net[0]) if net else float(pp)))
            else:
                _, sd, dt, amt, acct = p
                dt = None if dt == "-" else dt
                slips[M.slip_biz_day(sd, dt)].append(
                    dict(time=M.slip_time(sd, dt), amount=float(amt), account=acct, sender=None))
    return bills, slips


class TestSlipTime(unittest.TestCase):
    def test_after_midnight_belongs_to_previous_day(self):
        self.assertEqual(M.slip_biz_day("2026-12-19", "2026-12-19T01:38:00"), "2026-12-18")
        self.assertEqual(M.slip_biz_day("2026-12-19", "2026-12-19T03:05:00"), "2026-12-19")

    def test_midnight_exact_means_unknown_time(self):
        self.assertIsNone(M.slip_time("2026-12-13", "2026-12-13T00:00:00"))
        self.assertEqual(M.slip_biz_day("2026-12-13", "2026-12-13T00:00:00"), "2026-12-13")

    def test_month_misread_keeps_time(self):
        t = M.slip_time("2026-12-19", "2026-10-19T22:23:00")
        self.assertEqual(t, datetime(2026, 12, 19, 22, 23))

    def test_wrong_day_is_unknown(self):
        self.assertIsNone(M.slip_time("2026-12-18", "2026-12-01T22:39:00"))


class TestMatch(unittest.TestCase):
    def B(self, no, t, pp, net=None, table="A1"):
        return dict(no=no, time=f"2026-12-18 {t}", table=table, pp=pp, net=net or pp)

    def S(self, t, amt):
        return dict(time=datetime.strptime(f"2026-12-18 {t}", "%Y-%m-%d %H:%M") if t else None, amount=amt)

    def test_one_slip_one_bill(self):
        r = M.match([self.B(1, "21:00", 500), self.B(2, "22:00", 500)], [self.S("21:58", 500)])
        self.assertEqual(r["matched"][0][0]["no"], 2)          # เวลาใกล้กว่าชนะ
        self.assertEqual([b["no"] for b in r["missing"]], [1])  # ใบที่เหลือ = ไม่มีสลิป

    def test_twelve_hour_misread(self):
        r = M.match([self.B(1, "20:52", 1561)], [self.S("08:50", 1561)])
        self.assertEqual(len(r["matched"]), 1)

    def test_far_time_not_matched(self):
        r = M.match([self.B(1, "16:00", 230)], [self.S("21:00", 230)])
        self.assertEqual(len(r["missing"]), 1)
        self.assertEqual(len(r["extra"]), 1)

    def test_split_bill_full_amount_slip(self):
        r = M.match([self.B(1, "23:42", 733, net=833)], [self.S("23:38", 833)])
        self.assertEqual(len(r["matched"]), 1)

    def test_near_amount_flagged(self):
        r = M.match([self.B(1, "18:26", 3782)], [self.S("18:25", 3728)])
        self.assertEqual(len(r["near"]), 1)
        self.assertEqual(len(r["matched"]), 0)

    def test_two_slips_one_bill(self):
        r = M.match([self.B(1, "22:00", 1000)], [self.S("21:55", 600), self.S("21:56", 400)])
        self.assertEqual(len(r["multi"]), 1)
        self.assertFalse(r["missing"])


class TestRealDec2026(unittest.TestCase):
    """ข้อมูลจริง — ยอดพร้อมเพย์รวมต้องตรง Easy POS · ทุกบิลต้องลงช่องใดช่องหนึ่ง ไม่หาย ไม่ซ้ำ"""

    @classmethod
    def setUpClass(cls):
        cls.bills, cls.slips = load_fixture()

    def test_pp_totals_match_easypos(self):
        tot = {d: sum(b["pp"] for b in bs) for d, bs in self.bills.items()}
        self.assertEqual(tot["2026-12-13"], 32969)
        self.assertEqual(tot["2026-12-14"], 51748)
        self.assertEqual(tot["2026-12-17"], 122601)

    def test_every_bill_and_slip_accounted_once(self):
        for d, bs in self.bills.items():
            r = M.match(bs, self.slips.get(d, []))
            seen = [b["no"] for b, _ in r["matched"] + r["near"]] + [b["no"] for x in r["multi"] for b in x[0]] \
                + [b["no"] for b in r["missing"]]
            self.assertCountEqual(seen, [b["no"] for b in bs], d)
            n_s = len(r["matched"]) + len(r["near"]) + sum(len(x[1]) for x in r["multi"]) + len(r["extra"])
            self.assertEqual(n_s, len(self.slips.get(d, [])), d)

    def test_known_cases(self):
        r = M.match(self.bills["2026-12-14"], self.slips["2026-12-14"])
        near = {(b["pp"], s["amount"]) for b, s in r["near"]}
        self.assertIn((3782, 3728), near)   # เลขสลับหลัก (บอทอ่านผิด หรือลูกค้าโอนผิด)
        self.assertIn((1659, 1660), near)
        r = M.match(self.bills["2026-12-17"], self.slips["2026-12-17"])
        self.assertIn("171226061", [b["no"] for b in r["missing"]])   # A18 80,000 ไม่มีสลิป

    def test_report_text(self):
        r = M.match(self.bills["2026-12-18"], self.slips["2026-12-18"])
        txt = M.build_report("2026-12-18", r)
        self.assertIn("เช็คสลิปพร้อมเพย์ 18/12", txt)
        self.assertIn("ยังไม่มีสลิป", txt)
        self.assertLess(len(txt), 4900)


# ── ตัวแก้วันที่จากเลขอ้างอิง (app.resolve_slip_datetime เรียกใช้) ──
class TestRefDateFix(unittest.TestCase):
    T = date(2026, 12, 19)

    def test_ref_formats(self):
        self.assertEqual(M.ref_date("202612196XU58HN3HIZ568DUN", self.T), date(2026, 12, 19))
        self.assertEqual(M.ref_date("016353230321ATF09128", self.T), date(2026, 12, 19))
        self.assertEqual(M.ref_date("261219185349755328", self.T), date(2026, 12, 19))
        self.assertEqual(M.ref_date("C26121963532012855329", self.T), date(2026, 12, 19))
        self.assertIsNone(M.ref_date("A8AED08D4170A4FE0", self.T))
        self.assertIsNone(M.ref_date("EMPKB000001944107005", self.T))

    def test_month_misread_fixed(self):
        self.assertEqual(M.fix_dt_by_ref("2026-10-19T22:23:00", "202612196XU58HN3HIZ568DUN", self.T),
                         "2026-12-19T22:23:00")
        self.assertEqual(M.fix_dt_by_ref("2026-10-19T23:03:00", "016353230321ATF09128", self.T),
                         "2026-12-19T23:03:00")

    def test_old_slip_not_whitewashed(self):
        # สลิปเก่าจริง: เลขอ้างอิงก็เก่า → ไม่แก้ (ให้ตัวจับสลิปเก่า/ซ้ำทำงานต่อ)
        self.assertEqual(M.fix_dt_by_ref("2026-10-19T22:23:00", "202610196XU58HN3HIZ568DUN", self.T),
                         "2026-10-19T22:23:00")

    def test_correct_date_untouched(self):
        self.assertEqual(M.fix_dt_by_ref("2026-12-18T23:50:00", "016353001940ATF02711", self.T),
                         "2026-12-18T23:50:00")
        self.assertIsNone(M.fix_dt_by_ref(None, "016353001940ATF02711", self.T))


class TestSlipCheckDefaultDay(unittest.TestCase):
    def test_default_day(self):
        self.assertEqual(M.default_day(datetime(2026, 12, 20, 11, 0)), "2026-12-19")
        self.assertEqual(M.default_day(datetime(2026, 12, 20, 23, 0)), "2026-12-20")
        self.assertEqual(M.default_day(datetime(2026, 12, 21, 1, 0)), "2026-12-20")


if __name__ == "__main__":
    unittest.main()
