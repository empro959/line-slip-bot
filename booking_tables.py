"""ถอดเลขโต๊ะ/โซน/เบอร์โทร จากข้อความจองที่คนพิมพ์ (ฟังก์ชันล้วน ไม่แตะ DB/LINE)

กติกาที่เจ้าของยืนยัน 29 ธ.ค. 69:
  - ขีดระหว่างเลขโต๊ะ = ทุกโต๊ะในช่วง: 'B11-B16' → B11 B12 B13 B14 B15 B16
    'B10-B15, B11-B16' → B10 ถึง B16 (7 โต๊ะ)
  - S = โซนสวน (S1-S4) · 'ลานจอด' เรียกว่า 'โซนลาน' ทุกที่

🪤 ของเดิม (_resv_table_key) อ่าน 'A1-A4' ได้แค่ A1 กับ A4 → จอง A2 ซ้ำแล้วไม่เตือน
   และ 'บี14' ได้เลข 14 ลอยๆ ไม่มีโซน — โดน 8 จาก 26 รายการจองจริงเดือน ธ.ค. 69
"""
import re

MAX_RANGE = 40          # กันพิมพ์ผิดเป็นช่วงยาวเกินจริง (ทั้งร้านมี ~47 โต๊ะ)

# อ่านออกเสียงไทย → รหัสโซน (ต้องมีเลขตามหลัง หรือมีคำว่า โซน นำ ถึงจะนับ — 'ดี' 'เอ' เป็นคำทั่วไป)
_TH_ZONE = {"บาร์": "BAR", "แอล": "L", "เอส": "S", "สวน": "S", "เอ": "A", "บี": "B", "ซี": "C", "ดี": "D"}
_TH_ALT = "|".join(sorted(_TH_ZONE, key=len, reverse=True))
_TH_BEFORE_NUM = re.compile(rf"({_TH_ALT})\s*(?=\d)")
_TH_AFTER_ZONE = re.compile(rf"(โซน\s*)({_TH_ALT})(?![ก-๙])")

_TOKEN = re.compile(r"(?:(?<![A-Za-z])(BAR|[A-Z])\s*)?(?<!\d)(\d{1,2})(?!\d)", re.I)
_ZONE = re.compile(r"โซน\s*(BAR|[A-Z])(?![A-Za-z])", re.I)
_RANGE_SEP = re.compile(r"^\s*(?:-|–|—|~|ถึง|to)\s*(?:โซน|โต๊ะ)?\s*$", re.I)

_PHONE = re.compile(r"(?<![\d])(?:\+?66[-\s]?|0)(\d(?:[-\s]?\d){7,8})(?!\d)")

AREAS = (("โซนลาน", re.compile(r"ลาน")), ("ห้องแอร์", re.compile(r"ห้อง\s*แอร์|แอร์")),
         ("โซนสวน", re.compile(r"สวน")), ("โซนนอก", re.compile(r"นอก")))


def tidy_place(s):
    """ข้อความช่องโต๊ะ/โซนที่จะโชว์และเก็บ: 'ลานจอด(รถ)' → 'โซนลาน'"""
    if not s:
        return s
    return re.sub(r"(?:โซน\s*)?ลาน\s*จอด(?:รถ)?", "โซนลาน", str(s))


def latin_zones(s):
    """'บี14' → 'B14' · 'บาร์1' → 'BAR1' (แตะเฉพาะที่เป็นรหัสโซนแน่ๆ)"""
    t = str(s or "")
    t = _TH_AFTER_ZONE.sub(lambda m: m.group(1) + _TH_ZONE[m.group(2)] + " ", t)
    return _TH_BEFORE_NUM.sub(lambda m: _TH_ZONE[m.group(1)], t)


def _code(zone, n):
    return f"{'Bar' if zone == 'BAR' else zone}{n}" if zone else str(n)


def parse_tables(s) -> list:
    """รหัสโต๊ะทั้งหมด เรียงตามที่พิมพ์ ไม่ซ้ำ — ไม่มีเลข = [] (เช่น 'ห้องแอร์')"""
    t = latin_zones(s)
    toks = list(_TOKEN.finditer(t))
    if not toks:
        return []
    zm = _ZONE.search(t)
    first = next((m.group(1).upper() for m in toks if m.group(1)), "")
    default = first if first else (zm.group(1).upper() if zm else "")
    out, prev = [], None                     # prev = (zone, n, end)
    zone = default
    for m in toks:
        if m.group(1):
            zone = m.group(1).upper()
        else:
            # 'โซน C โต๊ะ 2, โซน D โต๊ะ 3' — เลขที่ไม่มีตัวอักษรติด ใช้โซนที่พูดถึงล่าสุดก่อนหน้า
            zs = [z for z in _ZONE.finditer(t, 0, m.start())]
            if zs and (prev is None or zs[-1].start() >= prev[2]):
                zone = zs[-1].group(1).upper()
        n = int(m.group(2))
        if prev and prev[0] == zone and _RANGE_SEP.match(t[prev[2]:m.start()]) and abs(n - prev[1]) <= MAX_RANGE:
            a, b = sorted((prev[1], n))
            nums = range(a, b + 1)
        else:
            nums = (n,)
        for k in nums:
            c = _code(zone, k)
            if c not in out:
                out.append(c)
        prev = (zone, n, m.end())
    return out


def table_key(s) -> str:
    """ชุดรหัสโต๊ะที่เทียบกันได้ ไม่ขึ้นกับวิธีพิมพ์ — ไม่มีเลขโต๊ะ → ข้อความที่ถอดคำนำหน้าแล้ว"""
    codes = parse_tables(s)
    if codes:
        return ",".join(sorted(codes))
    t = area_of(s) or str(s or "")
    return re.sub(r"โซน|โต๊ะ|\s+", "", t).lower()


def area_of(s) -> str:
    """โซนที่ไม่มีเลขโต๊ะ ('ห้องแอร์' · 'ลานจอด' → 'โซนลาน' · 'โซน A' → 'A') ไม่รู้ = ''"""
    if parse_tables(s):
        return ""
    t = latin_zones(s)
    for name, pat in AREAS:
        if pat.search(str(s or "")):
            return name
    m = _ZONE.search(t)
    return _code(m.group(1).upper(), "") if m else ""


def find_phone(text) -> str:
    """เบอร์โทรไทยในข้อความ → '0826062980' · ไม่เจอ = ''"""
    for m in _PHONE.finditer(str(text or "")):
        d = "0" + re.sub(r"\D", "", m.group(1))
        if len(d) == 10 and d[1] in "689" or len(d) == 9 and d[1] in "23457":
            return d
    return ""
