import os
import re
import json
import hmac
import hashlib
import difflib
import itertools
import base64
import uuid
import requests
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError, LineBotApiError
from linebot.models import (
    MessageEvent, ImageMessage, TextMessage, TextSendMessage,
    PostbackEvent, TemplateSendMessage, ButtonsTemplate, PostbackAction,
    LeaveEvent, JoinEvent, UnsendEvent, FlexSendMessage,
)
from google import genai
from google.genai import types

import booking_customer
import booking_staff
import booking_sync
import booking_tables

app = Flask(__name__)

LINE_TOKEN        = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
LINE_SECRET       = os.environ.get("LINE_CHANNEL_SECRET")
GEMINI_API_KEY    = os.environ.get("GEMINI_API_KEY")
# เจ้าของ 1 คนหรือหลายคนก็ได้ — ใส่หลายรหัสคั่นด้วยคอมมา (เช่น "U111...,U222...")
ADMIN_USER_IDS    = [u.strip() for u in os.environ.get("LINE_ADMIN_USER_ID", "").replace("\n", ",").split(",") if u.strip()]
ADMIN_USER_ID     = ADMIN_USER_IDS[0] if ADMIN_USER_IDS else ""   # ตัวแรก = ใช้กับแจ้งเตือนระบบ (mem/error) พอ
PROMPTPAY_API_KEY = os.environ.get("PROMPTPAY_API_KEY", "")
# กลุ่มที่ให้ "เช็คสลิป + เตือน + ส่งรายงาน" เท่านั้น (คั่นด้วยคอมมา) — เว้นว่าง = ทุกกลุ่ม
SLIP_GROUPS       = [g.strip() for g in os.environ.get("SLIP_GROUPS", "").split(",") if g.strip()]
# กลุ่มที่ "เปิดรับจองโต๊ะ" (คั่นด้วยคอมมา) — จองวันนี้ การ์ด+ปุ่มขึ้นในกลุ่มนั้น / เว้นว่าง = ปิด
RESV_GROUPS       = [g.strip() for g in os.environ.get("RESV_GROUPS", "").split(",") if g.strip()]
# กลุ่มที่ "ปิดการจองโต๊ะ" — ไม่ยุ่งกับการจองเลย (ทั้งจองวันนี้และล่วงหน้า) เช่นกลุ่ม the riches
RESV_EXCLUDE_GROUPS = [g.strip() for g in os.environ.get("RESV_EXCLUDE_GROUPS", "").split(",") if g.strip()]
# แผน B: กลุ่มที่ "เด้งข้อมูลจอง (ไม่มีปุ่ม) ให้รับรู้" เช่น บาร์น้ำ, sound — คอนเฟิร์มยังทำที่กลุ่มรับจอง (นับสลิป) ที่เดียว
# ตั้งไว้ = เปิดโหมดแผน B: จองทุกใบคอนเฟิร์มที่กลุ่มเดิม + เด้งสำเนาข้อมูลไปกลุ่มพวกนี้ (push ผ่าน OA ของกลุ่มนั้น)
RESV_INFO_GROUPS  = [g.strip() for g in os.environ.get("RESV_INFO_GROUPS", "").split(",") if g.strip()]
# กลุ่มที่ "ให้บอทเมินทั้งหมด" — ไม่ทำอะไรเลย (ไม่เช็คสลิป/ไม่จอง/ไม่ตอบคำสั่ง/ไม่ส่งรายงาน-เตือน) เช่นกลุ่มที่เลิกใช้แล้ว
IGNORE_GROUPS     = [g.strip() for g in os.environ.get("IGNORE_GROUPS", "").split(",") if g.strip()]
# กลุ่ม "บัญชีเจ้าหนี้การค้า" (เช่น ดวงใจการสุรา) — ในกลุ่มนี้ บอทไม่ทำระบบสลิป/จองปกติ แต่ทำบัญชีหนี้แทน
# รูปบิล=เพิ่มหนี้, สลิปโอน=ลดหนี้, สรุปยอดค้างอัตโนมัติ; ตั้ง id กลุ่มด้วยคำสั่ง groupid
PAYABLE_GROUPS    = [g.strip() for g in os.environ.get("PAYABLE_GROUPS", "").split(",") if g.strip()]
PAYABLE_VENDOR    = os.environ.get("PAYABLE_VENDOR", "ดวงใจการสุรา")   # ชื่อเจ้าหนี้ (โชว์ในรายงาน)
# คีย์เวิร์ดบัญชีผู้รับของเจ้าหนี้ (ชื่อ/พร้อมเพย์/เลขบัญชีดวงใจ) — คั่นด้วยคอมมา
# ตั้งไว้ = สลิปจ่ายจะถูก 'นับลดหนี้เฉพาะเมื่อปลายทางตรงกับดวงใจ' (กันสลิปจ่ายเจ้าอื่นหลุดนับผิด)
# เว้นว่าง = ไม่เช็ค (นับทุกสลิปเหมือนเดิม)
PAYABLE_PAYEE_KEYWORDS = [k.strip() for k in os.environ.get("PAYABLE_PAYEE_KEYWORDS", "").split(",") if k.strip()]
PAYABLE_SUMMARY_HOUR = int(os.environ.get("PAYABLE_SUMMARY_HOUR", "1"))  # ส่งสรุปหนี้รายวันหลังกี่โมง (ดีฟอลต์ ตี1)
# รับวันที่ที่ AI อ่านจากบิล/สลิป(รูป) เฉพาะที่ไม่เก่าเกินกี่วัน (กันอ่านปีเพี้ยน/มั่ว) — ยอดค้างจริงเก่าได้ จึงตั้งกว้าง; เกินช่วงนี้หรืออนาคต→ใช้วันที่ส่ง
PAYABLE_DATE_MAX_DAYS = int(os.environ.get("PAYABLE_DATE_MAX_DAYS", "90"))
# บิลของดวงใจส่งของทุกวัน ร้านถ่ายรูปบิลวันเดียวกับที่ของมาถึง → วันบนบิลควรใกล้วันที่ส่งรูป
# ห่างเกินนี้ = น่าสงสัยว่า AI อ่านวันผิด (ไม่ใช่ผิดแน่ๆ — ส่งบิลเก่าย้อนหลังก็มี) → ตรวจซ้ำ + เตือน
PAYABLE_DATE_NEAR_DAYS = int(os.environ.get("PAYABLE_DATE_NEAR_DAYS", "7"))
# บัญชีหนี้แบบ "บัญชีเดียว 2 กลุ่ม" (mirror) — รูปแบบ "primary:mirror,primary2:mirror2"
#   primary = กลุ่มส่งบิล/สลิป (เงียบ ไม่ตอบในกลุ่ม) + เป็นที่เก็บข้อมูลจริง
#   mirror  = กลุ่มที่บอทเด้งผล/ดูยอด/สรุป (ใช้ข้อมูลชุดเดียวกับ primary)
PAYABLE_MIRROR      = {}        # primary -> mirror
_PAYABLE_PRIMARY_OF = {}        # mirror  -> primary
for _pair in os.environ.get("PAYABLE_MIRROR", "").split(","):
    _pair = _pair.strip()
    if ":" in _pair:
        _p, _m = (x.strip() for x in _pair.split(":", 1))
        if _p and _m and _p != _m:
            PAYABLE_MIRROR[_p] = _m
            _PAYABLE_PRIMARY_OF[_m] = _p
# กลุ่ม "บาร์น้ำ+จองโต๊ะล่วงหน้า" — จองล่วงหน้าจากกลุ่มไหนก็ตามจะส่งการ์ด+ปุ่มมาที่นี่ (ดู id ด้วยคำสั่ง groupid)
BAR_GROUP_ID      = os.environ.get("BAR_GROUP_ID", "")
# กลุ่ม "staff" — จองวันนี้จากกลุ่มไหนก็ตามส่งการ์ด+ปุ่มมาที่นี่ให้ staff คอนเฟิร์ม + เป็นปลายทางสรุปจองรายวัน
# ดีฟอลต์ = กลุ่มส่งสลิป (SLIP_GROUPS[0]) เพราะเจ้าของยืนยันว่า staff = กลุ่มเดียวกับกลุ่มส่งสลิป
STAFF_GROUP_ID    = os.environ.get("STAFF_GROUP_ID", "") or (SLIP_GROUPS[0] if SLIP_GROUPS else "")
# กลุ่ม "เทียบยอด POS ↔ จดมือ" — บอทอ่านรูป 'สมุดจดมือรายวัน' ในกลุ่มนี้อัตโนมัติ (Gemini แยกเองว่าเป็นสมุด ไม่ใช่สลิป/ใบ POS)
RECON_GROUPS = [g.strip() for g in os.environ.get("RECON_GROUPS", "").split(",") if g.strip()]
SYNC_URL = os.environ.get("SYNC_URL", "").strip()          # ลิงก์ Apps Script /exec (ตัวเดียวกับ dashboard) — ดึงยอด POS มาเทียบ
# ส่งต่อ event ดิบจาก LINE ให้ระบบอื่นที่ใช้ OA เดียวกัน (เช่น ระบบคอนเทนต์) — คั่นด้วยจุลภาค
# ทำไมต้องมี: OA มี webhook ได้ URL เดียว · เดิมใช้ Apps Script bridge เป็นทางเข้าแล้วกระจายต่อ
# แต่บอทร้านจึงไปฝากชีวิตไว้กับสคริปต์ของอีกห้อง (bridge พังทีร้านดับ) · ทางนี้ให้ Render เป็นทางเข้า
# (อุ่นเครื่องอยู่แล้ว ไม่มี cold start) แล้ว forward ต่อแบบ fire-and-forget ไม่มีทางทำให้บอทช้าหรือพัง
WEBHOOK_FORWARD_URLS = [u.strip() for u in os.environ.get("WEBHOOK_FORWARD_URLS", "").split(",") if u.strip()]
# ปลายทางอาจเป็น Apps Script ซึ่ง cold start ได้หลายวินาที — ให้เวลาพอสมควร
# (ยิงใน thread แยกอยู่แล้ว รอนานไม่กระทบการตอบ LINE)
WEBHOOK_FORWARD_TIMEOUT = float(os.environ.get("WEBHOOK_FORWARD_TIMEOUT", "10"))
# "สัญญาณชีพขาเข้า" — ยิง event เปล่าผ่านเส้นทาง fan-out เดิมวันละครั้ง (ดีฟอลต์ 00:00)
# ทำไมต้องมี (ห้องคอนเทนต์ 13/10/69): ขาเข้าคือ "คนพิมพ์" ไม่ใช่เครื่อง — เงียบ 3–4 วันเป็นเรื่องปกติ
# (อ./พฤ. ร้านเงียบ) ปลายทางจึงตั้งเตือน "ขาเข้าเงียบเกิน 24 ชม." ไม่ได้ เพราะจะร้องเกือบทุกสัปดาห์
# ทั้งที่ไม่มีอะไรเสีย → สามเดือนก็ไม่มีใครเชื่อ ซึ่งแย่กว่าไม่มีสัญญาณ (นึกว่ามีคนเฝ้าอยู่)
# มี canary วันละครั้ง = ขาเข้าไม่มีทางเงียบเกิน 24 ชม. โดยธรรมชาติ → เตือนที่ 25 ชม. ไม่ false alarm
INBOUND_CANARY_HOUR = int(os.environ.get("INBOUND_CANARY_HOUR", "0"))
RECON_MIN_DIFF = float(os.environ.get("RECON_MIN_DIFF", "1"))  # ต่างเกินกี่บาทถึงเตือน (กัน rounding)
# วันที่ในสมุดย้อนหลังเกินกี่วัน ถึงติดธง 'อาจอ่านเลขเดือนผิด' ในข้อความเตือน
RECON_OLD_WARN_DAYS = int(os.environ.get("RECON_OLD_WARN_DAYS", "7"))
# ยอดรับรวมที่อ่านจากสมุด เกินยอดขายทั้งวันได้ไม่เกินกี่เท่า — เกินกว่านี้ = อ่านผิดแน่ ไม่ใช่เงินไม่ตรง
RECON_SUM_MAX_RATIO = float(os.environ.get("RECON_SUM_MAX_RATIO", "1.10"))
RECON_POS_WAIT  = int(os.environ.get("RECON_POS_WAIT", "900"))  # จดมือมาก่อน POS → เว้นกี่วินาทีค่อยลองดึง POS ใหม่ (15 นาที · ไม่กระทบเงิน แค่ยิง GET ถาม Apps Script)
RECON_MAX_WAIT  = int(os.environ.get("RECON_MAX_WAIT", "10800"))  # รอ POS วันที่ตรงเข้าระบบได้นานสุดกี่วินาที (ดีฟอลต์ 3 ชม. · POS ลงตี1-5) เกินนี้ยังไม่มา = บอก 'ไม่เจอ เทียบไม่ได้' (ไม่เทียบข้ามวัน)
SYNC_TIMEOUT    = int(os.environ.get("SYNC_TIMEOUT", "15"))  # รอ Apps Script กี่วินาที (action=posday payload เล็กมาก 15 วิพอ · สั้นไว้ กันบล็อกเธรดนานตอนพีค)
# (RECON_POS_TRIES เดิมเลิกใช้แล้ว — เปลี่ยนมาเก็บคิวใน DB ให้ตัวเดินตรวจลองใหม่จน POS เข้า ทน worker recycle · env เก่าตั้งไว้ไม่เป็นไร ระบบไม่อ่านแล้ว)
# redirect รายงาน: ส่งรายงานของ "กลุ่มต้นทาง" ไปเข้า "กลุ่มปลายทาง" แทน (เนื้อห้ารายงานยังเป็นของต้นทาง)
# รูปแบบ "ต้นทาง:ปลายทาง,ต้นทาง2:ปลายทาง2" — ครอบทุกรายงาน (สลิป/จอง/หนี้). ตั้งบน Render กัน repo public เห็น group id
REPORT_REDIRECT   = {}
for _pair in os.environ.get("REPORT_REDIRECT", "").split(","):
    _pair = _pair.strip()
    if ":" in _pair:
        _src, _dst = (x.strip() for x in _pair.split(":", 1))
        if _src and _dst:
            REPORT_REDIRECT[_src] = _dst
# คีย์เวิร์ดบัญชีรับเงินของร้าน (ชื่อ ไทย/อังกฤษ + เลขบัญชี/เลขท้าย) คั่นด้วยคอมมา
# ใช้เทียบ "ปลายทาง" บนสลิป ถ้าไม่ตรงสักคำ = เตือนว่าอาจโอนผิดบัญชี (ตั้งบน Render กัน repo public เห็นเลขบัญชี)
PAYEE_KEYWORDS    = [k.strip().lower() for k in os.environ.get("PAYEE_KEYWORDS", "").split(",") if k.strip()]
# แยกบัญชีรับเงิน (ไว้แยกยอดรวมในรายงาน) — รูปแบบ "ป้ายชื่อ:คีย์เวิร์ด,คีย์เวิร์ด;ป้าย2:คีย์A,คีย์B"
# ตั้งบน Render กัน repo public เห็นเลขบัญชี เช่น "ไส้ย่างซอย4:4818,ไส้ย่าง,บริษัท;พิมนภัทร์&สุวัฒน์:6120,พิมนภัทร,สุวัฒน"
PAYEE_ACCOUNTS    = []
for _acc in os.environ.get("PAYEE_ACCOUNTS", "").split(";"):
    if ":" in _acc:
        _label, _kws = _acc.split(":", 1)
        _kwl = [k.strip().lower() for k in _kws.split(",") if k.strip()]
        if _label.strip() and _kwl:
            PAYEE_ACCOUNTS.append((_label.strip(), _kwl))
# อ่านเฉพาะ "รายรับ" (โอนเข้าบัญชีร้านที่ระบุใน PAYEE_ACCOUNTS เท่านั้น) — นอกนั้นไม่บันทึก
# INCOME_ONLY=1 = ทุกกลุ่ม / INCOME_ONLY_GROUPS = เฉพาะกลุ่มที่ระบุ (คั่นคอมมา) เช่นกลุ่ม staff
INCOME_ONLY        = os.environ.get("INCOME_ONLY", "0") == "1"
INCOME_ONLY_GROUPS = [g.strip() for g in os.environ.get("INCOME_ONLY_GROUPS", "").split(",") if g.strip()]
# เตือนในกลุ่มเมื่อบอท "อ่านรูปไม่ออกว่าเป็นสลิป" — ดีฟอลต์ปิด (กันเด้งรกกับรูปทั่วไป/รูปอาหาร); ตั้ง 1 เพื่อเปิด
SLIP_WARN_UNREAD   = os.environ.get("SLIP_WARN_UNREAD", "0") == "1"
# ── ระบบกระทบบิล-สลิป (โอนขาด/เกิน) — เฉพาะ DINING_GROUPS ───────────────────────
# เทียบ "ยอดบิลร้าน (ใบแจ้งรายการ)" กับ "ยอดสลิปที่ลูกค้าโอน": โอนขาด>เกณฑ์ → เตือน, โอนเกิน → สะสมเป็นยอดทริป
# เว้นว่าง = ปิดฟีเจอร์ทั้งหมด (บิลถูกมองเป็น 'ไม่ใช่สลิป' ตามเดิม). ใส่ group id (คั่นคอมมา) เพื่อเปิด — ต้องเป็นกลุ่มใน SLIP_GROUPS ด้วย
DINING_GROUPS      = [g.strip() for g in os.environ.get("DINING_GROUPS", "").split(",") if g.strip()]
DINING_SHORT_BAHT  = float(os.environ.get("DINING_SHORT_BAHT", "1"))  # เตือนเมื่อโอน 'ขาด' ตั้งแต่กี่บาทขึ้นไป (ดีฟอลต์ ≥1)
DINING_MATCH_MIN   = int(os.environ.get("DINING_MATCH_MIN", "45"))    # บิลค้างรอจับคู่สลิปได้นานกี่นาที (เกินนี้=หมดอายุ ไม่จับคู่)
# หน่วงเวลาก่อน 'จับคู่บิล-สลิป' (วินาที) — รอให้บิลที่ส่งไล่ๆ กันถูกอ่านเข้าคิวครบก่อน กันจับคู่สลับลำดับ
# (ยอดสลิป/ตรวจปลอม ยังบันทึก+ตอบทันที ไม่หน่วง; หน่วงเฉพาะการเทียบบิล → เตือนโอนขาดแบบ push)
DINING_MATCH_DELAY = int(os.environ.get("DINING_MATCH_DELAY", "90"))
# เฝ้า memory: ถ้า RSS เกินค่านี้ (MB) บอทจะ DM เตือนแอดมิน (Render Starter ลิมิต 512MB) — กันก่อน OOM/restart
MEM_WARN_MB = float(os.environ.get("MEM_WARN_MB", "430"))
# จองที่ยังไม่คอนเฟิร์ม (ทั้งจองวันนี้และจองล่วงหน้า) จะแจ้งเตือนซ้ำทุก RESV_NAG_INTERVAL_MIN นาที (ทุกช่วงเวลาเท่ากัน)
# ตื๊อได้ไม่เกิน RESV_NAG_MAX_HOURS ชั่วโมงนับจากตอนรับจอง (กันตื๊อไม่จบ) — จองล่วงหน้ายังโผล่ในสรุปรอบเช้าวันงานอีกครั้ง
RESV_NAG_MAX_HOURS   = float(os.environ.get("RESV_NAG_MAX_HOURS", "3"))
RESV_NAG_INTERVAL_MIN = int(os.environ.get("RESV_NAG_INTERVAL_MIN", "30"))
# รายงานจองอัตโนมัติ 2 รอบ/วัน (ส่งครั้งเดียว/วันต่อรอบ ในกรอบ [ชม.นั้น, +3)) — ตั้งชั่วโมง 0-23
RESV_ADVANCE_SUMMARY_HOUR = int(os.environ.get("RESV_ADVANCE_SUMMARY_HOUR", "11"))  # รายงาน 'จองล่วงหน้าที่ถึงวันงานวันนี้' รอบเช้า
RESV_TODAY_SUMMARY_HOUR   = int(os.environ.get("RESV_TODAY_SUMMARY_HOUR", "16"))    # สรุป 'จองในวัน' (จองวันนี้เพื่อวันนี้) รอบบ่าย
# รายงานสรุปจองล่วงหน้า (เข้ากลุ่มบาร์น้ำหลังเที่ยงคืน) — แสดงจองล่วงหน้าที่แจ้งมาภายในกี่วันล่าสุด (ใช้กับจองที่ไม่มีวันที่จริง)
RESV_REPORT_DAYS   = int(os.environ.get("RESV_REPORT_DAYS", "7"))
# ลบข้อมูลเก่าอัตโนมัติ (วันละครั้ง) กัน DB บวม
RESV_KEEP_DAYS     = int(os.environ.get("RESV_KEEP_DAYS", "15"))  # จองที่ผ่านวันมาแล้ว เก็บ 15 วัน
# กรอบ "วันจองที่เป็นไปได้" — จองคือเรื่องอนาคต: ย้อนหลังได้แค่ข้ามคืน ล่วงหน้าได้ไม่เกิน 1 ปี
RESV_PAST_GRACE_DAYS = int(os.environ.get("RESV_PAST_GRACE_DAYS", "1"))   # พิมพ์ '29/8' ตอนดึกของ 30/8 ยังถือว่าปกติ
RESV_AHEAD_MAX_DAYS  = int(os.environ.get("RESV_AHEAD_MAX_DAYS", "365"))  # ไกลกว่านี้ = AI คิดปีเพี้ยน
MISS_KEEP_DAYS     = int(os.environ.get("MISS_KEEP_DAYS", "14"))  # ตัวนับรูปตกหล่น เก็บ 14 วัน
SLIP_KEEP_DAYS     = int(os.environ.get("SLIP_KEEP_DAYS", "60"))  # สลิป เก็บ 60 วัน
# เวลาเปิดร้าน (ชั่วโมง) สำหรับตรวจเวลาจอง — เปิด 11:00 ถึง 00:00 (เที่ยงคืน)
OPEN_HOUR, CLOSE_HOUR = 11, 24
# ช่วง 'เงียบลึก' (ร้านปิดดึก–เช้า ไม่มีงานตามเวลา: nag ดึกจบแล้ว, หลังรายงาน 00:30, ก่อนรายงานจอง 11:00)
# ในช่วงนี้ background loops + /health จะ 'หยุด query DB' → ปล่อยให้ Neon (serverless) หลับ ประหยัด compute (กันชนลิมิต free)
QUIET_START_HOUR = int(os.environ.get("QUIET_START_HOUR", "3"))
QUIET_END_HOUR   = int(os.environ.get("QUIET_END_HOUR", "10"))
RESV_LOOP_SEC    = int(os.environ.get("RESV_LOOP_SEC", "120"))  # รอบเช็คจอง PENDING (nag ทุก 30 นาทีอยู่แล้ว 120s พอ)
TZ                = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Bangkok"))


def _is_report_window() -> bool:
    """อยู่ในกรอบเวลา 'ถึงคิวส่งรายงานสลิป' ไหม (นับจากเวลาที่ตั้ง ไป 45 นาที)

    ทำไมต้องมี: ช่วงเงียบลึกถูกออกแบบให้ 'ไม่แตะงานตามเวลาเลย' (ปล่อย DB หลับ)
    ถ้าเจ้าของเลื่อนเวลารายงานไปอยู่ในช่วงนั้น (เช่น 05:30 เพื่อรอข้อมูล POS)
    รายงานจะไม่มีวันออกจนกว่าจะพ้น 10:00 — เงียบหายโดยไม่มีใครรู้
    จึงเปิดช่องเฉพาะกรอบสั้นๆ นี้ให้ทำงานได้ แม้อยู่ในช่วงเงียบลึก"""
    now = datetime.now(TZ)
    start = now.replace(hour=REPORT_HOUR, minute=REPORT_MIN, second=0, microsecond=0)
    return start <= now < start + timedelta(minutes=45)


def _in_deep_quiet() -> bool:
    """อยู่ช่วง 'เงียบลึก' ไหม — ใช้หยุด poll DB ปล่อย Neon หลับ (ประหยัด compute) เมื่อไม่มีงานตามเวลา"""
    h = datetime.now(TZ).hour
    if QUIET_START_HOUR <= QUIET_END_HOUR:
        return QUIET_START_HOUR <= h < QUIET_END_HOUR
    return h >= QUIET_START_HOUR or h < QUIET_END_HOUR   # เผื่อ window ข้ามเที่ยงคืน

# ── token จาก channel ID + secret (ไม่ต้องเข้า LINE Developers Console) ──────────────
# 🪤 เคสจริง 6 ธ.ค. 69: OA 'ไส้ย่างซอย 4' เปิด Messaging API ไว้ใต้ provider ของคนอื่น
#    → บัญชีร้านเข้าหน้า developers ไม่ได้ (404) = กดออก long-lived token ไม่ได้
#    แต่ OA Manager ยังโชว์ channel ID + secret ให้แอดมิน → ใช้ขอ token เองได้ตามเอกสาร LINE
#    (stateless channel access token: POST /oauth2/v3/token · อายุ 15 นาที · ออกได้ไม่จำกัด)
# ⚖️ ขอใหม่เองก่อนหมดอายุ 2 นาที · ขอไม่ได้ = raise ให้ฝั่งที่เรียก log error ตามปกติ ห้ามเงียบ
#    ไม่ขอตอนบูต — LINE ล่มตอน deploy ต้องไม่ทำให้บอทบูตไม่ขึ้น
LINE_TOKEN_URL = "https://api.line.me/oauth2/v3/token"


class _ChannelTokenSource:
    """ถือ channel ID + secret แล้วคืน token ที่ยังไม่หมดอายุเสมอ (แคชในหน่วยความจำต่อ worker)"""

    def __init__(self, channel_id: str, secret: str, label: str = ""):
        cid = str(channel_id or "").strip()
        if not cid.isdigit():
            raise ValueError(f"channel ID ต้องเป็นตัวเลขล้วน ({label})")
        if not (secret or "").strip():
            raise ValueError(f"ไม่มี channel secret คู่กับ channel ID ({label})")
        self._cid, self._secret, self._label = cid, secret.strip(), label
        self._token, self._exp = "", 0.0
        self._lock = threading.Lock()

    def get(self) -> str:
        now = time.time()
        if self._token and now < self._exp - 120:
            return self._token
        with self._lock:
            if self._token and time.time() < self._exp - 120:
                return self._token
            r = requests.post(LINE_TOKEN_URL, timeout=10, data={
                "grant_type": "client_credentials",
                "client_id": self._cid, "client_secret": self._secret})
            if r.status_code != 200:
                # ห้ามพิมพ์ secret ลง log — บอกแค่ช่องไหน + สถานะ
                raise RuntimeError(f"ขอ token {self._label} ไม่ได้: HTTP {r.status_code} {r.text[:200]}")
            d = r.json()
            tok = d.get("access_token") or ""
            if not tok:
                raise RuntimeError(f"ขอ token {self._label} ได้คำตอบแต่ไม่มี access_token")
            self._token = tok
            self._exp = time.time() + float(d.get("expires_in") or 900)
            print(f"[token] ✅ ได้ token ใหม่ {self._label} อายุ {int(self._exp - time.time())} วิ", flush=True)
            return tok


class _AutoTokenLineBotApi(LineBotApi):
    """LineBotApi ที่ใส่ token สดทุกครั้งที่ยิง — SDK อ่าน self.headers ทุกคำขอ"""

    def __init__(self, source: _ChannelTokenSource, **kw):
        self._src = source
        super().__init__("pending", **kw)

    @property
    def headers(self):
        h = dict(self._hdr)
        h["Authorization"] = "Bearer " + self._src.get()
        return h

    @headers.setter
    def headers(self, value):
        self._hdr = dict(value)


def _make_line_api(n: int):
    """OA ตัวที่ n (1 = หลัก) — token ตรงๆ ก่อน · ไม่มีค่อยใช้ channel ID + secret · ไม่มีทั้งคู่ = None"""
    sfx = "" if n == 1 else f"_{n}"
    tok = (os.environ.get(f"LINE_CHANNEL_ACCESS_TOKEN{sfx}") or "").strip()
    if tok:
        return LineBotApi(tok), None
    cid = (os.environ.get(f"LINE_CHANNEL_ID{sfx}") or "").strip()
    if not cid:
        return None, None
    try:
        src = _ChannelTokenSource(cid, os.environ.get(f"LINE_CHANNEL_SECRET{sfx}") or "", label=f"OA{n}")
    except ValueError as e:
        # env ผิด ต้องไม่ทำให้บอทบูตไม่ขึ้นทั้งตัว — ข้าม OA นี้แต่ร้องให้ดังใน log
        print(f"[token] 🔴 ตั้งค่า OA{n} ไม่ถูก → ข้าม OA นี้: {e}", flush=True)
        return None, None
    print(f"[token] OA{n} ใช้ channel ID + secret ขอ token เอง (ไม่มี LINE_CHANNEL_ACCESS_TOKEN{sfx})", flush=True)
    return _AutoTokenLineBotApi(src), src


line_bot_api, _MAIN_TOKEN_SRC = _make_line_api(1)
if line_bot_api is None:
    line_bot_api = LineBotApi(LINE_TOKEN or "")      # คงพฤติกรรมเดิม (ไม่ตั้งอะไรเลย = ยิงแล้ว 401 ใน log)
handler      = WebhookHandler(LINE_SECRET)


def _main_line_token() -> str:
    """token ของ OA หลัก สำหรับโค้ดที่ใช้ SDK v3 (ต้องส่ง token เป็นสตริง)"""
    return _MAIN_TOKEN_SRC.get() if _MAIN_TOKEN_SRC else (LINE_TOKEN or "")

# แจ้งเตือนเจ้าของ/กลุ่ม management: ส่งผ่าน OA แยกได้ (ตั้ง env LINE_ADMIN_PUSH_TOKEN = access token ของ OA อื่น เช่น OA2)
# ไม่ตั้ง = ใช้ OA เดิม (บอทเช็กสลิป) เหมือนเดิม
_ADMIN_PUSH_TOKEN = os.environ.get("LINE_ADMIN_PUSH_TOKEN", "").strip()
admin_push_api = LineBotApi(_ADMIN_PUSH_TOKEN) if _ADMIN_PUSH_TOKEN else line_bot_api
# ── Failover หลาย LINE OA เพื่อประหยัดค่าโควต้า push ────────────────────────────
# reply ฟรีไม่นับโควต้า (ผูก reply_token) — แต่ push/broadcast กินโควต้าฟรีเดือนละ ~300 ข้อความ/OA
# แนวคิด: ใช้ OA1 (ตัวหลัก รับ event+reply) จนใกล้เต็มโควต้าเดือนนี้ แล้วสลับ push ไป OA2, OA3, ... อัตโนมัติ
#   → ไม่ต้องบีบให้อยู่ใต้ 300 (เดี๋ยวข้อความตกหล่น) และไม่ต้องจ่ายแพ็กเกจเสียเงิน
# OA สำรองต้อง: (1) เชิญเข้าทุกกลุ่มเหมือน OA1 (2) ปิด auto-reply + ปิด webhook (ตัวสำรอง push อย่างเดียว)
# ตั้ง token สำรองใน env: LINE_CHANNEL_ACCESS_TOKEN_2, _3, _4, _5 — ใส่แค่ตัวไหนก็เปิดใช้ตัวนั้นทันที
# โควต้า push ฟรี/เดือน/OA — แผนฟรีของไทย = 300/เดือน (แพ็กเสียเงินสูงกว่านี้ เช่น 15,000)
# 📌 ตั้งแต่ 21 พ.ย. 69 บอทถาม 'เพดานจริง' จาก LINE เอง (_push_limit) — ค่านี้เหลือเป็นแค่
#    ค่าสำรองตอนถาม LINE ไม่ได้ จึงไม่ต้องตามแก้ทุกครั้งที่เปลี่ยนแพ็กอีกแล้ว
# ⚠️ LINE นับ 'push เข้ากลุ่ม' = จำนวนสมาชิกกลุ่ม (ไม่ใช่ 1) — ดู _recipient_count
PUSH_FREE_LIMIT = int(os.environ.get("PUSH_FREE_LIMIT", "300"))
# เวลาส่ง 'รายงานสลิปของเมื่อวาน' — ดีฟอลต์ 00:30 ตามเดิม
# เลื่อนให้ช้ากว่าเวลาที่ข้อมูล POS เข้าระบบ (Apps Script ดึงตี 1–5) แล้วรายงานจะได้เทียบยอดโอนได้
# เช่น ตั้ง REPORT_HOUR=5 REPORT_MIN=30 → รายงานสลิปเป็นตัวสุดท้ายของรอบดึก
REPORT_HOUR = int(os.environ.get("REPORT_HOUR", "0"))
REPORT_MIN  = int(os.environ.get("REPORT_MIN", "30"))
# ก่อนส่งรายงาน ให้ย้อนอ่าน 'รูปที่อ่านไม่ออก' ของเมื่อวานได้สูงสุดกี่ใบ (0 = ปิด)
# กันค่า OCR บานปลายในวันที่มีคนส่งรูปทั่วไปเข้ากลุ่มเยอะ
REPORT_RECOVER_MAX = int(os.environ.get("REPORT_RECOVER_MAX", "10"))
# ── สัญญาณชีพฝั่งคอนเทนต์ (ตกลงกับห้องคอนเทนต์ 19 ส.ค. · ทำจริง 7 ก.ย.) ──────────────
# ทำไมบอทเป็นคนส่ง ไม่ใช่ bridge: bridge คือตัวที่มีโอกาสพังที่สุด ถ้าให้ตัวที่พังเป็นคนรายงาน
# วันที่พังจริงจะ 'ไม่มีข้อความออกมาเลย' ซึ่งหน้าตาเหมือน 'วันนี้ไม่มีอะไรเกิดขึ้น' เป๊ะ (เคยเงียบ 7 วันมาแล้ว)
# บอทอยู่บน Render อุ่นเครื่องตลอด + มีรายงาน 00:30 ที่ยิงจริงทุกคืนอยู่แล้ว จึงเหมาะเป็นคนส่ง
CONTENT_HEARTBEAT_URL = os.environ.get("CONTENT_HEARTBEAT_URL", "").strip()
# ต่อท้ายรายงานของ 'กลุ่มเดียว' เท่านั้น (ไม่งั้นทุกกลุ่มรับสลิปจะเห็นตัวเลขคอนเทนต์ที่ไม่เกี่ยวกับตัวเอง)
# ไม่ตั้ง = ปิดฟีเจอร์ทั้งหมด (เงียบสนิท ไม่กระทบรายงานเดิมสักกลุ่ม)
CONTENT_HEARTBEAT_GROUP = os.environ.get("CONTENT_HEARTBEAT_GROUP", "").strip()
# ปลายทางเป็น Apps Script ซึ่ง cold start ได้หลายวินาที แต่ต้องไม่หน่วงรายงานนานเกินไป
CONTENT_HEARTBEAT_TIMEOUT = float(os.environ.get("CONTENT_HEARTBEAT_TIMEOUT", "8"))
# เตือนเจ้าของครั้งเดียว/เดือน เมื่อ 'OA ตัวสุดท้าย' (ไม่มีตัวสำรองต่อ) push ใกล้เต็ม — ใช้เป็นสัญญาณว่า
# 'push ไม่พอแล้ว' ถึงเวลาพิจารณาแยกกลุ่มไปอีก OA (แผน B) หรือลด push ก่อนข้อความตกหล่น
PUSH_WARN_RATIO = float(os.environ.get("PUSH_WARN_RATIO", "0.8"))
# ⚠️ ค่านี้คิดจาก env — ใช้เป็นค่าสำรองเท่านั้น ของจริงคิดจาก _push_limit(idx) ตอนใช้งาน
PUSH_WARN_AT    = max(1, int(PUSH_FREE_LIMIT * PUSH_WARN_RATIO))
_push_apis = [line_bot_api]        # index 0 = OA1 (ตัวหลัก)
for _i in range(2, 10):            # รองรับ OA2..OA9 (เพิ่ม OA ได้แค่ตั้ง env LINE_CHANNEL_ACCESS_TOKEN_6/_7/... )
    # หรือ LINE_CHANNEL_ID_N + LINE_CHANNEL_SECRET_N (ขอ token เอง — ดู _ChannelTokenSource)
    _api2, _ = _make_line_api(_i)
    if _api2 is not None:
        _push_apis.append(_api2)
# แผน B (แยกกลุ่มคนละ OA): แมป 'กลุ่ม → OA ตัวไหน' — LINE ให้ OA อยู่ได้กลุ่มละตัว จึง push กลุ่มนั้นด้วย token ตัวนั้น
# รูปแบบ env OA_ROUTE="Cxxxx:2,Cyyyy:3,Czzzz:4" (groupid:เลข OA แบบ 1-based). ไม่ตั้ง = โหมดเดิม (OA1 + failover cascade)
_oa_route = {}     # gid -> [ลำดับ OA (0-based)]; หลายตัว = สลับอัตโนมัติเมื่อเต็ม เช่น "Cxxxx:3/4/2"
for _pair in os.environ.get("OA_ROUTE", "").split(","):
    _pair = _pair.strip()
    if ":" in _pair:
        _gid, _nums = _pair.rsplit(":", 1)
        _ixs = []
        for _n in _nums.replace("|", "/").split("/"):   # รองรับหลาย OA คั่นด้วย / (หรือ |)
            try:
                _k = int(_n.strip()) - 1
            except ValueError:
                continue
            if _k >= 0 and _k not in _ixs:
                _ixs.append(_k)
        if _gid.strip() and _ixs:
            _oa_route[_gid.strip()] = _ixs
_push_lock = threading.Lock()      # กัน race นับโควต้าจากหลาย thread (background jobs + handlers)
# รับชื่อย่อ (flash/pro/flash-lite) → เติมเป็นชื่อโมเดลเต็มให้อัตโนมัติ กันพลาดตอนตั้ง env ผิด (เช่นใส่แค่ 'flash')
_GEMINI_ALIASES = {"flash": "gemini-2.5-flash", "pro": "gemini-2.5-pro", "flash-lite": "gemini-2.5-flash-lite"}
def _norm_gemini_model(m: str) -> str:
    m = (m or "").strip()
    return _GEMINI_ALIASES.get(m.lower(), m)
GEMINI_MODEL = _norm_gemini_model(os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"))
# โมเดลสำหรับ 'อ่านซ้ำ' เมื่อรอบแรกอ่านไม่ออก — เดิม pro (เก่งกู้ใบยาก แต่ลิมิต RPM ต่ำ); ตั้ง flash เพื่อหนีคอขวด pro ช่วงพีค
GEMINI_MODEL_RETRY = _norm_gemini_model(os.environ.get("GEMINI_MODEL_RETRY", "gemini-2.5-pro"))
gemini_client = genai.Client(api_key=GEMINI_API_KEY)

def _gemini_generate(contents, attempts=4, model=None, json_mode=False):
    """เรียก Gemini (SDK google-genai) พร้อม retry + backoff — กัน 503 overload/สะดุดชั่วคราว
    contents เป็น str (ข้อความ) หรือ list [str, รูป]; รันใน background thread จึงรอ backoff ได้
    model=None → ใช้ GEMINI_MODEL (flash); ระบุได้เพื่ออ่านซ้ำด้วยตัวเก่งขึ้น (pro)
    json_mode=True → บังคับให้ตอบเป็น JSON (กันโมเดลตอบเป็นข้อความบรรยายแล้ว parse พัง)"""
    use_model = model or GEMINI_MODEL
    config = types.GenerateContentConfig(response_mime_type="application/json") if json_mode else None
    last = None
    for i in range(attempts):
        try:
            return gemini_client.models.generate_content(model=use_model, contents=contents, config=config)
        except Exception as e:
            last = e
            # โมเดลถูกปลดระวาง = ปัญหาถาวร รอไปก็ไม่หาย → เลิกลองทันที ให้ error เด้งขึ้นไปเตือนคน
            # (ถ้าปล่อยให้ไล่ retry ครบ จะกิน 14 วิ/รูป แล้วสุดท้ายก็แจ้งว่า 'น่าจะโควตาหมด' ซึ่งวินิจฉัยผิด)
            if _is_model_gone(e):
                print(f"[gemini] ⛔ โมเดล '{use_model}' ไม่มีอยู่แล้ว — เลิกลองซ้ำ: {str(e)[:120]}", flush=True)
                raise
            if i < attempts - 1:
                print(f"[gemini] retry {i+1}/{attempts}: {str(e)[:100]}", flush=True)
                time.sleep(2 * (2 ** i))   # 2, 4, 8 วินาที
    raise last


def _gemini_finish_reason(response) -> str:
    """โมเดล 'หยุดตอบเพราะอะไร' (STOP / MAX_TOKENS / SAFETY ...) — ไว้ตอบคำถามว่าทำไมตอบไม่จบ

    เคสจริง 8 ก.ย. 26: JSON ถูกตัดกลางคัน แต่ log เดิมบอกแค่ 'parse ไม่ได้'
    ทำให้เดาไม่ออกว่าชนลิมิต token หรือสะดุดชั่วคราว — ต่างกันคนละวิธีแก้
    ตัวนี้ใช้ตอน log เท่านั้น จึงห้ามโยน error ไม่ว่ารูปร่าง response จะเปลี่ยนไปแค่ไหน"""
    try:
        return str(getattr(response.candidates[0], "finish_reason", "") or "?")
    except Exception:
        return "?"


def _parse_gemini_json(response, fallback: dict) -> dict:
    """แปลงผลลัพธ์ Gemini เป็น dict อย่างทนทาน — กันเคสโมเดลตอบไม่เป็น JSON (เช่น โน๊ตเขียนมือ/รูปกำกวม
    ทำให้ตอบเป็นข้อความบรรยาย) แล้ว json.loads โยน error หลุดไป 'error path' → เตือนผิดว่า 'ส่งสลิปใหม่'
    ถ้า parse ตรงๆ ไม่ได้ จะลองดึงบล็อก {...} แรกออกมา; ถ้ายังไม่ได้คืน fallback (ถือว่าไม่ใช่สลิป — เงียบ)"""
    raw = (getattr(response, "text", None) or "").strip().replace("```json", "").replace("```", "").strip()
    if raw:
        try:
            return _coerce_gemini_fields(json.loads(raw))
        except (json.JSONDecodeError, ValueError):
            m = re.search(r"\{.*\}", raw, re.S)
            if m:
                try:
                    return _coerce_gemini_fields(json.loads(m.group(0)))
                except (json.JSONDecodeError, ValueError):
                    pass
            # คำตอบ 'ถูกตัดกลางคัน' (ไม่มี } ปิด) — regex ข้างบนหาไม่เจอเพราะไม่มีวงเล็บปิดให้จับ
            # เคสจริง 8 ก.ย. 26: จองคุณโอม 5 ท่าน โต๊ะ B10 — AI ตอบ is_reservation:true พร้อมข้อมูลครบ
            #   แต่ JSON ขาดตรงกลาง → parse ไม่ผ่าน → ตกไป fallback ที่แปลว่า 'ไม่ใช่การจอง' → จองหายเงียบ
            # ข้อมูลที่อ่านได้แล้วมีค่าเกินกว่าจะทิ้ง: ซ่อมด้วยการตัดคู่ที่ไม่สมบูรณ์ทิ้งแล้วปิดวงเล็บ
            repaired = _repair_truncated_json(raw)
            if repaired is not None:
                print(f"[gemini] JSON ถูกตัดกลางคัน → ซ่อมแล้วใช้ต่อได้ "
                      f"({len(raw)} ตัวอักษร · หยุดเพราะ {_gemini_finish_reason(response)})", flush=True)
                return _coerce_gemini_fields(repaired)
    print(f"[gemini] parse JSON ไม่ได้ (หยุดเพราะ {_gemini_finish_reason(response)}) "
          f"→ ใช้ fallback: {raw[:120]!r}", flush=True)
    return dict(fallback)


def _repair_truncated_json(raw: str):
    """กู้ JSON ที่ถูกตัดกลางคัน (โมเดลตอบไม่จบ/ชนลิมิต) — คืน dict ถ้าซ่อมได้ · None ถ้าไม่ไหว

    วิธี: ตัดจากท้ายทีละคู่ 'key:value' จนกว่าจะเหลือส่วนที่ปิดวงเล็บแล้ว parse ผ่าน
    เก็บเฉพาะฟิลด์ที่โมเดลตอบมาครบจริงๆ — ฟิลด์ที่ขาดจะไม่มีในผลลัพธ์ (ปลายทางเช็ค .get() อยู่แล้ว)
    ⚠️ ตั้งใจไม่เดาค่าที่หายไป — 'ไม่รู้' ต้องเป็น 'ไม่มีฟิลด์' ไม่ใช่ค่ามั่ว"""
    s = raw[raw.find("{"):] if "{" in raw else ""
    if not s:
        return None
    # ลองปิดวงเล็บเฉยๆ ก่อน — เคสที่ตัดตรง 'รอยต่อพอดี' (คู่สุดท้ายสมบูรณ์) จะได้ไม่เสียฟิลด์นั้นไปฟรีๆ
    try:
        out = json.loads(s + "}")
        if isinstance(out, dict) and out:
            return out
    except (json.JSONDecodeError, ValueError):
        pass
    # ตัดท้ายทีละคู่ หาจุดที่ปิด } แล้วอ่านได้ (ลองไม่เกิน 400 ครั้ง กันวนยาวในข้อความขยะ)
    for _ in range(400):
        cut = max(s.rfind(","), s.rfind("{"))
        if cut <= 0:
            return None
        s = s[:cut]
        try:
            out = json.loads(s + "}")
        except (json.JSONDecodeError, ValueError):
            continue
        return out if isinstance(out, dict) and out else None
    return None


def _coerce_gemini_fields(d: dict) -> dict:
    """กันโมเดล (โดยเฉพาะ flash-lite) คืน field ที่ควรเป็น 'ข้อความ' มาเป็น object (dict)
    เช่น sender={'name':..,'account':..} → โค้ดปลายทางเรียก .strip()/.lower() แล้วพัง
    ('dict' object has no attribute 'strip'). แบน dict → string; ปล่อย list (เช่น fraud_reasons)
    /ตัวเลข/bool ไว้เหมือนเดิม"""
    if not isinstance(d, dict):
        return d
    for k, v in list(d.items()):
        if isinstance(v, dict):
            d[k] = " ".join(str(x).strip() for x in v.values() if x not in (None, "")) or None
    return d

# ─── Persistent storage (PostgreSQL ถ้ามี DATABASE_URL ไม่งั้น SQLite) ────────
# ย้ายมาใช้ Postgres (managed) เพราะ Render persistent disk mount ไม่เสถียร (mount ช้า/ไม่ขึ้น → ข้อมูลหาย)
# Postgres เป็น DB แยก ไม่ผูกกับ instance/disk → deploy/restart/suspend กี่รอบ ข้อมูลอยู่ครบ 100%
# โค้ดชุดเดียวรองรับทั้งสอง: ตั้ง env DATABASE_URL = ใช้ Postgres / ไม่ตั้ง = SQLite (local/ชั่วคราว)
DATABASE_URL   = os.environ.get("DATABASE_URL", "")
USE_PG         = bool(DATABASE_URL)
_init_lock     = threading.Lock()
_init_done     = False

if USE_PG:
    import psycopg2
    import psycopg2.extras
    STORAGE_DESC = "PostgreSQL (managed)"
    _PK   = "SERIAL PRIMARY KEY"
    _REAL = "DOUBLE PRECISION"
else:
    import sqlite3
    DB_PATH = os.path.join("/var/data" if os.path.isdir("/var/data") else ".", "slips.db")
    STORAGE_DESC = f"SQLite ({DB_PATH}) [ephemeral ถ้าไม่มี disk!]"
    _PK   = "INTEGER PRIMARY KEY AUTOINCREMENT"
    _REAL = "REAL"

def _raw_connect():
    if USE_PG:
        # statement_timeout=15s: query ช้าเกิน 15 วิ โดนตัดทิ้ง (กัน DB ช้าลากเธรด webhook ค้างจนบอทหยุดรับสลิป)
        # 15 วิ = สูงพอไม่ฆ่า query ปกติ (ของจริง <1 วิ) แต่ต่ำกว่า gunicorn timeout 120 วิมาก
        return psycopg2.connect(DATABASE_URL, connect_timeout=10,
                                options="-c statement_timeout=15000")  # fail เร็วถ้า DB ล่ม/ช้า ไม่ค้าง
    c = sqlite3.connect(DB_PATH, timeout=15)   # timeout กัน 'database is locked' ตอนรูปเยอะ
    c.row_factory = sqlite3.Row
    return c

class _Conn:
    """ห่อ connection ให้ใช้เหมือน sqlite3 เดิม (conn.execute(sql,params).fetchone()/fetchall(),
    row['col'], commit, context manager) — รองรับทั้ง Postgres และ SQLite ด้วยโค้ดชุดเดียว
    placeholder ในโค้ดใช้ '?' ทั้งหมด แล้วแปลงเป็น '%s' ให้อัตโนมัติเมื่อใช้ Postgres"""
    def __init__(self, raw):
        self._raw = raw

    @staticmethod
    def _pg_sql(sql: str) -> str:
        """แปลง SQL สไตล์ sqlite → psycopg2: escape '%' ที่เป็นตัวอักษรจริงก่อน แล้วค่อยแปลง ? → %s
        จำเป็นเพราะ psycopg2 ตีความ '%' เป็น format spec เมื่อมีการส่ง params
        (เคสจริง: "LIKE 'sent:%'" → IndexError: tuple index out of range → _cleanup_old_data
        พังทุกวันแบบเงียบๆ ตั้งแต่ย้ายมา Postgres และ rollback การลบข้อมูลเก่าทั้งก้อน)
        ลำดับสำคัญ: escape ก่อน ไม่งั้น '%s' ที่เพิ่งสร้างจะถูก escape ซ้ำกลายเป็น '%%s'"""
        return sql.replace("%", "%%").replace("?", "%s")

    def execute(self, sql, params=()):
        if USE_PG:
            cur = self._raw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(self._pg_sql(sql), params)
        else:
            cur = self._raw.cursor()
            cur.execute(sql, params)
        return cur
    def insert_returning_id(self, sql, params):
        # คืน id แถวที่เพิ่ง insert (Postgres ใช้ RETURNING id, SQLite ใช้ lastrowid)
        cur = self._raw.cursor()
        if USE_PG:
            cur.execute(self._pg_sql(sql) + " RETURNING id", params)
            return cur.fetchone()[0]
        cur.execute(sql, params)
        return cur.lastrowid
    def commit(self):
        self._raw.commit()
    def rollback(self):
        self._raw.rollback()
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        try:
            self._raw.commit() if exc_type is None else self._raw.rollback()
        finally:
            self._raw.close()

def _connect():
    return _Conn(_raw_connect())

def _ensure_init():
    """สร้างตารางครั้งแรกที่ใช้ DB (idempotent) — ไม่มี background thread/Event ให้ค้างข้าม worker restart"""
    global _init_done
    if _init_done:
        return
    with _init_lock:
        if not _init_done:
            init_db()
            _init_done = True

def _db():
    # เชื่อม DB ตรงๆ ทุกครั้ง (Postgres เชื่อมเร็ว) — DB ล่ม = error เร็วๆ ถูก catch ที่ handler
    # ไม่มี state รอ/Event ที่ค้างได้อีก; ถ้า DB กลับมา ครั้งถัดไปก็ใช้ได้เลย (self-heal)
    _ensure_init()
    return _connect()

def init_db():
    with _connect() as conn:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS slips (
                id            {_PK},
                group_id      TEXT,
                slip_date     TEXT,
                sender        TEXT,
                amount        {_REAL},
                bank          TEXT,
                ref_number    TEXT,
                slip_datetime TEXT,
                verdict       TEXT,
                recorded_at   TEXT,
                message_id    TEXT
            )
        """)
        if not USE_PG:
            # migration เฉพาะ SQLite DB เก่าที่ยังไม่มีคอลัมน์ (Postgres สร้างใหม่มีครบแล้ว)
            try:
                conn.execute("ALTER TABLE slips ADD COLUMN slip_datetime TEXT")
            except Exception:
                pass
        # migration: account_label = บัญชีปลายทางที่จับได้ (ไว้แยกยอดในรายงาน) — ทั้ง PG/SQLite
        if USE_PG:
            conn.execute("ALTER TABLE slips ADD COLUMN IF NOT EXISTS account_label TEXT")
        else:
            try:
                conn.execute("ALTER TABLE slips ADD COLUMN account_label TEXT")
            except Exception:
                pass
        # migration: message_id = id ข้อความ LINE ของรูป (กันประมวลผล/นับรูปเดียวกันซ้ำ) — ทั้ง PG/SQLite
        if USE_PG:
            conn.execute("ALTER TABLE slips ADD COLUMN IF NOT EXISTS message_id TEXT")
        else:
            try:
                conn.execute("ALTER TABLE slips ADD COLUMN message_id TEXT")
            except Exception:
                pass
        conn.execute("CREATE TABLE IF NOT EXISTS groups (group_id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        # บัญชีเจ้าหนี้การค้า (ดวงใจการสุรา) — บิลซื้อ (เพิ่มหนี้) / เงินจ่าย (ลดหนี้)
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS payable_bills (
                id          {_PK},
                group_id    TEXT,
                doc_date    TEXT,
                amount      {_REAL},
                note        TEXT,
                recorded_at TEXT,
                paid        {_REAL} DEFAULT 0
            )
        """)
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS payable_payments (
                id            {_PK},
                group_id      TEXT,
                doc_date      TEXT,
                amount        {_REAL},
                sender        TEXT,
                ref_number    TEXT,
                slip_datetime TEXT,
                recorded_at   TEXT,
                allocated     {_REAL} DEFAULT 0,
                settle_note   TEXT
            )
        """)
        # ── ระบบกระทบบิล-สลิป (โอนขาด/เกิน) — DINING_GROUPS ──
        # บิลร้าน (ใบแจ้งรายการ) ที่ส่งเข้ามา รอจับคู่กับสลิปโอน (FIFO ตามเวลา); matched: 0=รอ 1=จับคู่/รีเซ็ตแล้ว 2=หมดอายุ
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS dining_bills (
                id          {_PK},
                group_id    TEXT,
                bill_date   TEXT,
                table_no    TEXT,
                amount      {_REAL},
                recorded_at TEXT,
                message_id  TEXT,
                matched     INTEGER DEFAULT 0
            )
        """)
        # ผลการจับคู่บิล↔สลิป (diff = สลิป − บิล; ลบ=โอนขาด) ไว้สรุป/ตรวจย้อน
        # collected: โอนขาดที่พนักงาน 'เก็บส่วนต่างครบแล้ว' (กดปุ่มเคลียร์โต๊ะนั้น) → ตัดออกจากยอดสะสม
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS dining_pairs (
                id          {_PK},
                group_id    TEXT,
                pair_date   TEXT,
                table_no    TEXT,
                bill_amount {_REAL},
                slip_amount {_REAL},
                diff        {_REAL},
                recorded_at TEXT,
                source      TEXT,
                collected   INTEGER DEFAULT 0
            )
        """)
        # migration: collected + slip_id ให้ตาราง dining_pairs ที่สร้างก่อนมีคอลัมน์นี้
        # slip_id = id แถวใน slips ของสลิปคู่นี้ (ไว้ให้ปุ่ม 'บอทอ่านผิด' แก้ยอดในตาราง slips ได้)
        for _dcol in ("collected INTEGER DEFAULT 0", "slip_id INTEGER"):
            if USE_PG:
                conn.execute(f"ALTER TABLE dining_pairs ADD COLUMN IF NOT EXISTS {_dcol}")
            else:
                try:
                    conn.execute(f"ALTER TABLE dining_pairs ADD COLUMN {_dcol}")
                except Exception:
                    pass
        # นับรูปที่รับเข้ามาแต่ "ไม่ได้บันทึกเป็นสลิป" (อ่านไม่ออก/ไม่ใช่สลิป/error) ไว้กระทบยอดในรายงาน
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS image_misses (
                id          {_PK},
                group_id    TEXT,
                stat_date   TEXT,
                reason      TEXT,
                recorded_at TEXT,
                detail      TEXT,
                message_id  TEXT
            )
        """)
        # migration: detail = ยอด/ปลายทางของใบที่ถูกข้าม (ไว้ดูว่า 'ข้ามไม่ใช่รายรับ' เข้าบัญชีอะไร) — ทั้ง PG/SQLite
        if USE_PG:
            conn.execute("ALTER TABLE image_misses ADD COLUMN IF NOT EXISTS detail TEXT")
            conn.execute("ALTER TABLE image_misses ADD COLUMN IF NOT EXISTS message_id TEXT")
        else:
            for _col in ("detail TEXT", "message_id TEXT"):
                try:
                    conn.execute(f"ALTER TABLE image_misses ADD COLUMN {_col}")
                except Exception:
                    pass
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS reservations (
                id              {_PK},
                origin_group_id TEXT,
                requested_by    TEXT,
                customer        TEXT,
                people          TEXT,
                resv_datetime   TEXT,
                table_no        TEXT,
                note            TEXT,
                raw_text        TEXT,
                status          TEXT,
                created_at      TEXT,
                confirmed_by    TEXT,
                confirmed_at    TEXT,
                notify_group_id TEXT,
                reminded_at     TEXT
            )
        """)
        # migration: เพิ่มคอลัมน์ใหม่ให้ตาราง reservations ที่สร้างไว้ก่อนแล้ว
        # notify_group_id=กลุ่มที่ส่งการ์ด, reminded_at=เวลาเตือนซ้ำล่าสุด, resv_date=วันที่จริงของการจอง (YYYY-MM-DD)
        for _col in ("notify_group_id TEXT", "reminded_at TEXT", "resv_date TEXT", *booking_sync.COLUMNS):
            if USE_PG:
                conn.execute(f"ALTER TABLE reservations ADD COLUMN IF NOT EXISTS {_col}")
            else:
                try:
                    conn.execute(f"ALTER TABLE reservations ADD COLUMN {_col}")
                except Exception:
                    pass
        # ลิงก์ฟอร์มจองที่แจกในแชทลูกค้า (รหัสสุ่ม ↔ แชท) ไว้ส่งผลยืนยันกลับ
        conn.execute(booking_customer.TABLE_SQL.format(real=_REAL))
        # migration: allocated = ยอดของสลิปจ่ายที่ถูก 'ตัด' เข้ากับบรรทัดบิล/ค้างโดยตรง (กันนับซ้ำ — ส่วนที่เหลือถึงลดยอดรวม)
        #            settle_note = วันที่ของบรรทัดค้างที่สลิปนี้ไปตัด (ไว้โชว์ในรายงานว่า 'จ่ายตัดของวันไหน' กันจับผิดเงียบ)
        for _pcol in (f"allocated {_REAL} DEFAULT 0", "settle_note TEXT"):
            if USE_PG:
                conn.execute(f"ALTER TABLE payable_payments ADD COLUMN IF NOT EXISTS {_pcol}")
            else:
                try:
                    conn.execute(f"ALTER TABLE payable_payments ADD COLUMN {_pcol}")
                except Exception:
                    pass
        # migration: paid = ยอดที่ถูกจ่ายตัดของบรรทัดบิล/ค้างนั้น (ไม่ลบบรรทัด — โชว์ในรายงานรอบนี้ แล้วลบบรรทัดที่จ่ายครบตอนสรุปรอบถัดไป)
        if USE_PG:
            conn.execute(f"ALTER TABLE payable_bills ADD COLUMN IF NOT EXISTS paid {_REAL} DEFAULT 0")
        else:
            try:
                conn.execute(f"ALTER TABLE payable_bills ADD COLUMN paid {_REAL} DEFAULT 0")
            except Exception:
                pass
        # คิวเทียบยอด 'จดมือ ↔ POS' ที่จดมือมาก่อน POS — เก็บใน DB (ไม่ใช่ Timer ในหน่วยความจำ)
        # → ทน worker recycle/รีสตาร์ท: ตัวเดินตรวจ (_recon_tick) อ่านคิวนี้มาลองเทียบใหม่เรื่อยๆ จน POS เข้าระบบ
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS recon_pending (
                id             {_PK},
                group_id       TEXT,
                date_iso       TEXT,
                cash           {_REAL},
                transfer       {_REAL},
                card           {_REAL},
                created_epoch  {_REAL},
                deadline_epoch {_REAL},
                next_try_epoch {_REAL}
            )
        """)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS recon_pending_uk ON recon_pending(group_id, date_iso)")
        # ตาราง OAuth ของตัวเชื่อม MCP (เก็บแค่ hash) — สร้างเสมอแม้ MCP ปิด ให้ db_export ครบตาราง
        import mcp_server
        mcp_server.create_tables(conn, USE_PG)
        conn.commit()
try:
    _ensure_init()
    print(f"[STORAGE] ✅ ใช้ {STORAGE_DESC}", flush=True)
except Exception as e:
    print(f"🔴 [STORAGE] init ตอน start ยังไม่ได้ (จะลองใหม่ตอนมี request): {e}", flush=True)
# ──────────────────────────────────────────────────────────────────────────────


# ══════════════════════════════════════════════════════════════════════════════
# LAYER 1 — AI Visual Analysis (Gemini)
# ══════════════════════════════════════════════════════════════════════════════

def extract_slip_info(image_bytes: bytes, retry: bool = False, dining: bool = False) -> dict:
    retry_note = (
        "🔁 นี่คือการอ่าน 'รอบสอง' — รอบแรกตอบว่าไม่ใช่สลิป แต่รูปนี้ถูกส่งในกลุ่มรับสลิป "
        "จึงมีโอกาสสูงที่จะเป็นสลิป หรือมี 'สลิปโอน' อยู่ในรูป (อาจถ่ายคู่กับใบบิลร้าน/ถ่ายจากหน้าจอ/เอียง/เบลอ/แสงน้อย) "
        "โปรดเพ่งดูให้ละเอียดที่สุด ถ้าพอเห็นจำนวนเงิน + ร่องรอยการโอน/จ่ายสำเร็จ ให้ is_slip=true ไว้ก่อน "
        "(แต่ถ้าเป็น 'กระดาษเขียนด้วยลายมือ-ปากกา' ยังคง is_slip=false, amount=0 — ลายมือไม่ใช่สลิป)\n\n"
    ) if retry else ""
    # ⚠️ ถาม 'ทุกกลุ่ม' ไม่ใช่เฉพาะ DINING_GROUPS — ตัวจับบิลคือด่านกันนับรายรับซ้ำ ไม่ใช่ฟีเจอร์ของการจับคู่
    # (เคสจริง: 3 ใน 4 กลุ่มรับสลิปไม่ได้เปิด dining → ไม่เคยถามว่าเป็นบิลไหม → บิลถูกนับเป็นรายรับ)
    # bill_table ใช้เฉพาะตอนจับคู่ (dining) เท่านั้น กลุ่มอื่นไม่ต้องถาม
    _bill_json = ',"is_bill":false,"bill_total":0.00' + (',"bill_table":null' if dining else '')
    _bill_instr = (
        "📋 บิลร้านอาหาร (ใบแจ้งรายการ): ถ้าในรูปมี 'บิลร้าน' (มีเลขโต๊ะ + รายการอาหาร + ยอดรวม/สุทธิ) ให้ดึงเพิ่ม:\n"
        "  - bill_total: ยอด 'สุทธิ' หรือ 'ยอดรวมที่ต้องจ่าย' บนบิลร้าน (เลขรวมสุดท้ายที่ลูกค้าต้องจ่าย — ไม่ใช่ยอดก่อน VAT/ยอดย่อยรายหมวด)\n"
        + ("  - bill_table: เลขโต๊ะบนบิล (เช่น B16, A3) ถ้ามี ไม่งั้น null\n" if dining else "") +
        "  - is_bill: true 'เฉพาะ' เมื่อรูปนี้เป็นบิลร้านล้วนๆ ไม่มีสลิปโอน/หลักฐานจ่ายเงินในรูป "
        "(กรณีนี้ is_slip=false); ถ้ามีสลิปโอนในรูปด้วย (เดี่ยวหรือคู่กับบิล) → is_slip=true, is_bill=false ตามเดิม "
        "แต่ยังคงดึง bill_total/bill_table จากบิลที่เห็นในรูปมาด้วย\n"
    )
    prompt = (
        retry_note +
        "ดูรูปนี้ว่าเป็นสลิป/หลักฐานการชำระเงินให้ร้านหรือไม่ "
        "(โอนผ่านธนาคาร/แอปธนาคาร หรือจ่ายผ่านเป๋าตัง/G-Wallet/รัฐช่วยจ่าย เช่น ไทยช่วยไทย คนละครึ่ง เราชนะ) "
        "แล้วตอบ JSON เท่านั้น ไม่มีข้อความอื่น:\n\n"
        '{"is_slip":true,"sender":null,"amount":0.00,"datetime":null,"datetime_text":null,"bank":null,'
        '"account":null,"receiver":null,"receiver_account":null,"ref_number":null,"txn_no":null,"cropped":false,"fraud_score":0,"fraud_reasons":[],"is_card_settlement":false'
        + _bill_json + '}\n\n'
        "is_slip: true ถ้าเป็นหลักฐานการชำระเงิน/โอนเงิน/เติมเงินสำเร็จ "
        "(สลิปโอนทุกธนาคาร, เติมเงินพร้อมเพย์/วอลเล็ต, เป๋าตัง/รัฐช่วยจ่าย). "
        "ตีความกว้างไว้ก่อน: เห็นจำนวนเงิน + คำว่าสำเร็จ/วันเวลา/เลขอ้างอิง แม้ถ่ายจากจอ/เอียง/เบลอ → true. "
        "false เฉพาะรูปที่ไม่ใช่การเงินชัดๆ (คน/อาหาร/เมนู/วิว/สติกเกอร์)\n"
        "💳 'ใบรูดบัตรเครดิต/เดบิต' จากเครื่อง EDC (มีคำว่า SETTLEMENT REPORT / SALES / CARD TOTALS / Card Name / "
        "MASTERCARD / VISA / MERCHANT COPY / Settlement Successful / รหัส TID·MID·BATCH) = จ่ายด้วยบัตร ไม่ใช่สลิปโอนธนาคาร "
        "→ ตั้ง is_card_settlement=true (อ่าน amount ตามปกติได้); สลิปโอน/จ่ายบิลผ่านแอปธนาคารทั่วไป (K+/Krungthai NEXT/ฯลฯ) ตั้ง is_card_settlement=false\n"
        "❌ สำคัญมาก: 'กระดาษ/โน้ตที่เขียนด้วยลายมือ-ปากกา' (เช่น จดสต๊อก/จดของ/จดรายการ/จดยอด เขียนมือ) "
        "ไม่ใช่สลิป/หลักฐานการโอน → is_slip=false และ amount=0 'เสมอ' แม้จะเห็นตัวเลขบนกระดาษ; "
        "สลิป/หลักฐานโอนจริงเป็น 'ภาพพิมพ์จากแอปธนาคาร/วอลเล็ต' (ฟอนต์พิมพ์ ปุ่ม โลโก้ เลขอ้างอิง คำว่าสำเร็จ) ไม่ใช่ลายมือบนกระดาษ\n"
        "⚠️ กรณีที่ 'ยังนับเป็นสลิป (is_slip=true)' แม้รูปแบบต่างไป:\n"
        "  - สลิปภาษาอังกฤษ ('Transaction successful', 'From/To', 'Bill Payment Successful', 'Top up') = สลิปเหมือนกัน\n"
        "  - 'จ่ายบิล/ชำระเงินสำเร็จ/Scan to Pay/เติมเงิน' เข้า 'ร้านค้า' (มีรหัสร้านค้า เช่น KBxxxxxxxxx / SAI YANG SOI 4) = หลักฐานจ่ายให้ร้าน → true, amount = จำนวนเงินที่จ่าย\n"
        # เคสจริง 19/08/26: สลิป K+ 120 บาท ถูกข้ามทั้งใบ เพราะแถบแจ้งเตือนธนาคารเด้งทับหัวสลิปตอนถ่าย
        # บังคำว่า 'โอนเงินสำเร็จ' + วันที่ไป เหลือแต่ท่อนล่าง → ตัวอ่านไม่กล้าฟันธงว่าเป็นสลิป
        "  - มี 'แถบแจ้งเตือนของแอปธนาคาร' เด้งทับด้านบนของสลิป (เช่น 'รายการโอน/ถอน ... จำนวนเงิน ... บาท') "
        "บังหัวสลิป/วันที่ไป → **ยังเป็นสลิป** ให้อ่านจากตัวสลิปด้านล่างที่เห็นได้ (เลขที่รายการ/จำนวน/ผู้รับ) "
        "ถ้าตัวสลิปโดนบังจนอ่านไม่ครบ ให้ใช้ข้อมูลจากแถบแจ้งเตือนนั้นแทนได้ (ยอด/เวลามักซ้ำกับในสลิป)\n"
        "  - สลิปที่มี 'ลายตกแต่ง/ธีมการ์ตูน/ดอกไม้/เทศกาล' เป็นพื้นหลัง (เช่น K+ ธีม My Melody/Sanrio, 'มีสุข สมหวัง') = ยังเป็นสลิป ไม่ใช่สติกเกอร์ → อ่านข้อความรายการ (ยอด/ผู้รับ/เลขที่รายการ) ตามปกติ\n"
        "  - ถ้ามี 'แถบแจ้งเตือน/ป๊อปอัป' เด้งทับด้านบนจอ (เช่น 'บันทึกสลิป/eSlip saved', 'เงินออก -xxx', ปุ่ม Mute/Reply) ให้ 'มองข้ามแถบนั้น' แล้วอ่านสลิปที่อยู่ข้างล่าง — แถบเด้งไม่ทำให้ไม่ใช่สลิป\n"
        "ถ้ารูปมีทั้งใบบิลร้านและสลิปโอนคู่กัน → true และอ่านยอดจาก 'สลิปโอน' (ไม่ใช่ยอดบนบิลร้าน)\n"
        + _bill_instr +
        "สำคัญ: ถ้าเห็นจำนวนเงินบนรูป ให้อ่าน amount มาเสมอ แม้ไม่แน่ใจว่าเป็นสลิป (อย่าใส่ 0 ทั้งที่เห็นยอด) "
        "— ยกเว้นกรณีเดียว: ถ้าเป็น 'กระดาษเขียนมือ' ให้ amount=0 (ไม่ต้องอ่านเลขจากลายมือ)\n"
        "amount: จำนวนเงินที่ 'ร้านได้รับจริง' (อ่านจากสลิปโอน ไม่ใช่จากบิลร้าน)\n"
        "  - สลิปโอนธนาคารทั่วไป = ยอดที่โอน\n"
        "  - สลิปจ่ายผ่านรัฐช่วยจ่าย/เป๋าตัง (เช่น 'ไทยช่วยไทย' 'คนละครึ่ง' '60/40') ที่มีหลายยอด: "
        "ให้ใช้ยอดบรรทัด 'ค่าสินค้า/บริการ' (ยอดเต็มที่ร้านได้รับ) เท่านั้น "
        "ห้ามใช้ 'จำนวนเงินที่ชำระ' (ส่วนที่ลูกค้าจ่ายเอง มักติดลบ) หรือ 'จดบันทึก' (ส่วนที่รัฐช่วย)\n"

        "sender: ชื่อบัญชี 'ผู้โอน/ต้นทาง' (ฝั่ง 'จาก') ตามที่เห็นในสลิป\n"
        "receiver: ชื่อบัญชี 'ปลายทาง/ผู้รับเงิน' (ฝั่ง 'ไปยัง') ตามที่เห็นในสลิป (ถ้ามีข้อมูลเพิ่มในวงเล็บก็ใส่ด้วย)\n"
        "⚠️ สลิป 'จ่ายบิล/ชำระเงินร้านค้า/Scan to Pay' (Krungthai/ttb ฯลฯ): receiver = 'ชื่อร้านค้าที่รับเงิน' ที่อยู่ใต้ลูกศร/ฝั่งผู้รับ "
        "(เช่น SAI YANG SOI 4) — ⚠️ ห้ามเอาชื่อคนฝั่ง 'จาก/ผู้จ่าย' (เช่น นาย...) มาเป็น receiver เด็ดขาด; "
        "receiver_account = 'รหัสร้านค้า' (เช่น KB000001944107) ถ้ามี\n"
        "receiver_account: เลขบัญชีปลายทาง/ผู้รับ (ตามที่เห็น แม้ถูกปิดบางส่วน เช่น xxx-x-x4818-x ก็ใส่)\n"
        # เคสจริง 19/08/26: อ่านสลับด้าน 3 ใบ (2,486 + 2,195 + 708 = 5,389 บาท) หลุดจากระบบทั้งหมด
        # เพราะเอาชื่อ/เลขบัญชี 'ฝั่งผู้โอน' มาเป็น receiver → เทียบบัญชีร้านไม่ตรง → ตัดทิ้งว่าไม่ใช่รายรับ
        "🧭 **วิธีดูว่าฝั่งไหนคือผู้รับ — สำคัญมาก ห้ามสลับ**\n"
        "  - สลิปไทยเรียง 'บนลงล่าง' เสมอ: บล็อกบน = ผู้โอน · ลูกศร (↓/→) · บล็อกล่าง = **ผู้รับ**\n"
        "  - ถ้ามีคำว่า 'จาก/From' กับ 'ไปยัง/ไปที่/To' ให้ยึดคำนั้นก่อนเสมอ\n"
        "  - **รูปอาจถูกถ่ายเอียงหรือหมุน 90 องศา** ให้หมุนกลับในใจก่อนอ่าน แล้วค่อยดูว่าใครอยู่ต้นลูกศร ใครอยู่ปลายลูกศร\n"
        "  - แถบแจ้งเตือนด้านบน (เช่น 'มีเงินออก xxx-x-x9999-x จำนวน …') เป็นของ **เจ้าของเครื่อง = ผู้โอน** "
        "ห้ามเอาเลขบัญชีในแถบนั้นมาเป็น receiver_account เด็ดขาด\n"
        "  - วอลเล็ต/พร้อมเพย์ปลายทางอาจเป็นเลขยาว เช่น 004-999-1-2460594-9 ก็ใส่ตามที่เห็น\n"
        "ref_number: ใช้ 'รหัสอ้างอิง/เลขที่รายการ' ที่ 'ไม่ซ้ำต่อรายการ' (เลขยาวสุ่ม เช่น 202606235fy5l3i8dHouzVOLz หรือ C20260624617516105918)\n"
        "  ⚠️ สลิป 'จ่ายบิล/ชำระร้านค้า' (Krungthai/KBank): 'ห้าม' ใช้ 'รหัสธุรกรรม/รหัสร้านค้า' (เช่น EMPKB000001944107005, KB000001944107) เป็น ref_number เด็ดขาด — "
        "พวกนี้เป็นรหัสของ 'ร้าน' ซ้ำทุกใบทุกคน (ลูกค้าทุกคนได้เลขนี้เหมือนกัน) → ให้ใช้ 'รหัสอ้างอิง' ที่ไม่ซ้ำแทน; ถ้าหาเลขที่ไม่ซ้ำไม่เจอให้ null\n"
        # เคสจริง 24/08/26: หยิบเลขพร้อมเพย์ปลายทาง 'XXXXXXXXXXXXX5949' จากแถบแจ้งเตือนมาใส่ช่องนี้
        # → ลูกค้าคนละคนที่โอนเข้าพร้อมเพย์เดียวกัน กลายเป็น 'เลขอ้างอิงซ้ำ ยอดต่าง = สลิปตัดต่อ'
        "  ⚠️ 'ห้าม' ใช้เลขบัญชี/เลขพร้อมเพย์ (โดยเฉพาะที่ถูกปิดบังด้วย x หรือ * เช่น XXX-X-XX474-0, XXXXXXXXXXXXX5949) "
        "เป็น ref_number เด็ดขาด — เลขพวกนี้เป็นของ 'บัญชี' ไม่ใช่ของ 'รายการ' ซ้ำกันทุกใบที่โอนเข้าบัญชีเดียวกัน; หาไม่เจอให้ null\n"
        # เคสจริง 20/12/26: สลิป MAKE by KBank 708 บาท ตอบ ref=EMPKB000001944107005 (รหัสร้าน) → เตือนซ้ำผิดกับใบ 419 ของลูกค้าอีกคน
        "txn_no: 'เลขที่รายการ' ของรายการนี้ ลอกตรงตัว (ตัวพิมพ์เล็ก/ใหญ่ตามที่เห็น) ถ้าไม่มีให้ null — "
        "เช่น สลิป 'MAKE by KBank' (ชำระเงินสำเร็จ/Scan to Pay) ด้านล่างมี 3 บรรทัด: "
        "'เลขที่รายการ: 0463545o9evghta4DAe1' (= txn_no และใช้เป็น ref_number ด้วย) · 'รหัสร้านค้า: KB000001944107' (ห้าม) · "
        "'รหัสธุรกรรม: EMPKB000001944107005' (ห้าม)\n"
        "bank: ธนาคาร 'ปลายทาง/ผู้รับเงิน' (ฝั่ง 'ไปยัง') เท่านั้น — ⚠️ ห้ามใส่ธนาคารของผู้โอน/ต้นทาง\n"
        # เคสจริง 19/08/26: ใบกสิกรถูกอ่านเป็น 'ธนชาต' · ใบ ttb→e-Wallet ถูกอ่านเป็น 'KBank'
        # ทั้งคู่เกิดจากเดาเอาเมื่อดูไม่ชัด/รูปหมุน — ข้อมูลผิดแย่กว่าไม่มีข้อมูล เพราะทำให้คนไล่ตามผิดทาง
        "  ⚠️ **ถ้าไม่เห็นชัดว่าธนาคารฝั่งผู้รับคืออะไร ให้ตอบ null — ห้ามเดาเด็ดขาด** "
        "(โลโก้เล็ก/ภาพเบลอ/รูปหมุน = ไม่ชัด) · ค่าที่ผิดทำให้เจ้าของไล่ตรวจผิดใบ เสียเวลากว่าปล่อยว่าง\n"
        "  - ปลายทางเป็นวอลเล็ต/พร้อมเพย์ (เช่น 'พร้อมเพย์ e-Wallet (EW01)') = ใส่ตามที่เห็น ไม่ต้องแปลงเป็นชื่อธนาคาร\n"
        "cropped: true ถ้าสลิปถูกตัด/ครอป หรือมีบางส่วนถูกบัง/นิ้วบัง จนข้อมูลสำคัญ (ปลายทาง/ยอดเงิน/เลขอ้างอิง) มองไม่เห็นครบ\n\n"
        "datetime: ดึงวันเวลาจากสลิป แปลงเป็น ค.ศ. รูปแบบ ISO YYYY-MM-DDTHH:MM:SS เสมอ "
        "(สลิปไทยใช้ พ.ศ. เช่น 2569 = ค.ศ. 2026 ให้ลบ 543)\n"
        "datetime_text: วันเวลา 'ตามตัวอักษรที่พิมพ์บนสลิป' ลอกมาตรงๆ ไม่ต้องแปลงอะไร เช่น '8 ธ.ค. 69 23:58 น.' "
        "หรือ '08/12/2569 23:58' (โค้ดจะใช้ตรวจซ้ำอีกชั้น)\n"
        # กับดักเดียวกับเคส 13 ก.ย. 26 ฝั่งบัญชีเจ้าหนี้ — ปิดทั้งสองเส้นทางพร้อมกัน
        + '  📅 **ตารางเดือนไทย — เทียบทีละตัว ห้ามเดาจากตัวอักษรแรก**\\n     ม.ค.=01 · ก.พ.=02 · มี.ค.=03 · เม.ย.=04 · พ.ค.=05 · มิ.ย.=06 · ก.ค.=07 · ส.ค.=08 · ก.ย.=09 · ต.ค.=10 · พ.ย.=11 · ธ.ค.=12\\n     ⚠️ คู่ที่สลับกันบ่อยเพราะต่างกันตัวเดียว — ต้องอ่านตัวที่ 2 ให้ชัดก่อนตอบ:\\n       **ก.ย.(09) ↔ ก.ค.(07)** · **พ.ค.(05) ↔ พ.ย.(11)** · **มี.ค.(03) ↔ มิ.ย.(06)** · ม.ค.(01) ↔ มี.ค.(03)\\n' + 
        "⚠️ ห้ามนำเรื่องวันที่ (ว่าเป็นอนาคตหรืออดีต) มาเป็นเหตุผล fraud โดยเด็ดขาด ไม่ว่ากรณีใดๆ — "
        "คุณไม่รู้วันที่ปัจจุบันที่แท้จริง ระบบจะตรวจวันที่เองด้วยโค้ดภายหลัง "
        "ให้ดึงวันที่ออกมาเฉยๆ และห้ามใส่เรื่องวันที่ใน fraud_reasons\n\n"
        "ตรวจ 'ร่องรอยการตัดต่อ' อย่างละเอียด เพ่งที่ตัวเลขจำนวนเงิน ชื่อผู้รับ และวันเวลาเป็นพิเศษ ดูจุดเหล่านี้:\n"
        "  - ตัวเลข/ตัวอักษรที่คมชัด เบลอ หรือพิกเซลไม่เข้ากับส่วนอื่นรอบๆ (ร่องรอยแปะทับ)\n"
        "  - ฟอนต์ ขนาด ความหนา หรือช่องไฟของตัวเลข ไม่สม่ำเสมอกับตัวเลขอื่นในสลิปเดียวกัน\n"
        "  - สีพื้นหลัง/เงา/noise รอบตัวเลขไม่กลมกลืน เหมือนถูก copy-paste หรือมีกล่องสีทับ\n"
        "  - ตัวอักษรซ้อนเหลื่อม เส้นบรรทัดเบี้ยว ขอบตัวเลขมีรอยถู/เกลี่ย\n"
        "❗ จุดที่ถูกปลอมบ่อยสุดคือ 'จำนวนเงิน' — เทียบ ขนาด/ฟอนต์/ความคม/ความหนา ของตัวเลขจำนวนเงิน "
        "กับตัวเลขอื่นในสลิป (เช่น เลขบัญชี วันเวลา) ถ้าจำนวนเงินขนาดหรือฟอนต์ต่างจากตัวเลขอื่นอย่างเห็นได้ชัด "
        "= ถูกแก้ไขแน่นอน ให้ fraud_score >= 80\n"
        "fraud_score: 0-100 — สำคัญมาก: 'false positive' (หาว่าสลิปจริงเป็นปลอม) แย่กว่าการปล่อยผ่าน "
        "เพราะทำให้ร้านปฏิเสธเงินลูกค้าจริง ดังนั้นถ้าไม่เห็นร่องรอยตัดต่อที่ 'ตัวเลขจำนวนเงิน' ชัดเจนจริงๆ ให้คะแนนต่ำเสมอ:\n"
        "  • 0-39 = ดูปกติ ไม่เห็นการตัดต่อ (สลิปจริงเกือบทั้งหมดต้องอยู่ช่วงนี้ = ค่าตั้งต้น)\n"
        "  • 40-69 = น่าสงสัยเล็กน้อยแต่ไม่ชัด\n"
        "  • 70-100 = เห็น 'ตัวเลขจำนวนเงิน' ถูกแก้ดิจิทัลชัดเจนเท่านั้น (ฟอนต์/ขนาด/แนววางของตัวเลขเงิน "
        "ต่างจากตัวเลขอื่นในสลิปอย่างเห็นได้ชัด หรือมีกล่อง/รอยแปะทับบนจำนวนเงิน)\n"
        "⛔ ห้ามให้คะแนนสูง 'เด็ดขาด' จากสิ่งเหล่านี้ (เป็นเรื่องปกติของสลิปจริง ไม่ใช่การปลอม):\n"
        "  - โลโก้/ไอคอน/แบรนด์/รูปแบบแอปธนาคาร (K+/KBIZ/SCB/ฯลฯ) — คุณตัดสิน 'โลโก้ปลอม' ไม่ได้ "
        "โลโก้ที่ดูแปลก/เบลอ/สีเพี้ยน เกิดจากความละเอียดรูปหรือการบีบอัด ห้ามใช้เป็นเหตุผล fraud โดยเด็ดขาด\n"
        "  - ลายน้ำ/พื้นหลัง/รูปตึก, ถ่ายจอเอียง/แสงสะท้อน/เบลอทั้งรูป, OCR ชื่อเพี้ยน, "
        "รูปแบบแอปธุรกิจต่างจากแอปบุคคล, สี/ฟอนต์โดยรวมของสลิป\n"
        "  - ⚠️ 'แถบแจ้งเตือน/ป๊อปอัป' ของแอป (เช่น notification 'เงินออก -xxx', ปุ่ม Mute/Reply, banner เด้งทับด้านบนจอ) "
        "เป็นการแจ้งเตือนสดของมือถือ ไม่ใช่การตัดต่อ — ห้ามใช้เป็นเหตุผล fraud; "
        "การที่ 'จำนวนเงินซ้ำ 2 ที่' (บนแถบแจ้งเตือน + ในตัวสลิป) เป็นเรื่องปกติ ไม่ใช่การแก้\n"
        "  - จุด/เม็ด noise สี (ม่วง/ชมพู/เขียว) กระจายทั่วรูป = artifact จากการถ่ายจอ/บีบอัดไฟล์ ไม่ใช่ร่องรอยแก้ตัวเลข\n"
        "ถ้าไม่แน่ใจ หรือร่องรอยไม่ได้อยู่ที่ 'ตัวเลขจำนวนเงิน' โดยตรง → ให้ fraud_score < 40 เสมอ\n"
        "fraud_reasons: ระบุเฉพาะร่องรอยที่ 'ตัวเลขจำนวนเงิน' ถูกแก้ พร้อมตำแหน่ง (ห้ามพูดเรื่องโลโก้/แบรนด์) ถ้าไม่เจอให้เป็น []"
    )
    img_part = types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg")
    # รอบแรกใช้ flash; รอบสอง (retry) ใช้โมเดลเก่งขึ้น (pro) เพื่อกู้สลิปที่ flash อ่านไม่ออก
    response = _gemini_generate([prompt, img_part], model=(GEMINI_MODEL_RETRY if retry else None), json_mode=True)
    # parse แบบทนทาน: ถ้าโมเดลตอบไม่เป็น JSON ให้ถือว่า 'ไม่ใช่สลิป' (เงียบ) แทนที่จะ error → เตือนผิด
    return _parse_gemini_json(response, {"is_slip": False})


def extract_payable_doc(image_bytes: bytes, retry: bool = False) -> dict:
    """อ่านรูปในกลุ่มบัญชีเจ้าหนี้ → แยกว่าเป็น 'บิลซื้อ' หรือ 'สลิปโอนจ่าย' พร้อมยอดเงิน
    คืน JSON: doc_type=bill|payment|other, amount, ref_number(สำหรับสลิป), sender
    retry=True → อ่านซ้ำด้วยโมเดลเก่งขึ้น (pro) เมื่อรอบแรกอ่านไม่ออก"""
    prompt = (
        f"รูปนี้อยู่ในกลุ่มซื้อ-ขายระหว่างร้านอาหารกับร้านขายเครื่องดื่ม/สุรา ({PAYABLE_VENDOR}) "
        "ช่วยดูว่าเป็นเอกสารแบบไหน แล้วตอบ JSON เท่านั้น ไม่มีข้อความอื่น:\n\n"
        '{"doc_type":"bill","amount":0.00,"ref_number":null,"sender":null,"receiver":null,"vendor":null,"doc_date":null,"doc_date_text":null,"pay_for_date":null,"memo":null}\n\n'
        "doc_type:\n"
        "  - 'payment' = สลิปโอนเงินผ่านแอปธนาคาร (มี 'โอนเงินสำเร็จ'/ผู้โอน→ผู้รับ/เลขที่รายการ/จำนวนเงิน) "
        "⚠️ ถือเป็น payment 'เสมอ' แม้มีโน้ต/ข้อความเขียนกำกับ เช่น '(6/6) ค้าง 14,153' (โน้ตพวกนี้ไม่ทำให้เป็นบิล)\n"
        "  - 'bill' = เอกสารที่มี 'รายการสินค้าหลายแถว + ราคา' (บิล/ใบส่งของ/ใบกำกับ/ใบเงินสดของร้านขายส่ง) เท่านั้น\n"
        "  - 'other' = อย่างอื่น (รูปคน/อาหาร/ข้อความ ฯลฯ)\n\n"
        "amount (สำคัญมาก — อ่านให้แม่น เพราะใช้คิดยอดหนี้):\n"
        "  • ถ้าเป็น 'bill': ใช้ 'ยอดรวมค่าสินค้าของบิลใบนี้' = ผลรวมราคาของทุกแถวสินค้า (จำนวน × ราคาต่อหน่วย)\n"
        "    ปกติตรงกับช่อง 'รวมเงิน' หรือ 'รวมทั้งสิ้น' — ให้ตรวจว่าตรงกับผลรวมแถวสินค้าด้วย\n"
        "    ⚠️ ห้ามนำ 'ยอดยกมา/ยอดค้างเก่า/ยอดค้างสะสม/ยอดรวมทั้งบัญชี' ที่พิมพ์บนบิลมาคิด — เอาเฉพาะค่าสินค้าของบิลใบนี้\n"
        "    ⚠️ บิลถ่ายเอียงตัวเลขอาจเลื่อนบรรทัด: ห้ามหยิบเลขจากช่อง 'ส่วนลด' มาเป็นยอด\n"
        "    ห้ามตอบ 0 ถ้ามีรายการสินค้าราคา>0 (เช่นช่อง 'ยอดเงินรับสุทธิ/รับเงินสด' เป็น 0.00 เพราะยังไม่จ่าย ก็ห้ามใช้)\n"
        "    ถ้ามีส่วนลดจริง (>0) ให้ใช้ยอดหลังหักส่วนลด\n"
        "  • ถ้าเป็น 'payment': ใช้ยอดเงินที่โอนจริง\n"
        "vendor (เฉพาะ bill — สำคัญมาก ใช้กันบิลของร้านอื่นหลุดเข้าบัญชีหนี้):\n"
        "  ชื่อร้าน/บริษัทที่ **ออกบิล = ผู้ขาย** ซึ่งมักพิมพ์เป็นหัวบิลบรรทัดบนสุด "
        "(พร้อมที่อยู่/เลขประจำตัวผู้เสียภาษี/เบอร์โทรของผู้ขาย)\n"
        "  ⚠️ **ห้ามใส่ชื่อลูกค้าผู้ซื้อ** — บิลขายส่งมักพิมพ์ชื่อร้านที่สั่งของไว้ด้วย "
        "(มักอยู่กลางบิล ใกล้ช่องรหัสลูกค้า/POSID) อันนั้นคือผู้ซื้อ ไม่ใช่ผู้ขาย\n"
        "  อ่านไม่ออกหรือไม่แน่ใจว่าอันไหนผู้ขาย ให้ใส่ null (ห้ามเดา)\n"
        "ref_number: เลขอ้างอิงรายการ (เฉพาะสลิปโอน ถ้าไม่มีใส่ null)\n"
        "sender: ชื่อผู้โอน/ชื่อบิล ถ้าอ่านได้ — สลิปโอนให้ใส่ 'ชื่อ + เลขบัญชี' ฝั่งผู้โอนให้ครบเท่าที่เห็น "
        "(เลขบัญชีที่ถูกปิดบางส่วน เช่น xxx-x-x4612-x ก็ใส่) เพราะระบบใช้ตรวจว่าอ่านสลับด้านหรือเปล่า; ไม่มีใส่ null\n"
        "receiver (เฉพาะ payment): 'ชื่อบัญชี/พร้อมเพย์/เลขบัญชีของผู้รับเงิน' บนสลิป (บรรทัด 'ไปยัง/ผู้รับ/โอนเข้า') "
        "อ่านให้ครบเท่าที่เห็น (ชื่อ + เลขบัญชี/พร้อมเพย์ ถ้ามี); ถ้าไม่ใช่ payment หรืออ่านไม่ได้ใส่ null\n"
        # เคสจริง 9 ก.ย. 26 00:00: โอน 10,000 เข้า 'หจก. ดวงใจการสุรา xxx-x-x5342-x'
        #   แต่ AI คืน receiver = ชื่อ+บัญชี 'ฝั่งผู้โอน' (xxx-x-x4612-x) → ด่านปลายทางปฏิเสธ 'จ่ายเจ้าอื่น'
        # กฎกันสลับด้านชุดนี้มีอยู่ในพรอมป์ตสลิปรายรับตั้งแต่เคส 19/08/26 แต่ 'ไม่เคยถูกยกมาที่พรอมป์ตนี้'
        "🧭 **วิธีดูว่าฝั่งไหนคือผู้รับ — สำคัญมาก ห้ามสลับ**\n"
        "  - สลิปไทยเรียง 'บนลงล่าง' เสมอ: บล็อกบน = ผู้โอน · ลูกศร (↓/→) · บล็อกล่าง = **ผู้รับ**\n"
        "  - ถ้ามีคำว่า 'จาก/From' กับ 'ไปยัง/ไปที่/To' ให้ยึดคำนั้นก่อนเสมอ\n"
        "  - **รูปอาจถูกถ่ายเอียงหรือหมุน** ให้หมุนกลับในใจก่อนอ่าน แล้วค่อยดูว่าใครอยู่ต้นลูกศร ใครอยู่ปลายลูกศร\n"
        "  - สองฝั่งเป็นธนาคารเดียวกัน (โลโก้เหมือนกันทั้งคู่) เป็นเรื่องปกติ — **ห้ามใช้โลโก้ตัดสินว่าใครเป็นผู้รับ** "
        "ให้ดูตำแหน่ง/ลูกศรเท่านั้น\n"
        "  - แถบแจ้งเตือนด้านบนจอ (เช่น 'มีเงินออก xxx-x-x9999-x') เป็นของ **เจ้าของเครื่อง = ผู้โอน** "
        "ห้ามเอามาเป็น receiver เด็ดขาด\n"
        "doc_date: 'วันที่ล่าสุด/วันที่ออกเอกสารใบนี้' (บิล=วันที่ออกบิล, สลิป=วันที่โอน) แปลงเป็น ค.ศ. YYYY-MM-DD "
        "(พ.ศ. เช่น 2569 = ค.ศ. 2026 ให้ลบ 543). "
        "doc_date_text: วันที่เดียวกันนั้น 'ลอกตัวอักษรตามที่พิมพ์บนเอกสาร' ไม่ต้องแปลง เช่น '10/12/2569' หรือ '9 ธ.ค. 69' "
        "(โค้ดจะแปลงเองอีกชั้น); ไม่เห็นใส่ null. "
        # เคสจริง 13 ก.ย. 26: สลิป '13 ก.ย. 69' ถูกอ่านเป็น 2026-07-13 → เงินจ่ายไปโผล่ในบัญชีหนี้
        #   วันที่ 13/07 ก่อนบิลที่มันจ่าย (5/9) เกือบ 2 เดือน · ก.ย. กับ ก.ค. ต่างกันตัวเดียว
        + '  📅 **ตารางเดือนไทย — เทียบทีละตัว ห้ามเดาจากตัวอักษรแรก**\\n     ม.ค.=01 · ก.พ.=02 · มี.ค.=03 · เม.ย.=04 · พ.ค.=05 · มิ.ย.=06 · ก.ค.=07 · ส.ค.=08 · ก.ย.=09 · ต.ค.=10 · พ.ย.=11 · ธ.ค.=12\\n     ⚠️ คู่ที่สลับกันบ่อยเพราะต่างกันตัวเดียว — ต้องอ่านตัวที่ 2 ให้ชัดก่อนตอบ:\\n       **ก.ย.(09) ↔ ก.ค.(07)** · **พ.ค.(05) ↔ พ.ย.(11)** · **มี.ค.(03) ↔ มิ.ย.(06)** · ม.ค.(01) ↔ มี.ค.(03)\\n' + 
        "⚠️ ถ้าบนบิลมีหลายวันที่ (เช่นมีรายการ 'ยอดยกมา/ค้างเก่า' ที่เป็นวันก่อนๆ) ให้เลือก 'วันที่ใหม่สุด' เท่านั้น "
        "ห้ามใช้วันที่ของยอดยกมา/ค้างเก่า; ถ้าอ่านวันที่ไม่ได้ใส่ null\n"
        "memo (เฉพาะ payment): ข้อความใน 'บันทึกช่วยจำ/หมายเหตุ' บนสลิปแบบดิบทั้งบรรทัด (เช่น 'ไส้ (23/7) ค้าง 7,993'); ไม่มีใส่ null\n"
        "pay_for_date (เฉพาะ payment): ถ้าบันทึกช่วยจำ/โน้ตบอกว่า 'จ่ายค่าของวันไหน' "
        "เช่น 'ไส้ (23/7)', '(6/6)', 'ค่าของ 6/6', 'จ่าย 8/6' → ดึง 'วัน/เดือน' นั้นเป็น ค.ศ. YYYY-MM-DD (พ.ศ. ลบ 543). "
        "เป็นคนละอย่างกับ doc_date (วันที่โอน) — เอาเฉพาะ 'วันที่ที่โน้ตบอกว่าจ่ายให้บิลไหน'; ถ้าไม่มีโน้ตใส่ null\n"
        "ถ้า doc_type='other' ให้ amount=0"
    )
    img_part = types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg")
    response = _gemini_generate([prompt, img_part], model=(GEMINI_MODEL_RETRY if retry else None), json_mode=True)
    # parse แบบทนทาน: ถ้าโมเดลตอบไม่เป็น JSON ให้ถือว่า 'อื่นๆ' (ไม่ใช่บิล/สลิป) แทนที่จะ error
    return _parse_gemini_json(response, {"doc_type": "other", "amount": 0})


def _ledger_date(info: dict):
    """วันที่บนสมุดจดมือ → YYYY-MM-DD · โค้ดแปลงจากตัวอักษร (date_text) ก่อน ค่อยใช้ที่ AI แปลง

    🪤 11 ธ.ค. 69: ตระกูลเดียวกับบิล '10/12/2569' → AI ได้ 2026-10-12 (สลับวัน/เดือนแบบฝรั่ง)
      สมุดจดเขียน '10/12' → ถ้า AI สลับ = เอายอดไปเทียบ POS ผิดวันทั้งใบ
    ตัวอักษรแกะได้และสมเหตุผล = ชนะ AI เสมอ · แกะไม่ออก = ใช้ค่าของ AI เหมือนเดิม"""
    txt = info.get("date_text")
    from_text = None
    if txt:
        t = str(txt).translate(str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789"))
        m = re.search(r"\d{1,2}/\d{1,2}(?:/\d{2,4})?", t)
        from_text = _sane_doc_date(_parse_thai_date(m.group(0))) if m else None
        if not from_text:
            from_text = _sane_doc_date((_parse_slip_dt_text(t) or "")[:10] or None)
    from_ai = _sane_doc_date(info.get("date"))
    if from_text and from_ai and from_text != from_ai:
        print(f"[recon] วันที่สมุดจด: AI แปลงได้ {from_ai} แต่ตัวอักษร {txt!r} = {from_text} → ใช้ตัวอักษร",
              flush=True)
    return from_text or from_ai


def extract_ledger(image_bytes: bytes) -> dict:
    """อ่าน 'สมุดจดมือรายวัน' (ลายมือ) → ดึงเฉพาะยอดสรุปรับของวัน: สด/โอน/บัตร + วันที่
    คืน JSON {is_ledger, date, cash, transfer, card} — is_ledger=false ถ้าไม่ใช่สมุด (ใบ POS พิมพ์/สลิป/รูปอื่น)"""
    prompt = (
        "รูปนี้อยู่ในกลุ่มสรุปบัญชีร้านอาหาร อาจเป็น 'สมุดบัญชีรายวันเขียนด้วยลายมือ' หรืออย่างอื่น (ใบ POS พิมพ์/ใบเสร็จ/สลิปโอนธนาคาร/รูปทั่วไป)\n"
        "ตอบ JSON เท่านั้น ไม่มีข้อความอื่น:\n"
        '{"is_ledger":true,"saw":null,"date":null,"date_text":null,"cash":null,"transfer":null,"card":null}\n\n'
        "is_ledger:\n"
        # 🪤 เคสจริง 15 ก.ย. 26 23:1x: ของที่เขียนไว้รอบก่อน ("ต้องเห็นคอลัมน์ 'รับ' ที่มี 'สด' กับ 'โอน'
        #   จริงๆ ไม่งั้นไม่ใช่สมุดจด") **รัดแน่นเกินไป** → สมุดจดของจริงถูกคัดออก 3 ใบติด
        #   (log: '[recon] ไม่ใช่สมุดจดมือ (ข้าม)' · เจ้าของว่า "ส่งจดมือเข้าไปแล้วเงียบ")
        #   ถ่ายเอียง/ครอปหัวตาราง/หัวคอลัมน์จาง = เงื่อนไขนี้ไม่ผ่านทั้งที่เป็นสมุดจดแท้ๆ
        # 📌 ยึดบทเรียน 16 ก.ย.: **พรอมป์ตคือการขอร้อง ไม่ใช่การรับประกัน** — ไม่ต้องรัดพรอมป์ตให้แน่น
        #   จนตัดของจริงทิ้ง เพราะมี 'ตาข่ายในโค้ด' อยู่แล้ว (ทุกช่องเป็น 0 = ไม่เทียบ + ตอบว่าอ่านไม่ออก)
        #   ปล่อยให้กว้างแล้วให้โค้ดคัดปลายทาง ปลอดภัยกว่าคัดทิ้งตั้งแต่ต้นทางแบบเงียบๆ
        "  - true = 'สมุด/ตารางเขียนด้วยลายมือ' ที่สรุปเงินรับ-จ่ายรายวันของร้าน "
        "(มักมีช่องฝั่ง 'รับ' แยก 'สด'/'โอน' แต่หัวคอลัมน์อาจจาง/ถูกครอป/ถ่ายเอียงจนไม่เห็น — "
        "ถ้าโดยรวมเป็นสมุดสรุปเงินรายวันก็ตอบ true ได้)\n"
        "  - false = เอกสารพิมพ์ (ใบ POS/ใบเสร็จ), สลิปโอนธนาคาร, หรือรูปอื่น → ที่เหลือใส่ null\n"
        # เคสจริง 15 ก.ย. 26 กลุ่ม Management: รูป 'ใบสั่งซื้อ/ใบจดรายการของที่สั่ง' (ตารางเส้นบรรทัด
        #   เขียนมือ มีชื่อสินค้าเป็นแถวๆ + จำนวน) ถูกตีเป็น is_ledger=true ทั้งใบ
        #   → ทุกช่องอ่านไม่ออกเป็น 0 → บอทเตือนว่า 'จดน้อยกว่า POS 75,754 บาท' ทั้งที่ไม่มีอะไรหาย
        "  - **false ด้วย** ถ้าเป็น 'ใบสั่งซื้อของ/ใบจดรายการสินค้า/ยอดซื้อของ/ใบเช็คสต๊อก' — "
        "หน้าตาคือ **รายการสินค้าเป็นแถวๆ ยาวๆ พร้อมจำนวน** (เช่น ชื่อของ + จำนวนขวด/ลัง) "
        "ไม่มีช่องสรุป 'รับ สด/โอน' ของวัน · ตารางเขียนมือไม่ได้แปลว่าเป็นสมุดยอดรับ\n"
        "date: วันที่บนหน้าสมุด (มักมุมบนขวา เช่น '3/8') แปลงเป็น ค.ศ. YYYY-MM-DD (ปีปัจจุบัน 2026 ถ้าไม่ระบุ; พ.ศ.ลบ 543); อ่านไม่ได้ใส่ null\n"
        "date_text: วันที่เดียวกันนั้น 'ลอกตัวอักษรตามที่เขียน' ไม่ต้องแปลง เช่น '3/8' หรือ '10 ธ.ค.'; อ่านไม่ได้ใส่ null\n"
        # กับดักเดียวกับ §3.19 (สลิป '13 ก.ย.' อ่านเป็น ก.ค. → ลงบัญชีผิด 2 เดือน)
        # เส้นนี้เป็นเส้นที่ 3 ที่ยังไม่ได้ปิด — เดือนผิดเดือนเดียว = ไปเทียบกับ POS ของผิดวันทั้งใบ
        "  📅 **เลขเดือนอ่านให้ชัด** — ตัวย่อไทย: ม.ค.=01 · ก.พ.=02 · มี.ค.=03 · เม.ย.=04 · พ.ค.=05 · "
        "มิ.ย.=06 · ก.ค.=07 · ส.ค.=08 · ก.ย.=09 · ต.ค.=10 · พ.ย.=11 · ธ.ค.=12\n"
        "     ⚠️ คู่ที่ต่างกันตัวเดียว ต้องอ่านตัวที่ 2 ให้ชัดก่อนตอบ: **ก.ย.(09) ↔ ก.ค.(07)** · "
        "**ส.ค.(08) ↔ ก.ย.(09)** · **พ.ค.(05) ↔ พ.ย.(11)** · **มี.ค.(03) ↔ มิ.ย.(06)**\n"
        "     ⚠️ ถ้าเลขเดือนเขียนมือแล้วอ่านไม่ชัด ให้ใส่ null **ห้ามเดา** — เดาเดือนผิด = เทียบผิดวันทั้งใบ\n"
        "cash = ยอด 'รับ-เงินสด' รวมของวัน = แถวสรุปล่าง (เช่น 'ยอดขาย+รายรับ') คอลัมน์ฝั่ง 'รับ' ช่อง 'สด'\n"
        "transfer = ยอด 'รับ-เงินโอน' รวมของวัน = แถวสรุปล่าง คอลัมน์ฝั่ง 'รับ' ช่อง 'โอน'\n"
        "card = ยอดบัตรเครดิตของวัน ถ้ามีแถวระบุ (เช่น 'ยอดบัตรเครดิต'); **ไม่มีแถวนี้ในสมุด = null**\n"
        # 🪤 เคสจริง 15-17 ก.ย. 26: log เขียนแค่ '[recon] ไม่ใช่สมุดจดมือ (ข้าม)' — อ่านแล้วบอกไม่ได้เลยว่า
        #   'รูปนั้นเป็นอะไร' และ 'ทำไมถูกคัด' → แยกไม่ออกระหว่าง 'คัดถูก (ใบสั่งของ)' กับ
        #   'คัดผิด (สมุดจดแท้)' · ไล่เหตุ 2 วันโดยต้องเดาทุกครั้ง แก้พรอมป์ตไป-กลับ 2 รอบ
        # 📌 เครื่องมือวินิจฉัยที่ไม่บอกว่าเห็นอะไร = เดาต่อไปเรื่อยๆ — ให้ AI บอกมาเลยว่าเห็นอะไร
        "saw = รูปนี้ 'คืออะไร' สั้นๆ ไม่เกิน 12 คำ (เช่น 'สมุดจดยอดรับรายวัน', 'ใบสั่งซื้อของเขียนมือ', "
        "'ใบเสร็จ POS พิมพ์', 'สลิปโอนธนาคาร', 'รูปอาหาร') — ตอบทุกครั้งแม้ is_ledger=false\n"
        "⚠️ เอาเฉพาะ 'ยอดรวมรับของวัน' (แถวสรุป) ไม่ใช่ตัวเลขรายบรรทัดย่อย · อ่านให้แม่นที่สุด อย่าเดา\n"
        # 🪤 เคสจริง 16 ก.ย. 26: ในสมุดเขียนช่องบัตรไว้ 1,852 แต่บอทตอบ card=0
        #   → รายงานว่า 'จดน้อยกว่า POS 1,825' ทั้งที่จดไว้แล้ว = เตือนหลอก
        #   ต้นเหตุ: พรอมป์ตเดิมสั่งเองว่า "ไม่ชัดใส่ 0" → 0 เลยมี 3 ความหมายทับกัน
        #   (อ่านไม่ออก / ไม่มีช่องนั้น / จดเลขศูนย์จริง) แล้วโค้ดแยกไม่ออก
        # 📌 กติกาประจำโปรเจกต์: 0 ≠ ไม่รู้ — ไม่รู้ต้องเป็น null
        "🔢 **ช่องยอดที่อ่านไม่ออก หรือไม่มีในสมุด → ตอบ `null` ห้ามใส่ 0 เด็ดขาด**\n"
        "   0 ใช้ได้เฉพาะตอน 'เห็นเลขศูนย์เขียนไว้จริงๆ' เท่านั้น — "
        "ใส่ 0 ตอนอ่านไม่ออก = บอทจะไปเตือนว่า 'จดน้อยกว่า POS' ทั้งที่ในสมุดมีเลขอยู่\n"
        "⚠️ เลขลายมือระวังสับสน: 1↔7, 0↔6, 4↔9, 3↔8 — ดูหัวเลขให้ชัด · ทวนหลักแรกโดยเฉพาะ (อ่านผิดหลักแรกทำยอดเพี้ยนหลักหมื่น)"
    )
    img_part = types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg")
    response = _gemini_generate([prompt, img_part], model=GEMINI_MODEL_RETRY, json_mode=True)  # ลายมือ → ใช้ตัวเก่ง (pro/flash) เลย
    return _parse_gemini_json(response, {"is_ledger": False})


def _fetch_pos_one(date_iso: str):
    """ดึงยอด POS 'เฉพาะวันเดียว' จาก Apps Script action=posday — payload เล็กมาก (ไม่กี่ร้อย byte)
    ไม่โหลดทั้งปี (~1-2MB) ที่ทำ Apps Script เค้นไม่ไหว/คืน HTML error/timeout
    คืน {cash,transfer,card,sales} หรือ None (ไม่มีวันนั้น / ดึงไม่ได้)"""
    resp = None
    try:
        resp = requests.get(SYNC_URL, params={"action": "posday", "date": date_iso},
                            timeout=SYNC_TIMEOUT, allow_redirects=True)
        j = json.loads(resp.text)
        day = j.get("day") if isinstance(j, dict) else None
        if not day:
            return None
        return {"cash": float(day.get("cash") or 0), "transfer": float(day.get("transfer") or 0),
                "card": float(day.get("card") or 0), "sales": float(day.get("sales") or 0)}
    except Exception as e:
        body = resp.text[:150] if resp is not None else ""
        bl = body.lstrip().lower()
        if bl.startswith("<") or "<!doctype" in bl or "<html" in bl:
            # ยังได้ HTML = (ก) Apps Script ยังไม่อัปเดตโค้ด action=posday (คืนไฟล์ทั้งปีเหมือนเดิม → ใหญ่/พัง)
            #             หรือ (ข) deployment ไม่ใช่ 'ทุกคน'
            print("[recon] ดึง POS ไม่ได้: Apps Script คืน HTML แทน JSON — "
                  "เช็ก (1) อัปเดตโค้ด action=posday ใน Apps Script + Deploy ใหม่แล้วยัง (2) deployment เป็น 'ทุกคน'",
                  flush=True)
        else:
            print(f"[recon] ดึง POS ไม่ได้: {e} | body={body!r}", flush=True)
        return None


def _process_recon_image(event, group_id):
    """รูปในกลุ่มเทียบยอด → ถ้าเป็น 'สมุดจดมือ' อ่านยอดรับ (สด/โอน/บัตร) เทียบ POS วันเดียวกัน → เตือนถ้าไม่ตรง
    รูปอื่น (ใบ POS/สลิป) → เงียบ · ทำครั้งเดียว/รูป (กัน webhook redelivery)"""
    if not _msg_once(getattr(event.message, "id", None), "recon"):
        return
    try:
        content = line_bot_api.get_message_content(event.message.id)
        image_bytes = b"".join(chunk for chunk in content.iter_content())
        info = extract_ledger(image_bytes)
    except Exception as e:
        print(f"[recon] อ่านรูปไม่สำเร็จ group={group_id}: {e}", flush=True)
        return
    if not info.get("is_ledger"):
        print(f"[recon] ไม่ใช่สมุดจดมือ (ข้าม) group={group_id} "
              f"เห็นเป็น={(info.get('saw') or '(AI ไม่บอก)')!r}", flush=True)
        return
    hw = {k: _ledger_amt(info.get(k)) for k in ("cash", "transfer", "card")}
    # ⚠️ 0 ในพรอมป์ตนี้หมายถึง 'อ่านไม่ชัดจริงๆ' (พรอมป์ตสั่งไว้เองว่า "ถ้าไม่ชัดจริงๆ ใส่ 0 อย่าเดา")
    # ทั้ง 3 ช่องเป็น 0 = อ่านยอดรับไม่ได้เลย **ไม่ใช่ 'จดไว้ 0 บาท'** — ปล่อยผ่านไปเทียบ POS
    # จะได้ 'จดน้อยกว่า POS' ทุกช่องที่ POS ไม่ศูนย์ (เคสจริง 15 ก.ย. 26: เตือนว่าขาด 75,754 บาท
    # จากรูปใบสั่งซื้อของ ทั้งที่ไม่มีอะไรหาย) — กติกาโปรเจกต์: 0 ≠ ไม่รู้ · สัญญาณหลอกแย่กว่าไม่เตือน
    # 'ไม่รู้ทุกช่อง' (null) หรือ 'ศูนย์ทุกช่อง' → ไม่เทียบทั้งคู่
    # (ศูนย์ทุกช่องยังกันไว้ด้วย เพราะโมเดลอาจยังติดนิสัยตอบ 0 แบบพรอมป์ตเก่า —
    #  ร้านที่รับสด 0 โอน 0 บัตร 0 ทั้งวันไม่มีจริง · §3.19 เคยเตือนหลอก 75,754 บาทจากเคสนี้)
    if not any(v for v in hw.values() if v is not None):
        _how = "ทุกช่องอ่านไม่ออก (null)" if all(v is None for v in hw.values()) else "ทุกช่องเป็น 0"
        print(f"[recon] อ่านยอดรับไม่ได้เลย ({_how}) → ไม่เทียบ group={group_id}", flush=True)
        _reply_with_mention(event,
            "⚠️ อ่านยอดรับในรูปนี้ไม่ออก (สด/โอน/บัตร ว่างทั้งสามช่อง) — ยังไม่ได้เทียบกับ POS\n"
            "ถ้าเป็นสมุดจดยอดรับ ช่วยถ่ายให้เห็นแถวสรุป 'รับ สด/โอน' ชัดๆ แล้วส่งใหม่\n"
            "ถ้าเป็นใบสั่งของ/ใบเช็คสต๊อก ไม่ต้องทำอะไร — บอทไม่เอาไปเทียบยอด")
        return
    date_iso = _ledger_date(info) or datetime.now(TZ).date().isoformat()
    _f = lambda v: f"{v:,.0f}" if v is not None else "อ่านไม่ออก"
    print(f"[recon] รับเป็นสมุดจด group={group_id} วันที่={date_iso} "
          f"สด={_f(hw['cash'])} โอน={_f(hw['transfer'])} บัตร={_f(hw['card'])} "
          f"เห็นเป็น={(info.get('saw') or '-')!r}", flush=True)
    _recon_try_or_queue(group_id, date_iso, hw)   # เทียบทันทีถ้ามี POS แล้ว; ยังไม่มี → เข้าคิว DB ให้ตัวเดินตรวจลองใหม่จน POS เข้า


def _recon_read_is_impossible(hw, pos_sales):
    """ค่าที่อ่านจากสมุด "เป็นไปไม่ได้" หรือเปล่า — คืนเหตุผลเป็นข้อความ, None = ใช้เทียบได้

    🪤 เคสจริง 28 ก.ย. 26: บอทเตือนว่า `จดมากกว่า POS 60,341 บาท`
      โดยอ่านได้ สด=55,214 · โอน=54,215 **รวม 109,429 = 1.9 เท่าของยอดขายทั้งวัน (57,289)**
      ของจริงในสมุดแถวนั้นคือ สด −5,465 · โอน 43,623 ซึ่ง **ตรงกับ POS เป๊ะทั้งคู่**
      → AI หยิบตัวเลขจาก **สองคอลัมน์ขวา (ฝั่งจ่าย/ยอดรวม)** มาแทนคอลัมน์ 'รับ สด/โอน'

    ⚖️ ด่าน `_recon_misread_hint` ที่มีอยู่เช็ค **ทีละช่อง** ว่าเกินยอดขายไหม —
      เคสนี้แต่ละช่องยังไม่ถึง (55,214 และ 54,215 < 57,289) **แต่รวมกันแล้วเกือบสองเท่า**
      → หลุดด่านไปเป็นคำเตือน 'เงินไม่ตรง 60,341' ซึ่งน่าตกใจมากและไม่จริงเลย
    📌 ร้านรับเงินเกินยอดขายทั้งวันไม่ได้ (ค้างชำระยิ่งทำให้ 'รับ' น้อยกว่ายอดขายด้วยซ้ำ)
       ค่าติดลบในช่อง 'รับ' ก็เป็นไปไม่ได้เหมือนกัน (หน้าสมุดหน้านี้เขียน สด เป็น −5,465 จริง)"""
    known = [v for v in hw.values() if v is not None]
    if not known:
        return None                      # ไม่มีอะไรให้ตัดสิน (ขาอื่นจัดการอยู่แล้ว)
    if any(v < 0 for v in known):
        return "มีช่องที่อ่านได้เป็นค่าติดลบ (ช่อง 'รับ' ติดลบไม่ได้)"
    tot = sum(known)
    if pos_sales > 0 and tot > pos_sales * RECON_SUM_MAX_RATIO:
        return (f"ยอดรับรวมที่อ่านได้ {tot:,.0f} มากกว่ายอดขายทั้งวันของ POS "
                f"({pos_sales:,.0f}) ถึง {tot / pos_sales:.1f} เท่า — รับเกินยอดขายไม่ได้")
    return None


def _recon_misread_hint(h, pv, pos_sales):
    """เดาว่าค่าจดมือ 'น่าจะบอทอ่านลายมือผิด' ไหม (กรอง false alarm จากลายมือ 1↔7 ฯลฯ)
    - ช่องเดียวเกินยอดขายรวมทั้งวัน = เป็นไปไม่ได้ → อ่านผิดชัวร์
    - ต่างกับ POS แค่เลข 'หลักเดียว' (จำนวนหลักเท่ากัน ต่างตำแหน่งเดียว) → น่าจะอ่านผิด 1 ตัว"""
    if pos_sales > 0 and h > pos_sales * 1.05:
        return f"จด {h:,.0f} เกินยอดขายรวมทั้งวัน ({pos_sales:,.0f}) — เป็นไปไม่ได้ บอทน่าจะอ่านเลขผิด"
    sh, sp = str(int(round(h))), str(int(round(pv)))
    if len(sh) == len(sp) and sh != sp and sum(a != b for a, b in zip(sh, sp)) == 1:
        return "ต่างกันแค่เลขหลักเดียว — น่าจะบอทอ่านลายมือผิด 1 ตัว (เช่น 1↔7, 0↔6)"
    # 🪤 เคสจริง 16 ก.ย. 26: สมุดเขียน 1,852 · POS 1,825 — ตัวเลขชุดเดียวกันแต่สลับที่
    #   ด่าน 'ต่างหลักเดียว' ข้างบนจับไม่ได้ (ต่าง 2 ตำแหน่ง) ทั้งที่ชัดว่าเป็นเลขสลับ
    #   สลับที่เกิดได้ทั้งคนจดสลับเองและบอทอ่านสลับ → บอกไปเลยว่าน่าจะสลับ ให้คนเช็ค
    if len(sh) == len(sp) and sh != sp and sorted(sh) == sorted(sp):
        return f"ตัวเลขชุดเดียวกันแต่สลับตำแหน่ง ({h:,.0f} ↔ {pv:,.0f}) — จดสลับหรือบอทอ่านสลับ"
    return None


def _ledger_amt(v):
    """ค่ายอดจากสมุดจดมือ → float หรือ **None = ไม่รู้** (ห้ามกลายเป็น 0)

    🪤 เคสจริง 16 ก.ย. 26: ในสมุดเขียนช่องบัตรไว้ **1,852** แต่บอทรายงานว่า 'จด 0 · POS 1,825
      → จดน้อยกว่า POS 1,825' = เตือนหลอกทั้งที่จดไว้แล้ว
    ต้นเหตุ 2 ชั้นซ้อนกัน: (1) พรอมป์ตสั่งเองว่า "ไม่ชัดใส่ 0" (2) โค้ดเขียน `float(info.get(k) or 0)`
      → ถึง AI ตอบ null มาอย่างถูกต้อง **โค้ดก็ทำลายความต่างทิ้งเอง**
    📌 กติกาประจำโปรเจกต์ (§3.19 เงินขาด 75,754 · §3.25 สลิปปลอม): **0 ≠ ไม่รู้**"""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _recon_emit(group_id, date_iso, hw, pos):
    """เทียบจดมือ↔POS ที่ดึงมาได้แล้ว → เตือนเฉพาะตอนไม่ตรง (ตรงกัน = เงียบ ตามเจ้าของสั่ง)
    ช่องที่ไม่ตรงแยกเป็นข้อๆ + บอกทิศทาง + ตรวจความน่าจะเป็น (กันบอทอ่านลายมือผิดแล้วเตือนหลอก)"""
    pos_sales = float(pos.get("sales") or 0)
    # ── ด่านแรก: ค่าที่อ่านมา "เป็นไปไม่ได้" ไหม — ถ้าใช่ ห้ามเทียบ (จะได้คำเตือนเงินหายที่ไม่จริง) ──
    # ห้ามเงียบด้วย: บอกไปตรงๆ ว่าอ่านผิด + โชว์เลขที่อ่านได้ ให้เห็นทันทีว่าหยิบผิดช่อง (บทเรียน §3.26)
    _impossible = _recon_read_is_impossible(hw, pos_sales)
    if _impossible:
        _got = " · ".join(f"{lb} {hw[k]:,.0f}" for lb, k in
                          (("สด", "cash"), ("โอน", "transfer"), ("บัตร", "card")) if hw.get(k) is not None)
        print(f"[recon] {date_iso} ค่าที่อ่านได้เป็นไปไม่ได้ ({_impossible}) → ไม่เทียบ · อ่านได้: {_got}", flush=True)
        _push(group_id, TextSendMessage(text=
            f"⚠️ อ่านตัวเลขในสมุดไม่ถูกช่อง — {date_iso} ยังไม่ได้เทียบให้\n"
            f"บอทอ่านได้: {_got}\n"
            f"เหตุผลที่รู้ว่าอ่านผิด: {_impossible}\n"
            f"─────────────────\n"
            f"POS วันนี้: สด {float(pos.get('cash') or 0):,.0f} · โอน {float(pos.get('transfer') or 0):,.0f} · "
            f"บัตร {float(pos.get('card') or 0):,.0f} (ยอดขายรวม {pos_sales:,.0f})\n"
            f"ถ้าเลขในสมุดตรงกับ POS อยู่แล้วก็ไม่ต้องทำอะไร · ถ้าไม่ตรง บอกยอดมาได้เลย เดี๋ยวเทียบให้\n"
            f"(ถ่ายใหม่ให้เห็น 'คอลัมน์รับ สด/โอน' ชัดๆ ก็ได้ — หน้าที่มีทั้งฝั่งรับและฝั่งจ่าย บอทมักหยิบผิดฝั่ง)"))
        return
    bad, ok_labels, unread = [], [], []
    for label, k in (("เงินสด", "cash"), ("เงินโอน", "transfer"), ("บัตรเครดิต", "card")):
        h, pv = hw.get(k), float(pos.get(k) or 0)
        if h is None:
            # อ่านช่องนี้ไม่ออก = **ไม่รู้** ห้ามนับเป็น 'จด 0' แล้วฟ้องว่าจดน้อยกว่า POS
            # (เคสจริง 16 ก.ย. 26: ในสมุดมี 1,852 อยู่จริง แต่บอทฟ้องว่าจดขาด 1,825)
            if pv > RECON_MIN_DIFF:
                unread.append((label, pv))   # POS มีเงินช่องนี้ → ต้องบอก ไม่ใช่เงียบ
            continue
        if h == 0 and pv == 0:
            continue
        diff = h - pv
        if abs(diff) <= RECON_MIN_DIFF:
            ok_labels.append(label)
        else:
            bad.append((label, h, pv, diff))
    if not bad:
        # ช่องที่อ่านได้ตรงหมด แต่มีช่องที่อ่านไม่ออกและ POS มีเงินอยู่ → **ห้ามเงียบ**
        # (เงียบ = เจ้าของเข้าใจว่าเทียบครบแล้วตรงหมด ซึ่งไม่จริง) แต่ก็ห้ามเรียกว่า 'ไม่ตรง'
        if unread:
            _u = " · ".join(f"{lb} (POS {pv:,.0f})" for lb, pv in unread)
            print(f"[recon] {date_iso} ช่องที่อ่านได้ตรงหมด แต่อ่านไม่ออก: {_u}", flush=True)
            _push(group_id, TextSendMessage(text=
                f"ℹ️ เทียบยอด {date_iso} — ช่องที่อ่านได้ตรงกับ POS ทั้งหมด\n"
                f"แต่อ่านในสมุดไม่ออก: {_u}\n"
                f"ถ้าในสมุดมีเลขช่องนี้อยู่ ช่วยบอกยอดมา เดี๋ยวผมเทียบให้ "
                f"(ยังไม่ถือว่าไม่ตรง — บอทแค่อ่านไม่ออก)"))
            return
        print(f"[recon] {date_iso} ตรง — ไม่เตือน (เจ้าของสั่งเตือนเฉพาะไม่ตรง)", flush=True)
        return
    lines = [f"⚠️ จดมือ vs POS ไม่ตรง — {date_iso}",
             f"พบ {len(bad)} จุดที่ไม่ตรง", "─────────────────"]
    suspect = False
    for i, (label, h, pv, diff) in enumerate(bad, 1):
        direction = (f"จดมากกว่า POS {diff:,.0f} บาท" if diff > 0
                     else f"จดน้อยกว่า POS {abs(diff):,.0f} บาท")
        lines += [f"{i}) {label}",
                  f"   จด {h:,.0f} · POS {pv:,.0f}",
                  f"   → {direction}"]
        hint = _recon_misread_hint(h, pv, pos_sales)
        if hint:
            suspect = True
            lines.append(f"   🔎 {hint}")
    lines.append("─────────────────")
    # ตรวจไขว้กับยอดอื่น: รวมรับ 3 ช่องจดมือ ควรใกล้เคียงรวมของ POS + ไม่เกินยอดขายรวมทั้งวัน
    # ห้ามบวกช่องที่ 'อ่านไม่ออก' เป็น 0 เงียบๆ — ยอดรวมจะต่ำกว่าจริงแล้วดูเหมือนเงินขาด
    _known = [k for k in ("cash", "transfer", "card") if hw.get(k) is not None]
    hw_total  = sum(float(hw[k]) for k in _known)
    pos_total = sum(float(pos.get(k) or 0) for k in _known)
    _scope = "3 ช่อง" if len(_known) == 3 else f"{len(_known)} ช่องที่อ่านได้"
    lines.append(f"รวมรับ {_scope}: จด {hw_total:,.0f} · POS {pos_total:,.0f}")
    for lb, pv in unread:
        lines.append(f"ℹ️ {lb}: อ่านในสมุดไม่ออก (POS {pv:,.0f}) — ยังไม่ได้เทียบช่องนี้ ไม่ใช่ว่าจดขาด")
    if pos_sales:
        lines.append(f"(ยอดขายรวมทั้งวัน POS: {pos_sales:,.0f})")
    lines.append(f"ส่วนต่างสุทธิ (จด−POS): {sum(d for *_ , d in bad):+,.0f} บาท")
    if ok_labels:
        lines.append(f"✅ ตรง: {', '.join(ok_labels)}")
    if suspect:
        lines.append("🔎 มีเลขที่ดู 'ผิดปกติ' — น่าจะบอทอ่านลายมือผิด ให้เช็กเลขที่มี 🔎 ก่อนตัดสินว่าไม่ตรงจริง")
    # วันที่ในสมุดย้อนหลังนานผิดปกติ = อาจอ่านเลขเดือนผิด (กับดัก §3.19) — ต้องเห็นในข้อความ ไม่ใช่ให้ไปจับเอง
    try:
        _age = (datetime.now(TZ).date() - datetime.strptime(date_iso, "%Y-%m-%d").date()).days
        if _age > RECON_OLD_WARN_DAYS:
            lines.append(f"📅 วันที่นี้ย้อนหลัง {_age} วัน — ถ้าไม่ใช่วันที่ในสมุดจริง "
                         f"บอทอาจอ่านเลขเดือนผิด (เทียบกับ POS ของผิดวันทั้งใบ)")
    except (ValueError, TypeError):
        pass
    lines.append("(บอทอ่านลายมือ อาจคลาดเคลื่อน — เช็กตัวเลขก่อนตัดสิน)")
    _push(group_id, TextSendMessage(text="\n".join(lines)))


def _recon_pending_del(group_id, date_iso):
    try:
        with _db() as conn:
            conn.execute("DELETE FROM recon_pending WHERE group_id=? AND date_iso=?", (group_id, date_iso))
            conn.commit()
    except Exception as e:
        print(f"[recon] ลบคิวไม่ได้ {date_iso}: {e}", flush=True)


def _recon_deadline(date_iso: str, now: float) -> float:
    """รอ POS ของวันนั้นได้ถึงเมื่อไหร่ (epoch)

    🪤 เคสจริง 5 พ.ย. 69 — เจ้าของทักว่า "ถึงตอนนี้แล้วก็ยังไม่เทียบให้":
      เดิมตั้งเส้นตาย `now + RECON_MAX_WAIT` คือ 3 ชม. นับจาก **ตอนส่งรูปสมุด**
      แต่ใบ POS ของวันที่ D เข้าเมลตี 0-1 ของวัน D+1 และ importPosReports ลงตี 1-5
      → ส่งรูปตอนหัวค่ำ = หมดเวลาก่อนใบ POS จะออกหลายชั่วโมง
      แล้ว _recon_tick **ลบคิวทิ้ง** พร้อมขึ้น "ไม่เจอยอด POS — เทียบไม่ได้"
      = ไม่มีอะไรรออยู่อีกเลย วันนั้นจะไม่ถูกเทียบตลอดไป ทั้งที่ข้อมูลมาถึงในอีกไม่กี่ ชม.

    → รอถึง **07:30 ของวันถัดจากวันที่บนสมุด** (หลัง dailyRepair 07:00 ที่เก็บวันตกหล่น)
      ถ้าเลยจุดนั้นมาแล้ว (สมุดย้อนหลัง) ใช้ 3 ชม. ตามเดิม เพราะ POS ควรอยู่ในระบบแล้ว
      ไม่เดา ไม่เทียบข้ามวัน — แค่เลิกยอมแพ้ก่อนที่ข้อมูลจะมีโอกาสมาถึง"""
    base = now + RECON_MAX_WAIT
    try:
        nxt = date.fromisoformat(date_iso) + timedelta(days=1)
        due = datetime(nxt.year, nxt.month, nxt.day, 7, 30, tzinfo=TZ).timestamp()
    except Exception:
        return base
    return max(base, due)


def _recon_try_or_queue(group_id, date_iso, hw):
    """เข้าคิวเทียบยอดลง DB — 'ไม่ดึง POS สดตรงนี้' เพราะฟังก์ชันนี้รันในเวิร์กเกอร์สลิป (มีแค่ 2)
    ถ้าดึง POS สดจะบล็อกเวิร์กเกอร์นานตอนพีค → ให้เธรด recon เฉพาะ (_recon_scheduler_loop) ดึงมาเทียบแทน
    ตั้ง next_try=now → เธรด recon หยิบไปเทียบรอบถัดไปทันที (ภายในไม่กี่วิ) · เก็บ DB → ทน worker recycle"""
    now = time.time()
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO recon_pending(group_id,date_iso,cash,transfer,card,created_epoch,deadline_epoch,next_try_epoch) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(group_id,date_iso) DO UPDATE SET "
                "cash=excluded.cash, transfer=excluded.transfer, card=excluded.card, "
                "deadline_epoch=excluded.deadline_epoch, next_try_epoch=excluded.next_try_epoch",
                (group_id, date_iso, hw["cash"], hw["transfer"], hw["card"],
                 now, _recon_deadline(date_iso, now), now))   # next_try=now → เทียบรอบถัดไปทันที
            conn.commit()
        _wait_h = (_recon_deadline(date_iso, now) - now) / 3600
        print(f"[recon] {date_iso} เข้าคิวเทียบยอด — เธรด recon จะดึง POS มาเทียบให้ (รอได้ถึง ~{_wait_h:.1f} ชม.)", flush=True)
    except Exception as e:
        print(f"[recon] เข้าคิวไม่ได้ {date_iso}: {e}", flush=True)


def _recon_tick():
    """ตัวเดินตรวจคิวเทียบยอด — เรียกเป็นระยะจาก scheduler loop เดียว (ไม่สร้าง thread ต่อใบ)
    อ่านคิวจาก DB → ถึงคิวไหน POS เข้าแล้วก็เทียบ+ลบ, ยังไม่เข้าก็เลื่อนไปลองรอบหน้า, เกินเวลาก็ยอมแพ้
    DB-driven → ทำงานต่อได้แม้ worker เพิ่งรีสตาร์ท (ไม่พึ่ง state ในหน่วยความจำ)"""
    now = time.time()
    try:
        with _db() as conn:
            due = [dict(r) for r in conn.execute(
                "SELECT * FROM recon_pending WHERE next_try_epoch<=?", (now,)).fetchall()]
    except Exception as e:
        print(f"[recon] tick อ่านคิวไม่ได้: {e}", flush=True)
        return
    for r in due:
        gid, d = r["group_id"], r["date_iso"]
        hw = {k: _ledger_amt(r[k]) for k in ("cash", "transfer", "card")}   # NULL ใน DB = ไม่รู้ ไม่ใช่ 0
        pos = _fetch_pos_one(d)   # หา POS 'วันที่ตรงเป๊ะ' เท่านั้น — ไม่ถอยไปวันก่อนหน้า (กันเทียบข้ามวัน = เตือนหลอก)
        if pos:
            _recon_emit(gid, d, hw, pos)
            _recon_pending_del(gid, d)
        elif now >= float(r["deadline_epoch"] or 0):
            # รอ POS วันตรงจนหมดเวลาแล้วยังไม่มา → บอกตรงๆ ว่าเทียบไม่ได้ (ไม่เดา ไม่เทียบข้ามวัน)
            _push(gid, TextSendMessage(text=(
                f"📓 อ่านสมุดจดมือ {d}\nสด {hw['cash']:,.0f} · โอน {hw['transfer']:,.0f}"
                + (f" · บัตร {hw['card']:,.0f}" if hw['card'] else "")
                + f"\n⚠️ ไม่เจอยอด POS ของวันที่ {d} ในระบบ — เทียบไม่ได้"
                + "\n(รอจนเลยเวลาที่ใบ POS ควรเข้าระบบแล้ว — เช็กวันที่บนสมุด vs วันที่ POS)"
                + "\n👉 ถ้า POS เข้าทีหลัง ส่งรูปสมุดใบเดิมซ้ำได้เลย เดี๋ยวเทียบให้ใหม่")))
            _recon_pending_del(gid, d)
            print(f"[recon] {d} หมดเวลารอ POS ({RECON_MAX_WAIT/3600:.0f} ชม.) — ไม่เจอวันตรง เลิกรอ (ไม่เทียบข้ามวัน)", flush=True)
        else:
            try:
                with _db() as conn:
                    conn.execute("UPDATE recon_pending SET next_try_epoch=? WHERE group_id=? AND date_iso=?",
                                 (now + RECON_POS_WAIT, gid, d))
                    conn.commit()
            except Exception as e:
                print(f"[recon] เลื่อนคิวไม่ได้ {d}: {e}", flush=True)


# ══════════════════════════════════════════════════════════════════════════════
# LAYER 2 — PromptPay Slip Verify API
# ══════════════════════════════════════════════════════════════════════════════

def verify_with_promptpay(image_bytes: bytes) -> dict:
    if not PROMPTPAY_API_KEY:
        return {"verified": None, "error": "ไม่ได้ตั้งค่า PROMPTPAY_API_KEY"}
    try:
        resp = requests.post(
            "https://api.slipok.com/api/line/apikey/verify",
            headers={"x-authorization": PROMPTPAY_API_KEY},
            files={"files": ("slip.jpg", image_bytes, "image/jpeg")},
            timeout=10,
        )
        data = resp.json()
        if data.get("success"):
            d = data.get("data", {})
            return {"verified": True, "api_amount": d.get("amount"),
                    "api_ref": d.get("transRef"), "error": None}
        return {"verified": False, "error": data.get("message", "API ตอบว่าสลิปไม่ผ่าน")}
    except Exception as e:
        return {"verified": None, "error": f"เรียก API ไม่ได้: {str(e)[:60]}"}


# ══════════════════════════════════════════════════════════════════════════════
# LAYER 3 — Duplicate Reference Number Check
# ══════════════════════════════════════════════════════════════════════════════

_dup_lock = threading.Lock()   # กัน race ตอนเช็คซ้ำ+บันทึก เมื่อหลาย thread ทำพร้อมกัน
_postback_lock = threading.Lock()   # กันกดปุ่มยืนยันซ้ำ (atomic check-then-mark)


def _postback_once(token: str) -> bool:
    """คืน True ถ้าเป็นการกดปุ่มครั้งแรก (ควรทำงาน), False ถ้ากดซ้ำ (เคยทำแล้ว)
    ใช้ meta เก็บถาวร + lock ให้ atomic → กันกดรัว/หลายคนกดพร้อมกันแล้วทำงานซ้ำ (ทนรีสตาร์ท/หลาย worker)"""
    if not token:
        return True
    with _postback_lock:
        if _get_meta(f"pb_done:{token}"):
            return False
        _set_meta(f"pb_done:{token}", datetime.now(TZ).date().isoformat())   # เก็บวันที่ไว้ให้ cleanup ลบทีหลัง
        return True

# วันเวลาบนสลิปย้อนหลังได้ไม่เกินกี่วัน (สลิปถ่ายส่งวันเดียวกันเป็นปกติ · เผื่อส่งย้อนหลัง)
SLIP_DT_MAX_DAYS = int(os.environ.get("SLIP_DT_MAX_DAYS", "120"))


def _sane_slip_dt(dt):
    """รับ 'วันเวลาบนสลิป' เฉพาะที่สมเหตุผล — ไม่ใช่อนาคต และไม่เก่าเกิน SLIP_DT_MAX_DAYS
    คืน None ถ้าไม่สมเหตุผล = **ไม่รู้** (ดีกว่าเก็บค่าที่ผิด)

    🪤 เคสจริง 17 ก.ย. 26 12:59: สลิป K+ 350 บาท วันบนสลิป '17 ก.ย. 69' (= ค.ศ. 2026)
      แต่ในฐานข้อมูลมีใบเดิม ref เดียวกัน ยอดเดียวกัน เวลา 12:59:00 เหมือนกัน
      **แต่ปีเป็น 2024** → บอทเตือนว่า 'สลิปปลอม/ซ้ำ' โดยอ้างใบปี 2024 ที่ไม่มีอยู่จริง
      (เลข 69 ถูกอ่านเป็น 67 → 2567−543 = 2024 · หรือแปลง พ.ศ. พลาด)

    ⚖️ ของเดิม `save_slip` เก็บ `info['datetime']` จาก AI **ตรงๆ ไม่ตรวจอะไรเลย** ต่างจากเส้น
    เจ้าหนี้ที่มี `_sane_doc_date` มาตั้งแต่ §3.12 — ปีที่ผิดไป 2 ปีจึงลงฐานข้อมูลได้สบาย
    แล้วไปพังต่อ 2 ทาง: ตัวจับสลิปซ้ำ (`amount_time`) เทียบผิด · ข้อความเตือนอ้างวันที่ที่ไม่มีจริง
    📌 บทเรียน §3.23: พรอมป์ตคือการขอร้อง ไม่ใช่การรับประกัน — เรื่องเงินต้องมีตาข่ายในโค้ด"""
    if not dt:
        return None
    raw = str(dt).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            d = datetime.strptime(raw, fmt)
            break
        except ValueError:
            d = None
    if d is None:
        return None
    today = datetime.now(TZ).date()
    # เผื่ออนาคต 1 วัน: สลิปโอนข้ามเที่ยงคืน/เครื่องตั้งเวลาคลาด ยังถือว่าปกติ
    if d.date() > today + timedelta(days=1) or (today - d.date()).days > SLIP_DT_MAX_DAYS:
        print(f"[slip] ⚠️ วันเวลาบนสลิป {raw!r} ไม่สมเหตุผล (ห่างจากวันนี้เกิน {SLIP_DT_MAX_DAYS} วัน) "
              f"→ ไม่เก็บวันเวลา (ถือว่าไม่รู้) กันไปทำให้จับซ้ำ/เตือนผิด", flush=True)
        return None
    return raw


_TH_MONTHS = {"มค": 1, "กพ": 2, "มีค": 3, "เมย": 4, "พค": 5, "มิย": 6,
              "กค": 7, "สค": 8, "กย": 9, "ตค": 10, "พย": 11, "ธค": 12,
              "มกราคม": 1, "กุมภาพันธ์": 2, "มีนาคม": 3, "เมษายน": 4, "พฤษภาคม": 5, "มิถุนายน": 6,
              "กรกฎาคม": 7, "สิงหาคม": 8, "กันยายน": 9, "ตุลาคม": 10, "พฤศจิกายน": 11, "ธันวาคม": 12}
_EN_MONTHS = {m: i + 1 for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}


def _parse_slip_dt_text(text):
    """แปลง 'วันเวลาตามตัวอักษรบนสลิป' → ISO 'YYYY-MM-DDTHH:MM:SS' ด้วยโค้ด (ไม่พึ่ง AI แปลง)
    คืน None ถ้าแกะไม่ออก · ไม่ตรวจว่าสมเหตุผล (ให้ _sane_slip_dt ทำ)

    🪤 เคสจริง 8 ธ.ค. 69 23:58: สลิป K+ 339 บาท พิมพ์ '8 ธ.ค. 69' ชัดเจน
      แต่ AI แปลงเองได้ 2023-10-08 (ทั้งปีทั้งเดือนผิด) ตัวเก่งอ่านซ้ำก็ยังผิด → ช่องวันที่ว่าง
      → ให้ AI 'ลอกตัวอักษร' อย่างเดียว แล้วโค้ดแปลงเดือนไทย/พ.ศ. เอง (งานแปลงคือจุดที่ AI พลาด ไม่ใช่การอ่าน)
    ปี 2 หลัก: เลือกระหว่าง ค.ศ. 20xx / พ.ศ. 25xx ตัวที่ใกล้ปีนี้สุด (สลิปไทยพิมพ์ '69' · สลิปอังกฤษพิมพ์ '26')
    — นี่คือการอ่านปีที่พิมพ์อยู่จริง ไม่ใช่การเดาปีให้ (ไม่มีปีบนสลิป = คืน None)"""
    if not text:
        return None
    s = str(text).translate(str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")).strip()
    month = None
    m = re.search(r"(\d{1,2})\s*([ก-ฮะ-์\.]+|[A-Za-z]{3,})\s*(\d{2,4})", s)
    if m:
        name = m.group(2).replace(".", "")
        month = _TH_MONTHS.get(name) or _EN_MONTHS.get(name[:3].lower())
    if not month:
        m = re.search(r"(\d{1,2})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{2,4})", s)
        month = int(m.group(2)) if m else None
    if not m or not month:
        return None
    day, year = int(m.group(1)), int(m.group(3))
    this_year = datetime.now(TZ).year
    if year < 100:
        year = min((2000 + year, 2500 + year - 543), key=lambda y: abs(y - this_year))
    elif year >= 2400:
        year -= 543
    t = re.search(r"(\d{1,2})\s*[:.]\s*(\d{2})(?:\s*[:.]\s*(\d{2}))?", s[m.end():])
    hh, mm, ss = (int(t.group(1)), int(t.group(2)), int(t.group(3) or 0)) if t else (0, 0, 0)
    try:
        return datetime(year, month, day, hh, mm, ss).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _fix_dt_by_ref(dt_iso, ref):
    """แก้เดือน/ปีที่ AI อ่านผิดด้วยวันที่ที่ธนาคารฝังไว้ในเลขอ้างอิง — ตรรกะอยู่ที่ slip_match.fix_dt_by_ref (มีเทส)"""
    import slip_match
    fixed = slip_match.fix_dt_by_ref(dt_iso, ref, datetime.now(TZ).date())
    if fixed != dt_iso:
        print(f"[slip] วันที่: อ่านได้ {dt_iso!r} แต่เลขอ้างอิง {ref!r} บอกวันที่อื่น → ใช้ {fixed!r}", flush=True)
    return fixed


def resolve_slip_datetime(info: dict, image_bytes=None, dining=False, reread=None):
    """ตัดสิน 'วันเวลาบนสลิป' ให้จบในที่เดียว — ปลายน้ำทุกจุดเห็นค่าที่ผ่านตาข่ายแล้วเสมอ

    🪤 เคสจริง 12/11/2569 20:41: สลิปเขียน 12 พ.ย. 2569 แต่ AI อ่านเป็น 2023-11-12
      `_sane_slip_dt` มีอยู่แล้ว **แต่ถูกเรียกแค่ตอนเขียนลงฐาน** (`save_slip`)
      ฐานข้อมูลจึงไม่เสีย แต่สองจุดนี้ยังใช้ค่าดิบจาก AI:
        · find_duplicate (amount_time) → เอาปีผิดไปเทียบ จับคู่ผิดใบ
        · ข้อความที่เด้งในกลุ่ม         → โชว์ '2023-11-12' ให้คนอ่านเข้าใจผิด

    ลำดับ: ค่าจาก AI → ไม่ผ่านตาข่าย → ให้ 'ตัวเก่ง' (pro) อ่านซ้ำ → ยังไม่ผ่าน = ทิ้ง (ไม่รู้)
    ⚖️ **ไม่เดาปีให้** ถึงจะเดาถูกบ่อยก็ตาม — ถ้าวันหน้ามีคนเอาสลิปเก่ามาอ้างว่าเพิ่งจ่าย
       การ snap เป็นปีปัจจุบันคือบอทช่วยกลบหลักฐาน · ไม่รู้ แล้วให้คนดูเอง ปลอดภัยกว่า
    ยิง pro เฉพาะใบที่วันที่ไม่สมเหตุผล ไม่ใช่ทุกใบ — ค่าใช้จ่าย/เวลาเพิ่มเฉพาะเคสที่มีปัญหา
    reread = ฉีดได้ (เทส) · ค่าตั้งต้นคือ extract_slip_info ตัวจริง
    ตั้ง info['_dt_rejected'] ไว้ให้ build_verdict บอกคนอ่านว่า 'ทำไมช่องวันที่ว่าง' — ห้ามทิ้งเงียบ"""
    raw = info.get("datetime")
    # 🪤 11 ธ.ค. 69: ของเดิมใช้ตัวอักษรเฉพาะตอนค่าจาก AI 'ไม่สมเหตุผล' (เกิน SLIP_DT_MAX_DAYS)
    #   แต่ AI สลับวัน/เดือนแล้วยังอยู่ในกรอบได้ (สลิป '8/12/69' → 2026-08-12 ห่างแค่ 4 เดือน)
    #   = ผ่านตาข่ายเงียบๆ → ตัวอักษรบนสลิปแกะได้และสมเหตุผล ให้ชนะ AI เสมอ (แบบเดียวกับ _doc_date_of)
    _txt = info.get("datetime_text")
    from_text = _parse_slip_dt_text(_txt)
    if from_text and ":" not in str(_txt) and raw and len(str(raw)) >= 16:
        _t = str(raw)[11:19]                                   # ตัวอักษรไม่มีเวลา → ใช้เวลาจาก AI
        from_text = from_text[:10] + "T" + (_t if len(_t) == 8 else _t[:5] + ":00")
    if from_text and _sane_slip_dt(from_text) and from_text[:10] != str(raw or "")[:10]:
        print(f"[slip] วันที่: AI แปลงได้ {raw!r} แต่ตัวอักษรบนสลิป {_txt!r} = {from_text!r} → ใช้ตัวอักษร",
              flush=True)
        info["datetime"] = raw = from_text
    if raw and not _sane_slip_dt(raw):
        # ด่านถูกสุดก่อน: โค้ดแปลงจากตัวอักษรที่ AI ลอกมา (ไม่ต้องเรียก AI ซ้ำ)
        from_text = _parse_slip_dt_text(info.get("datetime_text"))
        if from_text and _sane_slip_dt(from_text):
            print(f"[slip] วันที่: AI แปลงได้ {raw!r} (ไม่สมเหตุผล) → แปลงจากตัวอักษรบนสลิป "
                  f"{info.get('datetime_text')!r} ได้ {from_text!r} → ใช้ค่านี้", flush=True)
            info["datetime"] = from_text
    if raw and not _sane_slip_dt(info.get("datetime")) and image_bytes:
        try:
            r2 = (reread or extract_slip_info)(image_bytes, retry=True, dining=dining) or {}
            dt2 = r2.get("datetime")
            if not _sane_slip_dt(dt2):
                dt2 = _parse_slip_dt_text(r2.get("datetime_text")) or dt2
            if dt2 and _sane_slip_dt(dt2):
                print(f"[slip] วันที่: รอบแรกอ่าน {raw!r} (ไม่สมเหตุผล) → โมเดลแรงอ่าน {dt2!r} ใช้ได้ → ใช้ค่าใหม่", flush=True)
                info["datetime"] = dt2
            else:
                print(f"[slip] วันที่: โมเดลแรงอ่านได้ {dt2!r} ก็ยังไม่สมเหตุผล → ทิ้ง (ถือว่าไม่รู้)", flush=True)
        except Exception as e:
            print(f"[slip] อ่านวันที่ซ้ำไม่สำเร็จ: {e} — ใช้ผลเดิม", flush=True)
    kept = _sane_slip_dt(info.get("datetime"))
    kept = _fix_dt_by_ref(kept, info.get("ref_number"))
    if raw and not kept:
        info["_dt_rejected"] = str(raw)
    info["datetime"] = kept
    return kept


def find_duplicate(group_id: str, info: dict):
    """หาความซ้ำ/ความผิดปกติเทียบกับใบก่อนหน้าในกรุ๊ป — คืน (type, prev_amount, prev)
    prev = dict ข้อมูลสลิปใบก่อนที่ตรง (sender/slip_datetime/ref_number/recorded_at) ไว้โชว์ว่าซ้ำกับใบไหน
    - ref_mismatch: เลขอ้างอิงเดียวกันแต่ยอดเงินไม่ตรง **และผู้โอนคนเดียวกัน** = ถูกตัดต่อ (ฟันธง)
    - ref_mismatch_unsure: เหมือนบน แต่ 'อ่านชื่อผู้โอนไม่ออกสักฝั่ง' → เตือนให้ตรวจ ไม่ฟันธง
    - ref: เลขอ้างอิงตรง + ยอดตรง = สลิปซ้ำจริง
    - amount_time: ยอดเงิน + วันเวลาบนสลิปตรงกัน 'และผู้โอนคนเดียวกัน' (กันกรณี ref อ่านเพี้ยน)
      *ถ้าผู้โอนคนละคน = ลูกค้าคนละโต๊ะบังเอิญจ่ายยอดเท่ากัน ไม่ใช่สลิปซ้ำ → ไม่เตือน (กัน false positive)"""
    ref    = info.get("ref_number")
    amount = float(info.get("amount") or 0)
    dt     = info.get("datetime")
    cur_s  = _norm_match_text((info.get("sender") or "").strip())
    with _db() as conn:
        if ref:
            row = conn.execute(
                "SELECT amount, sender, ref_number, slip_datetime, recorded_at FROM slips WHERE group_id=? AND ref_number=? ORDER BY id LIMIT 1",
                (group_id, ref)).fetchone()
            if row:
                prev = float(row["amount"] or 0)
                # ref เดียวกันแต่ 'คนละผู้โอน' = มักเป็นรหัสร้านค้า/รหัสธุรกรรมที่ซ้ำทุกใบ
                # (เช่น จ่ายบิล Krungthai/KBank รหัส EMPKB...ของร้าน) ลูกค้าหลายคนได้รหัสเดียวกัน
                # → ไม่ใช่สลิปซ้ำ/ตัดต่อ ข้ามไป (กัน false positive ปฏิเสธเงินลูกค้าจริง)
                prev_s = _norm_match_text((row["sender"] or "").strip())
                diff_sender = cur_s and prev_s and cur_s != prev_s
                if not diff_sender:
                    if amount and prev and abs(prev - amount) > 0.01:
                        # 🔴 เคสจริง 12/11/26 20:41: ลูกค้าโต๊ะ B7 สแกนจ่าย 851 (ตรงบิลเป๊ะ)
                        #    แต่ถูกฟันธงว่า 'สลิปถูกตัดต่อ' ต่อหน้าลูกค้า
                        #    รหัสบนสลิป Scan to Pay คือ 'EMP + รหัสร้านค้า + 005' = ซ้ำทุกใบที่จ่ายเข้าร้าน
                        #    ตัวกัน diff_sender ด้านบนมีไว้กันเคสนี้อยู่แล้ว **แต่มันต้องอ่านชื่อได้ทั้งสองฝั่ง**
                        #    ใบนั้นอ่านชื่อผู้โอนไม่ออก (cur_s ว่าง) → diff_sender เป็นเท็จ → หลุดมาฟันธง
                        # ⚖️ 'อ่านชื่อไม่ออก' ไม่ใช่หลักฐานว่าเป็นคนเดียวกัน — กล่าวหาว่าปลอมแปลงต้องมีหลักฐาน
                        #    ยังเตือนให้ตรวจเหมือนเดิม แค่ไม่ฟันธง (คนปลอมจริงชื่อยังอยู่บนสลิป → ยังจับได้)
                        if cur_s and prev_s:
                            return ("ref_mismatch", prev, dict(row))
                        return ("ref_mismatch_unsure", prev, dict(row))
                    return ("ref", None, dict(row))
        if amount and dt:
            row = conn.execute(
                "SELECT amount, sender, ref_number, slip_datetime, recorded_at FROM slips "
                "WHERE group_id=? AND amount=? AND slip_datetime=? ORDER BY id DESC LIMIT 1",
                (group_id, amount, dt)).fetchone()
            if row:
                prev_s = _norm_match_text((row["sender"] or "").strip())
                # ยอด+เวลาตรง แต่ 'คนละผู้โอน' → บังเอิญคนละบิลจ่ายยอดเท่ากัน ไม่ใช่สลิปซ้ำ
                # (อ่านชื่อไม่ได้สักฝั่ง = เตือนไว้ก่อนแบบ conservative)
                if cur_s and prev_s and cur_s != prev_s:
                    return (None, None, None)
                return ("amount_time", None, dict(row))
    return (None, None, None)


# ══════════════════════════════════════════════════════════════════════════════
# Verdict Builder
# ══════════════════════════════════════════════════════════════════════════════

_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")

def _norm_match_text(s: str) -> str:
    """normalize ข้อความ/เลขบัญชี ก่อนเทียบ PAYEE — กัน OCR เพี้ยนทำให้เทียบไม่ตรง:
    lower + แปลง ใ→ไ (OCR สับสนไม้ม้วน/ไม้มลายบ่อย) + เลขไทย ๔→4 (สลิปเขียน 'ซอย๔' บ้าง 'ซอย4' บ้าง)
    + ตัดช่องว่าง/ขีด/จุด/วงเล็บ/สแลช/ไม้ยมก
    เช่น 'ไส้ ย่างซอย ๔' / 'ใส้ย่าง' / '460-5949' → เทียบ substring กับ keyword ได้ทนขึ้น"""
    t = (s or "").lower().replace("ใ", "ไ").translate(_THAI_DIGITS)
    return re.sub(r"[\s\-\.\(\)/ๆ]", "", t)


def _payee_hay(info: dict) -> str:
    return _norm_match_text(f"{info.get('receiver') or ''} {info.get('receiver_account') or ''} {info.get('bank') or ''}")


# ยอมให้ชื่อร้านบนสลิป "เพี้ยนได้บ้าง" ก่อนตัดสินว่าไม่ใช่เงินร้าน
# เหตุจริง 19/08/26: OCR อ่าน 'ไส้ย่าง' เป็น 'ไส้บ้าง'/'ไยย่าง' → เทียบตรงตัวไม่ติด
#   → สลิปโอนเข้าร้าน 2 ใบ (120 + 897 = 1,017 บาท) ถูกตัดทิ้งเงียบๆ ว่า 'ไม่ใช่รายรับ'
# วัดกับของจริงแล้วช่องว่างกว้างมาก: ใบของร้าน 0.71–0.86 · ใบคนอื่น 0.15–0.31
#   → ตั้งเกณฑ์ 0.65 ยังห่างจากใบคนอื่นเกินเท่าตัว (ปรับได้ทาง env ถ้าเจอเคสแปลก)
_PAYEE_FUZZY_MIN = float(os.environ.get("PAYEE_FUZZY_MIN", "0.65"))

def _kw_hit(kw: str, hay: str) -> bool:
    """คีย์เวิร์ดนี้อยู่ใน 'ปลายทางบนสลิป' ไหม — ตรงตัวก่อน ถ้าไม่ติดค่อยยอมให้เพี้ยนเล็กน้อย
    ⚠️ คีย์เวิร์ดสั้น (<5) หรือเป็นตัวเลขล้วน (เลขบัญชี) ต้องตรงเป๊ะเท่านั้น —
       เลขบัญชีเพี้ยนหลักเดียวคือคนละบัญชี ห้ามเดา"""
    k = _norm_match_text(kw)
    if not k or not hay:
        return False
    if k in hay:
        return True
    if len(k) < 5 or k.isdigit():
        return False
    n = len(k)
    for w in (n - 1, n, n + 1):          # เผื่อ OCR ทำตัวอักษรหาย/เกิน 1 ตัว
        if w < 4:
            continue
        for i in range(0, len(hay) - w + 1):
            if difflib.SequenceMatcher(None, k, hay[i:i + w]).ratio() >= _PAYEE_FUZZY_MIN:
                print(f"[payee] เข้าแบบใกล้เคียง: '{hay[i:i + w]}' ≈ '{k}'", flush=True)
                return True
    return False


def _payee_matches(info: dict) -> bool:
    """ปลายทางบนสลิปตรงกับบัญชีร้านไหม (เทียบกับ PAYEE_KEYWORDS) — ถ้าไม่ตั้งค่าไว้ถือว่าผ่าน"""
    if not PAYEE_KEYWORDS:
        return True
    hay = _payee_hay(info)
    return any(_kw_hit(k, hay) for k in PAYEE_KEYWORDS)


def _slip_account_label(info: dict):
    """จับว่าสลิปโอนเข้าบัญชีไหน (ตาม PAYEE_ACCOUNTS) — คืน label หรือ None ถ้าไม่ตรง/ไม่ได้ตั้งค่า"""
    if not PAYEE_ACCOUNTS:
        return None
    hay = _payee_hay(info)
    for label, kws in PAYEE_ACCOUNTS:
        if any(_kw_hit(k, hay) for k in kws):
            return label
    return None


# ป้ายกำกับ "ใบแจ้งรายการ (บิลร้าน)" — บิลกระดาษของร้านเอง ไม่ใช่หลักฐานว่ามีเงินเข้า
# เคสจริง 30/08/26: บิลมีชื่อร้านอยู่บนหัวใบ → AI ใส่มาเป็น receiver → ตรง PAYEE_ACCOUNTS
#   → ถูกนับเป็นรายรับ 'ซ้ำ' กับสลิปที่ลูกค้าโอนจริงของโต๊ะเดียวกัน
# ทำไมไม่มีใครเห็น: find_duplicate ต้องมีทั้ง amount และ datetime ตรงกัน — บิลไม่มีเวลาโอน
#   จึงไม่เข้าเงื่อนไขจับซ้ำเลยสักทาง ยอดวันนั้นเกินจริงแบบเงียบสนิท
# เหมือน _INTERNAL_MARK: ต้องหน้าตาต่างจากใบข้ามปกติ เพราะตัวกู้สลิป 'ห้ามดึงกลับเข้าเป็นรายรับ'
_BILL_MARK = "📋 ใบแจ้งรายการ (บิลร้าน)"


def _is_store_bill(info: dict) -> bool:
    """รูปนี้เป็น 'บิลร้านล้วน' (ไม่มีสลิปโอนอยู่ในรูป) ไหม — ถ้าใช่ ห้ามนับเป็นรายรับทุกกลุ่ม

    ต้นฉบับเดียวของกติกานี้ — ใช้ทั้งตอนรับรูป (_process_image_event) และตอนกู้สลิป (recover)
    สองเส้นที่ต้องให้ผลเหมือนกันแต่คนละโค้ด จะแยกจากกันวันใดวันหนึ่ง

    เงื่อนไขแคบไว้ก่อน: AI ต้องชี้ว่าเป็นบิล 'และ' ชี้ว่าไม่ใช่สลิป —
    รูปที่มีสลิปโอนอยู่ด้วย (ถ่ายคู่บิล) AI ตอบ is_slip=true อยู่แล้ว จึงไม่โดนด่านนี้
    ห้ามเดาจาก 'ไม่มีเลขอ้างอิง' หรือ 'ไม่มีชื่อผู้โอน' — สลิปจริงที่อ่านได้ไม่ครบก็หน้าตาแบบนั้น
    แล้วจะกลายเป็นตัดเงินลูกค้าทิ้ง ซึ่งแพงกว่านับเกิน (บทเรียน 19/08: ตัดทิ้ง 1,017 บาท)"""
    return bool(info.get("is_bill")) and not info.get("is_slip", False)


# ป้ายกำกับใบที่เป็น "ย้ายเงินระหว่างบัญชีร้านเอง" — ต้องหน้าตาต่างจากใบข้ามปกติ
# เพราะตัวกู้สลิปต้องรู้ว่า "ห้ามดึงกลับเข้าเป็นรายรับ" (ปลายทางเป็นบัญชีร้านจริง แต่ไม่ใช่เงินใหม่)
_INTERNAL_MARK = "🔁 โอนระหว่างบัญชีร้านเอง"


def _internal_transfer_label(info: dict):
    """โอนจาก 'บัญชีร้าน' ไป 'บัญชีร้าน' ด้วยกันเอง → ย้ายกระเป๋า ไม่ใช่รายได้ใหม่ (คืน label ต้นทาง)

    เคสจริง 20/08/26: ใบ 873 บาท (บจก.ไส้ย่างซอย4 xxx-x-x2481-x → พิมนภัทร์&สุวัฒน์ xxx-x-x4612-x)
    ถูกนับเป็นรายรับ เพราะกติกาเดิมดูแค่ "ปลายทางตรงบัญชีร้านไหม" ไม่เคยดูฝั่งต้นทาง
    → เงินก้อนนี้เป็นรายรับตั้งแต่ลูกค้าโอนเข้าบัญชีแรกแล้ว นับอีกรอบ = ยอดวันนั้นเกินจริง

    ยืนยันด้วย 'เลขบัญชี' ฝั่งผู้โอนเท่านั้น ห้ามใช้ชื่อ —
    คีย์เวิร์ดชื่อมีคำอย่าง 'สุวัฒน'/'บุญเรือง' ซึ่งเป็นชื่อคนไทยทั่วไป
    ลูกค้าจริงที่บังเอิญชื่อซ้ำจะโดนตัดรายรับทิ้งเงียบๆ (พลาดแบบนี้แพงกว่านับเกิน)"""
    if not PAYEE_ACCOUNTS or _slip_account_label(info) is None:
        return None                      # ปลายทางไม่ใช่บัญชีร้าน → คนละเรื่อง (ร้านจ่ายออก) ปล่อยทางเดิมจัดการ
    hay = _norm_match_text(f"{info.get('sender') or ''} {info.get('account') or ''}")
    if not hay:
        return None
    for label, kws in PAYEE_ACCOUNTS:
        for k in kws:
            k = k.strip()
            if k.isdigit() and len(k) >= 4 and k in hay:
                return label
    return None


def _kw_hit_any_payee(text: str) -> bool:
    """ข้อความนี้มีคีย์เวิร์ดบัญชีร้านอยู่ไหม (ใช้ตรวจว่าชื่อร้านไปโผล่ผิดฝั่ง)"""
    hay = _norm_match_text(text)
    if not hay:
        return False
    if any(_kw_hit(k, hay) for k in PAYEE_KEYWORDS):
        return True
    return any(_kw_hit(k, hay) for _, kws in PAYEE_ACCOUNTS for k in kws)


def _is_income(info: dict) -> bool:
    """สลิปนี้เป็น 'รายรับ' (โอนเข้าบัญชีร้าน) ไหม — ตรง PAYEE_KEYWORDS หรือ PAYEE_ACCOUNTS อย่างใดอย่างหนึ่ง"""
    hay = _payee_hay(info)
    if any(_kw_hit(k, hay) for k in PAYEE_KEYWORDS):
        return True
    return _slip_account_label(info) is not None


def build_verdict(info: dict, promptpay: dict, dup_type=None, prev_amount=None, prev=None) -> dict:
    issues = []
    fraud_score = info.get("fraud_score", 0)

    # AI 'สงสัยว่าปลอม' = เตือนให้ตรวจเท่านั้น (⚠️ WARN) ไม่ฟันธง FAIL —
    # เพราะตรวจจากรูปถ่ายจอไม่แม่น ออกหลอกบ่อย (false positive) ทำให้เสี่ยงปฏิเสธเงินลูกค้าจริง
    # ฟันธง 'ปลอม/ตัดต่อ' (🔴 FAIL) เฉพาะสัญญาณที่เชื่อถือได้จริง = เลขอ้างอิงซ้ำแต่ยอดต่าง (ref_mismatch) ด้านล่าง
    if fraud_score >= 40:
        issues.append(f"🟡 AI พบจุดน่าสงสัย (คะแนน {fraud_score}/100) — โปรดตรวจก่อนรับ (ไม่ฟันธงว่าปลอม)")
        for r in info.get("fraud_reasons", []):
            issues.append(f"   • {r}")

    if promptpay.get("verified") is False:
        issues.append(f"🔴 PromptPay API: ไม่ผ่านการตรวจสอบ ({promptpay.get('error','')})")
    elif promptpay.get("verified") is True:
        api_amt  = promptpay.get("api_amount")
        slip_amt = info.get("amount")
        if api_amt and slip_amt and abs(float(api_amt) - float(slip_amt)) > 0.01:
            issues.append(f"🔴 ยอดเงินไม่ตรง: สลิปแสดง {slip_amt} แต่ API พบ {api_amt} บาท")

    # บรรทัด "ซ้ำกับใบไหน" — โชว์ผู้โอน/เวลา/เลขอ้างอิงของสลิปใบก่อนที่ตรง ให้ตรวจสอบง่าย
    def _dup_ref_line(p):
        if not p:
            return ""
        ptime = p.get("slip_datetime") or p.get("recorded_at") or "-"
        return f"\n   ↳ ซ้ำกับใบก่อน: {p.get('sender') or '-'} · เวลา {ptime} · อ้างอิง {p.get('ref_number') or '-'}"

    if dup_type in ("ref_mismatch", "ref_mismatch_unsure"):
        cur_amt  = f"{float(info.get('amount') or 0):,.2f}"
        prev_amt = f"{float(prev_amount or 0):,.2f}"
        if dup_type == "ref_mismatch":
            issues.append(f"🔴 เลขอ้างอิงเดียวกับสลิปใบก่อน ผู้โอนคนเดียวกัน แต่ยอดเงินไม่ตรง! "
                          f"(ใบก่อน {prev_amt} / ใบนี้ {cur_amt} บาท) → สลิปถูกตัดต่อ!{_dup_ref_line(prev)}")
        else:
            # อ่านชื่อผู้โอนไม่ออก → บอกให้ตรวจ พร้อมบอก 'วิธีตรวจ' ที่ใช้ได้จริงหน้าร้าน
            issues.append(f"🟡 เลขอ้างอิงซ้ำกับใบก่อน แต่ยอดไม่ตรง "
                          f"(ใบก่อน {prev_amt} / ใบนี้ {cur_amt} บาท) — และอ่านชื่อผู้โอนไม่ออก "
                          f"จึงยังบอกไม่ได้ว่าเป็นคนเดียวกัน{_dup_ref_line(prev)}\n"
                          f"   ↳ สลิป Scan to Pay ใช้ 'รหัสร้านค้า' เป็นเลขอ้างอิง ซ้ำกันทุกใบอยู่แล้ว "
                          f"→ เช็กว่า **ยอดตรงบิล** และ **ปลายทางเป็นบัญชีร้าน** พอ")
    elif dup_type == "ref":
        issues.append(f"🔴 เลขอ้างอิง {info.get('ref_number')} เคยถูกส่งมาแล้ว! (สลิปซ้ำ){_dup_ref_line(prev)}")
    elif dup_type == "amount_time":
        issues.append(f"🔴 ยอด {info.get('amount')} บาท + วันเวลา + ผู้โอนเดียวกับสลิปใบก่อนหน้า → น่าจะเป็นสลิปซ้ำ (โปรดตรวจสอบ){_dup_ref_line(prev)}")

    # วันเวลาบนสลิปถูกตาข่ายปัดตก → บอกให้รู้ว่า 'ทำไมช่องวันที่ว่าง' และอะไรไม่กระทบ
    if info.get("_dt_rejected"):
        issues.append(f"🟡 อ่านวันเวลาบนสลิปไม่ได้ (AI อ่านเป็น {info['_dt_rejected']} ซึ่งไม่สมเหตุผล) "
                      f"→ ไม่เก็บวันเวลา และไม่ใช้ตรวจสลิปซ้ำ\n"
                      f"   ↳ ยอดเงิน · ผู้โอน · ปลายทาง ไม่ได้พึ่งวันที่ ส่วนนั้นยังเชื่อได้ตามปกติ")

    # ข้อมูลไม่ครบ / ถูกตัด-บัง (เคสซ่อนปลายทาง ฯลฯ)
    receiver_missing = not (info.get("receiver") or info.get("receiver_account"))
    if info.get("cropped"):
        issues.append("🟡 สลิปอาจถูกตัด/ครอป หรือมีบางส่วนถูกบัง — โปรดตรวจสอบข้อมูลให้ครบ")
    if not info.get("amount"):
        issues.append("🟡 อ่านจำนวนเงินบนสลิปไม่ได้ — โปรดตรวจสอบ")

    # ปลายทาง: ถ้ามองไม่เห็น = อาจถูกบัง / ถ้าเห็นแต่ไม่ตรงบัญชีร้าน = อาจโอนผิดบัญชี
    if PAYEE_KEYWORDS and receiver_missing:
        issues.append("🟡 มองไม่เห็นบัญชีปลายทางในสลิป (อาจถูกตัด/บัง) — โปรดตรวจว่าโอนเข้าบัญชีร้านจริง")
    elif not _payee_matches(info):
        issues.append(f"🟡 บัญชีปลายทางไม่ตรงกับบัญชีร้าน ({info.get('receiver') or '?'} {info.get('receiver_account') or ''}) — โปรดตรวจสอบก่อนรับเงิน")

    critical = sum(1 for i in issues if i.startswith("🔴"))
    warning  = sum(1 for i in issues if i.startswith("🟡"))
    status   = "FAIL" if critical > 0 else ("WARN" if warning > 0 else "PASS")

    amount_str = f"{float(info.get('amount', 0)):,.2f}" if info.get("amount") else "?"
    sender = info.get("sender") or "?"
    dt     = info.get("datetime") or "?"
    bank   = info.get("bank") or ""
    receiver = info.get("receiver") or ""
    ref    = info.get("ref_number") or "-"

    # ปลายทาง = ชื่อผู้รับ + ธนาคารผู้รับ (อย่างใดอย่างหนึ่งหรือทั้งคู่ ถ้าไม่มีเลย = ?)
    dest = " / ".join(p for p in (receiver, bank) if p) or "?"

    base_info = (
        f"👤 ผู้โอน: {sender}\n"
        f"💰 จำนวน: {amount_str} บาท\n"
        f"📅 วันเวลา: {dt}\n"
        f"🏦 ปลายทาง: {dest}\n"
        f"🔖 อ้างอิง: {ref}"
    )

    if status == "PASS":
        api_note = " ✅ ผ่าน API" if promptpay.get("verified") else ""
        group_msg = f"✅ สลิปผ่านการตรวจสอบ{api_note}\n─────────────────\n{base_info}"
        admin_msg = None
    elif status == "WARN":
        issue_text = "\n".join(issues)
        group_msg  = (f"⚠️ สลิปผ่าน แต่มีจุดน่าสังเกต\n─────────────────\n{base_info}\n"
                      f"─────────────────\n{issue_text}\nกรุณาแจ้ง Admin ตรวจสอบเพิ่มเติม")
        # ไม่ DM admin สำหรับ WARN (กลุ่มเห็น alert ผ่าน reply อยู่แล้ว + ประหยัดโควต้า push)
        admin_msg  = None
    else:
        issue_text = "\n".join(issues)
        group_msg  = (f"🚨 ตรวจพบสลิปต้องสงสัย!\n─────────────────\n{base_info}\n"
                      f"─────────────────\n{issue_text}\n⛔ กรุณาอย่ายืนยันการรับเงินก่อนตรวจสอบ")
        # พาดหัวต้องตรงกับสิ่งที่ 'พิสูจน์ได้' — ไม่ใช่เหมาว่าปลอมทุกกรณี
        # เคสจริง 17 ก.ย. 26: ใบเดิมส่งซ้ำ (ref+ยอดตรงกันเป๊ะ) ขึ้นพาดหัว 'สลิปปลอม'
        #   เจ้าของอ่านแล้วตกใจ ทั้งที่เป็นเงินจริง 350 บาทที่ส่งมาสองรอบ
        # ⚖️ เตือนเกินจริงบ่อยๆ = พนักงานเลิกอ่าน แล้ววันที่ปลอมจริงจะไม่มีใครสนใจ
        _dup_only = dup_type in ("ref", "amount_time") and not any("ตัดต่อ" in i for i in issues)
        # ⚠️ unsure = 'เลขอ้างอิงซ้ำ แต่พิสูจน์ไม่ได้ว่าคนเดียวกัน' — ไม่ใช่ตัดต่อ และไม่ใช่สลิปซ้ำ
        #    (ยอดไม่ตรง = คนละรายการ บอทนับเป็นเงินเข้าตามปกติ) จึงต้องมีพาดหัวของตัวเอง
        _head = ("🚨 [ALERT] สลิปถูกตัดต่อ" if dup_type == "ref_mismatch"
                 else "⚠️ [ALERT] เลขอ้างอิงซ้ำ — ขอให้ตรวจยอดกับบิล" if dup_type == "ref_mismatch_unsure"
                 else "⚠️ [ALERT] สลิปส่งซ้ำ (ยอด+เลขอ้างอิงตรงกับใบก่อน)" if _dup_only
                 else "🚨 [ALERT] สลิปต้องสงสัย")
        admin_msg  = (f"{_head} — จาก {sender}\n"
                      f"จำนวน: {amount_str} บาท | อ้างอิง: {ref}\n─────────────────\n{issue_text}\n"
                      + ("👉 ถ้าเป็นใบเดิมที่ส่งซ้ำ ไม่ต้องทำอะไร — บอทไม่นับซ้ำให้แล้ว"
                         if _dup_only else "กรุณาดำเนินการทันที"))

    return {"status": status, "issues": issues, "group_msg": group_msg, "admin_msg": admin_msg}


# ══════════════════════════════════════════════════════════════════════════════
# Storage & Report
# ══════════════════════════════════════════════════════════════════════════════

def save_slip(group_id: str, info: dict, verdict_status: str, message_id: str = None, slip_date: str = None,
              recorded_at: str = None):
    today       = slip_date or datetime.now(TZ).date().isoformat()
    # กู้ย้อนหลังต้องคงเวลาเดิมของใบไว้ ไม่ใช่เวลาที่กดกู้ — ไม่งั้นลำดับในรายงานเพี้ยน
    recorded_at = recorded_at or datetime.now(TZ).strftime("%H:%M:%S")
    with _db() as conn:
        rid = conn.insert_returning_id(
            "INSERT INTO slips (group_id, slip_date, sender, amount, bank, ref_number, slip_datetime, verdict, recorded_at, account_label, message_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (group_id, today, info.get("sender"), float(info.get("amount") or 0),
             info.get("bank"), info.get("ref_number"), _sane_slip_dt(info.get("datetime")), verdict_status, recorded_at,
             _slip_account_label(info), message_id)
        )
        conn.execute("INSERT INTO groups (group_id) VALUES (?) ON CONFLICT DO NOTHING", (group_id,))
        # รูปเดียวกันนี้เคยถูกบันทึกว่า 'พลาด' ไว้ (อ่านรอบแรกไม่ออก แล้วอ่านซ้ำผ่าน) → ล้างแถวพลาดทิ้ง
        # ไม่งั้นลิสต์ 'ใบที่ถูกข้าม' จะมีของที่บันทึกไปแล้วค้างอยู่ ทำให้ดูเหมือนเงินหาย
        # (เคสจริง 19/08/26: เจ้าของไล่เช็ค 12 ใบ ปรากฏว่า 4 ใบเป็นแถวค้างแบบนี้)
        if message_id:
            conn.execute("DELETE FROM image_misses WHERE group_id=? AND message_id=?", (group_id, message_id))
        conn.commit()
    return rid


def _slip_message_seen(group_id: str, message_id: str) -> bool:
    """รูปนี้ (message_id เดียวกัน) เคยถูกบันทึกเป็นสลิปในกรุ๊ปนี้แล้วหรือยัง — กัน LINE ส่ง webhook ซ้ำ/รีสตาร์ทแล้วนับซ้ำ"""
    if not message_id:
        return False
    with _db() as conn:
        return conn.execute(
            "SELECT 1 FROM slips WHERE group_id=? AND message_id=? LIMIT 1",
            (group_id, message_id)).fetchone() is not None


def _msg_once(message_id: str, kind: str) -> bool:
    """True = เห็น message_id นี้ครั้งแรก (ทำต่อได้) · False = เคยเห็นแล้ว (กัน LINE webhook redelivery ทำงานซ้ำ)
    ใช้กับ event ที่ไม่มี dedup ในตัว (เช่น 'จอง') — เก็บใน meta คีย์ msgonce:kind:id (cleanup ทิ้งใน _cleanup_old_data)"""
    if not message_id:
        return True
    key = f"msgonce:{kind}:{message_id}"
    with _db() as conn:
        if conn.execute("SELECT 1 FROM meta WHERE key=? LIMIT 1", (key,)).fetchone():
            return False
        conn.execute("INSERT INTO meta (key,value) VALUES (?,?) ON CONFLICT DO NOTHING",
                     (key, datetime.now(TZ).date().isoformat()))
        conn.commit()
    return True


def record_image_miss(group_id: str, reason: str, detail: str = None, message_id: str = None):
    """บันทึกรูปที่รับเข้ามาแต่ไม่ได้กลายเป็นสลิป (reason='notslip' อ่านไม่ออก/ไม่ใช่สลิป, 'error' พัง, 'notincome' ข้ามไม่ใช่รายรับ)
    detail = ยอด/ปลายทาง (ไว้ดูใบที่ถูกข้าม) · message_id = ไว้ 'ย้อนกลับไปอ่านรูปนั้นใหม่' ตอนยอดไม่ตรง
    — ห้าม throw ซ้อน (best-effort)"""
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO image_misses (group_id, stat_date, reason, recorded_at, detail, message_id) VALUES (?,?,?,?,?,?)",
                (group_id, datetime.now(TZ).date().isoformat(), reason,
                 datetime.now(TZ).strftime("%H:%M:%S"), detail, message_id)
            )
            conn.commit()
    except Exception as e:
        print(f"[miss] record failed group={group_id}: {e}", flush=True)


def _slip_amount_exists(group_id: str, slip_date: str, amount: float) -> bool:
    """มีสลิปยอดนี้ของวันนี้อยู่แล้วไหม — ใช้กันบันทึกซ้ำตอนกู้ใบเก่าที่ไม่มีรหัสรูปให้เทียบ"""
    with _db() as conn:
        row = conn.execute(
            "SELECT 1 FROM slips WHERE group_id=? AND slip_date=? AND ABS(amount-?)<0.01 LIMIT 1",
            (group_id, slip_date, float(amount))).fetchone()
    return row is not None


def num_or_zero(s) -> float:
    """'1,017.00' → 1017.0 · อ่านไม่ได้คืน 0 (ใช้กับ detail ที่เราเขียนเอง)"""
    try:
        return float(str(s).replace(",", "").strip())
    except (TypeError, ValueError):
        return 0.0


def recover_missed_slips(group_id: str, report_date: str = None, limit: int = None) -> str:
    """ย้อนกลับไปอ่าน 'รูปที่พลาด' ของวันนั้นใหม่ แล้วบันทึกใบที่อ่านได้ให้อัตโนมัติ

    ทำไมต้องมี: เวลายอดสลิปกับยอดโอนจริงไม่ตรง คนต้องมานั่งไล่หาเองว่าใบไหนหลุด
    แล้วกรอกมือ — ซึ่งพลาดง่ายและมักลงผิดวัน (คำสั่งเพิ่มมือลงเป็น 'วันนี้' เสมอ)
    ตัวนี้ใช้ message_id ที่เก็บไว้ตอนพลาด ดึงรูปเดิมจาก LINE มาอ่านใหม่ด้วยโมเดลตัวเก่ง
    แล้วลงวันให้ตรงกับ 'วันที่รับรูป' ไม่ใช่วันที่กดกู้

    ข้อจำกัดที่ต้องรู้: LINE เก็บไฟล์รูปไว้ไม่นาน (ราวๆ 2 สัปดาห์) เกินนั้นจะได้ 410 กู้ไม่ได้"""
    d = report_date or (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
    with _db() as conn:
        # เอาทั้งใบที่มีรหัสรูป (กู้ด้วยการอ่านรูปใหม่) และใบ 'ไม่ใช่รายรับ' ที่มีบันทึกยอด/ปลายทาง
        # (กู้จากบันทึกได้เลย ไม่ต้องใช้รูป — ใบเก่าก่อนระบบเก็บรหัสรูปจึงยังกู้ได้)
        # ดึงมาทั้งหมด แล้วค่อยคัดในลูป — เดิมกรอง "ไม่มีรหัสรูป" ทิ้งใน SQL เลย
        # ผลคือใบพวกนั้นหายไปจากผลลัพธ์เงียบๆ (เคสจริง 21/08/26: ตกหล่น 17 ใบ แต่ผลกู้ไม่พูดถึงสักคำ
        # เจ้าของอ่านแล้วนึกว่าตรวจครบแล้ว) → ต้องนับและบอกว่ากู้ไม่ได้เพราะอะไร
        rows = conn.execute(
            "SELECT id, reason, recorded_at, detail, message_id FROM image_misses "
            "WHERE group_id=? AND stat_date=? AND reason IN ('notslip','notincome') ORDER BY id",
            (group_id, d)).fetchall()
    # เพดานมีไว้คุมค่า 'อ่านรูปด้วย AI' เท่านั้น — ใบที่กู้จากบันทึกไม่เสียค่าอะไร ห้ามเอามานับ
    # (เคสจริง 20/08/26: นับรวมกันหมด ใบที่ไม่ต้องใช้ AI กินโควตาจนไม่เคยไปถึงใบที่ต้องอ่านจริง
    #  พิมพ์ซ้ำกี่รอบก็ขึ้น 'ยังเหลืออีก 2 ใบ' เท่าเดิมตลอด = วนไม่จบ)
    capped, ocr_used, noimg = 0, 0, 0
    if not rows:
        return (f"📭 วันที่ {d} ไม่มีใบที่พอจะกู้ได้\n"
                    "(ใบที่พลาดวันนั้นไม่มีทั้งรหัสรูปและบันทึกยอด — ต้องกรอกมือ)")

    added, gone, still, skipped, notmine = [], 0, 0, 0, 0
    for r in rows:
        mid = r["message_id"]
        # ใบที่เคยตัดสินว่า "ย้ายเงินระหว่างบัญชีร้านเอง" — ห้ามดึงกลับเข้าเป็นรายรับ
        # (ปลายทางเป็นบัญชีร้านจริง ตัวเช็ครายรับจะบอกว่า "ใช่" ทุกครั้ง ถ้าไม่ดักตรงนี้จะวนกลับมานับซ้ำ)
        if (r["detail"] or "").startswith(_INTERNAL_MARK):
            notmine += 1
            continue
        # ใบที่เคยตัดสินว่าเป็น "ใบแจ้งรายการ (บิลร้าน)" — ห้ามดึงกลับเข้าเป็นรายรับ
        # เหตุผลเดียวกับ _INTERNAL_MARK: ชื่อร้านอยู่บนหัวบิล ตัวเช็ครายรับจะบอกว่า "ใช่" ทุกครั้ง
        # และทางลัด 'ตัดสินใหม่จาก detail' ข้างล่างก็ยัด is_slip=True ให้เองด้วย
        if (r["detail"] or "").startswith(_BILL_MARK):
            notmine += 1
            continue
        if not mid and not (r["reason"] == "notincome" and r["detail"]):
            noimg += 1          # ไม่มีทั้งรหัสรูปและบันทึกยอด → กู้ไม่ได้จริงๆ ต้องกรอกมือ
            continue
        if mid and _slip_message_seen(group_id, mid):   # กู้ไปแล้ว/บันทึกไปแล้ว — ห้ามนับซ้ำ
            skipped += 1
            continue

        # ทางลัดสำหรับใบที่ 'อ่านออกแล้ว แต่ตัดสินว่าไม่ใช่เงินร้าน' —
        # ตอนบันทึกพลาดเราเก็บยอด+ปลายทางไว้ใน detail แล้ว จึงตัดสินใหม่ได้เลย
        # ไม่ต้องโหลดรูป ไม่ต้องยิง AI ซ้ำ (เร็วกว่าเป็นสิบเท่า และไม่เสียค่าอ่าน)
        # ใช้ได้ผลจริงหลังแก้ตัวเทียบชื่อร้าน: ใบที่เคยตกเพราะ OCR อ่านชื่อเพี้ยนจะกลับเข้ามาเอง
        if r["reason"] == "notincome" and r["detail"]:
            _m = re.match(r"\s*([\d,]+(?:\.\d+)?)\s*→\s*(.+)$", r["detail"])
            if _m:
                _parts = [p.strip() for p in _m.group(2).split("/")]
                _info = {"amount": num_or_zero(_m.group(1)),
                         "receiver": _parts[0] if _parts else None,
                         "receiver_account": _parts[1] if len(_parts) > 1 else None,
                         "bank": _parts[2] if len(_parts) > 2 else None,
                         "is_slip": True}
                if _info["amount"] > 0 and _is_income(_info):
                    if not mid and _slip_amount_exists(group_id, d, _info["amount"]):
                        skipped += 1      # ไม่มีรหัสรูปให้เทียบ → กันซ้ำด้วยวัน+ยอดแทน
                        continue
                    _info["sender"] = _info.get("sender") or "(กู้ย้อนหลัง)"
                    save_slip(group_id, _info, "PASS", message_id=mid, slip_date=d,
                              recorded_at=r["recorded_at"])
                    added.append((_info["receiver"] or "?", _info["amount"], r["recorded_at"] or "-"))
                else:
                    notmine += 1        # อ่านออกแล้ว แต่ปลายทางไม่ใช่บัญชีร้านจริงๆ
                continue

        if limit and ocr_used >= limit:
            capped += 1
            continue
        ocr_used += 1
        try:
            content = line_bot_api.get_message_content(mid)
            image_bytes = b"".join(chunk for chunk in content.iter_content())
        except Exception as e:
            if _is_content_gone(e):
                gone += 1
            else:
                print(f"[recover] โหลดรูปไม่ได้ msg={mid}: {str(e)[:100]}", flush=True)
                gone += 1
            continue
        try:
            info = extract_slip_info(image_bytes, retry=True)   # ใช้โมเดลตัวเก่งเลย รอบนี้มีเวลา
        except Exception as e:
            print(f"[recover] อ่านไม่สำเร็จ msg={mid}: {str(e)[:100]}", flush=True)
            still += 1
            continue
        # อ่านซ้ำแล้วได้ความว่าเป็นบิลร้าน → ไม่ใช่เงินเข้า (prompt รอบสองเอนไปทาง is_slip=true
        # จึงต้องมีด่านนี้ ไม่งั้นบิลที่เคยข้ามถูกแล้วจะถูกกู้กลับมาเป็นรายรับ)
        if _is_store_bill(info):
            notmine += 1
            continue
        amount = float(info.get("amount") or 0)
        if not info.get("is_slip", False) or amount <= 0:
            still += 1
            continue
        income_only = INCOME_ONLY or (group_id in INCOME_ONLY_GROUPS)
        if income_only and PAYEE_ACCOUNTS and _slip_account_label(info) is None:
            still += 1                                  # ยังตัดสินว่าไม่ใช่เงินร้าน → ไม่ยัดเข้าไปเอง
            continue
        if _internal_transfer_label(info):
            notmine += 1                                # ย้ายเงินระหว่างบัญชีร้านเอง — ไม่ใช่เงินใหม่
            continue
        save_slip(group_id, info, "PASS", message_id=mid, slip_date=d,
                  recorded_at=r["recorded_at"])            # ← ลงวัน+เวลาเดิม ไม่ใช่ตอนกดกู้
        added.append((info.get("sender") or "?", amount, r["recorded_at"] or "-"))

    if not added and not gone and not still and not notmine and not noimg:
        return f"✅ วันที่ {d} ไม่มีอะไรต้องกู้ (ใบที่พลาดถูกบันทึกไปแล้วทั้งหมด)"
    lines = [f"🔁 กู้สลิปที่อ่านไม่ออก ({d})", "━━━━━━━━━━━━━"]
    if added:
        tot = sum(a[1] for a in added)
        lines.append(f"✅ กู้เข้าระบบแล้ว {len(added)} ใบ · รวม {tot:,.2f} บาท")
        for sender, amt, at in added:
            lines.append(f"   • {sender} | {amt:,.2f} บาท | {at}")
    if still:   lines.append(f"🟡 อ่านใหม่แล้วยังไม่ออก {still} ใบ (น่าจะเป็นรูปทั่วไป ไม่ใช่สลิป)")
    if notmine: lines.append(f"↪️ ไม่ใช่เงินเข้าร้าน {notmine} ใบ (โอนเข้าบัญชีอื่น — ถูกต้องแล้วที่ไม่นับ)")
    if gone:    lines.append(f"⏳ รูปหมดอายุใน LINE แล้ว {gone} ใบ — กู้ไม่ได้ ต้องกรอกมือ")
    if skipped: lines.append(f"↩️ ข้าม {skipped} ใบ (บันทึกไปแล้ว)")
    if noimg:   lines.append(f"🗒️ กู้อัตโนมัติไม่ได้ {noimg} ใบ (ไม่มีรหัสรูปเก็บไว้ — รูปเข้ามาก่อนระบบเริ่มเก็บรหัส)\n"
                             f"   ถ้าในนั้นมีสลิปจริง ต้องเปิดดูรูปในกลุ่มแล้ว 'เพิ่มสลิป <ยอด>' เอง")
    if capped:  lines.append(f"⚠️ ยังเหลืออีก {capped} ใบที่ต้องอ่านรูปด้วย AI (จำกัดรอบละ {limit}) — พิมพ์ 'กู้สลิป {d}' ซ้ำได้")
    lines.append("━━━━━━━━━━━━━")
    if added:
        lines.append(f"👉 พิมพ์ 'สรุป {d}' เพื่อดูยอดหลังกู้")
    return "\n".join(lines)


def build_skipped_list(group_id: str, report_date: str = None) -> str:
    """รายการใบที่ถูกข้าม 'ไม่ใช่รายรับ' (โอนเข้าบัญชีที่ไม่ตรง PAYEE) พร้อมยอด+ปลายทาง
    ไว้เช็กว่าใบที่ข้ามเป็นเงินร้านจริงไหม (ถ้าใช่ = ต้องเพิ่มบัญชีใน PAYEE_ACCOUNTS)"""
    d = report_date or datetime.now(TZ).date().isoformat()
    with _db() as conn:
        rows = conn.execute(
            "SELECT recorded_at, detail FROM image_misses "
            "WHERE group_id=? AND stat_date=? AND reason='notincome' ORDER BY id", (group_id, d)).fetchall()
    if not rows:
        return f"📭 วันที่ {d} ไม่มีใบที่ถูกข้าม (ไม่ใช่รายรับ)"
    lines = [f"⏭️ ใบที่ถูกข้าม — ไม่ตรงบัญชีร้าน ({d})", f"ทั้งหมด {len(rows)} ใบ", "━━━━━━━━━━━━━"]
    for r in rows:
        lines.append(f"{r['recorded_at'] or '-'}  {r['detail'] or '(ไม่มีรายละเอียด)'}")
    lines += ["━━━━━━━━━━━━━", "ℹ️ ใบไหนเป็นบัญชีร้านจริง → แจ้งเพิ่มใน PAYEE_ACCOUNTS จะได้นับเป็นรายรับ"]
    return "\n".join(lines)


def _content_heartbeat_lines(report_date: str) -> list:
    """บรรทัด 'สัญญาณชีพ' ของฝั่งคอนเทนต์ ต่อท้ายรายงาน 00:30 (คืน [] = ไม่ต้องต่อท้าย)

    กติกาที่ห้ามพัง: **ดึงตัวเลขไม่ได้ ต้องไม่ทำให้รายงานทั้งฉบับหาย** — รายงานสลิปสำคัญกว่า
    ตัวเลขคอนเทนต์เสมอ จึงกลืน error ทุกชนิดแล้วขึ้น ⚠️ แทน (ความเงียบคือศัตรูตัวจริง:
    ไม่มีบรรทัดนี้เลย = แยกไม่ออกว่า 'ปิดฟีเจอร์' หรือ 'ดึงไม่ได้')"""
    if not CONTENT_HEARTBEAT_URL:
        return []
    head = ["", "━━━━━━━━━━━━━", "🫀 สัญญาณชีพคอนเทนต์เมื่อวาน"]
    try:
        r = requests.get(CONTENT_HEARTBEAT_URL, timeout=CONTENT_HEARTBEAT_TIMEOUT)
        if r.status_code >= 400:
            return head + [f"⚠️ ดึงตัวเลขไม่ได้ (HTTP {r.status_code})"]
        hb = r.json()
        if not isinstance(hb, dict):
            return head + ["⚠️ ดึงตัวเลขไม่ได้ (รูปแบบข้อมูลไม่ใช่ JSON object)"]
    except Exception as e:
        print(f"[heartbeat] ดึงไม่สำเร็จ: {str(e)[:120]}", flush=True)
        return head + [f"⚠️ ดึงตัวเลขไม่ได้ ({str(e)[:60]})"]

    def _num(key):
        try:
            return int(float(hb.get(key)))
        except (TypeError, ValueError):
            return None

    planned, posted = _num("planned"), _num("posted")
    failed, images  = _num("failed"), _num("images")
    out = list(head)
    # วันที่ของตัวเลขต้องตรงกับวันที่รายงาน — ไม่ตรง = bridge ค้างวันเก่า (เงียบแบบที่เคยโดนมาแล้ว)
    hb_date = str(hb.get("date") or "").strip()
    if hb_date and hb_date != report_date:
        out.append(f"⚠️ ตัวเลขเป็นของวันที่ {hb_date} ไม่ใช่ {report_date} — bridge อาจค้าง")
    if planned is None and posted is None:
        out.append("⚠️ ไม่มีตัวเลขยิงคอนเทนต์ในคำตอบ")
    else:
        line = f"ยิงคอนเทนต์ {posted if posted is not None else '?'}/{planned if planned is not None else '?'} ชิ้น"
        if hb.get("holiday"):
            line += f" · วันหยุดร้าน ({hb['holiday']})"
        out.append(line)
    # failed คือช่องที่จับ 'เรียก AI ไม่สำเร็จ' — เคสเงียบ 7 วันรอบก่อนโผล่ตรงนี้
    if failed:
        out.append(f"🚨 เรียก AI ไม่สำเร็จ {failed} ชิ้น")
    if images is not None:
        out.append(f"รูปเข้า Drive {images} รูป")
    # โมเดลเปลี่ยนเองโดยไม่มีใครสั่ง = ผู้ให้บริการปลดโมเดลเก่า — ต้องเห็นก่อนระบบพัง ไม่ใช่หลังพัง 7 วัน
    if hb.get("model"):
        out.append(f"โมเดล: {hb['model']}")
    if hb.get("version"):
        out.append(f"bridge: {hb['version']}")
    return out


def build_daily_report(group_id: str, report_date: str = None) -> str:
    report_date = report_date or datetime.now(TZ).date().isoformat()
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM slips WHERE group_id=? AND slip_date=? ORDER BY id",
            (group_id, report_date)
        ).fetchall()
        miss_rows = conn.execute(
            "SELECT reason, COUNT(*) c FROM image_misses WHERE group_id=? AND stat_date=? GROUP BY reason",
            (group_id, report_date)
        ).fetchall()
    slips = [dict(r) for r in rows]
    miss_counts = {r["reason"]: r["c"] for r in miss_rows}
    misses    = sum(miss_counts.values())            # รูปที่รับมาแต่ไม่ได้บันทึกเป็นสลิป
    notincome = miss_counts.get("notincome", 0)      # ข้ามเพราะไม่ใช่รายรับ (ตั้งใจข้าม ไม่ใช่ตกหล่น)
    lost      = miss_counts.get("notslip", 0) + miss_counts.get("error", 0)  # ตกหล่นจริง
    received  = len(slips) + misses                  # รับรูปทั้งหมด (ไว้กระทบยอดนับมือ)

    # กระทบยอด: รับรูปกี่ใบ / อ่านเป็นสลิป(รายรับ)กี่ใบ / ตกหล่น / ข้ามไม่ใช่รายรับ
    def _recon_lines():
        if misses == 0:
            return []
        out = ["", "─────────────────",
               f"ℹ️ รับรูป {received} | บันทึกเป็นรายรับ {len(slips)} | ตกหล่น {lost} | ข้ามไม่ใช่รายรับ {notincome}"]
        if lost:
            detail = []
            if miss_counts.get("notslip"):
                detail.append(f"อ่านไม่ออก/ไม่ใช่สลิป {miss_counts['notslip']}")
            if miss_counts.get("error"):
                detail.append(f"ประมวลผลพลาด {miss_counts['error']}")
            out.append("   ตกหล่น: " + ", ".join(detail) + " — ตามดูใบที่บอทไม่ตอบ")
        return out

    # สัญญาณชีพคอนเทนต์ — ต่อท้ายเฉพาะกลุ่มที่ตั้งไว้ (กลุ่มอื่นไม่เกี่ยว ไม่ต้องเห็น)
    hb_lines = _content_heartbeat_lines(report_date) if group_id == CONTENT_HEARTBEAT_GROUP else []

    if not slips:
        if misses:
            return ("\n".join([f"📊 รายงานสรุปประจำวัน {report_date}",
                               "─────────────────",
                               "ไม่มีสลิปที่อ่านได้"] + _recon_lines() + hb_lines))
        # วันที่ไม่มีสลิปเลย ก็ยังต้องเห็นสัญญาณชีพ (ไม่งั้นวันที่เงียบสองฝั่งพร้อมกันจะไม่มีใครรู้)
        return "\n".join([f"📊 ไม่มีสลิปวันที่ {report_date}"] + hb_lines)

    total  = sum(float(s.get("amount") or 0) for s in slips)
    passed = sum(1 for s in slips if s.get("verdict") == "PASS")
    warned = sum(1 for s in slips if s.get("verdict") == "WARN")
    failed = sum(1 for s in slips if s.get("verdict") == "FAIL")
    pass_amt = sum(float(s.get("amount") or 0) for s in slips if s.get("verdict") == "PASS")
    warn_amt = sum(float(s.get("amount") or 0) for s in slips if s.get("verdict") == "WARN")
    fail_amt = sum(float(s.get("amount") or 0) for s in slips if s.get("verdict") == "FAIL")
    icons  = {"PASS": "✅", "WARN": "⚠️", "FAIL": "🚨"}

    lines = [
        f"📊 รายงานสรุปประจำวัน {report_date}",
        "─────────────────",
        f"รวมทั้งหมด {len(slips)} รายการ | {total:,.2f} บาท",
        f"✅ ผ่าน {passed} รายการ | {pass_amt:,.2f} บาท",
        f"⚠️ น่าสงสัย {warned} รายการ | {warn_amt:,.2f} บาท",
        f"🚨 ปลอม {failed} รายการ | {fail_amt:,.2f} บาท", "",
    ]
    # แยกยอดตามบัญชีรับเงิน (ไม่รวมสลิปปลอม) — เฉพาะเมื่อตั้ง PAYEE_ACCOUNTS
    if PAYEE_ACCOUNTS:
        acct = {}
        for s in slips:
            if s.get("verdict") == "FAIL":
                continue
            lbl = s.get("account_label") or "ไม่ระบุบัญชี"
            acct[lbl] = acct.get(lbl, 0.0) + float(s.get("amount") or 0)
        if acct:
            lines.append("💳 แยกตามบัญชี (ไม่รวมปลอม):")
            for lbl, amt in acct.items():
                lines.append(f"• {lbl}: {amt:,.2f} บาท")
            lines.append("")
    for i, s in enumerate(slips, 1):
        amt  = f"{float(s.get('amount', 0)):,.2f}" if s.get("amount") else "?"
        icon = icons.get(s.get("verdict", ""), "❓")
        lines.append(f"{i}. {icon} {s.get('sender','?')} | {amt} บาท | {s.get('recorded_at','')}")
    lines += _recon_lines()
    lines += _dining_report_lines(group_id, report_date)
    lines += hb_lines
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════════════
# ระบบกระทบบิล-สลิป (โอนขาด/เกิน) — เฉพาะ DINING_GROUPS
#   บิลร้าน (ใบแจ้งรายการ) เข้าคิว → สลิปโอนเข้ามาจับคู่ (รูปเดียว=เทียบตรง / แยกรูป=FIFO ตามเวลา)
#   โอนเกิน → สะสมเข้า 'ยอดทริป' (เงียบ) ; โอนขาด > DINING_SHORT_BAHT → เตือนในกลุ่ม
#   รีเซ็ตยอดเมื่อพนักงานพิมพ์ 'เก็บครบแล้ว' (ยืนยันเก็บเงินครบ)
# ══════════════════════════════════════════════════════════════════════════════

_dining_lock = threading.Lock()   # กัน 2 สลิป (หลาย worker) จับคู่บิลค้างใบเดียวกันพร้อมกัน

def _dining_enabled(group_id: str) -> bool:
    return group_id in DINING_GROUPS

def _dining_balance(group_id: str) -> float:
    try:
        return float(_get_meta(f"dining_balance:{group_id}") or 0)
    except (TypeError, ValueError):
        return 0.0

def _dining_set_balance(group_id: str, value: float):
    _set_meta(f"dining_balance:{group_id}", f"{value:.2f}")

def _minutes_since(hhmmss: str):
    """กี่นาทีผ่านมาแล้วจากเวลา HH:MM:SS (วันนี้) — ใช้เช็คบิลค้างหมดอายุ; อ่านไม่ได้คืน None"""
    try:
        now = datetime.now(TZ)
        t   = datetime.strptime(hhmmss, "%H:%M:%S").time()
        bdt = now.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
        return (now - bdt).total_seconds() / 60.0
    except Exception:
        return None

def _dining_bill_seen(group_id: str, message_id: str) -> bool:
    """รูปบิลนี้ (message_id เดียวกัน) เคยเก็บแล้วหรือยัง — กัน LINE ส่ง webhook ซ้ำ/รีสตาร์ทแล้วนับซ้ำ"""
    if not message_id:
        return False
    with _db() as conn:
        return conn.execute("SELECT 1 FROM dining_bills WHERE group_id=? AND message_id=? LIMIT 1",
                            (group_id, message_id)).fetchone() is not None

def _dining_save_bill(group_id: str, amount: float, table_no, message_id, bill_date: str = None):
    d = bill_date or datetime.now(TZ).date().isoformat()
    with _db() as conn:
        conn.execute(
            "INSERT INTO dining_bills (group_id, bill_date, table_no, amount, recorded_at, message_id, matched) "
            "VALUES (?,?,?,?,?,?,0)",
            (group_id, d, table_no, float(amount),
             datetime.now(TZ).strftime("%H:%M:%S"), message_id))
        conn.commit()

def _dining_after_slip(group_id: str, info: dict, slip_date: str = None):
    """หลังบันทึกสลิปรายรับ → เทียบกับบิลร้าน
    คืน dict {note, pair_id, table_no, short} ถ้าโอนขาด (ไว้เด้งปุ่มเคลียร์โต๊ะนั้น) ; ไม่งั้น None
    โอนเกิน/พอดี = สะสมเข้ายอดทริป เงียบ. best-effort — ไม่ throw ออกไปกระทบ flow หลัก"""
    if not _dining_enabled(group_id):
        return None
    try:
        slip_amt = float(info.get("amount") or 0)
        if slip_amt <= 0:
            return None
        today = slip_date or datetime.now(TZ).date().isoformat()
        bill_amt, table_no, source = None, None, None
        if float(info.get("bill_total") or 0) > 0:
            # บิลอยู่ในรูปเดียวกับสลิป → เทียบตรง (แม่นสุด ไม่ต้องเดาคู่)
            bill_amt = float(info["bill_total"])
            table_no = info.get("bill_table")
            source   = "รูปเดียว"
        else:
            # จับคู่บิลค้าง — ล็อกกัน 2 สลิป (หลาย worker) จับใบเดียวกันพร้อมกัน
            with _dining_lock, _db() as conn:
                # หมดอายุบิลค้างที่เกินกรอบเวลา (จ่ายสด/ไม่มีสลิป) ทิ้งก่อน กันไปจับคู่ผิด
                for r in conn.execute(
                        "SELECT id, recorded_at FROM dining_bills "
                        "WHERE group_id=? AND bill_date=? AND matched=0", (group_id, today)).fetchall():
                    g = _minutes_since(r["recorded_at"])
                    if g is not None and g > DINING_MATCH_MIN:
                        conn.execute("UPDATE dining_bills SET matched=2 WHERE id=?", (r["id"],))
                # 1) จับ 'ยอดตรงเป๊ะ' ก่อน (เคสปกติ: สแกน QR บิลจ่ายเต็มจำนวน)
                #    → กันจับคู่สลับลำดับเมื่อสลิปประมวลผลเสร็จไม่เรียงกัน (หลาย worker / Gemini เร็ว-ช้าไม่เท่า)
                row = conn.execute(
                    "SELECT id, table_no, amount FROM dining_bills "
                    "WHERE group_id=? AND bill_date=? AND matched=0 AND ABS(amount-?)<0.01 ORDER BY id LIMIT 1",
                    (group_id, today, slip_amt)).fetchone()
                if not row:
                    # 2) ไม่มียอดตรง = ลูกค้าโอนเกิน/ขาดจริง → จับบิลค้างเก่าสุด (FIFO)
                    row = conn.execute(
                        "SELECT id, table_no, amount FROM dining_bills "
                        "WHERE group_id=? AND bill_date=? AND matched=0 ORDER BY id LIMIT 1",
                        (group_id, today)).fetchone()
                if row:
                    bill_amt = float(row["amount"])
                    table_no = row["table_no"]
                    source   = "ยอดตรง" if abs(bill_amt - slip_amt) < 0.01 else "จับคู่เวลา"
                    conn.execute("UPDATE dining_bills SET matched=1 WHERE id=?", (row["id"],))
                conn.commit()
        if bill_amt is None:
            return None   # ไม่มีบิลให้เทียบ (เช่น หลังเที่ยงคืน/จ่ายสด) → บันทึกสลิปเฉยๆ
        diff = round(slip_amt - bill_amt, 2)
        with _db() as conn:
            pair_id = conn.insert_returning_id(
                "INSERT INTO dining_pairs (group_id, pair_date, table_no, bill_amount, slip_amount, diff, recorded_at, source, collected, slip_id) "
                "VALUES (?,?,?,?,?,?,?,?,0,?)",
                (group_id, today, table_no, bill_amt, slip_amt, diff,
                 datetime.now(TZ).strftime("%H:%M:%S"), source, info.get("_slip_id")))
            conn.commit()
        tbl = f"โต๊ะ {table_no}" if table_no else "บิลนี้"
        if diff <= -DINING_SHORT_BAHT:
            # โอนขาด → หักออกจากยอดสะสมทันที + ปุ่มเก็บส่วนต่าง
            bal = round(_dining_balance(group_id) + diff, 2)
            _dining_set_balance(group_id, bal)
            note = (f"⚠️ โอนขาด! {tbl}\n─────────────────\n"
                    f"บิล {bill_amt:,.2f} / โอน {slip_amt:,.2f}\n"
                    f"ขาด {abs(diff):,.2f} บาท\n"
                    f"ยอดสะสมทริป: {bal:+,.2f} บาท\n"
                    f"👇 เก็บส่วนต่างจากลูกค้าแล้ว กดปุ่มเคลียร์โต๊ะนี้")
            return {"kind": "under", "note": note, "pair_id": pair_id, "table_no": table_no, "short": abs(diff)}
        if diff >= DINING_SHORT_BAHT:
            # โอนเกิน → 'ยังไม่' เก็บเข้าทริป รอพนักงานยืนยันว่าเกินจริงหรือบอทอ่านผิด
            note = (f"⚠️ โอนเกิน! {tbl}\n─────────────────\n"
                    f"บิล {bill_amt:,.2f} / โอน {slip_amt:,.2f}\n"
                    f"เกิน {diff:,.2f} บาท\n"
                    f"👇 ลูกค้าโอนเกินจริง หรือ บอทอ่านผิด?")
            return {"kind": "over", "note": note, "pair_id": pair_id, "table_no": table_no, "over": diff}
        return None   # พอดี → เงียบ
    except Exception as e:
        print(f"[dining] match error group={group_id}: {e}", flush=True)
        return None

def _dining_compare_and_push(group_id: str, info: dict):
    """จับคู่บิล-สลิป (เรียกแบบหน่วงเวลา) — ถ้าโอนขาด push เตือน+ปุ่มเคลียร์เข้ากลุ่ม
    หน่วงไว้เพื่อรอบิลที่ส่งไล่ๆ กันถูกอ่านเข้าคิวครบก่อนจับคู่ (กันจับคู่สลับลำดับ). best-effort"""
    try:
        res = _dining_after_slip(group_id, info)
        if not res:
            return
        if res["kind"] == "over":
            card = _dining_over_card(res["pair_id"], res["table_no"], res["over"])
        else:
            card = _dining_clear_card(res["pair_id"], res["table_no"], res["short"])
        _push(group_id, [TextSendMessage(text=res["note"]), card])
    except Exception as e:
        if _is_not_member_error(e):
            _mark_group_left(group_id)
        print(f"[dining] delayed compare/push error group={group_id}: {e}", flush=True)


# คิวหน่วงจับคู่บิล-สลิป — ใช้ thread เดียวเดินตรวจ แทน threading.Timer ต่อสลิป
# (Timer ต่อใบ = สร้าง thread ต่อสลิป ตอนพีคสลิปรัวๆ → thread พุ่ง → memory เกิน/restart)
_dining_q = []                       # [(due_epoch, group_id, info), ...]
_dining_q_lock = threading.Lock()

def _dining_schedule(group_id: str, info: dict):
    """ตั้งคิวจับคู่บิล-สลิปแบบหน่วง DINING_MATCH_DELAY วิ (เก็บในลิสต์ ให้ scheduler เดียวดึงไปทำ)"""
    with _dining_q_lock:
        _dining_q.append((time.time() + DINING_MATCH_DELAY, group_id, info))

def _dining_scheduler_loop():
    """thread เดียวเดินตรวจคิวทุก ~5 วิ — ถึงเวลาแล้วค่อยจับคู่+เตือน (ประหยัด thread/memory กว่า Timer ต่อใบ)"""
    while True:
        try:
            now = time.time()
            with _dining_q_lock:
                due = [x for x in _dining_q if x[0] <= now]
                if due:
                    _dining_q[:] = [x for x in _dining_q if x[0] > now]
            for _due, gid, info in due:
                _dining_compare_and_push(gid, info)
        except Exception as e:
            print(f"[dining-sched] loop error: {e}", flush=True)
        time.sleep(5)


def _recon_scheduler_loop():
    """เธรดของตัวเองสำหรับเดินตรวจคิวเทียบยอด POS↔จดมือ — 'แยกจากงานสลิป/จับคู่บิล'
    เพราะ _recon_tick ดึง POS ผ่าน HTTP (อาจช้า) → ถ้าปนเธรดหลักจะบล็อกงานสลิป/บิลตอนพีค · ตรวจทุก ~30 วิ"""
    while True:
        try:
            if RECON_GROUPS:
                _recon_tick()
        except Exception as e:
            print(f"[recon] tick error: {e}", flush=True)
        time.sleep(30)


def build_dining_summary(group_id: str, report_date: str = None) -> str:
    d   = report_date or datetime.now(TZ).date().isoformat()
    bal = _dining_balance(group_id)
    with _db() as conn:
        pairs = [dict(r) for r in conn.execute(
            "SELECT * FROM dining_pairs WHERE group_id=? AND pair_date=? ORDER BY id",
            (group_id, d)).fetchall()]
        pending = conn.execute(
            "SELECT COUNT(*) c FROM dining_bills WHERE group_id=? AND matched=0",
            (group_id,)).fetchone()["c"]
    shorts    = [p for p in pairs if p["diff"] <= -DINING_SHORT_BAHT]
    uncleared = [p for p in shorts if not p["collected"]]
    cleared   = [p for p in shorts if p["collected"]]
    lines = [f"🧾 กระทบบิล-สลิป {d}",
             "─────────────────",
             f"จับคู่ได้ {len(pairs)} คู่ | โอนขาด {len(shorts)} คู่ (เคลียร์แล้ว {len(cleared)})",
             f"ยอดสะสมทริป: {bal:+,.2f} บาท",
             f"บิลค้างยังไม่จับคู่: {pending} ใบ"]
    if uncleared:
        lines += ["─────────────────", "⚠️ ยังไม่เคลียร์ (ต้องเก็บส่วนต่าง):"]
        for p in uncleared:
            tbl = f"โต๊ะ {p['table_no']}" if p["table_no"] else "บิล"
            lines.append(f"• {tbl} ({p['recorded_at']}): บิล {p['bill_amount']:,.2f} / โอน {p['slip_amount']:,.2f} → ขาด {abs(p['diff']):,.2f}")
        lines.append("ℹ️ เคลียร์ทีละโต๊ะได้จากปุ่มใต้ข้อความเตือนตอนสลิปเข้า")
    lines += ["─────────────────", "👇 สิ้นวันเก็บครบทุกโต๊ะแล้ว กดปุ่มปิดยอดทริป (หรือพิมพ์ 'เก็บครบแล้ว')"]
    return "\n".join(lines)

def _dining_report_lines(group_id: str, d: str):
    """บรรทัดสรุปบิล-สลิปของวันนั้น (ต่อท้ายรายงานสรุปประจำวัน) — ไม่มีคู่ = []"""
    if not _dining_enabled(group_id):
        return []
    with _db() as conn:
        pairs = [dict(r) for r in conn.execute(
            "SELECT * FROM dining_pairs WHERE group_id=? AND pair_date=? ORDER BY id",
            (group_id, d)).fetchall()]
    if not pairs:
        return []
    shorts    = [p for p in pairs if p["diff"] <= -DINING_SHORT_BAHT]
    uncleared = [p for p in shorts if not p["collected"]]
    net    = sum(p["diff"] for p in pairs)
    out = ["", "─────────────────",
           f"🧾 บิล-สลิป: จับคู่ {len(pairs)} คู่ | สุทธิ {net:+,.2f} บาท",
           f"โอนขาด {len(shorts)} คู่ (ยังไม่เคลียร์ {len(uncleared)})"]
    for p in uncleared:
        tbl = f"โต๊ะ {p['table_no']}" if p["table_no"] else "บิล"
        out.append(f"   ⚠️ {tbl}: บิล {p['bill_amount']:,.2f}/โอน {p['slip_amount']:,.2f} ขาด {abs(p['diff']):,.2f}")
    return out

def _dining_clear_card(pair_id, table_no, short) -> TemplateSendMessage:
    """การ์ดปุ่มเคลียร์ 'โต๊ะนั้น' โดยเฉพาะ — เด้งมากับข้อความเตือนโอนขาด (กดเมื่อเก็บส่วนต่างครบ)"""
    tbl = f"โต๊ะ {table_no}" if table_no else "บิลนี้"
    return TemplateSendMessage(
        alt_text=f"ยืนยันเก็บส่วนต่าง {tbl}",
        template=ButtonsTemplate(
            title=f"เคลียร์ {tbl}",
            text=f"เก็บส่วนต่าง {short:,.2f} บาท จากลูกค้าครบแล้ว?",
            actions=[PostbackAction(label="✅ เก็บครบแล้ว", data=f"dining_clear:{pair_id}")],
        ),
    )


def _dining_clear_pair(event, group_id: str, pair_id: int):
    """เคลียร์โอนขาด 'เฉพาะโต๊ะนั้น' (เก็บส่วนต่างครบ) → ตัดยอดขาดของคู่นี้ออกจากยอดสะสม"""
    with _db() as conn:
        row = conn.execute("SELECT table_no, diff, collected FROM dining_pairs WHERE id=? AND group_id=?",
                           (pair_id, group_id)).fetchone()
        if not row:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="⚠️ ไม่พบรายการนี้แล้ว"))
            return
        if row["collected"]:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="⚠️ โต๊ะนี้เคลียร์ไปแล้ว ไม่ต้องกดซ้ำครับ"))
            return
        conn.execute("UPDATE dining_pairs SET collected=1 WHERE id=?", (pair_id,))
        conn.commit()
    diff = float(row["diff"])
    bal  = round(_dining_balance(group_id) - diff, 2)   # diff ติดลบ → ตัดยอดขาดออก = ยอดสะสมเพิ่มขึ้น
    _dining_set_balance(group_id, bal)
    confirmer = get_display_name(event.source)
    tbl = f"โต๊ะ {row['table_no']}" if row["table_no"] else "บิลนี้"
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=(f"✅ เคลียร์ {tbl} แล้ว (โดย {confirmer})\n"
              f"เก็บส่วนต่าง +{abs(diff):,.2f} บาท\n"
              f"ยอดสะสมคงเหลือ: {bal:+,.2f} บาท")))


def _dining_over_card(pair_id, table_no, over) -> TemplateSendMessage:
    """การ์ดยืนยัน 'โอนเกิน' — ให้พนักงานเลือก: เกินจริง(เก็บทริป) / บอทอ่านผิด(ใช้ยอดบิล)"""
    tbl = f"โต๊ะ {table_no}" if table_no else "บิลนี้"
    return TemplateSendMessage(
        alt_text=f"ยืนยันโอนเกิน {tbl}",
        template=ButtonsTemplate(
            title=f"โอนเกิน {tbl}",
            text=f"เกิน {over:,.2f} บาท — ลูกค้าโอนเกินจริง หรือบอทอ่านผิด?",
            actions=[
                PostbackAction(label="✅ โอนเกินจริง (เก็บทริป)", data=f"dining_over_keep:{pair_id}"),
                PostbackAction(label="🔧 บอทอ่านผิด (ใช้ยอดบิล)", data=f"dining_over_fix:{pair_id}"),
            ],
        ),
    )


def _dining_over_keep(event, group_id: str, pair_id: int):
    """พนักงานยืนยัน 'ลูกค้าโอนเกินจริง' → เก็บส่วนเกินเข้ายอดสะสมทริป"""
    with _db() as conn:
        row = conn.execute("SELECT table_no, diff, collected FROM dining_pairs WHERE id=? AND group_id=?",
                           (pair_id, group_id)).fetchone()
        if not row:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="⚠️ ไม่พบรายการนี้แล้ว")); return
        if row["collected"]:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="⚠️ รายการนี้ยืนยันไปแล้ว ไม่ต้องกดซ้ำครับ")); return
        conn.execute("UPDATE dining_pairs SET collected=1 WHERE id=?", (pair_id,))
        conn.commit()
    diff = float(row["diff"])   # บวก (เกิน)
    bal  = round(_dining_balance(group_id) + diff, 2)
    _dining_set_balance(group_id, bal)
    confirmer = get_display_name(event.source)
    tbl = f"โต๊ะ {row['table_no']}" if row["table_no"] else "บิลนี้"
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=(f"✅ {tbl} โอนเกินจริง — เก็บเข้าทริป +{diff:,.2f} บาท (โดย {confirmer})\n"
              f"ยอดสะสมทริป: {bal:+,.2f} บาท")))


def _dining_over_fix(event, group_id: str, pair_id: int):
    """พนักงานยืนยัน 'บอทอ่านผิด' → แก้ยอดสลิปในตาราง slips ให้เท่ายอดบิล (ยอดรับถูกต้อง)"""
    with _db() as conn:
        row = conn.execute(
            "SELECT table_no, diff, bill_amount, slip_amount, slip_id, collected FROM dining_pairs WHERE id=? AND group_id=?",
            (pair_id, group_id)).fetchone()
        if not row:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="⚠️ ไม่พบรายการนี้แล้ว")); return
        if row["collected"]:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="⚠️ รายการนี้แก้ไปแล้ว ไม่ต้องกดซ้ำครับ")); return
        conn.execute("UPDATE dining_pairs SET collected=1, diff=0 WHERE id=?", (pair_id,))
        fixed = False
        if row["slip_id"]:
            conn.execute("UPDATE slips SET amount=? WHERE id=? AND group_id=?",
                         (float(row["bill_amount"]), row["slip_id"], group_id))
            fixed = True
        conn.commit()
    confirmer = get_display_name(event.source)
    tbl = f"โต๊ะ {row['table_no']}" if row["table_no"] else "บิลนี้"
    diff = float(row["diff"] or 0)
    if fixed:
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=(f"🔧 แก้ยอด {tbl} เป็น {float(row['bill_amount']):,.2f} บาท (ตามบิล) แล้ว (โดย {confirmer})\n"
                  f"ยอดรับลดลง {diff:,.2f} บาท จากที่บอทอ่านเกิน — ไม่เก็บเข้าทริป")))
    else:
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=(f"🔧 {tbl}: รับทราบว่าบอทอ่านผิด — แต่หาสลิปต้นทางไม่เจอ\n"
                  f"รบกวนแก้ยอดเองด้วย: ลบใบนี้แล้ว 'เพิ่มสลิป {float(row['bill_amount']):,.0f}'")))


def _dining_confirm_card() -> TemplateSendMessage:
    """การ์ดปุ่มให้พนักงานกด 'ยืนยันเก็บเงินครบ' → รีเซ็ตยอดทริป (กดทีเดียว = ยืนยันเลย, กันกดซ้ำด้วย postback)"""
    return TemplateSendMessage(
        alt_text="ยืนยันเก็บเงินครบแล้ว เพื่อปิดยอดทริป",
        template=ButtonsTemplate(
            title="ปิดยอดทริป",
            text="กดเมื่อเก็บเงินลูกค้าครบแล้ว → รีเซ็ตยอดสะสมเป็น 0",
            actions=[PostbackAction(label="✅ เก็บครบแล้ว", data=f"dining_confirm:{uuid.uuid4().hex[:8]}")],
        ),
    )


def _dining_reset(event, group_id: str):
    """พนักงานยืนยัน 'เก็บครบแล้ว' → ล้างบิลค้าง + รีเซ็ตยอดทริปเป็น 0 (เริ่มนับใหม่)"""
    bal = _dining_balance(group_id)
    with _db() as conn:
        pend = conn.execute("SELECT COUNT(*) c FROM dining_bills WHERE group_id=? AND matched=0",
                            (group_id,)).fetchone()["c"]
        conn.execute("UPDATE dining_bills SET matched=1 WHERE group_id=? AND matched=0", (group_id,))
        # ปิดยอดทั้งทริป = เก็บครบทุกโต๊ะแล้ว → เคลียร์รายการโอนขาดที่ยังค้างด้วย (สรุปจะสะอาด)
        n_short = conn.execute("UPDATE dining_pairs SET collected=1 WHERE group_id=? AND collected=0",
                               (group_id,)).rowcount
        conn.commit()
    _dining_set_balance(group_id, 0.0)
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=(f"✅ ยืนยันเก็บเงินครบแล้ว — รีเซ็ตยอดทริป\n"
              f"ยอดก่อนรีเซ็ต: {bal:+,.2f} บาท\n"
              f"ล้างบิลค้างจับคู่: {pend} ใบ\n"
              f"เริ่มนับทริปใหม่จาก 0 บาท")))


# คำลงท้ายไทยที่พนักงานพิมพ์ติดกับคำหน้าเสมอ ('10ท่านค่ะ') — ต้องยอมให้ตามหลังหน่วยนับได้
# ⚠️ เรียง 'ตัวยาวก่อน' เสมอ — regex alternation หยิบตัวแรกที่แมตช์
#    ถ้า 'ครับ' มาก่อน 'ครับผม' จะเหลือ 'ผม' ค้าง แล้วด่านที่ยึดท้ายข้อความจะไม่แมตช์
_TH_PARTICLE = r"(?:ครับผม|คร้าบ|ครับ|ครัช|ค่ะ|ค่า|คะ|คับ|น่ะ|นะ|จ้า|จ้ะ|จ๊ะ)"

# 🪤 'เลข + หน่วยนับคน' — แหล่งเดียว ใช้ทั้งตัวนับสัญญาณจอง (_RESV_SIGNALS) และด่าน
#    _people_is_trustworthy · ห้ามเขียนแยกสองที่ เดี๋ยวแก้ที่หนึ่งลืมอีกที่
#
# ⛔ **ห้ามปิดท้ายคำไทยด้วย \b** — \b ต้องมีรอยต่อ 'อักขระคำ ↔ ไม่ใช่อักขระคำ'
#    แต่ 'ท่าน' กับ 'ค่ะ' เป็นอักษรไทยทั้งคู่ = ไม่มีรอยต่อ → ไม่แมตช์
#    และ 'ที่' ลงท้ายด้วยวรรณยุกต์ (Unicode Mn ไม่ใช่อักขระคำ) → "10ที่" ไม่เคยแมตช์เลยตั้งแต่แรก
#    เคสจริง 7 ต.ค. 69 เขียนไว้ที่ _RESV_SIGNALS
_PEOPLE_COUNT = (r"\d+\s*(?:คน|ท่าน|ที่นั่ง)(?!\d)"
                 r"|\d+\s*ที่" + _TH_PARTICLE + r"?(?![\u0E00-\u0E7F\d])")

# 'ที่' เปล่าๆ ใส่ตรงๆ ไม่ได้ (วันที่ / ที่ร้าน / โต๊ะที่ 5 จะผ่านหมด = ด่านนี้ตาย)
# จึงรับเฉพาะรูปแบบ 'เลขติดที่' ผ่าน _PEOPLE_COUNT เท่านั้น
_PEOPLE_UNIT = re.compile(r"คน|ท่าน|ที่นั่ง|จำนวน|pax|" + _PEOPLE_COUNT, re.I)


def _people_is_trustworthy(text: str) -> bool:
    """ข้อความมีคำบอกหน่วยคนไหม — ไม่มีเลย = เลขที่ AI หยิบมาน่าจะเป็นเลขโต๊ะ ไม่ใช่จำนวนคน

    เคสจริง 24/08/26: '@All 29/8 จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม'
      → การ์ดขึ้น 'จำนวน: 3' ทั้งที่ข้อความไม่ได้บอกจำนวนคนเลย (หยิบเลข 3 จากรายการเลขโต๊ะ)
    จำนวนคนผิด = เตรียมโต๊ะผิด/ของไม่พอ · ถามเพิ่มหนึ่งคำถามถูกกว่ามาก"""
    return bool(_PEOPLE_UNIT.search(text or ""))


def _resv_date_from_text(text: str):
    """แกะวันที่แบบ 'd/m' ที่พนักงานเขียนมาตรงๆ ในข้อความจอง → YYYY-MM-DD (เอียงไปวันข้างหน้า)

    เคสจริง 24/08/26: ข้อความ '@All 29/8 จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม'
    เขียนวันมาชัดเจน แต่ AI คำนวณ resv_date เพี้ยนไปหนึ่งวัน → การ์ดขึ้นวันผิด
    วันที่ที่คนเขียนมาเองตรงๆ ไม่ควรผ่านการคำนวณของ AI เลย — แกะเองด้วย regex ชัวร์กว่า
    (ต่างจาก _parse_thai_date ที่เอียงไป 'อดีต' เพราะใช้กับบิล/สลิปที่เป็นเรื่องที่เกิดไปแล้ว)"""
    if not text:
        return None
    # 🪤 เคสจริง 26/10/69 จอง #109 — เจ้าของทักว่า "ลงวันที่ผิด" (ผิดไป 11 วัน):
    #   ข้อความ: 'วันศุกร์ที่ 30 ... จองโต๊ะ โซน B 10/11 ทั้งหมด 20 ท่าน ...'
    #   ตัวนี้คว้า '10/11' ซึ่งเป็น **เลขโต๊ะ 10 กับ 11** มาเป็น 10 พฤศจิกายน
    #   พรอมป์ตของ AI มียามกันเคสนี้อยู่แล้ว แต่กันไว้แค่ช่อง 'จำนวนคน' (เพิ่ม 24/08/69)
    #   — กับดักตระกูลเดียวกัน คนละช่อง · และตัวนี้ชนะค่าของ AI เสมอ จึงลากทั้งใบผิดตาม
    # → ข้ามคู่เลขที่มี 'รหัสโซน' (ตัวอักษรเดี่ยว) นำหน้า แล้วไปดูคู่ถัดไปแทน
    #   ไม่ใช้คำว่า 'โต๊ะ/โซน' เป็นตัวตัดสิน เพราะ 'จองโต๊ะ 29/8' คือวันที่จริง ไม่ใช่เลขโต๊ะ
    m = None
    for cand_m in re.finditer(r"(?<!\d)(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?!\d)", text):
        pre = text[max(0, cand_m.start() - 10):cand_m.start()]
        # ต้องเป็น 'ตัวอักษรเดี่ยว' (รหัสโซน) ไม่ใช่ท้ายคำ — ไม่งั้น '@All 27/10' ก็โดนข้าม
        # (เทสต์ชุดเดิมจับได้ทันทีตอนเขียนรอบแรก)
        if re.search(r"(?:^|[^A-Za-z])[A-Za-z]\s*$", pre):   # 'โซน B 10/11' · 'A10/11'
            continue
        m = cand_m
        break
    if not m:
        return None
    day, mon = int(m.group(1)), int(m.group(2))
    today = datetime.now(TZ).date()
    if m.group(3):
        iso = _parse_thai_date(m.group(0))
        return iso if _valid_ymd(iso or "") else None
    # ไม่ระบุปี → เลือกปีที่ 'ใกล้วันนี้ที่สุด' (ไม่ใช่ 'ต้องเป็นอนาคตเท่านั้น')
    # เคสจริง: พิมพ์ '29/8' ตอนดึกของวันที่ 30/8 (คุยกันถึงคืนที่แล้ว) — ถ้าบังคับอนาคต
    # จะกลายเป็น 29/8 ปีหน้า ซึ่งผิดยิ่งกว่าเดิม · ข้ามปี ('1/1' ตอนสิ้นเดือน 12) ยังได้ปีหน้าถูก
    cands = []
    for yr in (today.year, today.year + 1):
        try:
            cands.append(date(yr, mon, day))
        except ValueError:
            continue
    if not cands:
        return None
    return min(cands, key=lambda d: (abs((d - today).days), d < today)).isoformat()


# ชื่อเดือนไทยทุกแบบที่พนักงานเขียนจริง (ย่อมีจุด/ไม่มีจุด และเต็ม) — ใช้เป็น 'ยาม' ไม่ใช่ตัวแกะ
_TH_MON_WORD = (r"(?:ม\.?ค|ก\.?พ|มี\.?ค|เม\.?ย|พ\.?ค|มิ\.?ย|ก\.?ค|ส\.?ค|ก\.?ย|ต\.?ค|พ\.?ย|ธ\.?ค"
                r"|มกรา|กุมภา|มีนา|เมษา|พฤษภา|มิถุนา|กรกฎา|สิงหา|กันยา|ตุลา|พฤศจิกา|ธันวา)")


_TH_MON_NUM = ((r"ม\.?ค|มกรา", 1), (r"ก\.?พ|กุมภา", 2), (r"มี\.?ค|มีนา", 3), (r"เม\.?ย|เมษา", 4),
               (r"พ\.?ค|พฤษภา", 5), (r"มิ\.?ย|มิถุนา", 6), (r"ก\.?ค|กรกฎา", 7), (r"ส\.?ค|สิงหา", 8),
               (r"ก\.?ย|กันยา", 9), (r"ต\.?ค|ตุลา", 10), (r"พ\.?ย|พฤศจิกา", 11), (r"ธ\.?ค|ธันวา", 12))


def _resv_daymonth_from_text(text: str):
    """แกะ '14 ธันวาคม' / '14 ธ.ค.' / '14 ธันวา 69' → YYYY-MM-DD (บอกเดือนเป็นคำ)

    🪤 เคสจริง 8 ธ.ค. 69 20:05 กลุ่มบาร์น้ำ: 'วันจันทร์ ที่14  ธันวาคม เวลา6โมงเย็น'
      เขียนวันชัดเจน แต่บอทถาม 'วันไหนครับ?' · พนักงานตอบ 'วันที่ 14 ธันวา' ก็ยังไม่จบ
      ตัวแกะเดิมมีแค่ 'd/m' กับ 'วันที่ N' (ตัวหลังถอยเมื่อมีเดือนตามมา) → รูปแบบ 'เลข+ชื่อเดือน'
      ไม่มีใครแกะเลย ตกไปให้ AI คำนวณ ซึ่งได้วันที่ไม่ผ่าน _sane_resv_date (น่าจะปีเพี้ยน)
    ใช้ 'ตัวสุดท้าย' ในข้อความ — ร่างที่ถามกลับต่อคำตอบไว้ท้าย คำตอบใหม่ต้องชนะ
    ไม่ระบุปี → ปีที่ใกล้วันนี้สุด เอียงไปอนาคต (กติกาเดียวกับ _resv_date_from_text)
    บอกชื่อวันมาด้วยแต่ไม่ตรง → ถอย (คืน None) ไม่เลือกข้าง"""
    if not text:
        return None
    alts = "|".join(f"(?P<m{n}>{p})" for p, n in _TH_MON_NUM)
    rx = re.compile(r"(?<!\d)(?P<d>\d{1,2})\s*(?:" + alts + r")[ก-๙]*\.?\s*(?P<y>\d{2,4})?(?![\d:.])")
    found = list(rx.finditer(text))
    if not found:
        return None
    m = found[-1]
    day = int(m.group("d"))
    mon = next(n for _, n in _TH_MON_NUM if m.group(f"m{n}"))
    today = datetime.now(TZ).date()
    if m.group("y"):
        yr = int(m.group("y"))
        if yr < 100:
            yr = min((2000 + yr, 2500 + yr - 543), key=lambda y: abs(y - today.year))
        elif yr >= 2400:
            yr -= 543
        try:
            d = date(yr, mon, day)
        except ValueError:
            return None
    else:
        cands = []
        for yr in (today.year, today.year + 1):
            try:
                cands.append(date(yr, mon, day))
            except ValueError:
                continue
        if not cands:
            return None
        d = min(cands, key=lambda c: (abs((c - today).days), c < today))
    wd = re.search(r"วัน(" + "|".join(_TH_WD) + r"|พฤหัส)\s*(?:ที่)?\s*$", text[max(0, m.start() - 20):m.start()])
    if wd:
        wd_idx = 3 if wd.group(1) == "พฤหัส" else _TH_WD.index(wd.group(1))
        if d.weekday() != wd_idx:
            print(f"[resv] 'วัน{wd.group(1)} {day}' ไม่ตรงกับ {d} — ไม่ทับค่าของ AI", flush=True)
            return None
    return d.isoformat()


def _resv_day_only_from_text(text: str):
    """แกะ 'วันที่ 6' (บอกแต่เลขวัน ไม่บอกเดือน) → YYYY-MM-DD ของวันที่ 6 ที่ยังมาไม่ถึง

    🪤 เคสจริง 5 ต.ค. 69 จอง #91 — เจ้าของทักว่า "บอทบอกเดือนผิด":
      ข้อความ: 'จองโต๊ะ วันที่ 6 4 คน เวลา 17.00 น. ครับ  a8 .... โต๊ะ อ.โน๊ต 097xxxxxxx'
      การ์ด:   'วันศุกร์ 6 พ.ย. 17:00'  ← ควรเป็น 6 ต.ค. (พรุ่งนี้)
      `_resv_date_from_text` แกะได้แค่รูปแบบมีสแลช ('6/10') → ข้อความนี้ไม่แมตช์ คืน None
      → วันที่เลยตกไปอยู่กับการคำนวณของ AI ล้วนๆ ซึ่งตอบ 2026-11-06 (ข้ามไปเดือนหน้า)
      ผลคือจองไปนอนอยู่เดือนหน้า **ไม่โผล่ในสรุปจองของวันไหนเลย** จนถึงวันนั้น
      ลูกค้ามาพรุ่งนี้แล้วไม่มีโต๊ะ และไม่มีใครรู้ล่วงหน้าเลยสักคน

    📌 ตระกูลเดิม: บทเรียน 24/08/26 คือ "วันที่ที่คนเขียนมาเองตรงๆ ไม่ควรผ่านการคำนวณของ AI"
       แต่ตอนนั้นอุดเฉพาะรูปแบบ 'd/m' ที่เห็นในเคสนั้น — รูปแบบ 'วันที่ N' ซึ่งพบบ่อยกว่า
       ยังเปิดค้างไว้ (ซ้ำรอย §3.29/§3.31 'อุดเคสที่เห็น ไม่ได้อุดทั้งตระกูล')

    กติกาเดียวกับที่เขียนไว้ในพรอมป์ต: วันที่ N ของเดือนนี้ถ้ายังมาไม่ถึง · ผ่านแล้ว = เดือนถัดไป
    (เลข 31 ในเดือนที่ไม่มีวันที่ 31 → ข้ามไปเดือนที่มี)"""
    if not text:
        return None
    # 'เดือนหน้า/เดือนถัดไป' = คนบอกเดือนมาแล้วด้วยคำ ไม่ใช่เคสนี้ → ปล่อยให้ AI จัดการ
    if re.search(r"เดือน\s*(?:หน้า|ถัดไป|ที่แล้ว|ก่อน)", text):
        return None
    # รับทั้ง 'วันที่ 6' และ 'วันศุกร์ที่ 30' (เคสจริง 26/10/69 จอง #109 — แบบหลังไม่เคยแมตช์เลย
    # จึงตกไปให้ตัวสแลชซึ่งคว้าเลขโต๊ะมาแทน) · เก็บชื่อวันไว้ตรวจความสอดคล้องด้านล่าง
    m = re.search(r"วัน(" + "|".join(_TH_WD) + r"|พฤหัส)?ที่\s*(\d{1,2})(?!\d)", text)
    if not m:
        return None
    wd_word = m.group(1)
    day = int(m.group(2))
    if not 1 <= day <= 31:
        return None
    # มีเดือนต่อท้าย ('วันที่ 6 พ.ย.' / 'วันที่ 6/11') = ไม่ใช่ 'บอกแต่เลขวัน' → ไม่ใช่หน้าที่ตัวนี้
    # ตามด้วยหน่วยเวลา ('วันที่ 6 โมงเย็น') = เลขนั้นเป็นของ 'โมง' ไม่ใช่เลขวัน — คนก็ตีความได้สองทาง
    # ตัวแกะนี้ชนะวันที่ของ AI เสมอ จึงต้องถอยเมื่อไม่ชัด ไม่ใช่มั่นใจผิดแล้วทับ
    if re.match(r"\s*(?:/|โมง|ทุ่ม|นาฬิกา|" + _TH_MON_WORD + ")", text[m.end():]):
        return None
    today = datetime.now(TZ).date()
    wd_idx = None
    if wd_word:
        wd_idx = 3 if wd_word == "พฤหัส" else _TH_WD.index(wd_word)
    for add in range(4):                      # เผื่อวันที่ 31 ต้องข้ามหลายเดือน
        yr, mo = today.year, today.month + add
        yr, mo = yr + (mo - 1) // 12, (mo - 1) % 12 + 1
        try:
            cand = date(yr, mo, day)
        except ValueError:
            continue
        if cand < today:
            continue
        # บอกชื่อวันมาด้วยแต่ไม่ตรงกับเลขวัน = คนเขียนพลาดเอง หรือเราตีความผิด — แยกไม่ออก
        # ตัวแกะนี้ชนะวันที่ของ AI เสมอ จึงต้องถอย ไม่ใช่เลือกข้างแล้วมั่นใจผิด (กติกาเดียวกับด้านบน)
        if wd_idx is not None and cand.weekday() != wd_idx:
            print(f"[resv] 'วัน{wd_word}ที่ {day}' ไม่ตรงกัน ({cand} เป็นวัน{_TH_WD[cand.weekday()]}) "
                  f"— ไม่ทับค่าของ AI", flush=True)
            return None
        return cand.isoformat()
    return None


def _resv_when_label(r: dict) -> str:
    """คำบอกวันเวลาที่คำนวณจาก resv_date เทียบ 'วันนี้' ปัจจุบัน (กันคำว่า 'พรุ่งนี้' ค้างจากวันที่จอง)
    + เวลา HH:MM ที่ดึงจากสตริงเดิม. ถ้าไม่มี resv_date ชัด → คืนสตริงเดิม (resv_datetime/datetime)"""
    raw = r.get("resv_datetime") or r.get("datetime") or ""
    rd  = r.get("resv_date")
    m   = re.search(r"(\d{1,2})[:.](\d{2})", raw)
    # 🪤 เวลาที่ 'ตัดสินได้ทีหลัง' (walk-in 'กำลังมา' / คำบอกช่วงอย่าง 'เย็น') อยู่ใน time_hhmm
    #    ไม่ได้อยู่ในสตริง datetime → ของเดิมการ์ดขึ้นแค่ 'วันนี้ (30/11)' ทั้งที่ระบบรู้เวลาแล้ว
    if not m:
        m = re.search(r"(\d{1,2})[:.](\d{2})", str(r.get("time_hhmm") or ""))
    tm  = f"{int(m.group(1)):02d}:{m.group(2)}" if m else None
    # 'เข้าได้ตั้งแต่ X เป็นต้นไป' ต่างจาก 'นัด X' — ป้ายนี้ต้องรอดมาถึงบรรทัดสรุปด้วย
    # ไม่งั้นพนักงานอ่านการ์ดสรุปแล้วนึกว่านัดเป๊ะ (การ์ดสรุปไม่ได้โชว์ช่องหมายเหตุ)
    if tm and _RESV_OPEN_SUFFIX in raw:
        tm = f"{tm} {_RESV_OPEN_SUFFIX}"
    if not _valid_ymd(rd):
        return raw   # ไม่มีวันชัด → ใช้ของเดิม
    try:
        d = date.fromisoformat(rd)
    except ValueError:
        return raw
    delta = (d - datetime.now(TZ).date()).days
    # ⚠️ ต้องมี 'วันที่จริง' กำกับเสมอ — คำว่าพรุ่งนี้/มะรืน อ่านตอนไหนก็เปลี่ยนความหมาย
    # และถ้าระบบคิดวันพลาด คนอ่านต้องเห็นได้ทันทีจากตัวเลข ไม่ใช่มารู้ตอนลูกค้ามาผิดวัน
    if   delta == 0: day = f"วันนี้ ({d.day}/{d.month})"
    elif delta == 1: day = f"พรุ่งนี้ ({d.day}/{d.month})"
    elif delta == 2: day = f"มะรืน ({d.day}/{d.month})"
    # 🪤 เคสจริง 5 ต.ค. 69 จอง #91: การ์ดขึ้น 'วันศุกร์ 6 พ.ย. 17:00' เจ้าของทักว่า "บอทบอกเดือนผิด"
    # ชื่อวันตรงนี้ **คำนวณจาก resv_date** ไม่ได้มาจากที่พนักงานพิมพ์ → ถ้าเดือนเพี้ยน
    # การ์ดก็ยัง 'ดูสมเหตุผลกับตัวเอง' (6 พ.ย. เป็นวันศุกร์จริง) คนอ่านจึงจับไม่ได้จากการ์ด
    # ต่อท้ายระยะห่างเป็นวัน = เห็นทันทีว่าจองนี้ไกล 32 วัน ไม่ใช่สัปดาห์นี้
    else:            day = f"วัน{_TH_WD[d.weekday()]} {d.day} {_TH_MON[d.month - 1]} (อีก {delta} วัน)"
    return f"{day} {tm}" if tm else day


# จำนวนคนที่ 'อ่านได้แน่ๆ' เท่านั้น: '60 ท่าน' · '10' · '8คน' · '5-6 คน' · '5 ถึง 6' · 'ประมาณ 10 คน'
# แบบอื่น ('ผู้ใหญ่ 4 เด็ก 2' · '10+') ไม่เดา — โชว์ตามเดิมและไม่เอาเข้ายอดรวม
_RESV_PEOPLE_RE = re.compile(
    r"\s*(?:จำนวน\s*)?(ประมาณ|ราวๆ|ราว|~)?\s*(\d{1,4})(?:\s*(?:-|–|—|~|ถึง)\s*(\d{1,4}))?"
    r"\s*(?:คน|ท่าน|ที่นั่ง|ที่|pax)?\s*" + _TH_PARTICLE + r"?\s*", re.I)


def _resv_people_range(s):
    """จำนวนคนของจองหนึ่งใบ → (ต่ำสุด, สูงสุด) · ไม่ระบุ/อ่านไม่ชัด = None ('ไม่รู้' ไม่ใช่ 0)"""
    m = _RESV_PEOPLE_RE.fullmatch(str(s or ""))
    if not m:
        return None
    a = int(m.group(2))
    b = int(m.group(3)) if m.group(3) else a
    return (min(a, b), max(a, b)) if a and b else None


def _resv_people_label(s) -> str:
    """จำนวนคนไว้โชว์ในสรุป — หน่วย 'คน' เหมือนกันทุกใบ (ในฐานมีทั้ง '60 ท่าน' '10' '8คน')"""
    t = str(s or "").strip()
    rng = _resv_people_range(t)
    if rng:
        approx = "ประมาณ " if _RESV_PEOPLE_RE.fullmatch(t).group(1) else ""
        return f"{approx}{_resv_range_text(*rng)} คน"
    # อ่านเป็นเลขเดียวไม่ได้ → โชว์ตามที่พนักงานเขียน เติมหน่วยเฉพาะเมื่อมีเลขแต่ไม่มีหน่วย
    return f"{t} คน" if re.search(r"\d", t) and not re.search(r"คน|ท่าน|ที่นั่ง", t) else t


def _resv_range_text(lo: int, hi: int) -> str:
    return f"{lo:,}" if lo == hi else f"{lo:,}-{hi:,}"


def _resv_people_total(rows) -> str:
    """'120 คน' · มีจองเป็นช่วง → '125-126 คน' · ใบที่ไม่รู้จำนวน → บอกเลขจองที่ยังไม่ได้รวม

    ห้ามนับใบที่ไม่รู้เป็น 0 เงียบๆ — ร้านจะเตรียมโต๊ะ/ของขาดโดยไม่รู้ตัว"""
    known, unknown = [], []
    for r in rows:
        rng = _resv_people_range(r.get("people"))
        if rng:
            known.append(rng)
        else:
            unknown.append(f"#{r.get('id')}")
    if not known:
        return f"ไม่ทราบจำนวนคน ({', '.join(unknown)})"
    out = f"{_resv_range_text(sum(a for a, _ in known), sum(b for _, b in known))} คน"
    return out + (f" (ยังไม่รวม {', '.join(unknown)} ไม่ทราบจำนวน)" if unknown else "")


def _resv_line(r: dict, clash: dict = None) -> str:
    icon = "✅" if r.get("status") == "CONFIRMED" else "⏳"
    cust = r.get("customer") or "?"
    ppl  = f" {_resv_people_label(r['people'])}" if r.get("people") else ""
    _wl  = _resv_when_label(r)
    when = f" | {_wl}" if _wl else ""
    zone = f" | {r['table_no']}" if r.get("table_no") else ""
    if r.get("status") == "CONFIRMED":
        by = f" (โดย {r['confirmed_by']})" if r.get("confirmed_by") else ""
    else:
        by = "  ⚠️ ยังไม่ยืนยัน"   # จองที่ยังไม่กดปุ่มคอนเฟิร์ม → ขึ้นสรุปด้วยแต่ติดป้ายชัด
    dup = (clash or {}).get(r.get("id"))
    flag = ("\n   ⚠️ โต๊ะซ้ำกับ " + ", ".join(f"#{i}" for i in dup)) if dup else ""
    return f"{icon} #{r['id']} {cust}{ppl}{when}{zone}{by}{flag}"


def build_resv_summary(notify_group=None, title="📋 สรุปการจองวันนี้", upcoming=False, skip_if_empty=False, match_origin=False, date_mode=None) -> str:
    """สรุปการจอง
    upcoming=False (ดีฟอลต์): เฉพาะจอง 'ของวันนี้' (resv_date = วันนี้) — จองล่วงหน้าจะโผล่เฉพาะวันที่ถึง
    upcoming=True: จองที่กำลังจะถึง (resv_date >= วันนี้) แยกหัวข้อ วันนี/ล่วงหน้า — ใช้กับ digest ล่วงหน้า
    date_mode='advance_arrived': จองล่วงหน้าที่ 'ถึงวันงานวันนี้' (resv_date=วันนี้ + จองมาตั้งแต่วันก่อน) — รายงาน 11:00
       → โผล่เฉพาะวันงานของมัน ไม่โผล่ทุกวันก่อนถึง
    date_mode='sameday': จอง 'ในวัน' (สร้างวันนี้ เพื่อวันนี้/ไม่ระบุวัน) — สรุป 16:00
    notify_group=None → ทุกการจอง / ระบุ group → เฉพาะการจองที่ส่งการ์ดเข้ากลุ่มนั้น
    match_origin=True → นับจองที่ 'เกิดในกลุ่มนี้ (origin) หรือส่งเข้ากลุ่มนี้ (notify)' —
       ใช้กับคำสั่ง 'สรุปจอง' ในกลุ่มต้นทาง เพราะจองล่วงหน้าถูกส่ง notify ไปกลุ่มบาร์ (จะได้เห็นล่วงหน้าด้วย)
    skip_if_empty=True → ถ้าไม่มีจองคืน None (ไว้ให้รายงานอัตโนมัติ 'ไม่ส่ง' วันที่ไม่มีจอง — ประหยัด push)"""
    today  = datetime.now(TZ).date().isoformat()
    if date_mode == "advance_arrived":
        # จองล่วงหน้าที่วันงานคือวันนี้ (จองมาก่อนหน้า) — โผล่เฉพาะวันงาน ไม่โผล่ทุกวันตั้งแต่จอง
        date_cond = "(resv_date = ? AND substr(created_at,1,10) < ?)"
        params = [today, today]
    elif date_mode == "sameday":
        # จองในวัน: สร้างวันนี้ + เป็นของวันนี้ (หรือไม่ระบุวัน=ถือว่าวันนี้) — ไม่รวมจองล่วงหน้าเพื่อวันอื่น
        date_cond = "(substr(created_at,1,10) = ? AND (resv_date = ? OR resv_date IS NULL))"
        params = [today, today]
    elif upcoming:
        # "วันงานจริง" ต้อง >= วันนี้ — ใช้ resv_date ถ้ามี ไม่งั้น fallback วันที่แจ้ง (กันจองที่เลยวันไปแล้วค้างในรายการล่วงหน้า)
        date_cond = "(COALESCE(resv_date, substr(created_at,1,10)) >= ?)"
        params = [today]
    else:
        # วันนี้เท่านั้น: resv_date=วันนี้ (จองล่วงหน้าโผล่เฉพาะวันถึง) + จองที่ไม่มีวันชัดแต่แจ้งวันนี้
        date_cond = "((resv_date = ?) OR (resv_date IS NULL AND substr(created_at,1,10) = ?))"
        params = [today, today]
    q = f"SELECT * FROM reservations WHERE {date_cond} AND COALESCE(status,'') != 'CANCELLED'"
    if notify_group:
        if match_origin:
            q += " AND (notify_group_id=? OR origin_group_id=?)"
            params += [notify_group, notify_group]
        else:
            q += " AND notify_group_id=?"
            params.append(notify_group)
    q += " ORDER BY resv_date IS NULL, resv_date, created_at"
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    if not rows:
        return None if skip_if_empty else f"{title}\n─────────────────\nไม่มีการจอง"
    confirmed = sum(1 for r in rows if r.get("status") == "CONFIRMED")
    # โต๊ะซ้ำ 'ในชุดที่กำลังแสดง' — เจ้าของสั่ง: โต๊ะ+วันเดียวกัน = ชน ไม่สนเวลา
    # เทียบกันเองในลิสต์ (ไม่ยิง DB ซ้ำรายใบ) → สรุปที่กรองเฉพาะบางกลุ่มก็ยังสอดคล้องกับสิ่งที่เห็น
    clash = {}
    for _i, _a in enumerate(rows):
        _ka, _da = _resv_table_codes(_a.get("table_no")), _resv_day_key(_a)
        if not _ka or not _da:
            continue
        for _b in rows[_i + 1:]:
            if _da == _resv_day_key(_b) and (_ka & _resv_table_codes(_b.get("table_no"))):
                clash.setdefault(_a["id"], []).append(_b["id"])
                clash.setdefault(_b["id"], []).append(_a["id"])
    lines = [title, "─────────────────",
             f"ทั้งหมด {len(rows)} | ✅ คอนเฟิร์ม {confirmed} | ⏳ รอ {len(rows) - confirmed}"]
    today_rows = [r for r in rows if r.get("resv_date") == today] if upcoming else []
    later_rows = [r for r in rows if r.get("resv_date") != today] if upcoming else []
    if upcoming:
        # แยกยอดคนวันนี้/ล่วงหน้า — รวมก้อนเดียวจะอ่านผิดว่าคืนนี้มีลูกค้าเท่านั้น
        heads = [f"{label} {_resv_people_total(part)}"
                 for label, part in (("รวมวันนี้", today_rows), ("ล่วงหน้า", later_rows)) if part]
        lines.append("👥 " + " | ".join(heads))
    else:
        lines.append(f"👥 รวม {_resv_people_total(rows)}")
    if clash:
        lines.append(f"🔴 โต๊ะซ้ำ {len(clash)} รายการ — ดู ⚠️ ข้างล่าง")
    if upcoming:
        if today_rows:
            lines += ["", f"📍 วันนี้ ({len(today_rows)})"] + [_resv_line(r, clash) for r in today_rows]
        if later_rows:
            lines += ["", f"📅 ล่วงหน้า ({len(later_rows)})"] + [_resv_line(r, clash) for r in later_rows]
    else:
        lines += [""] + [_resv_line(r, clash) for r in rows]
    return "\n".join(lines)


def build_advance_resv_report(skip_if_empty=False) -> str:
    """digest จองล่วงหน้าที่กำลังจะถึง (เข้ากลุ่มบาร์น้ำ) — ใช้ตอนรายงาน 00:30
    skip_if_empty=True → ไม่มีจองล่วงหน้าคืน None (ไม่ส่ง)"""
    return build_resv_summary(BAR_GROUP_ID, "📅 จองล่วงหน้าที่กำลังจะถึง", upcoming=True, skip_if_empty=skip_if_empty)


def _sane_doc_date(doc_date):
    """รับวันที่ที่ AI อ่านจากเอกสารเฉพาะที่ 'สมเหตุผล' — ไม่เป็นอนาคต และไม่เก่าเกิน PAYABLE_DATE_MAX_DAYS วัน
    กัน AI อ่านวันที่บนบิลเพี้ยน (หยิบเลขที่บิล/วันครบกำหนดมาเป็นวันที่) → คืน None = ให้ใช้วันที่ส่ง(วันนี้)แทน"""
    if not _valid_ymd(doc_date):
        return None
    try:
        d = datetime.strptime(str(doc_date), "%Y-%m-%d").date()
    except ValueError:
        return None
    today = datetime.now(TZ).date()
    if d > today or (today - d).days > PAYABLE_DATE_MAX_DAYS:
        return None
    return doc_date


def _doc_date_of(info: dict):
    """วันที่บนบิล/สลิปเจ้าหนี้ → YYYY-MM-DD ที่ผ่าน _sane_doc_date · โค้ดแปลงจากตัวอักษรก่อน AI

    🪤 เคสจริง 10 ธ.ค. 69 10:43: บิลดวงใจพิมพ์ '10/12/2569' ชัดเจน ยอด 12,576
      AI แปลงเป็น 2026-10-12 (สลับวัน/เดือนแบบฝรั่ง) · ตัวเก่งอ่านซ้ำก็ได้วันเดิม → การ์ดเตือน 'ห่าง 59 วัน'
      ตระกูลเดียวกับเคส 14/11/2569 (→ 2026-10-11) และเคสโน้ต '9/12' (→ 2026-09-12)
      การ 'อ่าน' ไม่ผิด ที่ผิดคือการ 'แปลง' → ให้ AI ลอกตัวอักษร แล้วโค้ดแปลงแบบ วัน/เดือน ไทยเสมอ
    ตัวอักษรแกะไม่ออก/ไม่สมเหตุผล → ถอยไปใช้ doc_date ของ AI ตามเดิม"""
    iso = _parse_slip_dt_text(info.get("doc_date_text"))
    from_text = _sane_doc_date(iso[:10]) if iso else None
    from_ai = _sane_doc_date(info.get("doc_date"))
    if from_text and from_ai and from_text != from_ai:
        print(f"[payable] วันบนเอกสาร: AI แปลงได้ {from_ai} แต่ตัวอักษร {info.get('doc_date_text')!r} "
              f"= {from_text} → ใช้ค่าจากตัวอักษร", flush=True)
    return from_text or from_ai


def resolve_bill_doc_date(info: dict, image_bytes=None, reread=None):
    """วันที่บนบิลซื้อ — ผ่านตาข่ายเดิมก่อน แล้วค่อยดูว่า 'ห่างจากวันนี้ผิดปกติ' ไหม

    🪤 เคสจริง 14/11/2569: บิลดวงใจพิมพ์ '14/11/2569' ชัดเจน ยอด 11,602
      AI อ่านเป็น 2026-10-11 → ห่าง 34 วัน แต่ **ยังอยู่ในกรอบ 90 วันของ _sane_doc_date**
      ตาข่ายเดิมจึงจับไม่ได้เลย (มันกันแค่ 'อนาคต' กับ 'เก่าเกินไปมาก')
      บิลไปโผล่ผิดเดือนในรายงาน และเจ้าของต้องมาไล่เองว่าใบไหนผิด

    ⚖️ 'ห่างจากวันนี้' ไม่ใช่หลักฐานว่าผิด — ส่งบิลเก่าย้อนหลังก็เป็นเรื่องปกติ
       จึง **ไม่ทิ้ง ไม่แก้ให้เอง** แค่ให้ตัวเก่งอ่านซ้ำ แล้วถ้ายังห่างอยู่ก็เก็บไว้ตามนั้น + เตือนคน
       (ทิ้งวันที่ = เงียบๆ กลายเป็นวันนี้ ซึ่งผิดพอกันแต่ไม่มีใครรู้)
    คืน (doc_date, far_days|None) · far_days มีค่า = ต้องเตือน
    reread = ฉีดได้ (เทส) · ค่าตั้งต้นคือ extract_payable_doc ตัวจริง"""
    doc_date = _doc_date_of(info)
    if not doc_date:
        return None, None

    def _far(d):
        try:
            return (datetime.now(TZ).date() - datetime.strptime(d, "%Y-%m-%d").date()).days
        except (ValueError, TypeError):
            return 0

    far = _far(doc_date)
    if far <= PAYABLE_DATE_NEAR_DAYS or not image_bytes:
        return doc_date, (far if far > PAYABLE_DATE_NEAR_DAYS else None)
    try:
        d2 = _doc_date_of((reread or extract_payable_doc)(image_bytes, retry=True) or {})
        if d2 and d2 != doc_date and _far(d2) <= PAYABLE_DATE_NEAR_DAYS:
            print(f"[payable] วันบนบิล: รอบแรกอ่าน {doc_date} (ห่าง {far} วัน) → "
                  f"โมเดลแรงอ่าน {d2} ใกล้กว่า → ใช้ค่าใหม่", flush=True)
            return d2, None
        print(f"[payable] วันบนบิล: โมเดลแรงอ่านได้ {d2 or '-'} → คงค่าเดิม {doc_date} (ห่าง {far} วัน) + เตือน", flush=True)
    except Exception as e:
        print(f"[payable] อ่านวันบนบิลซ้ำไม่สำเร็จ: {e} — คงค่าเดิม", flush=True)
    return doc_date, far


# ══════════════════════════════════════════════════════════════════════════════
# ระบบที่ 3 — บัญชีเจ้าหนี้การค้า (ดวงใจการสุรา): บิลซื้อ(+) / เงินจ่าย(−) / ยอดค้าง
# หมายเหตุ: ห้าม cleanup ตาราง payable_* (เป็นบัญชีเดินสะสม ลบแถวเก่า = ยอดเพี้ยน)
# ══════════════════════════════════════════════════════════════════════════════

def _payable_account_key(group_id: str) -> str:
    """คีย์บัญชี (ที่เก็บข้อมูลจริง) ของกลุ่มนี้ — ถ้าเป็นกลุ่ม mirror ให้ใช้คีย์ของ primary (บัญชีเดียวกัน)"""
    return _PAYABLE_PRIMARY_OF.get(group_id, group_id)


def _payable_output_group(group_id: str) -> str:
    """กลุ่มที่ควร 'เด้งผล' บิล/สลิป — ถ้ากลุ่มนี้เป็น primary ที่มี mirror → ส่งไป mirror (primary เงียบ); ไม่งั้นตอบกลุ่มเดิม"""
    return PAYABLE_MIRROR.get(group_id, group_id)


def _payable_send(event, source_group: str, dest_group: str, text: str):
    """ตอบยืนยันบิล/สลิป 'ในกลุ่มที่ส่ง' ด้วย reply (ฟรี ไม่กินโควต้า push)
    กลุ่ม mirror (กลุ่ม 2) จะรับ 'เฉพาะสรุปรายวัน' ไม่เด้งทุกบิล/สลิป — ประหยัดโควต้า
    (dest_group เก็บไว้เพื่อความเข้ากันได้ของ signature เดิม ไม่ได้ใช้ push แล้ว)"""
    try:
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=text))
    except Exception as e:
        # reply token หมดอายุ/ใช้แล้ว (เช่นประมวลผลนาน) → fallback push เข้ากลุ่มที่ส่งเอง กันยืนยันหาย
        print(f"[payable] reply ไม่สำเร็จ src={source_group}: {e} — ลอง push สำรอง", flush=True)
        try:
            _push(source_group, TextSendMessage(text=text))
        except Exception as e2:
            print(f"[payable] push สำรองไม่สำเร็จ src={source_group}: {e2}", flush=True)


# marker note สำหรับ 'ยอดค้างยกมา' ที่กระจายเป็นบิลรายวัน (จากบล็อก 'ค้าง') — แยกจากบิลซื้อปกติในรายงาน
_PAYABLE_CARRY_NOTE = "ยอดค้างยกมา"
# หัวบล็อก 'วางยอดค้าง' ที่ยอมรับ — ต้องเป็นคำสั่งสั้นๆ ล้วน (ตัดอิโมจิ/โคลอน/ช่องว่างออกแล้วเทียบ)
# ห้ามใช้แค่ 'มีคำว่าค้างอยู่ในบรรทัด' เพราะคนคุยกันธรรมดาก็พูดคำนี้ตลอด
_CARRY_HEADERS = frozenset((
    "ค้าง", "ยอดค้าง", "ค้างยกมา", "ยกมา", "ยอดยกมา", "ค้างเก่า", "ยอดค้างยกมา",
))
# ลายนิ้วมือ 'การ์ดสรุปที่บอทพิมพ์เอง' — อักขระชุดนี้คนไม่พิมพ์เองในแชท
# 📋 หัวการ์ด · ━ เส้นคั่น · 📥 ป้ายบิลซื้อ
_PAYABLE_CARD_MARK = re.compile(r"[\U0001F4CB\u2501\U0001F4E5]")


# ชื่อสะกดอื่นของเจ้าหนี้รายเดียวกัน (คั่นคอมมา) — เผื่อหัวบิลเขียนไม่เหมือนชื่อใน PAYABLE_VENDOR
PAYABLE_VENDOR_ALIASES = [a.strip() for a in os.environ.get("PAYABLE_VENDOR_ALIASES", "").split(",") if a.strip()]
# คำนำหน้า/ต่อท้ายนิติบุคคล — ตัดทิ้งก่อนเทียบ ('หจก. ดวงใจการสุรา' = 'ดวงใจการสุรา')
_VENDOR_NOISE = ("หจก", "หสน", "บริษัท", "บจก", "บมจ", "จำกัด", "มหาชน", "ร้าน", "สาขา",
                 "company", "limited", "ltd", "co", "inc", "part")


def _vendor_key(s) -> str:
    """ชื่อร้านแบบเทียบกันได้ — ถอดช่องว่าง/จุด/คำนำหน้านิติบุคคลออก แล้วเหลือแต่ตัวอักษร"""
    t = re.sub(r"[\s\.\-_,/()]+", "", str(s or "")).lower()
    for w in _VENDOR_NOISE:
        t = t.replace(w, "")
    return t


def _vendor_mismatch(name) -> str:
    """คืนชื่อร้านที่อ่านได้ ถ้ามัน 'ไม่ใช่เจ้าหนี้รายนี้แน่ๆ' · คืน '' ถ้าตรงหรือตัดสินไม่ได้

    ⚖️ อ่านไม่ออก = 'ไม่รู้' ไม่ใช่ 'ไม่ใช่' → ปล่อยผ่าน (บิลดวงใจจริงต้องไม่หายเพราะหัวบิลเบลอ)
    🪤 เทียบแบบ 'ชื่อหนึ่งอยู่ในอีกชื่อ' ทั้งสองทาง — OCR อ่านได้แค่บางส่วน ('ดวงใจ') ก็ยังผ่าน
       แต่ต้องยาวพอ (>=3 ตัว) ไม่งั้นเศษตัวอักษรจะไปบังเอิญตรงกับอะไรก็ได้"""
    got = _vendor_key(name)
    if len(got) < 3:
        return ""                      # อ่านไม่ออก/สั้นเกินไป → ตัดสินไม่ได้ ห้ามปฏิเสธ
    for want in [PAYABLE_VENDOR] + PAYABLE_VENDOR_ALIASES:
        w = _vendor_key(want)
        if len(w) >= 3 and (w in got or got in w):
            return ""                  # ตรงกับชื่อเจ้าหนี้ (หรือชื่อสะกดอื่นที่ตั้งไว้)
    return str(name).strip()


def _payable_opening(group_id: str) -> float:
    """ยอดค้างยกมา (ตั้งครั้งเดียวตอนเริ่ม) ของกลุ่มนี้"""
    v = _get_meta(f"payable_opening:{group_id}")
    try:
        return float(v) if v is not None else 0.0
    except ValueError:
        return 0.0

def _payable_sum(table: str, group_id: str, before_date=None, on_date=None, net_allocated=False, net_paid=False) -> float:
    """รวมยอดบิล/เงินจ่ายของกลุ่ม — เลือกกรองทั้งหมด / ก่อนวันที่ / เฉพาะวันที่
    net_allocated=True (payable_payments): รวมเฉพาะ 'ส่วนที่ยังไม่ถูกตัดเข้าบิล' (amount − allocated)
    net_paid=True (payable_bills): รวมเฉพาะ 'ส่วนที่ยังค้างจริง' (amount − paid)
    — กันนับซ้ำ เพราะส่วน allocated/paid คือเงินก้อนเดียวกัน (สลิปไปตัดบรรทัดบิล)"""
    if net_allocated:
        col = "amount - COALESCE(allocated,0)"
    elif net_paid:
        col = "amount - COALESCE(paid,0)"
    else:
        col = "amount"
    q = f"SELECT COALESCE(SUM({col}),0) s FROM {table} WHERE group_id=?"
    params = [group_id]
    if before_date is not None:
        q += " AND doc_date < ?"; params.append(before_date)
    if on_date is not None:
        q += " AND doc_date = ?"; params.append(on_date)
    with _db() as conn:
        return float(conn.execute(q, tuple(params)).fetchone()["s"] or 0)

def _payable_outstanding(group_id: str) -> float:
    """ยอดค้างจ่ายสะสมปัจจุบัน = ยกมา + บิลที่ยังค้าง(amount−paid) − จ่ายที่ยังไม่ถูกตัดเข้าบิล(amount−allocated)
    [Σpaid = Σallocated เป็นเงินก้อนเดียวกัน → สูตรนี้ = ยกมา + Σบิล − Σจ่าย พอดี ไม่นับซ้ำ]"""
    return (_payable_opening(group_id)
            + _payable_sum("payable_bills", group_id, net_paid=True)
            - _payable_sum("payable_payments", group_id, net_allocated=True))

def _parse_thai_date(token: str):
    """แปลง 'd/m', 'd/m/yy', 'd/m/yyyy' → ISO 'YYYY-MM-DD' (คืน None ถ้าผิดรูป)
    - ไม่ใส่ปี → ใช้ปีปัจจุบัน (ถ้าวันที่กลายเป็นอนาคต ถอยไปปีก่อน — กันเคสข้ามปี)
    - ปี ≥2400 → พ.ศ. เต็ม แปลงเป็น ค.ศ.
    - ปี 2 หลัก → เดาทั้ง 2 แบบ (ค.ศ. 20xx / พ.ศ. 25xx) แล้วเลือกที่ 'ใกล้ปีนี้ที่สุด'
      เพราะเจอทั้งสองแบบจริง: คนไทยพิมพ์ '13/8/69' (พ.ศ. 2569) แต่บอทเองพิมพ์สรุปเป็น '13/08/26' (ค.ศ.)
      ของเดิมตีเป็น พ.ศ. เสมอ → ก๊อปสรุปของบอทกลับไปวางเป็นบล็อกค้าง วันที่หลุดไปปี 1983 ทั้งแผง"""
    parts = [p.strip() for p in token.strip().split("/")]
    if len(parts) < 2 or len(parts) > 3:
        return None
    try:
        day, month = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    today = datetime.now(TZ).date()
    has_year = len(parts) == 3 and parts[2] != ""
    if has_year:
        try:
            year = int(parts[2])
        except ValueError:
            return None
        if year < 100:        # เลข 2 หลัก → เลือกแบบที่ใกล้ปีนี้สุด (เสมอ → ค.ศ.)
            year = min((2000 + year, 2500 + year - 543),
                       key=lambda y: (abs(y - today.year), y != 2000 + year))
        elif year >= 2400:    # พ.ศ. เต็ม
            year = year - 543
        # ไม่งั้นถือเป็น ค.ศ. เต็มอยู่แล้ว
    else:
        year = today.year
    try:
        d = date(year, month, day)
    except ValueError:
        return None
    if not has_year and d > today:    # ไม่ระบุปีแต่ดันเป็นอนาคต → ปีก่อน
        try:
            d = date(year - 1, month, day)
        except ValueError:
            return None
    return d.isoformat()

def _payable_bill_exists(group_id: str, doc_date: str, amount: float) -> bool:
    """มีบิลวันที่+ยอดเดียวกันอยู่แล้วไหม — กันวางบล็อก 'ค้าง' ซ้ำแล้วนับเบิ้ล"""
    with _db() as conn:
        return conn.execute(
            "SELECT 1 FROM payable_bills WHERE group_id=? AND doc_date=? AND ABS(amount-?)<0.01 LIMIT 1",
            (group_id, doc_date, float(amount))).fetchone() is not None


def save_payable_bill(group_id: str, amount: float, note: str = None, doc_date: str = None) -> int:
    doc_date = doc_date or datetime.now(TZ).date().isoformat()
    now   = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    with _db() as conn:
        rid = conn.insert_returning_id(
            "INSERT INTO payable_bills (group_id, doc_date, amount, note, recorded_at) VALUES (?,?,?,?,?)",
            (group_id, doc_date, float(amount), note, now))
        conn.execute("INSERT INTO groups (group_id) VALUES (?) ON CONFLICT DO NOTHING", (group_id,))
        # บิล 'จริง' (ไม่ใช่ค้างยกมา) เข้ามา → ถ้ามี 'ยกมา' ยอด+วันเดียวกันที่ยังไม่ถูกจ่ายค้างอยู่
        # ให้ลบทิ้ง 1 ใบ กันนับเบิ้ล (ยกมาเป็นตัวแทนชั่วคราว พอบิลจริงมาก็แทนที่)
        if note != _PAYABLE_CARRY_NOTE:
            dup = conn.execute(
                "SELECT id FROM payable_bills WHERE group_id=? AND doc_date=? AND note=? "
                "AND ABS(amount-?)<0.01 AND COALESCE(paid,0)<0.01 ORDER BY id LIMIT 1",
                (group_id, doc_date, _PAYABLE_CARRY_NOTE, float(amount))).fetchone()
            if dup:
                conn.execute("DELETE FROM payable_bills WHERE id=?", (dup["id"],))
                print(f"[payable] ลบ 'ยกมา' ซ้ำ {amount:,.2f} วันที่ {doc_date} (มีบิลจริงแล้ว) group={group_id}", flush=True)
        else:
            # 🔴 กันซ้ำ 'อีกทาง' — ของเดิมกันเฉพาะตอนบิลจริงมาทีหลัง
            #    ถ้า 'บิลจริงมาก่อน แล้วค่อยวางบล็อกยอดค้างทับ' ตัวกันเดิมไม่ทำงานเลย → ได้สองบรรทัด
            #    เคสจริง 09/11/26: ยกมา 9,693 + บิลจริง 9,693 วันเดียวกัน → ยอดค้างเกินจริง 9,693
            #    (เจ้าของยืนยัน 10/11/2569 ว่าวันนั้นมีของส่งใบเดียว)
            real = conn.execute(
                "SELECT id FROM payable_bills WHERE group_id=? AND doc_date=? "
                "AND (note IS NULL OR note<>?) AND ABS(amount-?)<0.01 AND id<>? ORDER BY id LIMIT 1",
                (group_id, doc_date, _PAYABLE_CARRY_NOTE, float(amount), rid)).fetchone()
            if real:
                conn.execute("DELETE FROM payable_bills WHERE id=?", (rid,))
                print(f"[payable] ไม่ลง 'ยกมา' {amount:,.2f} วันที่ {doc_date} — มีบิลจริงยอดเดียวกันอยู่แล้ว "
                      f"group={group_id}", flush=True)
                conn.commit()
                return real["id"]
        conn.commit()
    return rid

def save_payable_payment(group_id: str, amount: float, sender=None, ref_number=None, slip_dt=None, doc_date: str = None, allocated: float = 0, settle_note: str = None) -> int:
    doc_date = doc_date or datetime.now(TZ).date().isoformat()
    now   = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    with _db() as conn:
        rid = conn.insert_returning_id(
            "INSERT INTO payable_payments (group_id, doc_date, amount, sender, ref_number, slip_datetime, recorded_at, allocated, settle_note) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (group_id, doc_date, float(amount), sender, ref_number, slip_dt, now, float(allocated or 0), settle_note))
        conn.execute("INSERT INTO groups (group_id) VALUES (?) ON CONFLICT DO NOTHING", (group_id,))
        conn.commit()
    return rid


_COMBO_MAX_LINES = int(os.environ.get("PAYABLE_COMBO_MAX_LINES", "14"))


def _exact_combo(lines, target: float):
    """หา 'ชุดบิล' ที่ยอดค้างบวกกันได้เท่ายอดจ่ายพอดี — คืนชุดนั้น หรือ None

    lines = [(id, doc_date, remaining), ...] · เทียบเป็นสตางค์ (int) กันปัญหาทศนิยมลอย
    ⚠️ เจอมากกว่า 1 ชุดที่บวกได้เท่ากัน = **เดาไม่ได้ ต้องคืน None**
       เรื่องเงินห้ามเดา — ตัดผิดใบแล้วหนี้เพี้ยนสองทาง (ใบที่ควรจ่ายยังค้าง ใบที่ไม่ควรกลับหาย)
    จำกัดจำนวนบรรทัดที่เอามาจับคู่ กันคำนวณบานปลาย (2^14 = 16,384 ชุด ยังเร็วมาก)"""
    lines = list(lines)[:_COMBO_MAX_LINES]
    if not lines:
        return None
    cents = [int(round(float(r[2]) * 100)) for r in lines]
    goal = int(round(float(target) * 100))
    if goal <= 0:
        return None
    hit = None
    for k in range(2, len(lines) + 1):          # k=1 (ใบเดียวตรงเป๊ะ) มีขั้นตอนก่อนหน้าจัดการแล้ว
        for combo in itertools.combinations(range(len(lines)), k):
            if sum(cents[i] for i in combo) == goal:
                if hit is not None:
                    return None                 # ชุดที่สอง = กำกวม ไม่ตัดให้
                hit = combo
    return [lines[i] for i in hit] if hit else None


# เงินจ่ายลอยมากกว่านี้ = ไม่จับชุดให้ — ยิ่งหลายก้อน ยิ่งมีชุดที่ 'บังเอิญ' บวกได้เท่าบิลใบใดใบหนึ่ง
_COMBO_MAX_FLOATS = int(os.environ.get("PAYABLE_COMBO_MAX_FLOATS", "6"))


def _float_combos(bills, floats, amount: float, pay_date: str, only_dates=None):
    """จ่ายบิลใบเดียวเป็นหลายก้อน: 'เงินจ่ายที่ยังไม่ผูก' + ก้อนที่เพิ่งเข้ามา = ยอดค้างของบิลใบเดียวพอดี
    (เจ้าของตกลง 2026-12-26 · เคสจริง: จ่าย 6,250 (23/12) + 90 (24/12) = บิล 23/12 6,340)

    bills / floats = [{id, doc_date, left}] · only_dates = วันของบิลที่คนโน้ตไว้ (None = ทั้งบัญชี)
    คืน (match, options) — แต่ละตัวเลือก = {"bill", "floats", "new": ก้อนใหม่อยู่ในชุดนี้ไหม}
      match   = ชุดเดียวที่เป็นไปได้ → ผูกได้เลย
      options = มีได้มากกว่า 1 แบบ → **ห้ามเดา** ต้องถามคน (match เป็น None)
    🔴 'ชุดเดียว' นับรวมชุดของเงินเก่าล้วนๆ ที่แย่งบิล/แย่งเงินก้อนเดียวกันด้วย
       เช่น 6,250 ก้อนเก่า ตรงกับบิลอีกใบพอดีอยู่แล้ว = ไม่รู้ว่าเป็นของใบไหน
    เงินที่โอน 'ก่อนวันของบิล' ไม่นับ — จ่ายบิลที่ยังไม่มีไม่ได้"""
    if not bills or not floats:
        return None, []
    if len(floats) > _COMBO_MAX_FLOATS:
        print(f"[payable] เงินจ่ายลอย {len(floats)} ก้อน (เกิน {_COMBO_MAX_FLOATS}) — ไม่จับชุดให้", flush=True)
        return None, []

    def cents(v):
        return int(round(float(v) * 100))

    by_left = {}
    for b in bills:
        by_left.setdefault(cents(b["left"]), []).append(b)
    new_cents = cents(amount)
    hits, others = [], []       # hits = ชุดที่มีก้อนใหม่ · others = เงินเก่าล้วนที่ลงบิลอื่นได้พอดี
    for k in range(1, len(floats) + 1):
        for combo in itertools.combinations(floats, k):
            total = sum(cents(f["left"]) for f in combo)
            first = min(f["doc_date"] or "" for f in combo)
            for b in by_left.get(total + new_cents, ()):
                if (b["doc_date"] <= min(first, pay_date)
                        and (not only_dates or b["doc_date"] in only_dates)):
                    hits.append({"bill": b, "floats": list(combo), "new": True})
            for b in by_left.get(total, ()):
                if b["doc_date"] <= first:
                    others.append({"bill": b, "floats": list(combo), "new": False})
    if not hits:
        return None, []
    bill_ids = {h["bill"]["id"] for h in hits}
    pay_ids  = {f["id"] for h in hits for f in h["floats"]}
    clash = [o for o in others if o["bill"]["id"] in bill_ids or pay_ids & {f["id"] for f in o["floats"]}]
    if len(hits) == 1 and not clash:
        return hits[0], []
    return None, hits + clash


def _payable_float_combos(conn, group_id: str, amount: float, pay_date: str = None, only_dates=None):
    """อ่านบิลค้าง + เงินจ่ายที่ยังไม่ผูกจากฐาน แล้วให้ _float_combos ตัดสิน"""
    bills = [{"id": r["id"], "doc_date": r["doc_date"], "amount": float(r["amount"] or 0),
              "paid": float(r["paid"] or 0), "left": float(r["amount"] or 0) - float(r["paid"] or 0)}
             for r in conn.execute(
                 "SELECT id, doc_date, amount, COALESCE(paid,0) paid FROM payable_bills "
                 "WHERE group_id=? AND (amount - COALESCE(paid,0))>0.01 ORDER BY doc_date, id",
                 (group_id,)).fetchall()]
    floats = [{"id": r["id"], "doc_date": r["doc_date"], "allocated": float(r["allocated"] or 0),
               "note": r["settle_note"], "left": float(r["amount"] or 0) - float(r["allocated"] or 0)}
              for r in conn.execute(
                  "SELECT id, doc_date, amount, COALESCE(allocated,0) allocated, settle_note FROM payable_payments "
                  "WHERE group_id=? AND (amount - COALESCE(allocated,0))>0.01 ORDER BY doc_date, id",
                  (group_id,)).fetchall()]
    return _float_combos(bills, floats, amount,
                         pay_date or datetime.now(TZ).date().isoformat(), only_dates)


def _payable_combo_options(group_id: str, pay_for_date, amount: float,
                           left_after: float = None, from_memo: bool = False, pay_date: str = None) -> list:
    """ชุดที่เป็นไปได้มากกว่า 1 แบบ — ไว้ถามคน · นิยามเดียวกับด่านใน _payable_settle ข้อ (2b) เป๊ะ
    เรียก 'หลัง settle ไม่ตัดให้ และก่อนบันทึกก้อนใหม่' เท่านั้น"""
    if left_after is not None:
        return []
    dates = [pay_for_date] if isinstance(pay_for_date, str) else list(pay_for_date or [])
    dates = [d for d in dates if d]
    with _db() as conn:
        return _payable_float_combos(conn, group_id, amount, pay_date, dates if from_memo else None)[1]


def _payable_combo_question(amount: float, options: list) -> str:
    def dm(d):
        return _ddmmyy(d)[:5]
    lines = []
    for i, o in enumerate(options[:6]):
        parts = [f"{dm(f['doc_date'])} {f['left']:,.2f}" for f in o["floats"]]
        if o["new"]:
            parts.append(f"ก้อนนี้ {amount:,.2f}")
        lines.append(f"   {chr(9312+i)} {' + '.join(parts)} = บิล {dm(o['bill']['doc_date'])} ค้าง {o['bill']['left']:,.2f}")
    if len(options) > 6:
        lines.append(f"   … และอีก {len(options) - 6} แบบ")
    return (f"❓ จ่าย {amount:,.2f} — รวมกับเงินที่จ่ายไว้ก่อนแล้วตรงกับบิลได้หลายแบบ บอทเลือกเองไม่ได้:\n"
            + "\n".join(lines) +
            "\n👉 พิมพ์ทีละก้อน  ย้ายจ่าย <วัน> <ยอดจ่าย> ไปบิล <วัน> <ยอดบิล>\n"
            "✅ ยอดรวมค้างจ่ายถูกต้องแล้ว — ที่ยังไม่รู้คือ 'ใบไหน' เท่านั้น")


def _payable_settle(group_id: str, pay_for_date, amount: float,
                    left_after: float = None, from_memo: bool = False, pay_date: str = None):
    """ตัดยอดจ่ายเข้ากับ 'บรรทัดบิล/ค้าง' โดยตรง — ลำดับการเลือกใบ (เจ้าของตกลง 2026-08-13
      · เพิ่มข้อ (1c) และด่านกำกวม เจ้าของตกลง 2026-11-10):
      (1) ยอดค้างตรงเป๊ะ 'ในวันที่ที่โน้ตบนสลิป'
      (1c) โน้ตบอก 'ค้าง N' → ใบที่ 'ค้าง − จ่าย = N' พอดี  ← คนเขียนเอง ชัวร์กว่าทุกข้อที่เหลือ
      (2) ยอดค้างตรงเป๊ะ 'ทั้งบัญชี' เก่าสุดก่อน — **ข้ามถ้าวันที่มาจากโน้ตคน** (from_memo)
      (2b) เงินจ่ายที่ยังไม่ผูก + ก้อนนี้ = ยอดค้างของบิลใบเดียวพอดี → ผูกให้ทั้งชุด (เจ้าของตกลง 2026-12-26)
          ตรงได้หลายใบ/หลายชุด = ไม่ผูก ให้คนบอก · โน้ตคนระบุวัน = ดูเฉพาะบิลวันนั้น
          โน้ตบอก 'ค้าง N' = คนบอกว่ายังไม่ครบใบ → ข้ามข้อนี้
      (3) ไม่มีใบยอดตรง → FIFO บิลของวันที่ที่โน้ตไว้ (ตัดบางส่วนได้)
          ⚠️ เว้นแต่ 'เลือกไม่ได้' = มีบิลค้างมากกว่า 1 ใบที่ยอดค้างมากกว่ายอดจ่าย
             (จ่ายก้อนนี้ลงใบไหนก็ได้ทั้งนั้น) → ไม่ตัดเลย ให้คนบอกว่าใบไหน

    left_after = ยอดใน 'ค้าง N' บนโน้ต (เหลือค้างหลังจ่ายใบนี้) · from_memo = วันที่มาจากโน้ตคน ไม่ใช่ AI
    pay_date = วันของเงินก้อนนี้ (ค่าเดียวกับ doc_date ที่จะบันทึก · None = วันนี้)
    'ยอดตรงเป๊ะชนะวันที่' เพราะร้านจ่ายเป็นรายใบ — วันที่ที่ AI อ่านจากสลิปมักเป็นวันโอน ไม่ใช่วันของบิล
    จ่ายครบ = ลบบรรทัดนั้น, จ่ายบางส่วน = ลดยอดบรรทัดเหลือเท่าที่ค้าง (เรียงค้างยกมาก่อน แล้ว FIFO)
    คืน (allocated_total, [ข้อความสรุปบรรทัดที่ตัด], settle_note) — ส่วนที่ตัดได้จะถูกหักจาก amount ที่ลดยอดรวม กันนับซ้ำ
    settle_note = วันที่ของบรรทัดที่ถูกตัด (แบบสั้น คั่นด้วย ,) ไว้โชว์ในรายงานว่า 'จ่ายตัดของวันไหน'"""
    # รับได้ทั้ง 'วันเดียว' (แบบเดิม) และ 'หลายวัน' (โน้ตระบุหลายบิล)
    pay_dates = [pay_for_date] if isinstance(pay_for_date, str) else list(pay_for_date or [])
    pay_dates = [d for d in pay_dates if d]
    pay_for_date = pay_dates[0] if pay_dates else None

    remaining = float(amount)
    allocated_total = 0.0
    settled = []
    settle_dates = []

    def fdate(d):
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m/%y")
        except (ValueError, TypeError):
            return d or "-"

    def fdate_short(d):
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m")
        except (ValueError, TypeError):
            return d or "-"

    # หาบรรทัด 'ยังค้างจริง' (amount − paid > 0) ที่ยอดค้างตรงกับยอดจ่ายเป๊ะ — ค้างยกมาก่อน แล้วเก่าสุด
    _EXACT = ("SELECT id, doc_date, amount, COALESCE(paid,0) paid FROM payable_bills "
              "WHERE group_id=? AND ABS((amount - COALESCE(paid,0)) - ?)<0.01 "
              "AND (amount - COALESCE(paid,0))>0.01 ")
    _EXACT_ORDER = "ORDER BY CASE WHEN note=? THEN 0 ELSE 1 END, doc_date, id LIMIT 1"

    with _db() as conn:
        rows = []
        if pay_dates:      # (1) วันที่ที่โน้ตไว้ (ทุกวัน) + ยอดตรงเป๊ะทั้งใบ = ชัวร์สุด
            _ph = ",".join("?" * len(pay_dates))
            rows = conn.execute(_EXACT + f"AND doc_date IN ({_ph}) " + _EXACT_ORDER,
                                (group_id, float(amount), *pay_dates, _PAYABLE_CARRY_NOTE)).fetchall()
        if not rows and pay_dates and left_after is not None:
            # (1c) โน้ตบอก 'ค้าง N' → ใบที่จ่ายก้อนนี้แล้วเหลือ N พอดี (คนเขียนเอง = ชัวร์สุด)
            # เคสจริง 08/11/26: โอน 1,464 โน้ต 'ไส้ (8/11) ค้าง 10,000' · วันนั้นมี 15,705 กับ 11,464
            #   11,464 − 1,464 = 10,000 ✅  ·  15,705 − 1,464 = 14,241 ✗  → ชี้ใบได้ไม่ต้องเดา
            _ph = ",".join("?" * len(pay_dates))
            rows = conn.execute(
                "SELECT id, doc_date, amount, COALESCE(paid,0) paid FROM payable_bills "
                f"WHERE group_id=? AND doc_date IN ({_ph}) "
                "AND ABS((amount - COALESCE(paid,0)) - ? - ?)<0.01 "
                "AND (amount - COALESCE(paid,0))>0.01 "
                "ORDER BY CASE WHEN note=? THEN 0 ELSE 1 END, doc_date, id LIMIT 1",
                (group_id, *pay_dates, float(amount), float(left_after), _PAYABLE_CARRY_NOTE)).fetchall()
            if rows:
                print(f"[payable] จับคู่จากโน้ต 'ค้าง {left_after:,.2f}' → บิล {rows[0]['doc_date']} "
                      f"ยอด {float(rows[0]['amount']):,.2f}", flush=True)
        if not rows and len(pay_dates) >= 2:
            # (1b) โน้ตระบุหลายบิล → หาชุดที่ 'ยอดค้างรวมกันเท่ายอดโอนพอดี' ในวันที่ที่โน้ตไว้
            # เคสจริง 22/08/26: โอน 9,027 โน้ต '(19/8 และ 21/8) 2 บิล' = 5,939 + 3,088 พอดี
            _ph = ",".join("?" * len(pay_dates))
            cand = conn.execute(
                "SELECT id, doc_date, amount, COALESCE(paid,0) paid FROM payable_bills "
                f"WHERE group_id=? AND doc_date IN ({_ph}) AND (amount - COALESCE(paid,0))>0.01 "
                "ORDER BY doc_date, id", (group_id, *pay_dates)).fetchall()
            picked = _exact_combo(
                [(r["id"], r["doc_date"], float(r["amount"] or 0) - float(r["paid"] or 0)) for r in cand],
                float(amount))
            if picked:
                _ids = {p[0] for p in picked}
                rows = [r for r in cand if r["id"] in _ids]
                print(f"[payable] จับคู่ชุดบิลตรงยอดพอดี {len(rows)} ใบ "
                      f"({', '.join(str(p[1]) for p in picked)}) = {amount:,.2f}", flush=True)
        if not rows and not from_memo:
            # (2) ยอดตรงเป๊ะ 'ทั้งบัญชี' (เก่าสุดก่อน) — ชนะการตัดบางส่วนตามวันที่ที่โน้ตไว้
            # 🔴 ข้ามข้อนี้เมื่อวันที่มาจาก 'โน้ตที่คนเขียนเอง' (from_memo) — คนบอกวันมาแล้ว
            #    ห้ามข้ามวันไปจับใบอื่นที่ยอดบังเอิญตรง (เคสจริง 08/11/26: จ่าย 10,000 ของบิล 11,464
            #    แต่บิล 13,102 เหลือค้าง 10,000 พอดี → ข้อนี้จะลากไปตัดผิดวันทั้งก้อน)
            # เคสจริง 12/08/26: จ่าย 2,867 = ค่าบิล 03/08 เป๊ะ แต่สลิปให้วันที่ 12/08 มา
            # ของเดิมจำกัดเฉพาะวันที่โน้ต → ไปตัดบางส่วนบิล 12/08 (15,091) ผิดใบ บิล 03/08 ค้างค้างอยู่
            rows = conn.execute(_EXACT + _EXACT_ORDER,
                                (group_id, float(amount), _PAYABLE_CARRY_NOTE)).fetchall()
        combo_unsure = False
        if not rows and left_after is None:
            # (2b) จ่ายบิลใบเดียวเป็นหลายก้อน — ต้องมาก่อน (3) ไม่งั้นก้อนปิดท้ายไปตัดบางส่วนของบิลวันอื่น
            # เคสจริง 23/12/26: วันนั้นมีบิล 6,340 กับ 8,798 · จ่าย 6,250 เลือกไม่ได้ → ลอย
            #   วันถัดมาจ่ายอีก 90 → 6,250 + 90 = 6,340 พอดี ชี้ใบได้แล้ว ไม่ต้องเดา
            match, opts = _payable_float_combos(conn, group_id, amount, pay_date,
                                                pay_dates if from_memo else None)
            if match:
                b = match["bill"]
                moved = sum(f["left"] for f in match["floats"])
                ok = conn.execute(
                    "UPDATE payable_bills SET paid=COALESCE(paid,0)+? WHERE id=? AND ABS(COALESCE(paid,0)-?)<0.01",
                    (moved, b["id"], b["paid"])).rowcount == 1
                for f in match["floats"]:
                    note = ",".join(x for x in (f["note"], fdate_short(b["doc_date"])) if x)
                    ok = ok and conn.execute(
                        "UPDATE payable_payments SET allocated=COALESCE(allocated,0)+?, settle_note=? "
                        "WHERE id=? AND ABS(COALESCE(allocated,0)-?)<0.01",
                        (f["left"], note, f["id"], f["allocated"])).rowcount == 1
                if ok:
                    rows = [{"id": b["id"], "doc_date": b["doc_date"], "amount": b["amount"],
                             "paid": b["paid"] + moved}]
                    print(f"[payable] จับคู่เงินจ่าย {len(match['floats']) + 1} ก้อน "
                          f"({' + '.join(format(f['left'], ',.2f') for f in match['floats'])} + {amount:,.2f}) "
                          f"→ บิล {b['doc_date']} ยอด {b['amount']:,.2f}", flush=True)
                else:      # สลิปอีกใบเพิ่งแตะแถวเดียวกัน → ถอยทั้งชุด ปล่อยลอยไว้ (ยอดรวมยังถูก)
                    conn.rollback()
                    combo_unsure = True
                    print(f"[payable] ⚠️ จับชุดชนกับรายการที่เข้าพร้อมกัน — ไม่ผูกให้ group={group_id}", flush=True)
            elif opts and not from_memo:
                combo_unsure = True
                print(f"[payable] ⚠️ เลือกไม่ได้: จ่าย {amount:,.2f} รวมกับเงินลอยแล้วตรงได้ {len(opts)} แบบ "
                      f"— ไม่ตัดให้ รอคนชี้ใบ", flush=True)
        if not rows and pay_dates and not combo_unsure:
            # (3) ไม่มีใบ/ชุดยอดตรงเลย → ตัดบิลของ 'ทุกวันที่ที่โน้ตไว้' แบบ FIFO (ตัดบางส่วนได้)
            _ph = ",".join("?" * len(pay_dates))
            rows = conn.execute(
                "SELECT id, doc_date, amount, COALESCE(paid,0) paid FROM payable_bills "
                f"WHERE group_id=? AND doc_date IN ({_ph}) AND (amount - COALESCE(paid,0))>0.01 "
                "ORDER BY CASE WHEN note=? THEN 0 ELSE 1 END, doc_date, id",
                (group_id, *pay_dates, _PAYABLE_CARRY_NOTE)).fetchall()
            # 🔴 ด่านกำกวม (เจ้าของตกลง 2026-11-10) — 'เงินก้อนนี้ลงใบไหนก็ได้ทั้งนั้น' = ห้ามเดา
            #    นิยาม: มีบิลค้างมากกว่า 1 ใบ ที่ยอดค้าง 'มากกว่า' ยอดจ่าย
            #    เคสจริง 01/11/26: บิล 16,320 กับ 13,102 · จ่าย 3,102 → ลงได้ทั้งคู่ ของเดิม FIFO
            #      ไปตัด 16,320 ผิดใบ (เจ้าของตั้งใจให้ 13,102 เหลือค้าง 10,000)
            #    ⚠️ จ่ายที่ 'ล้นใบ' ไม่กำกวม เช่น บิล 1,000 + 2,000 จ่าย 1,500 → มีใบเดียวที่ค้างเกิน
            #      1,500 จึงยัง FIFO ตามเดิม (กระจาย 1,000 + 500) — พฤติกรรมนี้ไม่เปลี่ยน
            if len(rows) > 1 and sum(1 for r in rows
                                     if float(r["amount"] or 0) - float(r["paid"] or 0) > float(amount) + 0.01) > 1:
                print(f"[payable] ⚠️ เลือกไม่ได้: จ่าย {amount:,.2f} ลงได้หลายใบใน {','.join(pay_dates)} "
                      f"— ไม่ตัดให้ รอคนชี้ใบ", flush=True)
                rows = []
        for r in rows:
            if remaining <= 0.01:
                break
            line_remaining = float(r["amount"] or 0) - float(r["paid"] or 0)
            take = min(remaining, line_remaining)
            # ไม่ลบบรรทัด — แค่บวก 'paid' (บรรทัดยังอยู่ในรายงานรอบนี้ โชว์ว่าจ่ายแล้ว; ลบตอนสรุปรอบถัดไป)
            conn.execute("UPDATE payable_bills SET paid=COALESCE(paid,0)+? WHERE id=?", (take, r["id"]))
            remaining -= take
            allocated_total += take
            full = (line_remaining - take) <= 0.01
            settled.append(f"{fdate(r['doc_date'])} −{take:,.2f}" + (" (ครบ)" if full else f" (เหลือ {line_remaining - take:,.2f})"))
            settle_dates.append(fdate_short(r["doc_date"]))
        conn.commit()
    return allocated_total, settled, (",".join(settle_dates) or None)


def _payable_ambiguous_bills(group_id: str, pay_for_date, amount: float) -> list:
    """บิลค้างของ 'วันที่ที่โน้ตไว้' ที่ยอดค้างมากกว่ายอดจ่าย — คืนเมื่อมีมากกว่า 1 ใบ (= เลือกไม่ได้)

    ใช้บอกคนว่า 'ทำไมไม่ตัดให้' — นิยามเดียวกับด่านกำกวมใน _payable_settle ข้อ (3) เป๊ะ
    (ถ้าสองที่นี้ไม่ตรงกัน จะเกิดเคส 'ไม่ตัดให้แต่ก็ไม่บอกว่าทำไม' = เงียบ ซึ่งแย่กว่าตัดผิด)
    คืน [] = ไม่กำกวม (ไม่ตัดเพราะเหตุอื่น เช่น วันนั้นไม่มีบิลค้างเลย)"""
    dates = [pay_for_date] if isinstance(pay_for_date, str) else list(pay_for_date or [])
    dates = [d for d in dates if d]
    if not dates:
        return []
    _ph = ",".join("?" * len(dates))
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, doc_date, amount, COALESCE(paid,0) paid FROM payable_bills "
            f"WHERE group_id=? AND doc_date IN ({_ph}) AND (amount - COALESCE(paid,0))>0.01 "
            "ORDER BY doc_date, id", (group_id, *dates)).fetchall()
    over = [r for r in rows if float(r["amount"] or 0) - float(r["paid"] or 0) > float(amount) + 0.01]
    return over if (len(rows) > 1 and len(over) > 1) else []


def _amb_dates(rows) -> list:
    """วันที่ (ไม่ซ้ำ เรียงตามที่เจอ) ของบิลที่กำกวม — ไว้พิมพ์ในข้อความถาม"""
    out = []
    for r in rows:
        d = r["doc_date"]
        if d and d not in out:
            out.append(d)
    return out


_MASKED_REF = re.compile(r"[x*]{3,}", re.I)
# รหัสร้านค้า KBank (KB + 12 หลัก) — ฝังอยู่ใน 'รหัสธุรกรรม' สลิป Scan to Pay ทุกธนาคาร
# เช่น EMPKB000001944107005 (MAKE/K+) · KPS004KB000001944107 (SCB) = ซ้ำทุกใบที่จ่ายเข้าร้าน ไม่ใช่เลขรายการ
_MERCHANT_REF = re.compile(r"KB\d{12}", re.I)


def _is_merchant_ref(ref: str, info: dict = None) -> bool:
    r = _norm_match_text(ref or "").upper()
    if not r:
        return False
    if _MERCHANT_REF.search(r):
        return True
    acct = _norm_match_text((info or {}).get("receiver_account") or "").upper()
    # รหัสร้านค้า (ตัวอักษร+ตัวเลข ไม่ปิดบัง) ฝังอยู่ในเลขอ้างอิง = เลขของร้าน
    return bool(acct and len(acct) >= 10 and not _MASKED_REF.search(acct)
                and re.search(r"[A-Z]", acct) and acct in r)


def _clean_ref_number(info: dict):
    """ทิ้งเลขอ้างอิงที่จริงๆ แล้วเป็น 'เลขบัญชี/พร้อมเพย์ที่ถูกปิดบัง' — แก้ที่ตัวข้อมูล ไม่ใช่รอ AI แม่น

    เคสจริง 24/08/26: AI หยิบเลขพร้อมเพย์ปลายทาง 'XXXXXXXXXXXXX5949' มาใส่ช่องอ้างอิง
      → 15/08 นลินทิพย์ 1,289 กับ 24/08 สหราช 2,075 ได้ 'เลขอ้างอิง' เดียวกัน
      → ระบบฟันธง '🚨 สลิปถูกตัดต่อ' ทั้งที่เป็นคนละรายการคนละคนโดยสิ้นเชิง
    เลขอ้างอิงจริงไม่มีการปิดบัง (เห็นครบทุกตัว) — เจอ x/* ติดกันตั้งแต่ 3 ตัว = ไม่ใช่เลขอ้างอิง
    ผลเสียของการทิ้ง = เสียตัวกันสลิปซ้ำของใบนั้นใบเดียว · ผลเสียของการเก็บไว้ = ปฏิเสธเงินลูกค้าจริง"""
    ref = str(info.get("ref_number") or "").strip()
    if not ref:
        info["ref_number"] = None      # ช่องว่าง/ช่องว่างล้วน → ให้เป็น None ไปเลย กันไปเทียบซ้ำกับค่าว่าง
        return
    if _MASKED_REF.search(ref):
        print(f"[slip] เลขอ้างอิงถูกปิดบัง ('{ref}') = เลขบัญชี ไม่ใช่เลขรายการ → ทิ้ง", flush=True)
        info["ref_number"] = None
        return
    acct = _norm_match_text(info.get("receiver_account") or "")
    if acct and len(acct) >= 4 and _norm_match_text(ref) == acct:
        print(f"[slip] เลขอ้างอิงตรงกับเลขบัญชีปลายทาง → หยิบผิดช่อง ทิ้ง", flush=True)
        info["ref_number"] = None
        return
    # เคสจริง 20/12/26: สลิป MAKE 708 บาท (ตรงบิล B15) ได้ ref=รหัสธุรกรรมร้าน EMPKB…005
    #   → ชนใบ 419 บาทของลูกค้าอีกคน → เตือน 'เลขอ้างอิงซ้ำ ยอดไม่ตรง' ผิด
    # รหัสร้านใช้กันสลิปซ้ำไม่ได้ → ใช้ 'เลขที่รายการ' (txn_no) แทน ถ้าไม่มีก็ทิ้ง (ยังมีด่านยอด+เวลา)
    if _is_merchant_ref(ref, info):
        txn = "".join(str(info.get("txn_no") or "").split())
        if txn and not _MASKED_REF.search(txn) and not _is_merchant_ref(txn, info) and len(txn) >= 8:
            print(f"[slip] ref '{ref}' = รหัสร้านค้า → ใช้เลขที่รายการ '{txn}' แทน", flush=True)
            info["ref_number"] = txn.upper()
        else:
            print(f"[slip] ref '{ref}' = รหัสร้านค้า (ซ้ำทุกใบ) ไม่มีเลขที่รายการ → ทิ้ง", flush=True)
            info["ref_number"] = None


def _payment_ref_exists(group_id: str, ref_number: str) -> bool:
    if not ref_number:
        return False
    with _db() as conn:
        row = conn.execute(
            "SELECT 1 FROM payable_payments WHERE group_id=? AND ref_number=? LIMIT 1",
            (group_id, ref_number)).fetchone()
    return row is not None

def build_payable_summary(group_id: str, date_str=None) -> str:
    """สรุปยอดค้างจ่าย 'รายวัน': ยกเข้า + บิลวันนั้น − จ่ายวันนั้น = ค้างสิ้นวัน"""
    d = date_str or datetime.now(TZ).date().isoformat()
    opening      = _payable_opening(group_id)
    bills_before = _payable_sum("payable_bills", group_id, before_date=d, net_paid=True)
    pays_before  = _payable_sum("payable_payments", group_id, before_date=d, net_allocated=True)
    carry_in     = opening + bills_before - pays_before
    bills_today  = _payable_sum("payable_bills", group_id, on_date=d, net_paid=True)
    pays_today   = _payable_sum("payable_payments", group_id, on_date=d, net_allocated=True)
    carry_out    = carry_in + bills_today - pays_today
    with _db() as conn:
        n_bill = conn.execute("SELECT COUNT(*) c FROM payable_bills WHERE group_id=? AND doc_date=?", (group_id, d)).fetchone()["c"]
        n_pay  = conn.execute("SELECT COUNT(*) c FROM payable_payments WHERE group_id=? AND doc_date=?", (group_id, d)).fetchone()["c"]
        n_unread = conn.execute("SELECT COUNT(*) c FROM image_misses WHERE group_id=? AND stat_date=? AND reason='payable_unread'", (group_id, d)).fetchone()["c"]
    msg = (
        f"📊 สรุปหนี้ {PAYABLE_VENDOR}\n"
        f"📅 ประจำวันที่ {d}\n"
        "─────────────────\n"
        f"ยอดยกเข้า: {carry_in:,.2f} บาท\n"
        f"📥 บิลซื้อวันนี้: +{bills_today:,.2f} ({n_bill} รายการ)\n"
        f"💸 จ่ายวันนี้: −{pays_today:,.2f} ({n_pay} รายการ)\n"
        "─────────────────\n"
        f"💰 ค้างจ่ายสะสม: {carry_out:,.2f} บาท"
    )
    if n_unread:
        msg += f"\n⚠️ มีรูปที่อ่านไม่ออก/ยังไม่ได้บันทึก {n_unread} ใบ — โปรดส่งใหม่หรือพิมพ์ยอดเอง"
    return msg


def build_payable_ledger(acct: str, with_total: bool = True) -> str:
    """สรุปหนี้แบบ 'รายวัน' — โชว์ทุกบิล/สลิปเป็นบรรทัดของตัวเอง (ไม่รวมวันเดียวกัน); ไม่โชว์ยอดค้างรายบรรทัด
    with_total=True → ต่อท้ายด้วย 'ยอดค้างสะสมรวม' บรรทัดเดียว (กลุ่ม 2 mirror)
    with_total=False → ไม่มียอดรวม (กลุ่ม 1 primary)"""
    with _db() as conn:
        bill_rows = conn.execute(
            "SELECT doc_date, amount, COALESCE(paid,0) paid, note FROM payable_bills "
            "WHERE group_id=? ORDER BY doc_date, id", (acct,)).fetchall()
        pay_rows = conn.execute(
            "SELECT doc_date, amount, COALESCE(allocated,0) allocated FROM payable_payments "
            "WHERE group_id=? ORDER BY doc_date, id", (acct,)).fetchall()
    opening = _payable_opening(acct)
    bar = "━━━━━━━━━━━━━"

    def fdate(d):
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m/%y")
        except (ValueError, TypeError):
            return d or "-"

    def paid_tag(gross, paid):   # ป้ายต่อท้ายบรรทัดบิล/ค้าง บอกว่าจ่ายไปเท่าไหร่
        if paid >= gross - 0.01:
            return "  ✅ จ่ายครบ"
        if paid > 0.01:
            return f"  💸 จ่าย {paid:,.2f} (เหลือ {gross - paid:,.2f})"
        return ""

    # รวมเป็น 'รายการ' เรียงตามวัน แต่คงแต่ละบิล/สลิปเป็นบรรทัดของตัวเอง (วันเดียวกันก็แยกบรรทัด)
    events = []   # (doc_date, order, idx, kind, amount, paid)
    for i, r in enumerate(bill_rows):
        is_carry = (r["note"] == _PAYABLE_CARRY_NOTE)
        events.append((r["doc_date"], 0 if is_carry else 1, i,
                       "carry" if is_carry else "bill", float(r["amount"] or 0), float(r["paid"] or 0)))
    for i, r in enumerate(pay_rows):
        net = float(r["amount"] or 0) - float(r["allocated"] or 0)   # ส่วนที่ยังไม่ถูกตัดเข้าบิล
        if net > 0.01:
            events.append((r["doc_date"], 2, i, "pay", net, 0.0))
    events.sort(key=lambda e: (e[0], e[1], e[2]))
    if not events and not opening:
        return f"📋 สรุปหนี้ {PAYABLE_VENDOR} — รายวัน\n{bar}\nยังไม่มีรายการ"

    # เส้นคั่น 'บล็อกยอดยกมา' ใช้ได้เฉพาะตอนแถวยกมาอยู่รวมกันบนสุดจริงๆ
    # 🪤 เรียงตาม doc_date เป็นหลัก → 'ยกมา' ที่ลงวันกลางๆ จะไปแทรกกลางรายการ
    #    ของเดิมเช็กแค่ 'มียกมาอยู่ที่ไหนสักที่' แล้วยิงเส้นคั่นหลังแถวแรกที่ไม่ใช่ยกมา
    #    → เส้นไปตกหลังบรรทัดแรกแบบไร้ความหมาย (เจ้าของเห็น 16/11/69)
    #    ป้าย 'ยกมา' บนแต่ละบรรทัดบอกตัวเองอยู่แล้ว ไม่รวมหัวก็ไม่ต้องขีดเส้น
    _n_carry  = sum(1 for e in events if e[3] == "carry")
    has_carry = _n_carry > 0 and all(e[3] == "carry" for e in events[:_n_carry])
    lines = [f"📋 สรุปหนี้ {PAYABLE_VENDOR} — รายวัน", bar]
    if opening:   # โชว์ยอดยกมา 'ก้อนเดียว' เฉพาะกรณีตั้งด้วยคำสั่ง 'ตั้งยอดยกมา' (บล็อกค้างจะกระจายเป็นรายวันแทน)
        lines += [f"📌 ยอดยกมา   {opening:,.2f}", bar]
    running = opening
    sep_added = False   # คั่นบล็อก 'ยอดค้างยกมา' ออกจากบิล/จ่ายปกติ 1 เส้น
    for d, _o, _i, kind, amt, paid in events:
        if kind == "carry":
            part = f"ยกมา {amt:,.2f}" + paid_tag(amt, paid); running += amt - paid
        elif kind == "bill":
            part = f"📥+{amt:,.2f}" + paid_tag(amt, paid);   running += amt - paid
        else:   # pay
            part = f"💸−{amt:,.2f}";                          running -= amt
        # เส้นคั่นเฉพาะตอน 'เพิ่งผ่านบล็อกยกมามาจริงๆ' — ของเดิมเช็กแค่ว่ามียกมาอยู่ที่ไหนสักที่
        # ทำให้การ์ดที่ยกมาอยู่กลาง/ท้ายได้เส้นคั่นซ้อนกับเส้นหัวการ์ด 2 เส้นติด (เจ้าของเห็น 10/11/69)
        if has_carry and not sep_added and kind != "carry" and lines[-1] != bar:   # แถวแรกหลังยกมา → เส้นคั่น
            lines.append(bar); sep_added = True
        lines.append(f"{fdate(d)}  {part}")
    if with_total:   # กลุ่ม 2: โชว์เฉพาะ 'บรรทัดสุดท้าย' (ยอดค้างสะสมรวม) ไม่โชว์ยอดค้างรายบรรทัด
        lines += [bar, f"💰 ค้างจ่ายสะสม   {running:,.2f} บาท"]
    # สอนตรงจุดที่คนกำลังมองอยู่ — เคสจริง 15/11/2569 แก้การ์ดแล้วส่งกลับ
    # ⚠️ ห้ามมี '=' ในป้ายนี้ ไม่งั้นตอนวางการ์ดกลับเพื่อกู้ยอดจะถูกนับเป็น 'บรรทัดอ่านไม่ได้'
    lines.append("⚠️ แก้ตัวเลขในการ์ดนี้แล้วส่งกลับไม่ได้ — ใช้  ลบบิล / บิล")
    return "\n".join(lines)


def _payable_report_recipients(acct: str):
    """คืน [(group, with_total), ...] ที่ต้องส่งสรุปหนี้รายวันของบัญชี acct ตอนตี1
    - บัญชี mirror: ส่ง 2 กลุ่ม → กลุ่ม 1 (primary, 'ไม่มียอดรวม') + กลุ่ม 2 (mirror, 'มียอดรวม')
      กลุ่ม 1 ไม่แจ้งเตือนรายตัว แต่ได้สรุปรายวันแบบไม่มียอดค้างสะสม
    - บัญชีปกติ: ส่งกลุ่มเดียว (ใส่ยอดรวม)"""
    if acct in PAYABLE_MIRROR:
        return [(acct, False), (PAYABLE_MIRROR[acct], True)]
    return [(acct, True)]


# ส่งรูปรวดเดียวหลายใบ = สรุปเด้งหลายใบติดกัน (ยาว เนื้อหาเกือบเหมือนกัน อ่านยาก)
# → รอให้เงียบก่อนกี่วินาทีค่อยส่ง 'ใบเดียว' ที่รวมครบ · ตั้ง 0 = ส่งทันทีแบบเดิม
PAYABLE_SUMMARY_DEBOUNCE = int(os.environ.get("PAYABLE_SUMMARY_DEBOUNCE", "25"))


def _payable_pend_key(acct: str) -> str:
    return f"payablepend:{acct}"


def _payable_flush_pending(acct: str, only_stamp: str = None, min_age: float = 0) -> bool:
    """ส่งสรุปที่ค้างคิวอยู่ของบัญชีนี้ (ถ้ามี) — คืน True ถ้าส่งจริง

    only_stamp = ส่งเฉพาะเมื่อคิวยังเป็นของรอบเรา (มีรูปใหม่มาทีหลัง = ปล่อยให้ตัวหลังส่ง)
    min_age    = ตาข่ายกันคิวค้าง (worker ตายกลางทางระหว่างรอ) ให้ตัวเดินตรวจมาเก็บทีหลัง"""
    key = _payable_pend_key(acct)
    try:
        d = json.loads(_get_meta(key) or "{}")
    except (ValueError, TypeError):
        d = {}
    if not d.get("stamp"):
        return False
    if only_stamp and d.get("stamp") != only_stamp:
        return False
    if min_age and time.time() - float(d.get("ts") or 0) < min_age:
        return False
    _set_meta(key, "")                      # เคลียร์ก่อนส่ง กัน worker อื่นส่งซ้ำ
    _payable_send_summary(d.get("group") or "", acct, d.get("token") or None)
    if d.get("cleanup"):
        _payable_cleanup_paid(acct)         # ลบบรรทัดจ่ายครบ 'หลัง' สรุปออก (ใบนี้ยังโชว์ ✅ จ่ายครบ)
    return True


def _payable_flush_all_pending():
    """ตาข่ายกันสรุปหาย — ตัวเดินตรวจทุก ~5 นาทีมาเก็บคิวที่ค้างนานผิดปกติ"""
    for acct in PAYABLE_GROUPS:
        try:
            _payable_flush_pending(acct, min_age=max(60, PAYABLE_SUMMARY_DEBOUNCE * 2))
        except Exception as e:
            print(f"[payable] เก็บคิวสรุปค้างไม่สำเร็จ acct={acct}: {e}", flush=True)


def _payable_push_summary(event, source_group: str, acct: str, cleanup: bool = False):
    """เข้าคิวส่งสรุป — ส่งรูปติดกันหลายใบจะได้สรุป 'ใบเดียว' ที่รวมครบ

    เคสจริง 22/08/26: ส่งสลิป 2 ใบพร้อมกัน → การ์ดสรุปยาวๆ เด้ง 2 ใบติด เนื้อหาเกือบเหมือนกัน
    (กลุ่มต้นทางเป็น reply ฟรี แต่กลุ่มคู่เป็น push ซึ่ง LINE คิดโควตาเป็น 'จำนวนสมาชิก' ต่อครั้ง)

    ใช้ token ของรูป 'ใบล่าสุด' เพราะสดที่สุด (reply token อายุราว 1 นาที) หมดอายุก็ fallback เป็น push
    คิวเก็บใน meta ไม่ใช่ตัวแปรในหน่วยความจำ — gunicorn หลาย worker รูปคนละใบอาจตกคนละตัว"""
    token = getattr(event, "reply_token", None)
    if PAYABLE_SUMMARY_DEBOUNCE <= 0:
        _payable_send_summary(source_group, acct, token)
        if cleanup:
            _payable_cleanup_paid(acct)
        return
    stamp = f"{time.time():.6f}"
    # cleanup ต้องติดค้างไว้: รอบก่อนขอไว้แล้วรอบนี้ไม่ขอ ก็ยังต้องทำ (จ่ายครบไปแล้วจริง)
    try:
        prev = json.loads(_get_meta(_payable_pend_key(acct)) or "{}")
    except (ValueError, TypeError):
        prev = {}
    _set_meta(_payable_pend_key(acct), json.dumps(
        {"stamp": stamp, "group": source_group, "token": token or "",
         "cleanup": bool(cleanup or prev.get("cleanup")), "ts": time.time()}))

    def _later():
        time.sleep(PAYABLE_SUMMARY_DEBOUNCE)
        try:
            _payable_flush_pending(acct, only_stamp=stamp)
        except Exception as e:
            print(f"[payable] รวบสรุปไม่สำเร็จ acct={acct}: {e}", flush=True)

    threading.Thread(target=_later, daemon=True).start()


def _payable_send_summary(source_group: str, acct: str, reply_token: str = None):
    """ส่ง 'สรุปหนี้รายวัน' จริง (กลุ่ม 1 ไม่มียอดรวม / กลุ่ม 2 มียอดรวม)
    กลุ่มต้นทาง = reply (ฟรี), กลุ่มอื่น = push
    reply พลาด (token หมดอายุเพราะ Gemini อ่านรูปนาน/รอรวบสรุป) → fallback เป็น push ไม่ให้สรุปหาย"""
    replied = False
    for grp, with_total in _payable_report_recipients(acct):
        if _group_left(grp) or grp in IGNORE_GROUPS:
            continue
        text = build_payable_ledger(acct, with_total)
        try:
            if grp == source_group and not replied and reply_token:
                try:
                    line_bot_api.reply_message(reply_token, TextSendMessage(text=text))
                except Exception as e_reply:
                    print(f"[payable] reply หมดอายุ grp={grp} → fallback push: {e_reply}", flush=True)
                    _push(grp, TextSendMessage(text=text))
                replied = True
            else:
                _push(grp, TextSendMessage(text=text))
        except Exception as e:
            print(f"[payable] ส่งสรุปไม่สำเร็จ grp={grp}: {e}", flush=True)


def _payable_cleanup_paid(acct: str):
    """ลบบรรทัดบิล/ค้างที่ 'จ่ายครบแล้ว' (amount−paid ≤ 0) — เรียกหลังเด้งสรุป → รอบถัดไปบรรทัดนั้นหาย
    ปลอดภัยต่อยอดรวม: บรรทัดที่จ่ายครบมี (amount−paid)=0 อยู่แล้ว ลบทิ้งยอดค้างไม่เปลี่ยน"""
    with _db() as conn:
        conn.execute(
            "DELETE FROM payable_bills WHERE group_id=? AND COALESCE(paid,0)>0.01 AND (amount - COALESCE(paid,0))<=0.01",
            (acct,))
        conn.commit()


def _payable_reconcile(acct: str):
    """จัดยอดใหม่: จับคู่ 'จ่าย'↔'บิล' ใหม่ (แก้ตัดผิดใบ) โดย 'คงยอดค้างสะสมเดิมเป๊ะ'

    สูตรยอดค้าง = opening + Σ(บิล.amount − บิล.paid) − Σ(จ่าย.amount − จ่าย.allocated)
                = opening + Σบิล − Σจ่าย + orphan   [orphan = Σจ่าย.allocated − Σบิล.paid]

    บั๊กเดิม (เคสจริง 128,206 → −194,437): บิลที่ 'จ่ายครบ' ถูก cleanup ลบทิ้ง แต่ 'จ่าย'
    ที่เคยตัดบิลนั้นยังมี allocated>0 (นี่แหละ orphan). ของเดิม reset allocated=0 ทั้งหมด →
    orphan หาย → จ่ายก้อนนั้นลอย ไม่มีบิลรองรับ → ยอดค้างถูกหักซ้ำจนติดลบ.

    วิธีแก้ (atomic + self-verify — 'ยอมยกเลิก ดีกว่าทำเพี้ยน'):
      1) โหลดข้อมูล + คำนวณ FIFO ใหม่ 'ในหน่วยความจำ' ทั้งหมดก่อน (ยังไม่แตะ DB)
      2) 'ฉีด orphan กลับ' เข้า allocated (ส่วนที่จ่ายบิลเก่าที่ถูกลบไปแล้ว) เพื่อคงยอด
      3) ตรวจ total_before == total_after; ไม่ตรง/ผิดปกติ → raise (ไม่เขียน DB เลย)
      4) ผ่านแล้วค่อยเขียนกลับใน transaction เดียว
    คืน (total_before, total_after)"""
    def _short(d):
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m")
        except (ValueError, TypeError):
            return d or "-"

    with _db() as conn:
        bills = [dict(r) for r in conn.execute(
            "SELECT id, doc_date, amount, COALESCE(paid,0) paid, note FROM payable_bills "
            "WHERE group_id=? ORDER BY doc_date, id", (acct,)).fetchall()]
        pays = [dict(r) for r in conn.execute(
            "SELECT id, doc_date, amount, COALESCE(allocated,0) allocated FROM payable_payments "
            "WHERE group_id=? ORDER BY doc_date, id", (acct,)).fetchall()]
    opening = _payable_opening(acct)

    sum_bill  = sum(float(b["amount"] or 0) for b in bills)
    sum_pay   = sum(float(p["amount"] or 0) for p in pays)
    sum_paid  = sum(float(b["paid"] or 0) for b in bills)
    sum_alloc = sum(float(p["allocated"] or 0) for p in pays)
    orphan    = sum_alloc - sum_paid   # จ่ายที่เคยตัดบิลที่ถูกลบไปแล้ว — ต้องคงไว้ ห้ามทิ้ง
    total_before = opening + sum_bill - sum_pay + orphan
    if orphan < -0.01:
        raise ValueError(f"orphan ผิดปกติ ({orphan:,.2f}) — ข้อมูลไม่สอดคล้อง")

    # (1) จับคู่ใหม่ในหน่วยความจำ — 'มิเรอร์ _payable_settle' ลำดับเดียวกันเป๊ะ (เจ้าของตกลง 2026-08-13):
    #     (1) ยอดค้างตรงเป๊ะ 'วันเดียวกับจ่าย'  (2) ยอดค้างตรงเป๊ะ 'ทั้งบัญชี' ค้างยกมาก่อน แล้วเก่าสุด
    #     (2b) จ่ายก้อนก่อนหน้าที่ยังไม่ผูก + ก้อนนี้ = บิลใบเดียวพอดี → ผูกทั้งชุด · ตรงได้หลายแบบ = ปล่อยลอย
    #     (3) ไม่มีใบยอดตรง → FIFO บิลวันเดียวกับจ่าย (ตัดบางส่วนได้) · ลงใบไหนก็ได้ (ด่านกำกวม) = ปล่อยลอย
    #     ถ้ากติกาต่างจาก settle สั่ง 'จัดยอดใหม่' จะย้ายการตัดที่ settle ทำถูกไว้ กลับไปผิดใบ (ยอดรวมไม่เพี้ยน แต่ผิดใบ)
    def _left(b):
        return float(b["amount"] or 0) - b["new_paid"]

    def _exact(pool, amt):
        """ใบที่ยอดค้างตรงเป๊ะใบแรก — ค้างยกมาก่อน แล้วเก่าสุด (เทียบ ORDER BY ใน _payable_settle)"""
        hit = [b for b in pool if _left(b) > 0.01 and abs(_left(b) - amt) < 0.01]
        hit.sort(key=lambda b: (0 if b["note"] == _PAYABLE_CARRY_NOTE else 1, b["doc_date"], b["id"]))
        return hit[:1]

    for b in bills:
        b["new_paid"] = 0.0
    for p in pays:
        p["new_alloc"] = 0.0
        p["dates"] = []

    # (1.1) 'จองโควตา' orphan ไว้ก่อนจับคู่ — orphan = จ่ายที่ตัดบิลซึ่งถูก cleanup ลบไปแล้ว (ไม่มีบิลรองรับ)
    # ต้องกันไว้ก่อน ไม่งั้นจ่ายก้อนนั้นจะถูกจับคู่บิลใหม่จนเต็ม แล้วไม่มีที่ให้ฉีด orphan กลับ → ทั้งรอบพัง
    # (เดิมฉีดทีหลัง: สั่ง 'จัดยอดใหม่' 2 ครั้งซ้อนหลังมีบิลจ่ายครบ = ValueError ฉีดกลับไม่ครบ ใช้คำสั่งไม่ได้เลย)
    if orphan > 0.01:
        remaining = orphan
        for p in pays:
            if remaining <= 0.01:
                break
            add = min(float(p["amount"] or 0), remaining)
            if add <= 0.01:
                continue
            p["new_alloc"] += add
            remaining      -= add
            p["dates"].append("บิลเก่า")
        if remaining > 0.01:
            raise ValueError(f"ฉีดยอดจ่ายบิลเก่ากลับไม่ครบ (เหลือ {remaining:,.2f})")

    # (1.2) จับคู่ใหม่ด้วยโควตาที่เหลือของแต่ละจ่าย (amount − ที่จองให้ orphan)
    for i, p in enumerate(pays):
        remaining = float(p["amount"] or 0) - p["new_alloc"]
        if remaining <= 0.01:
            continue
        same_day = [b for b in bills if b["doc_date"] == p["doc_date"]]
        cands = _exact(same_day, remaining) or _exact(bills, remaining)
        if not cands:
            match, opts = _float_combos(
                [{"id": b["id"], "doc_date": b["doc_date"], "left": _left(b), "row": b}
                 for b in bills if _left(b) > 0.01],
                [{"id": q["id"], "doc_date": q["doc_date"], "left": float(q["amount"] or 0) - q["new_alloc"], "row": q}
                 for q in pays[:i] if float(q["amount"] or 0) - q["new_alloc"] > 0.01],
                remaining, p["doc_date"])
            if match:
                b = match["bill"]["row"]
                for f in match["floats"]:
                    b["new_paid"]         += f["left"]
                    f["row"]["new_alloc"] += f["left"]
                    f["row"]["dates"].append(_short(b["doc_date"]))
                cands = [b]
            elif not opts:
                cands = [b for b in same_day if _left(b) > 0.01]
                cands.sort(key=lambda b: (0 if b["note"] == _PAYABLE_CARRY_NOTE else 1, b["id"]))
                if len(cands) > 1 and sum(1 for b in cands if _left(b) > remaining + 0.01) > 1:
                    cands = []
        for b in cands:
            if remaining <= 0.01:
                break
            take = min(remaining, float(b["amount"] or 0) - b["new_paid"])
            b["new_paid"]  += take
            p["new_alloc"] += take
            remaining      -= take
            p["dates"].append(_short(b["doc_date"]))

    # (2) ตรวจยอดคงเดิมก่อนแตะ DB
    total_after = (opening
                   + sum(float(b["amount"] or 0) - b["new_paid"] for b in bills)
                   - sum(float(p["amount"] or 0) - p["new_alloc"] for p in pays))
    if abs(total_after - total_before) > 0.01:
        raise ValueError(f"ยอดจะเพี้ยน {total_before:,.2f} → {total_after:,.2f}")

    # (3) ผ่านการตรวจ → เขียนกลับใน transaction เดียว (พลาดกลางคัน = rollback อัตโนมัติ)
    with _db() as conn:
        for b in bills:
            conn.execute("UPDATE payable_bills SET paid=? WHERE id=?", (b["new_paid"], b["id"]))
        for p in pays:
            conn.execute("UPDATE payable_payments SET allocated=?, settle_note=? WHERE id=?",
                         (p["new_alloc"], (",".join(p["dates"]) or None), p["id"]))
        conn.commit()
    _payable_cleanup_paid(acct)
    return total_before, total_after


# '22,23/8' · '22 และ 23/8' · '22-23/8' → วันหลายวันที่ใช้เดือนเดียวกัน
# จำกัดวันละ 1-2 หลัก จึงไม่ไปจับเลขเงินอย่าง '1,200/8'
#
# 🪤 เคสจริง 5 ต.ค. 69 (เทสต์ที่ใช้วันที่สัมพัทธ์จับได้เอง): โน้ต 'จ่าย (2/10 และ 4/10) 2 บิล'
#   ตัวขยายไปเริ่มจับที่ **เลขเดือนของวันแรก** → เห็น '10 และ 4' เป็นรายการวัน แล้ว '/10' เป็นเดือน
#   → ขยายเป็น '10/10,4/10' ทำให้โน้ตกลายเป็น 'จ่าย (2/10/10,4/10)'
#   → '2/10/10' อ่านเป็น 2 ต.ค. **2010** → ตกด่าน _sane_doc_date → **วันแรกหายไปเงียบๆ**
#   = จ่ายทีเดียว 2 บิล แต่บอทเห็นบิลเดียว → ตัดเงินผิดใบ (บั๊กเดียวกับที่ §3.x ตั้งใจแก้พอดี)
# ⚖️ เงื่อนไขที่ทำให้ระเบิด: **ไม่เขียนปี + เดือนเป็นเลข 2 หลัก (10/11/12)**
#   เดือนหลักเดียวรอดมาได้เพราะ '/9' ไม่เข้าเงื่อนไขปี 2-4 หลัก → บังเอิญไม่พัง
#   แปลว่า **บั๊กนี้มีผลจริงเฉพาะ ต.ค.–ธ.ค.** และเงียบสนิทตลอด 9 เดือนแรกของปี
# 📌 กัน: รายการวันต้องไม่เริ่มต้นทันทีหลังตัวเลขหรือ '/' (= ไม่ไปกินเลขเดือนของวันก่อนหน้า)
_MEMO_DAYLIST = re.compile(
    r"(?<![\d/])(\d{1,2}(?:\s*(?:,|และ|กับ|-|–)\s*\d{1,2})+)\s*/\s*(\d{1,2})((?:/\d{2,4})?)")


def _expand_daylist(m) -> str:
    days = re.findall(r"\d{1,2}", m.group(1))
    mon, yr = m.group(2), m.group(3) or ""
    return ",".join(f"{d}/{mon}{yr}" for d in days)


def _dates_from_memo(memo) -> list:
    """แกะ 'วัน/เดือน' **ทุกตัว** จากบันทึกช่วยจำบนสลิป — จ่ายทีเดียวหลายบิลได้

    เคสจริง 22/08/26: โอน 9,027 โน้ตว่า '(19/8 และ 21/8) 2 บิล'
      = บิล 19/8 ยอด 5,939 + บิล 21/8 ยอด 3,088 พอดีเป๊ะ
      แต่ของเดิมใช้ re.search เอา 'วันแรกวันเดียว' → เห็นแค่ 19/8
      หายอดตรงในวันนั้นไม่เจอ เลยตัด FIFO บิลแรกของ 19/8 (21,408) ผิดใบทั้งก้อน
    รับ D/M หรือ D/M/Y (จะในวงเล็บหรือไม่ก็ได้) · คืนลิสต์ YYYY-MM-DD เรียงตามที่เจอ ไม่ซ้ำ"""
    if not memo or not isinstance(memo, str):
        return []
    # กางรายการวันที่ที่ 'ใช้เดือนร่วมกัน' ก่อน: '22,23/8' → '22/8,23/8'
    # เคสจริง 23/08/26: โอน 20,297 โน้ต 'ไส้ (12/8 จ่ายที่ค้าง(22,23/8) รวม 3 บิล'
    #   เลข 22 ไม่มี '/เดือน' ของตัวเอง → ตัวอ่านมองไม่เห็น เหลือแค่ 12/8 กับ 23/8
    #   → ไปตัดบิล 23/8 หมดทั้งใบแทนที่จะกระจายตามที่โน้ตสั่ง
    memo = _MEMO_DAYLIST.sub(_expand_daylist, memo)
    out = []
    for raw in re.findall(r"(\d{1,2}/\d{1,2}(?:/\d{2,4})?)", memo):
        d = _sane_doc_date(_parse_thai_date(raw))
        if d and d not in out:
            out.append(d)
    return out


def _left_from_memo(memo):
    """แกะ 'ค้าง N' จากบันทึกช่วยจำ = ยอดที่ **เหลือค้างหลังจ่ายใบนี้แล้ว** → คืน float หรือ None

    เคสจริง 08/11/26: โอน 1,464 โน้ต 'ไส้ (8/11) ค้าง 10,000'
      วันนั้นมี 2 บิล (15,705 · 11,464) ไม่มีใบไหนยอดตรง 1,464 → ของเดิมปล่อยลอย ไม่ตัดใบไหนเลย
      ทั้งที่โน้ตบอกคำตอบอยู่แล้ว: 11,464 − 1,464 = 10,000 พอดี (15,705 − 1,464 = 14,241 ไม่ใช่)
    เคสจริง 01/11/26: โอน 3,102 ของบิล 13,102 (เหลือ 10,000) แต่บอทไป FIFO ตัดบิล 16,320 ผิดใบ

    ⚠️ 'ค้าง 0' ถือว่าไม่มีข้อมูล (คืน None) — จ่ายครบมีทางอื่นจับอยู่แล้ว (ยอดตรงเป๊ะ)
       และเลข 0 ในโน้ตมักเป็นคำพูดลอยๆ มากกว่ายอดจริง"""
    if not memo or not isinstance(memo, str):
        return None
    m = re.search(r"ค้าง\s*([\d,]+(?:\.\d+)?)", memo)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return val if val > 0.01 else None


def _date_from_memo(memo) -> str:
    """วันแรกที่เจอในโน้ต (คงไว้ให้ที่เดิมเรียกได้) — คืน YYYY-MM-DD หรือ None"""
    ds = _dates_from_memo(memo)
    return ds[0] if ds else None


_PAYABLE_SRC = {"block": "บล็อกค้าง", "พิมพ์": "พิมพ์เอง", "รูป": "รูปบิล"}

def build_payable_bill_list(acct: str, limit: int = 40) -> str:
    """รายการบิลซื้อ — โชว์ #id | วันที่ | ยอด | มาจากไหน | เวลาที่ลง (ไว้เช็กที่มาของแต่ละบิล)"""
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, doc_date, amount, note, recorded_at FROM payable_bills "
            "WHERE group_id=? ORDER BY doc_date, id LIMIT ?", (acct, limit)).fetchall()
    if not rows:
        return "📋 ยังไม่มีบิลซื้อในบัญชีนี้"
    lines = [f"📋 รายการบิลซื้อ ({len(rows)} ใบ)", "━━━━━━━━━━━━━"]
    for r in rows:
        try:
            d = datetime.strptime(r["doc_date"], "%Y-%m-%d").strftime("%d/%m/%y")
        except (ValueError, TypeError):
            d = r["doc_date"] or "-"
        src = _PAYABLE_SRC.get(r["note"], r["note"] or "ไม่ระบุ")
        lines.append(f"#{r['id']}  {d}  {float(r['amount'] or 0):,.2f}  [{src}]  ลง {r['recorded_at'] or '-'}")
    return "\n".join(lines)


def _payable_kw_hit(text: str) -> bool:
    """ข้อความนี้มีคำ/เลขบัญชีของเจ้าหนี้อยู่ไหม (normalize กัน OCR เพี้ยนก่อนเทียบ)"""
    hay = _norm_match_text((text or "").strip())
    return bool(hay) and any(_norm_match_text(k) in hay for k in PAYABLE_PAYEE_KEYWORDS)


def _payable_payee_on_sender(info: dict) -> bool:
    """เจอบัญชีเจ้าหนี้อยู่ 'ฝั่งผู้โอน' แทนที่จะเป็นฝั่งผู้รับ — สัญญาณว่าอาจอ่านสลับด้าน

    เคสจริง 9 ก.ย. 26: โอน 10,000 เข้าดวงใจ (x5342) แต่ AI คืน receiver เป็นฝั่งผู้โอน (x4612)
    → ด่านปลายทางปฏิเสธด้วยเหตุผลที่ผิด เจ้าของต้องมาพิมพ์ 'จ่าย' เองทุกครั้ง

    ⚠️ ตั้งใจไม่กลับข้างให้เอง — สลิป 'ดวงใจโอนเงินคืนร้าน' หน้าตาแบบนี้เป๊ะเหมือนกัน
    (sender=ดวงใจ จริงๆ) แยกจากกันไม่ได้ด้วยข้อมูลที่มี · เรื่องเงินมีมากกว่าหนึ่งความเป็นไปได้
    = ให้คนตัดสิน (ยึดแนวเดียวกับด่านสลิปรายรับที่ทำไว้ตั้งแต่เคส 19/08/26)"""
    if not PAYABLE_PAYEE_KEYWORDS:
        return False
    return _payable_kw_hit(info.get("sender") or "")


def _payable_payee_ok(info: dict) -> bool:
    """สลิปจ่ายนี้ 'โอนเข้าบัญชีเจ้าหนี้ (ดวงใจ)' จริงไหม — เทียบ receiver บนสลิปกับ PAYABLE_PAYEE_KEYWORDS
    - ไม่ตั้ง keyword = ไม่เช็ค (คืน True เหมือนเดิม)
    - อ่าน receiver ไม่ได้ (ว่าง) = ปล่อยผ่าน (True) กันบล็อกสลิปจริงที่ OCR อ่านปลายทางไม่ออก
    - อ่าน receiver ได้ แต่ไม่ตรง keyword เลย = False (จ่ายเจ้าอื่น ไม่นับลดหนี้ดวงใจ)"""
    if not PAYABLE_PAYEE_KEYWORDS:
        return True
    if not (info.get("receiver") or "").strip():
        return True
    return _payable_kw_hit(info.get("receiver"))


def _ddmmyy(d) -> str:
    """YYYY-MM-DD → 'DD/MM/YY' สำหรับข้อความถึงคน (อ่านไม่ได้ = คืนค่าเดิม ไม่พัง)"""
    try:
        return datetime.strptime(str(d), "%Y-%m-%d").strftime("%d/%m/%y")
    except (ValueError, TypeError):
        return str(d or "-")


def _payment_date_contradicts(doc_date, memo_dates) -> bool:
    """วันโอนบนสลิป 'ย้อนไปก่อนบิลที่มันจ่าย' — เป็นไปไม่ได้ = AI อ่านวันบนสลิปเพี้ยน

    เคสจริง 13 ก.ย. 26: สลิป '13 ก.ย. 69' ถูกอ่านเป็น 2026-07-13 (ก.ย. กับ ก.ค. ต่างกันตัวเดียว)
      โน้ตบนสลิปเขียน 'ไส้ (5/9) ค้าง 12,667' → เงินจ่าย 10,000 ไปโผล่ในบัญชีวันที่ 13/07/26
      ก่อนบิล 05/09 ที่มันจ่ายเกือบ 2 เดือน · ด่าน _sane_doc_date ปล่อยผ่านเพราะยังไม่เกิน 90 วัน

    ⚠️ ตั้งใจไม่เดาว่า 'เดือนที่ถูกคืออะไร' — แค่ตอบว่าค่านี้ขัดแย้งในตัวเอง ใช้ไม่ได้
    ปลายทางจะทิ้งแล้วใช้ 'วันที่ส่ง' (วันนี้) ตามกติกาเดิมของ _sane_doc_date"""
    if not doc_date or not memo_dates:
        return False
    return doc_date < min(memo_dates)


def _payable_recheck_payee(info: dict, image_bytes: bytes, group_id: str) -> dict:
    """ปลายทางไม่ตรงเจ้าหนี้ = จุดที่พลาดแล้ว 'เสียเงินจริง' → อ่านซ้ำด้วยโมเดลเก่งก่อนปฏิเสธ

    ของเดิม pro-retry ยิงเฉพาะตอน 'อ่านไม่ออก/ยอด<=0' — ไม่เคยยิงตอนอ่านปลายทางเพี้ยน
    ทั้งที่อย่างหลังแพงกว่า (สลิปจ่ายจริงถูกปฏิเสธ เจ้าของต้องมาพิมพ์ 'จ่าย' เองทุกใบ)
    รับผลรอบสองเฉพาะเมื่อ 'เป็นสลิป + ยอด>0 + ปลายทางตรงเจ้าหนี้' เท่านั้น ไม่งั้นคืนของเดิม"""
    try:
        info2 = extract_payable_doc(image_bytes, retry=True)
    except Exception as e:
        print(f"[payable] อ่านปลายทางซ้ำไม่สำเร็จ group={group_id}: {e}", flush=True)
        return info
    if ((info2.get("doc_type") or "").lower() == "payment"
            and float(info2.get("amount") or 0) > 0 and _payable_payee_ok(info2)):
        print(f"[payable] อ่านซ้ำด้วย pro แล้วปลายทางตรงเจ้าหนี้ group={group_id}", flush=True)
        return info2
    return info


def _payable_unreadable_msg(reason: str) -> str:
    """ข้อความตอบเมื่ออ่านรูปเอกสารเจ้าหนี้ไม่สำเร็จ

    🪤 เคสจริง 24/10/69: เดิมเขียนว่า "หรือพิมพ์ 'จ่าย <ยอด>' แทน" เฉยๆ
      แต่เส้นทางนี้รับ **ทั้งบิลซื้อและสลิปจ่าย** และตอนอ่านไม่สำเร็จเรา *ไม่รู้* ว่าเป็นอันไหน
      เจ้าของส่งบิลซื้อดวงใจ 13,370 มาแล้วบอทแนะนำ 'จ่าย' → ถ้าทำตาม ยอดค้างจะ **ลด** แทนที่จะ **เพิ่ม**
      = เพี้ยนสองเท่าของยอดบิล (ควร +13,370 กลับได้ −13,370 → ต่าง 26,740) และดูเหมือนบันทึกสำเร็จ
    📌 กติกา: ตอนไม่รู้ ห้ามเดาแทนคน — ยื่นทั้งสองทางพร้อม **บอกผลของแต่ละทาง** ให้เลือกผิดแล้วเห็นเอง"""
    return ("⚠️ อ่านรูปไม่สำเร็จ — ถ่ายใหม่ให้ชัดแล้วส่งอีกครั้ง หรือพิมพ์เองตามชนิดเอกสาร:\n"
            "📥 บิลซื้อ (ของเข้า → เพิ่มยอดค้าง)  พิมพ์  'บิล <ยอด>'\n"
            "💸 สลิปโอนจ่าย (→ ลดยอดค้าง)        พิมพ์  'จ่าย <ยอด>'\n"
            "📅 ลงย้อนวันได้ เช่น  บิล 24/10 13370\n"
            f"🐞 {reason}")


def _process_payable_image(event, group_id: str):
    """รูปในกลุ่มเจ้าหนี้ → AI แยกบิล(เพิ่มหนี้)/สลิปจ่าย(ลดหนี้) แล้วบันทึก + ตอบยอดค้างสะสม
    บัญชีเดียว 2 กลุ่ม (mirror): เก็บข้อมูลที่ acct (primary), เด้งผลที่ out (mirror) — กลุ่ม primary เงียบ"""
    # กลุ่ม mirror = 'ดูสรุปอย่างเดียว' ไม่บันทึกรูปเป็นบิล/หนี้ (คนในกลุ่มส่งสลิปเจ้าอื่น เช่น Shopee/ค่าเช่า → ไม่นับ)
    if group_id in _PAYABLE_PRIMARY_OF:
        print(f"[payable] กลุ่ม mirror (ดูสรุป) ข้ามการบันทึกรูป group={group_id}", flush=True)
        return
    # กัน LINE ยิงรูปเดิมซ้ำ (webhook redelivery — มักเกิดตอน OOM restart) → บันทึก/ปฏิเสธ/พูดครั้งเดียวพอ
    # ไม่งั้นสลิปที่อ่านไม่ผ่าน/ซ้ำ จะเด้ง error ทุกรอบ = สแปม (payable ไม่มี dedup ในตัวเหมือนสลิปรายได้)
    _pay_mid = getattr(event.message, "id", None)
    if not _msg_once(_pay_mid, "payimg"):
        print(f"[payable] รูปนี้ประมวลผลแล้ว (message_id ซ้ำ) group={group_id} msg={_pay_mid}", flush=True)
        return
    acct = _payable_account_key(group_id)   # ที่เก็บข้อมูลจริง (บัญชีเดียวกันสำหรับ primary/mirror)
    out  = _payable_output_group(group_id)  # ที่เด้งผล (primary→mirror, ไม่งั้นกลุ่มเดิม)
    silent = group_id in PAYABLE_MIRROR     # กลุ่ม 1 (mirror primary): ไม่แจ้งเตือนรายตัว — เห็นผลที่ 'สรุปรายวัน' พอ

    def notify(text, force=False):
        """แจ้งผลบิล/สลิป — กลุ่ม mirror primary (กลุ่ม 1) เงียบเฉพาะ 'สำเร็จ' (ดูสรุปรายวันแทน)
        force=True → พูดเสมอ (error/ปฏิเสธ/ซ้ำ) แม้กลุ่มเงียบ ไม่งั้นผู้ใช้ไม่รู้ว่าทำไมสลิปไม่เข้า"""
        if force or not silent:
            _payable_send(event, group_id, out, text)

    try:
        content     = line_bot_api.get_message_content(event.message.id)
        image_bytes = b"".join(chunk for chunk in content.iter_content())
        info        = extract_payable_doc(image_bytes)
        # อ่านไม่ออก (other) หรืออ่านยอดไม่ได้ → ลองซ้ำด้วย pro (กู้ใบยาก/รูปมืด)
        if (info.get("doc_type") or "other").lower() == "other" or float(info.get("amount") or 0) <= 0:
            try:
                info2 = extract_payable_doc(image_bytes, retry=True)
                if (info2.get("doc_type") or "other").lower() in ("bill", "payment") and float(info2.get("amount") or 0) > 0:
                    info = info2
                    print(f"[payable] pro-retry กู้ได้ group={group_id}", flush=True)
            except Exception as e:
                print(f"[payable] pro-retry พลาด group={group_id}: {e}", flush=True)
    except Exception as e:
        print(f"[payable] อ่านรูปไม่สำเร็จ group={group_id}: {e}", flush=True)
        # แนบเหตุผลสั้นๆ ให้เห็นในแชท (ช่วยแยก 'โหลดรูปพลาด/410' vs 'Gemini พัง/quota' โดยไม่ต้องขุด log)
        reason = f"{type(e).__name__}: {str(e)[:90]}"
        notify(_payable_unreadable_msg(reason), force=True)
        return

    doc_type = (info.get("doc_type") or "other").lower()
    amount   = float(info.get("amount") or 0)
    # ใช้วันที่บนเอกสารเฉพาะที่สมเหตุผล (กัน AI อ่านเพี้ยน) ไม่งั้น = วันนี้
    # + ถ้าห่างจากวันนี้ผิดปกติ ให้ตัวเก่งอ่านซ้ำ แล้วเตือนถ้ายังห่างอยู่ (เคสจริง 14/11/2569)
    doc_date, _date_far = resolve_bill_doc_date(info, image_bytes)
    # ⚠️ บรรทัดนี้คือของที่ 'ขาด' ตอนไล่เคส 9 ก.ย. 26 — ค้นคำว่า payable ใน log แล้วไม่เจออะไรเลย
    # เส้นทางรูปเจ้าหนี้เคย log เฉพาะตอน 'พัง' (อ่านรูปไม่สำเร็จ/ไม่ใช่บิลสลิป/retry) ส่วนขาที่
    # 'ทำงานได้' — บันทึกสำเร็จ และโดยเฉพาะ 'ปฏิเสธเพราะปลายทางไม่ตรง' — เงียบสนิททั้งคู่
    # ทั้งที่ขาปฏิเสธคือขาที่ทำให้เงินหายจากบัญชีหนี้ (กติกาโปรเจกต์: เงียบอันตรายกว่า error)
    print(f"[payable] อ่านได้: type={doc_type} amt={amount:,.2f} date={doc_date or '-'} "
          f"receiver={(info.get('receiver') or '-')!r} sender={(info.get('sender') or '-')!r} "
          f"ref={info.get('ref_number') or '-'} group={group_id}", flush=True)

    if doc_type == "bill":
        if amount <= 0:
            record_image_miss(acct, "payable_unread")
            notify("🟡 อ่านยอดเงินบนบิลไม่ได้ — โปรดถ่ายให้ชัดแล้วส่งใหม่ หรือพิมพ์ 'บิล <ยอด>' เอง", force=True)
            return
        eff_date = doc_date or datetime.now(TZ).date().isoformat()
        # 🔴 บิลของร้านอื่นหลุดเข้าบัญชีหนี้ — เคสจริง 27/11/2569: บิลเบียร์ของ 'ย.ยอดเยี่ยม จำกัด'
        #    ถูกบันทึกเป็นหนี้ดวงใจ 2,752 · ฝั่งสลิปเช็กปลายทางมาตั้งแต่เคส 9 ก.ย. แล้ว
        #    แต่ฝั่งบิลไม่เคยเช็กชื่อร้านเลย — ส่งรูปบิลอะไรเข้ามาก็ขึ้นหนี้ดวงใจหมด
        # ⚖️ ไม่บันทึกแล้วบอกคำสั่งที่พิมพ์ตามได้ ดีกว่าบันทึกผิดแล้วไปโผล่ในยอดค้าง
        #    (เดาผิดเรื่องเงินแพงกว่าถามหนึ่งครั้ง — กติกาเดียวกับ §3.58)
        _other = _vendor_mismatch(info.get("vendor"))
        if _other:
            print(f"[payable] ⛔ ไม่บันทึก: บิลของ {_other!r} ไม่ใช่ {PAYABLE_VENDOR} "
                  f"amt={amount:,.2f} group={group_id}", flush=True)
            notify(f"⛔ บิลนี้เป็นของ '{_other}' ไม่ใช่{PAYABLE_VENDOR} → ไม่บันทึกเข้าบัญชีหนี้\n"
                   f"   ยอด {amount:,.2f} บาท · วันที่ {_ddmmyy(eff_date)}\n\n"
                   f"ถ้าเป็นบิลของ{PAYABLE_VENDOR}จริง (บอทอ่านชื่อร้านเพี้ยน) พิมพ์:\n"
                   f"   บิล {_ddmmyy(eff_date)[:5]} {amount:,.0f}", force=True)
            return
        if _payable_bill_exists(acct, eff_date, amount):   # กันส่งบิลซ้ำ (วันที่+ยอดเดียวกันมีแล้ว)
            notify(f"🔁 บิลนี้ (วันที่ {eff_date} ยอด {amount:,.2f}) เคยบันทึกแล้ว — ไม่นับซ้ำ", force=True)
            return
        # บิลซื้อ: บันทึก แล้วเด้ง 'สรุปหนี้' ทุกกลุ่ม (primary=reply ฟรี, mirror=push)
        print(f"[payable] ✅ บันทึกบิล {amount:,.2f} วันที่ {eff_date} group={group_id}", flush=True)
        save_payable_bill(acct, amount, note="รูป", doc_date=doc_date)
        # 🔴 ห้ามเงียบ — ลงไปแล้วแต่วันที่น่าสงสัย ต้องบอกพร้อมวิธีแก้ที่พิมพ์ตามได้เลย
        if _date_far:
            notify(f"📅 บิลนี้ลงวันที่ {_ddmmyy(eff_date)} ซึ่งห่างจากวันนี้ {_date_far} วัน — ผิดปกติสำหรับบิลรายวัน\n"
                   f"   (ให้โมเดลตัวเก่งอ่านซ้ำแล้วยังได้วันเดิม)\n"
                   f"✅ ยอด {amount:,.2f} บันทึกแล้ว ยอดค้างรวมถูกต้อง — ที่อาจผิดคือ 'วันที่' อย่างเดียว\n"
                   f"ถ้าวันบนบิลไม่ใช่ {_ddmmyy(eff_date)} พิมพ์:\n"
                   f"   ลบบิล {_ddmmyy(eff_date)[:5]} {amount:,.0f}\n"
                   f"   บิล <วัน/เดือนที่ถูก> {amount:,.0f}", force=True)
        _payable_push_summary(event, group_id, acct)
        return

    if doc_type == "payment":
        if amount <= 0:
            record_image_miss(acct, "payable_unread")
            notify("🟡 อ่านยอดเงินบนสลิปไม่ได้ — โปรดถ่ายให้ชัดแล้วส่งใหม่", force=True)
            return
        # เช็คปลายทาง: ต้องโอนเข้าบัญชีดวงใจจริงถึงจะนับลดหนี้ (กันสลิปจ่ายเจ้าอื่นหลุดนับผิด)
        if not _payable_payee_ok(info):
            info = _payable_recheck_payee(info, image_bytes, group_id)   # อ่านซ้ำด้วยตัวเก่งก่อนปฏิเสธ
            amount   = float(info.get("amount") or 0) or amount
            doc_date = _doc_date_of(info) or doc_date
        if not _payable_payee_ok(info):
            record_image_miss(acct, "payable_other_payee")
            _amt_txt = f"{amount:,.2f}"
            if _payable_payee_on_sender(info):
                # เจอบัญชีเจ้าหนี้อยู่ 'ฝั่งผู้โอน' — เป็นได้ 2 อย่าง แยกเองไม่ได้ ห้ามเดาเรื่องเงิน
                print(f"[payable] ⚠️ อาจอ่านสลับด้าน group={group_id} amt={_amt_txt}", flush=True)
                notify(f"⚠️ สลิปนี้ยังไม่นับลดหนี้ — บอทอ่านว่าปลายทางคือ '{info.get('receiver') or '?'}' "
                       f"แต่เห็นบัญชี {PAYABLE_VENDOR} อยู่ 'ฝั่งผู้โอน'\n"
                       "เป็นได้ 2 อย่าง บอทแยกเองไม่ได้:\n"
                       f"  1) บอทอ่านสลับด้าน (จ่าย{PAYABLE_VENDOR}จริง) → พิมพ์ 'จ่าย {_amt_txt}' เพื่อบันทึก\n"
                       f"  2) {PAYABLE_VENDOR} โอนคืนร้าน → ไม่ต้องทำอะไร", force=True)
            else:
                print(f"[payable] ⛔ ปฏิเสธ: ปลายทางไม่ตรงเจ้าหนี้ group={group_id} amt={_amt_txt} "
                      f"receiver={(info.get('receiver') or '-')!r}", flush=True)
                notify(f"⛔ สลิปนี้จ่ายเข้า '{info.get('receiver') or '?'}' ไม่ใช่ {PAYABLE_VENDOR} → ไม่นับลดหนี้\n"
                       f"(ถ้าจ่าย{PAYABLE_VENDOR}จริงแต่บอทอ่านปลายทางเพี้ยน พิมพ์ 'จ่าย {_amt_txt}' เอง/แจ้งแอดมินได้)",
                       force=True)
            return
        ref = info.get("ref_number")
        if _payment_ref_exists(acct, ref):
            notify(f"🔁 สลิปนี้ (อ้างอิง {ref}) เคยบันทึกแล้ว — ไม่นับซ้ำ", force=True)
            return
        # ตัดยอดเข้ากับบรรทัดค้าง: ดูวันที่ที่โน้ตบนสลิป → ถ้าไม่มี ลองจับยอดที่ตรงกับบรรทัดเดียว
        # โน้ตที่คนเขียนเองชัวร์กว่า AI เดา — ถ้าโน้ตระบุหลายบิล ใช้ทั้งชุด
        _memo_dates = _dates_from_memo(info.get("memo"))
        _ai_date = _sane_doc_date(info.get("pay_for_date"))
        # 🪤 เคสจริง 9 ธ.ค. 69 23:14: โน้ต '9/12' (= 9 ธ.ค.) · AI ให้ pay_for_date = 2026-09-12 (สลับวัน/เดือนแบบฝรั่ง)
        #   ของเดิมให้ค่าของ AI ชนะโน้ตเมื่อโน้ตมีวันเดียว → ไปหาบิล 12 ก.ย. ไม่เจอ (และข้อ 2 ยอดตรงทั้งบัญชี
        #   ถูกข้ามเพราะ from_memo) → จ่าย 1,258 ลอย ไม่เกาะบิล 09/12 ที่ยอดตรงเป๊ะ
        #   โน้ตแกะด้วยโค้ดแบบ วัน/เดือน (ไทย) เสมอ → ชัวร์กว่าการแปลงของ AI · มีโน้ต = ใช้โน้ต
        pay_for = _memo_dates if len(_memo_dates) >= 2 else (_memo_dates[0] if _memo_dates else _ai_date)
        if _memo_dates and _ai_date and _ai_date not in _memo_dates:
            print(f"[payable] วันที่: AI ให้ {_ai_date} แต่โน้ตเขียน {_memo_dates} → ใช้โน้ต group={group_id}", flush=True)
        # วันโอนย้อนก่อนบิลที่มันจ่าย = ขัดแย้งในตัวเอง → ทิ้งวันที่ แล้วใช้วันที่ส่ง (ห้ามเงียบ)
        if _payment_date_contradicts(doc_date, _memo_dates):
            _today = datetime.now(TZ).date().isoformat()
            print(f"[payable] ⚠️ วันบนสลิป {doc_date} ย้อนก่อนบิลที่จ่าย {min(_memo_dates)} "
                  f"→ ทิ้ง ใช้ {_today} แทน group={group_id}", flush=True)
            # ⚠️ ข้อความนี้ต้องบอกให้ครบว่า 'อะไรเพี้ยน' และ 'อะไรไม่กระทบ'
            # เคสจริง 16 ก.ย. 26 00:17: ของเดิมเขียนแค่ 'บอทอ่านเดือนเพี้ยน' → เจ้าของอ่านแล้วงง
            #   ("ไม่เข้าใจ บอกว่าอ่านไม่ได้แต่ตัดยอดถูก") เพราะไม่รู้ว่าเพี้ยนแค่ช่องวันที่
            #   ส่วนยอดเงินกับบิลที่ตัดมาจากคนละช่อง (บันทึกช่วยจำ) ไม่ได้พึ่งวันที่เลย
            # เครื่องมือที่ทำไว้กันพลาด ห้ามทำให้คนอ่านกังวลเกินเหตุเสียเอง
            notify(f"📅 บอทอ่านวันบนสลิปเป็น {_ddmmyy(doc_date)} ซึ่งย้อนก่อนบิลที่จ่าย "
                   f"({_ddmmyy(min(_memo_dates))}) = เป็นไปไม่ได้ → ทิ้งวันนั้น "
                   f"ลงเป็น {_ddmmyy(_today)} (วันที่ส่ง) แทน\n"
                   f"✅ ยอด {amount:,.0f} และบิลที่ตัด **ไม่ได้ใช้วันที่นี้** — เรื่องวันที่ไม่ทำให้ตัดผิดใบ\n"
                   f"   (บิลที่ตัดอ่านจาก 'บันทึกช่วยจำ' บนสลิป คนละช่องกับวันโอน)\n"
                   f"ถ้าวันโอนจริงไม่ใช่ {_ddmmyy(_today)} → พิมพ์ 'ลบจ่าย {_ddmmyy(_today)} {amount:,.0f}' แล้วส่งสลิปใหม่",
                   force=True)
            doc_date = None
        _left = _left_from_memo(info.get("memo"))
        allocated, settled, settle_note = _payable_settle(
            acct, pay_for, amount, left_after=_left, from_memo=bool(_memo_dates), pay_date=doc_date)
        print(f"[payable] ✅ บันทึกจ่าย {amount:,.2f} ตัดให้บิล {pay_for or '-'} "
              f"ref={ref or '-'} group={group_id}", flush=True)
        # 🔴 ตัดไม่ได้เพราะ 'เลือกไม่ได้' → ห้ามเงียบ ต้องถามว่าใบไหน (ไม่งั้นยอดลอยอยู่เฉยๆ
        #    แล้วรายงานจะดูไม่ออกว่าบิลไหนยังค้าง — เคสจริง 01/11 กับ 08/11/26)
        if allocated <= 0.01:
            _combo = _payable_combo_options(acct, pay_for, amount, left_after=_left,
                                            from_memo=bool(_memo_dates), pay_date=doc_date)
            _amb = _payable_ambiguous_bills(acct, pay_for, amount)
            if _combo:
                notify(_payable_combo_question(amount, _combo), force=True)
            elif _amb:
                _opts = "\n".join(
                    f"   {chr(9312+i)} {float(b['amount']):,.2f}  (ค้าง {float(b['amount'])-float(b['paid']):,.2f})"
                    for i, b in enumerate(_amb[:6]))
                notify(f"❓ จ่าย {amount:,.2f} — บอทเลือกเองไม่ได้ว่าเป็นของบิลไหน\n"
                       f"วันที่ {', '.join(_ddmmyy(d) for d in _amb_dates(_amb))} มีบิลค้างหลายใบ:\n{_opts}\n"
                       f"👉 พิมพ์  ย้ายจ่าย {amount:,.0f} ไปบิล <ยอดบิล>\n"
                       f"   หรือเขียนโน้ตบนสลิปว่า 'ค้าง <ยอดที่เหลือ>' ครั้งหน้า บอทจะชี้ใบเองได้เลย\n"
                       f"✅ ยอดรวมค้างจ่ายถูกต้องแล้ว — ที่ยังไม่รู้คือ 'ใบไหน' เท่านั้น", force=True)
            elif pay_for:
                # ระบุวันมาแต่หาบิลของวันนั้นไม่เจอ — ของเดิมเงียบ ยอดลอยอยู่ คนเห็นบิลยังค้างในการ์ดแล้วงง
                _pd = ", ".join(_ddmmyy(d) for d in ([pay_for] if isinstance(pay_for, str) else pay_for))
                notify(f"❓ จ่าย {amount:,.2f} — ไม่พบบิลค้างของวันที่ {_pd} ที่จะตัดให้\n"
                       f"👉 ถ้าเป็นของบิลอื่น พิมพ์  ย้ายจ่าย {amount:,.0f} ไปบิล <ยอดบิล>\n"
                       f"✅ ยอดรวมค้างจ่ายถูกต้องแล้ว — แค่ยังไม่ได้ผูกกับบิลใบไหน", force=True)
        save_payable_payment(acct, amount, sender=info.get("sender"),
                             # วันเวลาบนสลิปต้องผ่านด่านเดียวกับเส้นสลิปรายรับ (§3.25) ไม่งั้นปีเพี้ยนลง DB ได้
                             ref_number=ref, slip_dt=_sane_slip_dt(info.get("datetime")),
                             doc_date=doc_date, allocated=allocated, settle_note=settle_note)
        # มีการจ่าย → เด้ง 'สรุปหนี้' ทุกครั้ง (กลุ่ม 1 ไม่มียอดรวม / กลุ่ม 2 มียอดรวม) แล้วลบบรรทัดที่จ่ายครบ (รอบหน้าหาย)
        _payable_push_summary(event, group_id, acct, cleanup=True)
        return

    # other → อ่านไม่ออกว่าเป็นบิล/สลิป — ห้ามทิ้งเงียบ (กันบัญชีคลาดเคลื่อน) ตอบเตือน + นับไว้ให้เห็นในสรุป
    record_image_miss(acct, "payable_unread")
    print(f"[payable] รูปไม่ใช่บิล/สลิป group={group_id}", flush=True)
    notify("🟡 อ่านรูปนี้ไม่ออกว่าเป็นบิลซื้อหรือสลิปจ่าย — ยังไม่ได้บันทึก\n"
           "ถ้าเป็นบิล/สลิปจริง โปรดถ่ายให้ชัดแล้วส่งใหม่ หรือพิมพ์ 'บิล <ยอด>' เอง")


def handle_payable_text(event, text: str, group_id: str) -> bool:
    """คำสั่งบัญชีเจ้าหนี้ในกลุ่ม PAYABLE_GROUPS — คืน True ถ้าจัดการแล้ว
    บัญชีเดียว 2 กลุ่ม (mirror): ทุกคำสั่งทำงานบน acct (บัญชีร่วม) แต่ตอบในกลุ่มที่พิมพ์"""
    low = text.lower().strip()
    acct = _payable_account_key(group_id)   # บัญชีร่วม (primary/mirror ใช้ข้อมูลชุดเดียวกัน)
    out  = _payable_output_group(group_id)  # ผลการ 'บันทึก' เด้งที่ไหน (primary→mirror เงียบในกลุ่มต้นทาง)

    # บล็อก 'ค้าง' = ยอดค้างยกมาแต่ละวัน → ลงเป็น 'บิลรายวัน' (กระจายทุกบรรทัดในรายงาน แล้วเดินยอดต่อ)
    #   ค้าง
    #   6/6=24153 (ค้าง 14153)              ← มีวงเล็บ = จ่ายบางส่วน ใช้เลขในวงเล็บ
    #   31/7/26=19941 (จ่าย 10000 ค้าง 9941) ← วงเล็บมีหลายเลข ใช้เลขหลังคำ 'ค้าง/เหลือ'
    #   8/6=18504                           ← ไม่มีวงเล็บ ใช้เลขปกติ
    # วางบล็อกใหม่ = แทนที่ยอดค้างยกมาเดิมทั้งหมด (ไม่บวกเพิ่ม); วันที่ซ้ำ = บวกรวม
    # trigger: หัวบล็อกมีคำ 'ค้าง' (มีโคลอน/อิโมจิปนได้) หรือมี ≥2 บรรทัด 'วันที่=ยอด' ที่อ่านได้
    # ของเดิมบังคับบรรทัดแรกเป็นคำว่า 'ค้าง' เป๊ะ → ก๊อปสรุปมาทั้งดุ้น (มีหัว 📋/เส้นคั่น) แล้วบอทเงียบสนิท
    lines = text.splitlines()
    if len(lines) > 1:
        entries, errors, stated_total = [], [], None
        bill_rows, pay_lines = [], 0
        ledger_rows = 0        # บรรทัดที่ก๊อปมาจากสรุปของบอทเอง (มี 📥) — แชททั่วไปไม่มีทางมี
        eq_lines = []          # บรรทัดรูปแบบ 'วัน = ยอด' (ต่างจาก 'ยกมา') — ไว้ดักเคสปนรูปแบบ
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            # รับ 'สรุปหนี้' ที่บอทพิมพ์เองด้วย — รูปแบบ '08/08/26  ยกมา 19,614.00' (ไม่มี '=')
            # เอกสาร/คอมมิตเก่าบอกว่า "ก๊อปสรุปของบอทมาวางทั้งดุ้นได้" แต่จริงๆ อ่านไม่ได้เลย
            # เพราะโค้ดบังคับว่าต้องมี '=' → คนก๊อปสรุปมาวางเพื่อกู้ยอด แล้วบอทเงียบสนิท
            # (เคสจริง 18/08/26: ล้างบัญชีแล้ววางสรุปกลับ ยอดขึ้น 0 ทั้งที่วางถูกต้อง)
            # บรรทัด 'บิลซื้อ' ในสรุปของบอท: '14/08/26  📥+30,403.00'
            # หรือพิมพ์เองในบล็อกว่า '14/8 บิล 30403' — เก็บไว้ลงเป็นบิล ไม่ใช่ยอดยกมา
            m_bill = re.match(r"(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s*(?:📥\s*\+?|บิล\s*)([\d,]+(?:\.\d+)?)", ln)
            if m_bill:
                diso_b = _parse_thai_date(m_bill.group(1))
                if diso_b:
                    m_left_b = re.search(r"เหลือ\s*([\d,]+(?:\.\d+)?)", ln)
                    raw_b = m_left_b.group(1) if m_left_b else m_bill.group(2)
                    try:
                        bill_rows.append((diso_b, float(raw_b.replace(",", ""))))
                        if "📥" in ln:
                            ledger_rows += 1
                        continue
                    except ValueError:
                        pass
                errors.append(ln); continue
            m_carry = re.match(r"(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s*ยกมา\s*([\d,]+(?:\.\d+)?)", ln)
            if m_carry:
                diso_c = _parse_thai_date(m_carry.group(1))
                if diso_c:
                    # จ่ายบางส่วนแล้วจะมี '(เหลือ x)' ต่อท้าย → ใช้ยอดที่เหลือจริง
                    m_left = re.search(r"เหลือ\s*([\d,]+(?:\.\d+)?)", ln)
                    raw_c = m_left.group(1) if m_left else m_carry.group(2)
                    try:
                        entries.append((diso_c, float(raw_c.replace(",", ""))))
                        continue
                    except ValueError:
                        pass
                errors.append(ln); continue
            # ⚠️ ต้องเช็คหลังจับบรรทัดยกมา/บิลแล้วเท่านั้น — บรรทัดยกมาที่จ่ายบางส่วน
            # มี '💸 จ่าย x (เหลือ y)' ต่อท้ายบรรทัดเดียวกัน ถ้าดักก่อนจะกลืนบรรทัดนั้นทิ้ง
            if "💸" in ln:
                pay_lines += 1     # บรรทัด 'จ่าย' ล้วนๆ — คืนอัตโนมัติไม่ได้ (ต้องจับคู่บิล) → แจ้งให้รู้
                continue
            if "=" not in ln:
                continue   # ข้ามหัวบล็อก/เส้นคั่น/บรรทัดว่าง
            dpart, apart = ln.split("=", 1)
            if not dpart.strip():
                # บรรทัดสรุปท้ายบล็อกที่คนเขียนเอง เช่น '= 2,050' (ไม่มีวันที่นำหน้า)
                # = 'ยอดรวมที่เจ้าของบวกมาแล้ว' → เก็บไว้เป็นตัวตรวจ ไม่ใช่บรรทัดข้อมูล
                # ของเดิมตีเป็น 'อ่านไม่ได้' ขึ้น ❌ 'โปรดแก้แล้ววางใหม่ทั้งบล็อก' ทั้งที่บันทึกถูกครบแล้ว
                # (เคสจริง 18/08/26 กลุ่ม management — เจ้าของตกใจว่าหนี้ไม่เข้า)
                m_sum = re.search(r"(\d[\d,]*(?:\.\d+)?)", apart)
                if m_sum:
                    try:
                        stated_total = float(m_sum.group(1).replace(",", ""))
                        continue
                    except ValueError:
                        pass
                errors.append(ln); continue
            diso = _parse_thai_date(dpart.strip())
            if diso is None:
                errors.append(ln); continue
            # มีวงเล็บ → ใช้ยอดในวงเล็บ (ค้างจริงหลังจ่ายบางส่วน); ไม่มี → ใช้ยอดปกติ (เลขก่อนวงเล็บ)
            paren = re.search(r"\(([^)]*)\)", apart)
            target = paren.group(1) if paren else apart.split("(")[0]
            # ในวงเล็บมีหลายเลข เช่น '(จ่าย 10,000 ค้าง 9,941)' → เอาเลข 'หลังคำค้าง/เหลือ' ไม่ใช่เลขตัวแรก
            # (ของเดิมคว้า 10,000 = ยอดที่จ่าย มาเป็นยอดค้าง → หนี้เกินจริง)
            num = (re.search(r"(?:ค้าง|เหลือ)\D{0,3}(\d[\d,]*(?:\.\d+)?)", target)
                   or re.search(r"\d[\d,]*(?:\.\d+)?", target))
            if not num:
                errors.append(ln); continue
            try:
                # เจอคำ 'ค้าง/เหลือ' → group(1) = เลขหลังคำนั้น; ไม่เจอ → group(0) = เลขตัวแรก
                val = float(num.group(num.lastindex or 0).replace(",", ""))
            except ValueError:
                errors.append(ln); continue
            if val < 0:
                errors.append(ln); continue
            eq_lines.append(ln)       # มาจากรูปแบบ 'วัน = ยอด' (ไม่ใช่ 'ยกมา') — ไว้ดักเคสปนรูปแบบ
            entries.append((diso, val))
        # หัวบล็อกบอกเจตนาชัด (มีคำ 'ค้าง') → รับแม้บรรทัดเดียว; ไม่มีหัว → ต้องอ่านได้ ≥2 บรรทัด
        # และอ่านได้ต้องไม่น้อยกว่าที่อ่านไม่ได้ (กันข้อความคุยกันปกติที่มี 'x=y' หลุดมาโดนตีความเป็นบล็อก)
        # หัวบล็อกต้องเป็น 'คำสั่ง' จริงๆ ไม่ใช่ประโยคที่บังเอิญมีคำว่าค้าง
        # เคสจริง 23/08/26 กลุ่ม Management: 'พี่ผมขอเคลียร์ยอดค้างเพิ่มให้หน่อยครับ'
        #   → เดิมเช็คแค่ 'ค้าง' อยู่ในบรรทัดแรกไหม → ติด → บอทตอบ '❌ อ่านบล็อกค้างไม่ได้'
        #     ใส่หน้าคนที่แค่คุยกันธรรมดา (แถมเป็นกลุ่มผู้บริหาร)
        hdr_carry = re.sub(r"[^\wก-๙]+", "", lines[0]) in _CARRY_HEADERS
        # 🔴 การ์ดสรุปของบอท + มีบรรทัด 'วัน = ยอด' แทรก = คนกำลัง 'แก้บิล' ไม่ใช่ 'วางยอดค้าง'
        # เคสจริง 15/11/2569 23:16: บิล 11,602 ลงวันผิดเป็น 11/10 → คนก๊อปการ์ดของบอทมา
        #   ลบบรรทัดที่ผิดออก แล้วเติม '14/11/26 = 11,602' เพื่อย้ายไปวันที่ถูก — เจตนาถูกทุกอย่าง
        #   แต่ '=' แปลว่า 'ยอดค้างยกมา' ไม่ใช่ 'บิล' → ได้แถว ยกมา เกินมา ยอดค้างเกินจริง 11,602
        # ⚖️ ไม่เดาว่าเขาหมายถึงบิล (เดาผิด = เงินผิด) · บอกให้ชัดว่าจะได้อะไร แล้วให้คนเลือก
        #    ไม่กระทบทางกู้ข้อมูลที่ตั้งใจ — การ์ดล้วนๆ ใช้ 'ยกมา'/'📥' ไม่มี '=' จึงไม่เข้าเงื่อนไขนี้
        if ledger_rows >= 2 and eq_lines and not hdr_carry:
            _eg = eq_lines[0].strip()
            _m = re.match(r"(\d{1,2}/\d{1,2})", _eg)
            _dm = _m.group(1) if _m else "<วัน/เดือน>"
            _amt = re.search(r"([\d,]+(?:\.\d+)?)\s*$", _eg)
            _av = (_amt.group(1).replace(",", "") if _amt else "<ยอด>")
            _payable_send(event, group_id, out,
                f"🟡 ยังไม่บันทึกให้ครับ — บรรทัดนี้กำกวม\n"
                f"   {_eg}\n\n"
                f"เครื่องหมาย = แปลว่า 'ยอดค้างยกมา' ไม่ใช่ 'บิลซื้อ'\n"
                f"ถ้าตั้งใจจะ{'แก้วันที่ของบิล' if ledger_rows else 'ลงบิล'} ใช้คำสั่งนี้แทน:\n"
                f"   ลบบิล <วัน/เดือนเดิม> {_av}\n"
                f"   บิล {_dm} {_av}\n\n"
                f"ถ้าตั้งใจวางยอดค้างทับของเดิมจริงๆ → พิมพ์คำว่า  ค้าง  ไว้บรรทัดแรก แล้ววางใหม่")
            return True
        # 🔴 ต้องมีคำว่า 'ค้าง' หรือ 'ยกมา' อยู่ในข้อความด้วย ถึงจะถือว่าตั้งใจวางบล็อกยอดค้าง
        # เพราะการวางบล็อก = 'ลบยอดค้างยกมาเดิมทั้งชุดแล้วเขียนทับ' ไม่ใช่เพิ่มเข้าไป
        # เคสจริง 18/08/26: พนักงานรายงานค่าเนื้อในกลุ่ม ("ยอดเนื้อกาดสามแยก / 13/8=430 / ...")
        # เข้าเงื่อนไข '≥2 บรรทัด' พอดี → บอทลบยอดค้างยกมาทั้งชุด (169,427) ทิ้ง เหลือ 2,050
        # เงื่อนไขนับบรรทัดอย่างเดียวหลวมเกินไปสำหรับงานที่ 'ลบของเดิม' — ต้องมีเจตนาชัด
        has_carry_word = bool(re.search(r"ค้าง|ยกมา|สรุปหนี้", re.sub(r"[^\wก-๙]+", "", text)))
        _rows = len(entries) + len(bill_rows)
        # 🔴 คำสั่ง 'วางยอดค้าง' ต้องมาจากคน ไม่ใช่คำที่ติดมากับการ์ดของบอทเอง
        # การ์ดทุกใบมี 'สรุปหนี้' (หัว) + 'ยกมา' (บรรทัด) + 'ค้างจ่ายสะสม' (ท้าย) ครบ
        #   → has_carry_word ผ่าน 100% ทุกครั้งที่ก๊อปการ์ดมาวาง = เอา 'คำของบอทเอง'
        #     มานับเป็น 'เจตนาของคน' แล้วคำสั่งที่ทำลายข้อมูล (ลบยอดค้างเดิมทั้งชุด
        #     แล้วเขียนทับ) ก็รันเงียบๆ
        # เคสจริง 15/11/2569 23:16: แก้บรรทัดที่ผิดในการ์ดแล้วส่งกลับเข้ากลุ่ม
        #   ด่าน '=' ด้านบนดักได้แค่แบบที่มี '=' ปนมา — 'ลบบรรทัดทิ้ง' หรือ
        #   'แก้ตัวเลขในบรรทัดเดิม' ไม่มี '=' เลย → เคยหลุดไปทับทั้งชุด
        # ⚖️ มีลายนิ้วมือการ์ด = ต้องมีหัวบล็อก 'ค้าง' ที่คนพิมพ์เองเท่านั้น
        #    ทางกู้ยอดที่ตั้งใจไว้ยังอยู่ครบ แค่พิมพ์คำว่า 'ค้าง' เพิ่ม 1 บรรทัด
        if _rows >= 1 and not hdr_carry and _PAYABLE_CARD_MARK.search(text):
            _payable_send(event, group_id, out,
                f"🟡 เห็นยอดจากการ์ดสรุป {_rows} บรรทัด แต่ยังไม่บันทึกให้ครับ\n\n"
                "นี่คือการ์ดที่บอทพิมพ์เอง — แก้ตัวเลขในการ์ดแล้วส่งกลับไม่ได้\n"
                "• บิลลงวันผิด → พิมพ์ 2 บรรทัดนี้แทน:\n"
                "   ลบบิล <วัน/เดือนเดิม> <ยอด>\n"
                "   บิล <วัน/เดือนใหม่> <ยอด>\n"
                "• ตั้งใจวางยอดค้างทับของเดิมทั้งชุด → พิมพ์คำว่า  ค้าง  "
                "ไว้บรรทัดแรก แล้ววางใหม่")
            return True
        # หัวบล็อกสั่งชัดว่าจะวางยอด แต่อ่านไม่ได้สักบรรทัด → ต้องบอก ห้ามเงียบ
        # (เดิมเช็คแค่ entries → พาดหัว 'ค้าง' แล้ววางบรรทัดแบบบิล ('15/8 บิล 22449' / '15/08/26 📥+22,449')
        #  จะขึ้น 'อ่านบล็อกค้างไม่ได้' ทั้งที่อ่านได้ครบทุกบรรทัด)
        if hdr_carry and _rows == 0:
            _payable_send(event, group_id, out,
                          "❌ อ่านบล็อกค้างไม่ได้ — รูปแบบควรเป็น  วัน/เดือน=ยอด (ค้าง xxxx)\n"
                          "หรือแบบบิล:  วัน/เดือน บิล ยอด")
            return True
        if not ((entries or bill_rows) and has_carry_word
                and (hdr_carry or (_rows >= 2 and _rows >= len(errors)))):
            # อ่านบรรทัดยอดได้หลายบรรทัดแต่ยังไม่รับ = คนตั้งใจวางยอดแน่ๆ แค่ขาดคำสั่งหัวบล็อก
            # ห้ามเงียบ — เคสจริง 22/08/26: ล้างบัญชีแล้ววางสรุปกลับ บอทไม่ตอบอะไรเลย
            # เจ้าของไม่รู้ว่าพลาดตรงไหน นึกว่าระบบพัง
            # ('ก๊อปสรุปของบอทมาวางโดยไม่มีหัวบล็อก' ถูกด่านลายนิ้วมือการ์ดด้านบนดักไปแล้ว)
            return False   # ไม่ใช่บล็อกค้าง → ปล่อยให้คำสั่งอื่นจัดการต่อ
        if errors:
            print(f"[payable-import] ข้าม {len(errors)} บรรทัด: {errors[:5]}", flush=True)
        # วางบล็อกใหม่ = ลบยอดค้างยกมาเดิม + ล้าง opening ก้อนเก่า (กันนับเบิ้ล) แล้วลงใหม่เป็นบิลรายวัน
        # นับของเดิมไว้ก่อนลบ เพื่อบอกในข้อความตอบว่า 'ทับของเดิมไปเท่าไร' — คำสั่งนี้ทำลายข้อมูล
        # ถ้าไม่บอก คนสั่งจะไม่รู้เลยว่าเพิ่งลบยอดค้างทั้งชุดไป (เคสจริง 18/08/26 หายไป 169,427)
        with _db() as conn:
            _old = conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(amount - COALESCE(paid,0)),0) s FROM payable_bills "
                "WHERE group_id=? AND note=?", (acct, _PAYABLE_CARRY_NOTE)).fetchone()
            old_n, old_sum = int(_old["c"] or 0), float(_old["s"] or 0)
            conn.execute("DELETE FROM payable_bills WHERE group_id=? AND note=?", (acct, _PAYABLE_CARRY_NOTE))
            conn.commit()
        _set_meta(f"payable_opening:{acct}", "0")
        for diso, val in entries:
            save_payable_bill(acct, val, note=_PAYABLE_CARRY_NOTE, doc_date=diso)
        # บิลซื้อ: 'เพิ่มเข้าไป' ไม่ใช่แทนที่ (ต่างจากยอดยกมา) — ข้ามใบที่วันที่+ยอดตรงกันอยู่แล้ว
        # ทำให้วางบล็อกซ้ำได้โดยไม่นับเบิ้ล (กติกาเดียวกับตอนส่งรูปบิล)
        n_bill_new = n_bill_dup = 0
        for diso, val in bill_rows:
            if _payable_bill_exists(acct, diso, val):
                n_bill_dup += 1
                continue
            save_payable_bill(acct, val, note="block", doc_date=diso)
            n_bill_new += 1
        # รายงานผลอ่านก่อนโชว์สรุป — งานเงินห้ามข้ามบรรทัดเงียบ (ของเดิมข้ามแล้วไม่บอก เจ้าของไม่รู้ว่าหนี้หาย)
        # ไม่ทำปุ่มยืนยันก่อนบันทึกเพราะกู้ง่าย: วางบล็อกใหม่ทับได้เลย (แทนที่ยอดค้างยกมาเดิมทั้งชุด)
        total = sum(v for _, v in entries)
        # ถ้าบล็อกมีบรรทัดสรุปท้ายมาด้วย ใช้เป็นตัวตรวจว่าบอทอ่านครบตรงกับที่คนบวกไว้ไหม
        # บอกให้เห็นชัดว่าเพิ่งทับของเดิมไปเท่าไร (คำสั่งนี้ทำลายข้อมูล ห้ามเงียบ)
        chk = (f"\n♻️ แทนที่ยอดค้างยกมาเดิม {old_n} บรรทัด ({old_sum:,.2f} บาท) ทั้งชุด"
               if old_n else "")
        if n_bill_new or n_bill_dup:
            chk += f"\n📥 บิลซื้อ +{n_bill_new} ใบ"
            if n_bill_dup:
                chk += f" (ข้ามที่มีอยู่แล้ว {n_bill_dup} ใบ)"
        if pay_lines:
            chk += (f"\n⚠️ มีบรรทัด 'จ่าย' {pay_lines} รายการในบล็อก — คืนอัตโนมัติไม่ได้ "
                    f"(ต้องจับคู่บิล) ให้พิมพ์ 'จ่าย <วันที่> <ยอด>' เอง")
        if stated_total is None:
            chk += ""
        elif abs(stated_total - total) < 0.01:
            chk += f"\n✅ ตรงกับยอดรวมท้ายบล็อกที่เขียนมา ({stated_total:,.2f})"
        else:
            chk += (f"\n🔴 ไม่ตรงกับยอดรวมท้ายบล็อกที่เขียนมา ({stated_total:,.2f}) "
                   f"— ต่างกัน {abs(stated_total - total):,.2f} บาท โปรดตรวจว่าบรรทัดไหนตกหล่น")
        if errors:
            skipped = "\n".join(f"   • {e[:40]}" for e in errors[:5])
            more = f"\n   • (อีก {len(errors) - 5} บรรทัด)" if len(errors) > 5 else ""
            _payable_send(event, group_id, out,
                f"⚠️ บันทึกยอดค้างยกมา {len(entries)} บรรทัด รวม {total:,.2f} บาท{chk}\n"
                f"❌ อ่านไม่ได้ {len(errors)} บรรทัด — ยังไม่ได้บันทึก โปรดแก้แล้ววางใหม่ทั้งบล็อก:\n{skipped}{more}")
        else:
            # 🔴 เคสจริง 22/08/26: ก๊อป 'สรุปหนี้' ของบอทมาวางกลับหลังล้างบัญชี
            # ทุกบรรทัดเป็น 'บิล' (📥) ไม่มีบรรทัด 'ยกมา' เลย → entries ว่าง
            # แต่ข้อความตอบไปหยิบ entries[0] → IndexError → ระเบิดกลางทาง
            # บิลถูกบันทึกไปแล้ว (save วิ่งก่อนหน้า) แต่คำตอบไม่เคยถูกส่ง = เจ้าของเห็นบอทเงียบสนิท
            # นึกว่า 'ไม่รับยอด' ทั้งที่ข้อมูลเข้าไปแล้ว — ความเงียบอันตรายกว่า error เสมอ
            if entries:
                head = (f"✅ บันทึกยอดค้างยกมา {len(entries)} บรรทัด รวม {total:,.2f} บาท "
                        f"({entries[0][0]} → {entries[-1][0]})")
            else:
                head = f"✅ บันทึกจากบล็อกเรียบร้อย {len(bill_rows)} บรรทัด"
            _payable_send(event, group_id, out, head + chk)
        _payable_push_summary(event, group_id, acct)
        return True

    # ตั้งยอดยกมา (ค้างเก่า) — ครั้งเดียวตอนเริ่ม
    if low.startswith("ตั้งยอดยกมา") or low.startswith("ยอดยกมา") or low.startswith("ตั้งยอดค้าง") or low.startswith("ค้างเก่า"):
        for kw in ("ตั้งยอดยกมา", "ตั้งยอดค้าง", "ยอดยกมา", "ค้างเก่า"):
            if low.startswith(kw):
                arg = text[len(kw):].strip().replace(",", "").replace("บาท", "").strip()
                break
        if not arg:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text=f"📌 ยอดยกมาปัจจุบัน: {_payable_opening(acct):,.2f} บาท\n"
                     "ตั้งใหม่พิมพ์: ตั้งยอดยกมา 12000"))
            return True
        try:
            val = float(arg)
        except ValueError:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ ใส่ตัวเลขไม่ถูก เช่น: ตั้งยอดยกมา 12000"))
            return True
        _set_meta(f"payable_opening:{acct}", str(val))
        _payable_send(event, group_id, out,
            f"✅ ตั้งยอดค้างยกมา = {val:,.2f} บาท\n─────────────────\n"
            f"💰 ค้างจ่าย {PAYABLE_VENDOR} สะสม: {_payable_outstanding(acct):,.2f} บาท")
        return True

    # บันทึกบิลด้วยข้อความ (เผื่อไม่มีรูป) เช่น "บิล 3500" หรือย้อนวันที่ "บิล 6/6 24153"
    if low.startswith("บิล"):
        rest = text[3:].strip()
        if not rest:
            return False
        toks = rest.split()
        doc_date = None
        if toks and "/" in toks[0]:                    # โทเคนแรกเป็นวันที่ → ลงย้อนหลัง
            doc_date = _parse_thai_date(toks[0])
            if doc_date is None:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(
                    text="❌ วันที่ไม่ถูก เช่น: บิล 6/6 24153 (วัน/เดือน ยอด)"))
                return True
            amount_str = " ".join(toks[1:])
        else:
            amount_str = rest
        amount_str = amount_str.replace(",", "").replace("บาท", "").strip()
        try:
            val = float(amount_str)
        except ValueError:
            return False
        rid = save_payable_bill(acct, val, note="พิมพ์", doc_date=doc_date)
        date_note = f"\n📅 ลงวันที่ {doc_date}" if doc_date else ""
        _payable_send(event, group_id, out,
            f"📥 บันทึกบิลซื้อ #{rid}\nยอด {val:,.2f} บาท{date_note}\n─────────────────\n"
            f"💰 ค้างจ่ายสะสม: {_payable_outstanding(acct):,.2f} บาท")
        return True

    # บันทึก 'เงินจ่าย' ด้วยข้อความ (เผื่อบอทอ่านสลิปจ่ายไม่ได้/กลุ่มเงียบ) เช่น "จ่าย 15980" หรือย้อนวัน "จ่าย 28/7 15980"
    # กัน redelivery ซ้ำด้วย _msg_once ที่หัว handle_text แล้ว → พิมพ์ครั้งเดียวพอ ไม่บันทึก/เด้งซ้ำ
    if low.startswith("จ่าย"):
        rest = text[len("จ่าย"):].strip()
        if not rest:
            return False
        toks = rest.split()
        doc_date = None
        if toks and "/" in toks[0]:                    # โทเคนแรกเป็นวันที่ → ลงย้อนหลัง
            doc_date = _parse_thai_date(toks[0])
            if doc_date is None:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(
                    text="❌ วันที่ไม่ถูก เช่น: จ่าย 28/7 15980 (วัน/เดือน ยอด)"))
                return True
            amount_str = " ".join(toks[1:])
        else:
            amount_str = rest
        amount_str = amount_str.replace(",", "").replace("บาท", "").strip()
        try:
            val = float(amount_str)
        except ValueError:
            return False                                # ไม่มีตัวเลข (เช่น 'จ่ายเงินเดือน') → ปล่อยผ่าน
        if val <= 0:
            return False
        # จ่ายมือ: ตัดยอดเข้าบิลเหมือนสลิป (settle) แล้วบันทึก + เด้งสรุป (เหมือน flow สลิปจ่าย)
        allocated, settled, settle_note = _payable_settle(acct, doc_date, val, pay_date=doc_date)
        if allocated <= 0.01:
            _combo = _payable_combo_options(acct, doc_date, val, pay_date=doc_date)
            if _combo:
                _payable_send(event, group_id, out, _payable_combo_question(val, _combo))
        save_payable_payment(acct, val, sender="พิมพ์", ref_number=None, slip_dt=None,
                             doc_date=doc_date, allocated=allocated, settle_note=settle_note)
        _payable_push_summary(event, group_id, acct, cleanup=True)
        return True

    # สรุปหนี้ (วันนี้ / ตามวันที่)
    if low in ("สรุปหนี้", "ยอดค้าง", "หนี้", f"หนี้{PAYABLE_VENDOR}".lower(), "สรุปยอดค้าง"):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_payable_summary(acct)))
        return True
    if low.startswith("สรุปหนี้ "):
        arg = text.split(" ", 1)[1].strip()
        try:
            datetime.strptime(arg, "%Y-%m-%d")
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_payable_summary(acct, arg)))
            return True
        except ValueError:
            pass

    # ดูรายการบิลซื้อ + ที่มา (เช็กว่าบิลก่อนวันที่ X มาจากไหน: บล็อกค้าง/พิมพ์/รูป + เวลาที่ลง)
    if low in ("รายการบิล", "ดูบิล", "บิลทั้งหมด", "เช็กบิล"):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_payable_bill_list(acct)))
        return True

    # ลบทุกบิล/จ่ายของวันที่ที่ระบุ เช่น "ลบวันที่ 6/6" — ใช้เคลียร์รายการที่ลงผิดวัน
    if low.startswith("ลบวันที่"):
        arg = text[len("ลบวันที่"):].strip()
        d = _parse_thai_date(arg)
        if not d:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ วันที่ไม่ถูก เช่น: ลบวันที่ 6/6"))
            return True
        stuck = 0.0
        with _db() as conn:
            # คืนยอดที่จับคู่ข้ามวันไว้ก่อนลบ (บิลวันนี้อาจถูกจ่ายด้วยสลิปวันอื่น และกลับกัน)
            for tbl in ("payable_payments", "payable_bills"):
                for r in conn.execute(f"SELECT * FROM {tbl} WHERE group_id=? AND doc_date=?", (acct, d)).fetchall():
                    stuck += _payable_unlink(conn, acct, tbl, r)
            nb = conn.execute("DELETE FROM payable_bills WHERE group_id=? AND doc_date=?", (acct, d)).rowcount
            np = conn.execute("DELETE FROM payable_payments WHERE group_id=? AND doc_date=?", (acct, d)).rowcount
            conn.commit()
        warn = (f"\n⚠️ คืนยอดที่จับคู่ไว้ไม่ครบ {stuck:,.2f} บาท — ถ้ายอดดูไม่ถูก สั่ง 'จัดยอดใหม่'"
                if stuck > 0.01 else "")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"🗑️ ลบรายการวันที่ {d}: บิล {nb} + จ่าย {np} รายการ\n─────────────────\n"
                 f"💰 ค้างจ่ายสะสม: {_payable_outstanding(acct):,.2f} บาท{warn}"))
        return True

    # ทดสอบ: force ส่ง 'สรุปหนี้รายวัน' เข้ากลุ่มผู้รับเดี๋ยวนี้ (เหมือนตี1) — เช็คการส่ง/mirror/ยอดรวม
    if low in ("ทดสอบรายงานหนี้", "ทดสอบสรุปหนี้", "ทดสอบรายงาน", "force payable"):
        sent, errs = [], []
        for grp, with_total in _payable_report_recipients(acct):
            try:
                _push(grp, TextSendMessage(text=build_payable_ledger(acct, with_total)))
                sent.append(f"{grp} ({'มียอดรวม' if with_total else 'ไม่มียอดรวม'})")
            except Exception as e:
                errs.append(f"{grp}: {e}")
        msg = f"✅ ส่งสรุปหนี้รายวันแล้ว {len(sent)} กลุ่ม"
        if errs:
            msg += "\n❌ ส่งไม่สำเร็จ:\n" + "\n".join(errs)
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=msg))
        return True

    # จัดยอดใหม่ — จับคู่ 'จ่าย'↔'บิล' ใหม่ (แก้ตัดผิดใบ) แบบ 'คงยอดค้างเดิมเป๊ะ' + ตรวจยอดก่อนเขียน
    # ถ้าคำนวณแล้วยอดจะเพี้ยน/ผิดปกติ → ยกเลิกทั้งหมด ไม่แตะข้อมูลเดิม (กันบั๊กเก่าที่เคยทำ 128,206 → −194,437)
    if low in ("จัดยอดใหม่", "คำนวณยอดใหม่", "รีคอนยอด", "จัดยอด", "คำนวณยอด"):
        try:
            before, after = _payable_reconcile(acct)
        except Exception as e:
            print(f"[payable] จัดยอดใหม่ ยกเลิก group={group_id}: {e}", flush=True)
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text=f"🛑 จัดยอดใหม่ไม่สำเร็จ — ยกเลิกแล้ว ไม่แตะข้อมูลเดิมสักรายการ\n"
                     f"เหตุผล: {e}\n(ยอดค้างที่แสดงอยู่ตอนนี้ยังถูกต้องเหมือนเดิม)"))
            return True
        _payable_send(event, group_id, out,
            f"🔄 จัดยอดใหม่เรียบร้อย — จับคู่จ่าย↔บิลใหม่ ยอดค้างคงเดิม\n"
            f"💰 ค้างจ่าย {PAYABLE_VENDOR} สะสม: {after:,.2f} บาท\n"
            "─────────────────\n"
            + build_payable_ledger(acct, with_total=True))
        return True

    # ลบรายการล่าสุด (แก้บันทึกผิด)
    if low in ("ลบบิลล่าสุด", "ลบบิล"):
        _delete_last_payable(event, acct, "payable_bills", "บิลซื้อ")
        return True
    if low in ("ลบจ่ายล่าสุด", "ลบจ่าย", "ลบสลิปล่าสุด"):
        _delete_last_payable(event, acct, "payable_payments", "เงินจ่าย")
        return True

    # ลบบิลเจาะจงด้วย 'วันที่ + ยอด' — 'ลบบิลล่าสุด' ลบผิดใบได้ถ้าวันเดียวกันมีหลายใบ
    # (ลบใบล่าสุด "ของทั้งระบบ" ไม่ใช่ใบที่ต้องการของวันนั้น)
    # เคสจริง 30/08/26: วันเดียวมี 3 ใบ พิมพ์ 'ลบบิล 2/9 18795' แล้วบอทเงียบสนิท
    # เพราะคำสั่งรูปแบบนี้ไม่เคยมีอยู่จริง (มีแต่ 'ลบบิลล่าสุด' ตรงตัว กับ 'ลบวันที่' ที่ลบทั้งวัน)
    # ย้ายเงินจ่ายไปเกาะบิลที่ถูกใบ — ซ่อมของที่ตัดผิดไปแล้ว โดยไม่ต้องแตะฐานข้อมูลด้วยมือ
    #   ย้ายจ่าย 3102 ไปบิล 13102            (ยอดจ่าย → ยอดบิล)
    #   ย้ายจ่าย 1/11 3102 ไปบิล 1/11 13102  (ระบุวันได้ทั้งสองฝั่ง ถ้ายอดซ้ำกันหลายใบ)
    # 🔴 เจอมากกว่า 1 ความเป็นไปได้ = ไม่ทำ ให้คนระบุให้ชัด (กติกาเดียวกับ 'ลบจ่าย'/'ลบบิล')
    if low.startswith("ย้ายจ่าย"):
        rest = text[len("ย้ายจ่าย"):].strip()
        if "ไปบิล" not in rest:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ รูปแบบไม่ถูก เช่น:\n  ย้ายจ่าย 3102 ไปบิล 13102\n  ย้ายจ่าย 1/11 3102 ไปบิล 13102"))
            return True
        _lhs, _rhs = rest.split("ไปบิล", 1)

        def _date_amt(part):
            """แกะ '[วัน/เดือน] ยอด' → (doc_date|None, amount|None, err|None)"""
            toks = part.strip().split()
            if not toks:
                return None, None, "ไม่มียอด"
            d = None
            if "/" in toks[0]:
                d = _parse_thai_date(toks[0])
                if d is None:
                    return None, None, f"วันที่ไม่ถูก: {toks[0]}"
                toks = toks[1:]
            try:
                return d, float(" ".join(toks).replace(",", "").replace("บาท", "").strip()), None
            except ValueError:
                return None, None, "ยอดไม่ถูก"

        pd, pamt, perr = _date_amt(_lhs)
        bd, bamt, berr = _date_amt(_rhs)
        if perr or berr or not pamt or not bamt:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text=f"❌ {perr or berr or 'ยอดไม่ถูก'} — เช่น: ย้ายจ่าย 3102 ไปบิล 13102"))
            return True
        with _db() as conn:
            _pq = "SELECT * FROM payable_payments WHERE group_id=? AND ABS(amount-?)<0.01"
            _pa = [acct, pamt]
            if pd:
                _pq += " AND doc_date=?"; _pa.append(pd)
            pays = conn.execute(_pq + " ORDER BY id", tuple(_pa)).fetchall()
            _bq = ("SELECT * FROM payable_bills WHERE group_id=? AND ABS(amount-?)<0.01 "
                   "AND (amount - COALESCE(paid,0))>0.01")
            _ba = [acct, bamt]
            if bd:
                _bq += " AND doc_date=?"; _ba.append(bd)
            bills = conn.execute(_bq + " ORDER BY id", tuple(_ba)).fetchall()
            if not pays or not bills:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=(
                    f"📭 ไม่พบ{'เงินจ่าย' if not pays else 'บิลที่ยังค้าง'}ยอด "
                    f"{(pamt if not pays else bamt):,.2f} บาท — เช็คด้วย 'สรุปหนี้'")))
                return True
            if len(pays) > 1 or len(bills) > 1:
                _w = "เงินจ่าย" if len(pays) > 1 else "บิลที่ยังค้าง"
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=(
                    f"⚠️ พบ{_w}ยอดเดียวกัน {max(len(pays), len(bills))} รายการ — ย้ายเจาะจงไม่ได้\n"
                    f"ระบุวันด้วย เช่น: ย้ายจ่าย 1/11 {pamt:,.0f} ไปบิล 1/11 {bamt:,.0f}")))
                return True
            pay, bill = pays[0], bills[0]
            # คืนการจับคู่เดิมก่อน (ถ้าเคยตัดบิลอื่นไว้) แล้วค่อยเกาะใบใหม่ — ยอดรวมไม่ขยับทั้งสองขั้น
            stuck = _payable_unlink(conn, acct, "payable_payments", pay)
            conn.execute("UPDATE payable_payments SET allocated=0, settle_note=NULL WHERE id=?", (pay["id"],))
            left = float(bill["amount"] or 0) - float(bill["paid"] or 0)
            take = min(float(pay["amount"] or 0), left)
            conn.execute("UPDATE payable_bills SET paid=COALESCE(paid,0)+? WHERE id=?", (take, bill["id"]))
            try:
                _dm = datetime.strptime(bill["doc_date"], "%Y-%m-%d").strftime("%d/%m")
            except (ValueError, TypeError):
                _dm = bill["doc_date"]
            conn.execute("UPDATE payable_payments SET allocated=?, settle_note=? WHERE id=?",
                         (take, _dm, pay["id"]))
            conn.commit()
        _rest = left - take
        warn = (f"\n⚠️ คืนยอดที่จับคู่เดิมไม่ครบ {stuck:,.2f} บาท — สั่ง 'จัดยอดใหม่' ถ้ายอดดูไม่ถูก"
                if stuck > 0.01 else "")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=(
            f"✅ ย้ายเงินจ่าย {pamt:,.2f} ไปเกาะบิล {_ddmmyy(bill['doc_date'])} ยอด {bamt:,.2f} แล้ว\n"
            f"   บิลใบนี้{'จ่ายครบ' if _rest <= 0.01 else f'เหลือค้าง {_rest:,.2f}'}" + warn)))
        _payable_push_summary(event, group_id, acct, cleanup=False)   # โชว์การ์ดที่แก้แล้วให้เห็นทันที
        return True

    if low.startswith("ลบบิล"):
        rest = text[len("ลบบิล"):].strip()
        toks = rest.split()
        if len(toks) < 2 or "/" not in toks[0]:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ รูปแบบไม่ถูก เช่น: ลบบิล 2/9 18795 (วัน/เดือน ยอด)"))
            return True
        doc_date = _parse_thai_date(toks[0])
        if doc_date is None:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ วันที่ไม่ถูก เช่น: ลบบิล 2/9 18795"))
            return True
        amount_str = " ".join(toks[1:]).replace(",", "").replace("บาท", "").strip()
        try:
            amt = float(amount_str)
        except ValueError:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ ยอดไม่ถูก เช่น: ลบบิล 2/9 18795"))
            return True
        with _db() as conn:
            rows = conn.execute(
                "SELECT * FROM payable_bills WHERE group_id=? AND doc_date=? AND ABS(amount-?)<0.01 ORDER BY id",
                (acct, doc_date, amt)).fetchall()
            if not rows:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(
                    text=f"📭 ไม่พบบิลวันที่ {doc_date} ยอด {amt:,.2f} บาท — เช็คด้วย 'รายการบิล' หรือ 'สรุปหนี้'"))
                return True
            if len(rows) > 1:
                # 🟢 ยกเว้นเดียว: คู่ 'ยกมา 1 ใบ + บิลจริง 1 ใบ' = ตัวซ้ำที่รู้แน่ว่าต้องลบตัวไหน
                #    (กติกาเดียวกับตัวกันซ้ำตอนลงบิล — ยกมาเป็นตัวแทนชั่วคราว บิลจริงคือของจริง)
                #    เคสจริง 09/11/26: ยกมา 9,693 + บิลจริง 9,693 ค้างอยู่ในฐานตั้งแต่ก่อนมีตัวกันซ้ำ
                _carry = [r for r in rows if r["note"] == _PAYABLE_CARRY_NOTE and float(r["paid"] or 0) <= 0.01]
                _real  = [r for r in rows if r["note"] != _PAYABLE_CARRY_NOTE]
                if len(rows) == 2 and len(_carry) == 1 and len(_real) == 1:
                    conn.execute("DELETE FROM payable_bills WHERE id=?", (_carry[0]["id"],))
                    conn.commit()
                    line_bot_api.reply_message(event.reply_token, TextSendMessage(
                        text=(f"🗑️ ลบ 'ยอดค้างยกมา' ที่ซ้ำกับบิลจริง ({_ddmmyy(doc_date)} · {amt:,.2f} บาท) แล้ว\n"
                              f"   บิลจริงใบนั้นยังอยู่ครบ\n─────────────────\n"
                              f"💰 ค้างจ่ายสะสม: {_payable_outstanding(acct):,.2f} บาท")))
                    return True
                # วันที่+ยอดตรงกันมากกว่า 1 ใบ — ลบเจาะจงไม่ได้ปลอดภัย (กติกาเดียวกับ find_duplicate:
                # เจอมากกว่า 1 ความเป็นไปได้ = ไม่ทำ ให้คนตัดสิน)
                line_bot_api.reply_message(event.reply_token, TextSendMessage(
                    text=(f"⚠️ พบ {len(rows)} ใบที่วันที่+ยอดตรงกันพอดี ({doc_date} · {amt:,.2f} บาท) "
                          "— ลบเจาะจงไม่ได้ปลอดภัย ใช้ 'ลบวันที่' แล้วพิมพ์ 'บิล' ใส่ใบที่เหลือกลับเข้าไปแทน")))
                return True
            row = rows[0]
            # คืนยอดที่จับคู่ไว้ก่อนลบ (เหตุผลเดียวกับ _delete_last_payable/ลบวันที่)
            stuck = _payable_unlink(conn, acct, "payable_bills", row)
            conn.execute("DELETE FROM payable_bills WHERE id=?", (row["id"],))
            conn.commit()
        warn = (f"\n⚠️ คืนยอดที่จับคู่ไว้ไม่ครบ {stuck:,.2f} บาท (บรรทัดคู่ถูกลบไปแล้ว) — ถ้ายอดดูไม่ถูก สั่ง 'จัดยอดใหม่'"
                if stuck > 0.01 else "")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"🗑️ ลบบิลซื้อ #{row['id']} ({float(row['amount']):,.2f} บาท · {doc_date}) แล้ว\n─────────────────\n"
                 f"💰 ค้างจ่ายสะสม: {_payable_outstanding(acct):,.2f} บาท{warn}"))
        return True

    # ลบเงินจ่ายเจาะจงด้วย 'วันที่ + ยอด' — มิเรอร์ 'ลบบิล <วัน> <ยอด>' ข้างบน (ตั้งใจเว้นไว้ตอน §3.13
    # เพราะตอนนั้นเจอปัญหาแค่ฝั่งบิล — เคสจริง 2-3 ก.ย. 26 (§3.14): สลิปที่เคยถูก reject ผิด
    # (PAYABLE_PAYEE_KEYWORDS เป็นชื่อ ไม่ใช่เลขบัญชี) พอแก้ env แล้วบอทนับเข้าไปเองทีหลัง
    # แต่มีคนพิมพ์ 'จ่าย <ยอด>' ซ้ำก่อนรู้ว่านับไปแล้ว → 'ลบจ่ายล่าสุด' ใช้ไม่ได้ทันที เพราะมีเงินจ่าย
    # รายการใหม่โผล่มาแทรกจนของที่อยากลบไม่ใช่ 'ล่าสุดของทั้งระบบ' อีกแล้ว
    if low.startswith("ลบจ่าย"):
        rest = text[len("ลบจ่าย"):].strip()
        toks = rest.split()
        if len(toks) < 2 or "/" not in toks[0]:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ รูปแบบไม่ถูก เช่น: ลบจ่าย 2/9 10329 (วัน/เดือน ยอด)"))
            return True
        doc_date = _parse_thai_date(toks[0])
        if doc_date is None:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ วันที่ไม่ถูก เช่น: ลบจ่าย 2/9 10329"))
            return True
        amount_str = " ".join(toks[1:]).replace(",", "").replace("บาท", "").strip()
        try:
            amt = float(amount_str)
        except ValueError:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="❌ ยอดไม่ถูก เช่น: ลบจ่าย 2/9 10329"))
            return True
        with _db() as conn:
            rows = conn.execute(
                "SELECT * FROM payable_payments WHERE group_id=? AND doc_date=? AND ABS(amount-?)<0.01 ORDER BY id",
                (acct, doc_date, amt)).fetchall()
            if not rows:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(
                    text=f"📭 ไม่พบเงินจ่ายวันที่ {doc_date} ยอด {amt:,.2f} บาท — เช็คด้วย 'สรุปหนี้'"))
                return True
            if len(rows) > 1:
                # วันที่+ยอดตรงกันมากกว่า 1 ใบ — ลบเจาะจงไม่ได้ปลอดภัย (กติกาเดียวกับฝั่งบิล/find_duplicate:
                # เจอมากกว่า 1 ความเป็นไปได้ = ไม่ทำ ให้คนตัดสิน)
                line_bot_api.reply_message(event.reply_token, TextSendMessage(
                    text=(f"⚠️ พบ {len(rows)} รายการที่วันที่+ยอดตรงกันพอดี ({doc_date} · {amt:,.2f} บาท) "
                          "— ลบเจาะจงไม่ได้ปลอดภัย แจ้งแอดมินให้ช่วยดู")))
                return True
            row = rows[0]
            # คืนยอดที่จับคู่ไว้ก่อนลบ (เหตุผลเดียวกับ _delete_last_payable/ลบบิล <วัน> <ยอด>)
            stuck = _payable_unlink(conn, acct, "payable_payments", row)
            conn.execute("DELETE FROM payable_payments WHERE id=?", (row["id"],))
            conn.commit()
        warn = (f"\n⚠️ คืนยอดที่จับคู่ไว้ไม่ครบ {stuck:,.2f} บาท (บรรทัดคู่ถูกลบไปแล้ว) — ถ้ายอดดูไม่ถูก สั่ง 'จัดยอดใหม่'"
                if stuck > 0.01 else "")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"🗑️ ลบเงินจ่าย #{row['id']} ({float(row['amount']):,.2f} บาท · {doc_date}) แล้ว\n─────────────────\n"
                 f"💰 ค้างจ่ายสะสม: {_payable_outstanding(acct):,.2f} บาท{warn}"))
        return True

    # ล้างบัญชีหนี้ทั้งหมด (รีเซ็ตเริ่มนับใหม่) — มีปุ่มยืนยัน
    if low in ("ล้างบัญชีหนี้", "ล้างหนี้", "ล้างบัญชี", "รีเซ็ตหนี้", "ล้างทั้งหมด"):
        send_reset_payable_confirm(event, acct)
        return True

    # คำสั่งที่ขึ้นต้นด้วย 'ลบ' แต่ไม่ตรงแพทเทิร์นไหนเลย — ต้องบอก ห้ามเงียบ
    # (เคสจริง 30/08/26: พิมพ์ 'ลบบิล 2/9 18795' ก่อนแก้ไข แล้วบอทเงียบสนิททั้งสองครั้ง)
    # แคบเฉพาะคำขึ้นต้น 'ลบ' เท่านั้น — ไม่ตอบข้อความคุยทั่วไปที่ไม่ได้สั่งอะไร (เหตุผลเดียวกับ
    # หัวบล็อก 'ค้าง' ที่ห้ามจับแค่คำในบรรทัด ต้องมั่นใจว่าเป็นคำสั่งจริง ไม่ใช่คำที่บังเอิญมี)
    if low.startswith("ลบ"):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text="❌ ไม่รู้จักคำสั่งนี้\nลบที่ใช้ได้: 'ลบบิลล่าสุด' · 'ลบจ่ายล่าสุด' · 'ลบบิล <วัน> <ยอด>' · 'ลบจ่าย <วัน> <ยอด>' · 'ลบวันที่ <วัน>'"))
        return True
    return False


def _payable_unlink(conn, group_id: str, table: str, row) -> float:
    """คืนยอดที่ 'จับคู่ไว้' ของแถวที่กำลังจะลบ ให้ฝั่งตรงข้าม — ต้องทำก่อนลบ ไม่งั้นยอดค้างเพี้ยน
    - ลบ 'จ่าย' ที่ตัดบิลไปแล้ว allocated=A → ต้องลด payable_bills.paid รวม A (ไม่ลด = หนี้ต่ำกว่าจริง A)
    - ลบ 'บิล' ที่ถูกจ่ายไปแล้ว paid=A     → ต้องลด payable_payments.allocated รวม A (ไม่ลด = หนี้สูงกว่าจริง A)
    ไม่รู้แน่ว่าคู่กับแถวไหน (เก็บแค่ settle_note = วัน/เดือน) → คืนแถวที่วันตรงกับ note ก่อน แล้วใหม่สุดก่อน
    ยอดรวมถูกเสมอเพราะคืนครบจำนวน; การจับคู่รายใบเกลาได้ด้วยคำสั่ง 'จัดยอดใหม่'
    คืนยอดที่คืนไม่ได้ (คู่ถูกลบไปแล้วตอน cleanup) — ผู้เรียกเอาไปเตือนผู้ใช้"""
    if table == "payable_payments":
        amt, other, col = float(row["allocated"] or 0), "payable_bills", "paid"
        note = row["settle_note"]
    else:
        amt, other, col = float(row["paid"] or 0), "payable_payments", "allocated"
        note = None
    if amt <= 0.01:
        return 0.0
    _note_col = "" if table == "payable_payments" else ", settle_note"
    rows = conn.execute(
        f"SELECT id, doc_date, COALESCE({col},0) v{_note_col} FROM {other} WHERE group_id=? AND COALESCE({col},0)>0.01 "
        "ORDER BY id DESC", (group_id,)).fetchall()
    # เรียงใบที่วัน (d/m) ตรงกับ settle_note ขึ้นก่อน — น่าจะเป็นคู่จริงของก้อนนี้
    days = {s.strip() for s in (note or "").split(",") if s.strip()}
    def _dm(d):
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m")
        except (ValueError, TypeError):
            return ""
    # 🔴 ใบที่ 'ยอดจับคู่ไว้เท่ากับก้อนนี้พอดี' ต้องมาก่อนทุกอย่าง — เกือบแน่นอนว่าคือคู่จริง
    #    เคสจริง 11/11/26 (ตอนซ่อมข้อมูลด้วย 'ย้ายจ่าย'): วันเดียวกันมีสองบิล
    #      16,320 (paid 10,000 ← ก้อนที่กำลังย้าย) · 13,102 (paid 3,102 ← คนละก้อน)
    #    ของเดิมเรียงแค่ 'วันตรงกับ settle_note แล้วใหม่สุดก่อน' → ทั้งคู่วันตรงหมด
    #      เลยไปคืนจาก 13,102 ก่อน 3,102 แล้วค่อยเอาจาก 16,320 อีก 6,898
    #      ยอดรวมยังถูก แต่ 'ใบไหนจ่ายเท่าไร' สลับมั่วทั้งสองใบ = พังสิ่งที่กำลังจะซ่อมพอดี
    #    ⚠️ ลำดับ: ยอดตรงเป๊ะ → วันตรงกับ settle_note → ใบที่รับได้ครบก้อน → ใหม่สุด (rows เรียง id DESC)
    # บิลใบเดียวที่จ่ายหลายก้อน (_payable_settle ข้อ 2b): ชุดก้อนที่ settle_note ชี้มาวันบิลนี้และรวมได้เท่า paid พอดี
    #    ไม่งั้นข้อ 'รับได้ครบก้อน' จะไปดึงคืนจากเงินก้อนใหญ่ของบิลอื่น
    partners = set()
    if table == "payable_bills":
        tagged = [(r["id"], r["doc_date"], r["v"]) for r in rows
                  if _dm(row["doc_date"]) in (r["settle_note"] or "").split(",")]
        if not any(abs(float(t[2]) - amt) < 0.01 for t in tagged):
            partners = {t[0] for t in (_exact_combo(tagged, amt) or [])}
    ordered = sorted(rows, key=lambda r: (
        0 if r["id"] in partners else 1,
        0 if abs(float(r["v"]) - amt) < 0.01 else 1,
        0 if _dm(r["doc_date"]) in days else 1,
        0 if float(r["v"]) >= amt - 0.01 else 1))
    left = amt
    for r in ordered:
        if left <= 0.01:
            break
        back = min(left, float(r["v"]))
        conn.execute(f"UPDATE {other} SET {col}=COALESCE({col},0)-? WHERE id=?", (back, r["id"]))
        left -= back
    if left > 0.01:
        print(f"[payable] คืนยอดจับคู่ไม่ครบ {left:,.2f} (คู่ถูกลบไปแล้ว) group={group_id} table={table}", flush=True)
    return left


# กดลบซ้ำติดๆ กัน = อุบัติเหตุบ่อยที่สุดของคำสั่งที่แตะเงิน
# เคสจริง 23/08/26: สั่ง 'ลบจ่ายล่าสุด' สองรอบติด → ลบทั้งก้อน 20,297 และก้อน 10,000
#   ยอดหนี้เกินจริง 10,000 โดยไม่มีใครทันสังเกต (ต้องไล่ย้อนกว่าจะเจอ)
# ครั้งแรกยังลบทันทีเหมือนเดิม (ตอนฉุกเฉินต้องเร็ว) — ครั้งที่สองในกรอบเวลานี้ค่อยขอยืนยัน
PAYABLE_DEL_CONFIRM_SEC = int(os.environ.get("PAYABLE_DEL_CONFIRM_SEC", "120"))
_PAYABLE_DEL_TABLES = {"payable_payments": "เงินจ่าย", "payable_bills": "บิลซื้อ"}


def _payable_del_key(group_id: str, table: str) -> str:
    return f"paydel:{group_id}:{table}"


def _payable_del_recent(group_id: str, table: str) -> bool:
    """เพิ่งลบรายการชนิดนี้ไปในกรอบเวลาไหม (ต่อบัญชี+ต่อชนิด)"""
    try:
        ts = float(_get_meta(_payable_del_key(group_id, table)) or 0)
    except (TypeError, ValueError):
        return False
    return 0 < time.time() - ts < PAYABLE_DEL_CONFIRM_SEC


def _delete_last_payable(event, group_id: str, table: str, label: str, confirmed: bool = False):
    if table not in _PAYABLE_DEL_TABLES:      # ชื่อตารางถูกต่อเข้า SQL ตรงๆ — ต้องมาจากลิสต์ที่รู้จักเท่านั้น
        return
    with _db() as conn:
        row = conn.execute(f"SELECT * FROM {table} WHERE group_id=? ORDER BY id DESC LIMIT 1",
                           (group_id,)).fetchone()
        if not row:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"📭 ไม่มี{label}ให้ลบ"))
            return
        if not confirmed and _payable_del_recent(group_id, table):
            # โชว์ว่ากำลังจะลบ 'ใบไหน' ให้เห็นก่อน — จุดที่พลาดคือคนไม่รู้ว่าลบตัวที่สองไปด้วย
            line_bot_api.reply_message(event.reply_token, TemplateSendMessage(
                alt_text=f"ยืนยันลบ{label}ล่าสุดซ้ำอีกใบ",
                template=ButtonsTemplate(
                    title=f"⚠️ ลบ{label}ซ้ำอีกใบ?",
                    text=(f"เพิ่งลบไปเมื่อครู่ · ใบถัดไปคือ #{row['id']} "
                          f"{float(row['amount'] or 0):,.2f} บาท (กู้คืนไม่ได้)")[:60],
                    actions=[PostbackAction(label=f"🗑️ ยืนยันลบ #{row['id']}",
                                            data=f"paydel:{table}:{row['id']}")],
                ),
            ))
            return
        # คืนยอดที่จับคู่ไว้ก่อนลบ (ของเดิมลบแถวเดียวโดยไม่คืน → ยอดค้างเพี้ยน)
        stuck = _payable_unlink(conn, group_id, table, row)
        conn.execute(f"DELETE FROM {table} WHERE id=?", (row["id"],))
        conn.commit()
    _set_meta(_payable_del_key(group_id, table), str(time.time()))
    warn = (f"\n⚠️ คืนยอดที่จับคู่ไว้ไม่ครบ {stuck:,.2f} บาท (บรรทัดคู่ถูกลบไปแล้ว) "
            "— ถ้ายอดดูไม่ถูก สั่ง 'จัดยอดใหม่'" if stuck > 0.01 else "")
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=f"🗑️ ลบ{label}ล่าสุด #{row['id']} ({float(row['amount']):,.2f} บาท) แล้ว\n─────────────────\n"
             f"💰 ค้างจ่ายสะสม: {_payable_outstanding(group_id):,.2f} บาท{warn}"))


def _cleanup_old_data():
    """ลบข้อมูลเก่าที่ไม่จำเป็น (วันละครั้ง) กัน DB บวม:
    - จองที่ผ่านวันมาแล้วเกิน RESV_KEEP_DAYS (ใช้ resv_date ถ้ามี ไม่งั้นใช้วันที่แจ้ง)
    - ตัวนับรูปตกหล่น (image_misses) เก่าเกิน MISS_KEEP_DAYS
    - สลิป (slips) เก่าเกิน SLIP_KEEP_DAYS"""
    today = datetime.now(TZ).date()
    resv_cutoff = (today - timedelta(days=RESV_KEEP_DAYS)).isoformat()
    miss_cutoff = (today - timedelta(days=MISS_KEEP_DAYS)).isoformat()
    slip_cutoff = (today - timedelta(days=SLIP_KEEP_DAYS)).isoformat()
    try:
        with _db() as conn:
            n_resv = conn.execute(
                "DELETE FROM reservations WHERE COALESCE(resv_date, substr(created_at,1,10)) < ?",
                (resv_cutoff,)).rowcount
            n_miss = conn.execute("DELETE FROM image_misses WHERE stat_date < ?", (miss_cutoff,)).rowcount
            n_slip = conn.execute("DELETE FROM slips WHERE slip_date < ?", (slip_cutoff,)).rowcount
            # ตารางกระทบบิล-สลิป (โอนขาด/เกิน) เก่าเกิน SLIP_KEEP_DAYS — ยอดสะสมเก็บใน meta แยก ไม่โดนลบ
            conn.execute("DELETE FROM dining_bills WHERE bill_date < ?", (slip_cutoff,))
            conn.execute("DELETE FROM dining_pairs WHERE pair_date < ?", (slip_cutoff,))
            # ตัวจำ 'ส่งรายงานรายกลุ่มแล้ว' (sent:job:date:target) เก็บแค่ของวันนี้พอ — ของเก่าทิ้งกัน meta บวม
            conn.execute("DELETE FROM meta WHERE key LIKE 'sent:%' AND key NOT LIKE ?", (f"sent:%:{today.isoformat()}:%",))
            # ตัวกันกดปุ่มยืนยันซ้ำ (pb_done:*) เก่าเกิน 30 วัน → ลบทิ้ง (ปุ่มหมดอายุไปนานแล้ว)
            conn.execute("DELETE FROM meta WHERE key LIKE 'pb_done:%' AND value < ?",
                         ((today - timedelta(days=30)).isoformat(),))
            # ตัวกัน webhook redelivery ซ้ำ (msgonce:*) เก่าเกิน 7 วัน → ลบทิ้ง (redelivery เกิดในไม่กี่ชม. พอ)
            conn.execute("DELETE FROM meta WHERE key LIKE 'msgonce:%' AND value < ?",
                         ((today - timedelta(days=7)).isoformat(),))
            conn.commit()
        if n_resv or n_miss or n_slip:
            print(f"[cleanup] ลบจองเก่า {n_resv} + ตัวนับรูปเก่า {n_miss} + สลิปเก่า {n_slip}", flush=True)
    except Exception as e:
        print(f"[cleanup] error: {e}", flush=True)


# ══════════════════════════════════════════════════════════════════════════════
# Daily Report Scheduler (00:30 Asia/Bangkok) — ยิงจากการ ping /health + thread สำรอง (idempotent กันรีสตาร์ท/ส่งซ้ำ)
# ══════════════════════════════════════════════════════════════════════════════

_report_lock = threading.Lock()

def _get_meta(key: str):
    with _db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None

def _set_meta(key: str, value: str):
    with _db() as conn:
        conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        conn.commit()


def _del_meta(key: str):
    with _db() as conn:
        conn.execute("DELETE FROM meta WHERE key=?", (key,))
        conn.commit()


def _already_sent(job: str, date: str, target: str) -> bool:
    """ส่ง job นี้ให้ target นี้ในวันนี้ไปแล้วหรือยัง (กันส่งซ้ำ 'รายกลุ่ม')"""
    return _get_meta(f"sent:{job}:{date}:{target}") == "1"

def _mark_sent(job: str, date: str, target: str):
    _set_meta(f"sent:{job}:{date}:{target}", "1")


# ── กลุ่มที่บอทถูกเตะออก/ส่งไม่ได้ (กันสแปม+กันค้าง retry) — มาร์คเมื่อ LeaveEvent หรือ push เจอ 400 ──
def _group_left(gid: str) -> bool:
    # กลุ่มแผน B (ผูก OA เฉพาะใน OA_ROUTE) = จงใจให้มี OA อยู่ → ไม่ให้มาร์ค 'left' มา suppress การส่งถาวร
    # (กัน trap: เผลอมาร์ค left ตอน setup ยังไม่พร้อม แล้วรายงานเงียบตลอดไป เพราะ push-only ไม่มี event มา self-heal)
    # ถ้าส่งไม่ได้จริงจะ error ทุกครั้ง (เห็นใน log) แต่พอส่งได้ push สำเร็จจะ _clear_group_left ให้เอง
    if gid in _oa_route:
        return False
    return _get_meta(f"left:{gid}") == "1"

def _mark_group_left(gid: str):
    """บอทไม่ได้อยู่ในกลุ่มนี้แล้ว → เลิกส่งรายงาน/สรุปจนกว่าจะกลับเข้ากลุ่ม"""
    _set_meta(f"left:{gid}", "1")
    print(f"[group] mark LEFT {gid} — เลิกส่งจนกว่าจะกลับเข้ากลุ่ม", flush=True)

def _clear_group_left(gid: str):
    """กลับเข้ากลุ่มแล้ว (มีข้อความ/ถูกเชิญใหม่) → ปลดมาร์ค กลับมาส่งปกติ (self-heal)"""
    if _group_left(gid):
        _del_meta(f"left:{gid}")
        print(f"[group] clear LEFT {gid} — กลับมาส่งปกติ", flush=True)

def _is_not_member_error(e: Exception) -> bool:
    """push เจอ 400 'Failed to send messages' = บอทไม่ได้อยู่ในกลุ่มนั้น (ต่างจาก 429/500 ที่เป็นชั่วคราว)"""
    return isinstance(e, LineBotApiError) and getattr(e, "status_code", None) == 400


def _is_content_gone(e: Exception) -> bool:
    """โหลดรูปจาก LINE ไม่ได้เพราะ 'รูปหาย' — 410 'content is gone' (ยกเลิกข้อความ/หมดอายุ) หรือ 404
    คนละเรื่องกับ Gemini quota โดยสิ้นเชิง (พังตั้งแต่ขั้นดาวน์โหลด ยังไม่ถึง Gemini)"""
    return isinstance(e, LineBotApiError) and getattr(e, "status_code", None) in (404, 410)


def _looks_like_gemini_issue(e) -> bool:
    """error นี้น่าจะมาจาก Gemini (rate-limit/quota/overload) — ใช้เลือกข้อความเตือนแอดมินให้ตรงเหตุ"""
    s = str(e).lower()
    return any(k in s for k in ("resource_exhausted", "quota", "rate-limit", "rate_limit",
                                "rate limit", "429", "503", "overload", "gemini"))


def _is_model_overloaded(e) -> bool:
    """503 UNAVAILABLE — **ฝั่ง Google รับไม่ไหวชั่วคราว ไม่ใช่โควตาเราหมด**

    🪤 เคสจริง 23 ก.ย. 26: บอทเตือนว่า 503 'This model is currently experiencing high demand'
      แล้วต่อท้ายว่า *"น่าจะเป็นโควต้า Gemini ฟรีหมดรายวัน → พิจารณาเปิดบิลลิ่ง"*
      → **วินิจฉัยผิด** และถ้าเจ้าของเชื่อก็จะไปเปิดบิลลิ่งทั้งที่ **แก้ไม่ตรงเหตุ เสียเงินฟรี**
    ⚖️ 503 = เซิร์ฟเวอร์ปลายทางล้น (รอแล้วหาย · เปิดบิลลิ่งไม่ช่วย)
       429 = โควตา/rate ของบัญชีเราเอง (เปิดบิลลิ่ง/ขอโควตาเพิ่มถึงจะช่วย)
       สองอันนี้คนละเหตุคนละวิธีแก้ ห้ามรวมเป็นข้อความเดียว"""
    s = str(e).lower()
    return ("503" in s or "unavailable" in s or "overload" in s
            or "high demand" in s or "try again later" in s)


def _is_rate_limited(e) -> bool:
    """429 RESOURCE_EXHAUSTED — โควตา/rate ของบัญชีเราเอง (ตรงนี้แหละที่ 'เปิดบิลลิ่ง' ช่วยได้จริง)
    แยกจาก `_is_gemini_credits_error` (เครดิต prepay หมด = ต้องเติมเงิน) ซึ่งเช็คก่อนหน้านี้แล้ว"""
    s = str(e).lower()
    return ("429" in s or "resource_exhausted" in s
            or "rate limit" in s or "rate-limit" in s or "rate_limit" in s or "quota" in s)


def _is_gemini_credits_error(e) -> bool:
    """429 เพราะ 'เครดิต Gemini (prepay) หมด' — ต้องเติมเงิน ไม่ใช่รอ (ต่างจาก rate-limit ชั่วคราว)
    → ใช้ trigger circuit breaker: หยุดยิง Gemini ชั่วคราว + เตือนเติมด่วน (แทน re-queue ไล่ยิงจนเปลือง)"""
    s = str(e).lower()
    return ("resource_exhausted" in s or "429" in s) and any(
        k in s for k in ("credit", "depleted", "prepay", "billing", "balance", "insufficient"))


def _is_model_gone(e) -> bool:
    """โมเดลที่ตั้งไว้ 'ไม่มีอยู่แล้ว' — ผู้ให้บริการปลดระวาง หรือพิมพ์ชื่อผิด
    ต่างจาก 503/429 ตรงที่ **รอไปก็ไม่หาย** ลองซ้ำมีแต่เสียเวลา ต้องมีคนไปเปลี่ยนชื่อโมเดล
    (เคสจริง 19/08/26: ห้องคอนเทนต์โดน Groq ปลด llama-3.3-70b → ระบบเงียบ 7 วันโดยไม่มีใครรู้)"""
    s = str(e).lower()
    return ("model_not_found" in s
            or ("not found" in s and "model" in s)
            or ("does not exist" in s and "model" in s))


def _is_quota_error(e: Exception) -> bool:
    """push โดนปฏิเสธเพราะเต็มโควต้า push รายเดือน (429 / ข้อความมี monthly/limit/quota)
    ใช้เป็น safety net: ถ้าตัวนับพลาดหรือ OA เต็มก่อนถึง PUSH_FREE_LIMIT → สลับ OA ถัดไปทันที ไม่ให้ตกหล่น"""
    if not isinstance(e, LineBotApiError) or getattr(e, "status_code", None) != 429:
        return False
    msg = (str(getattr(e, "message", "")) + " " + str(getattr(e, "error", "")) + " " + str(e)).lower()
    return ("monthly" in msg) or ("limit" in msg) or ("quota" in msg) or (msg.strip() == " ")  # 429 มักเป็นเต็มโควต้า


def _push_month_key(idx: int) -> str:
    """คีย์นับโควต้า push รายเดือนต่อ OA — reset เองเมื่อขึ้นเดือนใหม่ (คีย์เปลี่ยน)
    OA1='push_count:YYYY-MM', OA2='push_count2:YYYY-MM', ..."""
    mon = datetime.now(TZ).strftime("%Y-%m")
    suffix = "" if idx == 0 else str(idx + 1)
    return f"push_count{suffix}:{mon}"


def _push_count(idx: int) -> int:
    try:
        return int(_get_meta(_push_month_key(idx)) or "0")
    except (TypeError, ValueError):
        return 0

_real_usage_cache = {}   # idx -> (usage, expires_epoch) กันยิง API ถี่
def _line_real_usage(idx: int):
    """ยอด push จริงเดือนนี้จาก LINE (ตรงกับ OA Manager) — บอทนับเองมักต่ำกว่า เพราะ LINE รวมบรอดแคสต์/ข้อความอื่นด้วย"""
    now = time.time()
    hit = _real_usage_cache.get(idx)
    if hit and hit[1] > now:
        return hit[0]
    try:
        val = int(_push_apis[idx].get_message_quota_consumption().total_usage)
    except Exception:
        val = None
    _real_usage_cache[idx] = (val, now + 300)   # cache 5 นาที
    return val


# เพดานโควต้าจริงจาก LINE — ถามตรงดีกว่าเชื่อค่าที่คนตั้งไว้ใน env
# 🔴 เคสที่กันอยู่: ดาวน์เกรด/อัปเกรดแพ็กแล้วลืมแก้ PUSH_FREE_LIMIT
#    → บอทคิดว่ายังมีโควต้าเหลือทั้งที่เต็มแล้ว: ไม่เตือน ไม่มาร์คเต็ม ไม่สลับ OA สำรอง
#      push ล้มเงียบ = รายงาน 00:30 / แจ้งจอง / สรุปหนี้ หายไปเฉยๆ โดยไม่มีใครรู้
#    และค่าเดียวใน env ใช้กับทุก OA ไม่ได้อยู่แล้ว — แต่ละตัวซื้อคนละแพ็กได้
QUOTA_LIMIT_TTL = int(os.environ.get("QUOTA_LIMIT_TTL", "3600"))   # แพ็กไม่ได้เปลี่ยนบ่อย
_UNLIMITED = 10 ** 9          # แพ็กแบบไม่จำกัด (type='none') — ใหญ่พอที่จะไม่มีวันถึง
_quota_limit_cache = {}       # idx -> (limit, expires_epoch)


def _push_limit(idx: int) -> int:
    """เพดาน push ของ OA ตัวนี้ — ถาม LINE ก่อน ถามไม่ได้ค่อยถอยไปใช้ PUSH_FREE_LIMIT จาก env"""
    now = time.time()
    hit = _quota_limit_cache.get(idx)
    if hit and hit[1] > now:
        return hit[0]
    val = None
    try:
        q = _push_apis[idx].get_message_quota()
        if getattr(q, "type", "") == "none":
            val = _UNLIMITED
        else:
            raw = getattr(q, "value", None)
            val = int(raw) if raw is not None else None
    except Exception as e:
        print(f"[quota] ถามเพดานโควต้า OA{idx+1} ไม่ได้: {e} → ใช้ค่าจาก env ({PUSH_FREE_LIMIT})", flush=True)
    if not val or val <= 0:
        # ถามไม่ได้ = อย่าแคชค่า fallback ไว้นาน ไม่งั้นแพ็กเปลี่ยนแล้วยังใช้ค่าผิดอีกชั่วโมง
        val, ttl = PUSH_FREE_LIMIT, 300
    else:
        ttl = QUOTA_LIMIT_TTL
    _quota_limit_cache[idx] = (val, now + ttl)
    return val


# แคชจำนวนสมาชิกกลุ่ม/ห้อง — LINE นับ 'push เข้ากลุ่ม 1 ครั้ง' = จำนวนสมาชิก (ไม่ใช่ 1)
# จึงต้องรู้จำนวนสมาชิกเพื่อให้ตัวนับโควต้าตรงกับที่ LINE คิดจริง (เดิมนับเป็น 'จำนวน bubble' → ต่ำกว่าจริงมาก)
_member_count_cache = {}     # id -> (count, expires_epoch); กันยิง API ถี่ทุก push
MEMBER_COUNT_TTL = int(os.environ.get("MEMBER_COUNT_TTL", "3600"))

def _recipient_count(to, api=None) -> int:
    """จำนวน 'ผู้รับจริง' ของปลายทาง push = ที่ LINE ใช้คิดโควต้า
    - user (Uxxx) = 1
    - group (Cxxx) / room (Rxxx) = จำนวนสมาชิก (แคช MEMBER_COUNT_TTL วิ กันยิง API ถี่)
    ⚠️ ต้องนับด้วย OA ที่ 'จะส่งจริง' (api) — OA อื่นไม่ได้อยู่ในกลุ่มนั้น get_members_count จะ error → นับเป็น 1 ผิด
    LINE: push เข้ากลุ่ม 1 ครั้ง (กี่ bubble ก็ตาม) นับ = จำนวนสมาชิก | reply ฟรี ไม่นับเลย"""
    if not isinstance(to, str) or not to or to[0] not in ("C", "R"):
        return 1
    now = time.time()
    hit = _member_count_cache.get(to)
    if hit and hit[1] > now:
        return hit[0]
    api = api or line_bot_api
    try:
        cnt = int(api.get_group_members_count(to) if to[0] == "C"
                  else api.get_room_members_count(to))
        cnt = max(1, cnt)
    except Exception as e:
        # นับไม่ได้ (เน็ต/บอทออกจากกลุ่ม) → ใช้ค่าที่แคชไว้ ไม่งั้น 1 (อย่างน้อยไม่พัง/ไม่บล็อกการส่ง)
        print(f"[push] นับสมาชิก {to} ไม่ได้: {e}", flush=True)
        cnt = hit[0] if hit else 1
    _member_count_cache[to] = (cnt, now + MEMBER_COUNT_TTL)
    return cnt


def _push_warn_key(idx: int = 0) -> str:
    """คีย์ 'OA นี้เตือนใกล้เต็มแล้วเดือนนี้' (แยกราย OA) — reset เองขึ้นเดือนใหม่ (คีย์เปลี่ยน)"""
    suffix = "" if idx == 0 else str(idx + 1)
    return f"push_warned{suffix}:{datetime.now(TZ).strftime('%Y-%m')}"


def _notify_push_near_limit(idx: int, cnt: int):
    """เตือนเจ้าของครั้งเดียว/เดือน เมื่อ OA (ที่ไม่มีตัวสำรองต่อ) push ใกล้เต็มโควต้าฟรี
    สัญญาณ 'push ไม่พอแล้ว' → ถึงเวลาลด push หรือแยกกลุ่มไปอีก OA ก่อนข้อความตกหล่น"""
    if not ADMIN_USER_ID:
        return
    try:
        _push(ADMIN_USER_ID, TextSendMessage(
            text=(f"⚠️ push OA{idx+1} เดือนนี้ใช้ไป {cnt}/{_push_limit(idx)} ข้อความ (ใกล้เต็มโควต้า)\n"
                  "OA นี้ใกล้ตันแล้ว — ถ้าเต็ม ข้อความที่บอทเด้งเอง (รายงาน/ตื๊อจอง) ของกลุ่มที่ผูกกับ OA นี้จะตกหล่น\n"
                  "แก้: ลด push ที่ไม่จำเป็น หรือย้าย/แยกกลุ่มไปอีก OA\n"
                  "พิมพ์ 'โควต้า' ในกลุ่มเพื่อดูรายละเอียด")))
    except Exception as e:
        print(f"[push-warn] เตือนเจ้าของไม่สำเร็จ: {e}", flush=True)


def _push(to, messages):
    """ส่ง push โดยเลือก OA ตาม 'กลุ่ม→OA' (OA_ROUTE) — LINE ให้ OA อยู่กลุ่มละตัว จึงไม่มี failover สลับในกลุ่มเดียว
    - ปลายทางที่แมปใน OA_ROUTE → OA ตัวนั้น; ปลายทางอื่น → OA1 (เอด) เสมอ
    - ส่งสำเร็จ → นับ +จำนวนผู้รับจริง (push เข้ากลุ่ม = จำนวนสมาชิก ตามที่ LINE คิดโควต้า) ให้ OA ตัวนั้น
    - error (เช่น 400 not-member / 429) → re-raise ให้ call site เดิมจัดการ (mark left / นับ fail) เหมือนเดิม
    - OA แตะเกณฑ์เตือน → เตือนเจ้าของครั้งเดียว/เดือน/OA (นอก lock กัน deadlock)
    หมายเหตุ: reply_message ยังใช้ OA1 ตรงๆ (ฟรี ไม่ผ่านฟังก์ชันนี้)"""
    n = len(_push_apis)
    # LINE ให้ OA อยู่กลุ่มละตัว → OA2/3/4 ไม่เคยอยู่ร่วมกลุ่มกับเอด → "failover สลับ OA ในกลุ่มเดียว" ทำไม่ได้เลย
    #   - ปลายทางที่แมปใน OA_ROUTE → ส่งผ่าน OA ตัวนั้นตัวเดียว
    #   - ปลายทางอื่นทั้งหมด (DM แอดมิน / กลุ่มที่มีแต่เอด เช่นกลุ่มหนี้) → OA1 (เอด) เสมอ ไม่ cascade
    #     ⚠️ เดิม cascade ไป OA ถัดไปเมื่อเอดครบโควต้า — พอเพิ่ม token OA2 แต่มันไม่ได้อยู่ในกลุ่มนั้น → push ล้ม 'not member'
    # เผลอส่ง str มา (เกิดจริง 20/08/26: คำสั่ง 'กู้สลิป' ส่งข้อความเปล่าเข้ามา → SDK พังเงียบ
    # ผู้ใช้รอผลลัพธ์ที่ไม่มีวันมา) → ห่อให้เองแทนที่จะระเบิด
    if isinstance(messages, str):
        messages = TextSendMessage(text=messages)
    route = _oa_route.get(to) if isinstance(to, str) else None
    candidates = [i for i in route if i < n] if route else [0]   # ลิสต์ OA (หลายตัว = สลับอัตโนมัติเมื่อเต็ม)
    if not candidates:
        candidates = [0]
    # LINE นับ push เข้ากลุ่ม = จำนวนสมาชิก — นับด้วย OA ที่จะส่งจริง (candidates[0]) ไม่งั้น OA อื่นนับกลุ่มไม่ได้ = นับผิดเป็น 1
    inc = _recipient_count(to, _push_apis[candidates[0]])
    last = candidates[-1]
    warn_idx = warn_at = None
    with _push_lock:
        last_err = None
        sent = False
        for idx in candidates:
            try:
                _push_apis[idx].push_message(to, messages)
                new_cnt = _push_count(idx) + inc
                _set_meta(_push_month_key(idx), str(new_cnt))
                if isinstance(to, str) and to[:1] in ("C", "R"):
                    _clear_group_left(to)   # push สำเร็จ = ยังอยู่ในกลุ่ม → ปลดมาร์ค left ถ้าเคยถูกมาร์คพลาด (self-heal)
                if idx != candidates[0]:
                    print(f"[push] ส่งผ่าน OA{idx+1} (OA ก่อนหน้าเต็มโควต้า) → {to}", flush=True)
                # เตือนเมื่อ OA 'ตัวท้ายสุดที่ยังลองได้' ใกล้เต็ม (ไม่มีตัวสำรองต่อ) — มาร์คใน lock กันส่งซ้ำ, ส่งจริงนอก lock
                _warn_at = max(1, int(_push_limit(idx) * PUSH_WARN_RATIO))   # เพดานจริงของ OA ตัวนี้
                if idx == last and new_cnt >= _warn_at and _get_meta(_push_warn_key(idx)) != "1":
                    _set_meta(_push_warn_key(idx), "1")
                    warn_idx, warn_at = idx, new_cnt
                sent = True
                break
            except Exception as e:
                last_err = e
                # สลับ OA ถัดไปเมื่อ: เต็มโควต้า (429) หรือส่งไม่ได้ (400 เช่น OA ไม่ได้อยู่ในกลุ่ม) — ถ้ายังมีตัวสำรอง
                if idx != last and isinstance(e, LineBotApiError) and getattr(e, "status_code", None) in (400, 429):
                    if _is_quota_error(e):
                        _set_meta(_push_month_key(idx), str(_push_limit(idx)))  # มาร์คเต็ม กันเลือกซ้ำเดือนนี้
                    print(f"[push] OA{idx+1} ส่งไม่ได้ ({getattr(e,'status_code','?')}) → ลอง OA ถัดไป", flush=True)
                    continue
                raise
        if not sent and last_err:   # ตัวท้ายสุดก็ยังเจอ quota error → re-raise ให้ call site รู้ว่าส่งไม่ได้
            raise last_err
    if warn_at is not None:   # ส่งเตือนนอก _push_lock (เพราะ _notify → _push วนกลับมา acquire lock อีก)
        _notify_push_near_limit(warn_idx, warn_at)


def _report_off(gid: str) -> bool:
    """กลุ่มนี้สั่ง 'ปิดรายงาน' ไว้ไหม — ยังเช็คสลิปปกติ แต่ไม่ส่งรายงานสรุปประจำวัน (00:30)"""
    return _get_meta(f"noreport:{gid}") == "1"


def _report_dest(group_id: str) -> str:
    """ปลายทางจริงของรายงานกลุ่มนี้ — ถ้าตั้ง REPORT_REDIRECT ไว้ ให้ส่งไปกลุ่มปลายทางแทนกลุ่มต้นทาง"""
    return REPORT_REDIRECT.get(group_id, group_id)


def _report_targets() -> list:
    """กลุ่มที่ต้องได้รายงานสรุป 00:30 — จากตาราง `groups` (กลุ่มที่เคยมีสลิป/บิลเข้ามา)
    ข้ามกลุ่มที่บอทถูกเตะออก (`_group_left`) / สั่งเมิน (IGNORE_GROUPS) / ปิดรายงาน / ปิดสลิป
    / กลุ่มบัญชีเจ้าหนี้ (มีสรุปหนี้ของตัวเองอยู่แล้ว) — กันค้าง retry/สแปม

    🪤 เคสจริง §3.16: **บรรทัด "สัญญาณชีพคอนเทนต์" ไม่เคยโผล่เลยตั้งแต่ทำมา (7 ก.ย.)**
      ตอนแรกเดาว่า env ตั้งไม่ครบ — **เดาผิด** เจ้าของเปิด Render ให้ดู 17 ก.ย. แล้วเห็นว่าตั้งครบทั้ง
      `CONTENT_HEARTBEAT_GROUP` และ `CONTENT_HEARTBEAT_URL`
      ต้นเหตุจริงอยู่ที่ดีไซน์: สัญญาณชีพ **อาศัย "รายงานของกลุ่มนั้น" เป็นพาหนะ**
      (`build_daily_report` ต่อท้ายเมื่อ `group_id == CONTENT_HEARTBEAT_GROUP`)
      แต่ห้องคอนเทนต์ **ไม่เคยส่งสลิป** → ไม่มีแถวในตาราง `groups` → ไม่เคยเป็นเป้ารายงาน
      → พาหนะไม่มีอยู่จริง = ฟีเจอร์เงียบสนิทมา 10 วันโดยไม่มี log บอกอะไรเลย
    📌 บทเรียน: ฟีเจอร์ที่เกาะพาหนะของคนอื่น ต้องเช็คว่า "พาหนะนั้นวิ่งจริงไหม" ไม่ใช่แค่ตั้งค่าครบ"""
    with _db() as conn:
        group_ids = [r["group_id"] for r in conn.execute("SELECT group_id FROM groups").fetchall()]
    targets = [g for g in group_ids
               if _slip_enabled(g) and not _group_left(g)
               and g not in IGNORE_GROUPS and g not in PAYABLE_GROUPS
               and not _report_off(g)]
    # กลุ่มสัญญาณชีพต้องได้รายงานเสมอ แม้ไม่มีสลิปในกลุ่มนั้นสักใบ
    # (`build_daily_report` มีขา "ไม่มีสลิป" ที่ยังต่อบรรทัดสัญญาณชีพให้อยู่แล้ว)
    _hb = CONTENT_HEARTBEAT_GROUP
    if _hb and CONTENT_HEARTBEAT_URL and _hb not in targets:
        _why = ("บอทถูกเตะออกจากกลุ่ม" if _group_left(_hb) else
                "อยู่ใน IGNORE_GROUPS" if _hb in IGNORE_GROUPS else
                "สั่งปิดรายงานไว้" if _report_off(_hb) else
                "สั่งปิดสลิปไว้" if not _slip_enabled(_hb) else None)
        if _why:
            # ด่านที่ตัดออกต้องบอกเหตุ (บทเรียน §3.26) ไม่งั้นเงียบแบบเดิมอีกรอบ
            print(f"[heartbeat] ⚠️ กลุ่ม {_hb[:10]}… ไม่ได้รับรายงาน ({_why}) → สัญญาณชีพไม่ออก", flush=True)
        else:
            targets.append(_hb)
            print(f"[heartbeat] กลุ่ม {_hb[:10]}… ไม่เคยมีสลิปเข้า (ไม่มีในตาราง groups) "
                  f"→ เพิ่มเข้าเป้ารายงานเอง เพื่อให้สัญญาณชีพมีพาหนะ", flush=True)
    return targets


def maybe_send_daily_report():
    """ส่งรายงานสรุป 'ของเมื่อวาน' เมื่อเลย 00:30 เวลาไทย วันละครั้ง
    เรียกได้บ่อย (จากทุก /health ping + thread สำรอง) — กันส่งซ้ำด้วย last_report_date + lock จึงทนรีสตาร์ท/หลาย thread
    สำคัญ: มาร์ค last_report_date *หลังส่งสำเร็จ* เท่านั้น ถ้า push พลาด (quota/เน็ต) จะ retry รอบ ping ถัดไปแทนที่จะเงียบทั้งวัน"""
    now = datetime.now(TZ)
    if (now.hour, now.minute) < (REPORT_HOUR, REPORT_MIN):
        return
    today = now.date().isoformat()
    # ถือ lock ตลอดการส่ง เพื่อกันสอง thread ผ่านเช็ค "ยังไม่ส่ง" พร้อมกันแล้วส่งซ้ำ (ping ถี่ ๆ)
    with _report_lock:
        if _get_meta("last_report_date") == today:
            return
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        targets = _report_targets()
        print(f"[report] trigger {today} → ส่งรายงานวันที่ {yesterday} ให้ {len(targets)} กลุ่ม", flush=True)
        failed = 0
        # idempotent รายกลุ่ม: กลุ่มที่ส่งสำเร็จแล้ววันนี้จะไม่ส่งซ้ำ แม้กลุ่มอื่นพลาดแล้วต้อง retry
        for group_id in targets:
            if _already_sent("report", today, group_id):
                continue
            dest = _report_dest(group_id)   # อาจ redirect ไปกลุ่มอื่น (เนื้อหายังเป็นของ group_id)
            if _group_left(dest) or dest in IGNORE_GROUPS:
                continue
            try:
                # ก่อนสรุป: ย้อนอ่าน 'รูปที่พลาด' ของเมื่อวานอีกรอบ จะได้ไม่ต้องมานั่งไล่หาเองว่าใบไหนหาย
                # (พังตรงนี้ต้องไม่ทำให้รายงานไม่ออก — รายงานสำคัญกว่าการกู้)
                if REPORT_RECOVER_MAX > 0:
                    try:
                        _rc = recover_missed_slips(group_id, yesterday, limit=REPORT_RECOVER_MAX)
                        if _rc.startswith("🔁") and "กู้เข้าระบบแล้ว" in _rc:
                            _push(dest, TextSendMessage(text=_rc))
                    except Exception as _e:
                        print(f"[recover] ข้ามการกู้ก่อนรายงาน group={group_id}: {str(_e)[:120]}", flush=True)
                _push(dest, TextSendMessage(text=build_daily_report(group_id, yesterday)))
                _mark_sent("report", today, group_id)
                print(f"[report] sent OK → {dest}" + (f" (redirect จาก {group_id})" if dest != group_id else ""), flush=True)
            except Exception as e:
                if _is_not_member_error(e):
                    _mark_group_left(dest)   # บอทไม่ได้อยู่ในกลุ่มปลายทางแล้ว → เลิก retry (ไม่นับเป็น fail)
                else:
                    failed += 1
                print(f"[report] push FAILED {dest}: {e}", flush=True)
        # หมายเหตุ: สรุปจองแยกไปที่ maybe_send_resv_summary แล้ว (จองล่วงหน้าถึงวันงาน 11:00 / จองในวัน 16:00)
        # มาร์คว่า 'ส่งครบแล้ว' เฉพาะเมื่อไม่มีอันไหนล้มเหลว — ถ้ามี fail ปล่อยไว้ให้ ping รอบหน้า retry
        if failed == 0:
            _set_meta("last_report_date", today)
            _cleanup_old_data()          # ลบข้อมูลเก่าวันละครั้ง กัน DB บวม
            print(f"[report] done {today}", flush=True)
        else:
            print(f"[report] {failed} กลุ่มส่งไม่สำเร็จ — จะ retry รอบ ping ถัดไป (~5 นาที)", flush=True)


def maybe_send_resv_summary():
    """ส่งรายงานจองอัตโนมัติ 2 รอบ/วัน (idempotent แยกรอบ):
      • รอบเช้า RESV_ADVANCE_SUMMARY_HOUR (ดีฟอลต์ 11:00) → 'จองล่วงหน้าที่ถึงวันงานวันนี้'
        (จองมาก่อนหน้า วันงานคือวันนี้ — โผล่เฉพาะวันงาน ไม่โผล่ทุกวันตั้งแต่จอง)
      • รอบบ่าย RESV_TODAY_SUMMARY_HOUR   (ดีฟอลต์ 16:00) → 'จองในวัน' (จองวันนี้เพื่อวันนี้)
    แต่ละรอบส่งครั้งเดียว/วันในกรอบ [ชม., +3); วันไหนไม่มีจอง = ไม่ส่ง (ประหยัด push)"""
    now = datetime.now(TZ)
    _maybe_send_resv_slot(
        now, RESV_ADVANCE_SUMMARY_HOUR, "resv_adv_summary",
        lambda h: build_resv_summary(None, f"📅 จองล่วงหน้าวันนี้ ({h:02d}:00)", date_mode="advance_arrived", skip_if_empty=True))
    _maybe_send_resv_slot(
        now, RESV_TODAY_SUMMARY_HOUR, "resv_today_summary",
        # รอบบ่าย: สรุป 'จองทั้งหมดของวันนี้' (ล่วงหน้าที่ถึงวันงาน + จองในวัน รวมที่ยังไม่ยืนยัน) — date_mode ดีฟอลต์
        # ไม่มีจอง = ไม่ส่ง (ประหยัด push) · จองที่ยังไม่กดยืนยันก็ขึ้น (ติดป้าย '⚠️ ยังไม่ยืนยัน' ใน _resv_line)
        lambda h: build_resv_summary(None, f"📋 สรุปจองโต๊ะวันนี้ ({h:02d}:00)", skip_if_empty=True))


def _maybe_send_resv_slot(now, start_hour, job, build_text):
    """ส่งรายงานจองรอบหนึ่ง(idempotent/วัน) เข้ากลุ่ม staff กลุ่มเดียว ในกรอบ [start_hour, +3 ชม.)
    build_text(start_hour) → ข้อความ (None = ไม่มีจอง ไม่ส่ง); เลยกรอบ = ข้ามวันนี้ (กันส่งผิดเวลา)"""
    hm  = (now.hour, now.minute)
    end_hour = min(start_hour + 3, 24)   # กรอบส่ง 3 ชม. (ไม่ข้ามเที่ยงคืน)
    if hm < (start_hour, 0):
        return
    today = now.date().isoformat()
    meta_key = f"last_{job}_date"
    with _report_lock:
        if _get_meta(meta_key) == today:
            return
        if hm >= (end_hour, 0):
            # เลยกรอบเวลาส่งแล้ว (เช่น บอทเพิ่งตื่น/deploy หลังกรอบ) → มาร์คข้ามวันนี้ ไม่ส่งผิดเวลา
            _set_meta(meta_key, today)
            print(f"[{job}] เลย {end_hour}:00 แล้ว ข้ามวันนี้ (พรุ่งนี้ส่ง {start_hour}:00)", flush=True)
            return
        # สรุปจอง (ทั้งรอบล่วงหน้า-ถึงวันงาน + รอบจองในวัน) ส่งเข้ากลุ่ม staff กลุ่มเดียว
        # ข้ามถ้าบอทถูกเตะออก (_group_left) / สั่งเมิน (IGNORE_GROUPS) — กันค้าง retry/สแปม
        targets = list(dict.fromkeys(
            [t for t in [STAFF_GROUP_ID]
             if t and not _group_left(t) and t not in IGNORE_GROUPS]))
        if not targets:
            _set_meta(meta_key, today)
            return
        text = build_text(start_hour)
        if text is None:
            _set_meta(meta_key, today)
            print(f"[{job}] วันนี้ไม่มีจอง — ไม่ส่ง (ประหยัด)", flush=True)
            return
        failed = 0
        # idempotent รายกลุ่ม: กลุ่มที่ส่งสำเร็จแล้ววันนี้จะไม่ส่งซ้ำ แม้กลุ่มอื่นพลาดแล้วต้อง retry
        for g in targets:
            if _already_sent(job, today, g):
                continue
            # สรุปจอง 'ไม่ใช้ REPORT_REDIRECT' — ส่งไปกลุ่มของมันเอง (สลิป/บาร์น้ำ) ให้จองสรุปอยู่กลุ่มเดิม
            # (ต่างจากรายงานสลิป 00:30 ที่ redirect เข้า management ได้)
            dest = g
            if _group_left(dest) or dest in IGNORE_GROUPS:
                continue
            try:
                _push(dest, TextSendMessage(text=text))
                _mark_sent(job, today, g)
                print(f"[{job}] sent → {dest}", flush=True)
            except Exception as e:
                if _is_not_member_error(e):
                    _mark_group_left(dest)
                else:
                    failed += 1
                print(f"[{job}] FAILED {dest}: {e}", flush=True)
        if failed == 0:
            _set_meta(meta_key, today)
            print(f"[{job}] done {today}", flush=True)
        else:
            print(f"[{job}] {failed} กลุ่มส่งไม่สำเร็จ — retry รอบหน้า", flush=True)


def maybe_send_payable_summary():
    """[ปิดการใช้งาน] เดิมส่งสรุปหนี้รายวันตอนตี1 — เปลี่ยนเป็น 'เด้งสรุปทุกครั้งที่มีการจ่าย' แทน
    (ดู _payable_push_summary ใน payment branch) จึงไม่ส่งอัตโนมัติตามเวลาแล้ว"""
    return
    if not PAYABLE_GROUPS:
        return
    now = datetime.now(TZ)
    if now.hour < PAYABLE_SUMMARY_HOUR:
        return
    today = now.date().isoformat()
    with _report_lock:
        if _get_meta("last_payable_summary_date") == today:
            return
        failed = 0
        seen_acct = set()   # ส่งสรุปรายวันครั้งเดียวต่อบัญชี → กระจายให้กลุ่มผู้รับ (mirror: 2 กลุ่ม)
        for g in PAYABLE_GROUPS:
            acct = _payable_account_key(g)
            if acct in seen_acct:
                continue
            seen_acct.add(acct)
            for grp, with_total in _payable_report_recipients(acct):
                if _group_left(grp) or grp in IGNORE_GROUPS:
                    continue
                if _already_sent("payable_summary", today, grp):   # idempotent รายกลุ่มผู้รับ
                    continue
                try:
                    _push(grp, TextSendMessage(text=build_payable_ledger(acct, with_total)))
                    _mark_sent("payable_summary", today, grp)
                    print(f"[payable-summary] sent → {grp} (acct {acct}, total={with_total})", flush=True)
                except Exception as e:
                    if _is_not_member_error(e):
                        _mark_group_left(grp)
                    else:
                        failed += 1
                    print(f"[payable-summary] FAILED {grp}: {e}", flush=True)
        if failed == 0:
            _set_meta("last_payable_summary_date", today)
            print(f"[payable-summary] done {today}", flush=True)
        else:
            print(f"[payable-summary] {failed} กลุ่มส่งไม่สำเร็จ — retry รอบหน้า", flush=True)


# ══════════════════════════════════════════════════════════════════════════════
# เช็คสลิปพร้อมเพย์รายบิล (Easy POS ↔ สลิปในบอท) — บอกว่าบิลพร้อมเพย์ใบไหนยังไม่มีสลิป ให้พนักงานตาม
# ทำไม: ธ.ค. 69 ยอดสลิปต่ำกว่าพร้อมเพย์ของ Easy POS ทุกวัน (18–77%) · ยอดรวมบอกไม่ได้ว่าใบไหนหาย
# ตรรกะจับคู่อยู่ที่ slip_match.py (โค้ดล้วน มีเทส) · ตรงนี้แค่ดึงข้อมูล + ส่ง
# ══════════════════════════════════════════════════════════════════════════════
# กลุ่มที่ให้ส่งรายงานอัตโนมัติ — ตั้งได้ 2 ทาง: พิมพ์ 'เปิดเช็คสลิปอัตโนมัติ' ในกลุ่มนั้น (ชนะ env) หรือ env นี้
# ไม่ตั้งทั้งคู่ = ไม่ส่งเอง (คำสั่ง 'เช็คสลิป' ในกลุ่มยังใช้ได้เสมอ)
SLIP_CHECK_GROUP = os.environ.get("SLIP_CHECK_GROUP", "").strip()
SLIP_CHECK_HOUR = int(os.environ.get("SLIP_CHECK_HOUR", "11"))   # ส่งของ 'เมื่อคืน' กี่โมง (กรอบ 3 ชม.)
_easypos_fetch = None


def _is_promptpay(method) -> bool:
    m = str(method or "").lower()
    return "prom" in m or "พร้อมเพย์" in m or "โอน" in m


def _easypos_pp_bills(biz: str):
    """บิล Easy POS ของวันทำการ biz ที่มีส่วนจ่ายพร้อมเพย์ (ตาราง easypos_sale ในฐาน POS)"""
    global _easypos_fetch
    url = os.environ.get("POS_DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("ยังไม่ได้ตั้ง POS_DATABASE_URL — ดึงบิล Easy POS ไม่ได้")
    if _easypos_fetch is None:
        import psycopg2
        from mcp_pos import pg_easypos
        _easypos_fetch = pg_easypos(url, psycopg2)
    out = []
    for r in _easypos_fetch(biz, biz):
        pays = [p for p in (r.get("payments") or []) if p.get("active") is not False]
        pp = sum(float(p.get("amount") or 0) for p in pays if _is_promptpay(p.get("method")))
        if pp > 0:
            out.append({"no": r.get("sale_num"), "time": str(r.get("sale_time") or ""),
                        "table": r.get("table_name"), "pp": pp, "net": float(r.get("total") or 0)})
    return out


def _slips_for_biz(biz: str):
    """สลิปที่ไม่ถูกตีตก (ทุกบัญชีของร้าน) ที่เป็นของวันทำการ biz — รวมใบที่โอนหลังเที่ยงคืนก่อนตี 3"""
    import slip_match
    nxt = (date.fromisoformat(biz) + timedelta(days=1)).isoformat()
    groups = _slip_allow() or SLIP_GROUPS
    where, params = "slip_date IN (?,?) AND verdict != 'FAIL'", [biz, nxt]
    if groups:
        where += " AND group_id IN (%s)" % ",".join("?" * len(groups))
        params += list(groups)
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(
            f"SELECT slip_date, slip_datetime, amount, sender, account_label FROM slips WHERE {where}",
            tuple(params)).fetchall()]
    out = []
    for r in rows:
        if slip_match.slip_biz_day(r["slip_date"], r["slip_datetime"]) != biz:
            continue
        out.append({"time": slip_match.slip_time(r["slip_date"], r["slip_datetime"]),
                    "amount": float(r["amount"] or 0), "account": r.get("account_label"), "sender": r.get("sender")})
    return out


def build_slip_check(biz: str) -> str:
    import slip_match
    return slip_match.build_report(biz, slip_match.match(_easypos_pp_bills(biz), _slips_for_biz(biz)))


def _slip_check_default_day() -> str:
    import slip_match
    return slip_match.default_day(datetime.now(TZ))


def maybe_send_slip_check():
    """ส่งรายงานบิลพร้อมเพย์ที่ไม่มีสลิปของ 'เมื่อคืน' วันละครั้ง ในกรอบ [SLIP_CHECK_HOUR, +3 ชม.)
    ดึงข้อมูลพัง = ส่งข้อความบอกว่าเช็คไม่ได้ (ห้ามเงียบ — เงียบหน้าตาเหมือน 'ครบทุกบิล')
    push พลาด = ไม่มาร์ค → ping รอบหน้าลองใหม่"""
    target = _get_meta("slip_check_group") or SLIP_CHECK_GROUP
    if not target or target == "off":
        return
    now = datetime.now(TZ)
    if not (SLIP_CHECK_HOUR <= now.hour < min(SLIP_CHECK_HOUR + 3, 24)):
        return
    today = now.date().isoformat()
    with _report_lock:
        if _get_meta("last_slip_check_date") == today:
            return
        biz = (now.date() - timedelta(days=1)).isoformat()
        try:
            text = build_slip_check(biz)
        except Exception as e:
            text = f"⚠️ เช็คสลิปพร้อมเพย์ {biz} ไม่สำเร็จ: {str(e)[:200]}\nลองพิมพ์ 'เช็คสลิป {biz}' อีกครั้งภายหลัง"
            print(f"[slip-check] build FAILED {biz}: {e}", flush=True)
        try:
            _push(target, TextSendMessage(text=text))
            _set_meta("last_slip_check_date", today)
            print(f"[slip-check] sent {biz} → {target}", flush=True)
        except Exception as e:
            print(f"[slip-check] push FAILED: {e} — retry รอบ ping ถัดไป", flush=True)


def _report_backup_loop():
    """thread สำรอง — เผื่อ UptimeRobot ไม่ ping; เช็คทุก ~5 นาที"""
    while True:
        if _in_deep_quiet() and not _is_report_window():
            time.sleep(1800)   # เงียบลึก → ไม่มีรายงานตามเวลา หยุดเช็ค ปล่อย Neon หลับ
            continue
        time.sleep(300)
        try:
            _check_memory()           # เฝ้า memory ทุก ~5 นาที → เตือนแอดมินถ้าใกล้ลิมิต
            maybe_send_resv_summary()
            maybe_send_slip_check()
            maybe_send_daily_report()
            maybe_send_payable_summary()
            maybe_send_inbound_canary()
            _payable_flush_all_pending()
        except Exception as e:
            print(f"[report] backup loop error: {e}", flush=True)


threading.Thread(target=_report_backup_loop, daemon=True).start()


# ══════════════════════════════════════════════════════════════════════════════
# Table Reservation Alerts (แจ้งเตือนจองโต๊ะ)
# ══════════════════════════════════════════════════════════════════════════════

# คำที่เป็นไปได้ว่าเกี่ยวกับการจอง (เกตเบื้องต้นแบบประหยัด ก่อนส่งให้ AI ตัดสินจริง)
_RESV_HINTS = ("จอง", "โต๊ะ", "table", "reserve", "booking", "ลูกค้า")
# 'ลูกค้า' เป็นคำใบ้ที่อ่อนมาก — ในกลุ่มพนักงานพูดถึงลูกค้าทั้งวันโดยไม่เกี่ยวกับการจอง
_RESV_WEAK_HINTS = ("ลูกค้า",)
# เรื่องเงิน/ขายของ ไม่ใช่การจองโต๊ะ — ใช้ตัดเฉพาะข้อความที่ 'ไม่มีคำว่าจอง/โต๊ะ' เท่านั้น
# เคสจริง 22/08/26 กลุ่ม Staff 00:03: 'ลูกค้าบอกให้มาด้วยจ่ายให้ลูกค้า 2 คน น้องกับพี่แตงโม2คน เป็น4'
#   → คำใบ้ติดที่ 'ลูกค้า' + เห็น '2 คน' → AI ตีเป็นจอง 4 ท่านของ 'พี่แตงโม' แล้วถามหาเวลา/โซน
_RESV_NOT_BOOKING = ("ขาย", "จ่ายให้", "โอนให้", "ค่าเช่า", "เก็บเงิน", "ค้างชำระ", "ทอนเงิน")
# บอทถามข้อมูลจองที่ขาดไปแล้วกี่นาที ยังถือว่าข้อความถัดไปในกลุ่มนั้นคือ 'การพิมพ์จองใหม่'
# ร่างจอง (บอทถามข้อมูลที่ขาดแล้วรอคำตอบ) อยู่ได้นานแค่ไหน
# เคสจริง 23/08/26 กลุ่ม Sound & Pro: บอทถาม 19:22 → พนักงานตอบ 21:12 (ห่าง 1 ชม. 50 นาที)
#   ร่างหมดอายุไปแล้ว คำตอบ 'เวลา 19.00 โซน A4' เลยลอยเดี่ยวๆ ไม่มีชื่อ/จำนวน/วัน → จองหลุด
#   หน้าร้านตอบตอนว่าง 15 นาทีสั้นเกินจริงมาก
# ยืดได้ปลอดภัยขึ้นแล้วเพราะมีตัวกันสองชั้น: ข้อความที่ไม่ใช่คำตอบไม่ยิง AI (_resv_not_an_answer)
#   และคำถามเดิมเป๊ะไม่ถามซ้ำ (last_ask)
RESV_FOLLOWUP_MIN = int(os.environ.get("RESV_FOLLOWUP_MIN", "180"))

RESV_FOLLOWUP_MAX_ROUNDS = int(os.environ.get("RESV_FOLLOWUP_MAX_ROUNDS", "3"))

# สัญญาณว่า "ข้อความนี้หน้าตาเป็นการจอง" แม้ไม่มีคำว่าจอง
# เคสจริง 20/08/26: 'คุณยานา จำนวน 12 คน เวลา 08xxxxxxxx โซน A2-3-4 วันที่ 20/8/69' → บอทเงียบสนิท
#   เพราะด่านคำใบ้ต้องมีคำว่า จอง/โต๊ะ/ลูกค้า · พนักงานต้องพิมพ์ใหม่ใส่คำว่า 'จองให้' ถึงจะติด
# ใช้ 'นับสัญญาณ' แทนการเพิ่มคำใบ้เดี่ยวๆ เพราะคำอย่าง 'คน' โผล่ในแชททั่วไปตลอด
#   → เจอ 2 สัญญาณขึ้นไปค่อยเรียก AI (คุมค่าใช้จ่าย + ไม่ตอบมั่วในบทสนทนาปกติ)
# หมายเหตุ: 1 บรรทัด = 1 "เรื่อง" (จำนวนคน / โซน / เวลา / วันที่) — ห้ามแยกบรรทัดใหม่ให้เรื่องเดิม
# ไม่งั้นข้อความที่พูดเรื่องเดียวจะนับได้ 2 สัญญาณ แล้วผ่านด่านไปเรียก AI ทั้งที่ไม่ใช่การจอง
_RESV_SIGNALS = (
    # 🪤 จำนวนคน — ของเดิมคือ r"\d+\s*(?:คน|ท่าน|ที่)\b" ซึ่ง \b **ใช้กับภาษาไทยไม่ได้**
    #   เคสจริง 7 ต.ค. 69 กลุ่ม Staff 18:14: บอทถาม "กี่ท่านครับ?" พนักงานตอบ "10ท่านค่ะ บอดดด"
    #   → บอทเงียบสนิท ไม่ตอบ ไม่บันทึก จองของพรุ่งนี้ (8/10) 10 ที่ ค้างเป็นร่างเปล่า
    #   เหตุ: 'ท่าน' กับ 'ค่ะ' เป็นอักษรไทยทั้งคู่ = ไม่มีรอยต่อให้ \b → ไม่แมตช์
    #   → _resv_signal_hits = 0 → _resv_not_an_answer ตัดทิ้งเงียบ (ไม่มีใครรู้ว่าจองหาย)
    #   ที่แย่กว่า: "4 คนครับ" ซึ่งเป็นวิธีพิมพ์ที่พบบ่อยที่สุด ก็ได้ 0 สัญญาณเหมือนกัน
    _PEOPLE_COUNT,
    # โซน/โต๊ะ — รวม "รหัสโต๊ะลอยๆ" (b10 / A11 / A2) เพราะพนักงานร้านนี้ไม่เคยพิมพ์คำว่าโต๊ะ
    # lookbehind กันไปจับคำอังกฤษที่ลงท้ายด้วยเลข (COVID19) และเลขที่ตามด้วยตัวอักษร
    r"โซน\s*\S+|โต๊ะ\s*\S+|(?<![A-Za-z\u0E00-\u0E7F\d])[A-Za-z]\s?\d{1,2}(?![\d.])",
    # เวลา — รวมแบบพูดที่ไม่มีเลขนำหน้า ("มาทุ่ม" = 1 ทุ่ม) · กัน "ทุ่มเท"
    # + เวลาแบบบอกช่วง ('เย็นนี้' / 'ตอนบ่าย') อยู่ใน pattern เดียวกัน ('บ่ายโมง' = เรื่องเดียว ห้ามนับ 2)
    #   เคสจริง 4 ธ.ค. 69 กลุ่ม Staff 15:33: บอทถาม "กี่โมงครับ?" → ตอบ "เย็นนี้" → 0 สัญญาณ
    #   → _resv_not_an_answer ตัดทิ้ง บอทเงียบสนิท ทั้งที่ 'เย็น' มีนิยามของร้านแล้ว (_RESV_VAGUE_TIME)
    #   = จองคุณก้อน 8 ท่าน ค้างเป็นร่าง · กัน 'น้ำเย็น/ตู้เย็น/ใจเย็น/เย็นชา' ซึ่งไม่ใช่เวลา
    r"\d{1,2}[:.]\d{2}|\d+\s*(?:ทุ่ม|โมง)|ทุ่ม(?!เท)|โมง|เที่ยง"
    r"|(?<!น้ำ)(?<!ตู้)(?<!ใจ)เย็น(?!ชา)|บ่าย|หัวค่ำ|ค่ำ|ดึก|กลางวัน",
    r"วันที่\s*\d|\d{1,2}/\d{1,2}",                    # วันที่แบบตัวเลข
    r"วันนี้|พรุ่งนี้|มะรืน|คืนนี้|เสาร์|อาทิตย์|จันทร์|อังคาร|พุธ|พฤหัส|ศุกร์",   # วันแบบคำ
)

# รหัสโต๊ะที่พนักงานพิมพ์ลอยๆ — 'A4' · 'B10' · 'A2-3-4'
_TABLE_CODE = re.compile(
    r"(?<![A-Za-z\u0E00-\u0E7F\d])([A-Za-z])\s?(\d{1,2}(?:\s*[-–]\s*\d{1,2})*)(?![\d.])")


def _table_from_text(text: str):
    """แปลงรหัสโต๊ะลอยๆ ในข้อความเป็น 'โซน A โต๊ะ 4' — ใช้เป็นตัวสำรองเมื่อ AI ไม่ได้ดึงช่องโต๊ะมา

    เคสจริง 23/08/26: พนักงานพิมพ์โซนมาแล้วแต่บอทยังถาม 'นั่งโซนไหนครับ?'
    คำสั่งใน prompt มีอยู่แล้ว แต่ AI ไม่ได้ทำทุกครั้ง — เรื่องที่กติกาตายตัวอยู่แล้ว
    ไม่ควรฝากไว้กับความแน่นอนของ AI"""
    m = _TABLE_CODE.search(text or "") or _TABLE_CODE.search(booking_tables.latin_zones(text or ""))
    if not m:
        return None
    nums = re.sub(r"\s+", "", m.group(2))
    return f"โซน {m.group(1).upper()} โต๊ะ {nums}"


def _resv_signal_hits(text: str) -> int:
    """นับว่าข้อความนี้พูดถึง 'เรื่องของการจอง' กี่เรื่อง (จำนวนคน/โซน/เวลา/วันที่)"""
    return sum(1 for pat in _RESV_SIGNALS if re.search(pat, text))


def _looks_like_resv(text: str) -> bool:
    """หน้าตาเข้าข่ายการจองไหม (ใช้ตอนไม่มีคำใบ้) — ต้องเจออย่างน้อย 2 สัญญาณ"""
    return _resv_signal_hits(text) >= 2


def _resv_is_money_talk(text: str) -> bool:
    """คุยเรื่องขายของ/จ่ายเงิน โดยไม่มีคำว่า 'จอง/โต๊ะ' = ไม่ใช่การจอง

    ถ้ามีคำว่าจอง/โต๊ะอยู่ด้วย ต้องปล่อยผ่าน — 'จองโต๊ะ 4 คน ลูกค้าจ่ายมาแล้ว' เป็นจองจริง"""
    if any(h in text.lower() for h in _RESV_HINTS if h not in _RESV_WEAK_HINTS):
        return False
    return any(w in text for w in _RESV_NOT_BOOKING)


def _resv_not_an_answer(draft, text: str) -> bool:
    """มีร่างค้างอยู่ แต่ข้อความใหม่ไม่มีข้อมูลจองเลย = พนักงานคุยเรื่องอื่นต่อ ไม่ใช่คำตอบ

    ยกเว้นตอนกำลังถาม 'ชื่อลูกค้า' — ชื่อคนไม่มีสัญญาณใดๆ ให้จับ ข้ามไม่ได้"""
    if not draft or "customer" in (draft.get("asked") or []):
        return False
    return _resv_signal_hits(text) == 0


# ต่อข้อความสั้นๆ ที่คนเดียวกันพิมพ์ติดกัน — พนักงานพิมพ์จองทีละท่อน
# เคสจริง 21/08/26 กลุ่ม Staff 17:30: "@All b10" / "คุนนาต" / "มาทุ่ม" (3 ข้อความ ห่างกันไม่ถึงนาที)
#   แต่ละท่อนมีสัญญาณไม่ถึง 2 → เงียบทั้งชุด จองหลุดโดยไม่มีใครรู้
RESV_MERGE_SEC    = int(os.environ.get("RESV_MERGE_SEC", "120"))   # ต่อกันได้ภายในกี่วินาที
RESV_MERGE_MAX    = int(os.environ.get("RESV_MERGE_MAX", "5"))     # เก็บย้อนหลังกี่ข้อความ
RESV_MERGE_MAXLEN = int(os.environ.get("RESV_MERGE_MAXLEN", "40")) # ยาวเกินนี้ = พิมพ์มาเป็นชุดแล้ว ไม่ต้องต่อ


def _resv_buf_key(group_id: str, user_id: str) -> str:
    return f"resvbuf:{group_id}:{user_id}"


def _resv_buf_clear(group_id: str, user_id: str):
    if user_id:
        _set_meta(_resv_buf_key(group_id, user_id), "")


def _resv_merge_text(group_id: str, user_id: str, text: str) -> str:
    """คืน 'ข้อความรวม' ของคนคนนี้ในกลุ่มนี้ (ท่อนเก่าที่ยังไม่หมดอายุ + ท่อนใหม่)

    กติกาที่ตั้งใจให้แคบ กันเรียก AI มั่ว:
      • เฉพาะ user เดียวกัน — คนอื่นพิมพ์แทรก (เช่น 'เจ้า') ไม่ถูกดึงเข้ามา
      • เฉพาะข้อความสั้น และอยู่ในกรอบเวลา
      • ท่อนแรกต้องมีสัญญาณจองอย่างน้อย 1 อย่าง ไม่งั้นไม่เริ่มเก็บ (ไม่เขียน DB ให้แชททั่วไป)
      • ยังต้องครบ 2 สัญญาณเหมือนเดิมถึงจะเรียก AI — ตัวนี้แค่เปลี่ยนจาก 'นับในข้อความเดียว'
        เป็น 'นับในชุดที่ต่อกัน' ไม่ได้ลดมาตรฐาน

    เก็บใน meta (ไม่ใช่ตัวแปรในหน่วยความจำ) เพราะ gunicorn มีหลาย worker
    ข้อความ 3 ท่อนอาจตกคนละ worker กัน ตัวแปรในเครื่องจะไม่เห็นกัน"""
    if not user_id or len(text) > RESV_MERGE_MAXLEN:
        return text
    key, now, buf = _resv_buf_key(group_id, user_id), time.time(), []
    try:
        d = json.loads(_get_meta(key) or "{}")
        if now - float(d.get("ts", 0)) <= RESV_MERGE_SEC:
            buf = [m for m in (d.get("msgs") or []) if isinstance(m, str)]
    except (ValueError, TypeError):
        buf = []
    if not buf and _resv_signal_hits(text) < 1:
        return text                      # ไม่มีอะไรให้เกาะ — อย่าเขียน DB ทิ้งๆ ขว้างๆ
    buf = (buf + [text])[-RESV_MERGE_MAX:]
    _set_meta(key, json.dumps({"ts": now, "msgs": buf}))
    return " ".join(buf)

def _resv_draft_get(group_id: str):
    """ร่างจองที่ค้างอยู่ของกลุ่มนี้ (บอทถามข้อมูลที่ขาดแล้วรอคำตอบ) — คืน None ถ้าไม่มี/หมดอายุ"""
    raw = _get_meta(f"resvdraft:{group_id}")
    if not raw:
        return None
    try:
        d = json.loads(raw)
        if time.time() - float(d.get("ts", 0)) > RESV_FOLLOWUP_MIN * 60:
            return None
        return d
    except (ValueError, TypeError):
        return None


def _resv_draft_set(group_id: str, text: str, rounds: int, asked=None, last_ask=""):
    """last_ask = ข้อความคำถามที่เพิ่งถามไป — ไว้เทียบกันถามซ้ำคำถามเดิมเป๊ะๆ"""
    _set_meta(f"resvdraft:{group_id}",
              json.dumps({"text": text, "ts": time.time(), "rounds": rounds,
                          "asked": asked or [], "last_ask": last_ask or ""}))


def _resv_draft_clear(group_id: str):
    _set_meta(f"resvdraft:{group_id}", "")


def _resv_followup_open(group_id: str) -> bool:
    """อยู่ในช่วง 'เพิ่งถามข้อมูลจองที่ขาด แล้วรอคำตอบ' ไหม (ต่อกลุ่ม)"""
    return _resv_draft_get(group_id) is not None


def _resv_label_answer(draft: dict, reply: str) -> str:
    """ติดป้ายให้คำตอบสั้นๆ ว่าเป็นค่าของช่องไหน ก่อนเอาไปต่อกับข้อความเดิม

    เคสจริง 20/08/26: บอทถาม 'กี่ท่านครับ?' พนักงานตอบ '12' → AI อ่านไม่ออกว่า 12 คืออะไร
    ต้องพิมพ์ '12 ท่าน' ถึงจะติด · ถ้าเราถามข้อเดียวเราก็รู้อยู่แล้วว่าคำตอบคือค่าของช่องนั้น"""
    asked = (draft or {}).get("asked") or []
    r = (reply or "").strip()
    if len(asked) != 1 or not r or len(r) > 40:
        return r                       # ถามหลายข้อ/ตอบยาว → ปล่อยให้ AI อ่านเอง
    field = asked[0]
    tag = {"customer": "ชื่อลูกค้า", "people": "จำนวน", "date": "วันที่",
           "time": "เวลา", "table": "โซน"}.get(field)
    if not tag:
        return r
    # ตอบมาพร้อมหน่วย/คำบอกชนิดอยู่แล้ว ('12 ท่าน', 'โซน B', '2 ทุ่ม') → ปล่อยไว้ ไม่ต้องเติมป้ายซ้อน
    already = {
        "people":   r"คน|ท่าน|ที่นั่ง|จำนวน",
        "time":     r"ทุ่ม|โมง|เที่ยง|เวลา",     # '19.30' เปล่าๆ ยังควรติดป้าย 'เวลา' ให้ชัด
        "table":    r"โซน|โต๊ะ",
        "date":     r"วันที่|วันนี้|พรุ่งนี้|มะรืน|คืนนี้|จันทร์|อังคาร|พุธ|พฤหัส|ศุกร์|เสาร์|อาทิตย์|/",
        "customer": r"ชื่อ|คุณ",
    }.get(field)
    if already and re.search(already, r):
        return r
    if field == "people" and re.fullmatch(r"\d+(?:[-–]\d+)?", r):
        return f"จำนวน {r} คน"
    return f"{tag} {r}"


# ถามแบบคนคุยกัน — ถามเฉพาะช่องที่ขาด ไม่ต้องให้พิมพ์ใหม่ทั้งชุด
_RESV_ASK = {
    "customer": "จองในชื่อใครครับ?",
    "people":   "กี่ท่านครับ?",
    "date":     "วันไหนครับ? (เช่น วันนี้ / พรุ่งนี้ / 25 ส.ค.)",
    "time":     "กี่โมงครับ?",
    "table":    "นั่งโซนไหนครับ?",
}
# ลูกค้าบอกช่วงเวลากว้างๆ ('เย็นนี้') — พอรู้ว่าควรเสนอช่วงไหน แต่ยังไม่พอใช้เป็นเวลาจอง
# ⚖️ **ห้ามเดาเป็นเวลาจริง** — 'เย็น' กว้างตั้งแต่ 17:00 ถึง 20:00 เดาผิด = โต๊ะถูกกันผิดเวลา
#    และที่แย่กว่านั้นคือพนักงานเห็นเป็น 'เวลาที่ยืนยันแล้ว' แยกไม่ออกว่าบอทเดาหรือลูกค้าบอก
#    (กติกาเดียวกับ §3.57/§3.64: ไม่รู้ ≠ เดา · ของที่เดามาต้องไม่หน้าตาเหมือนของจริง)
# ⚖️ แต่ถาม 'กี่โมงครับ?' ลอยๆ ก็เหมือนไม่ได้ฟังที่เขาพูด → ถามเจาะในช่วงที่เขาบอกมา
#    พร้อมตัวเลือกให้กดตอบสั้นๆ (เคสจริง 30/11/2569: ลูกค้าบอก 'เย็นนี้' แล้วบอทถาม 'กี่โมงครับ?')
# ช่องที่ 3 = เวลาที่ 'ร้านนิยามไว้ชัด' → ลงให้เลยไม่ต้องถาม · None = ยังต้องถาม
# 📌 เจ้าของอธิบาย 30 พ.ย. 69: พนักงานกะกลางคืนเข้า 16:00 · 17:00 พร้อมบริการ
#    "เย็นนี้" ของลูกค้าจึงแปลว่า **เข้าได้ตั้งแต่ 17:00 เป็นต้นไป** ไม่ใช่นัดตรง 17:00
#    → ต้องเขียนว่า 'เป็นต้นไป' ด้วย ไม่งั้นพนักงานนึกว่านัดเป๊ะ แล้วไปคิดว่าลูกค้าไม่มา
#    คำอื่นยังไม่ได้นิยาม จึงยังถามอยู่ — ห้ามเดาแทนเจ้าของ
_RESV_OPEN_SUFFIX = "เป็นต้นไป"
_RESV_VAGUE_TIME = (
    ("เที่ยงวัน", "11:30 / 12:00 / 12:30", None),   # ต้องมาก่อน 'เที่ยง' ที่เป็นเวลาชัดอยู่แล้ว
    ("กลางวัน",   "11:00 / 12:00 / 13:00", None),
    ("บ่าย",      "13:00 / 14:00 / 15:00", None),
    ("เย็น",      "17:00 / 18:00 / 19:00", "17:00"),
    ("หัวค่ำ",    "18:00 / 19:00 / 20:00", None),
    ("ค่ำ",       "19:00 / 20:00 / 21:00", None),
    ("ดึก",       "21:00 / 22:00 / 23:00", None),
)


def _resv_fill_vague_time(info: dict, text: str) -> tuple:
    """เติมเวลาจากคำบอกช่วงที่ร้านนิยามไว้ชัด — คืน (คำที่ใช้, เวลา) ถ้าเติม, ('', '') ถ้าไม่

    ⚖️ ที่ยอมเติมเพราะ **เจ้าของนิยามให้แล้ว** ว่า 'เย็น' = 17:00 เป็นต้นไป ไม่ใช่บอทเดาเอง
       คำที่ยังไม่มีนิยาม (บ่าย/ค่ำ/ดึก) ยังต้องถาม — ห้ามเติมตามความรู้สึก
    🔴 ต้องเป็น 'เป็นต้นไป' ไม่ใช่เวลานัดเป๊ะ — ลูกค้าเข้าได้ตั้งแต่ร้านพร้อมบริการ
       ถ้าเขียนเป็น '17:00' เฉยๆ พนักงานจะนึกว่านัดตรงเวลา แล้วไปคิดว่าลูกค้าไม่มา
    🔴 บันทึก 'ที่มา' ลงหมายเหตุเสมอ — ให้แยกออกว่าเวลานี้มาจากปากลูกค้าหรือจากนิยามของร้าน"""
    if info.get("time_hhmm"):
        return "", ""
    t = str(text or "")
    for word, _opts, hhmm in _RESV_VAGUE_TIME:
        if hhmm and word in t:
            info["time_hhmm"] = hhmm
            # เขียนลง datetime ด้วย เพราะนี่คือช่องที่การ์ด/สรุปอ่าน (และรอดไปถึง DB)
            info["datetime"] = f"{hhmm} {_RESV_OPEN_SUFFIX}"
            tag = f"ลูกค้าบอก '{word}' — เข้าได้ตั้งแต่ {hhmm} น. {_RESV_OPEN_SUFFIX}"
            old = str(info.get("note") or "").strip()
            info["note"] = f"{old} · {tag}" if old else tag
            return word, hhmm
    return "", ""


def _resv_ask_time(text: str) -> str:
    """คำถามเวลา — ลูกค้าบอกช่วงกว้างมาแล้วให้ถามเจาะในช่วงนั้น ไม่ใช่ถาม 'กี่โมง' ลอยๆ"""
    t = str(text or "")
    for word, opts, _hhmm in _RESV_VAGUE_TIME:
        if word in t:
            return f"ช่วง{word}ประมาณกี่โมงครับ? ({opts})"
    return _RESV_ASK["time"]


# คำที่แปลว่า "ลูกค้าจะมาเดี๋ยวนี้/เร็วๆ นี้" (walk-in) → ไม่มีเวลาชัด แต่ถือว่าจอง 'ตอนนี้' (เวลาปัจจุบัน วันนี้)
_RESV_NOW_WORDS = ("ซักครู่", "สักครู่", "กำลังมา", "กำลังจะมา", "กำลังไป", "ใกล้ถึง", "จะถึง",
                   "อีกแป๊บ", "อีกประเดี๋ยว", "เดี๋ยวมา", "เดี๋ยวเข้า", "เดี๋ยวถึง", "เดี๋ยวนี้",
                   "ตอนนี้", "มาเลย", "เข้าเลย", "ถึงเลย", "จะเข้ามา", "กำลังเข้า")


def get_display_name(source) -> str:
    """ดึงชื่อผู้ส่ง/ผู้กดปุ่มจาก LINE (กรุ๊ปหรือแชทเดี่ยว) — ล้มเหลวก็คืน 'ไม่ทราบชื่อ'"""
    try:
        user_id = getattr(source, "user_id", None)
        if not user_id:
            return "ไม่ทราบชื่อ"
        if source.type == "group":
            return line_bot_api.get_group_member_profile(source.group_id, user_id).display_name
        if source.type == "room":
            return line_bot_api.get_room_member_profile(source.room_id, user_id).display_name
        return line_bot_api.get_profile(user_id).display_name
    except Exception as e:
        print(f"[resv] get_display_name failed: {e}", flush=True)
        return "ไม่ทราบชื่อ"


def _resv_guide() -> str:
    """คู่มือจองย่อ (วิธีจอง + ตัวอย่าง) — แนบตอนจองข้อมูลไม่ครบ ให้แจ้งใหม่ได้ถูกเลย"""
    return ("📋 วิธีจองที่ถูกต้อง — พิมพ์ให้ครบ 4 อย่าง:\n"
            "1) ชื่อผู้จอง  2) จำนวนคน  3) วันเวลา  4) โซน\n"
            "ตัวอย่าง:\n"
            "• จองโต๊ะคุณเอ 4คน วันนี้ 2ทุ่ม โซนA\n"
            "• จองคุณบี 6คน เสาร์นี้ 1ทุ่ม โซนริมน้ำ\n"
            "(จองล่วงหน้าใส่วันด้วย เช่น พรุ่งนี้/เสาร์นี้/25 มิ.ย.) — พิมพ์ 'คู่มือ' ดูทั้งหมด")


def _reply_with_mention(event, body: str):
    """ตอบกลับพร้อม @mention 'คนที่พิมพ์' (กดได้/เด้งเตือน) ผ่าน LINE v3 (textV2 + mention)
    ถ้าพลาด → fallback เป็นข้อความธรรมดา (ใส่ @ชื่อ นำหน้า) เพื่อให้ข้อความถึงเสมอ"""
    uid = getattr(event.source, "user_id", None)
    if uid:
        try:
            from linebot.v3.messaging import (Configuration, ApiClient, MessagingApi,
                ReplyMessageRequest, TextMessageV2, MentionSubstitutionObject, UserMentionTarget)
            with ApiClient(Configuration(access_token=_main_line_token())) as _api:
                MessagingApi(_api).reply_message(ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[TextMessageV2(
                        text="{u} " + body,
                        substitution={"u": MentionSubstitutionObject(
                            type="mention",
                            mentionee=UserMentionTarget(type="user", user_id=uid))})]))
            return
        except Exception as e:
            print(f"[resv] v3 mention reply พลาด → fallback ข้อความธรรมดา: {e}", flush=True)
    # fallback: ข้อความธรรมดา (อาจไม่ใช่ mention จริง แต่ใส่ชื่อให้เห็นว่าเรียกใคร)
    try:
        name = get_display_name(event.source)
        prefix = f"@{name}\n" if name and name != "ไม่ทราบชื่อ" else ""
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=prefix + body))
    except Exception as e:
        print(f"[resv] fallback reply พลาด: {e}", flush=True)


_TH_WD = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"]
_TH_MON = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]

def extract_reservation(text: str) -> dict:
    """ให้ Gemini ตัดสินว่าข้อความเป็นการจองโต๊ะหรือไม่ แล้วดึงรายละเอียด (รวมวันที่จริง resv_date)"""
    now = datetime.now(TZ)
    today_str = now.date().isoformat()
    weekday_th = _TH_WD[now.weekday()]
    prompt = (
        f"วันนี้คือ วัน{weekday_th} ที่ {today_str} (เวลาไทย)\n"
        "ข้อความต่อไปนี้จากแชทพนักงานร้าน เป็นการ 'จองโต๊ะ' ให้ลูกค้าหรือไม่ "
        "(ไม่ใช่การคุยเล่นที่บังเอิญมีคำว่าจอง/โต๊ะ) ตอบ JSON เท่านั้น ไม่มีข้อความอื่น:\n\n"
        '{"is_reservation":true,"is_advance":false,"customer":null,"people":null,"date":null,"resv_date":null,'
        '"datetime":null,"time_hhmm":null,"table":null,"note":null}\n\n'
        "is_reservation: true 'เฉพาะ' เมื่อเป็นการ 'สั่งบันทึกจองใหม่' ให้ลูกค้า (มีเจตนาสั่งให้ระบบจดจอง) — "
        "มักขึ้นต้นด้วย 'จอง/จองโต๊ะ/รับจอง' + ชื่อลูกค้า + จำนวนคน (แม้พิมพ์ติดกันไม่เว้นวรรค หรือมีชื่อเล่น/ชื่อกลุ่มแทรก "
        "เช่น 'เอ็นทีเอ','bni' ก็ยังถือเป็นจองจริง)\n"
        "is_reservation: false ถ้าเป็นแบบนี้ (แม้มีคำว่า จอง/โต๊ะ/คน อยู่ก็ตาม):\n"
        "  (1) เล่า/รายงานสถานะ ไม่ได้สั่ง เช่น 'เย็นนี้ลูกค้าจอง 20 คนแล้ว','ลูกค้าแจ้งมาว่าจะเข้ามา 5 โมง','โต๊ะจองเต็มแล้ว'\n"
        "  (2) คุยเล่น/มุก เช่นมี '5555','555','ลอล','ฮ่าๆ' หรือหยอกล้อกันเอง\n"
        "  (3) ถาม/ปรึกษา เช่น 'จองโซนไหนดี','เต็มยัง' — ยังไม่ใช่คำสั่งบันทึก\n"
        "is_advance: true ถ้าเป็นการจอง 'ล่วงหน้า' (สำหรับวันอื่น/วันข้างหน้า เช่น พรุ่งนี้ เสาร์นี้ วันที่ 25 หรือวันที่ตัวเลขที่ไม่ใช่วันนี้ ฯลฯ), "
        "false ถ้าจองสำหรับ 'วันนี้/คืนนี้/ตอนนี้'\n"
        "customer: ชื่อลูกค้า/ผู้จอง (ถ้ามี)\n"
        # เคสจริง 20/08/26: พนักงานพิมพ์ 'จำนวน 12 คน เวลา 0826062980 โซน A2-3-4'
        # เบอร์โทรไปวางต่อจากคำว่า 'เวลา' พอดี → AI สับสน อ่านจำนวนคนไม่ออก ต้องถามซ้ำทั้งที่พิมพ์มาแล้ว
        "📞 เลข 9-10 หลักที่ขึ้นต้นด้วย 0 (เช่น 0826062980) = **เบอร์โทรลูกค้า** "
        "ห้ามตีเป็นเวลา/จำนวนคน/เลขโต๊ะเด็ดขาด แม้จะมีคำว่า 'เวลา' หรือ 'จำนวน' อยู่ติดกันก็ตาม "
        "(พนักงานมักพิมพ์ต่อกันรวดโดยไม่เว้นหัวข้อ) — ให้ข้ามเลขนั้นไปแล้วอ่านค่าอื่นตามปกติ\n"
        "people: จำนวนคน เช่น '4 คน'; ถ้าเป็นช่วง เช่น 'ห้าถึงหกคน'/'5-6 คน'/'5 ถึง 6' ให้ตอบ '5-6 คน' (ถ้ามี)\n"        # เคสจริง 24/08/26: '@All 29/8 จองโต๊ะ L 1 2 3 12 คุณแอน มา 1 ทุ่ม'
        # → หยิบเลข '3' จากรายการเลขโต๊ะ 'L 1 2 3 12' มาเป็นจำนวนคน
        "  ⚠️ เลขที่อยู่หลังคำว่า 'โต๊ะ/โซน' หรือเลขที่ต่อท้ายรหัสโซน (เช่น 'โต๊ะ L 1 2 3 12', 'A2-3-4', 'B10') "
        "คือ 'เลขโต๊ะ' ห้ามตีเป็นจำนวนคนเด็ดขาด — จำนวนคนต้องมีคำว่า คน/ท่าน/ที่นั่ง/จำนวน กำกับ; ไม่มีให้ null\n"
        # เคสจริง 26/10/69 จอง #109: 'โซน B 10/11' ถูกอ่านเป็นวันที่ 10 พ.ย. (ผิดไป 11 วัน)
        "  ⚠️ และห้ามตีเลขโต๊ะเป็น 'วันที่' ด้วย — 'โซน B 10/11' คือโต๊ะ 10 กับ 11 ไม่ใช่วันที่ 10/11; "
        "ถ้าข้อความมีทั้งคำบอกวัน ('วันศุกร์ที่ 30') และเลขหลังโซน ให้ยึดคำบอกวันเสมอ\n"
        "date: วันที่จองแบบอ่านง่าย เช่น 'วันนี้','พรุ่งนี้','เสาร์นี้','25 มิ.ย.' — จองวันนี้/คืนนี้ใส่ 'วันนี้'; "
        "ถ้าเป็นจองล่วงหน้าแต่ไม่ระบุว่าวันไหน ให้เป็น null\n"
        f"resv_date: วันที่จองเป็นตัวเลข YYYY-MM-DD คำนวณจากวันนี้ ({today_str}) เช่น "
        "จองวันนี้/คืนนี้=วันนี้, พรุ่งนี้=+1วัน, มะรืน=+2วัน, 'เสาร์นี้/ศุกร์นี้ฯลฯ'=วันนั้นที่จะถึงถัดไป, "
        "'วันที่ 25'=วันที่ 25 เดือนนี้ (ถ้าผ่านแล้วเป็นเดือนหน้า); "
        "**รองรับวันที่แบบตัวเลข 'วัน/เดือน' หรือ 'วัน/เดือน/ปี' ด้วย** เช่น '16/7'=16 ก.ค.ปีนี้; "
        "ปีที่เป็น 2 หลักหรือ ≥2500 = พ.ศ. ให้ลบ 543 เป็น ค.ศ. เช่น '16/7/69'→2026-07-16, '16/7/2569'→2026-07-16, "
        "'16/7/2026'→2026-07-16; ถ้าไม่ระบุวันให้ null\n"
        "datetime: วันและเวลาที่จองแบบอ่านง่าย เช่น 'วันนี้ 20:00', 'เสาร์นี้ 19:00' (ถ้ามี)\n"
        "time_hhmm: เฉพาะ 'เวลา' ในรูปแบบ 24 ชม. 'HH:MM' (เช่น '2 ทุ่ม'→'20:00', 'บ่าย 3'→'15:00', "
        "'หกโมงเย็น'→'18:00', '19.00'→'19:00', '1 ทุ่มครึ่ง'→'19:30', "
        "'18 สามศูนย์'→'18:30', '18 30'→'18:30', '1830'→'18:30', 'ทุ่มครึ่ง'→'19:30', "
        "'6 โมงครึ่ง'(เย็น)→'18:30', 'โมงครึ่ง'→นาที 30 เช่น '5 โมงครึ่ง'→'17:30' "
        "— นาทีที่เขียนเป็นคำไทยเช่น 'สามศูนย์'=30, 'ครึ่ง'=30) ถ้าไม่ระบุเวลาให้เป็น null\n"
        "table: โซน/โต๊ะที่นั่ง เช่น 'โซน A', 'ริมน้ำ', 'ห้องแอร์', 'โต๊ะ 5' (ถ้ามี) — "
        "ถ้าระบุเป็นรหัส 'ตัวอักษร+ตัวเลข' เช่น 'A12','B5','C3' ให้ตีความว่า ตัวอักษรหน้า=โซน เลข=เลขโต๊ะ "
        "แล้วใส่เป็น 'โซน A โต๊ะ 12' (จาก A12)\n"
        "note: รายละเอียดเพิ่มเติมอื่นๆ (ถ้ามี)\n"
        "ฟิลด์ที่ไม่มีข้อมูลให้เป็น null\n\n"
        f"ข้อความ: {text}"
    )
    # parse แบบทนทาน: ถ้าโมเดลตอบไม่เป็น JSON ให้ถือว่า 'ไม่ใช่การจอง' (เงียบ) แทนที่จะ error
    # '_unreadable' = แยก 'AI ตอบไม่ได้/อ่านไม่ออก' ออกจาก 'AI ตอบว่าไม่ใช่จอง' —
    # สองอย่างนี้ต้องปฏิบัติต่างกัน (อย่างแรกต้องบอกให้พิมพ์ใหม่ ห้ามเงียบ · ดู handle_reservation_text)
    _fallback = {"is_reservation": False, "_unreadable": True}
    info = _parse_gemini_json(_gemini_generate(prompt, json_mode=True), _fallback)
    # ตอบมาแล้วแต่ 'ซ่อมไม่ขึ้นเลย' → ขอใหม่อีกรอบด้วยตัวเก่งขึ้น ก่อนจะยอมแพ้
    # (_gemini_generate retry เฉพาะตอน 'เรียกไม่ติด' — คำตอบที่ตอบมาแต่ใช้ไม่ได้ ไม่เคยถูกลองซ้ำ
    #  ซึ่งคือเคสจริง 8 ก.ย. 26 ที่จองหลุด · ยิงเพิ่มเฉพาะเคสที่พังจริง จึงไม่เปลืองโควตา)
    if info.get("_unreadable"):
        print("[resv] คำตอบแรกใช้ไม่ได้ → ขอใหม่ด้วย " + str(GEMINI_MODEL_RETRY), flush=True)
        try:
            info = _parse_gemini_json(
                _gemini_generate(prompt, model=GEMINI_MODEL_RETRY, json_mode=True), _fallback)
        except Exception as e:
            print(f"[resv] ขอใหม่ไม่สำเร็จ: {str(e)[:120]}", flush=True)
    return info


def _resv_detail_lines(r: dict) -> str:
    # รองรับทั้ง dict จาก AI (datetime/table) และแถวจาก DB (resv_datetime/table_no)
    cust = r.get("customer")
    ppl  = r.get("people")
    dt   = _resv_when_label(r)   # คำนวณวันใหม่เทียบวันนี้ (กัน 'พรุ่งนี้' ค้าง)
    zone = r.get("table") or r.get("table_no")
    note = r.get("note")
    parts = []
    if cust: parts.append(f"👤 ลูกค้า: {cust}")
    if ppl:  parts.append(f"👥 จำนวน: {ppl}")
    if dt:   parts.append(f"🕗 เวลา: {dt}")
    if zone: parts.append(f"🪑 โซน: {zone}")
    if note: parts.append(f"📝 หมายเหตุ: {note}")
    if r.get("pre_n"): parts.append(f"🍽️ สั่งเมนูล่วงหน้า {r['pre_n']} รายการ (ดูใน POS)")
    if r.get("phone"): parts.append(f"📞 โทร: {r['phone']}")
    return "\n".join(parts) if parts else "(ไม่มีรายละเอียดเพิ่มเติม)"


def _parse_hhmm(s):
    """แปลง 'HH:MM' หรือ 'HH.MM' → จำนวนนาทีตั้งแต่เที่ยงคืน (None ถ้าแปลงไม่ได้)"""
    if not s:
        return None
    try:
        parts = str(s).replace(".", ":").split(":")
        hh, mm = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        if 0 <= hh <= 24 and 0 <= mm < 60:
            return hh * 60 + mm
        return None
    except Exception:
        return None


def _within_open_hours(tmin: int) -> bool:
    """ร้านเปิด 11:00–00:00 → เวลาที่ใช้ได้คือ 11:00–23:59 และ 00:00 (เที่ยงคืน=ปิดพอดี)"""
    if tmin is None:
        return True
    return tmin == 0 or (OPEN_HOUR * 60 <= tmin <= CLOSE_HOUR * 60 - 1)


def save_reservation(origin_group_id: str, requested_by: str, info: dict, raw_text: str,
                     notify_group_id: str) -> int:
    created_at = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    # ตาข่ายเส้นสุดท้ายก่อนลง DB: วันจองที่ "เป็นไปไม่ได้" ห้ามลง (ดู _sane_resv_date)
    # ถ้าถึงตรงนี้แล้วยังไม่สมเหตุผล = มีเส้นทางที่ข้ามด่านฝั่ง handler มา → เก็บเป็น NULL ดีกว่าเก็บวันผิด
    resv_date = _sane_resv_date(info.get("resv_date"))
    # เวลาที่ตัดสินได้ทีหลังอยู่ใน time_hhmm แต่คอลัมน์ที่การ์ด/สรุปอ่านคือ resv_datetime
    # (มาจาก info['datetime']) → ถ้าไม่ต่อให้ เวลาจะหายตอนอ่านกลับจาก DB
    _dt = str(info.get("datetime") or "").strip()
    if info.get("time_hhmm") and not re.search(r"\d{1,2}[:.]\d{2}", _dt):
        info = dict(info)                      # ไม่แก้ dict ของผู้เรียก
        info["datetime"] = f"{_dt} {info['time_hhmm']}".strip()
    with _db() as conn:
        rid = conn.insert_returning_id(
            "INSERT INTO reservations "
            "(origin_group_id, requested_by, customer, people, resv_datetime, table_no, note, raw_text, "
            "status, created_at, notify_group_id, reminded_at, resv_date, phone) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (origin_group_id, requested_by, info.get("customer"), info.get("people"),
             info.get("datetime"), booking_tables.tidy_place(info.get("table")), info.get("note"), raw_text,
             "PENDING", created_at, notify_group_id, created_at, resv_date,
             info.get("phone") or booking_tables.find_phone(raw_text) or None)
        )
        conn.commit()
        return rid


def _cmd_key(text: str) -> str:
    """คำสั่งที่พนักงานพิมพ์มักมีคำลงท้ายติดมา ('สรุปครับ' · 'ปิดยอดนะ') — ถอดออกก่อนเทียบ

    🪤 เคสจริง 13 ต.ค. 69 (ไล่กวาดทั้งตระกูลตามที่เจ้าของสั่ง หลัง §3.39/§3.41):
    คำสั่งทุกตัวเทียบ 'ทั้งข้อความแบบตรงตัว' — `text.strip()` กันช่องว่างได้แล้ว
    แต่กันคำลงท้ายไม่ได้ → พิมพ์ 'สรุปครับ' แล้วบอทเงียบ พนักงานคิดว่าบอทเสีย
    (ตระกูลเดียวกับ §3.39/§3.41: โค้ดคาดหวังว่าคนจะพิมพ์รูปแบบเดียว ซึ่งไม่จริง)

    ⚠️ ใช้เฉพาะตอนเทียบ 'คำสั่งทั้งข้อความ' เท่านั้น — ไม่เอาไปแตะข้อความจอง/สลิป/บิล
    เพราะคำลงท้ายในนั้นเป็นเนื้อหา ('10ท่านค่ะ' ต้องเหลือ 'ค่ะ' ไว้ให้ตัวนับสัญญาณอ่าน)"""
    t = (text or "").strip().lower()
    return re.sub(r"(?:\s*" + _TH_PARTICLE + r")+[\s.!]*$", "", t).strip()


# 'ยกเลิกจอง 87 ครับ' ต้องใช้ได้ — ของเดิมยึดท้ายข้อความด้วย \s*$ เท่านั้น
# → มีคำลงท้ายติดมาก็ไม่แมตช์ แล้ว **ไม่ทำอะไรเลย เงียบสนิท** (พนักงานคิดว่ายกเลิกแล้ว)
# เป็นคำสั่งที่กระทบของจริง: จองค้างอยู่ โต๊ะถูกกันไว้ บอทไปย้ำเตือนซ้ำ
_RESV_CANCEL_RE = re.compile(
    r"^\s*ยกเลิก\s*(?:การ)?(?:จอง)?\s*#?\s*(\d+)(?:\s*" + _TH_PARTICLE + r")*[\s.!]*$")


def _resv_cust_key(s) -> str:
    """ชื่อลูกค้าแบบตัดช่องว่าง — 'คุณ ฮัน' กับ 'คุณฮัน' คือคนเดียวกัน"""
    return re.sub(r"\s+", "", str(s or "")).lower()


def _resv_people_key(s) -> str:
    """จำนวนคนเอาเฉพาะตัวเลข — '7 ท่าน' · '7ท่าน' · '7 คน' → '7'  ·  '5-6 คน' → '5-6'"""
    nums = re.findall(r"\d+", str(s or ""))
    return "-".join(nums) if nums else re.sub(r"\s+", "", str(s or "")).lower()


def _resv_table_key(s) -> str:
    """โต๊ะ/โซน → 'ชุดรหัสโต๊ะ' ที่เทียบกันได้ ไม่ขึ้นกับวิธีพิมพ์

    'โซน A9 โต๊ะ A10'  → 'A10,A9'
    'โซน A โต๊ะ 9-10'  → 'A10,A9'   ← ชุดเดียวกัน (เลขลอยๆ ยืมตัวอักษรจาก 'โซน X')
    """
    # ช่วงโต๊ะนับทุกตัว: 'A1-A4' → A1 A2 A3 A4 (เจ้าของยืนยัน 29 ธ.ค. 69) · กติกาอยู่ที่ booking_tables.py
    return booking_tables.table_key(s)


def _resv_table_codes(s) -> set:
    """ชุดรหัสโต๊ะของจองใบหนึ่ง — ไว้เทียบ 'ซ้อนกันบางโต๊ะ' (A11,A12 กับ A12 = ชนที่ A12)"""
    return {c for c in _resv_table_key(s).split(",") if c}


def _resv_day_key(r: dict) -> str:
    """วันงานจริงของจองใบนี้ — ไม่ระบุวัน = วันที่แจ้ง (ตรงกับที่ build_resv_summary ใช้)"""
    return (r.get("resv_date") or (r.get("created_at") or "")[:10]) or ""


def _resv_table_clashes(day: str, table_no, exclude_id=None) -> list:
    """จองใบอื่นที่ 'โต๊ะเดียวกัน วันเดียวกัน'

    ⚖️ เจ้าของสั่ง 22 พ.ย. 69: โต๊ะ+วันซ้ำ = ชนทันที **ไม่สนว่าห่างกันกี่ชั่วโมง**
       ร้านนี้ลูกค้าอยู่ยาวทั้งคืน ไม่ได้หมุนโต๊ะ → ห่าง 1-2 ชม. ก็ยังเป็นโต๊ะที่ถูกกันไว้แล้ว
    🪤 ไม่มีรหัสโต๊ะ = 'ไม่รู้' ไม่ใช่ 'ว่าง' → ไม่เตือน (เดาแล้วผิดจะกลายเป็นเตือนมั่วจนคนเลิกสนใจ)"""
    want = _resv_table_codes(table_no)
    if not want or not day:
        return []
    try:
        with _db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM reservations WHERE COALESCE(resv_date, substr(created_at,1,10))=? "
                "AND COALESCE(status,'') != 'CANCELLED' ORDER BY id", (day,)).fetchall()]
    except Exception as e:
        print(f"[resv] หาโต๊ะซ้ำไม่ได้: {e}", flush=True)
        return []
    return [r for r in rows
            if r.get("id") != exclude_id and (want & _resv_table_codes(r.get("table_no")))]


def _resv_clash_warn(resv_id: int) -> str:
    """ข้อความต่อท้ายการ์ดจอง เมื่อโต๊ะชนกับใบอื่นในวันเดียวกัน

    ⚖️ เตือนอย่างเดียว **ไม่บล็อก** — บางทีตั้งใจ (รวมโต๊ะ/ย้ายลูกค้า) การบล็อกจะทำให้
       จองจริงหายไปเงียบๆ ซึ่งแพงกว่า · แต่ต้องเห็นตอนนี้ ไม่ใช่ตอนลูกค้ามาถึงหน้าร้าน"""
    try:
        with _db() as conn:
            row = conn.execute("SELECT * FROM reservations WHERE id=?", (resv_id,)).fetchone()
        if not row:
            return ""
        r = dict(row)
        hits = _resv_table_clashes(_resv_day_key(r), r.get("table_no"), exclude_id=resv_id)
        if not hits:
            return ""
        body = "\n".join(f"   #{h['id']} {h.get('customer') or '?'} {h.get('people') or ''}"
                         f" | {_resv_when_label(h) or '-'} | {h.get('table_no') or '-'}"
                         for h in hits)
        return ("\n\n⚠️ โต๊ะนี้มีคนจองไว้แล้ววันเดียวกัน\n" + body +
                "\n→ เช็กก่อนยืนยัน · ถ้าตั้งใจ (รวมโต๊ะ/ย้าย) กดยืนยันได้เลย")
    except Exception as e:
        print(f"[resv] เช็กโต๊ะซ้ำไม่ได้: {e}", flush=True)
        return ""   # เช็กไม่ได้ ห้ามทำให้จองพัง — จองสำคัญกว่าคำเตือน


def _resv_time_key(s) -> str:
    """ดึง HH:MM จากข้อความอะไรก็ได้ — '19:00' · '19.00' · 'วันนี้ 19:00' → '19:00'"""
    m = re.search(r"(\d{1,2})[:.](\d{2})", str(s or ""))
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else ""


def _find_dup_reservation(info) -> dict:
    """หาจอง 'เนื้อหาเดียวกัน' ที่ยังไม่ถูกยกเลิก (กันบันทึกซ้ำเมื่อพิมพ์จองเดิมใหม่หลายรอบ)
    match: ลูกค้า + จำนวนคน + โต๊ะ/โซน + เวลา + วันที่จอง — เทียบแบบ 'ถอดวิธีพิมพ์ออกก่อน'
    คืน dict ของจองเดิม หรือ None

    🪤 เคสจริง 12 ต.ค. 69 — เจ้าของแจ้งว่า "ขาดการจับจองซ้ำ":
      ⏳ #87 คุณฮัน 7 ท่าน | 12/10 19:00 | โซน A9 โต๊ะ A10
      ✅ #88 คุณฮัน 7ท่าน  | 12/10 19:00 | โซน A โต๊ะ 9-10
    ใบเดียวกันชัดเจน แต่ของเดิมเทียบ `people=?` และ `table_no=?` **แบบตรงตัวเป๊ะใน SQL**
      '7 ท่าน' ≠ '7ท่าน'  (ต่างกันแค่ช่องว่าง)
      'โซน A9 โต๊ะ A10' ≠ 'โซน A โต๊ะ 9-10'  (คนละวิธีเขียนโต๊ะเดียวกัน)
    → หลุดด่าน บันทึกซ้ำ → โต๊ะถูกกันไว้ 2 ใบ · พนักงานเห็น 2 รายการแล้วไม่รู้ว่าอันไหนจริง
    📌 ตระกูลเดียวกับ §3.39: **สตริงภาษาไทยจากคนพิมพ์ ห้ามเทียบตรงตัว** ต้องถอดวิธีพิมพ์ออกก่อน

    ⚖️ เพิ่ม 'เวลา' เข้าไปในการเทียบด้วย — ของเดิมไม่เคยเทียบเวลาเลย
    ทั้งที่ข้อความที่บอทตอบเขียนเองว่า "ถ้าตั้งใจจองเพิ่มจริง ให้ระบุโต๊ะหรือ**เวลา**ให้ต่างจากเดิม"
    = คำแนะนำนั้นไม่เป็นจริง · ลูกค้าเดิมจองโต๊ะเดิมสองรอบ (18:00 กับ 21:00) จะถูกตีเป็นซ้ำ
    แล้ว **รอบที่สองหายเงียบ** ทั้งที่เป็นจองจริง"""
    cust = _resv_cust_key(info.get("customer"))
    if not cust:
        return None   # ไม่มีชื่อลูกค้า → ตัดสินไม่ได้ว่าซ้ำ ปล่อยผ่าน
    rd = _sane_resv_date(info.get("resv_date")) or datetime.now(TZ).date().isoformat()
    want_people = _resv_people_key(info.get("people"))
    want_table  = _resv_table_key(info.get("table"))
    want_time   = _resv_time_key(info.get("time_hhmm"))
    try:
        with _db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM reservations WHERE status IN ('PENDING','CONFIRMED') "
                "AND COALESCE(resv_date,?)=? ORDER BY id DESC", (rd, rd)).fetchall()]
    except Exception as e:
        print(f"[resv] เช็คจองซ้ำไม่ได้: {e}", flush=True)
        return None
    # กรองในไพธอน ไม่ใช่ใน SQL — ต้อง normalize ก่อนเทียบ ซึ่ง SQL ทำให้ไม่ได้
    # (วันเดียวมีจองไม่กี่สิบใบ ไม่ใช่ภาระ)
    for r in rows:
        if _resv_cust_key(r.get("customer")) != cust:
            continue
        if _resv_people_key(r.get("people")) != want_people:
            continue
        if _resv_table_key(r.get("table_no")) != want_table:
            continue
        # ⚠️ เวลาใช้ 'แยกใบ' ได้เฉพาะเมื่อรู้ทั้งสองข้าง — ข้างใดข้างหนึ่งว่าง = 'ไม่รู้' ไม่ใช่ 'คนละเวลา'
        # resv_datetime เก็บจาก info['datetime'] ซึ่งพรอมป์ตระบุว่า 'ถ้ามี' → ว่างได้จริง
        # ถ้าเทียบตายตัวจะกลายเป็น 'ไม่รู้เวลา = คนละใบ' → ด่านกันซ้ำพังหนักกว่าเดิม (กติกา 0 ≠ ไม่รู้)
        t_old = _resv_time_key(r.get("resv_datetime"))
        if t_old and want_time and t_old != want_time:
            continue
        return r
    return None


def _valid_ymd(s) -> bool:
    if not s:
        return False
    try:
        datetime.strptime(str(s), "%Y-%m-%d")
        return True
    except Exception:
        return False


def _sane_resv_date(rd):
    """รับ 'วันที่จอง' เฉพาะที่เป็นไปได้ — คืน None ถ้าไม่สมเหตุผล (= ยังไม่รู้วัน → ต้องถามกลับ)

    จองคือเรื่อง **อนาคต**: ย้อนหลังได้แค่ RESV_PAST_GRACE_DAYS วัน (พิมพ์ '29/8' ตอนดึกของ 30/8)
    และล่วงหน้าไม่เกิน RESV_AHEAD_MAX_DAYS วัน

    ⚖️ ของเดิมเส้นจองตรวจแค่ `_valid_ymd` = **รูปแบบถูก** เท่านั้น ไม่ได้ตรวจว่า 'เป็นไปได้ไหม'
    ต่างจากเส้นเจ้าหนี้ (`_sane_doc_date` §3.12) และเส้นสลิป (`_sane_slip_dt` §3.25)
    → ถ้า AI คิดปี/เดือนเพี้ยน (เช่น พ.ศ.→ค.ศ. พลาด ได้ 2024 หรือ '16/7' ของปีที่แล้ว) วันนั้นลง DB ได้สบาย
    แล้ว **จองหายเงียบ 2 ทาง**:
      1) วันอยู่ในอดีต → ไม่โผล่ในสรุป 'จองวันนี้' (query resv_date = วันนี้) และ `_cleanup_old_data`
         ลบทิ้งทันทีที่เก่าเกิน RESV_KEEP_DAYS (ปีเพี้ยน = โดนลบรอบถัดไปเลย)
      2) วันอยู่อนาคตไกล → ไม่โผล่ทั้งสรุปวันนี้และวันงานจริง
    ทั้งสองทาง **ไม่มีใครได้ยินเสียงอะไรเลย** — พนักงานเห็นการ์ดเด้งก็คิดว่าจองเข้าแล้ว
    📌 เพราะงั้นตรงนี้ต้องคืน None ไม่ใช่ 'เดาเป็นวันนี้': ปลายทาง (`handle_reservation_text`)
       จะถามวันที่กลับให้ชัด — จองผิดวันแย่กว่าถามเพิ่มหนึ่งคำถาม"""
    if not _valid_ymd(rd):
        return None
    try:
        d = datetime.strptime(str(rd), "%Y-%m-%d").date()
    except ValueError:
        return None
    today = datetime.now(TZ).date()
    delta = (d - today).days
    if delta < -RESV_PAST_GRACE_DAYS or delta > RESV_AHEAD_MAX_DAYS:
        print(f"[resv] ⚠️ วันจอง {rd!r} เป็นไปไม่ได้ (ห่างจากวันนี้ {delta} วัน) "
              f"→ ทิ้งวันนั้น แล้วถามวันที่กลับ (กันจองตกไปอยู่วันที่ไม่มีใครเห็น)", flush=True)
        return None
    return rd


def get_reservation(resv_id: int) -> dict:
    with _db() as conn:
        row = conn.execute("SELECT * FROM reservations WHERE id=?", (resv_id,)).fetchone()
    return dict(row) if row else None


def mark_reservation_confirmed(resv_id: int, confirmed_by: str):
    confirmed_at = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    with _db() as conn:
        conn.execute(
            "UPDATE reservations SET status='CONFIRMED', confirmed_by=?, confirmed_at=? WHERE id=?",
            (confirmed_by, confirmed_at, resv_id)
        )
        conn.commit()


def cancel_reservation(resv_id: int, by: str = "") -> bool:
    """ยกเลิกจอง → status=CANCELLED (หยุดย้ำเตือน + ตัดออกจากสรุป + ให้จองเนื้อหาเดิมใหม่ได้)"""
    with _db() as conn:
        cur = conn.execute(
            "UPDATE reservations SET status='CANCELLED', confirmed_by=?, confirmed_at=? "
            "WHERE id=? AND COALESCE(status,'') != 'CANCELLED'",
            (f"ยกเลิกโดย {by}"[:120], datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), resv_id))
        conn.commit()
        return (getattr(cur, "rowcount", 0) or 0) > 0


def handle_reservation_text(event, text: str, group_id: str):
    """จองวันนี้ → การ์ด+ปุ่มไปกลุ่ม staff (STAFF_GROUP_ID) คอนเฟิร์ม (รับจากกลุ่มใน RESV_GROUPS)
    จองล่วงหน้า → ส่งการ์ด+ปุ่มไปกลุ่มบาร์น้ำ (BAR_GROUP_ID) คอนเฟิร์ม จากกลุ่มไหนก็ได้
    กลุ่มต้นทางได้ 'ข้อมูลจอง (ไม่มีปุ่ม)' + เด้งผลคอนเฟิร์มกลับ
    ยกเว้นกลุ่มใน RESV_EXCLUDE_GROUPS → ไม่ยุ่งกับการจองเลย"""
    if group_id in RESV_EXCLUDE_GROUPS:
        return False
    # ข้อความ 'ค้นหา/สรุป/ยกเลิก' (สรุปจอง, รายการจอง, ยกเลิกจอง ฯลฯ) ไม่ใช่การจอง — กันโดนจับเป็นจองแล้วถามข้อมูลผิด
    _lt = text.lower().strip()
    if (_lt.startswith("สรุป") or _lt.startswith("รายการ") or _lt.startswith("เช็ค")
            or _lt.startswith("ดูจอง") or _lt.startswith("ยกเลิก")):
        return False
    in_resv = bool(RESV_GROUPS) and group_id in RESV_GROUPS
    # ทำงานถ้า: เป็นกลุ่มรับจองวันนี้ หรือ ตั้งบาร์น้ำไว้ (เพื่อรับจองล่วงหน้าจากทุกกลุ่ม)
    if not in_resv and not BAR_GROUP_ID:
        return False
    # ปกติต้องมีคำใบ้ (จอง/โต๊ะ/ลูกค้า) ถึงจะเรียก AI อ่าน — กันยิง AI ทุกข้อความในกลุ่ม
    # ⚠️ ข้อยกเว้นที่ต้องมี: ถ้าบอทเพิ่ง 'ถามข้อมูลจองที่ขาด' ในกลุ่มนี้ พนักงานมักพิมพ์ใหม่ทั้งชุด
    #    แล้ว 'ตกคำว่าจอง' ไป → ของเดิมเงียบสนิท จองหลุดทั้งใบโดยไม่มีใครรู้
    #    (เคสจริง 19/08/26 กลุ่ม Staff: บอทถามหาเวลา 15:15 → พนักงานพิมพ์ใหม่ครบทุกอย่างตอน 15:19
    #     แต่ไม่มีคำว่า 'จอง' → บอทไม่รับ จองของวันที่ 20/8 หายเงียบ)
    _uid = getattr(getattr(event, "source", None), "user_id", None) or ""
    _draft = _resv_draft_get(group_id)
    _low = text.lower()
    # คุยเรื่องขายของ/จ่ายเงิน โดยไม่มีคำว่า 'จอง/โต๊ะ' = ไม่ใช่การจอง — ตัดก่อนเปลือง AI
    # (ถ้ามีคำว่าจอง/โต๊ะ อยู่ด้วย ปล่อยผ่าน เพราะ 'จองโต๊ะ 4 คน ลูกค้าจ่ายมาแล้ว' เป็นจองจริง)
    if _resv_is_money_talk(text):
        print(f"[resv] ข้อความเรื่องขาย/จ่ายเงิน ไม่มีคำว่าจอง → ไม่ใช่การจอง group={group_id}", flush=True)
        return False
    # มีร่างค้าง แต่ข้อความใหม่ไม่ใช่คำตอบ → ไม่ต้องยิง AI ซ้ำ
    if _resv_not_an_answer(_draft, text):
        print(f"[resv] ร่างค้างอยู่ แต่ข้อความนี้ไม่ใช่คำตอบ → ข้าม group={group_id}", flush=True)
        return False
    if not any(h in _low for h in _RESV_HINTS):
        if _draft:
            pass                                     # บอทเพิ่งถามข้อมูลที่ขาด → รับคำตอบต่อได้เลย
        elif _looks_like_resv(text):
            _resv_buf_clear(group_id, _uid)          # ข้อความเดียวครบแล้ว ท่อนเก่าไม่ต้องใช้
        else:
            # ไม่ครบในข้อความเดียว → ลองต่อกับท่อนสั้นๆ ที่คนเดียวกันเพิ่งพิมพ์
            _merged = _resv_merge_text(group_id, _uid, text)
            if not _looks_like_resv(_merged):
                return False
            print(f"[resv] ต่อข้อความของคนเดียวกันแล้วเข้าข่ายจอง group={group_id} → '{_merged}'", flush=True)
            _resv_buf_clear(group_id, _uid)          # ใช้แล้วล้าง กันท่อนถัดไปยิง AI ซ้ำไม่จบ
            text = _merged
        print(f"[resv] ไม่มีคำใบ้ แต่{'มีร่างค้าง' if _draft else 'รูปแบบเข้าข่ายจอง'} → อ่านต่อ group={group_id}", flush=True)

    # ข้อความใหม่ที่ 'เป็นการจองเต็มใบในตัวเอง' → ไม่ใช่คำตอบของร่างเก่า ห้ามเอาไปต่อกัน
    # (ร่างอยู่ได้นานขึ้นเป็น 3 ชม. โอกาสที่จองใบใหม่จะมาชนร่างเก่าจึงสูงขึ้นตาม
    #  ถ้าต่อมั่ว จะได้จองที่ชื่อลูกค้าคนหนึ่งแต่โต๊ะ/เวลาของอีกคน)
    if _draft and (any(h in _low for h in _RESV_HINTS if h not in _RESV_WEAK_HINTS)
                   or _resv_signal_hits(text) >= 3):
        print(f"[resv] ข้อความใหม่เป็นจองเต็มใบ → เริ่มใบใหม่ ไม่ต่อร่างเก่า group={group_id}", flush=True)
        _resv_draft_clear(group_id)
        _draft = None

    # ต่อคำตอบใหม่เข้ากับสิ่งที่พนักงานพิมพ์ไว้รอบก่อน แล้วอ่านรวมทีเดียว
    # (พนักงานตอบสั้นๆ ได้เลย เช่น '19.30' หรือ 'โซน A' ไม่ต้องพิมพ์ใหม่ทั้งชุด)
    eff_text = f"{_draft['text']}\n{_resv_label_answer(_draft, text)}" if _draft else text

    print(f"[resv] เช็คจอง group={group_id} text={eff_text}", flush=True)
    try:
        info = extract_reservation(eff_text)
    except Exception as e:
        print(f"[resv] extract failed: {e}", flush=True)
        return False
    if not info.get("is_reservation"):
        # ⚠️ 'AI ว่าไม่ใช่จอง' กับ 'AI อ่านไม่ออก' ไม่เหมือนกัน — อย่างหลังห้ามเงียบ
        # เคสจริง 8 ก.ย. 26: 'รับจองคุณโอม 5 ท่านโต๊ะ B10 1 ทุ่ม' → JSON ถูกตัดกลางคัน → ตกมาที่ fallback
        #   ซึ่งแปลว่า 'ไม่ใช่จอง' → บอทเงียบสนิท พนักงานคิดว่าจองเข้าแล้ว = จองหลุดโดยไม่มีใครรู้
        # ถ้าข้อความหน้าตาเป็นจองชัดเจน (มีคำใบ้หนัก + สัญญาณครบ) แต่ AI ให้คำตอบไม่ได้ → ต้องบอกให้พิมพ์ใหม่
        _strong_hint = any(h in _low for h in _RESV_HINTS if h not in _RESV_WEAK_HINTS)
        if info.get("_unreadable") and _strong_hint and _resv_signal_hits(eff_text) >= 2:
            print(f"[resv] 🔴 หน้าตาเป็นจองชัดเจน แต่ AI อ่านไม่ออก → บอกให้พิมพ์ใหม่ (ห้ามเงียบ)", flush=True)
            _reply_with_mention(event,
                "⚠️ อ่านข้อความจองนี้ไม่ออก (ระบบ AI ตอบไม่ครบ) — ยังไม่ได้บันทึกจอง\n"
                "ช่วยพิมพ์ใหม่อีกครั้งครับ เช่น:\n"
                "จองคุณโอม 5 ท่าน โต๊ะ B10 วันนี้ 19:00")
            return True
        print(f"[resv] AI ว่าไม่ใช่การจอง → ข้าม", flush=True)
        return False

    # "ซักครู่/เดี๋ยว/กำลังมา/ตอนนี้/ใกล้ถึง" (walk-in จะมาเลย) = จองตอนนี้ → เวลา=ปัจจุบัน วันนี้ (ไม่ต้องถามเวลา)
    if not info.get("time_hhmm") and any(w in eff_text for w in _RESV_NOW_WORDS):
        info["time_hhmm"] = datetime.now(TZ).strftime("%H:%M")
        info["is_advance"] = False
        info["date"] = info.get("date") or "วันนี้"
        if not _sane_resv_date(info.get("resv_date")):   # ไม่มีวัน/วันเพี้ยน → ทับด้วยวันนี้ (ข้อความบอกชัดว่ามาเลย)
            info["resv_date"] = datetime.now(TZ).date().isoformat()
        print(f"[resv] 'ซักครู่/เดี๋ยว/กำลังมา' = จองตอนนี้ → เวลา {info['time_hhmm']} วันนี้", flush=True)

    # 'เย็นนี้' = 17:00 ตามที่เจ้าของนิยาม (30 พ.ย. 69) → ลงให้เลย ไม่ต้องถามซ้ำ
    _vague_word, _vague_time = _resv_fill_vague_time(info, eff_text)
    if _vague_word:
        print(f"[resv] '{_vague_word}' = {_vague_time} (นิยามของร้าน) → ไม่ต้องถามเวลา", flush=True)

    is_advance = bool(info.get("is_advance"))
    # กลุ่มไม่ได้เปิดรับจองวันนี้ และไม่ใช่จองล่วงหน้า → ไม่ทำอะไร
    if not in_resv and not is_advance:
        print(f"[resv] กลุ่มไม่อยู่ใน RESV_GROUPS และไม่ใช่จองล่วงหน้า → ข้าม", flush=True)
        return False

    info["phone"] = booking_tables.find_phone(eff_text) or None
    requested_by = get_display_name(event.source)
    # จองให้ตัวเอง: ไม่มีชื่อลูกค้า แต่ใช้สรรพนามแทนตัว (กู/ผม/ฉัน/เรา/หนู) → ใช้ชื่อคนแจ้งจองเป็นชื่อลูกค้า
    if not info.get("customer") and any(w in eff_text for w in ("กู", "ผม", "ฉัน", "เรา", "หนู", "ข้า", "ชั้น", "ตัวเอง")):
        info["customer"] = requested_by

    # พนักงานเขียนวันที่มาตรงๆ (29/8 หรือ 'วันที่ 6') → ใช้ค่านั้น ไม่ต้องพึ่งการบวกวันของ AI
    # เรียง 'มีสแลช' ก่อน เพราะบอกเดือนมาด้วย = ข้อมูลครบกว่า 'บอกแต่เลขวัน'
    _td = (_resv_daymonth_from_text(eff_text) or _resv_date_from_text(eff_text)
           or _resv_day_only_from_text(eff_text))
    if _td and _td != info.get("resv_date"):
        print(f"[resv] ใช้วันที่ที่เขียนมาในข้อความ {_td} (AI ให้ {info.get('resv_date')}) group={group_id}", flush=True)
        info["resv_date"] = _td
        info["is_advance"] = _td != datetime.now(TZ).date().isoformat()

    # ── ด่านวันจอง: "รูปแบบถูก" ไม่พอ ต้อง "เป็นไปได้" ด้วย ──
    # วันจองที่เพี้ยนไปอดีต/อนาคตไกล = จองหายเงียบ (ไม่โผล่สรุปวันนี้ + cleanup ลบทิ้ง) ดู _sane_resv_date
    # ทิ้งวันนั้นแล้วปล่อยให้ตกไปที่ missing 'date' ข้างล่าง = ถามวันที่กลับ — ห้ามเดาเป็นวันนี้เอง
    if info.get("resv_date") and not _sane_resv_date(info["resv_date"]):
        info["resv_date"] = None

    # ไม่มีคำว่า คน/ท่าน/จำนวน ในข้อความเลย แต่ AI ให้จำนวนคนมา = น่าจะหยิบเลขโต๊ะมา → ทิ้ง แล้วถามแทน
    if info.get("people") and not _people_is_trustworthy(eff_text):
        print(f"[resv] ข้อความไม่มีหน่วยคน แต่ AI ให้ '{info['people']}' → น่าจะเป็นเลขโต๊ะ ทิ้งแล้วถาม group={group_id}", flush=True)
        info["people"] = None

    # AI ไม่ได้ดึงช่องโต๊ะมา แต่ในข้อความมีรหัสโต๊ะชัดๆ → เติมให้เอง อย่าไปถามซ้ำ
    # (ถามสิ่งที่เขาพิมพ์มาแล้ว = พนักงานเสียความเชื่อมั่นในบอทเร็วที่สุด)
    if not info.get("table"):
        _t = _table_from_text(eff_text)
        if _t:
            info["table"] = _t
            print(f"[resv] เติมโซนจากรหัสในข้อความ → {_t} group={group_id}", flush=True)

    # ── เช็คข้อมูลให้ครบ: 1.ชื่อ 2.จำนวนคน 3.เวลา 4.โซน — ถ้าขาดให้ถามกลับ ยังไม่บันทึก ──
    missing = []
    if not info.get("customer"):  missing.append("customer")
    if not info.get("people"):    missing.append("people")
    # วันและเวลา: ต้องได้ 'วันที่จริง' (resv_date) — ถ้า AI แปลงวันไม่ได้/ไม่มั่นใจ ให้ถามวันที่ให้ชัด
    if not _valid_ymd(info.get("resv_date")): missing.append("date")
    if not info.get("time_hhmm"):             missing.append("time")
    if not info.get("table"):     missing.append("table")
    if missing:
        rounds = (_draft or {}).get("rounds", 0) + 1
        _prev_ask = (_draft or {}).get("last_ask") or ""
        print(f"[resv] ข้อมูลไม่ครบ ขาด {missing} (รอบ {rounds}) → ถามกลับ", flush=True)
        # ถามวนไม่จบ = กวนกลุ่ม + เปลือง AI → ครบโควตารอบแล้วยอมแพ้ พร้อมบอกวิธีที่ชัวร์
        if rounds > RESV_FOLLOWUP_MAX_ROUNDS:
            _resv_draft_clear(group_id)
            _reply_with_mention(event, "🙏 ขอโทษครับ ผมยังจับข้อมูลไม่ครบ รบกวนพิมพ์ใหม่ทีเดียวแบบนี้ครับ\n"
                                       "จองโต๊ะ คุณเอ 4 คน วันนี้ 2 ทุ่ม โซน A")
            return True
        _resv_draft_set(group_id, eff_text, rounds, asked=missing, last_ask=_prev_ask)
        # โชว์สิ่งที่จับได้แล้วด้วย จะได้รู้ว่าบอทเข้าใจถูกไหม แล้วถามเฉพาะที่ขาด
        got = []
        if info.get("customer"): got.append(f"ชื่อ {info['customer']}")
        if info.get("people"):
            _p = str(info["people"]).strip()          # AI คืนมาพร้อมหน่วยแล้วบ้าง ('2 ท่าน') → อย่าต่อซ้ำ
            got.append(_p if re.search(r"ท่าน|คน|ที่นั่ง", _p) else f"{_p} ท่าน")
        if _valid_ymd(info.get("resv_date")): got.append(_resv_when_label({"resv_date": info["resv_date"]}))
        if info.get("time_hhmm"): got.append(f"{info['time_hhmm']} น.")
        if info.get("table"):     got.append(f"โซน {info['table']}")
        # ช่องเวลาถามตามคำที่ลูกค้าใช้ ('เย็นนี้' → เสนอ 17:00/18:00/19:00) ช่องอื่นถามตามเดิม
        qs = [f"{i+1}) " + (_resv_ask_time(eff_text) if m == "time" else _RESV_ASK[m])
              for i, m in enumerate(missing)]
        body = (("รับจองแล้วครับ " + " · ".join(got) + "\n" if got else "") +
                ("ขอถามเพิ่มอีก " + ("ข้อเดียว" if len(qs) == 1 else f"{len(qs)} ข้อ") + "ครับ\n") +
                "\n".join(qs) +
                "\n\n(ตอบสั้นๆ ได้เลยครับ ไม่ต้องพิมพ์ใหม่ทั้งหมด)")
        # ถามคำถามเดิมเป๊ะๆ ซ้ำ = ไม่มีข้อมูลใหม่เข้ามา ถามไปก็ได้คำตอบเดิม
        # เคสจริง 22/08/26 กลุ่ม Staff 00:04: การ์ดคำถามชุดเดียวกันเด้ง 2 รอบติด (กลุ่ม 43 คน)
        # → เงียบไว้ แต่ยังนับรอบ พอครบโควตาค่อยบอกวิธีพิมพ์ใหม่ทีเดียว (เตือนครั้งเดียว ไม่ใช่ทุกข้อความ)
        if body == _prev_ask:
            print(f"[resv] คำถามเดิมเป๊ะ ไม่มีข้อมูลใหม่ → ไม่ถามซ้ำ (รอบ {rounds}) group={group_id}", flush=True)
            return True
        _resv_draft_set(group_id, eff_text, rounds, asked=missing, last_ask=body)
        _reply_with_mention(event, body)
        return True

    _resv_draft_clear(group_id)   # ข้อมูลครบแล้ว ปิดร่าง (กันยิง AI ให้ข้อความอื่นที่ตามมา)

    # ── เช็คเวลาจองอยู่ในเวลาเปิดร้าน (11:00–00:00) ไหม — นอกเวลาแค่ 'เตือน' ไม่บล็อก ──
    tmin = _parse_hhmm(info.get("time_hhmm"))
    time_warn = "" if _within_open_hours(tmin) else \
        f"\n⚠️ เวลา {info.get('time_hhmm')} อยู่นอกเวลาเปิดร้าน (11:00–00:00) โปรดตรวจสอบ"

    # ปลายทางการ์ด+ปุ่มคอนเฟิร์ม (ใครเป็นคนกดยืนยันจอง):
    #  - จองวันนี้     → กลุ่ม staff (= กลุ่มส่งสลิป) เป็นคนคอนเฟิร์ม
    #  - จองล่วงหน้า   → กลุ่มบาร์น้ำ เป็นคนคอนเฟิร์ม
    # ถ้ากลุ่มต้นทาง = กลุ่มที่ต้องคอนเฟิร์มอยู่แล้ว → การ์ดขึ้นในกลุ่มเดิม (reply)
    # ถ้าไม่ใช่ → กลุ่มต้นทางได้ 'ข้อมูลจอง (ไม่มีปุ่ม)' + การ์ด+ปุ่มไปกลุ่มที่คอนเฟิร์ม แล้วเด้งผลยืนยันกลับ
    # กัน 'จองซ้ำ' จาก webhook redelivery (LINE ส่ง event เดิมซ้ำเมื่อ bridge timeout) — ข้อความเดียวกัน = บันทึกครั้งเดียว
    _mid = getattr(getattr(event, "message", None), "id", None)
    if not _msg_once(_mid, "resv"):
        print(f"[resv] ข้ามจองซ้ำ (webhook redelivery) msg={_mid}", flush=True)
        return True
    # กันจองซ้ำ 'เนื้อหาเดียวกัน' (พิมพ์จองเดิมใหม่หลายรอบ) — คนละ message_id แต่ลูกค้า/โต๊ะ/วันเดียวกัน
    _dup_resv = _find_dup_reservation(info)
    if _dup_resv:
        print(f"[resv] จองซ้ำกับ #{_dup_resv['id']} (ลูกค้า/โต๊ะ/วันเดียวกัน) → ไม่บันทึกซ้ำ", flush=True)
        _reply_with_mention(event,
            f"⚠️ จองนี้ซ้ำกับ #{_dup_resv['id']} ที่มีอยู่แล้ว — ไม่บันทึกซ้ำ\n"
            f"👤 {_dup_resv.get('customer')} · {_dup_resv.get('people') or '-'} · โต๊ะ {_dup_resv.get('table_no') or '-'}\n"
            f"(ถ้าตั้งใจจองเพิ่มจริง ให้ระบุ 'โต๊ะ' หรือ 'เวลา' ให้ต่างจากเดิม)")
        return True
    dest = (BAR_GROUP_ID if is_advance else STAFF_GROUP_ID) or group_id
    resv_id = save_reservation(group_id, requested_by, info, text, dest)
    detail = _resv_detail_lines(info)
    time_warn += _resv_clash_warn(resv_id)   # โต๊ะชนกับใบอื่นวันเดียวกัน → ต่อท้ายทุกช่องทางที่ตอบ
    # 🔴 ห้ามเงียบ — เวลาที่ 'ตีความมา' ต้องบอกว่ามาจากไหน พร้อมวิธีแก้ที่พิมพ์ตามได้
    if _vague_word:
        time_warn += (f"\n\n🕕 '{_vague_word}' = เข้าได้ตั้งแต่ {_vague_time} น. {_RESV_OPEN_SUFFIX} "
                      f"(เวลาที่ร้านพร้อมบริการ)\n"
                      f"   ถ้าลูกค้านัดเวลาแน่นอน พิมพ์:  ยกเลิกจอง {resv_id}  แล้วจองใหม่พร้อมระบุเวลา")
    head = "📅 จองล่วงหน้า" if is_advance else "🔔 จองโต๊ะ"

    detail_msg = TextSendMessage(
        text=f"{head}ใหม่ #{resv_id}\nจากคุณ {requested_by}\n─────────────────\n{detail}{time_warn}")
    confirm_msg = _resv_confirm_card(resv_id, head)

    dest_name = "กลุ่มบาร์น้ำ" if is_advance else "กลุ่ม staff"
    print(f"[resv] จอง #{resv_id} advance={is_advance} → การ์ดที่ {dest} ({dest_name})", flush=True)
    if dest == group_id:
        line_bot_api.reply_message(event.reply_token, [detail_msg, confirm_msg])
    else:
        # push การ์ดไปกลุ่มที่คอนเฟิร์ม — ถ้าล้ม (เช่น เอดไม่อยู่ในกลุ่มนั้น) 'ห้ามเงียบ':
        # ยังบันทึกจองแล้ว → ตอบกลุ่มต้นทางพร้อมการ์ดให้กดยืนยัน 'ที่นี่' แทน (กันจองหาย)
        try:
            _push(dest, [detail_msg, confirm_msg])
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text=f"📤 ส่งจอง #{resv_id} ให้{dest_name}คอนเฟิร์มแล้ว รอยืนยัน\n─────────────────\n{detail}{time_warn}"))
        except Exception as e:
            print(f"[resv] push การ์ดไป {dest} ({dest_name}) ล้ม: {e} — ตอบการ์ดที่กลุ่มต้นทางแทน", flush=True)
            line_bot_api.reply_message(event.reply_token, [
                TextSendMessage(text=f"⚠️ ส่งการ์ดไป{dest_name}ไม่ได้ (เอดอาจยังไม่อยู่ในกลุ่มนั้น) — จอง #{resv_id} บันทึกแล้ว กดยืนยันที่นี่ได้เลย\n─────────────────\n{detail}{time_warn}"),
                confirm_msg])
    # เด้งแจ้งเตือน/ยืนยัน 'เฉพาะกลุ่มต้นทาง + กลุ่มที่คอนเฟิร์ม (staff/บาร์น้ำ)' เท่านั้น
    # ไม่เด้งสำเนาไปกลุ่มอื่น (เช่น Sound) — จองจากกลุ่มไหนแจ้งกลุ่มนั้น (ตามที่เจ้าของสั่ง 2026-07-28)
    return True


def _resv_is_advance(resv: dict) -> bool:
    """จองล่วงหน้า = วันงาน (resv_date) เป็นวันหลังวันที่แจ้งจอง (created_at); ไม่มี resv_date/วันเดียวกัน = จองวันนี้"""
    rd = resv.get("resv_date")
    return bool(rd) and rd > (resv.get("created_at") or "")[:10]


def _resv_broadcast_info(resv_id: int, head: str, detail: str, skip_group: str = None):
    """แผน B: เด้ง 'ข้อมูลจอง (ไม่มีปุ่มคอนเฟิร์ม)' ให้กลุ่มใน RESV_INFO_GROUPS (บาร์น้ำ/sound) รับรู้
    push ผ่าน OA ของกลุ่มนั้น (ตาม OA_ROUTE); คอนเฟิร์มยังทำที่กลุ่มรับจองที่เดียว — กลุ่มพวกนี้แค่ดู
    หมายเหตุ: เรียกเฉพาะ 'จองล่วงหน้า' เท่านั้น (จองวันนี้ไม่ broadcast) — เช็คที่ call site"""
    if not RESV_INFO_GROUPS:
        return
    detail = re.sub(r"\n?📞 โทร: \d+", "", detail)   # กลุ่มที่แค่รับรู้ (บาร์น้ำ/ซาวด์) ไม่ต้องเห็นเบอร์ลูกค้า
    msg = TextSendMessage(text=f"{head} #{resv_id}\n─────────────────\n{detail}")
    for g in RESV_INFO_GROUPS:
        if g == skip_group or _group_left(g) or g in IGNORE_GROUPS:
            continue
        try:
            _push(g, msg)
        except Exception as e:
            print(f"[resv] เด้งข้อมูลจอง → {g} ล้มเหลว: {e}", flush=True)


def _resv_confirm_card(resv_id: int, head: str = "🔔 จองโต๊ะ") -> TemplateSendMessage:
    """การ์ดปุ่มคอนเฟิร์มการจอง (ใช้ทั้งตอนจองใหม่และตอนแจ้งเตือนซ้ำ)
    ไม่ใส่ display_text เพราะ LINE จะ echo ทุกครั้งที่กด ทำให้ตอนกดซ้ำดูเหมือนคอนเฟิร์มสำเร็จ"""
    return TemplateSendMessage(
        alt_text=f"ยืนยันการจอง #{resv_id}",
        template=ButtonsTemplate(
            title=f"{head} #{resv_id}",
            text="กดยืนยันเมื่อรับจองเรียบร้อย",
            actions=[PostbackAction(
                label="✅ คอนเฟิร์มการจอง",
                data=f"confirm_resv:{resv_id}",
            )],
        ),
    )


def handle_reservation_confirm(event, resv_id: int):
    resv = get_reservation(resv_id)
    if not resv:
        line_bot_api.reply_message(event.reply_token,
            TextSendMessage(text=f"❓ ไม่พบการจอง #{resv_id}"))
        return

    confirmer = get_display_name(event.source)
    detail = _resv_detail_lines(resv)
    pressed_group = getattr(event.source, "group_id", getattr(event.source, "user_id", None))

    if resv["status"] == "CONFIRMED":
        # จองคอนเฟิร์มไปแล้ว + มีคนกดปุ่มซ้ำ → 'เงียบ' ไม่ตอบเตือน (ตามที่เจ้าของสั่ง กันข้อความรก)
        print(f"[resv] จอง #{resv_id} ถูกคอนเฟิร์มแล้ว มีคนกดซ้ำ — ข้ามเงียบๆ", flush=True)
        return

    mark_reservation_confirmed(resv_id, confirmer)
    # ตอบในกลุ่มที่กดปุ่มคอนเฟิร์ม
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=f"✅ การจอง #{resv_id} คอนเฟิร์มแล้ว!\nโดย {confirmer}\n─────────────────\n"
             f"ผู้แจ้งจอง: {resv.get('requested_by','-')}\n{detail}"))

    # แจ้งกลับกลุ่มต้นทาง ถ้าต่างจากกลุ่มที่กด
    #  - จองล่วงหน้า: บาร์น้ำกด → แจ้งกลับกลุ่มที่แจ้ง
    #  - จองวันนี้: staff กด → แจ้งกลับกลุ่มที่แจ้ง
    # ถ้าต้นทาง = กลุ่มที่กด (จองในกลุ่มเดียวกัน) → ไม่ต้องแจ้งซ้ำ
    origin = resv.get("origin_group_id")
    if origin and origin != pressed_group:
        by_name = "บาร์น้ำ" if _resv_is_advance(resv) else "staff"
        kind = "จองล่วงหน้า" if _resv_is_advance(resv) else "จอง"
        try:
            _push(origin, TextSendMessage(
                text=f"✅ {kind} #{resv_id} ที่แจ้งไว้ {by_name}คอนเฟิร์มแล้ว!\n"
                     f"โดย {confirmer}\n─────────────────\n{detail}"))
        except Exception as e:
            print(f"[resv] notify origin failed: {e}", flush=True)



def _touch_reminded(resv_id: int, when: str):
    with _db() as conn:
        conn.execute("UPDATE reservations SET reminded_at=? WHERE id=?", (when, resv_id))
        conn.commit()


def _resv_remind_due(r: dict, now, interval_min: int) -> bool:
    """จองนี้ถึงเวลาย้ำเตือนไหม
    ⏰ ตื๊อทุกจองที่ยัง PENDING (ทั้งจองวันนี้และจองล่วงหน้า) — ตื๊อ 'ตั้งแต่ตอนรับจอง'
    ทุก interval_min นาที ภายใน RESV_NAG_MAX_HOURS ชม.แรกนับจากตอนสร้าง (กันตื๊อไม่จบ/ข้ามวัน)
    → จองล่วงหน้าจึงถูกคอนเฟิร์มตั้งแต่รับจอง แล้วยังโผล่ในสรุปรอบเช้าวันงานอีกครั้ง"""
    if r.get("origin_group_id") == "pos":
        return False      # จองจากฟอร์ม/POS: แคชเชียร์เห็นและยืนยันใน POS ไม่ตื๊อในกลุ่ม (กินโควตาข้อความ)
    notify = r.get("notify_group_id")
    if not notify or notify in IGNORE_GROUPS or _group_left(notify):
        return False
    try:
        last_dt    = datetime.strptime(r.get("reminded_at") or r.get("created_at"), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        created_dt = datetime.strptime(r.get("created_at"), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except Exception:
        return False
    if RESV_NAG_MAX_HOURS and (now - created_dt).total_seconds() > RESV_NAG_MAX_HOURS * 3600:
        return False                          # เกินกรอบตื๊อจากตอนสร้าง → หยุด (ครอบทั้งจองวันนี้/ล่วงหน้า)
    if (now - last_dt).total_seconds() < interval_min * 60:
        return False
    return True


def _reservation_reminder_loop():
    """แจ้งเตือนการจองที่ยัง PENDING ซ้ำในกลุ่มที่ส่งการ์ดไว้ — ทั้งจองวันนี้และจองล่วงหน้า
    ทุก RESV_NAG_INTERVAL_MIN นาที (ทุกช่วงเวลาเท่ากัน) จนกว่าจะคอนเฟิร์ม/เกิน RESV_NAG_MAX_HOURS จากตอนรับจอง"""
    while True:
        if _in_deep_quiet():
            time.sleep(1800)   # เงียบลึก (ดึก–เช้า) → นอนยาว ไม่ query จอง ปล่อย Neon หลับ; ตื่นมาเช็คนาฬิกาใหม่
            continue
        time.sleep(RESV_LOOP_SEC)
        try:
            now      = datetime.now(TZ)
            interval = RESV_NAG_INTERVAL_MIN      # นาที (เท่ากันทุกช่วงเวลา)
            try:
                with _db() as conn:
                    rows = [dict(r) for r in conn.execute(
                        "SELECT * FROM reservations WHERE status=?", ("PENDING",)).fetchall()]
            except Exception:
                continue   # storage ยังไม่พร้อม → ข้ามรอบนี้
            for r in rows:
                if not _resv_remind_due(r, now, interval):
                    continue
                notify = r.get("notify_group_id")
                try:
                    _push(notify, [
                        TextSendMessage(text=f"⏰ ย้ำเตือน: การจอง #{r['id']} ยังไม่มีใครคอนเฟิร์ม!\n"
                                             f"─────────────────\n{_resv_detail_lines(r)}"),
                        _resv_confirm_card(r["id"]),
                    ])
                    _touch_reminded(r["id"], now.strftime("%Y-%m-%d %H:%M:%S"))
                    print(f"[resv] ย้ำเตือนจอง #{r['id']} → {notify} (ทุก {interval} นาที)", flush=True)
                except Exception as e:
                    print(f"[resv] reminder push failed #{r['id']}: {e}", flush=True)
        except Exception as e:
            print(f"[resv] reminder loop error: {e}", flush=True)


def _pos_payables_push_loop():
    """ส่งยอดเจ้าหนี้ค้างจ่ายรวม (ทุกกลุ่ม PAYABLE_GROUPS) ขึ้นฐาน POS ทุก 10 นาที ให้หน้าสรุปยอด Easy POS แสดง
    ใช้ role mcp_writer เดิม (POS_WRITE_DATABASE_URL) เรียกได้แค่ฟังก์ชัน public.bot_payables_put
    (saiyangsoi4-pos: /mnt/.../payables-snapshot.sql) · ไม่ตั้ง env = ไม่ทำอะไร · ล้ม = log แล้วรอบหน้าลองใหม่"""
    url = os.environ.get("POS_WRITE_DATABASE_URL", "").strip()
    if not url or not PAYABLE_GROUPS:
        return
    import psycopg2 as _pg
    last = None
    while True:
        try:
            total = round(sum(_payable_outstanding(g) for g in PAYABLE_GROUPS), 2)
            with _db() as conn:
                bills = conn.execute(
                    "SELECT COUNT(*) c FROM payable_bills WHERE amount - COALESCE(paid,0) > 0.005 AND group_id IN (%s)"
                    % ",".join("?" * len(PAYABLE_GROUPS)), list(PAYABLE_GROUPS)).fetchone()["c"]
            if (total, bills) != last:
                c = _pg.connect(url, connect_timeout=10, options="-c statement_timeout=15000")
                try:
                    with c.cursor() as cur:
                        cur.execute("SELECT public.bot_payables_put(%s, %s, now())", (max(total, 0), int(bills)))
                        r = cur.fetchone()[0]
                    c.commit()
                finally:
                    c.close()
                last = (total, bills)
                print(f"[pos-payables] ส่งยอดค้างจ่าย {total:,.2f} ({bills} บิล) → {r}", flush=True)
        except Exception as e:
            print(f"[pos-payables] ส่งไม่สำเร็จ: {str(e)[:150]}", flush=True)
        time.sleep(600)


# ── จองโต๊ะออนไลน์ (29 ธ.ค. 69): ลิงก์ฟอร์มในแชท · เชื่อมจองกับ POS · แจ้งผลลูกค้า ─────────────
# ทั้งหมดปิดอยู่จนกว่าจะตั้ง env: BOOK_FORM_URL (ลิงก์ฟอร์ม) · BOOK_SYNC=1 (เชื่อม POS · ใช้ POS_WRITE_DATABASE_URL เดิม)
#   Messenger: FB_PAGE_TOKEN · FB_APP_SECRET · FB_VERIFY_TOKEN · FB_TESTERS (ช่วงทดลอง) · FB_FAQ_TEXT (ข้อความปุ่มที่ Meta ตอบเอง)
BOOK_FORM_URL = os.environ.get("BOOK_FORM_URL", "").strip().rstrip("/")
BOOK_SYNC     = os.environ.get("BOOK_SYNC", "").strip() == "1"
BOOK_SYNC_SEC = int(os.environ.get("BOOK_SYNC_SEC", "60"))
FB_PAGE_TOKEN = os.environ.get("FB_PAGE_TOKEN", "").strip()
FB_APP_SECRET = os.environ.get("FB_APP_SECRET", "").strip()
FB_VERIFY_TOKEN = os.environ.get("FB_VERIFY_TOKEN", "").strip()
FB_APP_ID = os.environ.get("FB_APP_ID", "1509136978073060").strip()      # แอป Saiyang Booking (เลขแอปไม่ใช่ความลับ)
FB_GRAPH = os.environ.get("FB_GRAPH", "https://graph.facebook.com/v23.0").rstrip("/")


def _fb_message(text: str) -> dict:
    """ข้อความที่มีลิงก์ฟอร์มจอง → ปุ่ม 'จองโต๊ะ' ให้กดแทนลิงก์ยาว · อย่างอื่นเป็นข้อความธรรมดา"""
    m = re.search(r"\n?" + re.escape(BOOK_FORM_URL) + r"/f[0-9a-f]{16}(?=\s|$)", text) if BOOK_FORM_URL else None
    if not m:
        return {"text": text}
    body = (text[:m.start()] + text[m.end():]).replace("ได้ที่ลิงก์นี้ค่ะ", "ได้เลยค่ะ กดปุ่มด้านล่าง")
    return {"attachment": {"type": "template", "payload": {"template_type": "button", "text": body.strip()[:640],
            "buttons": [{"type": "web_url", "title": "จองโต๊ะ", "url": m.group(0).strip()}]}}}


def _fb_send(psid: str, text: str):
    def post(message):
        return requests.post(f"{FB_GRAPH}/me/messages", timeout=15, headers={"Authorization": f"Bearer {FB_PAGE_TOKEN}"},
                             json={"recipient": {"id": psid}, "messaging_type": "RESPONSE", "message": {**message, "metadata": "syp4-book"}})
    msg = _fb_message(text)
    r = post(msg)
    if r.status_code != 200 and "attachment" in msg:
        r = post({"text": text})             # ปุ่มใช้ไม่ได้ → ส่งเป็นลิงก์แบบเดิม
    if r.status_code != 200:
        raise RuntimeError(f"Messenger HTTP {r.status_code}: {r.text[:150]}")


_booking_chat = booking_customer.BookingChat(
    db=_db, form_url=BOOK_FORM_URL, send_line=lambda uid, text: _push(uid, TextSendMessage(text=text)),
    send_fb=_fb_send if FB_PAGE_TOKEN else None, shop_phone=os.environ.get("SHOP_PHONE", "").strip(),
    fb_skip=[x.strip() for x in os.environ.get("FB_FAQ_TEXT", "").split(",")],
    fb_testers=[x.strip() for x in os.environ.get("FB_TESTERS", "").split(",") if x.strip()],
    fb_answer=os.environ.get("FB_ANSWER", "1").strip() != "0", fb_app_id=FB_APP_ID,      # เจ้านายแจ้ง 29/12/69 18:34 พิมพ์จองแล้วเงียบ (AI ของ Meta ไม่ตอบ) → บอทตอบเรื่องจองเอง
    refresh=lambda: _booking_sync.run_once() if BOOK_SYNC else None, fb_public=lambda: _get_meta("fb_book_public") == "1")


_fb_seen = {}      # นับเหตุการณ์จาก Messenger ตั้งแต่บอทเปิด (ไว้ไล่ปัญหา ไม่มีข้อความลูกค้า)
FB_FIELDS = "messages,message_echoes,messaging_postbacks,messaging_referrals,standby"


def _fb_webhook_setup() -> str:
    """ตั้ง Webhooks ของแอป Meta จากบอทเลย (แทนการกดในหน้าเว็บ) + บอกว่ารหัสเป็นของเพจไหน กันผูกผิดเพจ"""
    h = {"Authorization": f"Bearer {FB_PAGE_TOKEN}"}
    say = lambda r: str((r.json().get("error") or {}).get("message") or r.status_code)[:180]
    try:
        app_id = FB_APP_ID
        at = {"Authorization": f"Bearer {app_id}|{FB_APP_SECRET}"}
        r = requests.get(f"{FB_GRAPH}/debug_token", params={"input_token": FB_PAGE_TOKEN}, headers=at, timeout=15)
        if r.status_code != 200:
            return f"❌ App secret ไม่ตรงกับแอป {app_id}: {say(r)}"
        d = r.json().get("data") or {}
        if not d.get("is_valid"):
            return f"❌ รหัสเพจใช้ไม่ได้: {str((d.get('error') or {}).get('message') or 'หมดอายุหรือถูกยกเลิก')[:150]}"
        miss = [x for x in ("pages_messaging",) if x not in (d.get("scopes") or [])]
        out = [("✅" if d.get("type") == "PAGE" and not miss else "❌") + f" รหัสเพจ: ชนิด {d.get('type')} เลขเพจ {d.get('profile_id') or '-'}"
               + (f" ขาดสิทธิ์ {', '.join(miss)}" if miss else "") + (" หมดอายุ " + datetime.fromtimestamp(d["expires_at"], TZ).strftime("%d/%m/%Y %H:%M") if d.get("expires_at") else " ไม่มีวันหมดอายุ")]
        base = (os.environ.get("RENDER_EXTERNAL_URL") or "https://line-slip-bot-1-iq8e.onrender.com").rstrip("/")
        r = requests.post(f"{FB_GRAPH}/{app_id}/subscriptions", timeout=30, headers={**at},
                          json={"object": "page", "callback_url": f"{base}/fb/webhook", "verify_token": FB_VERIFY_TOKEN, "fields": FB_FIELDS})
        out.append("✅ Webhooks ของแอป" if r.status_code == 200 else f"❌ Webhooks ของแอป: {say(r)}")
        return "\n".join(out)
    except Exception as e:
        return f"❌ ต่อ Meta ไม่ได้: {type(e).__name__}"


def _fb_setup(action: str = "link") -> str:
    """คำสั่งแอดมินใน LINE (ทำซ้ำได้): link = ผูกแอปกับเพจ · on/off = โชว์/ซ่อนปุ่มจองใน Messenger ให้ลูกค้า (เปิดหลังแอป Meta เผยแพร่แล้วเท่านั้น)"""
    if not (FB_PAGE_TOKEN and FB_APP_SECRET and FB_VERIFY_TOKEN):
        return "ยังใส่รหัส Facebook ใน Render ไม่ครบ พิมพ์ เช็คระบบจอง เพื่อดูว่าขาดตัวไหน"
    prof, pay = "messenger_profile", booking_customer.FB_BOOK
    steps = {"link": [("รับเหตุการณ์จากเพจ", "post", "subscribed_apps", {"subscribed_fields": FB_FIELDS}),
                      ("ปุ่มเริ่มต้นใช้งาน", "post", prof, {"get_started": {"payload": "start"}})],
             "on": [("ปุ่มจองโต๊ะตอนเปิดแชทใหม่", "post", prof, {"ice_breakers": [{"locale": "default", "call_to_actions": [{"question": "จองโต๊ะ", "payload": pay}]}]}),
                    ("ปุ่มจองโต๊ะในเมนูแชท", "post", prof, {"persistent_menu": [{"locale": "default", "composer_input_disabled": False, "call_to_actions": [
                        {"type": "postback", "title": "จองโต๊ะ", "payload": pay}]}]})],
             "off": [("เอาปุ่มจองโต๊ะออกจากแชท", "delete", prof, {"fields": ["ice_breakers", "persistent_menu"]})]}[action]
    h, out, good = {"Authorization": f"Bearer {FB_PAGE_TOKEN}"}, [], True
    if action == "link":
        out.append(_fb_webhook_setup())
        if out[0].startswith("❌") and "\n" not in out[0]:
            return out[0]
    for name, how, path, body in steps:
        try:
            r = getattr(requests, how)(f"{FB_GRAPH}/me/{path}", headers=h, json=body, timeout=15)
            ok = r.status_code == 200
            out.append(f"✅ {name}" if ok else f"❌ {name}: {((r.json().get('error') or {}).get('message') or r.status_code)}"[:200])
        except Exception as e:
            ok = False
            out.append(f"❌ {name}: {type(e).__name__}")
        good = good and ok
    if action == "off" or (action == "on" and good):
        _set_meta("fb_book_public", "1" if action == "on" else "0")
        out.append("✅ ลูกค้าเห็นปุ่มรับผลทาง Messenger แล้ว" if action == "on" else "✅ ซ่อนปุ่มรับผลทาง Messenger แล้ว")
    return "\n".join(out)


def _fb_auto_setup(wait: float = 25) -> str:
    """ใส่/เปลี่ยนรหัส Facebook ใน Render แล้วบอทผูกแอปกับเพจให้เองตอนเปิด (ครั้งเดียวต่อรหัสหนึ่งชุด · ไม่ผ่าน = ลองใหม่เมื่อเปิดรอบหน้า)
    ไม่เปิดปุ่มให้ลูกค้า — อันนั้นต้องสั่งเอง · wait = รอให้เว็บพร้อมก่อน เพราะ Meta จะยิงกลับมาตรวจ /fb/webhook"""
    if not (FB_PAGE_TOKEN and FB_APP_SECRET and FB_VERIFY_TOKEN):
        return "off"
    try:
        time.sleep(wait)
        sig = hashlib.sha256("|".join((FB_PAGE_TOKEN, FB_APP_SECRET, FB_VERIFY_TOKEN)).encode()).hexdigest()
        if _get_meta("fb_setup_sig") == sig:
            return "done"
        out = _fb_setup("link")
        _set_meta("fb_setup_result", out)
        if "❌" not in out:
            _set_meta("fb_setup_sig", sig)
        print("[fb] ผูกแอปกับเพจ: " + out.replace("\n", " · "), flush=True)
        return out
    except Exception as e:
        print(f"[fb] ผูกแอปกับเพจไม่สำเร็จ: {type(e).__name__}", flush=True)
        return "error"


def _is_admin_event(event) -> bool:
    """LINE_ADMIN_USER_ID ตั้งเป็นรหัสกลุ่มผู้บริหารได้ → พิมพ์ในกลุ่มนั้น = แอดมิน"""
    src = getattr(event, "source", None)
    return any(x and x in ADMIN_USER_IDS for x in (getattr(src, "user_id", ""), getattr(src, "group_id", "")))


def _pos_book_call(fn: str, args: list) -> dict:
    """เรียกฟังก์ชันจองใน POS ด้วย role mcp_writer (เรียกได้แค่ฟังก์ชันที่อนุญาต อ่านตารางตรงไม่ได้)"""
    sig = {"bot_booking_put": "%s::jsonb", "bot_bookings_pull": "%s, %s", "bot_booking_get": "%s"}.get(fn)
    if not sig:
        raise ValueError(fn)
    import psycopg2 as _pg
    c = _pg.connect(os.environ.get("POS_WRITE_DATABASE_URL", "").strip(), connect_timeout=10,
                    options="-c statement_timeout=15000")
    try:
        with c.cursor() as cur:
            cur.execute(f"SELECT public.{fn}({sig})", tuple(args))
            out = cur.fetchone()[0]
        c.commit()
        return out if isinstance(out, dict) else json.loads(out)
    finally:
        c.close()


_booking_sync = booking_sync.BookingSync(
    db=_db, tz=TZ, pos_call=_pos_book_call, get_meta=_get_meta, set_meta=_set_meta,
    dest_group=lambda adv: BAR_GROUP_ID if adv else STAFF_GROUP_ID, tell_customer=_booking_chat.tell,
    log=lambda m: print(m, flush=True))


def _book_staff_msgs(m: dict):
    return FlexSendMessage(alt_text=m["alt"], contents=m["flex"]) if "flex" in m else TextSendMessage(text=m["text"])


# การ์ดยืนยันจองในกลุ่มพนักงาน (เจ้านายสั่ง 29/12/69: ไม่มีคนเฝ้า POS ตลอด) · หน้าแก้ไขอยู่บนเว็บ POS เรียก /book/staff ของบอท
_booking_staff = booking_staff.BookingStaff(
    db=_db, tz=TZ, pos_call=_pos_book_call, sync=_booking_sync,
    push=lambda g, ms: _push(g, [_book_staff_msgs(m) for m in ms]),
    edit_url=BOOK_FORM_URL.replace("#/book", "#/bks") if "#/book" in BOOK_FORM_URL else "", secret=LINE_SECRET or "",
    log=lambda m: print(m, flush=True), chat_of=_booking_chat.chat_of)


_book_last = {"at": None, "res": {}}


def _book_health_text() -> str:
    """เจ้าของพิมพ์ 'เช็คระบบจอง' → บอกว่าส่วนไหนพร้อม ส่วนไหนยังไม่ได้ตั้ง (ไม่โชว์รหัสใดๆ)"""
    out = ["🔎 ระบบจองออนไลน์", f"{'✅' if BOOK_FORM_URL else '⚪'} ลิงก์ฟอร์มในแชท LINE: "
           + (BOOK_FORM_URL or "ยังไม่ได้ตั้ง BOOK_FORM_URL")]
    if not BOOK_SYNC:
        out.append("⚪ เชื่อม POS: ยังไม่ได้ตั้ง BOOK_SYNC=1")
    else:
        try:
            _pos_book_call("bot_bookings_pull", [int(_get_meta("book_sync_rev") or 0), _get_meta("book_sync_sig") or ""])
            out.append("✅ เชื่อม POS: ต่อได้")
        except Exception as e:
            out.append(f"❌ เชื่อม POS ไม่ได้: {str(e)[:80]}")
        bad = [k for k, v in _book_last["res"].items() if str(v).startswith("error")]
        out.append(f"   รอบล่าสุด: {_book_last['at'] or 'ยังไม่ครบรอบแรก'}" + (f" ⚠️ {', '.join(bad)} ไม่สำเร็จ" if bad else ""))
        out.append(f"{'✅' if STAFF_GROUP_ID else '❌'} แจ้งจองวันนี้ในกลุ่ม staff · {'✅' if BAR_GROUP_ID else '❌'} แจ้งจองล่วงหน้าในกลุ่มบาร์น้ำ")
    miss = [n for n, v in (("FB_PAGE_TOKEN", FB_PAGE_TOKEN), ("FB_APP_SECRET", FB_APP_SECRET),
                           ("FB_VERIFY_TOKEN", FB_VERIFY_TOKEN)) if not v]
    if miss:
        out.append("⚪ Facebook: ยังไม่ได้ตั้ง " + ", ".join(miss))
    else:
        try:
            r = requests.get(f"{FB_GRAPH}/me", params={"fields": "name"}, timeout=10,
                             headers={"Authorization": f"Bearer {FB_PAGE_TOKEN}"})
            out.append(f"✅ Facebook: เพจ {r.json().get('name', '?')}" if r.status_code == 200
                       else f"❌ Facebook: Meta ไม่รับรหัสเพจ (HTTP {r.status_code})")
        except Exception as e:
            out.append(f"❌ Facebook ต่อไม่ได้: {type(e).__name__}")
        out.append("   " + ("บอทตอบแชทเรื่องจองเอง" if _booking_chat.fb_answer else "ส่งแค่ผลการจอง (AI ของ Meta ตอบแชท)"))
        out.append("   ปุ่มจองใน Messenger: " + ("ลูกค้าเห็นแล้ว" if _get_meta("fb_book_public") == "1" else "ยังซ่อนจากลูกค้า"))
        if _booking_chat.fb_testers:
            out.append(f"   โหมดทดลอง: ตอบเฉพาะทีมร้าน {len(_booking_chat.fb_testers)} คน")
    return "\n".join(out)


_book_wake = threading.Event()      # มีคนจอง/กดการ์ด → ทำรอบเชื่อมทันที ไม่รอครบนาที (เจ้านายแจ้ง 29/12/69 ว่าดีเลย์)
BOOK_WAKE_GAP = 2                   # วินาทีขั้นต่ำระหว่างรอบ กันคนยิงถี่แล้วกวน POS


def _booking_sync_loop():
    if not (BOOK_SYNC and os.environ.get("POS_WRITE_DATABASE_URL", "").strip()):
        return
    while True:
        _book_wake.wait(1800 if _in_deep_quiet() else BOOK_SYNC_SEC)
        time.sleep(BOOK_WAKE_GAP if _book_wake.is_set() else 0)
        _book_wake.clear()             # เคลียร์ก่อนทำ: ใครกดระหว่างทำ = ได้อีกรอบ ไม่ตกหล่น
        r = _booking_sync.run_once()
        if not _in_deep_quiet():       # ดึก–เช้าไม่ปลุกพนักงาน รอบแรกหลังพ้นช่วงเงียบค่อยแจ้ง
            try:
                r["staff"] = _booking_staff.announce()
            except Exception as e:
                r["staff"] = f"error: {str(e)[:150]}"
        _book_last.update(at=datetime.now(TZ).strftime("%d/%m %H:%M:%S"), res=r)
        if any(r.values()):
            print(f"[book-sync] {r}", flush=True)


threading.Thread(target=_booking_sync_loop, daemon=True).start()       # จองโต๊ะ: บอท ↔ POS
threading.Thread(target=_fb_auto_setup, daemon=True).start()            # รหัส Facebook ชุดใหม่ → ผูกแอปกับเพจเอง
threading.Thread(target=_reservation_reminder_loop, daemon=True).start()
threading.Thread(target=_pos_payables_push_loop, daemon=True).start()   # ยอดเจ้าหนี้ → หน้าสรุป Easy POS ใน POS ร้าน
threading.Thread(target=_dining_scheduler_loop, daemon=True).start()   # คิวจับคู่บิล-สลิป (1 thread แทน Timer ต่อใบ)
threading.Thread(target=_recon_scheduler_loop, daemon=True).start()    # เดินตรวจคิวเทียบยอด POS↔จดมือ (แยกเธรด กัน POS ช้าบล็อกงานสลิป/บิล)


# ══════════════════════════════════════════════════════════════════════════════
# LINE Webhook
# ══════════════════════════════════════════════════════════════════════════════

def _slip_off(gid: str) -> bool:
    """กลุ่มนี้สั่ง 'ปิดสลิป' ไว้ไหม — ไม่ยุ่งกับสลิปเลย (ไม่เช็ค/ไม่เตือน/ไม่รายงาน/ไม่รับคำสั่งสลิป)
    ฟีเจอร์อื่น (จอง ฯลฯ) ยังทำงาน — ต่างจาก IGNORE_GROUPS ที่เมินทั้งกลุ่ม"""
    return _get_meta(f"slipoff:{gid}") == "1"


def _slip_allow():
    """allowlist 'กลุ่มรับสลิป' ที่ตั้งผ่านแชท (meta) — ถ้ามี = ใช้แทน SLIP_GROUPS env (เซ็ตเองในแอปได้ ไม่ต้องแตะ env)
    พิมพ์ 'กลุ่มนี้รับสลิป' ในกลุ่มจริง → กลุ่มนั้นเข้า allowlist, กลุ่มอื่นทั้งหมดเงียบสลิปทันที"""
    raw = _get_meta("slip_allow") or ""
    return [g for g in raw.split(",") if g]


def _slip_enabled(group_id: str) -> bool:
    """เช็คสลิป+เตือน+รายงาน เฉพาะกลุ่มรับสลิป และไม่ได้สั่ง 'ปิดสลิป'
    ลำดับ: ถ้ามี allowlist ตั้งผ่านแชท → ใช้ตัวนั้น; ไม่งั้นใช้ env SLIP_GROUPS (ว่าง=ทุกกลุ่ม)"""
    allow = _slip_allow()
    in_scope = (group_id in allow) if allow else ((not SLIP_GROUPS) or (group_id in SLIP_GROUPS))
    return in_scope and not _slip_off(group_id)


def _channel_secret_for(idx: int):
    """channel secret ของ OA ตัวที่ idx (0=หลัก/เอด, 1=OA2, ...) — ใช้ตรวจ signature ของ webhook ช่องนั้น"""
    return LINE_SECRET if idx == 0 else os.environ.get(f"LINE_CHANNEL_SECRET_{idx+1}")


def _sig_ok(secret: str, body: str, signature: str) -> bool:
    """ตรวจ X-Line-Signature = base64(HMAC-SHA256(channel_secret, body)) แบบ constant-time"""
    if not secret:
        return False
    mac = hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).digest()
    # 🪤 compare_digest โยน TypeError ถ้า str มีอักขระนอก ASCII — และ signature มาจากข้างนอก
    #    ใครยิง header ลายเซ็นเป็นภาษาไทยมาก็ทำให้ /callback ตอบ 500 ได้ (เจอตอนเขียนเทสต์ 24 ต.ค.)
    #    เทียบเป็น bytes แทน ข้อจำกัด ASCII หายไปทั้งข้อ · ยัง constant-time เหมือนเดิม
    try:
        return hmac.compare_digest(base64.b64encode(mac), (signature or "").encode("utf-8"))
    except Exception:
        return False


def _handle_secondary_callback(body: str, signature: str) -> bool:
    """webhook ของ OA สำรอง (OA2..) — รองรับเฉพาะคำสั่ง 'groupid' เพื่อใช้ตอนตั้งค่า OA_ROUTE
    OA สำรองปกติเป็น push-only; เปิด webhook มาที่ /callback ชั่วคราว แล้วพิมพ์ 'groupid' ในกลุ่ม
    → OA นั้นตอบ 'group id ของตัวเอง' (ได้ไอดีที่ตรงกับ OA นั้นแม้คนละ provider). คืน True ถ้า signature ตรงช่องใดช่องหนึ่ง"""
    tried = []
    for idx in range(1, len(_push_apis)):
        secret = _channel_secret_for(idx)
        tried.append(f"OA{idx+1}({'มี secret' if secret else 'ไม่ตั้ง secret'})")
        if not _sig_ok(secret, body, signature):
            continue
        print(f"[onboard] webhook signature ตรงกับ OA{idx+1}", flush=True)
        try:
            events = json.loads(body).get("events", [])
        except Exception:
            return True
        for ev in events:
            if ev.get("type") != "message" or (ev.get("message") or {}).get("type") != "text":
                continue
            if (ev["message"].get("text") or "").strip().lower().replace(" ", "") != "groupid":
                continue
            src = ev.get("source") or {}
            gid = src.get("groupId") or src.get("roomId")
            # แชทส่วนตัว → ตอบ user id ของคนทัก: user id ออกแยกตาม provider เหมือน group id
            # ก่อนสลับ OA หลัก ต้องเอา id ใหม่ของแอดมินไปใส่ LINE_ADMIN_USER_ID ไม่งั้นด่าน DM
            # จะมองแอดมินเป็นลูกค้า + แจ้งเตือนระบบ push ไม่ถึง (§3.60)
            label = "group id"
            if not gid and src.get("type") == "user":
                gid, label = src.get("userId"), "user id ของคุณ"
            token = ev.get("replyToken")
            if gid and token:
                try:
                    _push_apis[idx].reply_message(token, TextSendMessage(text=f"🆔 {label} (OA{idx+1}):\n{gid}"))
                    print(f"[onboard] ตอบ groupid OA{idx+1} = {gid}", flush=True)
                except Exception as e:
                    print(f"[onboard] OA{idx+1} ตอบ groupid ล้มเหลว: {e}", flush=True)
        return True
    # ไม่ตรงช่องไหนเลย — บอกให้ชัดว่าเพราะไม่มีช่องสำรอง หรือ secret ไม่ตรง (ไว้ debug ตอนตั้งค่า)
    print(f"[onboard] ⚠️ webhook signature ไม่ตรงช่องหลัก(เอด)และช่องสำรองใดเลย → ตอบ 400. "
          f"ช่องสำรองที่มี token: {tried or 'ไม่มีเลย (ยังไม่ตั้ง LINE_CHANNEL_ACCESS_TOKEN_2?)'} "
          f"— ถ้ามีช่องแต่ยังไม่ตรง = LINE_CHANNEL_SECRET_N ไม่ตรง secret จริงของ channel นั้น", flush=True)
    return False


# Apps Script ตั้ง HTTP status code ไม่ได้ — ContentService คืน 200 เสมอแม้ตอนปฏิเสธ
# ด่าน BRIDGE_KEY ของ bridge จึงตอบ {"status":"denied"} มาพร้อม HTTP 200
# ถ้าเราดูแต่ status_code → คีย์ผิดทั้งวันจะอ่านเป็น "ส่งสำเร็จ" = เงียบสนิทตลอดกาล
_DENIED_RE = re.compile(r"""["']status["']\s*:\s*["'](?:denied|unauthorized|forbidden)["']""", re.I)


def _forward_denied(text: str) -> bool:
    """ปลายทางตอบ 200 แต่ body บอกว่าปฏิเสธ (ด่านคีย์ไม่ผ่าน) ไหม — ดูแค่ต้น body พอ"""
    return bool(_DENIED_RE.search((text or "")[:300]))


def _log_url(url: str) -> str:
    """ตัด query string ออกก่อนลง log — URL fan-out มีคีย์ลับต่อท้ายได้ (?k=BRIDGE_KEY ที่ใช้ปิด
    ประตูขาเข้าของ bridge) และ log ของ Render ไม่ใช่ที่เก็บความลับ
    เดิมใช้ url[:60] ซึ่ง 'บังเอิญ' ตัดก่อนถึง query string ของ Apps Script — บังเอิญไม่ใช่การกัน"""
    return (str(url or "").split("?", 1)[0])[:80]


def _forward_webhook(raw: bytes, signature: str):
    """ส่ง event ดิบต่อให้ระบบอื่นที่ใช้ OA เดียวกัน — ต้องส่ง body ดิบ + ลายเซ็นเดิม
    ปลายทางจึงตรวจ signature ผ่าน · พังที่ปลายทางต้องไม่กระทบบอทร้าน จึงกลืน error ทั้งหมด
    แต่ต้อง print ไว้เสมอ (ปัญหาเงียบคือศัตรูตัวจริงของระบบนี้)"""
    for url in WEBHOOK_FORWARD_URLS:
        try:
            r = requests.post(url, data=raw, timeout=WEBHOOK_FORWARD_TIMEOUT,
                              headers={"Content-Type": "application/json",
                                       "X-Line-Signature": signature})
            if r.status_code >= 400:
                print(f"[forward] {_log_url(url)} → HTTP {r.status_code}", flush=True)
            elif _forward_denied(r.text):
                print(f"[forward] 🔴 {_log_url(url)} ปฏิเสธใบนี้ (HTTP 200 แต่ body = denied) "
                      f"— คีย์ ?k= ท้าย WEBHOOK_FORWARD_URLS ไม่ตรงกับ BRIDGE_KEY ที่ bridge", flush=True)
        except Exception as e:
            print(f"[forward] {_log_url(url)} ไม่สำเร็จ: {str(e)[:120]}", flush=True)


# จำในหน่วยความจำก่อนแตะ DB — /health ถูก ping ทุก 5 นาที และเช็คนี้อยู่ *ก่อน* ด่านเงียบลึก
# ถ้าเช็ค DB ทุกครั้งจะปลุก Neon ตลอดคืน (ผิดเจตนาของช่วงเงียบลึก) · รีสตาร์ทแล้วค่อยถาม DB รอบเดียว
_inbound_canary_date = ""


def _canary_body() -> bytes:
    """body ของ canary — events ว่าง (ปลายทางวนลูป events = no-op ปลอดภัย)
    ใส่ _canary ไว้ให้ปลายทางแยกออกว่าอันนี้มาจากเครื่อง ไม่ใช่คนพิมพ์ (นับ inbound_ok แยกกันได้)"""
    return json.dumps({"events": [], "_canary": {"from": "line-slip-bot",
                                                 "sent_at": datetime.now(TZ).isoformat(timespec="seconds")}},
                      ensure_ascii=False).encode("utf-8")


_last_canary_warn_ts = 0.0


def _canary_alarm(today: str, denied: int, total: int):
    """canary ไปไม่ถึงปลายทางเลย = ขาเข้าของระบบคอนเทนต์ตาย (บอทร้านไม่กระทบ — Render เป็นทางเข้า)

    ทำไมต้อง DM: log ของ Render ไม่มีใครเปิดอ่านทุกวัน · และถ้าเราเงียบ
    ปลายทางจะเห็นแค่ 'ไม่มีใครยิงอะไรเข้ามา' ซึ่งแยกไม่ออกจาก 'สัปดาห์นี้ไม่มีใครพิมพ์'
    จำกัด 1 ครั้ง/30 นาที (แพตเทิร์นเดียวกับ _check_memory) เพราะ /health ถูก ping ทุก 5 นาที"""
    global _last_canary_warn_ts
    why = (f"ถูกปฏิเสธ {denied}/{total} ปลายทาง (คีย์ ?k= ไม่ตรงกับ BRIDGE_KEY ที่ bridge)"
           if denied else f"ไม่มีปลายทางใดรับเลย ({total} ปลายทาง)")
    print(f"[canary] 🔴 {today} {why} — จะลองใหม่รอบ ping หน้า", flush=True)
    if time.time() - _last_canary_warn_ts < 1800:
        return
    _last_canary_warn_ts = time.time()
    if not ADMIN_USER_ID:
        return
    try:
        _push(ADMIN_USER_ID, TextSendMessage(
            text=f"🔴 [SYSTEM] สัญญาณชีพขาเข้าส่งไม่ถึง bridge\n{why}\n"
                 "ผลคือ: บอทคอนเทนต์ไม่ได้รับ event (บอทร้าน/สลิป/จอง ไม่กระทบ)\n"
                 "เช็ค: คีย์ท้าย WEBHOOK_FORWARD_URLS ที่ Render ตรงกับ BRIDGE_KEY ที่ bridge ไหม"))
    except Exception:
        pass


def maybe_send_inbound_canary():
    """ยิง event สังเคราะห์วันละครั้งผ่านเส้นทาง fan-out เดิม (LINE→/callback→WEBHOOK_FORWARD_URLS)

    เซ็นด้วย LINE_CHANNEL_SECRET เองเหมือนที่ LINE เซ็น — ทำไมยังต้องเซ็นถึงแม้ปลายทางไม่ตรวจ:
      1) ส่ง body หน้าตาเหมือน LINE ทุกอย่าง → ปลายทางเปลี่ยนมาตรวจวันไหน canary ไม่พังตามไปด้วย
      2) ปลายทางอื่นใน WEBHOOK_FORWARD_URLS ในอนาคตอาจตรวจ (เราคุมแค่ว่าเราส่งถูก)
    🔴 ของจริง (ห้องคอนเทนต์อ่านไฟล์ bridge ทั้งไฟล์ 13/10/69): doPost ของ bridge
    *ไม่ตรวจลายเซ็นเลยสักบรรทัด* — _secret() ถูกเรียกที่เดียวใน forwardToRender ซึ่งตายแล้ว
    เพราะ STANDALONE = true (5 ก.ย.) · Apps Script อ่าน HTTP header ไม่ได้ จึงตรวจแบบ LINE ไม่ได้ถาวร
    → ประตูขาเข้าของ bridge ปิดด้วย BRIDGE_KEY ใน query string แทน (?k=... ต่อท้าย URL fan-out)
    ซึ่ง canary ได้ไปด้วยอัตโนมัติเพราะอ่าน WEBHOOK_FORWARD_URLS ตัวเดียวกัน — ไม่ต้องแก้โค้ดนี้
    ไม่ตั้ง WEBHOOK_FORWARD_URLS = ไม่ยิงอะไรเลย · ยิงไม่ผ่าน = ไม่จดวันที่ → ping รอบหน้าลองใหม่"""
    global _inbound_canary_date
    if not WEBHOOK_FORWARD_URLS:
        return
    now = datetime.now(TZ)
    if now.hour < INBOUND_CANARY_HOUR:
        return
    today = now.date().isoformat()
    if _inbound_canary_date == today:
        return
    if _get_meta("last_inbound_canary_date") == today:
        _inbound_canary_date = today
        return
    if not LINE_SECRET:
        # เงียบคือศัตรูตัวจริง: ไม่มี secret = เซ็นไม่ได้ = ปลายทางตีตก ต้องบอกเหตุผลไว้ใน log
        print("[canary] ข้าม — ไม่มี LINE_CHANNEL_SECRET จึงเซ็น signature ไม่ได้", flush=True)
        return
    raw = _canary_body()
    sig = base64.b64encode(hmac.new(LINE_SECRET.encode("utf-8"), raw, hashlib.sha256).digest()).decode("utf-8")
    ok = denied = 0
    for url in WEBHOOK_FORWARD_URLS:
        try:
            r = requests.post(url, data=raw, timeout=WEBHOOK_FORWARD_TIMEOUT,
                              headers={"Content-Type": "application/json", "X-Line-Signature": sig})
            if r.status_code >= 400:
                print(f"[canary] {_log_url(url)} → HTTP {r.status_code} (ยิงไม่ผ่าน)", flush=True)
            elif _forward_denied(r.text):
                # ปฏิเสธมาเป็น HTTP 200 — ห้ามนับว่าสำเร็จ ไม่งั้น canary จะรายงานเขียวทั้งที่ประตูปิดใส่เรา
                denied += 1
                print(f"[canary] 🔴 {_log_url(url)} ปฏิเสธ (HTTP 200 แต่ body = denied) "
                      f"— คีย์ ?k= ไม่ตรงกับ BRIDGE_KEY", flush=True)
            else:
                ok += 1
                print(f"[canary] {_log_url(url)} → HTTP {r.status_code}", flush=True)
        except Exception as e:
            print(f"[canary] {_log_url(url)} ไม่สำเร็จ: {str(e)[:120]}", flush=True)
    if ok == 0:
        _canary_alarm(today, denied, len(WEBHOOK_FORWARD_URLS))
        return
    _inbound_canary_date = today
    _set_meta("last_inbound_canary_date", today)
    print(f"[canary] done {today} ({ok}/{len(WEBHOOK_FORWARD_URLS)} ปลายทาง)", flush=True)


def _book_staff_json(d, code=200):
    r = app.response_class(json.dumps(d, ensure_ascii=False), status=code, mimetype="application/json")
    r.headers["Access-Control-Allow-Origin"] = "/".join(BOOK_FORM_URL.split("/")[:3])   # หน้าเว็บ POS ที่เดียว
    r.headers["Access-Control-Allow-Headers"] = "Content-Type"
    r.headers["Cache-Control"] = "no-store"
    return r


@app.route("/book/poke", methods=["POST"])
def book_poke():
    """ฟอร์มลูกค้าส่งคำขอ/ยกเลิกเสร็จ → สะกิดให้บอทไปรับจาก POS ทันที · ไม่รับข้อมูลใดๆ จึงไม่ต้องมีรหัส"""
    if not BOOK_SYNC:
        abort(404)
    _book_wake.set()
    return "", 204


@app.route("/book/chat", methods=["POST", "OPTIONS"])
def book_chat_state():
    """หน้าติดตามการจองของลูกค้าถามว่าใบนี้ผูกแชทรับผลหรือยัง · ต้องส่งกุญแจใบจองเต็ม"""
    if not (BOOK_SYNC and BOOK_FORM_URL):
        abort(404)
    if request.method == "OPTIONS":
        return _book_staff_json({})
    p = request.get_json(silent=True) if (request.content_length or 0) <= 2000 else None
    try:
        return _book_staff_json(_booking_chat.link_state(p.get("k") if isinstance(p, dict) else None))
    except Exception as e:
        print(f"[book-chat] ถามสถานะแชท: {str(e)[:120]}", flush=True)
        return _book_staff_json({"ok": False}, 503)


@app.route("/book/staff", methods=["POST", "OPTIONS"])
def book_staff_api():
    """หน้าแก้ไขการจองของพนักงาน (เปิดจากปุ่มในการ์ด) · รหัสในลิงก์เซ็นด้วย LINE_SECRET · ส่งรหัสใน body ไม่ค้างใน log"""
    if not (BOOK_SYNC and BOOK_FORM_URL):
        abort(404)
    if request.method == "OPTIONS":
        return _book_staff_json({})
    if (request.content_length or 0) > 20000:
        return _book_staff_json({"ok": False, "error": "ข้อมูลยาวเกินไป"}, 413)
    p = request.get_json(silent=True)
    if not isinstance(p, dict):
        return _book_staff_json({"ok": False, "error": "คำสั่งไม่ถูกต้อง"}, 400)
    try:
        out = _booking_staff.save(p.get("k"), p) if p.get("act") else _booking_staff.view(p.get("k"))
        if p.get("act") and out.get("ok"):
            _book_wake.set()
        return _book_staff_json(out)
    except Exception as e:
        print(f"[book-staff] หน้าแก้ไข: {str(e)[:150]}", flush=True)
        return _book_staff_json({"ok": False, "error": "ต่อระบบ POS ไม่ได้ ลองใหม่อีกครั้ง"}, 503)


@app.route("/fb/status", methods=["GET"])
def fb_status():
    """ผลผูก Facebook ล่าสุด (ชื่อเพจ + ผ่าน/ไม่ผ่าน) · ไม่มีรหัสและไม่มีข้อมูลลูกค้า"""
    return {"ready": bool(FB_PAGE_TOKEN and FB_APP_SECRET and FB_VERIFY_TOKEN), "setup": (_get_meta("fb_setup_result") or "").split("\n"),
            "public": _get_meta("fb_book_public") == "1", "seen": _fb_seen}


@app.route("/fb/webhook", methods=["GET"])
def fb_webhook_verify():
    """Meta ยืนยันที่อยู่ webhook ตอนตั้งค่าครั้งแรก"""
    if (FB_VERIFY_TOKEN and request.args.get("hub.mode") == "subscribe"
            and hmac.compare_digest(request.args.get("hub.verify_token", "").encode(), FB_VERIFY_TOKEN.encode())):
        return request.args.get("hub.challenge", ""), 200, {"Content-Type": "text/plain"}
    abort(403)


@app.route("/fb/webhook", methods=["POST"])
def fb_webhook():
    """ข้อความเพจ Facebook → ตอบเฉพาะเรื่องจองโต๊ะ · ตรวจลายเซ็นก่อนเสมอ"""
    if not (FB_PAGE_TOKEN and FB_APP_SECRET):
        abort(404)
    body = request.get_data()
    if not booking_customer.fb_signature_ok(FB_APP_SECRET, body, request.headers.get("X-Hub-Signature-256", "")):
        abort(403)
    data = request.get_json(silent=True) or {}

    def _work():
        for en in data.get("entry") or []:
            for ev, sb in [(e, False) for e in en.get("messaging") or []] + [(e, True) for e in en.get("standby") or []]:
                try:
                    mid = (ev.get("message") or {}).get("mid")
                    if mid and not _msg_once(mid, "fb"):
                        continue             # Meta ส่งซ้ำเมื่อเราตอบช้า
                    act = _booking_chat.fb_event(ev, sb)
                    _fb_seen[act] = _fb_seen.get(act, 0) + 1
                    print(f"[fb] {act}", flush=True)
                except Exception as e:
                    _fb_seen["error"] = str(e)[:150].replace(FB_PAGE_TOKEN, "***")
                    print(f"[fb] ตอบไม่ได้: {_fb_seen['error']}", flush=True)
    threading.Thread(target=_work, daemon=True).start()   # Meta ต้องได้ 200 เร็ว
    return "OK"


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers["X-Line-Signature"]
    body = request.get_data(as_text=True)
    # 🔒 ตรวจลายเซ็น *ก่อน* forward — Render เป็นประตูหน้าจริง (สลับทิศ 7 ก.ย. §3.15)
    #    เดิม forward ทันทีโดยไม่ตรวจ → ใครรู้ URL /callback ก็สั่งให้เรายิงขยะไปกวน bridge ได้
    #    (BRIDGE_KEY กันไม่ให้ bridge *ทำตาม* ได้ แต่กันไม่ให้ *ถูกยิง* ไม่ได้ — เราคือคนยิงเอง)
    #    ตรวจตรงนี้ไม่ใช่รอผล handler.handle() เพราะ forward ต้องไม่ขึ้นกับว่าเราประมวลผลสำเร็จไหม
    if WEBHOOK_FORWARD_URLS and _sig_ok(LINE_SECRET, body, signature):
        # แยกเธรด: LINE ต้องได้ 200 เร็ว ไม่งั้นมัน retry แล้วงานซ้ำ
        threading.Thread(target=_forward_webhook, args=(request.get_data(), signature),
                         daemon=True).start()
    try:
        handler.handle(body, signature)
        return "OK"
    except InvalidSignatureError:
        # ไม่ใช่ช่องหลัก (เอด) → ลองช่องสำรอง (OA2..) เพื่อบริการ 'groupid' ตอนตั้งค่า
        if _handle_secondary_callback(body, signature):
            return "OK"
        abort(400)


_last_admin_error_ts = 0.0
_last_mem_warn_ts = 0.0

def _mem_rss_mb():
    """หน่วยความจำที่ใช้จริง (RSS) เป็น MB จาก /proc (Linux/Render) — อ่านไม่ได้คืน None"""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0   # kB → MB
    except Exception:
        return None
    return None


def _check_memory():
    """เฝ้า memory — เกิน MEM_WARN_MB แล้ว DM เตือนแอดมิน (จำกัด 1 ครั้ง/30 นาที กันสแปม)
    บอทเฝ้าตัวเอง: เตือนล่วงหน้าก่อน Render kill เพราะ OOM (จะได้อัปเกรด/ดูสาเหตุทัน)"""
    global _last_mem_warn_ts
    mb = _mem_rss_mb()
    if mb is None or mb < MEM_WARN_MB:
        return
    if time.time() - _last_mem_warn_ts < 1800:
        return
    _last_mem_warn_ts = time.time()
    print(f"[mem] ⚠️ RSS สูง {mb:.0f} MB (เกินเกณฑ์ {MEM_WARN_MB:.0f} MB)", flush=True)
    if ADMIN_USER_ID:
        try:
            _push(ADMIN_USER_ID, TextSendMessage(
                text=f"⚠️ [SYSTEM] หน่วยความจำบอทสูง: {mb:.0f} MB (ใกล้ลิมิต Render 512MB)\n"
                     "ถ้าเตือนบ่อยช่วงพีค = ควรอัปเกรด RAM (Starter→Standard) กัน restart กลางคัน"))
        except Exception:
            pass


def notify_admin_error(group_id, err):
    """แจ้ง Admin เวลาบอทอ่านสลิปพลาด แบบจำกัด 1 ครั้ง/30 นาที (กัน Admin โดนสแปม + ประหยัดโควต้า push)"""
    global _last_admin_error_ts
    if not ADMIN_USER_ID:
        return
    if time.time() - _last_admin_error_ts < 1800:
        return
    _last_admin_error_ts = time.time()
    # เลือกข้อความตามเหตุจริง — กันโทษ Gemini ผิด (เช่น 410 รูปหาย ไม่เกี่ยวกับ Gemini)
    if _is_content_gone(err):
        tip = ("📎 รูปถูกยกเลิก/หมดอายุก่อนบอทโหลดทัน (LINE 410 'content is gone') — "
               "ไม่เกี่ยวกับ Gemini; ให้ส่งรูปสลิปใหม่ หรือใช้ 'เพิ่มสลิป <ยอด>' ลงมือ")
    elif _is_model_gone(err):
        tip = (f"⛔ โมเดล Gemini ที่ตั้งไว้ถูกปลดระวาง/ชื่อผิด — บอทหยุดอ่านสลิปทันที\n"
               f"แก้ได้ใน 1 นาทีไม่ต้อง deploy: Render → Environment → ตั้ง GEMINI_MODEL "
               f"(และ GEMINI_MODEL_RETRY ถ้าตัวนั้นก็โดน) เป็นรุ่นที่ยังใช้ได้ → Save\n"
               f"ตอนนี้ตั้งไว้: {GEMINI_MODEL} / retry={GEMINI_MODEL_RETRY}")
    elif _is_gemini_credits_error(err):
        tip = ("💳 เครดิต Gemini (prepay) หมด! เติมด่วนที่ https://ai.studio/projects — "
               "บอทหยุดอ่านสลิปชั่วคราวกันยิงเปล่า, จะกลับมาอ่านเองใน ~1 นาทีหลังเติม; "
               "แนะนำเปลี่ยนเป็นจ่ายอัตโนมัติกันหมดกลางคัน")
    elif _is_model_overloaded(err):
        # 503 = ฝั่ง Google ล้น ไม่ใช่โควตาเรา — ห้ามแนะนำให้เปิดบิลลิ่ง (แก้ไม่ตรงเหตุ เสียเงินฟรี)
        # ⚠️ ข้อความนี้ส่งเข้า LINE — LINE ไม่ render markdown ใส่ ** จะเห็นดอกจันโต้งๆ
        tip = ("🌐 ฝั่ง Google รับไม่ไหวชั่วคราว (503 model overloaded)\n"
               "❗ ไม่ใช่โควตาเราหมด และเปิดบิลลิ่งก็ไม่ช่วยเรื่องนี้\n"
               f"บอทลองซ้ำให้แล้ว (flash+pro อย่างละ 4 ครั้ง · re-queue อีก {SLIP_RETRY_MAX} รอบ "
               f"ห่างรอบละ {SLIP_RETRY_DELAY} วิ) แต่ยังไม่ผ่าน\n"
               "ปกติหายเองใน 5-30 นาที · ถ้าเกิดถี่ทุกคืนช่วงพีค ค่อยคุยเรื่องเพิ่มรอบลองใหม่/สลับโมเดลสำรอง")
    elif _is_rate_limited(err):
        # 429 = โควตา/rate ของบัญชีเราเอง — อันนี้แหละที่เปิดบิลลิ่งช่วยได้จริง
        tip = ("🤖 ชนโควตา/rate-limit ของบัญชีเราเอง (429) → เปิดบิลลิ่ง Gemini (ถูกมาก) "
               "หรือขอโควตาเพิ่ม จะกันขาดช่วงได้")
    else:
        tip = "อ่านสลิปไม่สำเร็จชั่วคราว — ถ้าเกิดซ้ำบ่อย ส่ง log ท่อนนี้มาให้ห้อง Code ดู"
    # เรื่องที่เจ้าของอยากรู้ที่สุดเวลาเห็นข้อความนี้คือ "แล้วเงินหายไหม" — ต้องตอบทุกครั้ง
    if not _is_content_gone(err):
        tip += ("\n💰 สลิปใบนี้ไม่หาย: นับไว้ใน 'รูปตกหล่น' แล้ว และตัวกู้จะย้อนอ่านให้เองก่อนรายงาน 00:30 "
                "(หรือสั่ง 'กู้สลิป' เองได้เลย · เช็คด้วย 'รายการข้าม')")
    try:
        _push(ADMIN_USER_ID, TextSendMessage(
            text=f"🛠️ [SYSTEM] บอทอ่านสลิปไม่สำเร็จ (group={group_id})\n"
                 f"สาเหตุ: {str(err)[:250]}\n{tip}"))
    except Exception:
        pass


# จำกัดอ่านรูปพร้อมกันไม่กี่ใบ (คิวที่เหลือรอ) — กันรูปถล่ม 50-70 ใบรัวๆ ทำ memory พุ่งจน worker OOM/รีเซ็ต
# (worker ล่ม = storage รีเซ็ต = จอง/สลิปช่วงนั้นพลาด) — ค่าน้อยปลอดภัยกว่าเพราะ Render Starter แรมจำกัด
_slip_pool = ThreadPoolExecutor(max_workers=int(os.environ.get("SLIP_WORKERS", "2")),
                                thread_name_prefix="slip")
# pool 'โหลดรูป' แยกจากอ่าน Gemini — workers เยอะกว่า เพื่อคว้าไฟล์จาก LINE ตอนยังสด (กัน 410 ช่วงพีค)
# โหลดรูปเบา (แค่ดึง bytes) จึงมีหลาย worker ได้ ไม่กิน memory เท่าอ่าน AI ที่ยังจำกัดที่ _slip_pool
_dl_pool   = ThreadPoolExecutor(max_workers=int(os.environ.get("SLIP_DL_WORKERS", "2")),
                                thread_name_prefix="dl")
# จำกัด 'รูปที่ค้างใน RAM พร้อมกัน' (โหลดแล้วรออ่าน) ไม่ให้เกิน N ใบ — กัน burst ทำ memory พุ่งจน OOM/restart
# (โหลดรูปทันทีกัน 410 แลกกับต้อง buffer bytes; semaphore นี้เป็นเบรกกันบวมเกิน) ลดค่าถ้า RAM ตึง
_slip_inflight = threading.BoundedSemaphore(int(os.environ.get("SLIP_MAX_INFLIGHT", "2")))
# re-queue: สลิปที่ Gemini อ่านล้มทั้ง flash+pro (มัก 503/rate-limit ชั่วคราวช่วงพีค) → ลองใหม่แทนดรอปทันที
SLIP_RETRY_MAX   = int(os.environ.get("SLIP_RETRY_MAX", "2"))     # ลองใหม่กี่รอบ (นอกจากรอบแรก)
SLIP_RETRY_DELAY = int(os.environ.get("SLIP_RETRY_DELAY", "45"))  # หน่วงกี่วินาทีก่อนลองใหม่ (รอ burst ซา)
# โหลดรูปพลาดเพราะเน็ตหลุดชั่วคราว (RemoteDisconnected/ConnectionError/timeout — มักตอน worker recycle ตัด connection)
# → ลองโหลดใหม่เองสองสามครั้ง แทนดรอปให้ส่งซ้ำมือ (ไม่ retry 410 'content is gone' เพราะรูปถูกยกเลิก/หมดอายุ)
SLIP_DL_RETRY       = int(os.environ.get("SLIP_DL_RETRY", "2"))
SLIP_DL_RETRY_DELAY = float(os.environ.get("SLIP_DL_RETRY_DELAY", "1.5"))
# กันคิว re-queue บวม RAM ตอน Gemini ล่มยาว (ทุกใบล้ม+ลองใหม่พร้อมกัน) — เกินนี้ = ยอมแพ้เลย ไม่เข้าคิว
_slip_requeue_sem = threading.BoundedSemaphore(int(os.environ.get("SLIP_RETRY_QUEUE_MAX", "4")))
# Circuit breaker 'เครดิต Gemini หมด' — เจอ 429 credits depleted → หยุดยิง Gemini ชั่วคราว (กันยิงเปล่าเปลือง/สแปม)
# ระหว่างหยุด: ข้ามการอ่าน (นับตกหล่น) แต่ปล่อย 'probe' 1 ใบทุก GEMINI_PROBE_INTERVAL วิ เช็คว่าเครดิตกลับมายัง
GEMINI_OUT_COOLDOWN   = int(os.environ.get("GEMINI_OUT_COOLDOWN", "600"))   # หยุดยิงกี่วินาทีหลังเจอเครดิตหมด
GEMINI_PROBE_INTERVAL = int(os.environ.get("GEMINI_PROBE_INTERVAL", "60"))  # ระหว่างหยุด ทดสอบทุกกี่วินาที
_gemini_out_lock  = threading.Lock()
_gemini_out_until = 0.0   # epoch; > now = อยู่ในช่วง 'เครดิตหมด' (หยุดยิง Gemini)
_gemini_last_probe = 0.0  # เวลาที่ปล่อย probe ล่าสุด
_gemini_out_alerted = False  # เตือนเจ้าของ 'เครดิตหมด' ไปแล้วรอบนี้ยัง (เตือนครั้งเดียว/รอบ กันสแปมทุกสลิป)


# ── ด่านกัน DM ลูกค้า (§3.60 ก่อนขั้น 5) ──────────────────────────────────────
# OA ไส้ย่างซอย 4 เป็น OA ลูกค้า (251 เพื่อน ทักแชทจองโต๊ะ/ถามเมนู) — พอสลับเป็นตัวหลัก
# ทุก DM จะวิ่งเข้าบอท: รูปอาหารลูกค้าถูกส่งอ่าน Gemini ว่าเป็นสลิป · ข้อความถูกตีเป็นคำสั่ง/จอง
# → แชทส่วนตัวรับเฉพาะแอดมิน + คนที่ตั้งใน DM_ALLOW_USERS · คนอื่นเมินเงียบ (ปล่อยให้แชท/ตอบอัตโนมัติ
#   ของ OA Manager ดูแลลูกค้าเหมือนเดิม) — เมินแต่ลง log เสมอ ไม่เงียบในฝั่งเรา
DM_ALLOW_USERS = {u.strip() for u in os.environ.get("DM_ALLOW_USERS", "").replace("\n", ",").split(",") if u.strip()}


def _customer_booking_reply(event, uid) -> bool:
    """ลูกค้าทักแชทส่วนตัวว่า 'จองโต๊ะ' (ปุ่มเมนู) → ตอบลิงก์ฟอร์ม · ไม่ตั้ง BOOK_FORM_URL = เงียบเหมือนเดิม"""
    try:
        text = getattr(getattr(event, "message", None), "text", None)
        if not text or not uid:
            return False
        out = _booking_chat.line_reply(uid, text)
        if not out:
            return False
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=out))
        return True
    except Exception as e:
        print(f"[book-chat] ตอบลิงก์จองไม่ได้: {str(e)[:120]}", flush=True)
        return False


def _is_customer_dm(event) -> bool:
    """แชทส่วนตัวจากคนที่ไม่ใช่แอดมิน/ไม่อยู่ใน DM_ALLOW_USERS — กลุ่ม/ห้องไม่เกี่ยว"""
    src = getattr(event, "source", None)
    if getattr(src, "type", None) != "user":
        return False
    uid = getattr(src, "user_id", "") or ""
    if uid in ADMIN_USER_IDS or uid in DM_ALLOW_USERS:
        # 'รับผลการจอง <รหัส>' ใช้ได้ทุกคน เจ้าของ/พนักงานจองเองก็รับผลได้
        return bool(booking_customer.claim_code(getattr(getattr(event, "message", None), "text", None))) and _customer_booking_reply(event, uid)
    if _customer_booking_reply(event, uid):
        return True          # ตอบเรื่องจองไปแล้ว ส่วนอื่นของบอทยังไม่ยุ่งกับลูกค้า
    print(f"[dm-guard] เมิน DM จากผู้ใช้ที่ไม่ได้อนุญาต uid=…{uid[-6:]} "
          f"type={getattr(getattr(event, 'message', None), 'type', None) or getattr(event, 'type', '?')}", flush=True)
    return True


@handler.add(MessageEvent, message=ImageMessage)
def handle_image(event):
    if _is_customer_dm(event):
        return
    # ส่งเข้า 'pool โหลดรูป' (workers เยอะ) → คว้าไฟล์จาก LINE ตอนยังสด กัน 410 'content is gone' ช่วงสลิปเยอะ
    # แล้วค่อยส่งงานหนัก (อ่าน Gemini) เข้า _slip_pool ที่จำกัด concurrency กัน memory พุ่ง
    _dl_pool.submit(_download_image_event, event)


def _download_image_event(event):
    """ขั้น 'โหลดรูป' ทำทันที (concurrency สูง) — สลิปโหลดที่นี่แล้วส่ง bytes เข้าคิวอ่าน
    กลุ่มเจ้าหนี้/เมิน/ไม่เปิดสลิป → ส่งต่อให้ worker เดิมจัดการ (payable โหลดเองในนั้น)"""
    group_id = getattr(event.source, "group_id", event.source.user_id)
    if group_id in IGNORE_GROUPS or group_id in PAYABLE_GROUPS or group_id in RECON_GROUPS or not _slip_enabled(group_id):
        _slip_pool.submit(_process_image_event, event)
        return
    # จองสิทธิ์ 'รูปค้าง RAM' ก่อนโหลด — เต็มโควตาจะบล็อกที่นี่ (backpressure กัน memory บวมช่วง burst)
    # worker อ่านสลิป (_process_image_event) จะคืนสิทธิ์ให้เมื่อทำเสร็จ (holds_sem=True)
    _slip_inflight.acquire()
    last_err = None
    for _try in range(SLIP_DL_RETRY + 1):
        try:
            content     = line_bot_api.get_message_content(event.message.id)
            image_bytes = b"".join(chunk for chunk in content.iter_content())
            _slip_pool.submit(_process_image_event, event, image_bytes, None, True)
            return
        except Exception as e:
            last_err = e
            # 410 = รูปถูกยกเลิก/หมดอายุ → ลองใหม่ก็ไม่มา ออกเลย (ไม่เสียเวลา retry)
            if getattr(e, "status_code", None) == 410:
                break
            print(f"[error] โหลดรูปไม่สำเร็จ (webhook) รอบ {_try+1}/{SLIP_DL_RETRY+1} group={group_id}: {e}", flush=True)
            if _try < SLIP_DL_RETRY:
                time.sleep(SLIP_DL_RETRY_DELAY * (_try + 1))   # 1.5, 3 วิ (เผื่อเน็ต/ปลายทางฟื้น)
    # โหลดพลาดทุกรอบ → เข้า error path (แจ้งแอดมิน + นับตกหล่น) · holds_sem=True เพื่อคืนสิทธิ์ inflight
    _slip_pool.submit(_process_image_event, event, None, last_err, True)


import gc as _gc, ctypes as _ctypes
try:
    _libc = _ctypes.CDLL("libc.so.6")   # glibc (Render/Linux) — ไว้สั่ง malloc_trim คืน heap ให้ OS
except Exception:
    _libc = None
def _release_mem():
    """คืนหน่วยความจำหลังอ่านรูปเสร็จ — gc เก็บ object + malloc_trim คืน heap ที่ freed ให้ OS
    แก้ RSS ค้างสูงตอน idle (glibc ไม่คืน freed memory เอง → บัฟเฟอร์รูป/Gemini ค้างใน RSS)"""
    try:
        _gc.collect()
        if _libc is not None:
            _libc.malloc_trim(0)
    except Exception:
        pass


def _process_image_event(event, image_bytes=None, download_err=None, holds_sem=False, attempt=1, requeue_held=False):
    """ห่อ _process_slip_image ด้วย try/finally — คืนสิทธิ์ semaphore เสมอเมื่อทำเสร็จ (ทุก path/return/error)
    holds_sem = ถือสิทธิ์ 'รูปค้าง RAM' (_slip_inflight) / requeue_held = ถือสิทธิ์คิว re-queue (_slip_requeue_sem)"""
    try:
        _process_slip_image(event, image_bytes, download_err, attempt)
    finally:
        if holds_sem:
            _slip_inflight.release()
        if requeue_held:
            _slip_requeue_sem.release()
        _release_mem()   # คืน heap หลังจบรูปแต่ละใบ → กัน RSS โตค้าง


def _process_slip_image(event, image_bytes=None, download_err=None, attempt=1):
    group_id = getattr(event.source, "group_id", event.source.user_id)
    if group_id in IGNORE_GROUPS:
        return   # กลุ่มที่สั่งให้เมินทั้งหมด → ไม่ทำอะไรเลย
    _clear_group_left(group_id)   # มีรูปเข้ามา = บอทยังอยู่ในกลุ่ม → ปลดมาร์ค left ถ้าเคยติด (self-heal)
    if group_id in RECON_GROUPS:
        _process_recon_image(event, group_id)      # กลุ่มเทียบยอด → อ่านสมุดจดมือ เทียบ POS (Gemini แยกเองว่าเป็นสมุดไหม)
        return
    if group_id in PAYABLE_GROUPS:
        _process_payable_image(event, group_id)   # กลุ่มเจ้าหนี้ → บิล/สลิปจ่าย (ไม่ทำระบบสลิปปกติ)
        return
    if not _slip_enabled(group_id):
        return   # ไม่ใช่กลุ่มที่เปิดเช็คสลิป → ไม่ยุ่งเลย
    msg_id = getattr(event.message, "id", None)
    # กันประมวลผลรูปเดิมซ้ำ (LINE ส่ง webhook ซ้ำ / บอทรีสตาร์ทแล้ว retry) → ไม่งั้นจะเจอ ref ตัวเองแล้วหาว่า 'สลิปซ้ำ'
    if _slip_message_seen(group_id, msg_id):
        print(f"[skip] รูปนี้ประมวลผลแล้ว (message_id ซ้ำ) group={group_id} msg={msg_id}", flush=True)
        return
    # ใช้รูปที่โหลดมาแล้วจากขั้น webhook (สด กัน 410) — โหลดพลาดตั้งแต่ตอนนั้น = เงียบในกลุ่ม เตือนเฉพาะแอดมิน
    if download_err is not None:
        record_image_miss(group_id, "error")
        # 410/404 'content is gone' = รูปถูกยกเลิก/หมดอายุ หรือ webhook redelivery รูปเก่า → ไม่ actionable ไม่ต้องปลุกแอดมิน
        if _is_content_gone_error(download_err):
            print(f"[skip] 410/404 รูปหาย (ไม่เตือน — มัก redelivery รูปเก่า) group={group_id} msg={msg_id}", flush=True)
        else:
            notify_admin_error(group_id, download_err)
        return
    if image_bytes is None:
        # fallback: ยังไม่มี bytes (เช่นถูกเรียกตรง ๆ ไม่ผ่านขั้นโหลด) → โหลดเองที่นี่
        try:
            content     = line_bot_api.get_message_content(event.message.id)
            image_bytes = b"".join(chunk for chunk in content.iter_content())
        except Exception as e:
            print(f"[error] โหลดรูปไม่สำเร็จ group={group_id}: {e}", flush=True)
            record_image_miss(group_id, "error")
            if not _is_content_gone_error(e):   # 410/404 รูปหาย/redelivery → ไม่ปลุกแอดมิน
                notify_admin_error(group_id, e)
            return

    # Circuit breaker 'เครดิต Gemini หมด' — ระหว่างหยุด: ข้ามการอ่าน (กันยิงเปล่า/สแปม) ยกเว้นปล่อย probe ทดสอบเป็นระยะ
    global _gemini_out_until, _gemini_last_probe, _gemini_out_alerted
    _now = time.time()
    _probe = False
    with _gemini_out_lock:
        _in_outage = _gemini_out_until > _now
        if _in_outage and (_now - _gemini_last_probe >= GEMINI_PROBE_INTERVAL):
            _gemini_last_probe = _now
            _probe = True   # ปล่อยใบนี้ทดสอบว่าเครดิตกลับมายัง
    if _in_outage and not _probe:
        # ช่วงเครดิตหมด: ข้ามเงียบๆ (นับตกหล่น) — 'ไม่' เตือนซ้ำทุกใบ (เตือนไปแล้วตอนเปิด breaker ครั้งเดียว)
        print(f"[slip] ข้าม Gemini: ช่วงเครดิตหมด (หยุดยิงชั่วคราว) group={group_id}", flush=True)
        record_image_miss(group_id, "error")
        return

    # อ่านสลิป: รอบแรก flash; ถ้า 'พัง/ไม่ใช่สลิป/ยอด<=0' ลองซ้ำด้วย pro (กู้ทั้งใบอ่านยาก + กรณี Gemini ล้มชั่วคราว)
    # dining=True เฉพาะกลุ่ม DINING_GROUPS → ใส่คำสั่งอ่านบิลใน prompt เฉพาะกลุ่มนั้น (กลุ่มอื่นได้ prompt เดิมเป๊ะ)
    _dining = _dining_enabled(group_id)
    info = None
    last_err = None   # เก็บ error จริงจาก Gemini (ไว้เตือนแอดมินตอนยอมแพ้ ให้รู้เหตุจริง 503/429/timeout)
    try:
        info = extract_slip_info(image_bytes, dining=_dining)
    except Exception as e:
        last_err = e
        print(f"[slip] flash อ่านพลาด group={group_id}: {e}", flush=True)
    # อ่านซ้ำด้วย pro เมื่อรอบแรก 'พัง/ไม่ใช่สลิป/ยอด<=0' — รวมถึงกรณีกลุ่ม dining ที่ flash ตัดสินว่าเป็น 'บิล'
    # (อาจเป็นรูป 'บิล+สลิปคู่กัน' ที่ flash เห็นแต่บิล อ่านสลิปบนจอไม่ออก) → ให้ pro ลองหาสลิปอีกรอบ กันยอดสลิปหาย
    if info is None or not info.get("is_slip", True) or float(info.get("amount") or 0) <= 0:
        try:
            info_retry = extract_slip_info(image_bytes, retry=True, dining=_dining)
            if info is None or info_retry.get("is_slip") or float(info_retry.get("amount") or 0) > 0:
                info = info_retry
                print(f"[slip] retry กู้สลิปได้ group={group_id}", flush=True)
        except Exception as e:
            last_err = e
            print(f"[slip] retry อ่านซ้ำพลาด group={group_id}: {e}", flush=True)

    # อ่านไม่สำเร็จทั้ง flash+pro (มักเพราะ Gemini ล้มชั่วคราวช่วงพีค) → ลองใหม่ (re-queue) แทนดรอปทันที
    if info is None:
        print(f"[slip] อ่านไม่สำเร็จทั้ง flash+pro group={group_id} (รอบ {attempt}): {last_err}", flush=True)
        # เครดิต Gemini หมด → เปิด breaker (หยุดยิงชั่วคราว) + เตือนเติมด่วน; ไม่ re-queue (ยิงไปก็ 429 เปล่า)
        if _is_gemini_credits_error(last_err):
            with _gemini_out_lock:
                _gemini_out_until  = time.time() + GEMINI_OUT_COOLDOWN
                _gemini_last_probe = time.time()   # เริ่มนับ probe ใหม่ตอน arm (กันยิงซ้ำทันที รอ 1 รอบก่อนทดสอบ)
                _alert_now = not _gemini_out_alerted   # เตือนเจ้าของครั้งเดียว/รอบ (กันสแปม)
                _gemini_out_alerted = True
            print(f"[slip] 💳 เครดิต Gemini หมด → หยุดยิง {GEMINI_OUT_COOLDOWN}s group={group_id}", flush=True)
            record_image_miss(group_id, "error")
            if _alert_now:
                notify_admin_error(group_id, last_err)
            return
        # ยังไม่หมดโควตาลองใหม่ + มีรูป + คิว re-queue ไม่เต็ม → เข้าคิวลองใหม่หลังหน่วง (รอ burst/Gemini ซา)
        if attempt <= SLIP_RETRY_MAX and image_bytes is not None and _slip_requeue_sem.acquire(blocking=False):
            print(f"[slip] เข้าคิวลองใหม่ครั้งที่ {attempt+1}/{SLIP_RETRY_MAX+1} ใน {SLIP_RETRY_DELAY}s group={group_id}", flush=True)
            threading.Timer(SLIP_RETRY_DELAY, _slip_pool.submit,
                            args=(_process_image_event, event, image_bytes, None, False, attempt + 1, True)).start()
            return
        # หมดโควตาลองใหม่ (หรือคิวเต็ม) → ยอมแพ้: นับตกหล่น + เตือนแอดมินพร้อม error 'จริง' จาก Gemini
        print(f"[slip] ยอมแพ้หลังลอง {attempt} รอบ group={group_id}", flush=True)
        record_image_miss(group_id, "error")
        notify_admin_error(group_id, last_err or f"extract_slip_info ล้มทั้ง flash+pro ({attempt} รอบ)")
        return

    # อ่านสำเร็จ — ถ้าใบนี้เป็น probe ช่วงเครดิตหมด แปลว่าเครดิตกลับมาแล้ว → ปลด breaker กลับมาอ่านปกติ
    if _probe:
        with _gemini_out_lock:
            _gemini_out_until = 0.0
            _gemini_out_alerted = False   # เครดิตกลับมาแล้ว → รอบหน้าถ้าหมดอีกให้เตือนได้ใหม่
        print(f"[slip] ✅ เครดิต Gemini กลับมา — เปิดอ่านต่อ group={group_id}", flush=True)

    # ใบรูดบัตรเครดิต/เดบิต (EDC settlement) = จ่ายด้วยบัตร ไม่ใช่สลิปโอน → ไม่นับยอดโอน (เข้า 'ข้ามไม่ใช่รายรับ' ดูที่ 'ดูที่ข้าม')
    if info.get("is_card_settlement"):
        _amt = f"{float(info.get('amount') or 0):,.2f}"
        print(f"[skip] ใบรูดบัตรเครดิต (ไม่นับยอดโอน) group={group_id} amt={_amt}", flush=True)
        record_image_miss(group_id, "notincome", detail=f"💳 บัตรเครดิต {_amt} (รูดบัตร EDC)", message_id=msg_id)
        return

    # บิลร้านล้วน (ใบแจ้งรายการ) — ห้ามนับเป็นรายรับ 'ทุกกลุ่ม' ไม่ใช่เฉพาะ dining
    # ต้องอยู่ 'ก่อน' กฎ 'มียอด = ถือเป็นสลิป' ข้างล่าง ไม่งั้นกฎนั้นจะทับคำตอบที่ถูกของ AI ทิ้ง
    # ประเมินซ้ำจาก info สุดท้าย (เผื่อ pro รอบสองเพิ่งอ่านออกว่าเป็นบิล)
    if _is_store_bill(info):
        _bt = float(info.get("bill_total") or info.get("amount") or 0)
        # กลุ่ม dining: เข้าคิวรอจับคู่กับสลิปตามเดิม (ไม่ใช่สลิป ไม่นับตกหล่น)
        if _dining_enabled(group_id) and _bt > 0:
            try:
                if not _dining_bill_seen(group_id, msg_id):
                    _dining_save_bill(group_id, _bt, info.get("bill_table"), msg_id)
                    print(f"[dining] รับบิลโต๊ะ {info.get('bill_table')} = {_bt} group={group_id}", flush=True)
            except Exception as e:
                print(f"[dining] save bill error group={group_id}: {e}", flush=True)
            return
        # กลุ่มอื่น: ไม่มีระบบจับคู่ → บันทึกว่า 'ข้ามเพราะเป็นบิล' ให้เห็นในลิสต์ 'ดูที่ข้าม'
        # (ต้องมีร่องรอย ไม่ใช่เงียบหาย — คนตรวจยอดต้องรู้ว่าบอทเห็นรูปนี้แล้วตัดสินว่าอะไร)
        _tbl = info.get("bill_table")
        print(f"[skip] ใบแจ้งรายการ (บิลร้าน ไม่ใช่เงินโอน) group={group_id} amt={_bt:,.2f}", flush=True)
        record_image_miss(group_id, "notincome",
                          detail=f"{_BILL_MARK} {_bt:,.2f}" + (f" · โต๊ะ {_tbl}" if _tbl else "")
                                 + " (บิลของร้าน ไม่ใช่หลักฐานว่ามีเงินเข้า)",
                          message_id=msg_id)
        return

    try:
        # กันพลาดสำคัญ: ถ้า AI อ่าน 'จำนวนเงิน' ได้ ให้ถือเป็นสลิปเสมอ แม้ is_slip จะตอบ false (AI ขัดแย้งในตัว)
        if not info.get("is_slip", True) and float(info.get("amount") or 0) > 0:
            info["is_slip"] = True
            print(f"[slip] is_slip=false แต่มียอด {info.get('amount')} → ถือเป็นสลิป group={group_id}", flush=True)

        # ยังไม่ใช่สลิปหลังอ่านซ้ำ → นับตกหล่น (เงียบ เว้นแต่เปิด SLIP_WARN_UNREAD) — ไม่เด้ง error กวน
        if not info.get("is_slip", True):
            print(f"[skip] not a slip, group={group_id}", flush=True)
            record_image_miss(group_id, "notslip", message_id=msg_id)
            if SLIP_WARN_UNREAD:
                try:
                    line_bot_api.reply_message(event.reply_token, TextSendMessage(
                        text="🟡 บอทอ่านรูปนี้ไม่ออกว่าเป็นสลิป — ยังไม่นับให้\n"
                             "ถ้าเป็นสลิปโอน โปรดส่งใหม่ให้ชัดขึ้น (แนะนำเป็นภาพ screenshot จะแม่นสุด)"))
                except Exception:
                    pass
            return

        # อ่านเฉพาะรายรับ (เฉพาะกลุ่มที่กำหนด): บันทึกเฉพาะสลิปที่โอนเข้า 'บัญชีร้านที่ระบุ' เท่านั้น
        # บัญชีอื่น (ร้านจ่ายออก/โอนผิดบัญชี/บัญชีที่ไม่ได้ระบุ) → ข้าม ไม่บันทึก
        income_only = INCOME_ONLY or (group_id in INCOME_ONLY_GROUPS)
        if income_only and PAYEE_ACCOUNTS and _slip_account_label(info) is None:
            print(f"[skip] ไม่ใช่รายรับ (ไม่ตรงบัญชีร้านที่ระบุ) group={group_id}", flush=True)
            _amt = f"{float(info.get('amount') or 0):,.2f}"
            _dest = " / ".join(p for p in (info.get("receiver"), info.get("receiver_account"), info.get("bank")) if p) or "?"
            # ชื่อร้านไปโผล่ 'ฝั่งผู้โอน' แทน = สัญญาณว่าอ่านสลับด้าน
            # ไม่กลับข้างให้เอง เพราะสลิป 'ร้านจ่ายออก' ก็มีหน้าตาแบบนี้เป๊ะ (sender=ร้าน) แยกไม่ได้จากข้อมูลที่มี
            # แต่ต้องติดป้ายให้เห็นชัดในลิสต์ ไม่ใช่ปนไปกับใบที่ข้ามถูกต้อง
            _flip = ""
            if _kw_hit_any_payee(f"{info.get('sender') or ''} {info.get('account') or ''}"):
                _flip = "  ⚠️ อาจอ่านสลับด้าน (ชื่อร้านอยู่ฝั่งผู้โอน) — ถ้าเป็นเงินเข้าร้านให้กรอกเอง"
                print(f"[slip] ⚠️ อาจอ่านสลับด้าน group={group_id} amt={_amt}", flush=True)
            record_image_miss(group_id, "notincome", detail=f"{_amt} → {_dest}{_flip}", message_id=msg_id)
            return

        # ย้ายเงินระหว่างบัญชีร้านเอง → ไม่ใช่รายรับ (กันนับซ้ำ) · ดูหัวข้อ _internal_transfer_label
        _int_from = _internal_transfer_label(info)
        if _int_from:
            _amt = f"{float(info.get('amount') or 0):,.2f}"
            _to = _slip_account_label(info)
            print(f"[skip] โอนระหว่างบัญชีร้านเอง {_int_from}→{_to} group={group_id} amt={_amt}", flush=True)
            record_image_miss(group_id, "notincome",
                              detail=f"{_INTERNAL_MARK} {_amt} · {_int_from} → {_to} (ย้ายกระเป๋า ไม่ใช่เงินใหม่)",
                              message_id=msg_id)
            return

        # normalize เลขอ้างอิง (ตัวพิมพ์ใหญ่ + ตัดช่องว่าง) กันอ่านเพี้ยนเล็กน้อยแล้วเทียบไม่ตรง
        if info.get("ref_number"):
            info["ref_number"] = "".join(str(info["ref_number"]).upper().split())
        _clean_ref_number(info)      # เลขบัญชี/พร้อมเพย์ที่ถูกปิดบัง/รหัสร้านค้า ไม่ใช่เลขอ้างอิง — ต้องทิ้งก่อนเทียบซ้ำ

        # อ่านชื่อผู้โอนไม่ออก (มักเพราะถ่ายจอเอียง/มัว) → ให้โมเดลแรงอ่านซ้ำรอบเดียว เติมเฉพาะช่องที่ขาด
        # เคสจริง 20/12/26: สลิป MAKE 708 บาท ชื่อ 'ศุภกานต์ ศ' เห็นในรูปแต่ flash ตอบ null
        if image_bytes and not (info.get("sender") or "").strip() and float(info.get("amount") or 0) > 0:
            try:
                _r = extract_slip_info(image_bytes, retry=True, dining=_dining) or {}
                if abs(float(_r.get("amount") or 0) - float(info.get("amount") or 0)) < 0.01:
                    if (_r.get("sender") or "").strip():
                        info["sender"] = _r["sender"].strip()
                        print(f"[slip] เติมชื่อผู้โอนจากโมเดลแรง: {info['sender']}", flush=True)
                    if not info.get("ref_number") and (_r.get("ref_number") or _r.get("txn_no")):
                        _r["ref_number"] = "".join(str(_r.get("ref_number") or "").upper().split())
                        _r.setdefault("receiver_account", info.get("receiver_account"))
                        _clean_ref_number(_r)
                        if _r.get("ref_number"):
                            info["ref_number"] = _r["ref_number"]
            except Exception as _e:
                print(f"[slip] อ่านชื่อผู้โอนซ้ำไม่สำเร็จ: {_e} — ใช้ผลเดิม", flush=True)

        resolve_slip_datetime(info, image_bytes, dining=_dining)

        # กัน false 'ตัดต่อ' จาก OCR อ่าน ref ผิด: ถ้าสงสัยตัดต่อ (ref ตรงใบเก่า + ยอดต่าง)
        # → อ่าน ref ซ้ำด้วยโมเดลแรง (นอกล็อก กันบล็อกคิว) · อ่านได้ 'ต่าง' = รอบแรกอ่านผิด ใช้เลขใหม่;
        #   อ่าน 'ตรง' = ยืนยัน เตือนตัดต่อตามเดิม (คำเตือนคงเดิม + โชว์ ref ให้คนเทียบกับสลิปจริงเอง)
        if image_bytes and info.get("ref_number"):
            _pre_dup, _, _ = find_duplicate(group_id, info)
            if _pre_dup == "ref_mismatch":
                try:
                    _info2 = extract_slip_info(image_bytes, retry=True, dining=_dining)
                    _ref2 = "".join(str(_info2.get("ref_number") or "").upper().split())
                    if _ref2 and _ref2 != info["ref_number"]:
                        print(f"[fraud] ยืนยัน ref: โมเดลแรงอ่าน '{_ref2}' ต่างรอบแรก '{info['ref_number']}' → รอบแรกอ่านผิด ใช้เลขใหม่", flush=True)
                        info["ref_number"] = _ref2
                    else:
                        print(f"[fraud] ยืนยัน ref: โมเดลแรงอ่านตรงรอบแรก '{info['ref_number']}' → เตือนตัดต่อตามเดิม", flush=True)
                except Exception as _e:
                    print(f"[fraud] อ่าน ref ซ้ำไม่สำเร็จ: {_e} — คงผลเดิม", flush=True)

        promptpay = verify_with_promptpay(image_bytes)
        # ล็อกช่วงเช็คซ้ำ+บันทึก ให้เป็นจังหวะเดียว กัน race ตอนส่งซ้ำพร้อมกันหลาย thread
        with _dup_lock:
            # เช็ค message_id ซ้ำอีกครั้งแบบ atomic ในล็อก (กันสองรอบที่ผ่านเช็คต้นทางพร้อมกัน)
            if _slip_message_seen(group_id, msg_id):
                print(f"[skip] รูปนี้ประมวลผลแล้ว (message_id ซ้ำ, in-lock) group={group_id} msg={msg_id}", flush=True)
                return
            dup_type, prev_amount, prev = find_duplicate(group_id, info)
            verdict  = build_verdict(info, promptpay, dup_type, prev_amount, prev)
            info["_slip_id"] = save_slip(group_id, info, verdict["status"], message_id=msg_id)

        # สลิปผ่าน (PASS) → เงียบไว้ ไม่รกแชท (ยังบันทึกไว้ ดูรวมได้ที่ "สรุป")
        # เตือนในกรุ๊ปเฉพาะที่มีปัญหา (WARN/FAIL) — ตอบทันทีด้วย reply
        if verdict["status"] != "PASS":
            try:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=verdict["group_msg"]))
            except Exception:
                # reply token หมดอายุ (~1 นาที) — ตอนพีคคิวสลิปยาว ประมวลผลช้าเกิน → push แทน
                # ไม่งั้นเตือน 'โกง/ซ้ำ' หายจากกลุ่มตอนที่ต้องใช้สุด
                _push(group_id, TextSendMessage(text=verdict["group_msg"]))
        if verdict["admin_msg"] and ADMIN_USER_ID:
            _push(ADMIN_USER_ID, TextSendMessage(text=verdict["admin_msg"]))

        # กระทบบิล-สลิป (เฉพาะ DINING_GROUPS): หน่วง ~DINING_MATCH_DELAY วิ ก่อนจับคู่
        # → รอบิลที่ส่งไล่ๆ กันถูกอ่านเข้าคิวครบ กันจับคู่สลับลำดับ; โอนขาด → push เตือน+ปุ่ม (reply token หมดอายุแล้ว)
        if _dining:
            _dining_schedule(group_id, info)   # เข้าคิวให้ scheduler เดียวจับคู่ (ไม่สร้าง thread ต่อสลิป)
    except Exception as e:
        # ประมวลผล/บันทึกพลาด (หลังอ่านสลิปได้แล้ว) → เงียบในกลุ่ม เตือนเฉพาะแอดมิน (ไม่เด้งกวน)
        print(f"[error] handle_image group={group_id}: {e}", flush=True)
        record_image_miss(group_id, "error")
        notify_admin_error(group_id, e)


def _today_iso():
    return datetime.now(TZ).date().isoformat()


def delete_latest_slip(event, group_id):
    today = _today_iso()
    with _db() as conn:
        row = conn.execute(
            "SELECT id, sender, amount FROM slips WHERE group_id=? AND slip_date=? ORDER BY id DESC LIMIT 1",
            (group_id, today)
        ).fetchone()
        if not row:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="📊 ไม่มีสลิปวันนี้ให้ลบ"))
            return
        conn.execute("DELETE FROM slips WHERE id=?", (row["id"],))
        conn.commit()
    amt = f"{float(row['amount'] or 0):,.2f}"
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=f"🗑️ ลบสลิปใบล่าสุดแล้ว: {row['sender'] or '?'} | {amt} บาท\n"
             "─────────────────\n" + build_daily_report(group_id)))


def delete_slip_by_index(event, group_id, n, slip_date: str = None):
    d = slip_date or _today_iso()
    when = "วันนี้" if d == _today_iso() else f"วันที่ {d}"
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, sender, amount FROM slips WHERE group_id=? AND slip_date=? ORDER BY id",
            (group_id, d)
        ).fetchall()
    if n < 1 or n > len(rows):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"❌ ไม่มีรายการที่ {n} ({when}มี {len(rows)} รายการ)\nพิมพ์ 'สรุป {d}' ดูเลขรายการก่อน"))
        return
    row = rows[n - 1]
    with _db() as conn:
        conn.execute("DELETE FROM slips WHERE id=?", (row["id"],))
        conn.commit()
    amt = f"{float(row['amount'] or 0):,.2f}"
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=f"🗑️ ลบรายการที่ {n} ({when}) แล้ว: {row['sender'] or '?'} | {amt} บาท\n"
             "─────────────────\n" + build_daily_report(group_id, d)))


_MANUAL_SLIP_KWS = ("เพิ่มสลิป", "กรอกสลิป", "เติมสลิป", "บวกสลิป")

def _parse_manual_slip_line(line: str):
    """อ่านบรรทัดคำสั่งกรอกสลิป → (slip_date|None, amount, note) · อ่านไม่ได้คืน None
    วันที่/ยอดอยู่ตรงไหนก็ได้ · ห้ามหยิบเวลา (23:17) มาเป็นยอด"""
    rest = line.strip()
    for kw in _MANUAL_SLIP_KWS:
        if rest.startswith(kw):
            rest = rest[len(kw):].strip()
            break
    if not rest:
        return None
    slip_date = None
    if "เมื่อวาน" in rest:
        slip_date = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
        rest = rest.replace("เมื่อวาน", " ", 1).strip()
    else:
        dm = re.search(r"(?<!\d)(\d{1,2}/\d{1,2}(?:/\d{2,4})?)(?!\d)", rest)
        if dm:
            slip_date = _parse_thai_date(dm.group(1))
            if slip_date is None:
                return "BADDATE"
            rest = (rest[:dm.start()] + " " + rest[dm.end():]).strip()
    am = re.search(r"(?<![\d:.])([\d,]+(?:\.\d+)?)(?![\d]*\s*:)(?!\s*[:.]\d)", rest)
    if not am:
        return None
    note = (rest[:am.start()] + " " + rest[am.end():]).strip(" ,")
    return slip_date, float(am.group(1).replace(",", "")), (note or None)


def _save_manual_slip(group_id, amount: float, note: str = None, slip_date: str = None):
    """บันทึกสลิปกรอกมือ (ไม่ตอบกลับ) — ใช้ทั้งแบบใบเดียวและแบบวางทีเดียวหลายใบ"""
    info = {"sender": f"✍️ กรอกมือ{(' ' + note) if note else ''}", "amount": amount}
    if note:
        for _label, _kws in PAYEE_ACCOUNTS:
            if any(_kw_hit(k, _norm_match_text(note)) for k in _kws):
                info["receiver"] = note
                break
    save_slip(group_id, info, "PASS", slip_date=slip_date)


def add_manual_slip(event, group_id, amount: float, note: str = None, slip_date: str = None):
    """กรอกสลิปด้วยมือ (เมื่อบอทอ่านรูปไม่ออก เช่น ถ่ายจอเบลอ/มืด/มี noise) เพื่อให้ยอดตรง
    บันทึกเป็นสลิป PASS ป้ายชื่อ '✍️ กรอกมือ' ให้เห็นชัดว่าเป็นการเติมเอง ไม่ใช่ AI อ่าน
    slip_date=None → ลงวันนี้; ระบุ ISO ได้ (เช่นเคลียร์ยอดหลังเที่ยงคืน ให้ลงเป็นเมื่อวาน)"""
    _save_manual_slip(group_id, amount, note, slip_date)
    d = slip_date or _today_iso()
    date_note = "" if slip_date is None else f" [ลงวันที่ {slip_date}]"
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=f"✍️ เพิ่มสลิปด้วยมือแล้ว: {amount:,.2f} บาท{date_note}"
             f"{(' (' + note + ')') if note else ''}\n"
             "─────────────────\n" + build_daily_report(group_id, d)))


def send_reset_confirm(event, group_id):
    today = _today_iso()
    with _db() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) c FROM slips WHERE group_id=? AND slip_date=?", (group_id, today)
        ).fetchone()["c"]
    if cnt == 0:
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text="📊 ไม่มีสลิปวันนี้ให้ล้าง"))
        return
    template = TemplateSendMessage(
        alt_text="ยืนยันล้างสลิปวันนี้",
        template=ButtonsTemplate(
            title="⚠️ ล้างสลิปวันนี้",
            text=f"จะลบสลิปวันนี้ทั้งหมด {cnt} รายการ (เฉพาะกรุ๊ปนี้) ยืนยันไหม?",
            actions=[PostbackAction(label="🗑️ ยืนยันล้าง",
                                    data=f"reset_today:{today}:{uuid.uuid4().hex[:8]}",
                                    display_text="ยืนยันล้างสลิปวันนี้")],
        ),
    )
    line_bot_api.reply_message(event.reply_token, template)


def do_reset_today(event, date_str):
    group_id = getattr(event.source, "group_id", event.source.user_id)
    with _db() as conn:
        cur = conn.execute("DELETE FROM slips WHERE group_id=? AND slip_date=?", (group_id, date_str))
        deleted = cur.rowcount
        conn.execute("DELETE FROM image_misses WHERE group_id=? AND stat_date=?", (group_id, date_str))
        conn.commit()
    confirmer = get_display_name(event.source)
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=f"🗑️ ล้างสลิปวันที่ {date_str} เรียบร้อย {deleted} รายการ (โดย {confirmer})\n"
             "─────────────────\n" + build_daily_report(group_id, date_str)))


def send_reset_all_confirm(event, group_id):
    """ยืนยันก่อนล้าง 'ทุกอย่าง' ของกลุ่มนี้ (สลิป+รูปตกหล่น+การจอง ทุกวัน) — ใช้ตอนเลิกใช้/รีเซ็ตกลุ่ม"""
    with _db() as conn:
        n_slip = conn.execute("SELECT COUNT(*) c FROM slips WHERE group_id=?", (group_id,)).fetchone()["c"]
        n_resv = conn.execute("SELECT COUNT(*) c FROM reservations WHERE origin_group_id=?", (group_id,)).fetchone()["c"]
    if n_slip == 0 and n_resv == 0:
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text="📭 กลุ่มนี้ไม่มีข้อมูลให้ล้าง"))
        return
    line_bot_api.reply_message(event.reply_token, TemplateSendMessage(
        alt_text="ยืนยันล้างข้อมูลทั้งหมดของกลุ่มนี้",
        template=ButtonsTemplate(
            title="⚠️ ล้างข้อมูลทั้งหมด (กลุ่มนี้)",
            text=f"ลบสลิป {n_slip} + จอง {n_resv} ทั้งหมด (กู้คืนไม่ได้)",
            actions=[PostbackAction(label="🗑️ ยืนยันล้าง", data=f"reset_all:{uuid.uuid4().hex[:8]}")],
        ),
    ))


def do_reset_all(event):
    """ล้างข้อมูลทั้งหมดของกลุ่มนี้ — สลิป, รูปตกหล่น, การจอง (ที่เกิดในกลุ่มนี้)"""
    group_id = getattr(event.source, "group_id", event.source.user_id)
    with _db() as conn:
        n_slip = conn.execute("DELETE FROM slips WHERE group_id=?", (group_id,)).rowcount
        conn.execute("DELETE FROM image_misses WHERE group_id=?", (group_id,))
        n_resv = conn.execute("DELETE FROM reservations WHERE origin_group_id=?", (group_id,)).rowcount
        conn.commit()
    confirmer = get_display_name(event.source)
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=f"🧹 ล้างข้อมูลกลุ่มนี้เรียบร้อย (โดย {confirmer})\n"
             f"• สลิป {n_slip} รายการ\n• การจอง {n_resv} รายการ\n"
             "กลุ่มนี้พร้อมเริ่มใหม่แล้ว"))


def send_reset_payable_confirm(event, group_id):
    """ยืนยันก่อนล้าง 'บัญชีหนี้ทั้งหมด' ของกลุ่มนี้ (บิล+จ่าย+ยอดยกมา) — ใช้รีเซ็ตเริ่มนับใหม่"""
    with _db() as conn:
        n_bill = conn.execute("SELECT COUNT(*) c FROM payable_bills WHERE group_id=?", (group_id,)).fetchone()["c"]
        n_pay  = conn.execute("SELECT COUNT(*) c FROM payable_payments WHERE group_id=?", (group_id,)).fetchone()["c"]
    opening = _payable_opening(group_id)
    if n_bill == 0 and n_pay == 0 and opening == 0:
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text="📭 บัญชีหนี้กลุ่มนี้ว่างอยู่แล้ว"))
        return
    line_bot_api.reply_message(event.reply_token, TemplateSendMessage(
        alt_text="ยืนยันล้างบัญชีหนี้ทั้งหมดของกลุ่มนี้",
        template=ButtonsTemplate(
            title="⚠️ ล้างบัญชีหนี้ (กลุ่มนี้)",
            text=f"ลบบิล {n_bill} + จ่าย {n_pay} ล้างยอดยกมา (กู้คืนไม่ได้)",
            actions=[PostbackAction(label="🗑️ ยืนยันล้าง", data=f"reset_payable:{uuid.uuid4().hex[:8]}")],
        ),
    ))


def do_reset_payable(event):
    """ล้างบัญชีหนี้ทั้งหมดของกลุ่มนี้ — บิล + เงินจ่าย + ยอดยกมา (เริ่มนับใหม่)"""
    group_id = _payable_account_key(getattr(event.source, "group_id", event.source.user_id))
    with _db() as conn:
        n_bill = conn.execute("DELETE FROM payable_bills WHERE group_id=?", (group_id,)).rowcount
        n_pay  = conn.execute("DELETE FROM payable_payments WHERE group_id=?", (group_id,)).rowcount
        conn.commit()
    _set_meta(f"payable_opening:{group_id}", "0")
    confirmer = get_display_name(event.source)
    line_bot_api.reply_message(event.reply_token, TextSendMessage(
        text=f"🧹 ล้างบัญชีหนี้กลุ่มนี้เรียบร้อย (โดย {confirmer})\n"
             f"• บิลซื้อ {n_bill} รายการ\n• เงินจ่าย {n_pay} รายการ\n• ยอดยกมา → 0\n"
             "พร้อมเริ่มนับใหม่แล้ว"))


# ── ทะเบียนกลุ่ม: 'กลุ่มไหนผูกข้อมูลอะไรไว้บ้าง' — ภาพก่อนย้าย OA ────────────────
# 🔴 ทำไมต้องมี: group id ของ LINE ออกให้ 'ต่อ provider' (เอกสาร LINE: user id ต่อ provider
#    · โค้ดเราเองยืนยันที่ _handle_secondary_callback ว่าได้ไอดีคนละตัวแม้คนละ provider)
#    → เปลี่ยน OA ไป provider ใหม่ = group id ใหม่หมดทุกกลุ่ม
#    และ LINE ให้ OA อยู่กลุ่มละตัว → ต้อง 'เตะบอทเก่าออกก่อน' ถึงจะเชิญตัวใหม่เข้าได้
#    ถ้าไม่เก็บทะเบียนไว้ก่อนเตะ = ไม่มีทางรู้ว่า id เก่าตัวไหนคือกลุ่มไหน → ข้อมูลเงินกำพร้าถาวร
#
# ⚠️ เพิ่มตารางใหม่ที่มีคอลัมน์ group id แล้วลืมเติมในนี้ = ตอนย้าย OA ตารางนั้นถูกลืมเงียบๆ
_GROUP_ID_TABLES = (
    ("สลิป",         "slips",            "group_id"),
    ("บิลหนี้",       "payable_bills",    "group_id"),
    ("จ่ายหนี้",      "payable_payments", "group_id"),
    ("บิลโต๊ะ",       "dining_bills",     "group_id"),
    ("คู่บิล-สลิป",   "dining_pairs",     "group_id"),
    ("รูปอ่านไม่ออก",  "image_misses",     "group_id"),
    ("กระทบ POS",    "recon_pending",    "group_id"),
    ("จอง(ต้นทาง)",   "reservations",     "origin_group_id"),
    ("จอง(ปลายทาง)",  "reservations",     "notify_group_id"),
)


def _group_env_hits(gid: str):
    """ชื่อ env ทุกตัวที่อ้างถึงกลุ่มนี้ — ตอนย้าย OA ต้องแก้ให้ครบทุกตัวที่โผล่ตรงนี้"""
    hits = []
    for name, lst in (("SLIP_GROUPS", SLIP_GROUPS), ("RESV_GROUPS", RESV_GROUPS),
                      ("RESV_EXCLUDE_GROUPS", RESV_EXCLUDE_GROUPS),
                      ("RESV_INFO_GROUPS", RESV_INFO_GROUPS), ("IGNORE_GROUPS", IGNORE_GROUPS),
                      ("PAYABLE_GROUPS", PAYABLE_GROUPS), ("RECON_GROUPS", RECON_GROUPS),
                      ("INCOME_ONLY_GROUPS", INCOME_ONLY_GROUPS), ("DINING_GROUPS", DINING_GROUPS)):
        if gid in lst:
            hits.append(name)
    for name, val in (("BAR_GROUP_ID", BAR_GROUP_ID), ("STAFF_GROUP_ID", STAFF_GROUP_ID),
                      ("CONTENT_HEARTBEAT_GROUP", CONTENT_HEARTBEAT_GROUP)):
        if val and gid == val:
            hits.append(name)
    for name, d in (("PAYABLE_MIRROR", PAYABLE_MIRROR), ("REPORT_REDIRECT", REPORT_REDIRECT)):
        if gid in d:
            hits.append(f"{name}(ต้นทาง)")
        if gid in d.values():
            hits.append(f"{name}(ปลายทาง)")
    if gid in _oa_route:
        hits.append("OA_ROUTE")
    # 🪤 เคสจริง 5 ธ.ค. 69: Management อยู่ใน LINE_ADMIN_USER_ID ตัวแรก (= ปลายทางแจ้งเตือนระบบ)
    #    แต่ทะเบียนไม่บอก → ย้าย OA แล้วลืมแก้ = แจ้งเตือนเมมเต็ม/บอทพัง หายเงียบ
    if gid in ADMIN_USER_IDS:
        hits.append("LINE_ADMIN_USER_ID")
    return hits


def _group_row_counts(gid: str) -> dict:
    """นับแถวที่ผูกกับกลุ่มนี้ในทุกตาราง — ชื่อตาราง/คอลัมน์มาจาก _GROUP_ID_TABLES เท่านั้น
    (ค่าคงที่ของเราเอง ไม่ใช่อินพุตจากผู้ใช้) ส่วน gid ส่งเป็นพารามิเตอร์ปกติ"""
    out = {}
    with _db() as conn:
        for label, table, col in _GROUP_ID_TABLES:
            try:
                row = conn.execute(f"SELECT COUNT(*) c FROM {table} WHERE {col}=?", (gid,)).fetchone()
            except Exception as e:
                # ตารางยังไม่ถูกสร้าง/สคีมาต่าง → ข้ามตัวนั้น ห้ามทำให้ทั้งทะเบียนพัง
                print(f"[groupmap] นับ {table}.{col} ไม่ได้: {e}", flush=True)
                continue
            n = int((row["c"] if row else 0) or 0)
            if n:
                out[label] = out.get(label, 0) + n
    return out


def _group_display_name(gid: str) -> str:
    """ชื่อกลุ่มจาก LINE — ได้เฉพาะกลุ่มที่บอทยังอยู่ (ออกจากกลุ่มแล้วจะไม่มีชื่อให้)
    🔴 จึงต้องเรียกทะเบียน 'ก่อน' เตะบอทเก่าออก ไม่ใช่หลัง"""
    gid = gid or ""
    if gid.startswith("U"):
        return "(แชทส่วนตัว)"
    if not gid.startswith("C"):
        return "(ไม่ทราบชนิด)"
    try:
        return ((line_bot_api.get_group_summary(gid).group_name or "").strip() or "(กลุ่มไม่มีชื่อ)")
    except Exception as e:
        return f"(ขอชื่อไม่ได้ — บอทอาจไม่อยู่ในกลุ่มแล้ว: {type(e).__name__})"


def build_group_registry(max_groups: int = 40, with_names: bool = True) -> str:
    """ทะเบียนกลุ่มทั้งหมด = รายการงานตอนย้าย OA (id เก่า + ชื่อ + env ที่ต้องแก้ + ข้อมูลที่ผูกอยู่)"""
    gids = set()
    try:
        with _db() as conn:
            for r in conn.execute("SELECT group_id FROM groups").fetchall():
                if r["group_id"]:
                    gids.add(r["group_id"])
    except Exception as e:
        print(f"[groupmap] อ่านตาราง groups ไม่ได้: {e}", flush=True)
    # กลุ่มที่ตั้งไว้ใน env แต่บอทยังไม่เคยเห็นข้อความ ก็ต้องอยู่ในทะเบียนด้วย
    for lst in (SLIP_GROUPS, RESV_GROUPS, RESV_EXCLUDE_GROUPS, RESV_INFO_GROUPS, IGNORE_GROUPS,
                PAYABLE_GROUPS, RECON_GROUPS, INCOME_ONLY_GROUPS, DINING_GROUPS):
        gids.update(x for x in lst if x)
    for val in (BAR_GROUP_ID, STAFF_GROUP_ID, CONTENT_HEARTBEAT_GROUP):
        if val:
            gids.add(val)
    for d in (PAYABLE_MIRROR, REPORT_REDIRECT):
        gids.update(k for k in d if k)
        gids.update(v for v in d.values() if v)
    gids.update(k for k in _oa_route if k)
    gids.update(x for x in ADMIN_USER_IDS if x.startswith(("C", "R")))   # แอดมินที่เป็นกลุ่ม (ไม่ใช่คน)

    if not gids:
        return "📋 ทะเบียนกลุ่ม — ยังไม่มีกลุ่มไหนเลย"

    rows = []
    for gid in gids:
        counts = _group_row_counts(gid)
        rows.append((sum(counts.values()), gid, counts, _group_env_hits(gid)))
    # 🔴 กลุ่มที่ 'ตั้งไว้ใน env' ต้องขึ้นก่อนเสมอ แม้ยังไม่มีข้อมูลสักแถว — มันคือกลุ่มที่ต้องย้าย
    #    ของเดิมเรียงด้วยจำนวนแถวอย่างเดียว → กลุ่มร้างที่บอทเคยเห็นผ่านๆ เบียดกลุ่มจริงตกรายการได้
    #    (เทสจับได้: กลุ่มร้าง 200 กลุ่ม ดัน PAYABLE_GROUPS หลุดหายไปทั้งกลุ่ม)
    rows.sort(key=lambda r: (0 if r[3] else 1, -r[0], r[1]))

    head = (f"📋 ทะเบียนกลุ่ม ({len(rows)} กลุ่ม)\n"
            "ใช้เป็น 'ภาพก่อนย้าย OA' — เก็บไว้ก่อนเตะบอทเก่าออกจากกลุ่ม\n"
            "━━━━━━━━━━━━━")
    out, shown = [head], 0
    for total, gid, counts, envs in rows[:max_groups]:
        shown += 1
        data = " · ".join(f"{k} {v:,}" for k, v in counts.items()) or "ไม่มีข้อมูลผูกอยู่"
        out.append(
            f"\n{shown}) {_group_display_name(gid) if with_names else ''}\n"
            f"{gid}\n"
            f"⚙️ env: {', '.join(envs) if envs else '— ไม่ได้ตั้งไว้ที่ไหนเลย'}\n"
            f"🗃️ {data}")
    if len(rows) > max_groups:
        # ตัดข้อมูลทิ้ง = ต้องเห็นชัดว่าตัด ห้ามให้เข้าใจว่านี่คือรายการครบ
        out.append(f"\n⚠️ ตัดไป {len(rows) - max_groups} กลุ่ม (เกิน {max_groups}) "
                   "— ที่เหลือไม่ได้ตั้งไว้ใน env และไม่มีข้อมูลผูกอยู่ ดูครบจาก log")
    out.append("\n━━━━━━━━━━━━━\n🔴 group id เปลี่ยนตาม provider — ย้าย OA แล้วต้องแมปใหม่ทุกตัว")
    text = "\n".join(out)
    # LINE รับข้อความละ 5,000 ตัวอักษร — ยาวเกินแล้วถูกตัดทิ้งเงียบๆ ดีกว่าตัดเองแล้วบอก
    if len(text) > 4800:
        text = text[:4700].rstrip() + "\n…\n⚠️ ตัดเพราะยาวเกินที่ LINE ส่งได้ — ดูที่เหลือจาก log"
    return text


# ── ย้ายกลุ่ม: id เก่า → id ใหม่ (ขั้น 4 ของ §3.60 ย้าย OA ไปบัญชีไส้ย่าง) ─────────────
# 🔴 ทำไมต้องมี: OA ใหม่คนละ provider = group id ใหม่หมด แต่ข้อมูลเงิน (สลิป/หนี้/บิลโต๊ะ/จอง)
#    ผูกกับ id เก่า → ไม่ย้าย = รายงาน/สรุปหนี้ของกลุ่มเดิมเริ่มจาก 0 เหมือนไม่เคยมีข้อมูล
# ⚖️ กติกา: ดูก่อนเสมอ (พิมพ์ครั้งแรกไม่แตะอะไร) · ย้ายจริงต้องพิมพ์ 'ยืนยัน' ต่อท้าย
#    · ย้ายทั้งหมดใน transaction เดียว พลาดตรงไหน = ยกเลิกทั้งก้อน ไม่มีครึ่งๆ กลางๆ
#    · เจอค่าใน meta ที่ไม่รู้จัก หรือกลุ่มใหม่มีค่าเงินของตัวเองอยู่แล้ว = หยุด ห้ามเดาว่าจะเอาค่าไหน
_GROUP_ID_RE = re.compile(r"^[CR][0-9a-f]{32}$")

# meta ที่ 'เป็นของกลุ่ม' ต้องย้ายตามไป (ค่าเงินยกมา/ยอดสะสม/การตั้งค่าเปิด-ปิด)
_GROUP_META_MOVE = ("payable_opening", "dining_balance", "payablepend", "slipoff", "noreport")
# meta ชั่วคราว/สถานะของบอทตัวเก่า — ไม่ย้าย
#   left = 'บอทเก่าโดนเตะ' ย้ายไป = กลุ่มใหม่ถูกมาร์คว่าบอทไม่อยู่ → เลิกส่งรายงานเงียบๆ
_GROUP_META_SKIP = ("left", "resvdraft", "resvbuf", "sent", "msgonce", "paydel")


def _group_meta_keys(old: str):
    """meta ทุกตัวที่มี id เก่าเป็นท่อนหนึ่งของ key — คืน (ต้องย้าย[(key,value,newkey)], ข้าม[key], ไม่รู้จัก[key])"""
    move, skip, unknown = [], [], []
    with _db() as conn:
        rows = conn.execute("SELECT key, value FROM meta WHERE key LIKE ?", (f"%{old}%",)).fetchall()
    for r in rows:
        key, val = r["key"], r["value"]
        parts = key.split(":")
        if old not in parts[1:]:
            continue                      # id เก่าเป็นแค่ส่วนหนึ่งของคำอื่น ไม่ใช่ท่อนของ key
        if parts[0] in _GROUP_META_SKIP:
            skip.append(key)
        elif parts[0] in _GROUP_META_MOVE:
            move.append((key, val, None))
        else:
            unknown.append(key)
    return move, skip, unknown


def _group_move_plan(old: str, new: str) -> dict:
    """ดูว่าจะย้ายอะไรบ้าง — ไม่แตะข้อมูล · errors ไม่ว่าง = ห้ามย้าย"""
    errors = []
    if not _GROUP_ID_RE.match(old or "") or not _GROUP_ID_RE.match(new or ""):
        errors.append("id ต้องเป็นรูปแบบ C + เลขฐาน16 32 ตัว (ก๊อปจาก 'ทะเบียนกลุ่ม' / 'groupid')")
        return {"errors": errors, "tables": [], "meta": [], "skip": [], "env": []}
    if old == new:
        errors.append("id เก่ากับใหม่เป็นตัวเดียวกัน")
    tables = []
    for label, table, col in _GROUP_ID_TABLES:
        # แยก connection ต่อตาราง — Postgres: คำสั่งที่ error ทำให้ทั้ง transaction ใช้ต่อไม่ได้
        try:
            with _db() as conn:
                n_old = int(conn.execute(f"SELECT COUNT(*) c FROM {table} WHERE {col}=?", (old,)).fetchone()["c"] or 0)
                n_new = int(conn.execute(f"SELECT COUNT(*) c FROM {table} WHERE {col}=?", (new,)).fetchone()["c"] or 0)
        except Exception as e:
            # 'ไม่รู้' ≠ 0 — นับไม่ได้ = ไม่รู้ว่ามีข้อมูลค้างไหม → ห้ามย้าย
            errors.append(f"นับ {label} ({table}) ไม่ได้: {type(e).__name__}")
            continue
        tables.append((label, table, col, n_old, n_new))
    move, skip, unknown = _group_meta_keys(old)
    if unknown:
        errors.append("เจอ meta ที่ยังไม่รู้ว่าต้องย้ายไหม: " + ", ".join(unknown[:5])
                      + " — ต้องเพิ่มใน _GROUP_META_MOVE หรือ _GROUP_META_SKIP ก่อน")
    meta = []
    with _db() as conn:
        for key, val, _ in move:
            nk = ":".join(new if p == old else p for p in key.split(":"))
            row = conn.execute("SELECT value FROM meta WHERE key=?", (nk,)).fetchone()
            cur = row["value"] if row else None
            # กลุ่มใหม่มีค่าของตัวเองอยู่แล้ว และไม่ตรงกับของเก่า → ไม่รู้ว่าค่าไหนถูก ห้ามทับ
            if cur not in (None, "") and cur != val:
                errors.append(f"กลุ่มใหม่มี {nk.split(':')[0]} ของตัวเองแล้ว ({cur}) ไม่ตรงกับของเก่า ({val})")
            meta.append((key, val, nk))
    return {"errors": errors, "tables": tables, "meta": meta, "skip": skip,
            "env": _group_env_hits(old)}


def _group_move_text(old: str, new: str, plan: dict, done: bool = False) -> str:
    head = "✅ ย้ายกลุ่มเรียบร้อย" if done else "🔍 ย้ายกลุ่ม (ดูก่อน — ยังไม่ได้แตะข้อมูล)"
    out = [head, f"เก่า {old}", f"ใหม่ {new}", "━━━━━━━━━━━━━"]
    rows = [(l, a, b) for l, _t, _c, a, b in plan["tables"] if a or b]
    if rows:
        for l, a, b in rows:
            out.append(f"• {l}: {a:,} แถว" + (f" (กลุ่มใหม่มีอยู่แล้ว {b:,} → รวมกัน)" if b else ""))
    else:
        out.append("• ไม่มีข้อมูลในตารางผูกกับ id เก่า")
    for key, val, nk in plan["meta"]:
        out.append(f"• ค่า {key.split(':')[0]} = {val}")
    if plan["skip"]:
        out.append(f"• ไม่ย้าย (สถานะชั่วคราวของบอทเก่า): {len(plan['skip'])} ค่า")
    if plan["env"]:
        out.append("━━━━━━━━━━━━━\n⚙️ env ที่ต้องแก้เองบน Render (id เก่า → ใหม่):\n" + ", ".join(plan["env"]))
    if plan["errors"]:
        out.append("━━━━━━━━━━━━━\n⛔ ย้ายไม่ได้:\n" + "\n".join(f"- {e}" for e in plan["errors"]))
    elif not done:
        out.append(f"━━━━━━━━━━━━━\nย้ายจริง พิมพ์:\nย้ายกลุ่ม {old} {new} ยืนยัน")
    return "\n".join(out)


def group_move_execute(old: str, new: str, by: str = "") -> tuple:
    """ย้ายจริง — คืน (สำเร็จ?, ข้อความ) · ทำทั้งหมดใน transaction เดียว"""
    plan = _group_move_plan(old, new)
    if plan["errors"]:
        return False, _group_move_text(old, new, plan)
    try:
        with _db() as conn:
            for _l, table, col, _a, _b in plan["tables"]:
                conn.execute(f"UPDATE {table} SET {col}=? WHERE {col}=?", (new, old))
            for key, val, nk in plan["meta"]:
                conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (nk, val))
                conn.execute("DELETE FROM meta WHERE key=?", (key,))
            # slip_allow = รายชื่อกลุ่มรับสลิป (ทั้งก้อนในคีย์เดียว · ชนะ env SLIP_GROUPS) — ไม่ใช่ meta ต่อกลุ่ม
            # 🪤 6 ธ.ค. 69: ลืมแทนตรงนี้ → Staff ย้ายแล้ว 'เช็คสลิป ❌' เงียบ จนพิมพ์ groupid เจอ
            row = conn.execute("SELECT value FROM meta WHERE key='slip_allow'").fetchone()
            allow = [g for g in ((row["value"] if row else "") or "").split(",") if g]
            if old in allow:
                allow = [new if g == old else g for g in allow]
                allow = list(dict.fromkeys(allow))   # กันซ้ำถ้ากลุ่มใหม่อยู่ในลิสต์อยู่แล้ว
                conn.execute("UPDATE meta SET value=? WHERE key='slip_allow'", (",".join(allow),))
            conn.execute("INSERT INTO groups (group_id) VALUES (?) ON CONFLICT DO NOTHING", (new,))
            conn.execute("DELETE FROM groups WHERE group_id=?", (old,))
            # ตรวจในก้อนเดียวกัน: ยังเหลือแถวผูก id เก่า = ย้ายไม่ครบ → raise ให้ rollback ทั้งก้อน
            for _l, table, col, _a, _b in plan["tables"]:
                left = int(conn.execute(f"SELECT COUNT(*) c FROM {table} WHERE {col}=?", (old,)).fetchone()["c"] or 0)
                if left:
                    raise RuntimeError(f"{table}.{col} ยังเหลือ {left} แถว")
            conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (f"groupmove:{old}", json.dumps({
                             "new": new, "by": by, "at": datetime.now(TZ).isoformat(timespec="seconds"),
                             "rows": {t[1] + "." + t[2]: t[3] for t in plan["tables"] if t[3]},
                             "meta": [m[0] for m in plan["meta"]]}, ensure_ascii=False)))
    except Exception as e:
        print(f"[groupmove] 🔴 ล้ม → rollback ทั้งก้อน {old}→{new}: {e}", flush=True)
        return False, f"⛔ ย้ายไม่สำเร็จ — ยกเลิกทั้งหมด ข้อมูลยังอยู่ที่ id เก่าครบ\n({type(e).__name__}: {e})"
    print(f"[groupmove] ✅ {old}→{new} โดย {by}: {plan['tables']} meta={plan['meta']}", flush=True)
    return True, _group_move_text(old, new, plan, done=True)


def build_help(group_id: str) -> str:
    """เมนูคำสั่ง — แสดงเฉพาะหมวดที่กลุ่มนั้นใช้ได้ (สลิป/จอง/บัญชีหนี้)"""
    if group_id in PAYABLE_GROUPS:
        return "\n".join([
            f"🤖 คำสั่งบอทเอด — บัญชีหนี้ {PAYABLE_VENDOR}",
            "─────────────────",
            "💰 บัญชีเจ้าหนี้",
            "• ส่งรูปบิลซื้อ → บอทอ่านยอด เพิ่มหนี้ให้",
            "• ส่งรูปสลิปโอนจ่าย → บอทอ่านยอด ลดหนี้ให้",
            "  (เขียนวันที่กำกับบนสลิป เช่น '6/6' → บอทตัดยอดค้างวันนั้นให้: ครบ=ลบบรรทัด, บางส่วน=ลดยอด)",
            "• บิล 3500 → บันทึกบิลด้วยตัวเลข (กรณีไม่มีรูป)",
            "• บิล 6/6 24153 → ลงบิลย้อนวันที่ (วัน/เดือน ยอด)",
            "• ตั้งยอดยกมา 12000 → ตั้งยอดค้างเก่า (ครั้งเดียวตอนเริ่ม)",
            "• สรุปหนี้ → ดูยอดค้างวันนี้",
            "• สรุปหนี้ 2026-06-09 → ดูย้อนหลัง (ตามวันที่)",
            "• รายการบิล → ดูบิลทั้งหมด + ที่มา (เช็กว่ามาจากไหน)",
            "• จัดยอดใหม่ → จับคู่จ่าย↔บิลใหม่ (ยอดค้างคงเดิม, เพี้ยนเมื่อไหร่ยกเลิกเอง)",
            "• ลบบิลล่าสุด / ลบจ่ายล่าสุด → แก้กรณีบันทึกผิด",
            "• ลบวันที่ 6/6 → ลบทุกบิล/จ่ายของวันนั้น",
            "• ล้างบัญชีหนี้ → ล้างทั้งหมด เริ่มนับใหม่ (มีปุ่มยืนยัน)",
            "• ทดสอบรายงานหนี้ → ส่งสรุปหนี้เดี๋ยวนี้ (เช็คการส่ง/redirect)",
            "⏰ บอทเด้งสรุปหนี้ให้เองทุกครั้งที่บันทึก 'บิลซื้อ/การจ่าย' (เด้งสรุปทั้งคู่)",
            "─────────────────",
            "• groupid → ดู Group ID | help → เมนูนี้",
        ])
    lines = ["🤖 คำสั่งบอทเอด", "─────────────────"]
    if _slip_enabled(group_id):
        lines += [
            "📊 สลิป / รายงาน",
            "• ส่งรูปสลิป → บอทตรวจให้อัตโนมัติ (ผ่าน=เงียบ)",
            "• สรุป → รายงานสลิปวันนี้",
            "• สรุป 2026-06-09 → รายงานย้อนหลัง (ตามวันที่)",
            "• รายงานเมื่อวาน → ส่งรายงานเมื่อวานเข้ากลุ่ม",
            "• เพิ่มสลิป 114 → กรอกยอดเองเมื่อบอทอ่านรูปไม่ออก",
            "  (ย้อนวัน: เพิ่มสลิปเมื่อวาน 114 / เพิ่มสลิป 6/6 114)",
            "• ลบล่าสุด / ลบ 3 → ลบสลิป (เลขดูจาก 'สรุป')",
            "• ลบ 29/6 3 / ลบเมื่อวาน 3 → ลบสลิปย้อนวัน (เลขดูจาก 'สรุป 2026-06-29')",
            "• ล้างวันนี้ → ล้างสลิปวันนี้ทั้งหมด (มีปุ่มยืนยัน)",
            "",
        ]
    if _dining_enabled(group_id):
        lines += [
            "🧾 กระทบบิล-สลิป (โอนขาด/เกิน)",
            "• ส่งรูปบิลร้าน + สลิปโอน → บอทเทียบยอดให้",
            "  (รูปเดียวกัน=แม่นสุด / แยกรูปก็ได้ จับคู่ตามเวลา)",
            "• โอนขาด = เตือน + ปุ่มเก็บส่วนต่าง | โอนเกิน = เตือน + ปุ่มยืนยัน",
            "  (โอนเกิน เลือก: ✅ เกินจริง→เก็บทริป / 🔧 บอทอ่านผิด→ใช้ยอดบิล)",
            "• เก็บส่วนต่างครบ → กดปุ่ม ✅ เก็บครบแล้ว ใต้ข้อความเตือน (ตัดยอดโต๊ะนั้น)",
            "• ยอดสะสม → ดูยอด + โต๊ะที่ยังไม่เคลียร์ (มีปุ่มปิดยอดทริป)",
            "• เก็บครบแล้ว → ปิดยอดทั้งทริป รีเซ็ตเป็น 0 (ใช้ตอนสิ้นวัน)",
            "",
        ]
    if (RESV_GROUPS and group_id in RESV_GROUPS) or BAR_GROUP_ID:
        lines += [
            "🔔 จองโต๊ะ",
            "• พิมพ์จองปกติ เช่น:",
            "  จองโต๊ะคุณเอ 4คน วันนี้ 2ทุ่ม โซนA",
            "• ต้องครบ: ชื่อ / จำนวนคน / วันเวลา / โซน (ขาด=บอทถาม)",
            "• จองล่วงหน้า: ใส่วัน เช่น พรุ่งนี้/เสาร์นี้",
            "• กดปุ่ม ✅ คอนเฟิร์มการจอง บนการ์ด",
            "• สรุปจอง → ดูรายการจอง (วันนี้+ล่วงหน้า)",
            "",
        ]
    lines += [
        "🛠️ ทั่วไป",
        "• groupid → ดู Group ID ของกลุ่ม",
        "• คู่มือ → วิธีใช้แบบละเอียด",
        "• ปิดสลิป / เปิดสลิป → ปิด/เปิดระบบสลิปทั้งกลุ่ม (ปิดรายงาน = หยุดแค่รายงานสรุป)",
        "• กลุ่มนี้รับสลิป → ตั้งให้เฉพาะกลุ่มนี้รับสลิป กลุ่มอื่นเงียบหมด (ล้างกลุ่มสลิป = ยกเลิก)",
        "• ล้างทั้งหมด → ล้างข้อมูลกลุ่มนี้ทั้งหมด (สลิป+จอง มีปุ่มยืนยัน)",
        "• help / คำสั่ง → เมนูนี้",
    ]
    return "\n".join(lines)


def build_manual(group_id: str) -> str:
    """คู่มือใช้งานแบบย่อ (พิมพ์ 'คู่มือ') — แสดงเฉพาะหมวดที่กลุ่มนั้นใช้ได้"""
    if group_id in PAYABLE_GROUPS:
        return (
            f"📖 คู่มือ — บัญชีหนี้ {PAYABLE_VENDOR}\n\n"
            "💰 หลักการ\n"
            "• ส่งรูป 'บิลซื้อ' ในกลุ่ม → บอทอ่านยอดรวม แล้ว 'เพิ่มหนี้'\n"
            "• ส่งรูป 'สลิปโอนจ่าย' → บอทอ่านยอด แล้ว 'ลดหนี้' (กันสลิปซ้ำด้วยเลขอ้างอิง)\n"
            "• เขียนวันที่กำกับบนสลิป (เช่น '6/6') → บอทตัดยอดค้างของวันนั้นออก (จ่ายครบ=ลบบรรทัด, บางส่วน=ลดยอด); ไม่เขียนก็ได้ บอทลองจับจากยอดที่ตรง\n"
            "• บอทตอบยอดค้างสะสมล่าสุดให้ทุกครั้ง\n\n"
            "🚀 เริ่มใช้ครั้งแรก\n"
            "• พิมพ์ 'ตั้งยอดยกมา 12000' ใส่ยอดค้างเก่าก้อนเดียว\n"
            "• หรือวางบล็อก 'ค้าง' (ยอดค้างยกมารายวัน) → บอทลงเป็นบิลรายวัน กระจายทุกบรรทัดในรายงาน:\n"
            "   ค้าง / 6/6=24153 (ค้าง 14153) / 13/6=8074\n"
            "   (มีวงเล็บใช้เลขในวงเล็บ; วางบล็อกใหม่ = แทนที่ของเดิม)\n\n"
            "📊 ดูยอด\n"
            "• สรุปหนี้ → ยอดค้างวันนี้ (ยกเข้า + บิล − จ่าย = ค้างสะสม)\n"
            "• สรุปหนี้ 2026-06-09 → ดูย้อนหลังตามวันที่\n\n"
            "🧹 แก้ที่ผิด\n"
            "• ลบบิลล่าสุด / ลบจ่ายล่าสุด\n"
            "• ล้างบัญชีหนี้ → ล้างทั้งหมด เริ่มนับใหม่ (มีปุ่มยืนยัน)\n\n"
            "⏰ บอทเด้งสรุปหนี้ให้เองทุกครั้งที่บันทึก 'บิลซื้อ/การจ่าย' (เด้งสรุปทั้งคู่; บรรทัดจ่ายครบโชว์รอบนั้นแล้วรอบถัดไปหาย)\n"
            "ℹ️ help → เมนูคำสั่ง | groupid → ดูข้อมูลกลุ่ม"
        )
    slip_on = _slip_enabled(group_id)
    resv_on = (RESV_GROUPS and group_id in RESV_GROUPS) and group_id not in RESV_EXCLUDE_GROUPS
    blocks = ["📖 คู่มือใช้งานบอทเอด"]
    if slip_on:
        blocks.append(
            "\n📊 ตรวจสลิป\n"
            "• ส่งรูปสลิปในกลุ่ม → บอทตรวจให้อัตโนมัติ\n"
            "• ✅ ผ่าน = เงียบ (ปกติ)\n"
            "• ⚠️ น่าสังเกต / 🚨 ต้องสงสัย = บอทเตือน อย่าเพิ่งรับเงินจนกว่าจะตรวจ\n"
            "คำสั่ง:\n"
            "• สรุป → รายงานสลิปวันนี้\n"
            "• สรุป 2026-06-09 → รายงานย้อนหลัง (ปี-เดือน-วัน)\n"
            "• รายงานเมื่อวาน → ส่งรายงานเมื่อวานอีกครั้ง\n"
            "• เพิ่มสลิป 114 → กรอกยอดเอง (ใช้ตอนบอทอ่านรูปไม่ออก เช่น ถ่ายจอเบลอ/มืด) ใส่โน๊ตได้: เพิ่มสลิป 114 โต๊ะ5\n"
            "   ย้อนวัน (กรณีเคลียร์ยอดหลังเที่ยงคืน): เพิ่มสลิปเมื่อวาน 114 หรือ เพิ่มสลิป 6/6 114\n"
            "• ลบล่าสุด / ลบ 3 → ลบสลิป (เลขดูจาก 'สรุป')\n"
            "• ลบ 29/6 3 / ลบเมื่อวาน 3 → ลบสลิปย้อนวัน\n"
            "• ล้างวันนี้ → ล้างสลิปวันนี้ทั้งหมด (มีปุ่มยืนยัน)\n"
            "⏰ บอทส่งสรุปสลิปเมื่อวานให้เองทุก 00:30"
        )
    if resv_on:
        blocks.append(
            "\n🔔 จองโต๊ะ\n"
            "พิมพ์จองตามปกติ เช่น\n"
            "  จองโต๊ะคุณเอ 4คน วันนี้ 2ทุ่ม โซนA\n"
            "• ต้องครบ: ชื่อ / จำนวนคน / วันเวลา / โซน (ขาด=บอทถาม)\n"
            "• จองล่วงหน้า ใส่วัน เช่น พรุ่งนี้ / เสาร์นี้\n"
            "• กดปุ่ม ✅ คอนเฟิร์มการจอง บนการ์ดเมื่อรับจองแล้ว\n"
            "• ยังไม่กดคอนเฟิร์ม บอทจะย้ำเตือนซ้ำจนกว่าจะกด\n"
            "คำสั่ง:\n"
            "• สรุปจอง → ดูรายการจอง (วันนี้ + ล่วงหน้า)\n"
            f"⏰ บอทส่งรายงานจองเอง 2 รอบ: จองล่วงหน้า {RESV_ADVANCE_SUMMARY_HOUR:02d}:00 | จองวันนี้ {RESV_TODAY_SUMMARY_HOUR:02d}:00"
        )
    blocks.append("\nℹ️ help → เมนูคำสั่ง | groupid → ดูข้อมูลกลุ่ม")
    return "\n".join(blocks)


@handler.add(LeaveEvent)
def handle_leave(event):
    """บอทถูกเตะออก/ออกจากกลุ่ม → มาร์คเลิกส่งรายงาน-สรุปกลุ่มนั้น (กันค้าง retry/สแปม)"""
    gid = getattr(event.source, "group_id", None) or getattr(event.source, "room_id", None)
    if gid:
        _mark_group_left(gid)


@handler.add(UnsendEvent)
def handle_unsend(event):
    """มีคน 'ยกเลิกข้อความ (unsend)' รูปในกลุ่ม → ถอดสลิป/บิลที่บันทึกจากรูปนั้นออก
    กันเงินผี: ผู้ส่งเรียกคืนสลิปหลังบอทนับไปแล้ว (รูปหายจากแชท แต่ยอดยังค้าง)"""
    gid = getattr(event.source, "group_id", None) or getattr(event.source, "room_id", None)
    mid = getattr(getattr(event, "unsend", None), "message_id", None)
    if not gid or not mid:
        return
    removed_amt = None
    try:
        with _db() as conn:
            srow = conn.execute("SELECT id, amount FROM slips WHERE group_id=? AND message_id=?",
                                (gid, mid)).fetchone()
            if srow:
                conn.execute("DELETE FROM slips WHERE id=?", (srow["id"],))
                removed_amt = float(srow["amount"] or 0)
            conn.execute("DELETE FROM dining_bills WHERE group_id=? AND message_id=?", (gid, mid))
            conn.commit()
    except Exception as e:
        print(f"[unsend] cleanup error group={gid} msg={mid}: {e}", flush=True)
        return
    if removed_amt is not None:
        print(f"[unsend] ถอดสลิปที่ถูกยกเลิก {removed_amt:,.2f} group={gid}", flush=True)
        try:
            _push(gid, TextSendMessage(
                text=f"↩️ มีการยกเลิกรูปสลิป — ถอดยอด {removed_amt:,.2f} บาท ออกจากรายรับแล้ว (กันนับเงินผี)"))
        except Exception:
            pass


@handler.add(JoinEvent)
def handle_join(event):
    """บอทถูกเชิญเข้ากลุ่ม (กลับมา) → ปลดมาร์ค กลับมาส่งปกติ"""
    gid = getattr(event.source, "group_id", None) or getattr(event.source, "room_id", None)
    if gid:
        _clear_group_left(gid)


@handler.add(MessageEvent, message=TextMessage)
def handle_text(event):
    if _is_customer_dm(event):
        return
    text     = event.message.text.strip()
    _cmd     = _cmd_key(text)      # ใช้เทียบ 'คำสั่งทั้งข้อความ' เท่านั้น (ถอดคำลงท้ายแล้ว)
    group_id = getattr(event.source, "group_id", event.source.user_id)
    print(f"[GROUP_ID] source_type={event.source.type} id={group_id} text={text}", flush=True)
    if group_id in IGNORE_GROUPS:
        return   # กลุ่มที่สั่งให้เมินทั้งหมด → ไม่ทำอะไรเลย
    # กัน LINE webhook redelivery ยิงข้อความเดิมซ้ำ → คำสั่งทำงานซ้ำ/เด้งสรุปรัวๆ (สแปม)
    # ข้อความเดิม (message_id เดียว) ประมวลผลครั้งเดียวพอ · redelivery = no-op ตอบ 200 เร็ว LINE เลิก retry
    if not _msg_once(getattr(event.message, "id", None), "text"):
        print(f"[skip] ข้อความนี้ประมวลผลแล้ว (message_id ซ้ำ) group={group_id}", flush=True)
        return
    _clear_group_left(group_id)   # มีข้อความเข้ามา = บอทยังอยู่ในกลุ่ม → ปลดมาร์ค left ถ้าเคยติด (self-heal)
    if _cmd in ("เช็คระบบจอง", "เช็กระบบจอง") and _is_admin_event(event):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=_book_health_text()))
        return
    _fb_act = {"ตั้งค่าเฟซบุ๊กจอง": "link", "ตั้งค่าเฟสบุ๊คจอง": "link", "ตั้งค่าเฟสบุ๊กจอง": "link", "เปิดปุ่มเฟซบุ๊ก": "on", "เปิดปุ่มเฟสบุ๊ค": "on", "เปิดปุ่มเฟสบุ๊ก": "on", "ปิดปุ่มเฟซบุ๊ก": "off", "ปิดปุ่มเฟสบุ๊ค": "off", "ปิดปุ่มเฟสบุ๊ก": "off"}.get(_cmd)
    if _fb_act and _is_admin_event(event):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=_fb_setup(_fb_act)))
        return
    # เมนูคำสั่ง
    if _cmd in ("help", "คำสั่ง", "ช่วยเหลือ", "เมนู", "menu", "คำสั่งบอท"):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_help(group_id)))
        return
    # คู่มือใช้งานแบบย่อ
    if _cmd in ("คู่มือ", "วิธีใช้", "manual", "คู่มือการใช้งาน"):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_manual(group_id)))
        return
    # พิมพ์ "groupid" → บอทตอบ Group ID + บทบาทของกลุ่มนี้ (ไว้เช็ก/ตั้งค่า env)
    if text.lower().replace(" ", "") == "groupid":
        roles = [
            "📊 เช็คสลิป/รายงาน: " + ("✅ ใช่" if _slip_enabled(group_id) else "❌ ไม่"),
            "🔔 รับจองวันนี้: "     + ("🚫 ปิดจอง (RESV_EXCLUDE_GROUPS)" if group_id in RESV_EXCLUDE_GROUPS
                                       else ("✅ ใช่" if (RESV_GROUPS and group_id in RESV_GROUPS) else "❌ ไม่ (ต้องเพิ่มใน RESV_GROUPS)")),
            "📅 กลุ่มบาร์น้ำ: "      + ("✅ ใช่" if (BAR_GROUP_ID and group_id == BAR_GROUP_ID) else "❌ ไม่"),
            f"💰 บัญชีหนี้ {PAYABLE_VENDOR}: " + ("✅ ใช่" if group_id in PAYABLE_GROUPS else "❌ ไม่ (ต้องเพิ่มใน PAYABLE_GROUPS)"),
            "🧾 กระทบบิล-สลิป (โอนขาด/เกิน): " + ("✅ เปิด" if _dining_enabled(group_id) else "❌ ปิด (ต้องเพิ่มใน DINING_GROUPS)"),
        ]
        if group_id in REPORT_REDIRECT:
            roles.append(f"📤 รายงานส่งต่อไปกลุ่ม: {REPORT_REDIRECT[group_id]}")
        if group_id in REPORT_REDIRECT.values():
            roles.append("📥 กลุ่มนี้เป็นปลายทางรับรายงานจากกลุ่มอื่น")
        if group_id in PAYABLE_MIRROR:
            roles.append(f"🪞 บัญชีหนี้แบบ mirror: กลุ่มนี้=กลุ่มทำงาน (ส่งบิล/สลิป + ยืนยันรายตัวที่นี่); สรุปรายวันไปที่ {PAYABLE_MIRROR[group_id]}")
        if group_id in _PAYABLE_PRIMARY_OF:
            roles.append("🪞 บัญชีหนี้แบบ mirror: กลุ่มนี้=กลุ่มดูสรุป (รับเฉพาะสรุปรายวันของบัญชีร่วม ไม่เด้งทุกบิล/สลิป)")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"🆔 Group ID:\n{group_id}\n─────────────────\n" + "\n".join(roles)))
        return
    # ทะเบียนกลุ่มทั้งหมด (แอดมินเท่านั้น) — ใช้ตอนย้าย OA: เก็บ id เก่าให้ครบก่อนเตะบอทเก่าออก
    if _cmd in ("ทะเบียนกลุ่ม", "ทะเบียน", "groupmap", "groups"):
        uid = getattr(event.source, "user_id", "") or ""
        # ไม่ได้ตั้งแอดมินไว้ = ไม่รู้ว่าใครมีสิทธิ์ → ไม่เปิดให้ใครเลย (ทะเบียนบอกปริมาณข้อมูลของร้าน)
        if not ADMIN_USER_IDS:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="🔒 คำสั่งนี้ต้องตั้ง LINE_ADMIN_USER_ID ก่อน"))
            return
        if uid not in ADMIN_USER_IDS:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="🔒 คำสั่งนี้ใช้ได้เฉพาะแอดมิน"))
            return
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_group_registry()))
        return
    # ย้ายกลุ่ม id เก่า → ใหม่ (แอดมินเท่านั้น · ขั้น 4 ของการย้าย OA §3.60)
    # 'ย้ายกลุ่ม <เก่า> <ใหม่>' = ดูก่อน · ต่อท้าย 'ยืนยัน' = ย้ายจริง
    if text.startswith("ย้ายกลุ่ม"):
        uid = getattr(event.source, "user_id", "") or ""
        if not ADMIN_USER_IDS or uid not in ADMIN_USER_IDS:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="🔒 คำสั่งนี้ใช้ได้เฉพาะแอดมิน"))
            return
        parts = text.split()
        if len(parts) not in (3, 4) or (len(parts) == 4 and parts[3] != "ยืนยัน"):
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="วิธีใช้: ย้ายกลุ่ม <id เก่า> <id ใหม่>\n(ดูก่อน แล้วค่อยต่อท้าย 'ยืนยัน' เพื่อย้ายจริง)"))
            return
        old, new = parts[1], parts[2]
        if len(parts) == 4:
            _ok, msg = group_move_execute(old, new, by=get_display_name(event.source))
        else:
            msg = _group_move_text(old, new, _group_move_plan(old, new))
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=msg[:4900]))
        return
    # เช็คโควต้า push ที่ใช้ไปเดือนนี้ (แยกราย OA) — ไว้ดูว่าใกล้เต็ม/สลับ OA แล้วหรือยัง
    if _cmd in ("โควต้า", "quota", "โควตา", "push"):
        mon = datetime.now(TZ).strftime("%Y-%m")
        lines = [f"📈 โควต้า push เดือน {mon}"]
        total = 0
        for i in range(len(_push_apis)):
            used = _push_count(i)                 # บอทนับ (เฉพาะที่บอท push)
            real = _line_real_usage(i)            # LINE นับจริง (รวมบรอดแคสต์/ข้อความอื่น)
            shown = real if real is not None else used
            total += shown
            cap  = _push_limit(i)                 # เพดานจริงจาก LINE (คนละแพ็กกันได้)
            cap_t = "ไม่จำกัด" if cap >= _UNLIMITED else f"{cap:,}"
            bar  = "🔴 เต็ม" if shown >= cap else ("🟡" if shown >= cap * 0.9 else "🟢")
            if real is not None and real != used:
                lines.append(f"{bar} OA{i+1}: {real:,}/{cap_t}  (LINE จริง · บอทนับ {used:,})")
            else:
                lines.append(f"{bar} OA{i+1}: {shown:,}/{cap_t}")
        lines.append(f"─────────────────\nรวมทั้งหมด {total} ข้อความ (ยอดจริงจาก LINE)")
        if _oa_route:
            # แผน B: แต่ละกลุ่มผูก OA ของตัวเอง (ไม่มี 'OA ที่ใช้อยู่' ตัวเดียวแบบ failover เก่า)
            here = _oa_route.get(group_id)
            if here:
                _seq = "→".join("OA" + str(i + 1) for i in here)
                lines.append(f"📍 กลุ่มนี้ push ผ่าน {_seq}" + (" (สลับอัตโนมัติเมื่อเต็ม)" if len(here) > 1 else ""))
            else:
                lines.append("📍 กลุ่มนี้ push ผ่าน OA1")
            lines.append("โหมด: แยกกลุ่มคนละ OA (แผน B)" + (" + สลับ OA อัตโนมัติเมื่อเต็ม" if here and len(here) > 1 else ""))
        else:
            active = next((i for i in range(len(_push_apis)) if _push_count(i) < _push_limit(i)), len(_push_apis) - 1)
            lines.append(f"กำลังใช้: OA{active+1}")
        lines.append("ℹ️ นับแบบ LINE: push เข้ากลุ่ม = จำนวนสมาชิก (reply ฟรี ไม่นับ) — เทียบเลขจริงที่ LINE OA Manager")
        if len(_push_apis) == 1:
            lines.append("⚠️ ยังมี OA เดียว — ตั้ง env LINE_CHANNEL_ACCESS_TOKEN_2 เพื่อเปิดตัวสำรอง")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text="\n".join(lines)))
        return
    # ทดสอบ/ส่งซ้ำรายงานสลิปเดี๋ยวนี้ (ไม่ต้องรอ 00:30) — ยิงไปปลายทางจริง (REPORT_REDIRECT + OA_ROUTE)
    #   'ทดสอบรายงาน' = วันนี้; 'ทดสอบรายงาน 2026-07-10' = ส่งซ้ำของวันที่ระบุ (กู้รายงานที่หายรอบ 00:30)
    # ⚠️ ต้อง match แบบเป๊ะ + เว้นกลุ่มหนี้ — ไม่งั้น 'ทดสอบรายงานหนี้' (คำสั่งบัญชีหนี้) จะโดนดักผิด
    _low_tr = text.lower().strip()
    if (group_id not in PAYABLE_GROUPS
            and (_low_tr in ("ทดสอบรายงาน", "ทดสอบรายงานสลิป", "force report")
                 or _low_tr.startswith("ทดสอบรายงาน "))):
        d = datetime.now(TZ).date().isoformat()
        for p in text.split()[1:]:
            try:
                datetime.strptime(p, "%Y-%m-%d"); d = p; break
            except ValueError:
                continue
        dest = _report_dest(group_id)
        try:
            _push(dest, TextSendMessage(text=build_daily_report(group_id, d)))
            note = f" (redirect จากกลุ่มนี้ไป {dest})" if dest != group_id else ""
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text=f"✅ ยิงรายงานสลิป ({d}) เข้าปลายทางแล้ว{note}\nไปเช็คว่าเข้ากลุ่มปลายทางไหม"))
        except Exception as e:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text=f"❌ ส่งรายงานไม่สำเร็จ: {e}\n(ปลายทาง {dest} — เช็คว่า OA ของกลุ่มนั้นอยู่ในกลุ่ม + token ถูก)"))
        return
    # เลือกกลุ่มที่รับรายงานเช็คสลิปอัตโนมัติ (วันละครั้ง SLIP_CHECK_HOUR) — มีได้กลุ่มเดียว
    if group_id not in PAYABLE_GROUPS and _low_tr in ("เปิดเช็คสลิปอัตโนมัติ", "ปิดเช็คสลิปอัตโนมัติ"):
        on = _low_tr.startswith("เปิด")
        _set_meta("slip_check_group", group_id if on else "off")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=(
            f"✅ กลุ่มนี้จะได้รายงานบิลพร้อมเพย์ที่ยังไม่มีสลิปของเมื่อคืน ทุกวัน {SLIP_CHECK_HOUR:02d}:00"
            if on else "🔕 ปิดรายงานเช็คสลิปอัตโนมัติแล้ว (พิมพ์ 'เช็คสลิป' ดูเองได้เสมอ)")))
        return
    # เช็คบิลพร้อมเพย์ที่ยังไม่มีสลิป: 'เช็คสลิป' หรือ 'เช็คสลิป 2026-12-18' (ตอบด้วย reply = ไม่กินโควต้า)
    if group_id not in PAYABLE_GROUPS and (_low_tr == "เช็คสลิป" or _low_tr.startswith("เช็คสลิป ")):
        d = _slip_check_default_day()
        for p in text.split()[1:]:
            try:
                datetime.strptime(p, "%Y-%m-%d"); d = p; break
            except ValueError:
                continue
        try:
            msg = build_slip_check(d)
        except Exception as e:
            msg = f"⚠️ เช็คสลิปพร้อมเพย์ {d} ไม่สำเร็จ: {str(e)[:200]}"
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=msg[:4900]))
        return
    # กลุ่มเจ้าหนี้การค้า → จัดการบัญชีหนี้ (บิล/จ่าย/สรุป) แล้วจบ ไม่ทำระบบสลิป/จองปกติ
    if group_id in PAYABLE_GROUPS:
        handle_payable_text(event, text, group_id)
        return
    # สรุปการจอง (วันนี้ + ล่วงหน้า) — ใช้ได้ทุกกลุ่ม
    # รับ 'สรุปจอง...' แบบขึ้นต้น (เช่น 'สรุปจองโต๊ะ') ด้วย ไม่งั้นตกไปเข้าตัวจับจอง = ถามข้อมูลจองผิด
    #
    # 🔴 คำสั่งนี้ต้องโชว์ 'จองทั้งร้าน' ไม่ใช่เฉพาะจองที่เกิดในกลุ่มที่พิมพ์
    # เคสจริง 22/08/26: จอง #54 (ออม 3 ท่าน 30 ส.ค. โซน A โต๊ะ 12) เข้าที่กลุ่มบาร์น้ำ
    # เจ้าของพิมพ์ 'สรุปจอง' ในกลุ่ม Sound & Pro → ตอบ 'ไม่มีการจอง' ทั้งที่มีอยู่
    # ร้านมีชุดโต๊ะชุดเดียว การกรองตามกลุ่มจึงทำให้คนถามเข้าใจผิดว่าจองหาย
    # (รายงานอัตโนมัติตามเวลายังกรองตามกลุ่มเหมือนเดิม — ตั้งใจให้แต่ละกลุ่มเห็นของตัวเอง)
    _lowq = text.lower().strip()
    if (_lowq in ("รายการจอง", "จองวันนี้", "สรุปโต๊ะ", "สรุปจองโต๊ะ")
            or _lowq.startswith("สรุปจอง") or _lowq.startswith("สรุปการจอง")):
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=build_resv_summary(None, "📋 สรุปการจองทั้งร้าน (วันนี้ + ล่วงหน้า)", upcoming=True)))
        return
    # ยกเลิกจอง #X — "ยกเลิกจอง 38", "ยกเลิก #38", "ยกเลิกการจอง 38" → status=CANCELLED (หยุดย้ำเตือน+ตัดจากสรุป)
    _mcx = _RESV_CANCEL_RE.match(text)
    if _mcx:
        _rid = int(_mcx.group(1))
        _rr = get_reservation(_rid)
        if not _rr:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"❌ ไม่พบการจอง #{_rid}"))
        elif _rr.get("status") == "CANCELLED":
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"ℹ️ การจอง #{_rid} ถูกยกเลิกไปแล้ว"))
        else:
            cancel_reservation(_rid, get_display_name(event.source))
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text=f"🗑️ ยกเลิกการจอง #{_rid} แล้ว\n"
                     f"👤 {_rr.get('customer') or '-'} · {_rr.get('people') or '-'} · โต๊ะ {_rr.get('table_no') or '-'}\n"
                     "(หยุดย้ำเตือน + ตัดออกจากสรุปแล้ว)"))
        return
    # ล้างข้อมูลทั้งหมดของกลุ่มนี้ (สลิป+จอง ทุกวัน) — เตรียมเลิกใช้/รีเซ็ตกลุ่ม (มีปุ่มยืนยัน)
    if _cmd in ("ล้างทั้งหมด", "ล้างกลุ่มนี้", "ล้างข้อมูลทั้งหมด", "รีเซ็ตทั้งหมด"):
        send_reset_all_confirm(event, group_id)
        return
    # เปิด/ปิด 'ระบบสลิปทั้งหมด' ของกลุ่มนี้ (ไม่เช็ค/ไม่เตือน/ไม่รายงาน) — วางนอกบล็อก _slip_enabled เพื่อให้ 'เปิดสลิป' ได้แม้ปิดอยู่
    if _cmd in ("ปิดสลิป", "ปิดเช็คสลิป", "ไม่เช็คสลิป", "ปิดระบบสลิป"):
        _set_meta(f"slipoff:{group_id}", "1")
        _del_meta(f"noreport:{group_id}")   # ปิดสลิปครอบคลุมรายงานอยู่แล้ว
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text="🛑 ปิดระบบสลิปของกลุ่มนี้แล้ว — บอทจะไม่เช็ค/ไม่เตือน/ไม่รายงานสลิปในกลุ่มนี้\n"
                 "(ฟีเจอร์อื่น เช่น การจอง ยังใช้ได้ปกติ)\n"
                 "• เปิดใหม่พิมพ์ 'เปิดสลิป'"))
        return
    if _cmd in ("เปิดสลิป", "เปิดเช็คสลิป", "เปิดระบบสลิป"):
        _del_meta(f"slipoff:{group_id}")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text="✅ เปิดระบบสลิปของกลุ่มนี้แล้ว — กลับมาเช็ค/เตือน/รายงานสลิปตามปกติ"))
        return
    # ตั้ง 'เฉพาะกลุ่มนี้' เป็นกลุ่มรับสลิป → กลุ่มอื่นทั้งหมดเงียบสลิปทันที (พิมพ์ครั้งเดียวในกลุ่มจริง)
    if _cmd in ("กลุ่มนี้รับสลิป", "ตั้งกลุ่มสลิป", "เปิดเฉพาะกลุ่มนี้", "เฉพาะกลุ่มนี้รับสลิป", "ตั้งกลุ่มนี้เป็นกลุ่มสลิป"):
        allow = _slip_allow()
        if group_id not in allow:
            allow.append(group_id)
        _set_meta("slip_allow", ",".join(allow))
        _del_meta(f"slipoff:{group_id}")   # กลุ่มนี้ต้องเปิดสลิปแน่ๆ
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"✅ ตั้งกลุ่มนี้เป็น 'กลุ่มรับสลิป' แล้ว\n"
                 f"กลุ่มรับสลิปตอนนี้: {len(allow)} กลุ่ม\n"
                 "🔕 ทุกกลุ่มอื่นที่ไม่ได้ตั้ง = ไม่เช็ก/ไม่รายงานสลิปทั้งหมด (รวมกลุ่มใหม่ในอนาคต)\n"
                 "• ถ้าตั้งผิด พิมพ์ 'ล้างกลุ่มสลิป' เพื่อกลับค่าเริ่มต้น"))
        return
    if _cmd in ("ล้างกลุ่มสลิป", "รีเซ็ตกลุ่มสลิป", "ยกเลิกกลุ่มสลิป"):
        _del_meta("slip_allow")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text="↩️ ล้างรายการ 'กลุ่มรับสลิป' แล้ว — กลับไปใช้ค่าตั้งต้น (ตาม env SLIP_GROUPS)"))
        return
    # คำสั่งเกี่ยวกับสลิป (สรุป/ลบ/ล้าง) → เฉพาะกลุ่มที่เปิดเช็คสลิปเท่านั้น
    if _slip_enabled(group_id):
        # กระทบบิล-สลิป (เฉพาะ DINING_GROUPS): ยืนยันเก็บครบ=รีเซ็ตยอด / ดูยอดสะสม
        if _dining_enabled(group_id):
            if _cmd in ("เก็บครบแล้ว", "เก็บเงินครบ", "เก็บเงินครบแล้ว", "ปิดยอด", "เคลียร์ยอด", "เคลียยอด", "รีเซ็ตยอด"):
                _dining_reset(event, group_id)
                return
            if _cmd in ("ยอดสะสม", "ยอดทริป", "สรุปบิล", "ยอดบิล", "บิลสลิป", "กระทบยอด"):
                # สรุปยอด + การ์ดปุ่ม 'เก็บครบแล้ว' (พนักงานดูยอดแล้วกดปิดได้เลย)
                line_bot_api.reply_message(event.reply_token, [
                    TextSendMessage(text=build_dining_summary(group_id)),
                    _dining_confirm_card(),
                ])
                return
        if _cmd in ("สรุป", "รายงาน", "report", "summary"):
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_daily_report(group_id)))
            return

        # เปิด/ปิด 'รายงานสรุปประจำวัน' ของกลุ่มนี้ (ยังเช็คสลิป + ใช้คำสั่ง 'สรุป' ได้ปกติ)
        if _cmd in ("ปิดรายงาน", "ปิดรายงานสลิป", "งดรายงาน", "ไม่เอารายงาน", "ปิดสรุป"):
            _set_meta(f"noreport:{group_id}", "1")
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="🔕 ปิดรายงานสรุปประจำวัน (00:30) ของกลุ่มนี้แล้ว\n"
                     "• ยังเช็คสลิป/เตือนปกติ + พิมพ์ 'สรุป' ดูเองได้\n"
                     "• เปิดใหม่พิมพ์ 'เปิดรายงาน'"))
            return
        if _cmd in ("เปิดรายงาน", "เปิดรายงานสลิป", "เอารายงาน", "เปิดสรุป"):
            _del_meta(f"noreport:{group_id}")
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="🔔 เปิดรายงานสรุปประจำวัน (00:30) ของกลุ่มนี้แล้ว"))
            return

        # ดูใบที่ถูกข้าม 'ไม่ใช่รายรับ' (โชว์ยอด+ปลายทาง) — เช็กว่าโดนกรองทิ้งเป็นเงินร้านจริงไหม
        if _cmd in ("ดูที่ข้าม", "รายการข้าม", "ใบที่ข้าม", "สรุปข้าม", "ที่ข้าม"):
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_skipped_list(group_id)))
            return
        # กู้รูปที่อ่านไม่ออกของวันนั้น (ดีฟอลต์ = เมื่อวาน) แล้วบันทึกใบที่อ่านได้ให้เอง
        if text.startswith("กู้สลิป") or text.startswith("กูสลิป"):
            _arg = text.split(" ", 1)[1].strip() if " " in text else ""
            _d = None
            if _arg:
                try:
                    datetime.strptime(_arg, "%Y-%m-%d"); _d = _arg
                except ValueError:
                    _d = _parse_thai_date(_arg)
                    if _d is None:
                        line_bot_api.reply_message(event.reply_token, TextSendMessage(
                            text="❌ ใส่วันที่แบบนี้ครับ: กู้สลิป 2026-08-19 (หรือ กู้สลิป 19/8) · ไม่ใส่ = เมื่อวาน"))
                        return
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="🔎 กำลังย้อนอ่านรูปที่พลาด เดี๋ยวสรุปให้ครับ (อาจใช้เวลาสักครู่ถ้ามีหลายใบ)"))
            # ต้องแยกเธรด: การกู้ต้องโหลดรูป+อ่านทีละใบ ถ้าทำในสายนี้จะบล็อก worker
            # (เคสจริง 20/08/26: ค้าง 6 นาที เสี่ยงโดน timeout ตัดกลางคัน)
            def _run_recover(gid=group_id, dd=_d):
                try:
                    _push(gid, TextSendMessage(text=recover_missed_slips(gid, dd, limit=REPORT_RECOVER_MAX)))
                except Exception as e:      # พังในเธรดเบื้องหลัง = ผู้ใช้รอเก้อ ต้องบอกเสมอ
                    print(f"[recover] ล้มเหลว group={gid}: {e}", flush=True)
                    try:
                        _push(gid, TextSendMessage(text=f"❌ กู้สลิปไม่สำเร็จ: {str(e)[:150]}"))
                    except Exception:
                        pass
            threading.Thread(target=_run_recover, daemon=True).start()
            return

        if text.startswith("ดูที่ข้าม ") or text.startswith("รายการข้าม "):
            arg = text.split(" ", 1)[1].strip()
            try:
                datetime.strptime(arg, "%Y-%m-%d")
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_skipped_list(group_id, arg)))
                return
            except ValueError:
                pass

        # สรุปย้อนหลังรายวัน เช่น "สรุป 2026-06-03" (เอาไว้ตรวจเทียบยอด)
        if text.startswith("สรุป ") or text.startswith("รายงาน "):
            arg = text.split(" ", 1)[1].strip()
            try:
                datetime.strptime(arg, "%Y-%m-%d")
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=build_daily_report(group_id, arg)))
                return
            except ValueError:
                pass

        # push 'รายงานเมื่อวาน' เข้า 'กลุ่มนี้' เดี๋ยวนี้ (ต่างจาก 'ทดสอบรายงาน' ที่ยิงไปปลายทาง redirect)
        # ใช้เช็คว่า push เข้ากลุ่มนี้ได้ไหม + ดูรายงานเมื่อวานซ้ำ
        if _cmd in ("รายงานเมื่อวาน", "test report"):
            yesterday = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
            try:
                _push(group_id, TextSendMessage(text=build_daily_report(group_id, yesterday)))
                line_bot_api.reply_message(event.reply_token, TextSendMessage(
                    text="✅ push รายงานเมื่อวานสำเร็จ — ระบบ push ใช้งานได้ปกติ"))
            except Exception as e:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(
                    text=f"🚨 push ล้มเหลว: {e}\n(นี่คือสาเหตุที่รายงาน 00:30 ไม่เด้ง)"))
            return

        # กรอกสลิปด้วยมือ — ใช้เมื่อบอทอ่านรูปไม่ออก (ถ่ายจอเบลอ/มืด/มี noise) ให้ยอดตรง
        # รูปแบบ: "เพิ่มสลิป 114" (วันนี้) | "เพิ่มสลิปเมื่อวาน 114" | "เพิ่มสลิป 6/6 114" (ย้อนวัน) | +โน๊ตท้ายได้
        _help_add = ("✍️ พิมพ์: เพิ่มสลิป <ยอด> [โน๊ต]\n"
                     "เช่น  เพิ่มสลิป 114  |  เพิ่มสลิป 114 โต๊ะ5\n"
                     "ย้อนวัน:  เพิ่มสลิปเมื่อวาน 114  |  เพิ่มสลิป 6/6 114")
        if any(text.startswith(_kw) for _kw in _MANUAL_SLIP_KWS):
            _lines = [ln for ln in text.split("\n") if ln.strip()]
            _parsed, _bad = [], []
            for ln in _lines:
                r = _parse_manual_slip_line(ln)
                if r == "BADDATE":
                    line_bot_api.reply_message(event.reply_token, TextSendMessage(
                        text="❌ วันที่ไม่ถูก เช่น: เพิ่มสลิป 6/6 114 (วัน/เดือน ยอด)"))
                    return
                if r is None or r[1] <= 0:
                    _bad.append(ln.strip())
                else:
                    _parsed.append(r)
            if not _parsed:
                line_bot_api.reply_message(event.reply_token, TextSendMessage(text=_help_add))
                return
            # ใบเดียว = ตอบแบบเดิม (มีรายงานท้ายข้อความ)
            if len(_parsed) == 1 and not _bad:
                _d0, _amt0, _note0 = _parsed[0]
                add_manual_slip(event, group_id, _amt0, _note0, slip_date=_d0)
                return
            # วางทีเดียวหลายใบ — บันทึกให้ครบแล้วสรุปทีเดียว ไม่เด้งรายงานทุกบรรทัด
            for _d1, _amt1, _note1 in _parsed:
                _save_manual_slip(group_id, _amt1, _note1, slip_date=_d1)
            _tot = sum(p[1] for p in _parsed)
            _dates = {p[0] or _today_iso() for p in _parsed}
            _body = [f"✍️ เพิ่มสลิปด้วยมือ {len(_parsed)} ใบ · รวม {_tot:,.2f} บาท"]
            for _d2, _amt2, _note2 in _parsed:
                _body.append(f"   • {_amt2:,.2f} บาท [{_d2 or _today_iso()}]" + (f" ({_note2})" if _note2 else ""))
            if _bad:
                _body.append(f"⚠️ อ่านไม่ออก {len(_bad)} บรรทัด — ยังไม่บันทึก:")
                _body += [f"   ✗ {b[:60]}" for b in _bad]
            _rep = build_daily_report(group_id, sorted(_dates)[-1]) if len(_dates) == 1 else ""
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text="\n".join(_body) + (("\n─────────────────\n" + _rep) if _rep else "")))
            return

        # คำสั่งลบสลิป (กรณีส่งผิด/ซ้ำ)
        if _cmd in ("ล้างวันนี้", "รีเซ็ตวันนี้", "ล้างสลิปวันนี้", "รีเซ็ต"):
            send_reset_confirm(event, group_id)
            return
        if text.startswith("ลบ"):
            arg = text[2:].strip()
            if arg in ("ล่าสุด", "ใบล่าสุด"):
                delete_latest_slip(event, group_id)
                return
            # ลบย้อนวัน: "ลบ 29/6 26" (วัน/เดือน เลขรายการ) | "ลบเมื่อวาน 26"
            if arg.startswith("เมื่อวาน"):
                rest = arg[len("เมื่อวาน"):].strip()
                if rest.isdigit():
                    y = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
                    delete_slip_by_index(event, group_id, int(rest), slip_date=y)
                    return
            dm = re.match(r"^(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s+(\d+)$", arg)
            if dm:
                d = _parse_thai_date(dm.group(1))
                if d is None:
                    line_bot_api.reply_message(event.reply_token, TextSendMessage(
                        text="❌ วันที่ไม่ถูก เช่น: ลบ 29/6 26 (วัน/เดือน เลขรายการ)"))
                    return
                delete_slip_by_index(event, group_id, int(dm.group(2)), slip_date=d)
                return
            if arg.isdigit():
                delete_slip_by_index(event, group_id, int(arg))
                return

    # ตรวจจับการจองโต๊ะ → แจ้งเตือนไปกรุ๊ปบาร์น้ำ
    try:
        handle_reservation_text(event, text, group_id)
    except Exception as e:
        print(f"[resv] handle_text error group={group_id}: {e}", flush=True)


@handler.add(PostbackEvent)
def handle_postback(event):
    if _is_customer_dm(event):
        return
    data = event.postback.data or ""
    print(f"[POSTBACK] source_type={event.source.type} data={data}", flush=True)
    pb_group = getattr(event.source, "group_id", None)
    if pb_group and pb_group in IGNORE_GROUPS:
        return   # กลุ่มที่สั่งให้เมินทั้งหมด → ไม่ทำอะไรเลย
    parts = data.split(":")
    action = parts[0]

    def _already(msg="⚠️ ทำรายการนี้ไปแล้ว ไม่ต้องกดซ้ำครับ"):
        """กดปุ่มซ้ำ → ตอบเตือนสั้นๆ ไม่ทำงานซ้ำ"""
        print(f"[postback] กดซ้ำ data={data} — ข้าม", flush=True)
        try:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text=msg))
        except Exception:
            pass

    if action == "confirm_resv":
        try:
            resv_id = int(parts[1])
        except (IndexError, ValueError):
            return
        if not _postback_once(f"resv:{resv_id}"):
            print(f"[postback] จอง #{resv_id} กดซ้ำ — ข้ามเงียบๆ (ไม่ตอบเตือน)", flush=True)
            return
        try:
            handle_reservation_confirm(event, resv_id)
        except Exception as e:
            print(f"[resv] confirm error: {e}", flush=True)
    elif action == "bkst":            # การ์ดคำขอจองจากฟอร์มลูกค้า: ยืนยัน/ปฏิเสธ/มัดจำ/ลูกค้าขอยกเลิก
        try:
            act, resv_id = parts[1], int(parts[2])
        except (IndexError, ValueError):
            return
        try:
            if not _booking_staff.allowed(resv_id, pb_group):
                print(f"[book-staff] กดจากนอกกลุ่มที่แจ้ง จอง #{resv_id} — ข้าม", flush=True)
                return
            m = _booking_staff.press(act, resv_id, get_display_name(event.source))
            if m:
                line_bot_api.reply_message(event.reply_token, _book_staff_msgs(m))
        except Exception as e:
            print(f"[book-staff] postback error: {e}", flush=True)
        _book_wake.set()              # ส่งข้อความบอกลูกค้าเลย
    elif action == "reset_today":
        if not _postback_once(f"pb:{data}"):
            _already(); return
        try:
            do_reset_today(event, parts[1])
        except Exception as e:
            print(f"[reset] error: {e}", flush=True)
    elif action == "reset_all":
        if not _postback_once(f"pb:{data}"):
            _already(); return
        try:
            do_reset_all(event)
        except Exception as e:
            print(f"[reset] reset_all error: {e}", flush=True)
    elif action == "paydel":
        _tbl = parts[1] if len(parts) > 1 else ""
        if _tbl not in _PAYABLE_DEL_TABLES:
            return
        if not _postback_once(f"pb:{data}"):
            _already(); return
        try:
            _acct = _payable_account_key(getattr(event.source, "group_id", event.source.user_id))
            _delete_last_payable(event, _acct, _tbl, _PAYABLE_DEL_TABLES[_tbl], confirmed=True)
        except Exception as e:
            print(f"[payable] ยืนยันลบไม่สำเร็จ: {e}", flush=True)
    elif action == "reset_payable":
        if not _postback_once(f"pb:{data}"):
            _already(); return
        try:
            do_reset_payable(event)
        except Exception as e:
            print(f"[reset] reset_payable error: {e}", flush=True)
    elif action == "dining_clear":
        try:
            pair_id = int(parts[1])
        except (IndexError, ValueError):
            return
        if not _postback_once(f"pb:{data}"):
            _already("⚠️ โต๊ะนี้เคลียร์ไปแล้ว ไม่ต้องกดซ้ำครับ"); return
        try:
            g = getattr(event.source, "group_id", event.source.user_id)
            if _dining_enabled(g):
                _dining_clear_pair(event, g, pair_id)   # เก็บส่วนต่างครบ → เคลียร์เฉพาะโต๊ะนั้น
        except Exception as e:
            print(f"[dining] clear button error: {e}", flush=True)
    elif action in ("dining_over_keep", "dining_over_fix"):
        try:
            pair_id = int(parts[1])
        except (IndexError, ValueError):
            return
        if not _postback_once(f"pb:{data}"):
            _already("⚠️ รายการนี้ยืนยันไปแล้ว ไม่ต้องกดซ้ำครับ"); return
        try:
            g = getattr(event.source, "group_id", event.source.user_id)
            if _dining_enabled(g):
                if action == "dining_over_keep":
                    _dining_over_keep(event, g, pair_id)   # โอนเกินจริง → เก็บเข้าทริป
                else:
                    _dining_over_fix(event, g, pair_id)    # บอทอ่านผิด → ใช้ยอดบิล
        except Exception as e:
            print(f"[dining] over button error: {e}", flush=True)
    elif action == "dining_confirm":
        if not _postback_once(f"pb:{data}"):
            _already(); return
        try:
            g = getattr(event.source, "group_id", event.source.user_id)
            if _dining_enabled(g):
                _dining_reset(event, g)   # ยืนยันเก็บเงินครบทั้งทริป → รีเซ็ตยอด
        except Exception as e:
            print(f"[dining] confirm button error: {e}", flush=True)


@app.route("/health", methods=["GET"])
def health():
    # สัญญาณชีพขาเข้า — เช็ค *ก่อน* ด่านเงียบลึก เพราะถ้าเจ้าของเลื่อน QUIET_* มาคลุมชั่วโมง canary
    # มันจะหยุดยิงเงียบๆ แล้วปลายทางจะร้องว่า "ขาเข้าตาย" ทั้งที่บอทปกติดี (ด่านจำในหน่วยความจำ ไม่แตะ DB)
    try:
        maybe_send_inbound_canary()
    except Exception as e:
        print(f"[canary] health-trigger error: {e}", flush=True)
    # ช่วงเงียบลึก (ดึก–เช้า) → ตอบเบาๆ ไม่แตะ DB/รายงาน เพื่อปล่อยให้ Neon หลับ ประหยัด compute
    if _in_deep_quiet() and not _is_report_window():
        return {"status": "ok", "quiet": True}
    # ทุกครั้งที่ถูก ping (UptimeRobot ทุก 5 นาที) เช็คว่าถึงเวลาส่งรายงาน/สรุปจองไหม + เฝ้า memory
    try:
        _check_memory()
        maybe_send_resv_summary()
        maybe_send_slip_check()
        maybe_send_daily_report()
        maybe_send_payable_summary()
        _payable_flush_all_pending()
    except Exception as e:
        print(f"[report] health-trigger error: {e}", flush=True)
    try:
        with _db() as conn:
            today_count = conn.execute(
                "SELECT COUNT(*) c FROM slips WHERE slip_date=?", (datetime.now(TZ).date().isoformat(),)
            ).fetchone()["c"]
            group_count = conn.execute("SELECT COUNT(*) c FROM groups").fetchone()["c"]
        _mb = _mem_rss_mb()
        return {"status": "ok", "slips_today": today_count, "active_groups": group_count,
                "storage": STORAGE_DESC, "memory_mb": round(_mb, 1) if _mb else None}
    except Exception as e:
        # DB ล่ม/เชื่อมไม่ได้ชั่วคราว — ตอบ 200 อยู่ (กัน UptimeRobot รีสตาร์ท) แต่บอกสถานะ
        return {"status": "db_error", "storage": f"{STORAGE_DESC} — {e}"}


@app.route("/api/slip_daily", methods=["GET"])
def api_slip_daily():
    """อ่านอย่างเดียว: คืนยอดสลิปรวมรายวัน (ไว้ให้ dashboard เทียบกับเงินโอนจาก POS)
    ความปลอดภัย (fail-closed): ต้องตั้ง env รหัส (SLIP_API_TOKEN หรือ DASHBOARD_PASSWORD) และส่ง ?token=... ให้ตรง
      — ไม่ตั้งรหัสเลย = ล็อก (403) กันยอดขายหลุดสาธารณะ (repo เป็น public)
    ขอบเขต: นับเฉพาะกลุ่มที่บอทเปิดรับสลิปจริง (allowlist ผ่านแชท หรือ SLIP_GROUPS) — ไม่ปนกลุ่มทดสอบ
    นับ verdict != 'FAIL' (PASS ผ่าน + WARN ผ่านแต่เตือน) ตัด FAIL (ปลอม/ซ้ำ) ออก
    คืน: {"ok":true,"daily":{"2026-07-01":{"amount":109000.0,"count":42}, ...}}
    """
    need = os.environ.get("SLIP_API_TOKEN") or os.environ.get("DASHBOARD_PASSWORD") or ""
    if not need:
        return {"ok": False, "error": "locked: ตั้ง env SLIP_API_TOKEN หรือ DASHBOARD_PASSWORD ก่อน"}, 403
    if request.args.get("token", "") != need:
        return {"ok": False, "error": "unauthorized"}, 401
    try:
        allowed = _slip_allow() or SLIP_GROUPS   # กลุ่มที่บอทเช็คสลิปจริง (เว้นว่าง = ทุกกลุ่ม)
        where, params = "slip_date IS NOT NULL", []
        if allowed:
            where += " AND group_id IN (%s)" % ",".join("?" * len(allowed))
            params = list(allowed)
        with _db() as conn:
            rows = conn.execute(
                "SELECT slip_date, "
                "SUM(CASE WHEN verdict!='FAIL' THEN amount ELSE 0 END) amt, "
                "COUNT(CASE WHEN verdict!='FAIL' THEN 1 END) cnt "
                f"FROM slips WHERE {where} "
                "GROUP BY slip_date ORDER BY slip_date DESC LIMIT 120", params
            ).fetchall()
        daily = {r["slip_date"]: {"amount": round(float(r["amt"] or 0), 2), "count": int(r["cnt"] or 0)}
                 for r in rows}
        return {"ok": True, "daily": daily}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


# ── /api/db_export: dump ทุกตารางเป็น JSON (อ่านอย่างเดียว, token-guarded) ไว้ backup ──
# (เคยมี db_import/db_migrate ไว้ย้าย Neon→Supabase — ลบทิ้งแล้วหลังย้ายเสร็จ 2026-07-25 กันเขียน/ลบข้อมูลหลุด)
_MIGRATE_TABLES = ["meta", "groups", "slips", "reservations",
                   "payable_bills", "payable_payments",
                   "dining_bills", "dining_pairs", "image_misses",
                   "recon_pending", "mcp_oauth_client", "mcp_oauth_grant", "mcp_change", "booking_links"]


def _db_all_tables() -> list:
    """ชื่อตารางจริงที่มีใน DB (รองรับทั้ง Postgres/SQLite)
    มีไว้ยันว่า _MIGRATE_TABLES ไม่ตกตารางไหน — เพิ่มตารางใหม่แล้วลืมใส่ในลิสต์
    = backup ขาดไปเงียบๆ ไม่มีใครรู้ (เคสจริง 18/08/26: recon_pending ตกไป 1 ตาราง
    เพิ่งมาเจอตอนไล่นับตารางในมือก่อนปิด Supabase เก่า)"""
    with _db() as conn:
        if USE_PG:
            rows = conn.execute("SELECT table_name AS n FROM information_schema.tables "
                                "WHERE table_schema='public' AND table_type='BASE TABLE'").fetchall()
        else:
            rows = conn.execute("SELECT name AS n FROM sqlite_master "
                                "WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    return sorted(r["n"] for r in rows)

def _migrate_auth() -> bool:
    need = os.environ.get("SLIP_API_TOKEN") or os.environ.get("DASHBOARD_PASSWORD") or ""
    return bool(need) and request.args.get("token", "") == need


@app.route("/api/db_export", methods=["GET"])
def api_db_export():
    """ดัมพ์ข้อมูลทุกตารางเป็น JSON (อ่านอย่างเดียว, ต้องมี ?token=) — ใช้ตอนยังชี้ DB เดิมเพื่อเซฟไว้ย้าย"""
    if not _migrate_auth():
        return {"ok": False, "error": "unauthorized"}, 401
    try:
        dump, counts = {}, {}
        with _db() as conn:
            for t in _MIGRATE_TABLES:
                rows = conn.execute(f"SELECT * FROM {t}").fetchall()
                dump[t] = [dict(r) for r in rows]
                counts[t] = len(rows)
        # ตารางที่มีใน DB จริงแต่ไม่อยู่ใน _MIGRATE_TABLES = backup ขาด — ต้องโผล่ในผลลัพธ์ ห้ามเงียบ
        missing = [t for t in _db_all_tables() if t not in _MIGRATE_TABLES]
        if missing:
            print(f"[db_export] ⚠️ ตารางที่ไม่ได้ backup: {', '.join(missing)} "
                  f"— เพิ่มใน _MIGRATE_TABLES ด่วน", flush=True)
        body = json.dumps({"ok": True, "ts": datetime.now(TZ).isoformat(),
                           "counts": counts, "missing_tables": missing,
                           "tables": dump}, ensure_ascii=False, default=str)
        return app.response_class(body, mimetype="application/json")
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}, 500


@app.route("/api/push_owner", methods=["POST"])
def api_push_owner():
    """ให้ Apps Script (dashboard การเงิน) ส่งข้อความแจ้งเตือนเข้า LINE เจ้าของ (ADMIN_USER_ID)
    ความปลอดภัย: ต้องมี token ตรง (SLIP_API_TOKEN หรือ DASHBOARD_PASSWORD)
    body: {"message":"..."} — ใช้ LINE token เดิมของบอท (ไม่ต้องส่ง token LINE ออกไป)"""
    need = os.environ.get("SLIP_API_TOKEN") or os.environ.get("DASHBOARD_PASSWORD") or ""
    if not need or request.args.get("token", "") != need:
        return {"ok": False, "error": "unauthorized"}, 401
    if not ADMIN_USER_IDS:
        return {"ok": False, "error": "ยังไม่ตั้ง env LINE_ADMIN_USER_ID"}, 400
    try:
        body = json.loads(request.get_data(as_text=True) or "{}")
        msg = (body.get("message") or "").strip()
        if not msg:
            return {"ok": False, "error": "empty message"}, 400
        # ส่งให้เจ้าของทุกคน ผ่าน _push() → เลือก OA ตาม OA_ROUTE อัตโนมัติ (กลุ่ม management → OA2)
        # + นับโควตา/สลับ OA ตามระบบบอท · ไม่ต้องพึ่ง LINE_ADMIN_PUSH_TOKEN แล้ว
        sent, errors = 0, []
        for uid in ADMIN_USER_IDS:
            try:
                _push(uid, TextSendMessage(text=msg[:4900]))
                sent += 1
            except Exception as e:
                errors.append(f"{uid[:8]}…: {str(e)[:80]}")
        if sent == 0:
            return {"ok": False, "error": "; ".join(errors)[:180]}
        return {"ok": True, "sent": sent, "total": len(ADMIN_USER_IDS), "errors": errors}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


# ── ตัวเชื่อม MCP ให้ Claude อ่านข้อมูลร้าน (อ่านอย่างเดียว · ปิดอยู่จนกว่าจะตั้ง MCP_ENABLED + MCP_OWNER_PASSWORD) ──
# ══ ตัวเชื่อม MCP: ตัวทำจริงของใบเสนอที่เจ้าของกดยืนยันแล้ว (mcp_write.py) ══
# ใช้ฟังก์ชันเดิมของบอททั้งหมด — กติกาเดียวกับที่พนักงานพิมพ์ใน LINE (กันจองซ้ำ · ตัดบิลเจ้าหนี้ · การ์ดคอนเฟิร์ม)
_MCP_BY = "Claude (เจ้าของยืนยัน)"


def _mcp_payable_groups():
    return [g for g in PAYABLE_GROUPS if _payable_account_key(g) == g]


def _mcp_payable_group(n):
    groups = _mcp_payable_groups()
    if not 1 <= int(n) <= len(groups):
        raise ValueError(f"ไม่พบเจ้าหนี้บัญชี {n}")
    return groups[int(n) - 1]


def _mcp_resv_dt(resv_date: str, hhmm: str) -> str:
    d = date.fromisoformat(resv_date)
    return f"{d.day}/{d.month} {hhmm}".strip()


def _mcp_tell(group_id, text):
    """แจ้งกลุ่มที่คอนเฟิร์มจองว่ามีการแก้จาก Claude — ส่งไม่ได้ไม่ทำให้การแก้ล้ม (บันทึกแล้ว)"""
    if not group_id:
        return False
    try:
        _push(group_id, TextSendMessage(text=text))
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[mcp] แจ้งกลุ่ม {group_id} ไม่ได้: {e}", flush=True)
        return False


def _mcp_resv_add(p):
    info = {"customer": p["customer"], "people": p["people"], "resv_date": p["resv_date"],
            "time_hhmm": p["time_hhmm"], "table": p.get("table") or None, "note": p.get("note") or None,
            "datetime": _mcp_resv_dt(p["resv_date"], p["time_hhmm"])}
    dup = _find_dup_reservation(info)
    if dup:
        raise ValueError(f"ซ้ำกับการจอง #{dup['id']} ที่มีอยู่แล้ว — ไม่บันทึกซ้ำ")
    is_adv = info["resv_date"] > datetime.now(TZ).date().isoformat()
    dest = BAR_GROUP_ID if is_adv else STAFF_GROUP_ID
    if not dest:
        raise ValueError("ยังไม่ได้ตั้งกลุ่มคอนเฟิร์มจอง (BAR_GROUP_ID/STAFF_GROUP_ID)")
    rid = save_reservation("mcp", _MCP_BY, info, "(จอง ผ่าน Claude)", dest)
    head = "📅 จองล่วงหน้า" if is_adv else "🔔 จองโต๊ะ"
    detail = _resv_detail_lines(info) + _resv_clash_warn(rid)
    try:
        _push(dest, [TextSendMessage(text=f"{head}ใหม่ #{rid}\nจาก {_MCP_BY}\n─────────────────\n{detail}"),
                     _resv_confirm_card(rid, head)])
        sent = "ส่งการ์ดให้" + ("กลุ่มบาร์น้ำ" if is_adv else "กลุ่ม staff") + "คอนเฟิร์มแล้ว"
    except Exception as e:  # noqa: BLE001
        print(f"[mcp] ส่งการ์ดจอง #{rid} ไม่ได้: {e}", flush=True)
        sent = "⚠️ ส่งการ์ดเข้ากลุ่มไม่ได้ — ให้พนักงานคอนเฟิร์มเอง"
    return f"บันทึกจอง #{rid} แล้ว · {sent}"


def _mcp_resv_update(p):
    rid, f = int(p["id"]), p["fields"]
    r = get_reservation(rid)
    if not r:
        raise ValueError(f"ไม่พบการจอง #{rid}")
    if (r.get("status") or "") == "CANCELLED":
        raise ValueError(f"การจอง #{rid} ถูกยกเลิกไปแล้ว")
    sets, vals = [], []
    for k, col in (("customer", "customer"), ("people", "people"), ("table", "table_no"), ("note", "note")):
        if k in f:
            sets.append(f"{col}=?")
            vals.append(f[k] or None)
    if "resv_date" in f or "time_hhmm" in f:
        old_t = re.search(r"\d{1,2}[:.]\d{2}", r.get("resv_datetime") or "")
        rd = f.get("resv_date") or r.get("resv_date")
        tm = f.get("time_hhmm") or (old_t.group(0).replace(".", ":") if old_t else "")
        if not rd:
            raise ValueError("การจองเดิมไม่มีวันที่ — ต้องใส่ date ด้วย")
        sets += ["resv_date=?", "resv_datetime=?"]
        vals += [rd, _mcp_resv_dt(rd, tm)]
    with _db() as conn:
        conn.execute(f"UPDATE reservations SET {', '.join(sets)} WHERE id=?", tuple(vals + [rid]))
        conn.commit()
    new = get_reservation(rid)
    told = _mcp_tell(new.get("notify_group_id"),
                     f"✏️ แก้จอง #{rid} ({_MCP_BY})\n─────────────────\n{_resv_detail_lines(new)}{_resv_clash_warn(rid)}")
    return f"แก้จอง #{rid} แล้ว" + (" · แจ้งกลุ่มแล้ว" if told else "")


def _mcp_resv_cancel(p):
    rid = int(p["id"])
    r = get_reservation(rid)
    if not r:
        raise ValueError(f"ไม่พบการจอง #{rid}")
    if not cancel_reservation(rid, by=_MCP_BY):
        raise ValueError(f"การจอง #{rid} ถูกยกเลิกไปแล้ว")
    why = f"\nเหตุผล: {p['reason']}" if p.get("reason") else ""
    told = _mcp_tell(r.get("notify_group_id"),
                     f"❌ ยกเลิกจอง #{rid} ({_MCP_BY}){why}\n─────────────────\n{_resv_detail_lines(r)}")
    return f"ยกเลิกจอง #{rid} แล้ว" + (" · แจ้งกลุ่มแล้ว" if told else "")


def _mcp_qa_resv_add(f):
    """ชุดทดสอบของห้อง QA (เจ้าของ 14/12/2026 ข้อ 1) — บันทึกด้วย save_reservation เดิม แต่ **ไม่ส่งอะไรเข้ากลุ่ม**
    notify_group_id ว่าง + สถานะ CONFIRMED ⇒ ตัวย้ำเตือน (เลือกแค่ PENDING) ไม่หยิบไปส่ง"""
    info = {"customer": f["customer"], "people": f["people"], "resv_date": f["resv_date"],
            "time_hhmm": f["time_hhmm"], "table": f.get("table") or None, "note": f.get("note") or None,
            "datetime": _mcp_resv_dt(f["resv_date"], f["time_hhmm"])}
    rid = save_reservation("mcp-qa", _MCP_BY, info, "(ชุดทดสอบ QA ผ่าน Claude)", None)
    with _db() as conn:
        conn.execute("UPDATE reservations SET status='CONFIRMED', confirmed_by=? WHERE id=?", ("ชุดทดสอบ QA", rid))
        conn.commit()
    return rid


def _mcp_payable_bill(p):
    g = _mcp_payable_group(p["account"])
    if _payable_bill_exists(g, p["date"], p["amount"]):
        raise ValueError(f"มีบิลวันที่ {p['date']} ยอด {p['amount']:,.2f} อยู่แล้ว — ไม่บันทึกซ้ำ")
    save_payable_bill(g, p["amount"], note=(p.get("note") or None), doc_date=p["date"])
    return (f"บันทึกบิล {p['amount']:,.2f} วันที่ {p['date']} แล้ว · ค้างจ่ายรวม "
            f"{_payable_outstanding(g):,.2f}")


def _mcp_payable_payment(p):
    g = _mcp_payable_group(p["account"])
    fors = p.get("for") or None
    allocated, _settled, note = _payable_settle(g, fors, p["amount"], from_memo=bool(fors), pay_date=p["date"])
    save_payable_payment(g, p["amount"], sender=_MCP_BY, doc_date=p["date"],
                         allocated=allocated, settle_note=note)
    tie = (f"ตัดบิล {note} ({allocated:,.2f})" if allocated > 0.01
           else "ยังไม่ได้ผูกกับบิลใบไหน (เลือกไม่ได้/ไม่พบบิลที่ระบุ) — ยอดค้างรวมถูกต้องแล้ว")
    return f"บันทึกจ่าย {p['amount']:,.2f} แล้ว · {tie} · ค้างจ่ายรวม {_payable_outstanding(g):,.2f}"


import mcp_server  # noqa: E402
MCP = mcp_server.register(
    app, db=_db, tz=TZ, use_pg=USE_PG, storage_desc=STORAGE_DESC, sync_url=SYNC_URL,
    slip_groups=lambda: _slip_allow() or SLIP_GROUPS,
    payable_groups=_mcp_payable_groups,
    payable_outstanding=_payable_outstanding,
    appliers={"resv_add": _mcp_resv_add, "resv_update": _mcp_resv_update, "resv_cancel": _mcp_resv_cancel,
              "payable_bill": _mcp_payable_bill, "payable_payment": _mcp_payable_payment,
              "qa_resv_add": _mcp_qa_resv_add})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
