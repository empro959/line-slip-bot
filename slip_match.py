"""จับคู่ 'บิลพร้อมเพย์ใน Easy POS' กับ 'สลิปที่บอทรับไว้' — หาบิลที่ยังไม่มีสลิป ให้พนักงานตามได้ทัน

ทำไมต้องมี (ธ.ค. 69): ยอดสลิปในบอทต่ำกว่ายอดพร้อมเพย์ของ Easy POS ทุกวัน (เหลือ 18–77%) และไม่มีวันไหนเกิน
→ ส่วนใหญ่คือสลิปไม่ถูกส่งเข้ากลุ่ม ไม่ใช่บอทอ่านผิด · ยอดรวมบอกไม่ได้ว่า 'ใบไหน' หาย ต้องจับคู่รายบิล

กติกา (เรียบง่ายตั้งใจ — โค้ดล้วน ไม่มี I/O ไม่มี AI · เทสได้ทันที):
  • วันทำการ = ตี 3 ถึงตี 3 ตาม Easy POS (biz_date) — สลิปที่โอนหลังเที่ยงคืนก่อนตี 3 นับเป็นของวันก่อน
  • เวลาบนสลิปเชื่อได้ไม่เต็มร้อย (เคยอ่านเดือนผิด / ชั่วโมงผิด 12 ชม. / 00:00 = ไม่รู้เวลา)
    → ใช้ยอดเงินเป็นหลัก เวลาเป็นแค่ตัวตัดสินเมื่อยอดซ้ำ
  • 1 สลิป ใช้ได้กับ 1 บิลเท่านั้น
ลำดับ: ยอดตรง → ยอดเกือบตรง (ให้คนดูด้วยตา) → 2 สลิปรวมเป็น 1 บิล / 1 สลิปจ่าย 2 บิล → ที่เหลือ = ไม่มีสลิป
"""
import re
from datetime import date, datetime, timedelta

CUTOFF_HOUR = 3            # Easy POS ตัดวันตอนตี 3
UNKNOWN_COST = 600         # สลิปไม่รู้เวลา = ถือว่าห่าง 10 ชม. (แพ้ใบที่รู้เวลาเสมอ แต่ยังจับคู่ได้)
MAX_GAP_MIN = 240          # ยอดตรงแต่เวลาห่างเกิน 4 ชม. (ทั้งคู่รู้เวลา) = ไม่ใช่ใบเดียวกัน
NEAR_GAP_MIN = 30          # ยอดเกือบตรง ต้องเวลาใกล้กันจริง
PAIR_GAP_MIN = 60          # 2 สลิป/2 บิล ต้องอยู่ช่วงเดียวกัน


def _dt(s):
    if not s:
        return None
    s = str(s).strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(s[:19] if len(s) >= 19 else s, fmt)
        except ValueError:
            pass
    return None


def biz_day_of(dt: datetime) -> str:
    return (dt - timedelta(hours=CUTOFF_HOUR)).date().isoformat()


def slip_time(slip_date: str, slip_datetime):
    """เวลาบนสลิปที่ 'เชื่อได้' หรือ None — ใช้เฉพาะเมื่อวันที่บนสลิปตรงกับวันที่รับ (หรือวันก่อน)
    เวลา 00:00:00 เป๊ะ = บอทไม่รู้เวลา (อ่านได้แต่วันที่)"""
    d = _dt(slip_datetime)
    if not d or not slip_date:
        return None
    if d.hour == 0 and d.minute == 0 and d.second == 0:
        return None
    rec = datetime.fromisoformat(slip_date[:10]).date()
    if d.date() in (rec, rec - timedelta(days=1)):
        return d
    # เคสจริง ธ.ค. 69: บอทอ่านเดือนผิด (19 ธ.ค. → 19 ต.ค.) แต่วันที่กับเวลาถูก
    # → วันที่ (เลขวัน) ตรงกับวันที่รับสลิป = เชื่อเวลาได้ ใช้วันที่รับแทน
    if d.day == rec.day:
        return datetime(rec.year, rec.month, rec.day, d.hour, d.minute, d.second)
    return None


def slip_biz_day(slip_date: str, slip_datetime) -> str:
    t = slip_time(slip_date, slip_datetime)
    return biz_day_of(t) if t else slip_date[:10]


def _gap(a, b):
    """นาทีห่างกัน เผื่อบอทอ่านชั่วโมงผิด 12 ชม. (เคยเจอ 20:50 → 08:50) · ไม่รู้เวลา = UNKNOWN_COST"""
    if a is None or b is None:
        return None
    m = abs((a - b).total_seconds()) / 60
    return min(m, abs(m - 720))


def _near(a: float, b: float) -> bool:
    """ยอดเกือบตรง: ต่างไม่เกิน 1% (ปัดเศษ/ทิป) หรือเลขชุดเดียวกันสลับหลัก (3728 ↔ 3782)"""
    if a == b:
        return False
    if abs(a - b) <= max(2.0, 0.01 * max(a, b)):
        return True
    sa, sb = f"{a:.0f}", f"{b:.0f}"
    return len(sa) == len(sb) and sorted(sa) == sorted(sb)


def match(bills, slips):
    """bills: [{no, time 'YYYY-MM-DD HH:MM', table, pp (ยอดส่วนพร้อมเพย์), net}]
    slips: [{id, time (datetime|None — ผ่าน slip_time แล้ว), amount, account, sender}]
    คืน dict: matched / near / multi / missing (บิลไม่มีสลิป) / extra (สลิปไม่มีบิล)"""
    B = [dict(b, _t=_dt(b["time"])) for b in bills if float(b.get("pp") or 0) > 0]
    S = [dict(s) for s in slips if float(s.get("amount") or 0) > 0]
    used_b, used_s = set(), set()
    out = {"matched": [], "near": [], "multi": [], "missing": [], "extra": []}

    # 1) ยอดตรง (ส่วนพร้อมเพย์ หรือยอดเต็มบิล เผื่อแคชเชียร์ลงวิธีจ่ายผสมแต่ลูกค้าโอนทั้งก้อน)
    cand = []
    for i, b in enumerate(B):
        targets = {round(float(b["pp"]), 2), round(float(b.get("net") or b["pp"]), 2)}
        for j, s in enumerate(S):
            if round(float(s["amount"]), 2) not in targets:
                continue
            g = _gap(b["_t"], s.get("time"))
            if g is not None and g > MAX_GAP_MIN:
                continue
            cand.append((UNKNOWN_COST if g is None else g, i, j))
    for _, i, j in sorted(cand):
        if i in used_b or j in used_s:
            continue
        used_b.add(i); used_s.add(j)
        out["matched"].append((B[i], S[j]))

    # 2) ยอดเกือบตรง — ต้องรู้เวลาทั้งคู่และใกล้กัน (ไม่งั้นจับมั่ว)
    cand = []
    for i, b in enumerate(B):
        if i in used_b:
            continue
        for j, s in enumerate(S):
            if j in used_s:
                continue
            g = _gap(b["_t"], s.get("time"))
            if g is None or g > NEAR_GAP_MIN or not _near(float(b["pp"]), float(s["amount"])):
                continue
            cand.append((g, i, j))
    for _, i, j in sorted(cand):
        if i in used_b or j in used_s:
            continue
        used_b.add(i); used_s.add(j)
        out["near"].append((B[i], S[j]))

    # 3a) 2 สลิปรวมเป็น 1 บิล (เพื่อนหารกัน)
    for i, b in enumerate(B):
        if i in used_b:
            continue
        free = [j for j in range(len(S)) if j not in used_s]
        hit = None
        for x in range(len(free)):
            for y in range(x + 1, len(free)):
                sj, sk = S[free[x]], S[free[y]]
                if round(float(sj["amount"]) + float(sk["amount"]), 2) != round(float(b["pp"]), 2):
                    continue
                gs = [_gap(b["_t"], s.get("time")) for s in (sj, sk)]
                if any(g is not None and g > PAIR_GAP_MIN for g in gs):
                    continue
                hit = (free[x], free[y]); break
            if hit:
                break
        if hit:
            used_b.add(i); used_s.update(hit)
            out["multi"].append(([B[i]], [S[k] for k in hit]))

    # 3b) 1 สลิปจ่าย 2 บิล (โต๊ะเดียวแยกบิล / จ่ายแทนกัน)
    for j, s in enumerate(S):
        if j in used_s:
            continue
        free = [i for i in range(len(B)) if i not in used_b]
        hit = None
        for x in range(len(free)):
            for y in range(x + 1, len(free)):
                bi, bk = B[free[x]], B[free[y]]
                if round(float(bi["pp"]) + float(bk["pp"]), 2) != round(float(s["amount"]), 2):
                    continue
                gs = [_gap(b["_t"], s.get("time")) for b in (bi, bk)]
                if any(g is not None and g > PAIR_GAP_MIN for g in gs):
                    continue
                if _gap(bi["_t"], bk["_t"]) > PAIR_GAP_MIN:
                    continue
                hit = (free[x], free[y]); break
            if hit:
                break
        if hit:
            used_s.add(j); used_b.update(hit)
            out["multi"].append(([B[k] for k in hit], [s]))

    out["missing"] = [b for i, b in enumerate(B) if i not in used_b]
    out["extra"] = [s for j, s in enumerate(S) if j not in used_s]
    return out


def _hm(b):
    return str(b["time"])[11:16]


def _baht(x):
    x = float(x)
    return f"{x:,.0f}" if x == int(x) else f"{x:,.2f}"


def build_report(biz_date: str, res: dict, max_lines: int = 25) -> str:
    """ข้อความเข้า LINE — สั้น อ่านบนมือถือ: หัว → บิลไม่มีสลิป (ให้ตาม) → ยอดไม่ตรง → สลิปไม่มีบิล"""
    n_b = len(res["matched"]) + len(res["near"]) + sum(len(x[0]) for x in res["multi"]) + len(res["missing"])
    tot = sum(float(b["pp"]) for b, _ in res["matched"] + res["near"]) \
        + sum(float(b["pp"]) for bs, _ in res["multi"] for b in bs) + sum(float(b["pp"]) for b in res["missing"])
    miss_amt = sum(float(b["pp"]) for b in res["missing"])
    d = datetime.fromisoformat(biz_date)
    L = [f"🧾 เช็คสลิปพร้อมเพย์ {d.day}/{d.month} (ตี 3 ถึงตี 3)",
         f"บิลพร้อมเพย์ {n_b} ใบ {_baht(tot)} บ. · มีสลิป {n_b - len(res['missing'])} ใบ"]
    if not res["missing"]:
        L.append("✅ ครบทุกบิล")
    else:
        L.append(f"\n❗ ยังไม่มีสลิป {len(res['missing'])} ใบ รวม {_baht(miss_amt)} บ.")
        for k, b in enumerate(sorted(res["missing"], key=lambda b: b["time"])[:max_lines], 1):
            L.append(f"{k}) {_hm(b)} โต๊ะ {b.get('table') or '-'} {_baht(b['pp'])} บ. (บิล {b['no']})")
        if len(res["missing"]) > max_lines:
            L.append(f"…และอีก {len(res['missing']) - max_lines} ใบ")
    if res["near"]:
        L.append(f"\n⚠️ ยอดสลิปไม่ตรงบิล {len(res['near'])} ใบ (ดูสลิปจริงอีกที)")
        for b, s in res["near"]:
            L.append(f"- {_hm(b)} โต๊ะ {b.get('table') or '-'} บิล {_baht(b['pp'])} / สลิป {_baht(s['amount'])}")
    if res["extra"]:
        L.append(f"\n📎 สลิปที่หาบิลไม่เจอ {len(res['extra'])} ใบ "
                 f"รวม {_baht(sum(float(s['amount']) for s in res['extra']))} บ.")
        for s in res["extra"][:10]:
            t = s.get("time")
            L.append(f"- {t.strftime('%H:%M') if t else '--:--'} {_baht(s['amount'])} บ. {s.get('sender') or ''}".rstrip())
    if res["missing"]:
        L.append("\n👉 เจอสลิปของบิลข้างบน ส่งเข้ากลุ่มนี้ได้เลย · พิมพ์ 'เช็คสลิป' ให้บอทเช็คใหม่")
    return "\n".join(L)


def default_day(now: datetime) -> str:
    """'เช็คสลิป' เฉยๆ: ก่อนบ่าย 3 = เมื่อคืน · หลังบ่าย 3 = รอบที่กำลังขายอยู่"""
    return (now - timedelta(hours=15)).date().isoformat()


# ── วันที่จากเลขอ้างอิงสลิป (ใช้แก้ตอนบอทอ่านเดือนผิด — เรียกจาก app.resolve_slip_datetime) ──
def ref_date(ref, today=None):
    """วันที่ที่ธนาคารฝังไว้ในเลขอ้างอิง (หลักฐานจากสลิปเอง ไม่ใช่การเดา) · แกะไม่ออก = None
      • YYYYMMDD… (พร้อมเพย์/กรุงเทพ/SCB ฯลฯ: 20261219…)
      • 0xx + วันที่ของปี 3 หลัก + HHMM (กสิกร/MAKE: 016353… = วันที่ 353 ของปี)
      • YYMMDD… (ttb 261219…) · C+YYMMDD (กรุงไทย C261219…)"""
    r = re.sub(r"\s", "", str(ref or ""))
    today = today or date.today()
    try:
        m = re.match(r"^(20\d{2})(\d{2})(\d{2})", r)
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.match(r"^0\d{2}(\d{3})([01]\d|2[0-3])[0-5]\d", r)
        if m and 1 <= int(m.group(1)) <= 366:
            cands = [date(y, 1, 1) + timedelta(days=int(m.group(1)) - 1) for y in (today.year - 1, today.year)]
            return min(cands, key=lambda d: abs((d - today).days))
        m = re.match(r"^C?(\d{2})(\d{2})(\d{2})\d{6}", r)
        if m:
            return date(2000 + int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return None


def fix_dt_by_ref(dt_iso, ref, today=None):
    """🪤 เคสจริง 17–19 ธ.ค. 69: สลิปพิมพ์ ธ.ค. แต่ AI อ่านเป็น ก.ย./ต.ค. (ยังอยู่ในกรอบ 120 วัน → ผ่านตาข่ายเงียบ)
    กติกา: เลขอ้างอิงบอกวันที่ 'วันนี้ ±1 วัน' แต่วันที่ที่อ่านได้ห่างเกิน 1 วัน → ใช้วันที่จากเลขอ้างอิง (คงเวลาเดิม)
    ไม่ช่วยกลบสลิปเก่า: สลิปเก่าจริง เลขอ้างอิงก็เก่า → ไม่เข้าเงื่อนไข ไม่แก้"""
    if not dt_iso:
        return dt_iso
    today = today or date.today()
    rd = ref_date(ref, today)
    if not rd or abs((rd - today).days) > 1:
        return dt_iso
    try:
        cur = date.fromisoformat(str(dt_iso)[:10])
    except ValueError:
        return dt_iso
    if abs((cur - rd).days) <= 1:
        return dt_iso
    fixed = rd.isoformat() + str(dt_iso)[10:]
    return fixed
