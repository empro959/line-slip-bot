// ==========================================================================
//  ไส้ย่างซอย๔ — Apps Script (ตัวเต็ม)
//  รวม: (1) Drive sync ให้ dashboard  +  (2) ดึงข้อมูล Easy POS อัตโนมัติ
//  วิธีใช้: เลือกโค้ดทั้งหมดในไฟล์นี้ -> ลบ -> วางทับ -> Save
//  ต้องเปิด Advanced Drive Service (Drive API v2) ที่ "บริการ" ด้วย
//
//  ── แก้ไข 2026-08-17 (หลังย้ายเซิร์ฟเวอร์บอทจาก E&M มาเป็นของร้าน) ──
//  ปัญหา: สรุปยอดไม่เข้า LINE หลายวัน แต่อีเมลเข้าปกติ
//  เหตุ:  pushOwner_ ใช้ host จาก SLIP_API_URL ซึ่งยังชี้บอทตัวเก่า (65gt)
//         และ error ถูกกลืน 2 ชั้น (catch ในตัวเอง + catch(e){} ตอนเรียก)
//         → LINE พังเงียบ ไม่ขึ้นเป็น failed execution ให้เห็นเลย
//  แก้:   1) เพิ่ม showSlipUrl() / fixSlipUrl() — ดู/เปลี่ยน host โดยคง token เดิม
//         2) pushOwner_ คืนข้อความ error ('' = สำเร็จ) + บอก HTTP code
//         3) sendDailyAlert/sendWeeklyAlert ฟ้องใน "หัวเรื่องอีเมล" ถ้า LINE ส่งไม่ออก
//         4) testPushOwner ทดสอบเฉพาะ LINE (ไม่ยิงอีเมลซ้ำ) + โชว์ผลชัดเจน
// ==========================================================================

const FOLDER_NAME = 'สรุปรายรับรายจ่าย';
const FILE_NAME   = 'saisang_data.json';

// host ของบอทตัวใหม่ (ร้าน) — ใช้โดย fixSlipUrl()/setSlipUrl()
const BOT_HOST = 'https://line-slip-bot-1-iq8e.onrender.com';

function getFolder_() {
  const it = DriveApp.getFoldersByName(FOLDER_NAME);
  return it.hasNext() ? it.next() : DriveApp.createFolder(FOLDER_NAME);
}
function getFile_() {
  const it = getFolder_().getFilesByName(FILE_NAME);
  return it.hasNext() ? it.next() : null;
}
function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

// ---- Web App: ให้ dashboard อ่าน/เขียนข้อมูล ----
function doGet(e) {
  const action = (e && e.parameter && e.parameter.action) || 'load';
  const file = getFile_();
  if (action === 'meta') {
    return json_({ ok: true, exists: !!file, updatedAt: file ? file.getLastUpdated().getTime() : 0 });
  }
  if (!file) return json_({ ok: true, exists: false, data: null, updatedAt: 0 });
  // ดึงยอด 'เฉพาะวันเดียว' (สด/โอน/บัตร/ยอดขาย) — payload เล็กมาก ไว้ให้บอทเทียบยอด (ไม่ต้องโหลดทั้งปีที่ใหญ่/ช้า/พัง)
  if (action === 'posday') {
    var qd = (e && e.parameter && e.parameter.date) || '';
    var data = JSON.parse(file.getBlob().getDataAsString('UTF-8') || 'null');
    var months = Array.isArray(data) ? data : [];
    for (var mi = 0; mi < months.length; mi++) {
      var pds = months[mi].payment_days || [];
      for (var di = 0; di < pds.length; di++) {
        if (pds[di].date === qd) {
          var p = pds[di].payments || {};
          var sales = 0, dts = months[mi].daily_totals || [];
          for (var si = 0; si < dts.length; si++) { if (dts[si].date === qd) { sales = dts[si].sales || 0; break; } }
          return json_({ ok: true, exists: true, day: { date: qd, cash: p['เงินสด'] || 0, transfer: p['เงินโอน'] || 0, card: p['บัตรเครดิต'] || 0, sales: sales } });
        }
      }
    }
    return json_({ ok: true, exists: true, day: null });
  }
  const content = file.getBlob().getDataAsString('UTF-8');
  return json_({ ok: true, exists: true, data: JSON.parse(content || 'null'), updatedAt: file.getLastUpdated().getTime() });
}

// ── ด่านคีย์ขาเขียนของแดชบอร์ด (§3.47) ────────────────────────────────────
// 🔴 ก่อนมีด่านนี้: ใครรู้ URL /exec ก็ POST เขียนทับ saisang_data.json ทั้งปีได้
//    ไม่มีคีย์ ไม่เช็คต้นทาง ไม่มี log ว่าใครเขียน — คลาสเดียวกับที่ห้องคอนเทนต์
//    เจอใน bridge แต่หนักกว่าเพราะนี่คือตัวเลขเงิน
// ⚠️ ด่านนี้ไม่กระทบการนำเข้าอัตโนมัติเลยสักนิด — writeMonths_/writeMonth_
//    เขียนไฟล์ Drive ตรงๆ ไม่ผ่าน HTTP · ด่านคุมแค่ "บันทึกด้วยมือจากหน้า dashboard"
// 📌 คีย์อยู่ใน body ไม่ใช่ query string → GET ไม่ต้องแก้ และไม่ชนกับการต่อ '?action='
//    ของหน้าเว็บ (SYNC_URL+'?action=load') ซึ่งถ้าใส่คีย์ใน URL จะได้ '?k=..?action=..' พัง
var DASH_KEY_PROP = 'DASH_KEY';

/** สร้างคีย์ขาเขียน — รันครั้งเดียว */
function makeDashKey() {
  var key = Utilities.getUuid().replace(/-/g, '');
  PropertiesService.getScriptProperties().setProperty(DASH_KEY_PROP, key);
  Logger.log('✅ DASH_KEY = ' + key);
  Logger.log('→ เปิดหน้า dashboard กดปุ่ม ☁️ : ช่องแรก = URL เดิม (กด OK ผ่านไป) · ช่องที่สอง = วางคีย์นี้');
  Logger.log('⚠️ ห้ามวางคีย์นี้ลงไฟล์ในกล่องกลาง/รีโป/แชท — ก๊อปใส่หน้า dashboard เท่านั้น');
}

/** ดูว่าตั้งคีย์แล้วหรือยัง โดยไม่โชว์ค่าเต็ม */
function showDashKeyStatus() {
  var k = PropertiesService.getScriptProperties().getProperty(DASH_KEY_PROP) || '';
  Logger.log(k ? ('✅ ตั้งแล้ว · ยาว ' + k.length + ' ตัว · ขึ้นต้น ' + k.substring(0, 4) + '…')
               : '🔴 ยังไม่ได้ตั้ง — การบันทึกด้วยมือจากหน้า dashboard จะถูกปฏิเสธทั้งหมด '
                 + '(การนำเข้าอัตโนมัติไม่กระทบ) · รัน makeDashKey() หนึ่งครั้ง');
}

function doPost(e) {
  try {
    const body = JSON.parse((e && e.postData && e.postData.contents) || '{}');

    // 🔴 ตั้งใจให้ "ไม่มีคีย์ = ปฏิเสธ" ไม่ใช่ "ผ่านหมด" — fail-safe ด้านที่ถูกเมื่อมีคนลืมตั้งค่า
    const KEY = PropertiesService.getScriptProperties().getProperty(DASH_KEY_PROP) || '';
    if (!KEY || !body || body.k !== KEY) {
      console.warn('ปฏิเสธคำขอเขียน saisang_data.json: ' + (KEY ? 'คีย์ไม่ถูกต้อง' : 'ยังไม่ได้ตั้ง DASH_KEY'));
      return json_({ ok: false, status: 'denied',
        error: KEY ? 'คีย์ไม่ถูกต้อง — กดปุ่ม ☁️ ในหน้า dashboard แล้ววางคีย์ใหม่'
                   : 'ยังไม่ได้ตั้ง DASH_KEY ที่ Apps Script — รัน makeDashKey() หนึ่งครั้ง' });
    }

    // 🪤 บั๊กแฝงที่เจอตอนทำด่านนี้: เดิมเขียน JSON.stringify(body.data) ตรงๆ
    //    body ที่ไม่มี data → JSON.stringify(undefined) = undefined
    //    → setContent(undefined) เขียนคำว่า "undefined" ทับข้อมูลการเงินทั้งปี
    //    ไฟล์นี้เป็น array ของเดือนเสมอ (ดู writeMonth_/doGet) → ไม่ใช่ array = ไม่รับ
    if (!Array.isArray(body.data)) {
      console.warn('ปฏิเสธคำขอเขียน: data ไม่ใช่ array (ได้ ' + (typeof body.data) + ')');
      return json_({ ok: false, status: 'bad_payload',
        error: 'รูปแบบข้อมูลไม่ถูกต้อง (ต้องเป็น array ของเดือน) — ไม่ได้เขียนอะไรลงไฟล์' });
    }
    if (!body.data.length) {
      // ลบทุกเดือน = การเขียนแบบทำลายล้าง · ผ่านด่านคีย์แล้วถือว่าเจ้าของสั่งเอง แต่ต้องมีร่องรอย
      console.warn('⚠️ เขียนทับด้วย array ว่าง = ลบทุกเดือนออกจาก ' + FILE_NAME);
    }
    const payload = JSON.stringify(body.data);   // เก็บแค่ data — คีย์ไม่ถูกเขียนลงไฟล์
    let file = getFile_();
    if (file) file.setContent(payload);
    else file = getFolder_().createFile(FILE_NAME, payload, 'application/json');
    return json_({ ok: true, updatedAt: file.getLastUpdated().getTime() });
  } catch (err) {
    return json_({ ok: false, error: String(err) });
  }
}

// ==========================================================================
//  POS AUTO-IMPORT : Easy POS PDF (เมล) -> Drive
// ==========================================================================
var THAI_MONTHS = ['มกราคม','กุมภาพันธ์','มีนาคม','เมษายน','พฤษภาคม','มิถุนายน',
                   'กรกฎาคม','สิงหาคม','กันยายน','ตุลาคม','พฤศจิกายน','ธันวาคม'];

function num_(s){ s=String(s).replace(/,/g,'').trim(); if(s==='.00'||s==='.'||s==='')return 0; var v=parseFloat(s); return isNaN(v)?null:v; }

// แปลง PDF -> ข้อความ ผ่าน OCR ของ Google
// Apps Script ตัดจบที่ 6 นาที — การ 'พักรอ rate limit' จึงมีงบจำกัด
// เคสจริง 20/08/26: พัก 60+120+240 = 420 วิ เกินเพดาน สคริปต์ตายกลางทาง
// แล้ว log สรุป 'เหลือวันไหนบ้าง' ไม่ได้พิมพ์ = เสียรอบฟรีๆ
var OCR_WAIT_BUDGET_SEC = 200;      // รวมเวลาพักทั้งรอบ ห้ามเกินนี้
var _RUN_START_MS = null;           // ตั้งตอนเริ่ม importPosByDate

function _waitBudgetLeft_(){
  if (!_RUN_START_MS) return OCR_WAIT_BUDGET_SEC;
  return OCR_WAIT_BUDGET_SEC - (Date.now() - _RUN_START_MS) / 1000;
}

var _OCR_QUOTA_HIT_ = false;        // true = ยอมแพ้เพราะโควตา OCR (ไม่ใช่ใบเสีย)
function pdfToText_(blob){          // ลองใหม่ได้ถึง 3 ครั้งถ้าชน rate limit
  try { return _ocrTry_(blob, 3); }
  catch(e){ if(/rate limit|quota/i.test(String(e))) _OCR_QUOTA_HIT_=true; throw e; }
}
function _ocrTry_(blob, retriesLeft){
  try{
    var tmp=Drive.Files.insert({title:'TMP_'+Utilities.getUuid(),mimeType:'application/pdf'},blob,{ocr:true,ocrLanguage:'th'});
    var txt=DocumentApp.openById(tmp.id).getBody().getText();
    Drive.Files.remove(tmp.id);
    return txt;
  }catch(e){
    if(retriesLeft>0 && /rate limit/i.test(String(e))){
      // พัก 60 วิเท่ากันทุกรอบไม่พอ — เคสจริง 19/08/26 พัก 60 วิ 3 รอบติดก็ยังโดน
      // ถอยเป็นเท่าตัว (60 → 120 → 240) ให้โควตาคลายจริง ก่อนยอมแพ้
      var wait=60000*Math.pow(2, 3-retriesLeft);
      // ถ้าพักแล้วจะเกินงบเวลาของรอบนี้ → เลิกทันที ให้ตัวเรียกสรุปว่าเหลือวันไหน
      // (ดีกว่าปล่อยให้สคริปต์ถูกตัดจบ แล้วไม่รู้ว่าทำถึงไหน)
      if (wait/1000 > _waitBudgetLeft_()){
        Logger.log('   ⏳ โควตา OCR ยังไม่คลาย และเวลาในรอบนี้จะหมดก่อน — หยุดรอ');
        throw e;
      }
      Logger.log('   …ชน rate limit พัก '+(wait/1000)+' วิ แล้วลองใหม่ (เหลืออีก '+retriesLeft+' ครั้ง)');
      Utilities.sleep(wait);
      return _ocrTry_(blob, retriesLeft-1);
    }
    throw e;
  }
}

// หา PDF ล่าสุดจากเมล ตามคำในชื่อไฟล์
function findLatestPdf_(keyword){
  var threads=GmailApp.search('has:attachment filename:pdf newer_than:35d',0,40);
  var best=null,bestT=0,bestName='';
  for(var t=0;t<threads.length;t++){var msgs=threads[t].getMessages();
    for(var m=0;m<msgs.length;m++){var dt=msgs[m].getDate().getTime(),atts=msgs[m].getAttachments();
      for(var a=0;a<atts.length;a++){var n=atts[a].getName();
        if(new RegExp(keyword,'i').test(n)&&/\.pdf$/i.test(n)&&dt>bestT){best=atts[a];bestT=dt;bestName=n;}}}}
  return best?{blob:best.copyBlob(),name:bestName,time:bestT}:null;
}

// งวด เช่น "กรกฎาคม 2569" (แปลงปี ค.ศ.->พ.ศ.)
function periodFrom_(text){
  var m=text.match(new RegExp('('+THAI_MONTHS.join('|')+')\\s+(\\d{4})'));
  return m?(m[1]+' '+(parseInt(m[2],10)+543)):null;
}

// ---- แกะ SaleReport -> {period, cats:[{category,amount,exc,vat}]} ----
function parseSale_(text){
  var period=periodFrom_(text);
  // ตัดบรรทัดหัว/ท้ายกระดาษทิ้ง (กันเลขปลอม เช่น 50000, ปี ค.ศ. มาขวาง)
  var raw=text.split(/[\n\r]+/), lines=[];
  // ⚠️ ต้องกรอง 'หัว/ท้ายกระดาษ' ให้หมด เพราะมันแทรกอยู่ระหว่าง 'ยอดรวมหมวด' กับ 'ชื่อหมวดถัดไป'
  // ถ้าไม่กรอง ตัวไล่เลขย้อนหลังจะไปเจอปี '2569' จากบรรทัด From/To ก่อนถึงแถวยอดรวม
  // → หมวดนั้นถูกข้ามทั้งหมวด (เคสจริง 11/08/26: เครื่องดื่ม+เมนูต้ม+อาหารญี่ปุ่นหายไป 70,266.30
  //   ยอดขายเลยเหลือ 33,370.20 แทนที่จะเป็น 103,636.50)
  var junk=/บริษัท|^เลขที่|รายงานสรุป|^ตั้งแต่|^หมวดสินค้า|\d{4}\/\d{2}\/\d{2}|^Sales Report|^From \d|^Category$|^PrintDate/;
  for(var i=0;i<raw.length;i++){
    var ln=raw[i].trim();
    // ตัดหัวตารางทิ้ง เหลือเฉพาะส่วนที่เกาะท้ายบรรทัดเดียวกัน (ชื่อหมวด หรือ แถวยอดรวมของหน้าถัดไป)
    if(ln.indexOf('ยอดรวม(รวมภาษี)')>=0) ln=ln.replace(/^.*ยอดรวม\(รวมภาษี\)\s*/,'').trim();
    if(ln.indexOf('Total(Inc. tax)')>=0)  ln=ln.replace(/^.*Total\(Inc\. tax\)\s*/,'').trim();
    if(!ln||junk.test(ln)) continue;
    lines.push(ln);
  }
  var toks=lines.join(' ').split(/\s+/).filter(function(x){return x!=='';});
  var isNum=function(s){return /^-?[\d,]+(\.\d+)?$/.test(s)||s==='.00';};
  var catHdr=/^\d{1,2}\.[^\d]/;
  var KNOWN=['อาหารญี่ปุ่น','ร้านขนมเส้น','ร้านก๋วยเตี๋ยว']; // หมวดที่ไม่มีเลขนำหน้า
  var headers=[]; for(var j=0;j<toks.length;j++) if(catHdr.test(toks[j])||KNOWN.indexOf(toks[j])>=0) headers.push(j);
  var sumIdx=-1, grandIdx=-1;
  for(var q=0;q<toks.length;q++){
    if(sumIdx<0 && toks[q].indexOf('สรุปยอดขาย')>=0) sumIdx=q;
    if(grandIdx<0 && toks[q]==='Grand' && toks[q+1]==='Total') grandIdx=q;   // ขอบเขตท้ายของหมวดสุดท้าย (ใบอังกฤษ)
  }
  var bset=headers.slice(); if(sumIdx>=0) bset.push(sumIdx); if(grandIdx>=0) bset.push(grandIdx);
  bset.sort(function(a,b){return a-b;});
  var cats=[];
  for(var k=0;k<headers.length;k++){
    var start=headers[k], end=toks.length;
    for(var b=0;b<bset.length;b++) if(bset[b]>start){end=bset[b];break;}
    var p=end-1;
    while(p>start&&!isNum(toks[p])) p--;                 // ข้ามเศษหัว/ท้ายกระดาษ
    if(end===sumIdx){                                    // หมวดสุดท้าย: ข้ามแถว "รวมทั้งหมด" (grand total)
      var g=0; while(p>start&&g<6&&isNum(toks[p])){p--;g++;}
      while(p>start&&!isNum(toks[p])) p--;
    }
    var nums=[];
    while(p>start&&nums.length<6&&isNum(toks[p])){nums.push(num_(toks[p]));p--;}
    if(nums.length===6){nums.reverse(); // qty,total,disc,exc,vat,inc
      cats.push({category:toks[start],amount:nums[5],exc:nums[3],vat:nums[4]});}
  }
  return {period:period,cats:cats};
}

// ---- แกะ SaleReport ระดับ "รายเมนู" -> [{category,name,qty,amount(inc)}] ----
function parseSaleItems_(text){
  var raw=text.split(/[\n\r]+/), lines=[];
  // ต้องกรองหัว/ท้ายกระดาษแบบเดียวกับ parseSale_ (ของเดิมรู้จักแต่ใบไทย → ใบอังกฤษที่ส่งย้อนหลังพัง)
  var junk=/บริษัท|^เลขที่|รายงานสรุป|^ตั้งแต่|^หมวดสินค้า|\d{4}\/\d{2}\/\d{2}|^Sales Report|^From \d|^Category$|^PrintDate/;
  for(var i=0;i<raw.length;i++){var ln=raw[i].trim();
    if(ln.indexOf('ยอดรวม(รวมภาษี)')>=0) ln=ln.replace(/^.*ยอดรวม\(รวมภาษี\)\s*/,'').trim();
    if(ln.indexOf('Total(Inc. tax)')>=0)  ln=ln.replace(/^.*Total\(Inc\. tax\)\s*/,'').trim();
    if(!ln||junk.test(ln)) continue; lines.push(ln);}
  var toks=lines.join(' ').split(/\s+/).filter(function(x){return x!=='';});
  var isNum=function(s){return /^-?[\d,]+(\.\d+)?$/.test(s)||s==='.00';};
  // รหัสสินค้าจริงในระบบ POS มี 3 แบบ (ตรวจกับไฟล์ All_menu 936 รายการ ครอบคลุม 100%):
  //   ตัวอักษร≥2 + เลข (PPY001, JP12, AA-123) · ตัวอักษรเดี่ยว-เลข (C-1 หมวดคอนเสิร์ต) · +เลข (Extra เช่น +159)
  // ⚠️ ของเดิมจับแต่แบบแรก → พลาด 125/936 รายการ (Extra 119 + คอนเสิร์ต 6)
  //    รหัสที่จับไม่ได้ = แถวนั้นไม่ถูกตัดเป็นรายการใหม่ → ตัวเลขไปรวมกับเมนูก่อนหน้า
  //    แล้วตัวแกะหยิบ "6 ตัวเลขท้าย" ซึ่งกลายเป็นของแถวที่จับไม่ได้ → เมนูก่อนหน้ายอดบวม + เมนูนั้นหายไป
  //    (เคสจริง 31/07/26: ผัดผักรวม(เลือก) ควรเป็น 159 แต่ได้ 2,569 · รวมทั้งใบเกินจริง 7,111)
  var isCode=function(s){return /^([A-Za-z]{2,}-?\d|[A-Za-z]-\d|\+\d)/.test(s);};
  var catHdr=/^\d{1,2}\.[^\d]/;
  var KNOWN=['อาหารญี่ปุ่น','ร้านขนมเส้น','ร้านก๋วยเตี๋ยว'];
  var headers=[]; for(var j=0;j<toks.length;j++) if(catHdr.test(toks[j])||KNOWN.indexOf(toks[j])>=0) headers.push(j);
  var sumIdx=-1, grandIdx=-1;
  for(var q=0;q<toks.length;q++){
    if(sumIdx<0 && toks[q].indexOf('สรุปยอดขาย')>=0) sumIdx=q;
    if(grandIdx<0 && toks[q]==='Grand' && toks[q+1]==='Total') grandIdx=q;   // ขอบเขตท้ายของใบอังกฤษ
  }
  var bset=headers.slice(); if(sumIdx>=0) bset.push(sumIdx); if(grandIdx>=0) bset.push(grandIdx);
  bset.sort(function(a,b){return a-b;});
  var items=[];
  for(var k=0;k<headers.length;k++){
    var start=headers[k], cat=toks[start], end=toks.length;
    for(var b=0;b<bset.length;b++) if(bset[b]>start){end=bset[b];break;}
    var p=end-1;
    while(p>start&&!isNum(toks[p])) p--;
    if(end===sumIdx){ var g=0; while(p>start&&g<6&&isNum(toks[p])){p--;g++;} while(p>start&&!isNum(toks[p]))p--; }
    var cnt=0; while(p>start&&cnt<6&&isNum(toks[p])){p--;cnt++;}
    var itemEnd=p+1;                                   // ตัด subtotal/grand total ออก
    var codes=[]; for(var i2=start+1;i2<itemEnd;i2++) if(isCode(toks[i2])) codes.push(i2);
    for(var ci=0;ci<codes.length;ci++){
      var cp=codes[ci], ce=(ci+1<codes.length)?codes[ci+1]:itemEnd;
      var span=toks.slice(cp+1,ce), nums=[];
      for(var x=0;x<span.length;x++) if(isNum(span[x])) nums.push({i:x,v:num_(span[x])});
      if(nums.length>=6){
        var inc=nums[nums.length-1].v, qn=nums[nums.length-6];
        var name=span.slice(0,qn.i).join(' ').trim();
        // รายการ Extra ชื่อเท่ากับรหัสเลย (เช่น '+159 +159 1.00 ครั้ง …') → ช่องชื่อว่าง
        // ของเดิมทิ้งรายการที่ชื่อว่าง = ยอด Extra หายไปทั้งก้อน ทั้งที่นับอยู่ในยอดรวมหมวด
        if(!name) name=toks[cp];
        // กันเมนูเพี้ยน: ตัดชื่อที่จริงๆ เป็น "ข้อความหัว/สรุปท้ายรายงาน" (ไม่ใช่ชื่อเมนู) หรือยาวผิดปกติ
        //   เกิดตอนโค้ด+ตัวเลขของส่วนสรุปหลุดมาปนช่วงท้ายหมวดสุดท้าย → ได้ 'เมนู' ยอดมั่วก้อนโต
        var badNm=/Sales Report|Item Code|Item Description|Category|Total Order|Total Customer|Real Sale|Take Home|Point Redeem|Sale by|Count |Transaction|\d{1,2}:\d{2}|รายงานสรุป|ตั้งแต่|หมวดสินค้า/;
        if(name && name.length<=48 && !badNm.test(name))
          items.push({category:cat,name:name,qty:qn.v,amount:inc});
      }
    }
  }
  return items;
}

// ---- แกะส่วนสรุปท้าย SaleReport -> {cancelled,deleted,returns,discount} (ยกเลิก/ลบบิล/คืน/ส่วนลด) ----
function parseVoids_(text){
  var i=text.indexOf('มูลค่ารายการที่สั่ง'); if(i<0) return {};
  var seg=text.slice(i);
  var e=seg.indexOf('ห่อกลับบ้าน'); if(e<0) e=seg.indexOf('มูลค่าสินค้าแยก'); if(e>0) seg=seg.slice(0,e);
  var toks=seg.replace(/\s+/g,' ').split(' ').filter(function(x){return x!=='';});
  var isNum=function(s){return /^-?[\d,]+(\.\d+)?$/.test(s);};
  function val(label){ for(var k=0;k<toks.length;k++){ if(toks[k]===label){ var j=k+1; while(j<toks.length&&!isNum(toks[j]))j++; if(j<toks.length) return num_(toks[j]); } } return 0; }
  return { cancelled:val('มูลค่ารายการที่ยกเลิก'), deleted:val('มูลค่าของการลบการขาย'),
           returns:val('มูลค่าของการคืนสินค้า'), discount:val('ส่วนลด') };
}

// ---- แกะ PayoutReport -> {period, records:[...], cats:[...]} ----
function parsePayout_(text){
  var lines=text.split(/[\n\r]+/), seen={}, records=[];
  var re=/^(.*\([^)]*\))\s+([\d,]+\.\d{2})\s*$/;
  for(var i=0;i<lines.length;i++){
    var ln=lines[i].trim(), m=ln.match(re); if(!m) continue;
    var name=m[1].trim(), amt=num_(m[2]);
    if(!/[ก-๙]/.test(name)||amt==null) continue;
    if(/ยอดรวม|ยอดขาย|รายงาน|บริษัท/.test(name)) continue;
    if(seen[name]) continue; seen[name]=true;
    var cat=(name.match(/^([^(（【]+)/)||['',name])[1].trim();
    records.push({description:name,category:cat,amount:amt});
  }
  var map={}; records.forEach(function(r){map[r.category]=(map[r.category]||0)+r.amount;});
  var cats=Object.keys(map).map(function(c){return {category:c,amount:Math.round(map[c]*100)/100};})
                           .sort(function(a,b){return b.amount-a.amount;});
  return {period:periodFrom_(text),records:records,cats:cats};
}

// รวมเป็น object เดือน (โครงเดียวกับ dashboard)
function buildMonth_(sale,payout){
  var totE=payout.cats.reduce(function(a,c){return a+c.amount;},0);
  var totS=sale.cats.reduce(function(a,c){return a+c.amount;},0);
  return {period:sale.period||payout.period,
    total_sales:Math.round(totS*100)/100, total_expenses:Math.round(totE*100)/100,
    net_profit:Math.round((totS-totE)*100)/100,
    expense_categories:payout.cats, sales_categories:sale.cats, expense_records:payout.records};
}

// เขียน/อัปเดตเดือนลง saisang_data.json (แทนที่เดือนเดิมถ้ามี)
function writeMonth_(month){
  var f=getFile_(), arr=[];
  if(f){ try{arr=JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[];}catch(e){arr=[];} if(!Array.isArray(arr))arr=[]; }
  arr=arr.filter(function(m){return m.period!==month.period;});
  arr.push(month);
  if(f) f.setContent(JSON.stringify(arr));
  else getFolder_().createFile(FILE_NAME,JSON.stringify(arr),'application/json');
  return arr.length;
}

// ===== ทดสอบ: แกะแล้วโชว์ผล (ยังไม่เขียน Drive) — รันอันนี้ก่อน =====
function testParsePos(){
  var s=findLatestPdf_('SaleReport'), p=findLatestPdf_('PayoutReport');
  if(!s||!p){Logger.log('❌ ไม่พบไฟล์: '+(s?'':'SaleReport ')+(p?'':'PayoutReport'));return;}
  Logger.log('ไฟล์: '+s.name+' | '+p.name);
  var mo=buildMonth_(parseSale_(pdfToText_(s.blob)), parsePayout_(pdfToText_(p.blob)));
  Logger.log('งวด: '+mo.period);
  Logger.log('ยอดขายรวม: '+mo.total_sales.toLocaleString()+'  |  ค่าใช้จ่ายรวม: '+mo.total_expenses.toLocaleString()+'  |  กำไร: '+mo.net_profit.toLocaleString());
  Logger.log('— หมวดยอดขาย ('+mo.sales_categories.length+') —');
  mo.sales_categories.forEach(function(c){Logger.log('   '+c.category+' = '+c.amount.toLocaleString());});
  Logger.log('— หมวดค่าใช้จ่าย ('+mo.expense_categories.length+', รายการ '+mo.expense_records.length+') —');
  mo.expense_categories.forEach(function(c){Logger.log('   '+c.category+' = '+c.amount.toLocaleString());});
}

// ==========================================================================
//  ระบบสะสมยอดรายวัน -> รวมเป็นเดือน  (POS ส่งรายงานรายวัน)
// ==========================================================================
var DAILY_FILE='pos_daily.json';
function r2_(n){return Math.round(n*100)/100;}

// ---- วิธีชำระเงิน (BalanceCashDrawer) + เทียบสลิปจากบอท ----
// ลิงก์สลิปเก็บใน Script Properties (คีย์ 'SLIP_API_URL') — ไม่ฝัง token ในโค้ด
// ตั้งครั้งเดียวด้วยฟังก์ชัน setSlipUrl() ด้านล่าง (หรือ Project Settings > Script Properties)
var PAY_MAP={'Prompay':'เงินโอน','เงินสด':'เงินสด','บัตรเครดิต':'บัตรเครดิต','ค้างชำระ':'ค้างชำระ','อื่นๆ':'อื่นๆ'};

// ▼▼ ตั้งลิงก์สลิปครั้งเดียว: ใส่ URL+token ในบรรทัดล่าง รัน setSlipUrl 1 ครั้ง แล้วลบ token ออกจากบรรทัดนี้ได้ ▼▼
function setSlipUrl(){
  var url=BOT_HOST+'/api/slip_daily?token=ใส่รหัสที่นี่'; // <<< แก้ตรงนี้ (token = SLIP_API_TOKEN บน Render)
  PropertiesService.getScriptProperties().setProperty('SLIP_API_URL', url);
  Logger.log('✅ บันทึกลิงก์สลิปลง Script Properties แล้ว (รัน rebuildNow ต่อได้เลย)');
}

// ▼▼ [ใหม่ 17/08/26] ดู SLIP_API_URL ที่ตั้งไว้ — ปิด token ไม่ให้โชว์ค่าจริง ▼▼
function showSlipUrl(){
  var u=PropertiesService.getScriptProperties().getProperty('SLIP_API_URL');
  if(!u){ Logger.log('❌ ยังไม่ตั้ง SLIP_API_URL — รัน setSlipUrl() ก่อน'); return; }
  Logger.log('SLIP_API_URL = '+u.replace(/token=.*/,'token=***'));
  var host=(u.match(/^https:\/\/[^\/]+/)||[''])[0];
  Logger.log(host===BOT_HOST ? '✅ host ถูกต้อง (บอทตัวใหม่ของร้าน)'
                             : '🔴 host ยังเป็นตัวเก่า! → รัน fixSlipUrl() เพื่อเปลี่ยนเป็น '+BOT_HOST);
}

// ▼▼ [ใหม่ 17/08/26] เปลี่ยนแค่ host เป็นบอทตัวใหม่ — คง token เดิมไว้ ▼▼
function fixSlipUrl(){
  var p=PropertiesService.getScriptProperties();
  var u=p.getProperty('SLIP_API_URL')||'';
  if(!u){ Logger.log('❌ ยังไม่ตั้ง SLIP_API_URL — ใช้ setSlipUrl() ก่อน'); return; }
  var n=u.replace(/^https:\/\/[^\/]+/, BOT_HOST);
  p.setProperty('SLIP_API_URL', n);
  Logger.log('✅ เปลี่ยน host แล้ว → '+n.replace(/token=.*/,'token=***'));
  Logger.log('👉 ต่อไปรัน testPushOwner() เพื่อเช็คว่าเข้า LINE ได้จริง');
}

// แกะ BalanceCashDrawer เฉพาะช่วง "Net Sale" -> {เงินโอน,เงินสด,บัตรเครดิต,ค้างชำระ,อื่นๆ}
function parseBalance_(text){
  // บล็อกสรุปวิธีชำระ: ใบอังกฤษเป็น 'Type of Payment Description Amount ... Total <ยอด>'
  // ⚠️ ในใบมี 2 บล็อกหน้าตาเหมือนกัน — อันแรก = เงินที่รับ · อันที่สอง = Payout (ติดลบ) ต้องเอาอันแรก
  // ของเดิมยึด 'Net Sale' แล้วตัดที่ 'Total' ตัวแรก ซึ่งไปโดน 'Recorded Total' ในหัวตารางหน้าถัดไป → ได้ {} เปล่า
  var i=text.search(/Type\s+of\s+Payment\s+Description\s+Amount/i);
  if(i<0) i=text.indexOf('Net Sale');
  if(i<0) return {};
  var seg=text.slice(i); var e=seg.indexOf('Total'); if(e>=0) seg=seg.slice(0,e);
  var toks=seg.replace(/[\n\r]+/g,' ').split(/\s+/).filter(function(x){return x!=='';});
  var isNum=function(s){return /^-?[\d,]+(\.\d+)?$/.test(s);};
  var out={};
  for(var k=0;k<toks.length;k++){
    if(PAY_MAP.hasOwnProperty(toks[k])){
      var j=k+1; while(j<toks.length && !isNum(toks[j])) j++;  // ข้ามคำ เช่น "ทชท"
      // บวกสะสม ไม่ใช่ทับ — 'อื่นๆ' โผล่ 2 แถว (1,660 + ทชท 1,683 = 3,343) ถ้าทับจะหายไปแถวหนึ่ง
      if(j<toks.length){ var key=PAY_MAP[toks[k]]; out[key]=(out[key]||0)+num_(toks[j]); }
    }
  }
  return out;
}

// ยอดรวมของ "บล็อกวิธีชำระ" ที่ใบพิมพ์ไว้เอง (บรรทัด Total / Paid on sale)
// 🎯 นี่คือตัวที่ควรใช้เทียบกับผลบวกวิธีชำระ — เป็นการตรวจทาน "ในใบเดียวกัน" จริงๆ
// parseBalance_ ตัด seg ที่ indexOf('Total') ทิ้ง → เลขก้อนนี้ถูกโยนทิ้งมาตลอด
// ⚠️ คืน null ถ้าหาไม่เจอ ห้ามคืน 0 (0 = 'รับมา 0 บาท' ซึ่งไม่จริง — กฎ 0 ≠ ไม่รู้)
function parseBalanceTotal_(text){
  // 🔎 ยืนยันจากใบจริง BalanceCashDrawer_2026813 (ถอด text layer เอง):
  //      70,118.00 Prompay · 402.00 ค้างชำระ · 22,323.00 เงินสด · 1,660.00 อื่นๆ
  //      7,450.00 บัตรเครดิต · 1,683.00 อื่นๆ(ทชท) → "Total 103,636.00" = ผลบวกเป๊ะ
  // 🪤 กับดัก 2 อัน:
  //   1) 'Recorded Total' ในหัวตารางมีคำว่า Total — แต่ตามด้วย 'Sale Date' ไม่ใช่เลข
  //      → บังคับให้ต้องมีเลขทศนิยม 2 ตำแหน่งต่อท้ายทันที จึงไม่ไปโดนหัวตาราง
  //   2) ใบมี 2 บล็อกที่ลงท้ายด้วย Total — บล็อกแรก=เงินรับ บล็อกที่สอง=Payout (ติดลบ)
  //      → เอาตัวแรก และทิ้งค่าที่ไม่เป็นบวก
  // ⚠️ ยังไม่ได้ทดสอบกับ "ข้อความที่ออกจาก Drive OCR" ซึ่งจัดบรรทัดต่างจากที่เราถอดเอง
  //    หาไม่เจอ = คืน null = QA ถอยไปใช้เกณฑ์เปอร์เซ็นต์ (ไม่พัง ไม่เตือนหลอก)
  //    ตรวจของจริงด้วย qaCheckPayTotal()
  var m=String(text||'').match(/\bTotal\b[\s\r\n]*(-?[\d,]+\.\d{2})/);
  if(!m) return null;
  var v=num_(m[1]);
  return (v===null || v<=0) ? null : v;   // ติดลบ/ศูนย์ = ไปโดนบล็อก Payout → ถือว่าอ่านไม่ได้
}

/** ตรวจว่า parseBalanceTotal_ ใช้ได้กับข้อความจริงจาก OCR ไหม — อ่านอย่างเดียว ไม่เขียนอะไร
 *  รันหลัง paste ครั้งแรก เพื่อรู้ว่า QA จะได้เกณฑ์แน่น (เทียบในใบ) หรือเกณฑ์หยาบ (เปอร์เซ็นต์) */
function qaCheckPayTotal(){
  // 🪤 บทเรียน 21 ต.ค. 17:59: เรียก pdfToText_ ตรงๆ = เผาโควตา OCR ทิ้งเพื่อแค่ "ตรวจสอบ"
  //   และเมื่อชนโควตา (อาการชั่วคราว รู้จักแล้ว §3.40) มันโยน stack trace แดงใส่เจ้าของ
  //   แทนที่จะบอกว่า "รออีก 5 นาทีแล้วกดใหม่"
  // ✅ ถ้ามีวันที่นำเข้าหลังแพตช์แล้ว → ตอบจากไฟล์ได้เลย ไม่ใช้โควตาเลยสักครั้ง
  var withTot=[];
  loadDaily_().forEach(function(d){
    if(!(d.pay_total===undefined || d.pay_total===null)) withTot.push(d);
  });
  if(withTot.length){
    withTot.sort(function(a,b){ return a.date<b.date?1:-1; });
    Logger.log('✅ มีวันที่เก็บยอดรวมในใบแล้ว '+withTot.length+' วัน — ตอบจากไฟล์ ไม่ต้องใช้โควตา OCR');
    var bad=0;
    withTot.slice(0,10).forEach(function(d){
      var sum=0; Object.keys(d.payments||{}).forEach(function(k){ sum+=Number(d.payments[k]||0); });
      var df=sum-Number(d.pay_total);
      if(Math.abs(df)>QA_PAY_TOTAL_TOL) bad++;
      Logger.log('   '+d.date+'  ผลบวกวิธีชำระ '+Math.round(sum).toLocaleString()+
                 ' vs ยอดรวมในใบ '+Math.round(d.pay_total).toLocaleString()+
                 '  → ต่าง '+df.toFixed(2)+(Math.abs(df)>QA_PAY_TOTAL_TOL?'  🔴':'  ✅'));
    });
    Logger.log(bad? ('🔴 มี '+bad+' วันที่ไม่ตรง — รัน qaPosDataAll() ดูรายละเอียด')
                  : '✅ ตรงทุกวันที่ตรวจ — QA ใช้เกณฑ์แน่น (±'+QA_PAY_TOTAL_TOL+' บาท) ได้แล้ว');
    return {ok:true, fromFile:true, days:withTot.length, bad:bad};
  }

  Logger.log('ยังไม่มีวันไหนเก็บยอดรวมในใบ (ข้อมูลทั้งหมดนำเข้าก่อนแพตช์)');
  Logger.log('→ ต้อง OCR ใบจริง 1 ใบเพื่อทดสอบ · ถ้าไม่อยากใช้โควตา รอให้การนำเข้าคืนนี้ทำงานแล้วค่อยกดใหม่');
  var b=findLatestPdf_('BalanceCashDrawer');
  if(!b){ Logger.log('❌ ไม่พบใบ BalanceCashDrawer ในเมล 35 วันล่าสุด'); return null; }
  var txt;
  try { txt=pdfToText_(b.blob); }
  catch(e){
    // โควตา OCR เป็นอาการชั่วคราว คลายในระดับนาที (§3.40) — ห้ามปล่อยเป็น stack trace
    if(/rate limit|quota/i.test(String(e))){
      Logger.log('⏳ โควตา OCR ไม่ว่างตอนนี้ (อาการชั่วคราว คลายในไม่กี่นาที)');
      Logger.log('   → รออีก ~5 นาทีแล้วกด qaCheckPayTotal ใหม่ · หรือรอการนำเข้าคืนนี้แล้วกดพรุ่งนี้ (จะไม่ใช้โควตาเลย)');
      return {ok:false, reason:'ocr_quota'};
    }
    Logger.log('❌ อ่านใบไม่สำเร็จ: '+e);
    return {ok:false, reason:'read_failed'};
  }
  var tot=parseBalanceTotal_(txt), pm=parseBalance_(txt);
  var sum=0; Object.keys(pm).forEach(function(k){ sum+=Number(pm[k]||0); });
  Logger.log('ใบที่ใช้ทดสอบ: '+b.name);
  Logger.log('ช่องที่แกะได้: '+(Object.keys(pm).join(', ')||'(ไม่ได้เลย)'));
  Logger.log('ผลบวกวิธีชำระ = '+Math.round(sum).toLocaleString());
  if(tot===null){
    Logger.log('🟠 parseBalanceTotal_ หาบรรทัด Total ไม่เจอในข้อความ OCR');
    Logger.log('   → QA จะใช้เกณฑ์หยาบ (เปอร์เซ็นต์) ต่อไป ไม่พัง แต่ตรวจไม่แน่น');
    Logger.log('   → ส่ง 40 บรรทัดท้ายของข้อความนี้ให้ห้อง Code ดูเพื่อปรับ regex:');
    Logger.log(txt.slice(-1200));
    return {ok:false, sum:sum, total:null};
  }
  Logger.log('ยอดรวมที่ใบพิมพ์ไว้ = '+Math.round(tot).toLocaleString());
  var d=sum-tot;
  Logger.log(Math.abs(d)<=QA_PAY_TOTAL_TOL
    ? '✅ ตรงกัน (ต่าง '+d.toFixed(2)+') — QA จะใช้เกณฑ์แน่นได้ตั้งแต่ที่นำเข้าใหม่'
    : '🔴 ไม่ตรงกัน ต่าง '+Math.round(d).toLocaleString()+' — แกะเลขผิดอย่างน้อย 1 ช่อง หรือจับบรรทัด Total ผิดบล็อก');
  return {ok:true, sum:sum, total:tot, diff:d};
}

// แกะยอดขายแยกโซนจาก BalanceCashDrawer -> {โซน: ยอดรวม}
function parseBalanceZones_(text){
  text=text.split('Net Sale')[0];  // เอาเฉพาะส่วนแยกโซน (ก่อนสรุป)
  var re=/(?:รวมของโซน|Total of Zone)\s+(.+?)\s+([\d,]+\.\d{2})/g, out={}, m;
  while((m=re.exec(text))!==null){
    var z=m[1].trim(); out[z]=(out[z]||0)+num_(m[2]);
  }
  return out;
}

// ดึงยอดสลิปรายวันจากบอท -> {'2026-07-01':{amount,count}}
function fetchSlipMap_(){
  var url=PropertiesService.getScriptProperties().getProperty('SLIP_API_URL');
  if(!url) return {};  // ยังไม่ได้ตั้งลิงก์ (รัน setSlipUrl ก่อน) → ข้ามการเทียบสลิป
  try{
    var r=UrlFetchApp.fetch(url,{muteHttpExceptions:true});
    var d=JSON.parse(r.getContentText());
    if(!d||!d.ok){ Logger.log('บอทตอบไม่ ok: '+r.getContentText().substring(0,120)); return {}; }
    return d.daily||{};
  }catch(e){ Logger.log('ดึงสลิปไม่ได้: '+e); return {}; }
}

// "กรกฎาคม 2569" -> "2026-07" (ไว้จับคู่วันสลิป)
function ymPrefix_(period){
  var m=period.match(new RegExp('('+THAI_MONTHS.join('|')+')\\s+(\\d{4})'));
  if(!m) return null;
  return (parseInt(m[2],10)-543)+'-'+('0'+(THAI_MONTHS.indexOf(m[1])+1)).slice(-2);
}

// ดึงวันทำการจาก "ตั้งแต่ DD <เดือนไทย> YYYY" -> {key:'2026-07-01', period:'กรกฎาคม 2569'}
function dailyDate_(text){
  var m=text.match(new RegExp('(?:ตั้งแต่|From)[:\\s]*([0-9]{1,2})\\s+('+THAI_MONTHS.join('|')+')\\s+([0-9]{4})'));
  if(!m) return null;
  var mi=THAI_MONTHS.indexOf(m[2])+1;
  var y=parseInt(m[3],10); if(y>=2500) y-=543;   // normalize พ.ศ.→ค.ศ. (บางใบพิมพ์/OCR เป็น 2569 → กัน key เพี้ยนโดนข้าม)
  return {key:y+'-'+('0'+mi).slice(-2)+'-'+('0'+m[1]).slice(-2), period:m[2]+' '+(y+543)};
}

function loadDaily_(){
  var folder=getFolder_(), it=folder.getFilesByName(DAILY_FILE);
  if(!it.hasNext()) return [];
  try{var a=JSON.parse(it.next().getBlob().getDataAsString('UTF-8'));return Array.isArray(a)?a:[];}catch(e){return [];}
}
function saveDaily_(arr){
  var folder=getFolder_(), it=folder.getFilesByName(DAILY_FILE);
  if(it.hasNext()) it.next().setContent(JSON.stringify(arr));
  else folder.createFile(DAILY_FILE,JSON.stringify(arr),'application/json');
}

// รวมข้อมูลรายวันทั้งหมด -> array ของเดือน (โครงเดียวกับ dashboard)
function rebuildMonths_(daily, slipMap){
  slipMap=slipMap||{};
  var byP={};
  daily.forEach(function(d){
    if(!byP[d.period]) byP[d.period]={sales:{},records:[],pay:{},days:[],menu:{},zone:{},credit:{},voids:{cancelled:0,deleted:0,returns:0,discount:0}};
    (d.sales||[]).forEach(function(c){
      var s=byP[d.period].sales[c.category]||{amount:0,exc:0,vat:0};
      s.amount+=c.amount||0; s.exc+=c.exc||0; s.vat+=c.vat||0;
      byP[d.period].sales[c.category]=s;
    });
    (d.expenses||[]).forEach(function(r){byP[d.period].records.push(r);});   // d.expenses=null → [] เฉยๆ (เดี๋ยว expKnown_ จัดการต่อ)
    var pm=d.payments||{};
    Object.keys(pm).forEach(function(k){ byP[d.period].pay[k]=(byP[d.period].pay[k]||0)+(pm[k]||0); });
    var expKnown_=Array.isArray(d.expenses);   // false = ใบ Payout ครอบหลายวัน ใช้ไม่ได้ตอน import (ดู importPosReports())
    var dS_=(d.sales||[]).reduce(function(a,c){return a+(c.amount||0);},0);      // ยอดขายรวมวันนั้น (Inc.VAT)
    // ⛔ ไม่ทราบค่าใช้จ่าย → null ไม่ใช่ 0 (0 อ่านว่า 'ตรวจแล้วไม่มีรายจ่ายเลย' ซึ่งไม่จริง — โผล่เป็นกำไรเต็มยอดขายบนกราฟ)
    var dE_=expKnown_?(d.expenses||[]).reduce(function(a,c){return a+(c.amount||0);},0):null;   // ค่าใช้จ่ายรวมวันนั้น
    var dFood_=(d.sales||[]).filter(function(c){return !/เครื่องดื่ม|อาหารญี่ปุ่น/.test(c.category);}).reduce(function(a,c){return a+(c.amount||0);},0); // ยอดขายอาหาร (ไม่รวมญี่ปุ่น/เครื่องดื่ม)
    var dRaw_=expKnown_?(d.expenses||[]).filter(function(r){return /วัตถุดิบ/.test(r.category);}).reduce(function(a,r){return a+(r.amount||0);},0):null; // ต้นทุนวัตถุดิบวันนั้น
    var dBev_=(d.sales||[]).filter(function(c){return /เครื่องดื่ม/.test(c.category);}).reduce(function(a,c){return a+(c.amount||0);},0);   // ยอดขายเครื่องดื่มวันนั้น
    var dBevC_=expKnown_?(d.expenses||[]).filter(function(r){return /เครื่องดื่ม/.test(r.category);}).reduce(function(a,r){return a+(r.amount||0);},0):null; // ต้นทุนเครื่องดื่มวันนั้น
    byP[d.period].days.push({date:d.date,payments:pm,sales:dS_,exp:dE_,expKnown:expKnown_,food:dFood_,raw:dRaw_,bev:dBev_,bevc:dBevC_,bills:d.bills||0});  // + อาหาร/วัตถุดิบ + เครื่องดื่ม/ต้นทุน + จำนวนบิล
    (d.menu||[]).forEach(function(it){ var e=byP[d.period].menu[it.name]||{category:it.category,qty:0,amount:0};
      e.qty+=it.qty||0; e.amount+=it.amount||0; byP[d.period].menu[it.name]=e; });
    var zn=d.zones||{}; Object.keys(zn).forEach(function(z){ byP[d.period].zone[z]=(byP[d.period].zone[z]||0)+(zn[z]||0); });
    var vd=d.voids||{}, vv=byP[d.period].voids; vv.cancelled+=vd.cancelled||0; vv.deleted+=vd.deleted||0; vv.returns+=vd.returns||0; vv.discount+=vd.discount||0;
    // ค้างชำระรายลูกค้า (จากรายงานแยกลูกค้า — ชื่อที่มีคำว่า 'ค้างชำระ') → รวมยอดต่อคนในเดือน
    (d.credit||[]).forEach(function(c){ var e=byP[d.period].credit[c.name]||{id:c.id||'',amount:0,days:[]};
      e.amount+=(c.amount||0); e.days.push({date:d.date,amount:c.amount||0}); byP[d.period].credit[c.name]=e; });
  });
  var months=[];
  Object.keys(byP).forEach(function(p){
    var b=byP[p];
    var sCats=Object.keys(b.sales).map(function(k){var s=b.sales[k];return {category:k,amount:r2_(s.amount),exc:r2_(s.exc),vat:r2_(s.vat)};})
                                  .sort(function(a,b){return b.amount-a.amount;});
    var eMap={}; b.records.forEach(function(r){eMap[r.category]=(eMap[r.category]||0)+r.amount;});
    var eCats=Object.keys(eMap).map(function(c){return {category:c,amount:r2_(eMap[c])};}).sort(function(a,b){return b.amount-a.amount;});
    var totS=sCats.reduce(function(a,c){return a+c.amount;},0), totE=eCats.reduce(function(a,c){return a+c.amount;},0);
    // วิธีชำระเงิน
    var payCats=Object.keys(b.pay).map(function(k){return {method:k,amount:r2_(b.pay[k])};}).sort(function(a,b){return b.amount-a.amount;});
    // เทียบสลิป: รวมยอดสลิปของเดือนนี้ (ตามเดือนปฏิทิน)
    var ym=ymPrefix_(p), botSlip=0, botCnt=0;
    if(ym) Object.keys(slipMap).forEach(function(dt){ if(dt.indexOf(ym)===0){ botSlip+=(slipMap[dt].amount||0); botCnt+=(slipMap[dt].count||0);} });
    var posTransfer=b.pay['เงินโอน']||0;
    // breakdown รายวัน (แยกวันในเดือน) + สลิปของวันนั้น
    var payDays=b.days.map(function(dy){
      var sv=slipMap[dy.date]||{}; var t=(dy.payments||{})['เงินโอน']||0;
      return {date:dy.date,payments:dy.payments||{},slip_amount:r2_(sv.amount||0),slip_count:sv.count||0,diff:r2_(t-(sv.amount||0))};
    }).sort(function(a,b){return a.date<b.date?1:-1;}); // วันล่าสุดก่อน
    // ยอดรับ/จ่าย/กำไร รายวัน (เรียงวันน้อย→มาก 1→31 สำหรับกราฟ)
    // dy.expKnown=false → ไม่ทราบค่าใช้จ่าย (ใบ Payout ครอบหลายวัน) → expenses/profit/raw/bevc เป็น null
    // ไม่ใช่ 0 ห้ามเดา · null ให้กราฟอ่านเป็น 'ไม่มีจุดข้อมูล' ไม่ใช่ 'จุดข้อมูลคือศูนย์'
    var dailyTotals=b.days.map(function(dy){
      return {date:dy.date,sales:r2_(dy.sales||0),
        expenses:dy.expKnown?r2_(dy.exp||0):null,
        profit:dy.expKnown?r2_((dy.sales||0)-(dy.exp||0)):null,
        food:r2_(dy.food||0),
        raw:dy.expKnown?r2_(dy.raw||0):null,
        bev:r2_(dy.bev||0),
        bevc:dy.expKnown?r2_(dy.bevc||0):null,
        bills:dy.bills||0};
    }).sort(function(a,b){return a.date<b.date?-1:1;});
    var menuItems=Object.keys(b.menu).map(function(nm){var e=b.menu[nm];return {name:nm,category:e.category,qty:r2_(e.qty),amount:r2_(e.amount)};})
                                     .sort(function(a,b){return b.amount-a.amount;});
    var zoneSales=Object.keys(b.zone).map(function(z){return {zone:z,amount:r2_(b.zone[z])};}).sort(function(a,b){return b.amount-a.amount;});
    var creditCust=Object.keys(b.credit).map(function(nm){var e=b.credit[nm];
      return {name:nm,id:e.id,amount:r2_(e.amount),days:e.days.sort(function(a,b){return a.date<b.date?-1:1;})};})
      .sort(function(a,b){return b.amount-a.amount;});
    // ทั้งเดือนมีวันไหนไม่ทราบค่าใช้จ่ายบ้าง → total_expenses/net_profit ของทั้งเดือนเป็น 'ยอดต่ำสุดเท่าที่รู้'
    // ไม่ใช่ยอดจริง ต้องมีธงบอกไว้ในข้อมูล ไม่ใช่แค่ปล่อยให้ตัวเลขดูปกติทั้งที่ไม่ครบ
    var expIncompleteDays=b.days.filter(function(dy){return !dy.expKnown;}).length;
    months.push({period:p,total_sales:r2_(totS),total_expenses:r2_(totE),net_profit:r2_(totS-totE),
      expenses_incomplete_days:expIncompleteDays,   // >0 = total_expenses/net_profit เป็นยอดขั้นต่ำ ไม่ใช่ยอดจริง
      expense_categories:eCats,sales_categories:sCats,expense_records:b.records,
      payment_methods:payCats,payment_days:payDays,daily_totals:dailyTotals,menu_items:menuItems,zone_sales:zoneSales,credit_customers:creditCust,
      voids:{cancelled:r2_(b.voids.cancelled),deleted:r2_(b.voids.deleted),returns:r2_(b.voids.returns),discount:r2_(b.voids.discount)},
      recon:{pos_transfer:r2_(posTransfer),bot_slip:r2_(botSlip),bot_count:botCnt,diff:r2_(posTransfer-botSlip)}});
  });
  return months;
}

// เขียนเดือนที่สร้างใหม่ลง saisang_data.json (แทนที่งวดที่ POS คุม คงงวดที่อัปมือไว้)
function writeMonths_(months){
  var f=getFile_(), arr=[];
  if(f){try{arr=JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[];}catch(e){arr=[];} if(!Array.isArray(arr))arr=[];}
  var per={}; months.forEach(function(m){per[m.period]=true;});
  arr=arr.filter(function(m){return !per[m.period];}).concat(months);
  // เรียงตามเดือนจริง — เดือนที่เติมย้อนหลัง (เช่น กู้พฤษภาคม) จะได้ไม่ไปต่อท้ายสุดผิดลำดับ
  // เดือนที่อ่าน period ไม่ออกดันไปท้ายสุด ไม่ทิ้ง (ข้อมูลที่อ่านไม่ออก ≠ ข้อมูลที่ไม่ต้องการ)
  arr.sort(function(x,y){ var a=_ymOfPeriod_(x.period)||'9999-99', b=_ymOfPeriod_(y.period)||'9999-99';
    return a<b?-1:(a>b?1:0); });
  if(f) f.setContent(JSON.stringify(arr)); else getFolder_().createFile(FILE_NAME,JSON.stringify(arr),'application/json');
  return arr.length;
}

// อ่าน "จำนวนบิล" จากรายงานแยกตามลูกค้า (บรรทัด "รวมทั้งหมด" คอลัมน์จำนวน)
function parseBills_(text){
  if(!text) return 0;
  var m=text.match(/รวมทั้งหมด[^\d\-]*?([\d,]+)(?:\.\d+)?/);
  return m?parseInt(m[1].replace(/,/g,''),10)||0:0;
}

// แกะ "ลูกค้าที่ค้างชำระ" จากรายงานแยกลูกค้า → [{name,id,amount(รวมภาษี)}]
// ฟอร์แมต OCR ไทย: บล็อกละ 6 บรรทัด = รหัส / ชื่อ / จำนวน / ยอด(ไม่รวมภาษี) / ภาษี / ยอด(รวมภาษี)
// นับเฉพาะลูกค้าที่ชื่อมีคำว่า 'ค้างชำระ' (บัญชีเปิดบิลค้าง)
function parseCustomerCredit_(text){
  if(!text) return [];
  var L=text.split(/[\n\r]+/).map(function(x){return x.trim();}).filter(function(x){return x;});
  var num=function(s){s=String(s).replace(/,/g,''); return /^-?\d+(\.\d+)?$/.test(s)?parseFloat(s):null;};
  var isId=function(s){return /^\d{2,}$/.test(s);};   // รหัสลูกค้า = เลขล้วน (000000028 / 001)
  var out=[];
  for(var i=0;i+5<L.length;i++){
    var id=L[i], name=L[i+1], cnt=num(L[i+2]), exc=num(L[i+3]), tax=num(L[i+4]), inc=num(L[i+5]);
    if(isId(id) && !/^-?\d/.test(name) && /[ก-๙A-Za-z]/.test(name) && cnt!==null && exc!==null && tax!==null && inc!==null){
      if(name.indexOf('ค้างชำระ')>=0) out.push({name:name,id:id,amount:Math.round(inc*100)/100});
      i+=5;   // ข้ามทั้งบล็อก (ลูป i++ ต่อ → ไปบล็อกถัดไป)
    }
  }
  return out;
}

// เติม "ค้างชำระรายลูกค้า" ให้วันเก่าใน pos_daily (OCR แค่รายงานลูกค้า 1 ไฟล์/วัน) — รันซ้ำได้จนครบ
function backfillCredit(){
  var threads=GmailApp.search('has:attachment filename:pdf newer_than:40d',0,80), cust={};
  threads.forEach(function(t){t.getMessages().forEach(function(msg){msg.getAttachments().forEach(function(at){
    var n=at.getName(), mm=n.match(/_(\d+)\.pdf$/i);
    if(mm && /SalesSummaryReportByCustomer|แยกตามลูกค้า/i.test(n) && !cust[mm[1]]) cust[mm[1]]=at;
  });});});
  var daily=loadDaily_(), byDate={}; daily.forEach(function(d){byDate[d.date]=d;});
  var sufs=Object.keys(cust).sort().reverse(), added=0, ocr=0;
  for(var i=0;i<sufs.length && added<15;i++){
    var txt; try{ txt=pdfToText_(cust[sufs[i]].copyBlob()); ocr++; }
    catch(e){ Logger.log('⏳ OCR หยุดที่ '+sufs[i]+' (โควตา?) — รอแล้วรันซ้ำ: '+(e&&e.message?e.message:e)); break; }
    var dd=dailyDate_(txt); if(!dd) continue;
    var day=byDate[dd.key];
    if(!day || Array.isArray(day.credit)) continue;   // ไม่มีวันนี้ / มี credit แล้ว (เช่นวันที่ 16 ใส่มือ) → ข้าม
    day.credit=parseCustomerCredit_(txt); added++;
    Logger.log('เก็บค้างชำระ '+dd.key+' — '+day.credit.length+' คน รวม '+day.credit.reduce(function(a,c){return a+c.amount;},0).toFixed(2));
  }
  saveDaily_(daily); writeMonths_(rebuildMonths_(daily, fetchSlipMap_()));
  Logger.log('✅ backfillCredit เพิ่ม '+added+' วัน (OCR '+ocr+' ครั้ง) — รันซ้ำได้ถ้ายังไม่ครบ');
}

// เก็บ 1 วัน (รายงานล่าสุด) แล้ว rebuild — ให้ trigger เรียกตัวนี้ทุกวัน
function importPosReports(){
  var s=findLatestPdf_('SaleReport'), p=findLatestPdf_('PayoutReport');
  if(!s||!p){Logger.log('ไม่พบไฟล์รายงาน ข้ามรอบนี้');return;}
  // กันทำงานซ้ำ/เปลือง OCR: ถ้าอีเมล SaleReport ฉบับล่าสุดถูก import ไปแล้ว (จาก trigger รอบก่อนคืนเดียวกัน) → ข้ามก่อน OCR
  var props=PropertiesService.getScriptProperties();
  var lastMs=Number(props.getProperty('LAST_IMPORTED_EMAIL_MS')||0);
  if(s.time && s.time<=lastMs){ Logger.log('อีเมลรอบนี้ import ไปแล้ว ('+new Date(s.time)+') — ข้าม'); return; }
  var b=findLatestPdf_('BalanceCashDrawer');
  var st=pdfToText_(s.blob), pt=pdfToText_(p.blob);
  var dd=dailyDate_(st)||dailyDate_(pt);
  if(!dd){Logger.log('อ่านวันที่ไม่ได้ ข้าม');return;}
  var balText=b?pdfToText_(b.blob):'';
  var pay=balText?parseBalance_(balText):{}, zones=balText?parseBalanceZones_(balText):{};
  var c=findLatestPdf_('SalesSummaryReportByCustomer'); var bills=0, credit=[];
  try{ if(c){ var ct=pdfToText_(c.blob); bills=parseBills_(ct); credit=parseCustomerCredit_(ct); } }catch(e){}
  // ⛔ ใบ PayoutReport ที่ครอบมากกว่า 1 วัน (เช่นใบสัปดาห์) ห้ามลงเป็น 'ค่าใช้จ่ายของวันเดียว'
  // เดิมไม่เช็คเลย → ใบเดิมถูกใช้ซ้ำทุกคืนจนกว่าจะมีใบใหม่เข้ามา (เคสจริง 30/08/26 ยันจนถึง 02/09:
  // ใบสัปดาห์ 72,998 ถูกนับซ้ำ 7 รอบ = 510,988 ในสรุปรายสัปดาห์ — ยอดขายถูก แต่ค่าใช้จ่าย/กำไรผิดทั้งคู่)
  // ใบใช้ไม่ได้ → expenses=null ('ไม่ทราบ' ไม่ใช่ 'ศูนย์' — 0 อ่านว่าวันนั้นไม่มีรายจ่ายเลยซึ่งไม่จริง)
  // ต้นฉบับเดียวกับ _importPosOneDate_ (เส้นกู้ย้อนหลัง) — สองเส้นนำเข้าต้องกันคนละใบแบบเดียวกัน
  // ไม่งั้นจะเกิดซ้ำแบบที่เจอ: เส้นกู้ย้อนหลังคำนวณ rangeWarn ไว้แล้วแต่เอาไปต่อท้าย log เฉยๆ
  // ไม่เคยใช้กันข้อมูลจริง ทั้งสองเส้นจึงลงค่าใช้จ่ายผิดได้เหมือนกัน
  var payoutRangeIssue = _rangeWarn_(pt);
  var day={date:dd.key,period:dd.period,sales:parseSale_(st).cats,
    expenses: payoutRangeIssue ? null : parsePayout_(pt).records,
    payments:pay,pay_total:balText?parseBalanceTotal_(balText):null,
    menu:parseSaleItems_(st),zones:zones,voids:parseVoids_(st),bills:bills,credit:credit};
  var daily=loadDaily_().filter(function(x){return x.date!==dd.key;}); // กันซ้ำ
  daily.push(day); saveDaily_(daily);
  writeMonths_(rebuildMonths_(daily, fetchSlipMap_()));
  props.setProperty('LAST_IMPORTED_EMAIL_MS', String(s.time||0));   // จำว่าอีเมลฉบับนี้ import แล้ว (กัน trigger สำรองทำ OCR ซ้ำคืนเดียวกัน)
  var dayS=day.sales.reduce(function(a,c){return a+c.amount;},0);
  Logger.log('✅ เก็บวันที่ '+dd.key+' ('+dd.period+') ยอดขายวันนั้น '+dayS.toLocaleString()+' | สะสม '+daily.length+' วัน'+
             _saleWarn_(st, dayS)+_rangeWarn_(st)+
             (payoutRangeIssue?('\n   ⛔ ค่าใช้จ่ายวันนี้ = "ไม่ทราบ" (ไม่ใช่ 0) เพราะใบ PayoutReport ใช้ไม่ได้: '+payoutRangeIssue):''));
  // ส่งแจ้งเตือนเฉพาะถ้า "วันนี้ยังไม่เคยแจ้ง" — จำวันที่แจ้งล่าสุดใน Script Properties
  // (ใช้ค่านี้ ไม่ใช่ "มีใน pos_daily" เพราะ backfill ก็เก็บวันโดยไม่แจ้ง → จะพลาดการส่ง)
  if(props.getProperty('LAST_ALERT_DATE')===dd.key){ Logger.log('⏸️ แจ้งเตือน '+dd.key+' ส่งไปแล้ว — ไม่ส่งซ้ำ'); return; }
  sendDailyAlert();                                   // ส่งสรุป+เตือนเข้า LINE เจ้าของ
  props.setProperty('LAST_ALERT_DATE', dd.key);       // จำว่าแจ้งวันนี้แล้ว
}

// เก็บย้อนหลัง (รันครั้งเดียวตอนติดตั้ง เพื่อสะสมเดือนปัจจุบัน) — จับคู่ Sale/Payout จากเลขท้ายชื่อไฟล์
function backfillPos(){
  var threads=GmailApp.search('has:attachment filename:pdf newer_than:40d',0,80);
  var sale={}, pay={}, bal={}, cust={};
  threads.forEach(function(t){t.getMessages().forEach(function(msg){msg.getAttachments().forEach(function(at){
    var n=at.getName(), mm=n.match(/_(\d+)\.pdf$/i); if(!mm) return;
    if(/SaleReport/i.test(n)&&!sale[mm[1]]) sale[mm[1]]=at;
    if(/PayoutReport/i.test(n)&&!pay[mm[1]]) pay[mm[1]]=at;
    if(/BalanceCashDrawer/i.test(n)&&!bal[mm[1]]) bal[mm[1]]=at;
    if(/SalesSummaryReportByCustomer|แยกตามลูกค้า/i.test(n)&&!cust[mm[1]]) cust[mm[1]]=at;
  });});});
  var daily=loadDaily_(), haveFull={}, haveSuf={}, allowYM={};
  daily.forEach(function(d){
    if(d.payments&&Object.keys(d.payments).length&&d.menu&&d.menu.length) haveFull[d.date]=true;
    var p=(d.date||'').split('-');   // ชื่อไฟล์ = วันเนื้อหา +1 (พิมพ์เช้าวันรุ่งขึ้น) → suffix ที่คาด = (วันที่เก็บ +1)
    if(p.length===3){ allowYM[p[0]+'-'+p[1]]=true;
      var fn=new Date(+p[0], +p[1]-1, +p[2]+1);
      haveSuf[''+fn.getFullYear()+(fn.getMonth()+1)+fn.getDate()]=true; }
  });
  // อนุญาตเฉพาะเดือนที่ POS ดูแลอยู่ (มีใน pos_daily) + เดือนปัจจุบัน — ไม่แตะเดือนที่ปลดไปใช้ Excel (เช่น June)
  var now=new Date(); allowYM[now.getFullYear()+'-'+('0'+(now.getMonth()+1)).slice(-2)]=true;
  var allowSuf={};
  Object.keys(allowYM).forEach(function(ym){ var a=ym.split('-'),y=parseInt(a[0],10),mo=parseInt(a[1],10);
    for(var dd2=1;dd2<=31;dd2++) allowSuf[''+y+mo+dd2]=true; });
  var sufs=Object.keys(sale).filter(function(k){return pay[k];}).sort().reverse(); // ใหม่ก่อน
  var added=0, ocrDone=0;
  for(var i=0;i<sufs.length && added<12;i++){       // จำกัด 12 วัน/รอบ (3 OCR/วัน) กัน rate limit
    if(!allowSuf[sufs[i]] || haveSuf[sufs[i]]) continue;   // ★ ข้ามเดือน Excel + วันที่เก็บแล้ว → ไม่ OCR (ประหยัดโควตา + ไม่ทับ June)
    var st,pt,bt,dd;
    try{
      st=pdfToText_(sale[sufs[i]].copyBlob()); ocrDone++;
      dd=dailyDate_(st);
      var okM = dd && allowYM[(dd.key||'').slice(0,7)];   // เดือนของเนื้อหาต้องเป็นเดือนที่ POS ดูแล (กัน June หลุดเข้ามา)
      var ok = okM && !haveFull[dd.key];
      Logger.log('🔎 OCR suf='+sufs[i]+' → วันที่='+(dd?dd.key:'อ่านไม่ออก(null)')+' → '+(ok?'เก็บ ✅':(!dd?'ข้าม':(!okM?'ข้าม(เดือน Excel)':'ข้าม(มีแล้ว)'))));
      if(!ok) continue;
      pt=pdfToText_(pay[sufs[i]].copyBlob());
      bt=bal[sufs[i]]?pdfToText_(bal[sufs[i]].copyBlob()):'';
    }catch(e){ Logger.log('⏳ หยุดที่ suffix '+sufs[i]+' — error จริง: '+(e&&e.message?e.message:e)); break; }
    var pm=bt?parseBalance_(bt):{}, zn=bt?parseBalanceZones_(bt):{};
    var bills=0, credit=[]; try{ if(cust[sufs[i]]){ var ct=pdfToText_(cust[sufs[i]].copyBlob()); bills=parseBills_(ct); credit=parseCustomerCredit_(ct); } }catch(e2){}  // จำนวนบิล + ค้างชำระรายลูกค้า
    daily=daily.filter(function(x){return x.date!==dd.key;});
    daily.push({date:dd.key,period:dd.period,sales:parseSale_(st).cats,expenses:parsePayout_(pt).records,payments:pm,
      pay_total:bt?parseBalanceTotal_(bt):null,
      menu:parseSaleItems_(st),zones:zn,voids:parseVoids_(st),bills:bills,credit:credit});
    haveFull[dd.key]=true; added++; Logger.log('เก็บ '+dd.key);
  }
  saveDaily_(daily); writeMonths_(rebuildMonths_(daily, fetchSlipMap_()));
  Logger.log('✅ backfill เพิ่ม '+added+' วัน | สะสมทั้งหมด '+daily.length+' วัน | ใช้ OCR ไป '+ocrDone+' ครั้ง (ข้ามวันเก่าโดยไม่ OCR แล้ว)');
}

// ===== เติม "ยอดขายแยกโซน" ให้วันเก่า (OCR แค่ BalanceCashDrawer = เบา 1 ไฟล์/วัน) — รันครั้งเดียว =====
function backfillZones(){
  var threads=GmailApp.search('has:attachment filename:pdf newer_than:40d',0,80), bal={};
  threads.forEach(function(t){t.getMessages().forEach(function(msg){msg.getAttachments().forEach(function(at){
    var n=at.getName(), mm=n.match(/_(\d+)\.pdf$/i);
    if(mm && /BalanceCashDrawer/i.test(n) && !bal[mm[1]]) bal[mm[1]]=at;
  });});});
  var daily=loadDaily_(), added=0, sufs=Object.keys(bal).sort().reverse();
  for(var i=0;i<sufs.length && added<20;i++){
    var bt; try{ bt=pdfToText_(bal[sufs[i]].copyBlob()); }catch(e){ Logger.log('⏳ ชน OCR limit หยุดไว้ก่อน — รอ ~5 นาทีแล้วรัน backfillZones ซ้ำ'); break; }
    var dd=dailyDate_(bt); if(!dd) continue;
    var day=null; for(var k=0;k<daily.length;k++) if(daily[k].date===dd.key){day=daily[k];break;}
    if(!day || (day.zones&&Object.keys(day.zones).length)) continue;  // ไม่มีวันนี้ หรือมีโซนแล้ว → ข้าม
    day.zones=parseBalanceZones_(bt); added++; Logger.log('เก็บโซน '+dd.key);
  }
  saveDaily_(daily); writeMonths_(rebuildMonths_(daily, fetchSlipMap_()));
  Logger.log('✅ เพิ่มโซน '+added+' วัน (รันซ้ำได้ถ้าไม่ครบ)');
}

// ===== เติม "ยอดยกเลิก/ลบบิล" ให้วันเก่า (OCR แค่ SaleReport = 1 ไฟล์/วัน) — รันครั้งเดียว =====
function backfillVoids(){
  var threads=GmailApp.search('has:attachment filename:pdf newer_than:40d',0,80), sale={};
  threads.forEach(function(t){t.getMessages().forEach(function(msg){msg.getAttachments().forEach(function(at){
    var n=at.getName(), mm=n.match(/_(\d+)\.pdf$/i);
    if(mm && /SaleReport/i.test(n) && !sale[mm[1]]) sale[mm[1]]=at;
  });});});
  var daily=loadDaily_(), added=0, sufs=Object.keys(sale).sort().reverse();
  for(var i=0;i<sufs.length && added<20;i++){
    var st; try{ st=pdfToText_(sale[sufs[i]].copyBlob()); }catch(e){ Logger.log('⏳ ชน OCR limit หยุดไว้ก่อน — รอ ~5 นาทีแล้วรัน backfillVoids ซ้ำ'); break; }
    var dd=dailyDate_(st); if(!dd) continue;
    var day=null; for(var k=0;k<daily.length;k++) if(daily[k].date===dd.key){day=daily[k];break;}
    if(!day || (day.voids&&Object.keys(day.voids).length)) continue;
    day.voids=parseVoids_(st); added++; Logger.log('เก็บยอดยกเลิก '+dd.key);
  }
  saveDaily_(daily); writeMonths_(rebuildMonths_(daily, fetchSlipMap_()));
  Logger.log('✅ เพิ่มยอดยกเลิก '+added+' วัน (รันซ้ำได้)');
}

// ===== ลบเดือนที่ backfill เผลอเก็บมา เก็บไว้แค่เดือนล่าสุด (เดือนปัจจุบัน) — รันครั้งเดียว =====
function cleanupKeepCurrentMonth(){
  var daily=loadDaily_();
  if(!daily.length){Logger.log('ไม่มีข้อมูลรายวัน');return;}
  var latest=daily.reduce(function(a,b){return b.date>a.date?b:a;}).period; // เดือนของวันที่ล่าสุด
  var kept=daily.filter(function(d){return d.period===latest;});
  var removed={}; daily.forEach(function(d){if(d.period!==latest)removed[d.period]=true;});
  saveDaily_(kept);
  // ลบเดือน POS ที่ไม่เอา ออกจาก saisang_data.json (คงเดือนที่อัปมือไว้)
  var f=getFile_();
  if(f){ var arr=[]; try{arr=JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[];}catch(e){}
    if(!Array.isArray(arr))arr=[];
    f.setContent(JSON.stringify(arr.filter(function(m){return !removed[m.period];}))); }
  writeMonths_(rebuildMonths_(kept, fetchSlipMap_())); // ใส่เดือนปัจจุบันกลับ
  Logger.log('✅ เก็บเฉพาะ '+latest+' | ลบออก: '+(Object.keys(removed).join(', ')||'(ไม่มี)'));
}

// ===== สร้างข้อมูลเดือนใหม่จากที่เก็บไว้ (ไม่ OCR) — รันหลังอัปเดตโค้ด/ใส่ SLIP_API_URL =====
function rebuildNow(){
  var n=writeMonths_(rebuildMonths_(loadDaily_(), fetchSlipMap_()));
  Logger.log('✅ สร้างข้อมูลเดือนใหม่เรียบร้อย ('+n+' เดือนในไฟล์)');
}

// ===== ให้ POS "เลิกคุม" เดือนที่ระบุ (เพื่ออัป Excel เองแล้วไม่โดน POS ทับ) =====
function dropPosMonth_(period){
  var daily=loadDaily_().filter(function(d){return d.period!==period;});  // เอาวันของเดือนนี้ออกจาก pos_daily.json
  saveDaily_(daily);
  var f=getFile_(), arr=[];
  if(f){try{arr=JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[];}catch(e){}}
  var before=arr.length; arr=arr.filter(function(m){return m.period!==period;});  // เอาเดือนนี้ออกจาก saisang_data.json (รอ Excel อัปใหม่)
  if(f) f.setContent(JSON.stringify(arr));
  Logger.log('✅ '+period+': POS เลิกคุมแล้ว (pos_daily เหลือ '+daily.length+' วัน · saisang_data เหลือ '+arr.length+' เดือน · ลบทิ้ง '+(before-arr.length)+')');
  Logger.log('👉 ไปที่ dashboard → อัปไฟล์ Excel เดือน '+period+' ใหม่ได้เลย · POS จะไม่ทับอีก');
}
// 👉 รันตัวนี้: ให้ "มิถุนายน 2569" ใช้ Excel (POS เลิกคุม)
function juneUseExcel(){ dropPosMonth_('มิถุนายน 2569'); }

// ===== พยากรณ์กระแสเงินสดเดือนถัดไป + จุดควรลดต้นทุน =====
function forecastCashflow(){
  var f=getFile_(), months=[]; if(f){try{months=JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[];}catch(e){}}
  if(!months.length){ Logger.log('ไม่มีข้อมูลเดือน'); return; }
  function ord(p){ var a=(p||'').split(' '); return (parseInt(a[1],10)||0)*12 + THAI_MONTHS.indexOf(a[0]); }
  months.sort(function(x,y){return ord(x.period)-ord(y.period);});
  // ตัดเดือนปัจจุบัน (ยังไม่จบ = ไม่เต็มเดือน) ออกจากการคำนวณเทรนด์
  var now=new Date(), curP=THAI_MONTHS[now.getMonth()]+' '+(now.getFullYear()+543);
  var full=months.filter(function(m){return m.period!==curP && (m.total_sales||0)>0;});
  if(full.length<2){ Logger.log('ข้อมูลเดือนเต็มยังน้อยเกินไป (มี '+full.length+' เดือน) — เก็บเพิ่มก่อน'); return; }
  var win=full.slice(-Math.min(4,full.length));   // ใช้ 4 เดือนเต็มล่าสุด
  var avgS=_avg_(win.map(function(m){return m.total_sales||0;}));
  var avgE=_avg_(win.map(function(m){return m.total_expenses||0;}));
  var trend=win.length>1?((win[win.length-1].total_sales-win[0].total_sales)/(win[0].total_sales||1)*100):0;
  var fSales=avgS, fExp=avgE, fCash=fSales-fExp;
  Logger.log('🔮 พยากรณ์เดือนถัดไป (เฉลี่ยจาก '+win.length+' เดือนเต็มล่าสุด: '+win.map(function(m){return m.period;}).join(', ')+')');
  Logger.log('  📈 ยอดขายคาด: ฿'+fmtT_(fSales)+' (แนวโน้มช่วงนี้ '+(trend>=0?'+':'')+trend.toFixed(0)+'%)');
  Logger.log('  💸 ค่าใช้จ่ายคาด: ฿'+fmtT_(fExp)+' (cost ratio ~'+(fSales>0?(fExp/fSales*100).toFixed(0):0)+'%)');
  Logger.log('  💵 กระแสเงินสดสุทธิคาด: '+(fCash>=0?'+':'-')+'฿'+fmtT_(Math.abs(fCash))+(fCash<0?'  ⚠️ ติดลบ!':' ✅'));
  // รวมค่าใช้จ่ายรายหมวด (เฉลี่ยจากหน้าต่างเดียวกัน) → จัดอันดับหาจุดลดต้นทุน
  var cat={}; win.forEach(function(m){ (m.expense_categories||[]).forEach(function(c){ cat[c.category]=(cat[c.category]||0)+c.amount; }); });
  var rows=Object.keys(cat).map(function(k){return {c:k, avg:cat[k]/win.length};}).sort(function(a,b){return b.avg-a.avg;});
  Logger.log('─────────────');
  Logger.log('💡 จุดที่ควรพิจารณาลดต้นทุน (เฉลี่ย/เดือน · % ของยอดขาย):');
  rows.slice(0,7).forEach(function(r,i){
    var pct=fSales>0?r.avg/fSales*100:0, tip=_costTip_(r.c,pct);
    Logger.log('  '+(i+1)+'. '+r.c+' → ฿'+fmtT_(r.avg)+'/เดือน ('+pct.toFixed(1)+'%)'+(tip?' — '+tip:''));
  });
}
function _costTip_(name,pct){
  if(/วัตถุดิบ|ของสด|อาหาร/.test(name)) return pct>38?'สูง! เจรจาซัพพลายเออร์/ลดของเสีย/เช็กสต๊อก':'คุมได้ดี';
  if(/เงินเดือน|พนักงาน|พนง|แรงงาน|ค่าจ้าง/.test(name)) return pct>30?'สูง! จัดกะตามชั่วโมงพีค ลดคนวันเงียบ':'โอเค';
  if(/ค่าเช่า|เช่า/.test(name)) return 'คงที่ ลดยาก — โฟกัสเพิ่มยอดต่อ ตร.ม.';
  if(/ไฟ|น้ำ|ไฟฟ้า|ประปา|utility/i.test(name)) return 'เช็กแอร์/ตู้แช่/หลอดไฟ ประหยัดพลังงาน';
  if(/การตลาด|โฆษณา|marketing|ยิงแอด/i.test(name)) return 'วัด ROI ต่อแคมเปญ ตัดตัวที่ไม่คุ้ม';
  if(/สุรา|เหล้า|เบียร์|เครื่องดื่ม/.test(name)) return 'ต้นทุนบาร์ — คุมการริน/ของแถม/ของหาย';
  return pct>10?'ก้อนใหญ่ ควรลงรายละเอียดว่าจ่ายอะไรบ้าง':'';
}

// ===== ติดตามกำไรเครื่องดื่มรายเดือน (เป้า ≥60%) + โอกาสถ้าถึงเป้า =====
function beverageWatch(){
  var f=getFile_(), months=[]; if(f){try{months=JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[];}catch(e){}}
  if(!months.length){ Logger.log('ไม่มีข้อมูลเดือน'); return; }
  function ord(p){ var a=(p||'').split(' '); return (parseInt(a[1],10)||0)*12 + THAI_MONTHS.indexOf(a[0]); }
  months.sort(function(x,y){return ord(x.period)-ord(y.period);});
  function bev(m){ return {
    s:(m.sales_categories||[]).filter(function(c){return /เครื่องดื่ม/.test(c.category);}).reduce(function(a,c){return a+c.amount;},0),
    c:(m.expense_categories||[]).filter(function(c){return /เครื่องดื่ม/.test(c.category);}).reduce(function(a,c){return a+c.amount;},0) }; }
  var TARGET=60, last=null;
  Logger.log('🍺 กำไรเครื่องดื่มรายเดือน (เป้า ≥'+TARGET+'%)'); Logger.log('─────────────');
  months.forEach(function(m){ var b=bev(m); if(b.s<=0) return;
    var mg=(b.s-b.c)/b.s*100, flag=mg>=TARGET?'✅':(mg>=50?'⚠️':'🔴');
    var line='  '+flag+' '+m.period+' → กำไร '+mg.toFixed(0)+'%  (ขาย ฿'+fmtT_(b.s)+' · ทุน ฿'+fmtT_(b.c)+')';
    if(last!==null) line+='  '+(mg>=last?'▲+':'▼')+(mg-last).toFixed(0)+'%';
    Logger.log(line); last=mg;
  });
  for(var i=months.length-1;i>=0;i--){ var b=bev(months[i]); if(b.s<=0) continue;
    var mg=(b.s-b.c)/b.s*100, gap=(TARGET/100*b.s)-(b.s-b.c);
    Logger.log('─────────────'); Logger.log('📌 เดือนล่าสุด ('+months[i].period+'): กำไรเครื่องดื่ม '+mg.toFixed(0)+'%');
    Logger.log(mg<TARGET?('   💰 ถ้าดันถึงเป้า '+TARGET+'% = ได้เพิ่ม ฿'+fmtT_(gap)+'/เดือน'):'   ✅ ถึงเป้าแล้ว!');
    break;
  }
}

// ===== 🍺 ขายเครื่องดื่ม "กี่ขวด" ต่อเดือน/ต่อวัน — ใช้ตั้งยอดสั่งของ (ไม่กิน OCR) =====
// ทำไมต้องมี (17/09/2569): เจ้าของถามว่า "ใบสั่งของ 18/9 สั่งพอดีไหม" แล้วตอบไม่ได้ —
//   ข้อมูลที่เข้าระบบมีแต่ "ยอดเงิน" (สด/โอน/บัตร) ไม่มีว่าสิงห์ขายไปกี่ขวด
//   ทั้งที่ menu_items เก็บ {name, qty, amount} รายเดือนไว้อยู่แล้วตั้งแต่ต้น
//   beverageWatch() ใช้ข้อมูลชุดนี้ดูแค่ "กำไร %" — จำนวนขวดที่ต้องใช้ตัดสินใจสั่งของไม่มีใครเคยดึงมาดู
// สูตรที่ใช้ตั้งยอดสั่ง:  สั่ง = (ขวด/วัน × จำนวนวันถึงรอบหน้า) − ของที่มีอยู่ + เผื่อ
//   ฟังก์ชันนี้ให้ตัวเลข "ขวด/วัน" ที่เป็นก้อนซ้ายของสูตร (ของที่มีอยู่มาจากใบยอดคงเหลือ)
// ⚠️ กติกาของโปรเจกต์: ห้ามเงียบ — ไม่มีข้อมูลต้องบอกว่าไม่มีและบอกว่าทำไม
//   และห้ามโชว์ 0 แทน "ไม่รู้" (ไม่มีข้อมูลรายวัน → ขวด/วัน เป็น '—' ไม่ใช่ 0)

function _periodOrd_(p){
  var a=(p||'').split(' ');
  return (parseInt(a[1],10)||0)*12 + THAI_MONTHS.indexOf(a[0]);
}

// คืน true ถ้ารายการนี้เป็น "เครื่องดื่มที่ต้องสั่งของ" (เบียร์/เหล้า/โซดา/น้ำ/โซจู/สปาย ฯลฯ)
function _isBevItem_(it){
  var c=(it.category||''), n=(it.name||'');
  if(/สุรา|เหล้า|เบียร์|เครื่องดื่ม|ไวน์|วิสกี้|drink|beverage|liquor|beer/i.test(c)) return true;
  // เผื่อหมวดใน POS ไม่ได้ตั้งชื่อสื่อความ — จับจากชื่อสินค้าจริงของร้าน
  return /ช้าง|สิงห์|ลีโอ|ไฮเนเก|บัดไวเซอร์|ไทเกอร์|มาย|hoegaarden|โฮการ์เดน|จินโร|โซจู|สปาย|ไนท์\s*ฮันเตอร์|โซดา|น้ำแข็ง|น้ำเปล่า|แสงโสม|หงษ์|รีเจนซี่|เบน\s*285|เมอริเดียน|ซิลเวอร์|เมาเทน|เฟอร์นานโด|เจมสัน|เทนโดะ|โซระ|เฮนเนซ/i.test(n);
}

function beverageQty(nMonths){
  var N = nMonths || 3;                                  // ดีฟอลต์ 3 เดือน (เจ้าของขอ 17/09/2569)
  var f=getFile_();
  if(!f){ Logger.log('🔴 ไม่พบไฟล์ '+FILE_NAME+' ใน Drive — ยังไม่มีข้อมูลให้วิเคราะห์ (รัน rebuildNow ก่อน)'); return; }
  var months=[]; try{ months=JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[]; }catch(e){
    Logger.log('🔴 อ่านไฟล์ไม่ได้: '+e); return; }
  if(!months.length){ Logger.log('🔴 ไฟล์ว่าง ไม่มีเดือนเลย'); return; }
  months.sort(function(x,y){ return _periodOrd_(x.period)-_periodOrd_(y.period); });

  // เอาเฉพาะเดือนที่ "มีรายเมนู" — เดือนที่ดึงมาจากใบสรุปเดือนจะไม่มี menu_items
  var withItems = months.filter(function(m){ return (m.menu_items||[]).length; });
  if(!withItems.length){
    Logger.log('🔴 ทุกเดือนไม่มี menu_items เลย ('+months.length+' เดือน) — ใบที่ดึงมาอาจเป็นใบสรุปเดือน');
    Logger.log('   ใบที่มีรายเมนูคือ "SaleReport / รายงานสรุปยอดขายแยกตามหมวดสินค้า" → ต้องมีใบนั้นในเมล');
    return;
  }
  var use = withItems.slice(-N);
  if(use.length < N) Logger.log('⚠️ ขอ '+N+' เดือน แต่มีรายเมนูแค่ '+use.length+' เดือน → ใช้เท่าที่มี');
  var skipped = months.length - withItems.length;
  if(skipped>0) Logger.log('ℹ️ ข้าม '+skipped+' เดือนที่ไม่มีรายเมนู: '+
    months.filter(function(m){return !(m.menu_items||[]).length;}).map(function(m){return m.period;}).join(', '));

  // จำนวนวันที่ "ขายจริง" ของแต่ละเดือน — ไม่มีข้อมูลรายวัน = เดือนนั้นคิดต่อวันไม่ได้ (ห้ามเดา 30)
  var info = use.map(function(m){
    var d=(m.daily_totals||[]).filter(function(x){ return (x.sales||0)>0; }).length;
    return {period:m.period, days:d, items:{}};
  });
  use.forEach(function(m,i){
    (m.menu_items||[]).filter(_isBevItem_).forEach(function(it){
      var e=info[i].items[it.name]||(info[i].items[it.name]={qty:0,amount:0});
      e.qty+=(it.qty||0); e.amount+=(it.amount||0);
    });
  });
  var noDay = info.filter(function(x){ return !x.days; });
  if(noDay.length) Logger.log('⚠️ เดือนที่ไม่มีข้อมูลรายวัน (คิด "ต่อวัน" ไม่ได้ ไม่เอาเข้าค่าเฉลี่ย): '+
    noDay.map(function(x){return x.period;}).join(', '));

  // รวมทุกชื่อที่เจอในทุกเดือนที่ใช้
  var names={}; info.forEach(function(x){ Object.keys(x.items).forEach(function(n){ names[n]=1; }); });
  var allNames=Object.keys(names);
  if(!allNames.length){
    // ด่านที่คัดของออกต้องบอกว่า "เห็นอะไร" ไม่งั้นแก้ตัวกรองไม่ถูก (บทเรียนฝั่งบอท §3.26)
    var last=use[use.length-1], seen={};
    Logger.log('🔴 กรองไม่เจอเครื่องดื่มเลยใน '+use.map(function(m){return m.period;}).join(', '));
    (last.menu_items||[]).forEach(function(it){ var c=it.category||'(ไม่มีหมวด)'; seen[c]=(seen[c]||0)+1; });
    Logger.log('   หมวดที่มีใน '+last.period+': '+Object.keys(seen).map(function(c){return c+' ('+seen[c]+')';}).join(' · '));
    Logger.log('   → เอาชื่อหมวดข้างบนไปเพิ่มใน _isBevItem_ แล้วรันใหม่');
    return;
  }

  // ค่าเฉลี่ยต่อวัน = ยอดรวม ÷ จำนวนวันรวม — **เฉพาะเดือนที่ "มีรายการนี้อยู่ในใบ" และมีข้อมูลรายวัน**
  // 🪤 เจอตอนรันทดสอบรอบสอง (17/09/2569): ของเดิมนับเดือนที่ "ไม่มีรายการนี้ในใบเลย" เป็น 0 ขวด
  //   แต่ยังเอาจำนวนวันของเดือนนั้นมาหาร → โซดาที่เพิ่งมีในใบเดือน ก.ย. (25.6/วัน)
  //   ได้ค่าเฉลี่ย 3 เดือน = 410/75 = **5.5/วัน ต่ำกว่าจริง 4 เท่า** → สั่งโซดาขาดหนัก
  //   "ไม่มีรายการนี้ในใบ" ≠ "ขายได้ 0" (อาจยังไม่ได้ขายของนี้ / ชื่อเมนูคนละชื่อ)
  // 📌 กติกาเดิมของโปรเจกต์: 0 ≠ ไม่รู้ — เดือนที่ไม่รู้ ต้องไม่ถ่วงค่าเฉลี่ย และต้องโชว์ '–'
  //   พร้อมบอกว่าค่าเฉลี่ยยืนอยู่บนกี่เดือน (n/N) ให้คนตัดสินเองว่าเชื่อได้แค่ไหน
  var rows=allNames.map(function(n){
    var tq=0, ta=0, td=0, per=[], nm=0;
    info.forEach(function(x){
      var e=x.items[n];
      if(e){
        nm++;
        if(x.days){ tq+=e.qty; td+=x.days; }
        ta+=e.amount;
      }
      per.push({period:x.period, has:!!e, rate:(e&&x.days)?e.qty/x.days:null, qty:e?e.qty:0});
    });
    return {name:n, avg: td?tq/td:null, qty:tq, amount:ta, per:per, months:nm};
  });
  rows.sort(function(a,b){ return (b.avg===null?-1:b.avg)-(a.avg===null?-1:a.avg); });

  var totDays=info.reduce(function(a,x){return a+x.days;},0);
  Logger.log('🍺 ขายเครื่องดื่มรายตัว — เฉลี่ยจาก '+use.length+' เดือน ('+
    use.map(function(m){return m.period;}).join(' · ')+') รวม '+totDays+' วันที่มีข้อมูล');
  Logger.log('════════════════════════════════');
  Logger.log('ชื่อ | เฉลี่ย/วัน | ' + info.map(function(x){return x.period.split(' ')[0]+(x.days?('('+x.days+'ว)'):'(ไม่มีรายวัน)');}).join(' | ') + ' | ยอดเงินรวม');
  rows.forEach(function(r){
    var cells=r.per.map(function(p){
      if(!p.has)          return '–';                 // ไม่มีรายการนี้ในใบเดือนนั้น (ไม่ใช่ขายได้ 0)
      if(p.rate===null)   return 'รวม '+p.qty;        // มีรายการ แต่เดือนนั้นไม่มีข้อมูลรายวัน
      return p.rate.toFixed(1);
    });
    var base = r.months<info.length ? ('  ⚠️ ฐานแค่ '+r.months+'/'+info.length+' เดือน') : '';
    Logger.log('  '+r.name+' | '+(r.avg===null?'—':r.avg.toFixed(1))+' | '+cells.join(' | ')+' | ฿'+fmtT_(r.amount)+base);
  });
  Logger.log('════════════════════════════════');
  // 🪤 เจอตอนรันทดสอบ 17/09/2569: เทียบ "ยอดรวมเดือน" ตรงๆ ให้คำตอบกลับด้าน —
  //   ส.ค. สิงห์ 540 ขวด/30 วัน = 18/วัน · ก.ย. 352 ขวด/16 วัน = 22/วัน (ขายเร็วขึ้น 22%)
  //   แต่เลขดิบอ่านว่า "ลดลง 188" → ถ้าเชื่อตามนั้นจะสั่งสิงห์น้อยกว่าที่ควร
  //   เดือนที่ยังไม่จบเทียบกับเดือนเต็มไม่ได้ ทุกช่องในตารางนี้จึงเป็น "ต่อวัน" ทั้งหมด
  Logger.log('📌 ทุกตัวเลขในตารางเป็น "ต่อวัน" — เดือนที่ยังไม่จบเทียบยอดรวมกับเดือนเต็มไม่ได้ (จะอ่านกลับด้าน)');
  Logger.log('📌 \'–\' = เดือนนั้นไม่มีรายการนี้ในใบเลย (ไม่ใช่ขายได้ 0) → ไม่เอามาถ่วงค่าเฉลี่ย');
  Logger.log('   รายการที่ติด ⚠️ ฐานไม่ครบ = ค่าเฉลี่ยยืนบนเดือนน้อย ดูเลขรายเดือนประกอบก่อนสั่ง');
  if(totDays){
    Logger.log('📌 วิธีใช้: ของที่มีอยู่ ÷ (เฉลี่ย/วัน) = พอขายอีกกี่วัน');
    Logger.log('   สั่ง = (เฉลี่ย/วัน × จำนวนวันถึงรอบสั่งหน้า) − ของที่มีอยู่ + เผื่อ');
    Logger.log('   ⚠️ ศุกร์-เสาร์ขายมากกว่าค่าเฉลี่ย → ถ้าของต้องพอข้ามสุดสัปดาห์ ให้คูณเพิ่ม');
    Logger.log('   (รัน profitByWeekday เพื่อดูว่าศุกร์/เสาร์ของร้านนี้มากกว่าค่าเฉลี่ยกี่ %)');
  } else {
    Logger.log('⚠️ ไม่มีเดือนไหนมีข้อมูลรายวันเลย → บอก "ต่อวัน" ไม่ได้ (โชว์ — ไม่ใช่ 0)');
    Logger.log('   รัน backfillPos เติมข้อมูลรายวันก่อน หรือหารจำนวนวันเปิดร้านเองไปก่อน');
  }
  var tq=rows.reduce(function(a,b){return a+(b.qty||0);},0);
  var ta=rows.reduce(function(a,b){return a+(b.amount||0);},0);
  Logger.log('รวมเครื่องดื่ม '+rows.length+' รายการ · '+tq+' หน่วย (เฉพาะเดือนที่มีรายวัน) · ฿'+fmtT_(ta)+' (ทุกเดือนที่ใช้)');
  Logger.log('⚠️ "หน่วย" คือหน่วยที่ POS บันทึก (ขวด/แก้ว/กระป๋อง/เหยือก) ไม่ใช่ลัง — ดูชื่อเมนูประกอบ');
}

// ===== 💵 ราคาเมนู "ที่เก็บเงินได้จริง" ต่อหน่วย — ใช้เป็นฐานตั้งราคาใหม่ (ไม่กิน OCR) =====
// ทำไมต้องมี (01/10/2569): เจ้าของสั่ง "มีราคาเมนูเก่าใช่ไหม เสนอราคาใหม่มาเลย"
//   → ห้อง Code **ไม่มีราคาเมนูเลย** (ไม่อยู่ในรีโป · ไฟล์ saisang_data.json อยู่ Drive อีกบัญชี)
//   แต่ `menu_items` เก็บ {name, qty, amount} ไว้แล้ว → **amount ÷ qty = ราคาต่อหน่วยที่เก็บเงินได้จริง**
// ⚖️ ค่านี้ "ดีกว่าราคาบนป้ายเมนู" สำหรับการตั้งราคา เพราะรวมผลของส่วนลดที่ให้จริงไปแล้ว
//   (ป้ายเขียน 120 แต่เฉลี่ยเก็บได้ 108 = มีส่วนลด/ราคาโปรอยู่ 10%)
// 🔴 ฟังก์ชันนี้ให้ "ราคาเก่า + ปริมาณขาย" เท่านั้น — **ไม่มีต้นทุนต่อเมนู**
//   เสนอราคาใหม่โดยไม่รู้ต้นทุน = เดา · ดูหมายเหตุท้าย log

function menuPriceList(nMonths, topN){
  var N = nMonths || 3, TOP = topN || 60;
  var f = getFile_();
  if(!f){ Logger.log('🔴 ไม่พบไฟล์ '+FILE_NAME+' ใน Drive (รัน rebuildNow ก่อน)'); return; }
  var months=[]; try{ months = JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[]; }
  catch(e){ Logger.log('🔴 อ่านไฟล์ไม่ได้: '+e); return; }
  if(!months.length){ Logger.log('🔴 ไฟล์ว่าง ไม่มีเดือนเลย'); return; }
  months.sort(function(x,y){ return _periodOrd_(x.period)-_periodOrd_(y.period); });

  var withItems = months.filter(function(m){ return (m.menu_items||[]).length; });
  if(!withItems.length){
    Logger.log('🔴 ทุกเดือนไม่มี menu_items ('+months.length+' เดือน) — ใบที่ดึงมาเป็นใบสรุปเดือน');
    Logger.log('   ต้องมีใบ "SaleReport / รายงานสรุปยอดขายแยกตามหมวดสินค้า" ในเมล');
    return;
  }
  var use = withItems.slice(-N);
  if(use.length < N) Logger.log('⚠️ ขอ '+N+' เดือน มีรายเมนูแค่ '+use.length+' เดือน → ใช้เท่าที่มี');

  // รวมทุกเดือนที่ใช้: ชื่อ → {qty, amount, cat, เดือนที่เจอ}
  var agg = {}, grand = 0;
  use.forEach(function(m){
    (m.menu_items||[]).forEach(function(it){
      var k = it.name || '(ไม่มีชื่อ)';
      var e = agg[k] || (agg[k] = {qty:0, amount:0, cat:it.category||'-', months:0, last:null});
      e.qty += (it.qty||0); e.amount += (it.amount||0); e.months++;
      e.last = (it.qty||0) > 0 ? (it.amount||0)/(it.qty||0) : e.last;   // ราคาเดือนล่าสุดที่มีขาย
      grand += (it.amount||0);
    });
  });
  var rows = Object.keys(agg).map(function(k){
    var e = agg[k];
    return {name:k, cat:e.cat, qty:e.qty, amount:e.amount, months:e.months,
            // ไม่มีจำนวนขาย = คิดราคาต่อหน่วยไม่ได้ → null (ห้ามโชว์ 0 แทนไม่รู้)
            unit: e.qty > 0 ? e.amount/e.qty : null, last:e.last};
  }).sort(function(a,b){ return b.amount - a.amount; });

  Logger.log('💵 ราคาต่อหน่วยที่เก็บเงินได้จริง — '+use.length+' เดือน ('+
             use.map(function(m){return m.period;}).join(' · ')+') · ยอดรวม ฿'+fmtT_(grand));
  Logger.log('⚠️ นี่คือราคา "หลังส่วนลด" ที่เก็บได้จริง ไม่ใช่ราคาบนป้ายเมนู');
  Logger.log('════════════════════════════════════════');
  Logger.log('อันดับ | ชื่อเมนู | หมวด | ขาย(หน่วย) | ราคา/หน่วย | ยอดเงิน | %ยอดขาย | สะสม%');
  var cum = 0, shown = 0, c80 = 0;
  rows.forEach(function(r, i){
    var pct = grand > 0 ? r.amount/grand*100 : 0;
    cum += pct;
    if(c80 === 0 && cum >= 80) c80 = i + 1;          // กี่เมนูแรกรวมกันได้ 80% ของยอดขาย
    if(i < TOP){
      shown++;
      Logger.log('  '+(i+1)+'. '+r.name+' | '+r.cat+' | '+r.qty+' | '+
                 (r.unit === null ? '—' : '฿'+r.unit.toFixed(2))+' | ฿'+fmtT_(r.amount)+' | '+
                 pct.toFixed(1)+'% | '+cum.toFixed(1)+'%'+
                 (r.months < use.length ? '  ⚠️ มีขายแค่ '+r.months+'/'+use.length+' เดือน' : ''));
    }
  });
  Logger.log('════════════════════════════════════════');
  if(rows.length > shown) Logger.log('(แสดง '+shown+' จาก '+rows.length+' เมนู — เรียงตามยอดเงิน · ที่เหลือยอดน้อยกว่านี้)');
  if(c80) Logger.log('📌 เมนู '+c80+' อันดับแรก = 80% ของยอดขายทั้งหมด → ขยับราคาตรงนี้เท่านั้นที่มีผลจริง');
  Logger.log('📌 ส่งทั้งก้อนนี้ให้ห้อง Code เพื่อวิเคราะห์ตั้งราคาใหม่');
  Logger.log('🔴 ยังขาดอีกอย่างเดียวคือ "ต้นทุนต่อเมนู" — ไม่มีในข้อมูลชุดนี้');
  Logger.log('   เสนอราคาใหม่โดยไม่รู้ต้นทุน = เดา · ให้ต้นทุนเฉพาะเมนูใน 80% แรกก็พอ');
  Logger.log('   (ภาพรวมกำไรเครื่องดื่มรายเดือนดูได้จาก beverageWatch — แต่เป็นระดับหมวด ไม่ใช่รายเมนู)');
}

// ===== เติม "จำนวนบิล" ให้วันที่เก็บไว้แล้ว (OCR เฉพาะรายงานลูกค้า) — รันครั้งเดียว รันซ้ำได้ =====
function backfillBills(){
  var threads=GmailApp.search('has:attachment filename:pdf newer_than:40d',0,80), cust={};
  threads.forEach(function(t){t.getMessages().forEach(function(msg){msg.getAttachments().forEach(function(at){
    var n=at.getName(), mm=n.match(/_(\d+)\.pdf$/i); if(!mm) return;
    if(/SalesSummaryReportByCustomer|แยกตามลูกค้า/i.test(n)&&!cust[mm[1]]) cust[mm[1]]=at;
  });});});
  var daily=loadDaily_(), added=0, ocr=0;
  for(var i=0;i<daily.length && ocr<15;i++){ var d=daily[i];
    if(d.bills) continue;                                   // มีแล้วข้าม
    var p=(d.date||'').split('-'); if(p.length<3) continue;
    var fn=new Date(+p[0],+p[1]-1,+p[2]+1), suf=''+fn.getFullYear()+(fn.getMonth()+1)+fn.getDate();  // ชื่อไฟล์ = วัน +1
    if(!cust[suf]) continue;
    try{ d.bills=parseBills_(pdfToText_(cust[suf].copyBlob())); ocr++; if(d.bills)added++; }
    catch(e){ Logger.log('⏳ ชน rate limit หยุดไว้ (เติมได้ '+added+' วัน) — พักแล้วรันซ้ำได้'); break; }
  }
  saveDaily_(daily); writeMonths_(rebuildMonths_(daily, fetchSlipMap_()));
  Logger.log('✅ เติมจำนวนบิล: '+added+' วัน | ใช้ OCR '+ocr+' ครั้ง (รันซ้ำได้ถ้ายังไม่ครบ)');
}

// ===== กำไร/ขาดทุน เฉลี่ยต่อวัน แยกตามวันในสัปดาห์ (+ยอดต่อบิล) =====
function profitByWeekday(){
  var daily=loadDaily_(); if(!daily.length){ Logger.log('ไม่มีข้อมูลรายวัน'); return; }
  var WD=['อาทิตย์','จันทร์','อังคาร','พุธ','พฤหัสบดี','ศุกร์','เสาร์'], agg={};
  daily.forEach(function(d){
    var p=(d.date||'').split('-'); if(p.length<3) return;
    var w=new Date(+p[0],+p[1]-1,+p[2]).getDay(), sm=daySum_(d);
    var a=agg[w]||(agg[w]={s:0,e:0,cnt:0,ecnt:0,bills:0,bcnt:0});
    a.s+=sm.sales; a.cnt++;
    if(sm.expKnown){ a.e+=sm.exp; a.ecnt++; }   // ไม่ทราบค่าใช้จ่าย → ไม่เอาเข้าเฉลี่ย (กันกำไรดูดีเกินจริง)
    if(d.bills){ a.bills+=d.bills; a.bcnt++; }
  });
  var rows=[];
  for(var w=0;w<7;w++){ var a=agg[w]; if(!a) continue;
    var hasExp=a.ecnt>0;
    rows.push({name:WD[w], sales:a.s/a.cnt,
      exp: hasExp?a.e/a.ecnt:null, prof: hasExp?((a.s/a.cnt)-(a.e/a.ecnt)):null,
      cnt:a.cnt, ecnt:a.ecnt,
      tik:a.bcnt?(a.s/a.cnt)/(a.bills/a.bcnt):0}); }
  rows.sort(function(x,y){return (x.prof===null?0:x.prof)-(y.prof===null?0:y.prof);});   // ขาดทุนสุดขึ้นก่อน
  Logger.log('📅 กำไร/ขาดทุน เฉลี่ยต่อวัน แยกวันในสัปดาห์ (จาก '+daily.length+' วัน):');
  rows.forEach(function(r){
    if(r.prof===null){
      Logger.log('  ⚪ '+r.name+' → กำไรคำนวณไม่ได้ (ไม่ทราบค่าใช้จ่ายทุกวันของวันนี้ในสัปดาห์ต่างๆ · '+r.cnt+' วัน)');
      return;
    }
    Logger.log('  '+(r.prof>=0?'✅':'🔴')+' '+r.name+' → '+(r.prof>=0?'กำไร +':'ขาดทุน -')+'฿'+fmtT_(Math.abs(r.prof))+'/วัน  (ขาย ฿'+fmtT_(r.sales)+' · จ่าย ฿'+fmtT_(r.exp)+(r.ecnt<r.cnt?' [เฉลี่ยจาก '+r.ecnt+'/'+r.cnt+' วันที่ทราบ]':'')+' · '+r.cnt+' วัน'+(r.tik?' · ยอด/บิล ฿'+fmtT_(r.tik):'')+')');
  });
  var loss=rows.filter(function(r){return r.prof!==null && r.prof<0;});
  Logger.log(loss.length?('💡 วันขาดทุน: '+loss.map(function(r){return r.name;}).join(', ')+' → ลดต้นทุน/พิจารณาปิดคืนเหล่านี้'):'✅ ทุกวันกำไรเฉลี่ยเป็นบวก');
}

// ===== วิเคราะห์ "ต้นทุนแฝง" (เงินรั่ว: ลบบิล+ยกเลิก+คืน+ส่วนลด) แยกตามวันในสัปดาห์ =====
function analyzeWeekday(){
  var daily=loadDaily_();
  if(!daily.length){ Logger.log('ไม่มีข้อมูลรายวัน (ต้องมีเดือนที่ POS ดูแล)'); return; }
  var WD=['อาทิตย์','จันทร์','อังคาร','พุธ','พฤหัสบดี','ศุกร์','เสาร์'], agg={};
  daily.forEach(function(d){
    var p=(d.date||'').split('-'); if(p.length<3) return;
    var w=new Date(+p[0],+p[1]-1,+p[2]).getDay();
    var v=d.voids||{}, del=v.deleted||0, can=v.cancelled||0, ret=v.returns||0, dis=v.discount||0, leak=del+can+ret+dis;
    var sales=(d.sales||[]).reduce(function(a,c){return a+(c.amount||0);},0);
    var a=agg[w]||(agg[w]={leak:0,sales:0,cnt:0,del:0,can:0,ret:0,dis:0});
    a.leak+=leak; a.sales+=sales; a.cnt++; a.del+=del; a.can+=can; a.ret+=ret; a.dis+=dis;
  });
  var rows=[];
  for(var w=0;w<7;w++){ var a=agg[w]; if(!a) continue;
    rows.push({name:WD[w], avg:a.leak/a.cnt, pct:a.sales>0?a.leak/a.sales*100:0, cnt:a.cnt,
      del:a.del/a.cnt, can:a.can/a.cnt, dis:a.dis/a.cnt}); }
  rows.sort(function(x,y){return y.avg-x.avg;});
  Logger.log('📊 ต้นทุนแฝง (เงินรั่ว) เฉลี่ยต่อวัน แยกตามวันในสัปดาห์ — จากข้อมูล '+daily.length+' วัน:');
  rows.forEach(function(r,i){ Logger.log((i+1)+'. '+r.name+' → ฿'+Math.round(r.avg).toLocaleString()+'/วัน ('+r.pct.toFixed(1)+'% ของยอดขาย) · '+r.cnt+' วัน · [ลบบิล ฿'+Math.round(r.del).toLocaleString()+' | ยกเลิก ฿'+Math.round(r.can).toLocaleString()+' | ส่วนลด ฿'+Math.round(r.dis).toLocaleString()+']'); });
  if(rows.length) Logger.log('🔴 สูงสุด = วัน'+rows[0].name+' (฿'+Math.round(rows[0].avg).toLocaleString()+'/วัน · '+rows[0].pct.toFixed(1)+'%)');
}

// ==========================================================================
//  [ใหม่ 17/08/26] กู้ยอดของ "วันที่ระบุ" — ใช้เมื่อรายงานถูกส่งซ้ำภายหลัง
//  ปัญหาที่แก้: importPosReports()/backfillPos() จับไฟล์ด้วย "เลขท้ายชื่อไฟล์" = วันที่พิมพ์
//    เคสจริง: รายงานของ 11 + 12 ส.ค. ถูกส่งใหม่พร้อมกันวันที่ 13 ส.ค.
//    → ไฟล์ทั้งสองวันลงท้าย _2026813.pdf เหมือนกัน → คีย์ชนกัน ตัวหนึ่งถูกทับ
//    → วันที่ 11 ไม่เคยถูก import และ backfillPos ก็หาไม่เจอ (มองแต่ชื่อไฟล์)
//  ตัวนี้เลือกอีเมลจาก "วันที่ในหัวเรื่อง" (รองรับทั้ง พ.ศ. 2569 และ ค.ศ. 2026)
//  แล้วอ่านวันที่จริงจากเนื้อหา PDF ยืนยันอีกชั้น
//  วิธีใช้: แก้วันที่ในบรรทัดล่างสุดของบล็อกนี้ แล้วรัน importPosByDate
// ==========================================================================

// ดึงวันที่จากหัวเรื่องอีเมล "รายงานยอดขายวันSYS4 11/08/2569" -> '2026-08-11'
function _subjDateIso_(subject){
  var m=String(subject||'').match(/(\d{1,2})\/(\d{1,2})\/(\d{4})/);
  if(!m) return null;
  var d=parseInt(m[1],10), mo=parseInt(m[2],10), y=parseInt(m[3],10);
  if(y>=2500) y-=543;                       // พ.ศ. -> ค.ศ.
  if(!(mo>=1&&mo<=12&&d>=1&&d<=31)) return null;
  return y+'-'+('0'+mo).slice(-2)+'-'+('0'+d).slice(-2);
}

// วันที่จากชื่อไฟล์แนบ (…_260726_1234.pdf) — ใช้ตอนหัวเรื่องไม่มีวันที่/วันที่ไม่ตรง
// ลอง yymmdd ก่อน แล้วค่อย ddmmyy · ตัวไหนแปลออกมาเป็นวันจริงในช่วงปีที่ใช้งานเท่านั้นจึงรับ
function _fileDateIso_(name){
  var m=String(name||'').match(/(\d{6})_\d{4,6}\.pdf$/i);
  if(!m) return null;
  var t=m[1], cand=[[t.slice(0,2),t.slice(2,4),t.slice(4,6)],   // yy mm dd
                    [t.slice(4,6),t.slice(2,4),t.slice(0,2)]];  // (ddmmyy อ่านกลับ) yy mm dd
  for(var i=0;i<cand.length;i++){
    var y=2000+parseInt(cand[i][0],10), mo=parseInt(cand[i][1],10), d=parseInt(cand[i][2],10);
    if(y<2025||y>2030) continue;
    if(mo<1||mo>12||d<1||d>31) continue;
    return y+'-'+('0'+mo).slice(-2)+'-'+('0'+d).slice(-2);
  }
  return null;
}

// เมลรายงานของวันนั้น — เงื่อนไขบังคับคือ "ต้องมีไฟล์ SaleReport" ไม่ใช่แค่วันที่ตรง
// (เคสจริง 19/08/26: 31/07 ไปเจอ 'Grab: Receipt/Tax Invoice … Date 31/07/2026' แล้วหยุดหาเลย)
// เลื่อนวันแบบ ISO (yyyy-mm-dd) — ใช้ UTC กันปัญหาข้ามเขตเวลา/DST
function _shiftIso_(iso, days){
  var p=String(iso).split('-');
  var t=Date.UTC(+p[0], +p[1]-1, +p[2]) + days*86400000, d=new Date(t);
  return d.getUTCFullYear()+'-'+('0'+(d.getUTCMonth()+1)).slice(-2)+'-'+('0'+d.getUTCDate()).slice(-2);
}

var _POS_MSG_CACHE_=null, _POS_ALT_CACHE_=null, _POS_CACHE_KEY_=null;

// ช่วงวันที่จะค้นเมล — คิดจาก 'วันที่ขอกู้' ไม่ใช่ 'กี่วันย้อนหลังจากวันนี้'
// เผื่อหน้า 3 วัน/หลัง 5 วัน เพราะเมลของวัน D เข้ามาวัน D+1 และคน export ย้อนหลังทีหลังได้
// 🪤 เคสจริง 05/10/2569: เจ้าของบอก "เดือนที่แล้วเมลเข้าไม่ครบ ตอนนี้ส่งย้อนหลังมาครบแล้ว"
//   กรอบค้นเดิมคือ (วันแรก−3) ถึง (วันสุดท้าย+5) ซึ่งเป็น **วันที่เมลเข้า** ไม่ใช่วันที่ของรายงาน
//   → เมลที่ถูกส่งย้อนหลังทีหลัง (เช่น กู้ ก.ย. แต่เมลเพิ่งมาถึง 5 ต.ค.) **อยู่นอกกรอบ**
//   รันไปก็ขึ้น '❌ ไม่พบเมลรายงาน POS' ทั้งที่เมลอยู่ในกล่องแล้ว = อ่านแล้วเข้าใจผิดว่าเมลยังไม่มา
//   (ตระกูลเดียวกับกับดัก newer_than:90d ตอนกู้พฤษภาคม — กรอบค้นแคบเกินจนของที่มีอยู่หาไม่เจอ)
// 📌 "เมลมาถึงเมื่อไหร่" คาดเดาไม่ได้ จึงต้องยืดท้ายกรอบถึง 'พรุ่งนี้' เสมอ
//   (Gmail before: ไม่รวมวันนั้น → ต้องใช้พรุ่งนี้ ไม่งั้นเมลที่เข้าวันนี้จะหลุด)
function _gmailWindow_(isos){
  var s=isos.slice().sort();
  var a=_shiftIso_(s[0],-3), b=_shiftIso_(s[s.length-1],5);
  var tomorrow=_shiftIso_(Utilities.formatDate(new Date(),'GMT+7','yyyy-MM-dd'), 1);
  if(b < tomorrow) b = tomorrow;        // เผื่อเมลส่งย้อนหลัง/มาถึงช้ากว่าวันที่ในรายงาน
  return {q:'has:attachment filename:pdf after:'+a.replace(/-/g,'/')+' before:'+b.replace(/-/g,'/'),
          key:a+'~'+b};
}

function _scanPosMsg_(msg){
  var hasSale=false, fileIso=null;
  msg.getAttachments().forEach(function(a){
    var n=a.getName(); if(!/\.pdf$/i.test(n)) return;
    if(/SaleReport/i.test(n)) hasSale=true;
    var fi=_fileDateIso_(n); if(fi&&!fileIso) fileIso=fi;
  });
  if(!hasSale) return;                 // ไม่มีใบขาย = ไม่ใช่เมลรายงาน POS (กันไปเจอใบเสร็จ Grab)
  var sIso=_subjDateIso_(msg.getSubject());
  // หัวเรื่องบอก "วันไหน" ขึ้นกับว่าใครส่ง:
  //   • ระบบส่งเองตอนตี 1 → หัวเรื่อง = วันที่ส่ง = วันทำการ + 1
  //     (หลักฐาน 19/08/26: หัวเรื่อง 31/07 ส่ง 31/07 01:29 แต่เนื้อในเป็นของ 30/07)
  //   • คน export ย้อนหลัง → หัวเรื่อง = วันทำการตรงๆ (11/08 ส่ง 13/08 21:34)
  // แยกด้วย "ส่งวันเดียวกับหัวเรื่อง และก่อน 8 โมงเช้า" = เมลกลางคืนของระบบ
  var bizIso=sIso, how='หัวเรื่อง';
  if(sIso){
    var aIso=Utilities.formatDate(msg.getDate(),'GMT+7','yyyy-MM-dd');
    var aHr=parseInt(Utilities.formatDate(msg.getDate(),'GMT+7','H'),10);
    if(aIso===sIso && aHr<8){ bizIso=_shiftIso_(sIso,-1); how='เมลกลางคืน (หัวเรื่อง−1วัน)'; }
  }
  if(bizIso && !_POS_MSG_CACHE_[bizIso]) _POS_MSG_CACHE_[bizIso]={msg:msg, how:how};
  // ตัวสำรอง เผื่อกฎข้างบนเดาพลาด — ใช้ต่อเมื่อหาแบบหลักไม่เจอ
  if(sIso && sIso!==bizIso && !_POS_ALT_CACHE_[sIso])   _POS_ALT_CACHE_[sIso]={msg:msg, how:'หัวเรื่องตรง (สำรอง)'};
  if(fileIso && !_POS_MSG_CACHE_[fileIso] && !_POS_ALT_CACHE_[fileIso]) _POS_ALT_CACHE_[fileIso]={msg:msg, how:'ชื่อไฟล์แนบ'};
}

// batch = ลิสต์วันที่ทั้งรอบ (ถ้ามี) → สแกนเมลครั้งเดียวครอบทุกวัน · ไม่ส่งมาก็ใช้ช่วงรอบๆ iso วันเดียว
//
// 🪤 เคสจริง 14/09/26: พฤษภาคม 2569 หายทั้งเดือน เจ้าของยืนยันว่า "เมลยังอยู่ ไปกู้มาได้เลย"
//    แต่ของเดิมค้น 'newer_than:90d' = ย้อนได้แค่ ~16 มิ.ย. → **พฤษภาคมอยู่นอกกรอบทั้งเดือน**
//    รันไปก็ขึ้น 'ไม่พบเมลรายงาน POS' ทั้งที่เมลอยู่ครบ = อ่านแล้วเข้าใจผิดว่าเมลหาย
//    และ ',0,150' ตัดที่ 150 เธรด โดย Gmail คืน 'ใหม่สุดก่อน' → เดือนเก่าสุด (ตัวที่กำลังจะกู้พอดี)
//    คือตัวที่ถูกตัดทิ้งเงียบๆ · ยิ่งกู้ย้อนไกล ยิ่งไม่มีทางเจอ
function _findPosMsg_(iso, batch){
  var w=_gmailWindow_((batch&&batch.length)?batch:[iso]);
  if(_POS_CACHE_KEY_!==w.key){              // สแกนครั้งเดียวต่อช่วง ใช้ได้ทุกวันที่ในรอบเดียวกัน
    _POS_CACHE_KEY_=w.key; _POS_MSG_CACHE_={}; _POS_ALT_CACHE_={};
    var start=0, page, guard=0;
    do {                                    // ไล่ทีละหน้าจนหมด ไม่ตัดกลางคัน
      page=GmailApp.search(w.q, start, 100);
      page.forEach(function(t){ t.getMessages().forEach(_scanPosMsg_); });
      start+=page.length;
    } while(page.length===100 && ++guard<20);
    Logger.log('📬 ค้นเมลช่วง '+w.key+' → เจอเมลรายงาน POS '+Object.keys(_POS_MSG_CACHE_).length+' วัน'+
               (guard>=20?'  ⚠️ ชนเพดาน 2,000 เธรด — ซอยช่วงให้แคบลง':''));
  }
  return _POS_MSG_CACHE_[iso]||_POS_ALT_CACHE_[iso]||null;
}

function _importPosOneDate_(iso, batch){
  var found=_findPosMsg_(iso, batch);
  if(!found){ Logger.log('❌ ไม่พบเมลรายงาน POS ของ '+iso+' (หาแล้วทั้งหัวเรื่องและชื่อไฟล์แนบ ในช่วงวันที่ค้น)'); return; }
  var hit=found.msg;
  Logger.log('📧 ใช้อีเมล: "'+hit.getSubject()+'"  (เข้ามา '+hit.getDate()+' · จับคู่จาก'+found.how+')');
  var att={};
  hit.getAttachments().forEach(function(a){ var n=a.getName();
    if(!/\.pdf$/i.test(n)) return;
    if(/SaleReport/i.test(n)) att.sale=att.sale||a;
    else if(/PayoutReport/i.test(n)) att.pay=att.pay||a;
    else if(/BalanceCashDrawer/i.test(n)) att.bal=att.bal||a;
    else if(/SalesSummaryReportByCustomer|แยกตามลูกค้า/i.test(n)) att.cust=att.cust||a;
  });
  if(!att.sale){ Logger.log('❌ อีเมลนี้ไม่มีไฟล์ SaleReport — กู้ไม่ได้'); return; }
  var st=pdfToText_(att.sale.copyBlob());
  var dd=dailyDate_(st);
  // ⛔ เนื้อในเป็นของวันอื่น = หยิบเมลผิดใบ ห้ามบันทึกเด็ดขาด
  // ของเดิม "เชื่อหัวเรื่องไว้ก่อน" → เคสจริง 19/08/26: ใบของ 30/07 ถูกบันทึกทับเป็น 31/07
  // (ยอดจริง 118,449 ของ 31/07 หายไปเป็น 0)
  if(dd && dd.key!==iso){
    Logger.log('❌ ไม่บันทึก — เมลนี้เนื้อในเป็นของวันที่ '+dd.key+' ไม่ใช่ '+iso+
               '\n   👉 ถ้าต้องการวันที่ '+dd.key+' ให้ใส่วันนั้นใน DATES แทน');
    return;
  }
  if(!dd){                                  // อ่านวันที่ในเนื้อไม่ออกจริงๆ → เชื่อวันที่ที่ขอ (มาจากหัวเรื่อง/ชื่อไฟล์)
    Logger.log('⚠️ อ่านวันที่ในเนื้อ PDF ไม่ออก → ใช้ '+iso+' ตามที่ระบุ');
    var p=iso.split('-');
    dd={key:iso, period:THAI_MONTHS[parseInt(p[1],10)-1]+' '+(parseInt(p[0],10)+543)};
  }
  // ใบเสริม (Payout/Balance/ลูกค้า) อ่านไม่ได้ = ต้องไม่ทำให้ทั้งวันพัง
  // เคสจริง 19/08/26: ใบขาย OCR ผ่านแล้ว แต่ใบ Payout ชน rate limit → throw ทิ้งทั้งวัน
  // = เสียโควตา OCR ที่จ่ายไปแล้วฟรีๆ และยอดขายที่อ่านถูกก็ไม่ได้ถูกบันทึก
  var prev=null;
  loadDaily_().forEach(function(x){ if(x.date===dd.key) prev=x; });   // ของเดิมของวันนี้ (ถ้ามี)
  var ocrOpt_=function(att1, label){
    if(!att1) return {text:'', err:''};
    try{
      var tx=pdfToText_(att1.copyBlob());
      if(!String(tx||'').trim()) throw new Error('OCR คืนข้อความว่าง');   // ว่าง = อ่านไม่ออก ไม่ใช่ "ไม่มีรายการ"
      return {text:tx, err:''};
    }
    catch(e){ Logger.log('   ⚠️ อ่าน '+label+' ไม่ได้: '+e); return {text:'', err:String(e)}; }
  };
  var pr=ocrOpt_(att.pay,'PayoutReport'), br=ocrOpt_(att.bal,'BalanceCashDrawer');
  var pt=pr.text, bt=br.text;
  if(DUMP_OCR){ _dumpOcr_('SaleReport', st); _dumpOcr_('BalanceCashDrawer', bt); }
  // รายงานที่ส่งย้อนหลังมัก export เป็น 'ช่วงวันที่' (From 11 To 12) แต่โค้ดนี้ลงเป็นวันเดียว
  // → ยอดวิธีชำระ/โซน/ค่าใช้จ่าย ของทุกวันในช่วงจะถูกยัดรวมเข้าวันเดียว = ตัวเลขเกินจริง
  // ⚠️ เดิม rangeWarn ต่อท้าย log เฉยๆ ไม่เคยกันข้อมูลจริง — ใบ Payout ที่ครอบหลายวันเลยยังถูก
  // ลงเป็นค่าใช้จ่ายของวันเดียวได้ตามปกติ (เคสจริง 30/08–02/09: ใบสัปดาห์ 72,998 ถูกนับซ้ำ 7 วัน)
  // แยก payoutRangeIssue ออกมาเพื่อ 'กัน' ค่าใช้จ่ายจริงๆ ไม่ใช่แค่พิมพ์เตือน — ต้นฉบับเดียวกับ importPosReports()
  var payoutRangeIssue = pt ? _rangeWarn_(pt) : '';
  var rangeWarn = _rangeWarn_(bt) || payoutRangeIssue;
  // บิล/ลูกหนี้ มาจากไฟล์ 'แยกตามลูกค้า' — ของเดิมเป็น catch(e){} เปล่าๆ + ไม่เตือนตอนไฟล์หาย
  // ทำให้ 'บิล 0' แยกไม่ออกว่า (ก) ไม่มีบิลจริง (ข) ไม่มีไฟล์ในเมล (ค) OCR พัง → ต้องบอกให้รู้
  // ocr_fail = ใบที่ "มีไฟล์แต่อ่านไม่สำเร็จ และไม่มีค่าเดิมที่เชื่อได้" → ตัวซ่อมใช้หาวันที่ต้องลองใหม่
  // เคสจริง 2 ธ.ค. 69: 18/11 ชนโควตา OCR → ค่าใช้จ่ายถูกลงเป็น 0 ทั้งที่จริง 55,938.5
  var prevFail=(prev&&prev.ocr_fail)||[], ocrFail=[];
  var bills=0, credit=[], custWarn='';
  if(!att.cust) custWarn='  ⚠️ ไม่มีไฟล์ SalesSummaryReportByCustomer → บิล/ลูกหนี้ = 0 (ไม่ใช่ว่าไม่มีจริง)';
  else{
    var cr=ocrOpt_(att.cust,'SalesSummaryReportByCustomer');
    if(cr.text){ try{ bills=parseBills_(cr.text); credit=parseCustomerCredit_(cr.text); }
                 catch(e){ custWarn='  ⚠️ แกะบิล/ลูกหนี้ไม่ออก ('+e+') → 0'; } }
    else if(prev && prevFail.indexOf('cust')<0 && (prev.bills||(prev.credit||[]).length)){ bills=prev.bills||0; credit=prev.credit||[]; custWarn='  ♻️ อ่านใบลูกค้าไม่ได้ → คงบิล/ลูกหนี้เดิมไว้'; }
    else { bills=null; credit=null; ocrFail.push('cust'); custWarn='  ⚠️ มีใบลูกค้าแต่อ่านไม่สำเร็จ → บิล/ลูกหนี้ = ไม่ทราบ (จะลองใหม่)'; }
  }
  // อ่านไม่ได้ (err) → คงของเดิมไว้ · ไม่มีไฟล์จริงๆ → ว่างตามจริง
  // ค่าเดิมที่เป็น [] เชื่อไม่ได้ (โค้ดเก่าลง [] ตอนอ่านไม่ออก) → ไม่ทราบ (null) ห้ามเป็น 0
  var keepE = [];
  if(pr.err){
    var payKnown = prev && prevFail.indexOf('pay')<0 &&
                   (prev.expenses===null || (Array.isArray(prev.expenses) && prev.expenses.length>0));
    if(payKnown) keepE=prev.expenses; else { keepE=null; ocrFail.push('pay'); }
  }
  if(br.err && !(prev && Object.keys(prev.payments||{}).length)) ocrFail.push('bal');
  var keepP = (br.err && prev) ? prev.payments : {};
  var keepZ = (br.err && prev) ? prev.zones : {};
  // pt มีไฟล์ แต่ครอบมากกว่า 1 วัน → ห้ามใช้ (expenses=null, 'ไม่ทราบ' ไม่ใช่ 'ศูนย์')
  // pt ไม่มีไฟล์เลย → คงของเดิมไว้ (keepE) เหมือนเดิม — คนละสถานการณ์กัน ห้ามปนกัน
  var day={date:dd.key, period:dd.period,
    sales:parseSale_(st).cats, expenses: pt ? (payoutRangeIssue ? null : parsePayout_(pt).records) : keepE,
    payments:bt?parseBalance_(bt):keepP,
    pay_total: bt?parseBalanceTotal_(bt):(prev?prev.pay_total:null),   // ไม่มีใบใหม่ = คงของเดิม (เหมือน keepP)
    menu:parseSaleItems_(st),
    zones:bt?parseBalanceZones_(bt):keepZ, voids:parseVoids_(st), bills:bills, credit:credit};
  if(ocrFail.length) day.ocr_fail=ocrFail;
  var keptWarn=((pr.err&&ocrFail.indexOf('pay')<0?'\n   ♻️ ใบ Payout อ่านไม่ได้ → คงค่าใช้จ่ายเดิมไว้ (ไม่ทับด้วยศูนย์)':'')+
                (br.err&&ocrFail.indexOf('bal')<0?'\n   ♻️ ใบ Balance อ่านไม่ได้ → คงวิธีชำระ/โซนเดิมไว้':'')+
                (payoutRangeIssue?'\n   ⛔ ค่าใช้จ่ายถูกตั้งเป็น "ไม่ทราบ" (ไม่ใช่ 0) — ดูเหตุผลที่ท้าย log':''));
  var totCheck=day.sales.reduce(function(a,c){return a+(c.amount||0);},0);
  // ⛔ อ่านยอดขายไม่ออกเลย (0) แต่ของเดิมมีตัวเลขอยู่ = ทับแล้วข้อมูลหาย ต้องไม่บันทึก
  if(totCheck<=0 && prev && (prev.sales||[]).length){
    Logger.log('❌ ไม่บันทึก — แกะยอดขายจากใบนี้ไม่ได้เลย (0) แต่ของเดิมมีอยู่แล้ว จะทับให้หาย'+
               '\n   👉 รูปแบบใบอาจเปลี่ยน — ตั้ง DUMP_OCR=true แล้วรันซ้ำเพื่อดูข้อความจริง');
    return;
  }
  var daily=loadDaily_().filter(function(x){return x.date!==dd.key;});   // ทับวันเดิมถ้ามี
  daily.push(day); saveDaily_(daily);
  writeMonths_(rebuildMonths_(daily, fetchSlipMap_()));                  // rebuild ให้ dashboard เลย
  var totS=day.sales.reduce(function(a,c){return a+c.amount;},0);
  // day.expenses เป็น null ได้แล้ว (ใบ Payout ครอบหลายวัน) — .reduce บน null พังทันที ต้องเช็คก่อน
  var totE=Array.isArray(day.expenses)?day.expenses.reduce(function(a,c){return a+c.amount;},0):null;
  Logger.log('✅ กู้วันที่ '+dd.key+' ('+dd.period+') สำเร็จ — ยอดขาย '+totS.toLocaleString()+
             ' · ค่าใช้จ่าย '+(totE===null?'ไม่ทราบ':totE.toLocaleString())+' · เมนู '+day.menu.length+' รายการ · บิล '+(bills===null?'ไม่ทราบ':bills)+
             (pr.err?(ocrFail.indexOf('pay')>=0?'  ⚠️ มี PayoutReport แต่อ่านไม่สำเร็จ → ค่าใช้จ่าย = ไม่ทราบ (จะลองใหม่)':''):
              (pt?'':'  ⚠️ ไม่มี PayoutReport ในอีเมลนี้ → ค่าใช้จ่าย = 0'))+
             (br.err?(ocrFail.indexOf('bal')>=0?'  ⚠️ มี BalanceCashDrawer แต่อ่านไม่สำเร็จ → ยังไม่มีวิธีชำระ/โซน (จะลองใหม่)':''):
              (bt?'':'  ⚠️ ไม่มี BalanceCashDrawer → ไม่มีวิธีชำระ/โซน'))+custWarn+_saleWarn_(st, totS)+
             // อ่านไฟล์ได้แต่แกะตัวเลขไม่ออก = เงียบที่สุด ต้องบอก ไม่งั้น dashboard โชว์ว่างโดยไม่มีใครรู้
             (bt&&!Object.keys(day.payments).length?'\n   ⚠️ มี BalanceCashDrawer แต่แกะ "วิธีชำระ" ไม่ออกเลย (รูปแบบรายงานอาจเปลี่ยน) → รัน debugBalanceOcr() ดูข้อความจริง':'')+
             (bt&&!Object.keys(day.zones).length?'\n   ⚠️ มี BalanceCashDrawer แต่แกะ "โซน" ไม่ออกเลย → รัน debugBalanceOcr() ดูข้อความจริง':'')+
             keptWarn+rangeWarn);
  Logger.log('👉 เปิด dashboard เช็คได้เลย (rebuild ให้แล้ว) · ถ้าจะกู้วันอื่นแก้วันที่ใน importPosByDate แล้วรันซ้ำ');
}

// พิมพ์ข้อความ OCR ลง log แบบซอยเป็นท่อน (Logger ตัดข้อความยาวทิ้ง)
function _dumpOcr_(label, text){
  if(!text){ Logger.log('📄 '+label+': (ไม่มีไฟล์)'); return; }
  Logger.log('📄 ===== ข้อความ OCR ของ '+label+' — ยาว '+text.length+' ตัวอักษร =====');
  for(var i=0;i<text.length;i+=3500) Logger.log('['+label+' '+(i/3500+1)+'] '+text.slice(i,i+3500));
}

// ยอดรวมที่ "ใบเขียนไว้เอง" (Real Sale / Grand Total ฯลฯ) — ใช้เป็นตัวจับผิดผลรวมที่แกะจากตารางหมวด
// จุดสำคัญ: ดูเลข "ที่อยู่ติดป้าย" ทั้งข้างหน้าและข้างหลัง จึงไม่ขึ้นกับว่า OCR เรียงคอลัมน์แบบไหน
// → ยังจับผิดได้แม้รูปแบบรายงานเปลี่ยนไปจนตัวอ่านตารางพัง (ซึ่งเป็นเคสที่อันตรายที่สุด)
function _statedTotals_(text){
  // ป้ายที่เป็น 'คู่ ป้าย→ค่า' จริงๆ เท่านั้น — ห้ามใส่ 'Grand Total' เพราะแถวนั้นเป็นตารางหลายคอลัมน์
  // (Grand Total 967.00 104,661.00 ... ) เลขตัวติดป้ายคือ 'จำนวนชิ้น' ไม่ใช่ยอดเงิน
  var LABELS=['Real Sale','Total Received','ยอดขายสุทธิ','ยอดรับสุทธิ'];
  var toks=String(text||'').replace(/[\n\r]+/g,' ').split(/\s+/).filter(function(x){return x!=='';});
  var isNum=function(s){return /^[\d,]+\.\d{2}$/.test(String(s));};
  var out=[];
  LABELS.forEach(function(lb){
    var parts=lb.split(' ');
    for(var i=0;i+parts.length<=toks.length;i++){
      var ok=true;
      for(var k=0;k<parts.length;k++){ if(toks[i+k]!==parts[k]){ ok=false; break; } }
      if(!ok) continue;
      for(var d=0;d<2;d++){                      // เลขถัดจากป้าย (OCR อ่านเป็น 'ป้าย แล้วค่า')
        var v=toks[i+parts.length+d];
        if(isNum(v)){ out.push(num_(v)); break; }
      }
    }
  });
  // ต้องมีอย่างน้อย 2 ป้ายที่ให้ค่า 'ตรงกัน' ถึงจะเชื่อเป็นยอดอ้างอิง
  // ป้ายเดียว/ไม่ตรงกัน = อาจหยิบผิดช่อง → คืนว่าง ดีกว่าเตือนมั่ว (สัญญาณหลอกแย่กว่าไม่เตือน)
  var cnt={}; out.forEach(function(v){ cnt[v]=(cnt[v]||0)+1; });
  return out.filter(function(v){ return cnt[v]>=2; });
}


// เทียบ "ผลรวมที่แกะได้" กับ "ยอดที่พิมพ์ในใบ" — ไม่ตรงเมื่อไหร่ต้องส่งเสียง ห้ามเงียบ
// เคสจริง 11/08/26: แกะได้ 33,370.2 แต่ในใบเขียน 103,636 — ต่ำกว่าจริง ~70,000 โดยไม่มีสัญญาณอะไรเลย
function _saleWarn_(text, parsedTotal){
  var stated=_statedTotals_(text);
  if(!stated.length) return '';                                     // ไม่เจอป้าย = เทียบไม่ได้ ไม่เดา
  if(stated.some(function(v){ return Math.abs(v-parsedTotal)<1; })) return '';
  var uniq=stated.filter(function(v,i,a){return a.indexOf(v)===i;})
                 .map(function(v){return v.toLocaleString();});
  return '\n   🔴 ยอดขายที่แกะได้ ('+parsedTotal.toLocaleString()+') ไม่ตรงกับเลขที่อยู่ข้างป้ายยอดรวมในใบ ('+uniq.join(' / ')+')'+
         '\n      → อย่าเพิ่งเชื่อตัวเลขของวันนี้ เปิดใบจริงเทียบเอง · รูปแบบรายงานอาจเปลี่ยน'+
         '\n      → หาสาเหตุ: ตั้ง DUMP_OCR = true ที่หัวไฟล์ แล้วรันซ้ำ (ไม่กินโควตา OCR เพิ่ม)';
}

// ตรวจว่าใบรายงานครอบ 'หลายคืนทำการ' ไหม — คืนข้อความเตือน หรือ '' ถ้าคืนเดียว
// ⚠️ ห้ามเตือนแค่เพราะ From≠To: ร้านเปิด 08:30 ปิดตี 2 → ใบปกติของ 'คืนเดียว' ก็ข้ามเที่ยงคืนเสมอ
// (From 11 ส.ค. 08:30 → To 12 ส.ค. 02:00) และยอดที่ลงวันที่ 12 คือรายการหลังเที่ยงคืนของคืนวันที่ 11
// ซึ่งนับรวมเข้าวันที่ 11 ถูกต้องแล้ว → เตือนเฉพาะเมื่อห่างกัน 2 วันขึ้นไป (ของจริงหลายคืน)
// ช่วงวันที่ที่พิมพ์บนใบ ('ตั้งแต่ … ถึง …') → {a,b} เป็น ISO · อ่านไม่ออกคืน null (ห้ามเดา)
function _docRange_(text){
  if(!text) return null;
  var pat='[:\\s]*([0-9]{1,2})\\s+('+THAI_MONTHS.join('|')+')\\s+([0-9]{4})';
  var f=text.match(new RegExp('(?:ตั้งแต่|From)'+pat)), t=text.match(new RegExp('(?:ถึง|To)'+pat));
  if(!f||!t) return null;
  var iso=function(m){ var y=parseInt(m[3],10); if(y>=2500) y-=543;
    return y+'-'+('0'+(THAI_MONTHS.indexOf(m[2])+1)).slice(-2)+'-'+('0'+m[1]).slice(-2); };
  return {a:iso(f), b:iso(t)};
}

function _rangeWarn_(text){
  var r=_docRange_(text);
  if(!r) return '';
  var a=r.a, b=r.b;
  var days=Math.round((new Date(b)-new Date(a))/86400000);
  if(days<2) return '';                     // 0 = วันเดียว · 1 = คืนเดียวข้ามเที่ยงคืน (ปกติทั้งคู่)
  return '\n   🔴 ใบนี้ครอบ '+days+' วัน ('+a+' ถึง '+b+') แต่ถูกบันทึกเป็นวันเดียว = '+a+
         '\n      → ยอดวิธีชำระ/โซน/ค่าใช้จ่าย เป็นของทั้งช่วงรวมกัน ไม่ใช่ของวันเดียว **ตัวเลขเกินจริง**'+
         '\n      → ให้ export ใหม่ทีละคืน แล้วส่งเข้าเมล จากนั้นรัน importPosByDate อีกรอบ';
}

// ===== ดูข้อความ OCR จริงของ BalanceCashDrawer วันที่ระบุ =====
// ⚠️ ตัวนี้ยิง OCR ใหม่ = กินโควตา — ปกติให้ใช้ DUMP_OCR = true แทน (ฟรี ใช้ข้อความที่ import อ่านไปแล้ว)
// ใช้ตอน log เตือนว่า 'แกะวิธีชำระ/โซนไม่ออก' — จะได้รู้ว่ารายงานหน้าตาเปลี่ยนไปยังไง
function debugBalanceOcr(){
  var ISO='2026-08-11';   // ← แก้เป็นวันที่ที่มีปัญหา
  var threads=GmailApp.search('has:attachment filename:pdf newer_than:60d',0,100), hit=null;
  threads.forEach(function(t){ t.getMessages().forEach(function(msg){
    if(!hit && _subjDateIso_(msg.getSubject())===ISO && msg.getAttachments().length) hit=msg;
  });});
  if(!hit){ Logger.log('❌ ไม่พบอีเมลของ '+ISO); return; }
  var bal=null;
  hit.getAttachments().forEach(function(a){ if(/BalanceCashDrawer/i.test(a.getName())) bal=bal||a; });
  if(!bal){ Logger.log('❌ อีเมลนี้ไม่มีไฟล์ BalanceCashDrawer'); return; }
  var txt=pdfToText_(bal.copyBlob());
  Logger.log('📄 ข้อความ OCR ของ '+bal.getName()+' (ยาว '+txt.length+' ตัวอักษร) — ก๊อปทั้งหมดส่งให้คนแก้โค้ดดู:');
  for(var i=0;i<txt.length;i+=4000) Logger.log(txt.slice(i,i+4000));   // Logger ตัดข้อความยาว เลยซอยเป็นท่อน
}

// 👉 ตั้ง true แล้วรัน importPosByDate = พิมพ์ข้อความ OCR ที่อ่านได้ลง log ด้วย
// **ไม่กินโควตา OCR เพิ่มเลย** เพราะใช้ข้อความก้อนเดียวกับที่ import ใช้อยู่แล้ว
// (ต่างจาก debugBalanceOcr ที่ยิง OCR ใหม่อีกรอบ) — ใช้ตอนตัวอ่านแกะตัวเลขไม่ออก
var DUMP_OCR = false;

// 👉 ใส่วันที่ที่ต้องการกู้ตรงนี้ — ใส่กี่วันก็ได้ คั่นด้วยจุลภาค แล้วรันฟังก์ชันนี้ครั้งเดียว
// ใช้ OCR ~4 ครั้ง/วัน · ชนลิมิต (⏳) ให้พัก ~5 นาทีแล้วรันซ้ำได้เลย — วันที่กู้สำเร็จแล้วจะถูกทับด้วยข้อมูลเดิม ไม่เสียหาย
// สร้างลิสต์วันที่ทั้งเดือน — ใช้ตอนกู้เดือนที่หายทั้งเดือน จะได้ไม่ต้องพิมพ์ 31 บรรทัดเอง
// ตัวอย่าง:  var DATES = monthDates_('2026-05');
function monthDates_(ym){
  var y=parseInt(ym.slice(0,4),10), mo=parseInt(ym.slice(5,7),10), out=[];
  var last=new Date(y,mo,0).getDate();
  for(var d=1;d<=last;d++){ var k=ym+'-'+('0'+d).slice(-2);
    if(CLOSED_DAYS.indexOf(k)<0) out.push(k); }   // วันร้านหยุดไม่มีใบ ไม่ต้องเสียโควตาไปหา
  return out;
}

function importPosByDate(){
  var DATES = ['2026-08-12'];   // ← เปลี่ยนเป็นวันที่ที่ขาดจริง (ดูจาก checkSaleTotals/debugDaily)
  _RUN_START_MS = Date.now();          // เริ่มจับเวลางบพักรอ rate limit ของรอบนี้
  var done=0, left=[];
  for(var i=0;i<DATES.length;i++){
    var iso=DATES[i];
    if(left.length){ left.push(iso); continue; }          // โควตาหมดแล้ว เก็บชื่อวันที่เหลือไว้บอกเจ้าของ
    Logger.log('───── ' + (i + 1) + '/' + DATES.length + '  กู้วันที่ ' + iso + ' ─────');
    try { _importPosOneDate_(iso, DATES); done++; }
    catch(e){
      Logger.log('❌ ' + iso + ' พัง: ' + e);
      // โควตา OCR หมด = วันที่เหลือก็พังเหมือนกันแน่นอน · ไล่บดต่อ = เสียเวลาจนชนลิมิต 6 นาที
      // แล้ว log ที่สรุปว่า "เหลือวันไหนบ้าง" ก็ไม่ได้พิมพ์ (เคสจริง 19/08/26)
      if(/rate limit|quota/i.test(String(e))) left.push(iso);
    }
  }
  if(left.length){
    Logger.log('\n⛔ OCR หมดโควตาช่วงนี้ — หยุดไว้ก่อน ทำสำเร็จ '+done+' วัน · ยังเหลือ '+left.length+' วัน');
    Logger.log('   👉 พักสัก 1 ชม. (หรือรอข้ามวัน) แล้ววางบรรทัดนี้แทนใน DATES ค่อยรันใหม่:');
    Logger.log("   var DATES = ['"+left.join("','")+"'];");
  } else {
    Logger.log('🏁 จบ ' + DATES.length + ' วัน — เลื่อนอ่าน log ข้างบน หา ✅/❌ ของแต่ละวัน');
  }
}

// ===== เติม "เดือนที่หายทั้งเดือน" ด้วยตัวเลขที่อ่านจากใบ POS มาแล้ว — ไม่ใช้ OCR ไม่ค้นเมล =====
//
// ใช้ตอนมีใบ POS อยู่ในมือ (ไฟล์ PDF/หน้าจอ) แล้วอยากเติมเดือนนั้นให้จบในคลิกเดียว
// เคสจริง 14/09/26: พฤษภาคม 2569 หายทั้งเดือน · เมล POS อยู่ saiyangsoi@gmail.com ซึ่งห้อง Code
//   เข้าไม่ได้ → เจ้าของส่ง PDF 4 ใบมาให้อ่านตรงๆ แล้วกระทบยอดจากในใบ (ไม่ต้อง OCR ใหม่เลย)
//
// ⚖️ ตัวเลขข้างล่างต้อง "กระทบยอดได้จากในใบ" เท่านั้น ห้ามเดา/ห้ามเกลี่ย —
//    ฟิลด์ที่ในใบไม่มีข้อมูลพอ (เช่น แยกภาษีรายหมวด) ให้ "ไม่ใส่" ดีกว่าใส่ค่าที่คิดขึ้นเอง
function addMonthManual(){
  // ── พฤษภาคม 2569 — อ่านจากใบ POS ช่วง 01/05/2569 08:30 → 31/05/2569 02:00 ──
  // กระทบยอดที่ยืนยันแล้ว (เลขในใบเอง ไม่ใช่เลขที่คิดขึ้น):
  //   รวม 2,406,275.54 − ยอดขายจากการชำระหนี้ 30,027.00 = ยอดขายจริง 2,376,248.54 ✔
  //   อาหาร 939,963.61 + เครื่องดื่ม 1,303,751.89 + ภาษี 154,779.48
  //     − ส่วนลด 22,106.25 − ส่วนลดท้ายบิล 140.19 = 2,376,248.54 ✔
  //   ใบค่าใช้จ่าย: ยอดขายรวม 2,376,243.40 − ยอดรวมค่าใช้จ่าย 2,378,204.16 = คงเหลือ −1,960.76 ✔
  //   วิธีชำระ 5 ช่องรวม = 2,406,349.00 ตรงกับยอดในวงเล็บที่ใบพิมพ์กำกับไว้ ✔
  var M = {
    period: 'พฤษภาคม 2569',
    total_sales:    2376243.40,   // 'ยอดขายรวม' จากใบค่าใช้จ่าย (ใบขายได้ 2,376,248.54 ต่างกัน 5.14 = ปัดเศษ)
    total_expenses: 2378204.16,   // 'ยอดรวมค่าใช้จ่าย' — เงินที่จ่ายออกจากลิ้นชักทั้งเดือน
    net_profit:      -1960.76,    // 'คงเหลือ' ตามที่ใบพิมพ์เอง
    payment_methods: [            // 5 ช่องเต็ม — ไม่ใช่แค่ โอน/สด/บัตร (ดู §3.20)
      {method:'Prompay',     amount:2005407.00},
      {method:'เงินสด',      amount: 309065.00},
      {method:'บัตรเครดิต',  amount:  40845.00},
      {method:'ค้างชำระ',    amount:  33919.00},
      {method:'อื่นๆ',       amount:  17113.00}
    ],
    customers: 2936,              // 'ลูกค้า' · ยอดรวม/คน 809.40 × 2,936 ≈ 2,376,398 ✔ ใกล้ยอดขายจริง
    source: 'manual_from_pos_pdf_2026-09-14'
  };

  // ⚠️ จงใจไม่ใส่:
  //   daily_totals / payment_days — ใบสรุปเดือนไม่มีข้อมูลรายวัน (ม.ค.–มิ.ย. ก็ไม่มีอยู่แล้ว)
  //   sales_categories — ในใบมีแต่ยอด 'ไม่รวมภาษี' รายหมวด (อาหาร/เครื่องดื่ม) ไม่มีภาษีแยกรายหมวด
  //     ถ้าใส่ทั้งที่ไม่ครบ ตัวที่เอาไปรวมจะได้ยอดต่ำกว่าจริง 132,533.04 แบบเงียบๆ
  //     (อาหาร 939,963.61 + เครื่องดื่ม 1,303,751.89 = 2,243,715.50 ซึ่งเป็นยอด 'ไม่รวมภาษี'
  //      ต่างจากยอดขายจริง 2,376,248.54 เท่ากับ ภาษี 154,779.48 − ส่วนลด 22,106.25 − ส่วนลดท้ายบิล 140.19)
  //   expense_categories / expense_records — ใบค่าใช้จ่ายมีรายการยิบย่อย 29 หน้า ยังไม่ได้แกะ
  var n = writeMonths_([M]);
  Logger.log('✅ เติม '+M.period+' แล้ว — ยอดขาย '+Math.round(M.total_sales).toLocaleString()+
             '  ค่าใช้จ่าย '+Math.round(M.total_expenses).toLocaleString()+
             '  คงเหลือ '+Math.round(M.net_profit).toLocaleString()+
             '\n   saisang_data.json มี '+n+' เดือนแล้ว · ไม่ได้แตะ pos_daily.json'+
             '\n   ⚠️ ค่าใช้จ่ายก้อนนี้คือ "เงินจ่ายออกจากลิ้นชัก" (รวมค่าของ/ค่าแรง/เก็บออม)'+
             ' ไม่ใช่ค่าใช้จ่ายทางบัญชี — คงเหลือติดลบเล็กน้อยไม่ได้แปลว่าเดือนนั้นขาดทุนจริง'+
             '\n   👉 รัน debugDaily() เช็กซ้ำว่าไม่มีเดือนไหนหายแล้ว');
}

// ===== กู้ "ยอดรวมทั้งเดือน" จากใบสรุปช่วงวันที่ใบเดียว — ใช้ OCR แค่ 1-2 ครั้ง =====
//
// ใช้ตอน "เดือนนั้นหายทั้งเดือน" แต่ไม่ต้องการข้อมูลรายวัน
// เคสจริง 14/09/26: พฤษภาคม 2569 หายทั้งเดือนจาก saisang_data.json (ยอดปีขาด ~2.2 ล้าน)
//   ถ้ากู้รายวันต้อง 31 วัน × ~4 OCR = ~124 ครั้ง ชนโควตาหลายรอบ กินเวลาทั้งวัน
//   แต่ ม.ค.–มิ.ย. ทุกเดือน "ไม่มี daily_totals อยู่แล้ว" — พฤษภาคมจึงต้องการแค่ยอดรวมเดือนเดียว
//   ก็เท่ากับเพื่อนบ้านมันทุกเดือน และยอดรวมทั้งปีหายเพี้ยนทันที
//
// ⚠️ ห้ามเอาใบสรุปเดือนไปใส่ importPosByDate เด็ดขาด — ตัวนั้นบันทึกเป็น "วันเดียว"
//    = บั๊ก §3.12 เป๊ะ (ใบครอบ 1 สัปดาห์ถูกนับเป็นค่าใช้จ่ายวันเดียว ทำกำไรรายสัปดาห์เพี้ยน)
//    ตัวนี้เขียนเฉพาะ saisang_data.json ระดับเดือน และ **ไม่แตะ pos_daily.json** เลย
//
// วิธีใช้: export ใบสรุปจาก POS ช่วง 1–31 ของเดือนนั้น ส่งเข้าเมล แล้วแก้ YM ข้างล่างแล้วกดรัน
function importMonthTotal(){
  var YM = '2026-05';        // ← เดือนที่จะกู้ (YYYY-MM)
  var MAX_TRY = 5;           // เปิดใบมากสุดกี่ใบก่อนยอมแพ้ (คุมโควตา OCR)

  var y=parseInt(YM.slice(0,4),10), mo=parseInt(YM.slice(5,7),10);
  var first=YM+'-01', last=YM+'-'+('0'+new Date(y,mo,0).getDate()).slice(-2);
  Logger.log('🎯 จะกู้ยอดรวมเดือน '+YM+' (ใบต้องครอบ '+first+' ถึง '+last+')');

  // ใบเพิ่ง export ส่งเข้าเมล → หาจากใบใหม่สุดก่อน
  var cands=[];
  GmailApp.search('has:attachment filename:pdf newer_than:30d',0,100).forEach(function(t){
    t.getMessages().forEach(function(msg){
      msg.getAttachments().forEach(function(a){
        if(/SaleReport/i.test(a.getName()) && /\.pdf$/i.test(a.getName()))
          cands.push({msg:msg, att:a, when:msg.getDate()});
      });
    });
  });
  cands.sort(function(p,q){ return q.when-p.when; });          // ใหม่สุดก่อน
  if(!cands.length){ Logger.log('❌ ไม่เจอไฟล์ SaleReport ในเมล 30 วันล่าสุด — ส่งใบเข้าเมลก่อน'); return; }
  Logger.log('📬 เจอใบขาย '+cands.length+' ใบ — จะเปิดทีละใบจากใหม่สุด (มากสุด '+MAX_TRY+' ใบ)');

  var hit=null, tried=0;
  for(var i=0;i<cands.length && tried<MAX_TRY;i++){
    tried++;
    var st;
    try{ st=pdfToText_(cands[i].att.copyBlob()); }
    catch(e){ Logger.log('   ⚠️ ใบที่ '+tried+' เปิดไม่ได้: '+e); continue; }
    var r=_docRange_(st);
    Logger.log('   • ใบที่ '+tried+' ('+cands[i].att.getName()+') ครอบ '+(r?(r.a+' → '+r.b):'อ่านช่วงวันที่ไม่ออก'));
    if(r && r.a===first && r.b===last){ hit={c:cands[i], text:st}; break; }
  }
  // ช่วงวันที่ไม่ตรงเป๊ะ = ไม่ใช่ใบของเดือนนี้ ห้ามบันทึก (บทเรียน 19/08/26: เชื่อหัวเรื่องแล้วทับผิดวัน)
  if(!hit){
    Logger.log('❌ ไม่เจอใบที่ครอบ '+first+' ถึง '+last+' พอดี ใน '+tried+' ใบที่เปิดดู'+
               '\n   👉 export ใหม่ให้ช่วงเป็น 1–'+last.slice(8)+' ของเดือนนั้นพอดี แล้วส่งเข้าเมล แล้วรันซ้ำ');
    return;
  }

  var sale=parseSale_(hit.text);
  var sCats=sale.cats||[];
  var totS=sCats.reduce(function(a,c){return a+(c.amount||0);},0);
  if(totS<=0){ Logger.log('❌ แกะยอดขายจากใบไม่ได้เลย — ไม่บันทึก (0 ไม่ใช่ "ไม่รู้")'); return; }
  Logger.log(_saleWarn_(hit.text, totS) || '   ✅ ยอดที่แกะได้ตรงกับเลขข้างป้ายยอดรวมในใบ');

  // ใบจ่ายเงินของ "ช่วงเดียวกัน" เท่านั้นถึงจะเอามาเป็นค่าใช้จ่ายของเดือนนี้ได้
  var totE=null, eRecs=[];
  hit.c.msg.getAttachments().forEach(function(a){
    if(totE!==null || !/PayoutReport/i.test(a.getName())) return;
    try{
      var pt=pdfToText_(a.copyBlob()), pr=_docRange_(pt);
      if(pr && pr.a===first && pr.b===last){
        eRecs=parsePayout_(pt).records||[];
        totE=eRecs.reduce(function(x,c){return x+(c.amount||0);},0);
        Logger.log('   💸 ใบจ่ายเงินครอบช่วงเดียวกัน → ค่าใช้จ่ายรวม '+Math.round(totE).toLocaleString());
      } else {
        Logger.log('   ⚠️ ใบจ่ายเงินครอบ '+(pr?(pr.a+' → '+pr.b):'?')+' ไม่ตรงเดือนนี้ → ไม่นับค่าใช้จ่าย');
      }
    }catch(e){ Logger.log('   ⚠️ อ่านใบจ่ายเงินไม่ได้: '+e); }
  });

  // ⚖️ ไม่รู้ค่าใช้จ่าย ≠ ค่าใช้จ่าย 0 — ปล่อยฟิลด์ว่างไว้ ห้ามใส่ 0 ให้กราฟอ่านว่า "กำไรเต็ม"
  var rec={period:THAI_MONTHS[mo-1]+' '+(y+543), total_sales:r2_(totS),
           sales_categories:sCats, source:'monthly_export'};
  if(totE!==null){ rec.total_expenses=r2_(totE); rec.net_profit=r2_(totS-totE); rec.expense_records=eRecs; }
  // จงใจไม่ใส่ daily_totals / payment_days — ใบสรุปเดือนไม่มีข้อมูลรายวัน
  // (เท่ากับ ม.ค.–มิ.ย. ที่ไม่มีอยู่แล้ว · ใส่ค่าปลอมลงไปแย่กว่าไม่มี)
  var n=writeMonths_([rec]);
  Logger.log('✅ บันทึก '+rec.period+' แล้ว — ยอดขาย '+Math.round(totS).toLocaleString()+
             (totE!==null?('  ค่าใช้จ่าย '+Math.round(totE).toLocaleString()+'  กำไร '+Math.round(totS-totE).toLocaleString())
                         :'  ค่าใช้จ่าย: ไม่ทราบ (ไม่มีใบจ่ายเงินของช่วงนี้)')+
             '\n   saisang_data.json มี '+n+' เดือนแล้ว · ไม่ได้แตะ pos_daily.json'+
             '\n   👉 รัน debugDaily() เช็กซ้ำว่าเดือนที่หายหมดแล้ว');
}

// ===== ดูว่ามีไฟล์รายงาน POS วันไหนในเมลบ้าง (ไม่ OCR เลย = ไม่กินโควตา) =====
function debugReports(){
  var threads=GmailApp.search('has:attachment filename:pdf newer_than:40d',0,80);
  var sale={},pay={},rows=[];
  threads.forEach(function(t){t.getMessages().forEach(function(msg){
    var md=Utilities.formatDate(msg.getDate(),'GMT+7','MM-dd HH:mm');
    msg.getAttachments().forEach(function(at){
      var n=at.getName(); if(!/\.pdf$/i.test(n)) return;
      var mm=n.match(/_(\d+)\.pdf$/i); if(!mm) return;
      var dm=n.match(/(\d{6})_\d{4,6}\.pdf$/i);
      var type=/SaleReport|ยอดขาย/i.test(n)?'SALE':(/PayoutReport/i.test(n)?'PAY':(/BalanceCashDrawer/i.test(n)?'BAL':'อื่น'));
      if(type==='SALE') sale[mm[1]]=1; if(type==='PAY') pay[mm[1]]=1;
      if(type!=='อื่น') rows.push('  ['+md+'] '+type+' date='+(dm?dm[1]:'?')+' suf='+mm[1]);
    });
  });});
  Logger.log('📄 ไฟล์รายงานในเมล (40 วันล่าสุด):');
  rows.sort().reverse().forEach(function(r){Logger.log(r);});
  var paired=Object.keys(sale).filter(function(k){return pay[k];});
  Logger.log('— มีคู่ SALE+PAY '+paired.length+' ชุด (suffix: '+paired.sort().reverse().join(', ')+')');
}

// วันที่ "ร้านหยุด" — ไม่มีรายงาน POS โดยธรรมชาติ ไม่ใช่ข้อมูลหาย
// มีไว้กัน debugDaily รายงานว่า "ขาด" ซ้ำทุกครั้ง แล้วมีคนไปไล่กู้เปล่าๆ (เสียโควตา OCR ฟรีๆ
// และเคยหลุดไปอยู่ในลิสต์งานค้างจริงมาแล้ว — 29 ก.ค. 2026)
// 👉 ร้านหยุดวันไหนเพิ่ม ใส่เพิ่มตรงนี้ได้เลย
// (เจ้าของยืนยัน 18/08/26: ก.ค. 2026 หยุด 29 กับ 30 → ก.ค. มี 29 วันจาก 31 = ครบถูกต้องแล้ว)
// (เจ้าของยืนยัน 01/12/26: หยุด 26 ต.ค. 2026 วันเดียว · 5 พ.ย. กับ 18 พ.ย. ร้านเปิด แต่ POS ไม่ส่งเมล
//  → สองวันนั้น "ห้าม" ใส่ที่นี่ ต้องให้ POS ส่งรายงานซ้ำ ไม่งั้นยอดวันนั้นหายเงียบ)
var CLOSED_DAYS = ['2026-07-29', '2026-07-30', '2026-10-26'];

// ===== ตรวจสอบว่าเดือนไหนมี "ข้อมูลรายวัน (daily_totals)" — รันแล้วก๊อป log มาดู =====
function _ymOfPeriod_(period){
  // 'กรกฎาคม 2569' → '2026-07' (พ.ศ. ลบ 543) · อ่านไม่ออกคืน '' — ห้ามเดา
  var m=String(period||'').trim().split(/\s+/);
  if(m.length<2) return '';
  var i=THAI_MONTHS.indexOf(m[0]); var y=parseInt(m[1],10);
  if(i<0 || isNaN(y)) return '';
  if(y>2400) y-=543;
  return y+'-'+('0'+(i+1)).slice(-2);
}

// ===== ตรวจสอบว่าเดือนไหนมี "ข้อมูลรายวัน (daily_totals)" — รันแล้วก๊อป log มาดู =====
//
// 🪤 เคสจริง 14/09/26: ของเดิมเช็ค 'วันที่ขาด' เฉพาะ **เดือนล่าสุดเดือนเดียว**
//    เจ้าของเห็น 'กรกฎาคม = 29 วัน' (ควรมี 31) แต่เครื่องมือไม่เคยบอกว่าขาดวันไหน
//    หรือแม้แต่ว่าขาด — เพราะมันมองแค่เดือนกันยายน · เดือนก่อนหน้าไม่เคยถูกตรวจเลย
//    (กรณีนั้นสรุปแล้วคือวันร้านหยุด 2 วันที่อยู่ใน CLOSED_DAYS อยู่แล้ว = ครบ
//     แต่ 'ครบเพราะร้านหยุด' กับ 'ขาดจริง' ต้องอ่านออกจากรายงาน ไม่ใช่มานั่งเดา)
//
// 🪤 และ saisang_data.json ขาด 'พฤษภาคม 2569' หายทั้งเดือน — ของเดิมพิมพ์ทุกเดือนที่ 'มี'
//    เดือนที่ไม่มีจึงไม่มีบรรทัด = มองไม่เห็น (ยอดรวมทั้งปีขาดไป ~2.2 ล้านโดยไม่มีใครรู้)
// คำนวณ "วันที่ขาด" จาก pos_daily.json — **ที่เดียวในระบบ**
// 📌 ทั้งรายงาน (debugDaily) และตัวกู้ (fillMissingDays) ต้องใช้ตัวนี้ร่วมกัน
//   ถ้าแยกกันคำนวณ วันหนึ่งมันจะไม่ตรงกัน แล้วปุ่มกู้จะไปกู้คนละวันกับที่รายงานบอก
// คืน {rows:[{ym, have, miss:[], closed:[], minD}], all:[วันที่ขาดทั้งหมด], first}
function _missingDays_(daily){
  daily = daily || loadDaily_();
  var dates=daily.map(function(d){return d.date||'';}).filter(function(x){return x;}).sort();
  if(!dates.length) return {rows:[], all:[], first:null};
  var firstDate=dates[0], today=new Date();
  var byYm={}; dates.forEach(function(dt){ var k=dt.slice(0,7); (byYm[k]=byYm[k]||{})[dt]=true; });
  var rows=[], all=[];
  Object.keys(byYm).sort().forEach(function(ym){
    var have=byYm[ym], y=parseInt(ym.slice(0,4),10), mo=parseInt(ym.slice(5,7),10);
    var lastDay=new Date(y,mo,0).getDate();
    // รายงาน POS ของวัน D เข้าเมลตอน ~00:3x ของวัน D+1 → 'วันนี้' ยังไม่มีข้อมูลเป็นเรื่องปกติ
    var maxD=(today.getFullYear()===y && (today.getMonth()+1)===mo)?today.getDate()-1:lastDay;
    // เดือนแรกสุดอาจเริ่มเก็บกลางเดือน — วันก่อนวันแรกที่มีข้อมูล ไม่ใช่ 'ขาด' (กันเตือนหลอก)
    var minD=(ym===firstDate.slice(0,7))?parseInt(firstDate.slice(8,10),10):1;
    var miss=[], closed=[];
    for(var d2=minD;d2<=maxD;d2++){ var k=ym+'-'+('0'+d2).slice(-2);
      if(have[k]) continue;
      if(CLOSED_DAYS.indexOf(k)>=0) closed.push(k); else miss.push(k);
    }
    rows.push({ym:ym, have:Object.keys(have).length, miss:miss, closed:closed, minD:minD});
    miss.forEach(function(k){all.push(k);});
  });
  return {rows:rows, all:all, first:firstDate};
}


// ══════════════════════════════════════════════════════════════════════════
//  "วันที่มาไม่ครบ" — คนละโรคกับ "วันที่หายไป"  (§3.46)
//  🪤 QA เจอ 21 ต.ค.: 14/09 มียอดขาย 34,926 แต่ไม่มีวิธีชำระเลยสักช่อง
//     _missingDays_ สร้างรายการ "วันที่มี" จาก d.date เท่านั้น → นับว่า 14/09 'มีแล้ว'
//     → dailyRepair/startFillLoop **ไม่แตะวันนั้นตลอดกาล** เพราะมันหา 'วันที่หายไป'
//     ไม่ได้หา 'วันที่มาไม่ครบ' · ตัวซ่อมมีรูที่ตัวมันเองปิดไม่ได้
//  ⚠️ ไม่นับ expenses=null เป็น 'ไม่ครบ' — นั่นตั้งใจ (ใบ Payout ครอบหลายวัน ใช้ไม่ได้)
//     กู้ใหม่ก็ยัง null เหมือนเดิม = วนเปล่าทุกวันตลอดไป
//  ⚠️ จำกัดจำนวนครั้งที่พยายาม — ถ้าใบ BalanceCashDrawer ของวันนั้นไม่มีในเมลจริงๆ
//     กู้กี่รอบก็ไม่ได้ · ปล่อยให้เตือนทุกเช้าตลอดไป = ไม่มีใครเชื่ออีก (บทเรียน §3.43)
//     เกินโควตาแล้ว → เลิกพยายาม แต่ QA ยังถือรายการไว้เป็น 🟠 ไม่หายไปเงียบๆ
// ══════════════════════════════════════════════════════════════════════════
var NOPAY_TRY_PROP  = 'POS_NOPAY_TRIES';
var NOPAY_MAX_TRIES = 3;

function _nopayTries_(){
  try { return JSON.parse(PropertiesService.getScriptProperties().getProperty(NOPAY_TRY_PROP)||'{}')||{}; }
  catch(e){ return {}; }
}
function _nopaySetTries_(o){
  PropertiesService.getScriptProperties().setProperty(NOPAY_TRY_PROP, JSON.stringify(o||{}));
}

/** คืน {todo:[วันที่ยังควรลองกู้], gaveup:[วันที่ลองครบโควตาแล้วยังไม่ครบ]} */
function _incompleteDays_(daily){
  daily = daily || loadDaily_();
  var tries=_nopayTries_(), todo=[], gaveup=[];
  daily.forEach(function(d){
    var dt=d.date||''; if(!dt) return;
    var sales=(d.sales||[]).reduce(function(a,c){return a+Number(c.amount||0);},0);
    var hasPay=Object.keys(d.payments||{}).length>0;
    var fail=(d.ocr_fail||[]).length>0;            // มีใบแต่อ่านไม่สำเร็จ = ยังกู้ได้
    if(sales>0 && (!hasPay || fail)){
      if((tries[dt]||0)>=NOPAY_MAX_TRIES) gaveup.push(dt); else todo.push(dt);
    }
  });
  return {todo:todo.sort(), gaveup:gaveup.sort()};
}

/** ลองกู้ "วันที่มาไม่ครบ" — นับครั้งที่พยายาม · ครบแล้วล้างตัวนับ
 *  คืน {done, still, gaveup} · ไม่ throw (ผู้เรียกตัดสินว่าจะ throw ไหม) */
function _fillIncompleteDays_(){
  var inc=_incompleteDays_();
  if(!inc.todo.length && !inc.gaveup.length) return {done:0, still:[], gaveup:[]};
  if(inc.gaveup.length)
    Logger.log('🟠 วันที่มาไม่ครบและเลิกพยายามแล้ว ('+NOPAY_MAX_TRIES+' ครั้ง): '+inc.gaveup.join(', ')+
               ' — ใบ BalanceCashDrawer ของวันนั้นน่าจะไม่มีในเมล ต้องใช้ตาคน (QA ยังถือรายการไว้)');
  if(!inc.todo.length) return {done:0, still:[], gaveup:inc.gaveup};

  Logger.log('🔎 วันที่ข้อมูลไม่ครบ (ไม่มีวิธีชำระ หรืออ่านใบไม่สำเร็จ) '+inc.todo.length+' วัน → '+inc.todo.join(', '));
  var tries=_nopayTries_(), done=0;
  for(var i=0;i<inc.todo.length;i++){
    var iso=inc.todo[i];
    if(_waitBudgetLeft_() < 60){ Logger.log('   ⏳ เวลารันใกล้ครบ 6 นาที — หยุดก่อน กดซ้ำได้'); break; }
    tries[iso]=(tries[iso]||0)+1;
    Logger.log('───── กู้วันที่มาไม่ครบ '+iso+' (ครั้งที่ '+tries[iso]+'/'+NOPAY_MAX_TRIES+') ─────');
    // ชนโควตา OCR = ของ Google ไม่ใช่ใบเสีย → ไม่นับเป็นครั้งที่พยายาม ไม่งั้นครบ 3 แล้วเลิกทั้งที่ใบอยู่ในเมล
    _OCR_QUOTA_HIT_=false;
    try { _importPosOneDate_(iso, inc.todo); }
    catch(e){ Logger.log('❌ '+iso+' พัง: '+e); }
    if(_OCR_QUOTA_HIT_){ tries[iso]--; if(!tries[iso]) delete tries[iso]; Logger.log('   ↩️ ชนโควตา OCR — ไม่นับครั้งนี้'); }
  }
  _nopaySetTries_(tries);

  // เช็คผลจริงจากไฟล์ ไม่ใช่เชื่อว่าเรียกแล้วต้องสำเร็จ
  var after=_incompleteDays_();
  var stillSet={}; after.todo.concat(after.gaveup).forEach(function(x){stillSet[x]=true;});
  inc.todo.forEach(function(iso){
    if(!stillSet[iso]){ done++; delete tries[iso]; Logger.log('✅ '+iso+' ครบแล้ว'); }
  });
  _nopaySetTries_(tries);
  if(done) writeMonths_(rebuildMonths_(loadDaily_(), fetchSlipMap_()));
  return {done:done, still:after.todo, gaveup:after.gaveup};
}

// ===== 🔘 ปุ่มเดียวจบ: หาวันที่ขาดเอง → กู้ → สร้างข้อมูลเดือนใหม่ =====
// ทำไมต้องมี (5 ต.ค. 69): เจ้าของบอก "ยากไป น่าจะมีปุ่มให้รันเพิ่มวันที่ขาดเลย"
//   ของเดิมต้อง: รัน debugDaily → ก๊อปวันที่ขาด → **แก้ลิสต์ DATES ในโค้ดเอง** → รัน → รัน rebuildNow
//   ขั้นที่เจ็บคือ "แก้โค้ดเอง" — พิมพ์ผิดตัวเดียวก็กู้ผิดวัน
// ✅ ตัวนี้: เลือกฟังก์ชัน → กด ▷ → จบ · **รันซ้ำได้เรื่อยๆ** วันที่กู้แล้วจะไม่ถูกนับเป็นวันขาดอีก
//   ชนโควตา OCR / ใกล้ครบ 6 นาที → หยุดเอง แล้วบอกให้กดซ้ำ (ไม่ต้องจำว่าค้างวันไหน)
function fillMissingDays(){
  _RUN_START_MS = Date.now();
  var before=_missingDays_();
  if(!before.all.length){
    Logger.log('✅ ไม่มีวันที่ขาด — ไม่ต้องกู้อะไร');
    before.rows.forEach(function(r){ Logger.log('   • '+r.ym+': มี '+r.have+' วัน ครบ'); });
    return;
  }
  Logger.log('🔎 เจอวันที่ขาด '+before.all.length+' วัน → '+before.all.join(', '));
  Logger.log('   (ถ้าวันไหนคือวันร้านหยุด ให้ใส่ใน CLOSED_DAYS แทน แล้วกดใหม่ — ตอนนี้มี '+CLOSED_DAYS.length+' วัน)');
  Logger.log('─────────────────────────────');

  var done=0, left=[], stopped='';
  for(var i=0;i<before.all.length;i++){
    var iso=before.all[i];
    if(stopped){ left.push(iso); continue; }
    // กันโดนตัดกลางคันที่ 6 นาที — เหลือน้อยกว่า 60 วิ หยุดเองดีกว่าถูกฆ่ากลางทาง
    if(_waitBudgetLeft_() < 60){ stopped='เวลารันใกล้ครบ 6 นาที'; left.push(iso); continue; }
    Logger.log('───── '+(i+1)+'/'+before.all.length+'  กู้ '+iso+' ─────');
    // 🪤 ไม่ done++ ตรงนี้: หาเมลไม่เจอ _importPosOneDate_ แค่ log ❌ แล้ว return (ไม่ throw)
    //    เดิมนับว่าสำเร็จ → log ขึ้น "กู้สำเร็จ 3 · เหลือขาด 3" + rebuild ฟรีทุกเช้า (พบ 23 พ.ย. 69)
    //    นับจากไฟล์จริงข้างล่างแทน
    try { _importPosOneDate_(iso, before.all); }
    catch(e){
      Logger.log('❌ '+iso+' พัง: '+e);
      if(/rate limit|quota/i.test(String(e))){ stopped='โควตา OCR หมดช่วงนี้'; left.push(iso); }
    }
  }

  Logger.log('─────────────────────────────');
  var stillSet={}; _missingDays_().all.forEach(function(x){ stillSet[x]=true; });
  before.all.forEach(function(iso){ if(!stillSet[iso]) done++; });
  if(done){
    Logger.log('🔄 สร้างข้อมูลเดือนใหม่ให้ dashboard...');
    try { rebuildNow(); } catch(e){ Logger.log('⚠️ rebuildNow พัง: '+e+' — กู้วันสำเร็จแล้ว กด rebuildNow เองอีกที'); }
  }
  var after=_missingDays_();
  Logger.log('📊 สรุป: กู้สำเร็จ '+done+' วัน · เหลือขาดอีก '+after.all.length+' วัน'+
             (after.all.length?' → '+after.all.join(', '):' ✅ ครบแล้ว'));
  if(stopped) Logger.log('⛔ หยุดก่อนเพราะ'+stopped+' — พักสัก 1 ชม. แล้วกด fillMissingDays ซ้ำได้เลย '+
                         '(มันจำเองว่าเหลือวันไหน ไม่ต้องแก้อะไร)'+
                         '\n   💡 ไม่อยากมานั่งกดเอง: กด startFillLoop ครั้งเดียว มันจะลองเองทุกชั่วโมงจนครบ แล้วปิดตัวเอง');
  else if(after.all.length) Logger.log('⚠️ ยังเหลือวันที่กู้ไม่ได้ — เลื่อนอ่าน log ข้างบนหา ❌ ของวันนั้น '+
                                       '(ถ้าขึ้น "ไม่พบเมลรายงาน POS" = เมลวันนั้นยังไม่เข้า หรือเป็นวันร้านหยุด)');
  // "ปุ่มเดียวจบ" ต้องจบทั้งสองโรค — วันหายไป และวันมาไม่ครบ (§3.46)
  try { _fillIncompleteDays_(); } catch(e){ Logger.log('⚠️ ซ่อมวันที่มาไม่ครบพัง: '+e); }
}


// ===== 🔁 กดครั้งเดียว แล้วมันไล่กู้เองทุกชั่วโมงจนครบ =====
// ทำไมต้องมี (5 ต.ค. 69 15:26): เจ้าของกด fillMissingDays แล้ว log ออกมาแบบนี้
//   📧 ใช้อีเมล: "รายงานยอดรายวันSYS4 14/09/2569" (เข้ามา 4 ต.ค. 20:33)  ← หาเมลเจอแล้ว
//   ❌ drive.files.insert failed: User rate limit exceeded for OCR       ← ตายที่ OCR
//   📊 สรุป: กู้สำเร็จ 0 วัน · เหลือขาดอีก 5 วัน
// คือ "รอบนี้เสียฟรี" — พัก 60+120 วิ = 3 นาที แล้วชนเพดาน 6 นาทีของ Apps Script
// ตายคาวันแรก ยังไม่ทันแตะวันที่ 2-5 ด้วยซ้ำ
//
// 📌 งานที่เหลือคือ 5 วัน × สูงสุด 4 ใบ = สูงสุด 20 ครั้ง OCR
//    ถ้าให้คนกด ▷ เองทุกชั่วโมง = กด 5-10 รอบ ซึ่งคือปัญหาเดิมที่เจ้าของบอกว่า "ยากไป"
//
// ⚖️ ทำไมเลือก "วนเองทุกชั่วโมง" แทนการไปแก้ตัวพักรอให้นานขึ้น:
//    เพดาน 6 นาทีเป็นของ Apps Script แก้ไม่ได้ · และเราไม่รู้ว่าโควตา OCR ที่ชนเป็นแบบ
//    "คลายในไม่กี่นาที" หรือ "รายวัน" (Google ไม่ประกาศตัวเลข) — เดาผิดทางไหนก็เสียรอบ
//    วนทุกชั่วโมงแล้วหยุดเองเมื่อครบ ใช้ได้กับทั้งสองแบบโดยไม่ต้องรู้คำตอบ
//
// ปลอดภัยเพราะ fillMissingDays เป็น idempotent อยู่แล้ว (วันที่กู้แล้วไม่ถูกนับเป็นวันขาดอีก)
// → วนซ้ำกี่รอบก็ไม่เขียนทับของดี และไม่มี state ให้จำนอกจาก "นับรอบ" กันวนไม่รู้จบ
var FILL_LOOP_FN       = 'fillMissingDaysLoop';
var FILL_LOOP_MAX_TRIES = 24;              // 24 รอบ = ~1 วัน · ครบแล้วหยุดเอง ไม่วนทิ้งไว้ลืม
var FILL_LOOP_PROP     = 'FILL_LOOP_TRIES';

// 🔘 ปุ่มที่เจ้าของกด: ตั้งรอบอัตโนมัติ + ลองทันทีรอบแรก (ไม่ต้องรออีก 1 ชม.)
function startFillLoop(){
  var m=_missingDays_();
  if(!m.all.length){
    Logger.log('✅ ไม่มีวันที่ขาด — ไม่ต้องตั้งรอบอัตโนมัติ');
    stopFillLoop();                        // เผื่อมีของค้างจากรอบก่อน
    return;
  }
  stopFillLoop();                          // กันตั้งซ้อนกันหลายตัวถ้ากดหลายครั้ง
  PropertiesService.getScriptProperties().setProperty(FILL_LOOP_PROP,'0');
  ScriptApp.newTrigger(FILL_LOOP_FN).timeBased().everyHours(1).create();
  Logger.log('🔁 ตั้งรอบอัตโนมัติแล้ว — จะลองกู้เองทุก 1 ชม. จนครบ (สูงสุด '+FILL_LOOP_MAX_TRIES+' รอบ)');
  Logger.log('   เหลือ '+m.all.length+' วัน → '+m.all.join(', '));
  Logger.log('   หยุดกลางคันได้ด้วย stopFillLoop · ดูความคืบหน้าที่เมนู "การดำเนินการ" ซ้ายมือ');
  Logger.log('─────────────────────────────');
  fillMissingDaysLoop();                   // ลองรอบแรกเลย ไม่เสียเวลารอ
}

// 🛑 ปิดรอบอัตโนมัติ — ลบเฉพาะ trigger ของตัวเอง ห้ามแตะ trigger ตัวอื่นของโปรเจกต์
function stopFillLoop(){
  var n=0;
  ScriptApp.getProjectTriggers().forEach(function(t){
    if(t.getHandlerFunction()===FILL_LOOP_FN){ ScriptApp.deleteTrigger(t); n++; }
  });
  if(n) Logger.log('🛑 ปิดรอบอัตโนมัติแล้ว ('+n+' ตัว)');
  return n;
}

// ตัวที่ trigger เรียกทุกชั่วโมง — ไม่ต้องกดเอง
function fillMissingDaysLoop(){
  var p=PropertiesService.getScriptProperties();
  var tries=parseInt(p.getProperty(FILL_LOOP_PROP)||'0',10)+1;
  p.setProperty(FILL_LOOP_PROP,String(tries));
  Logger.log('🔁 รอบอัตโนมัติครั้งที่ '+tries+'/'+FILL_LOOP_MAX_TRIES+' — '+
             Utilities.formatDate(new Date(),'GMT+7','dd/MM HH:mm'));

  // พังยังไงก็ห้ามทำให้รอบถัดไปไม่เกิด — จับไว้แล้วไปต่อ
  try { fillMissingDays(); }
  catch(e){ Logger.log('❌ รอบนี้พัง: '+e+' — รอบหน้าลองใหม่'); }

  var left=_missingDays_().all;
  if(!left.length){
    Logger.log('🎉 ครบทุกวันแล้ว → ปิดรอบอัตโนมัติให้เอง ไม่ต้องไปลบ trigger');
    stopFillLoop(); p.deleteProperty(FILL_LOOP_PROP); return;
  }
  if(tries>=FILL_LOOP_MAX_TRIES){
    // ⛔ ครบเพดานแล้วยังไม่จบ = มีอย่างอื่นผิด ไม่ใช่แค่โควตา — หยุดแล้วบอก ดีกว่าวนเงียบ
    Logger.log('⛔ ครบ '+FILL_LOOP_MAX_TRIES+' รอบแล้วยังเหลือ '+left.length+' วัน → '+left.join(', ')+
               '\n   ปิดรอบอัตโนมัติแล้ว — เลื่อนอ่าน log หา ❌ ของวันพวกนี้ (น่าจะไม่ใช่เรื่องโควตาแล้ว)');
    stopFillLoop(); p.deleteProperty(FILL_LOOP_PROP); return;
  }
  Logger.log('⏳ เหลืออีก '+left.length+' วัน ('+left.join(', ')+') → ลองใหม่เองในอีก ~1 ชม.');
}


function debugDaily(){
  var daily=loadDaily_();
  var byP={}; daily.forEach(function(d){byP[d.period]=(byP[d.period]||0)+1;});
  Logger.log('📁 pos_daily.json มี '+daily.length+' วัน แยกตามเดือน:');
  Object.keys(byP).forEach(function(p){Logger.log('   • '+p+' = '+byP[p]+' วัน');});

  if(daily.length){
    var info=_missingDays_(daily);     // ใช้ตัวคำนวณตัวเดียวกับ fillMissingDays (ห้ามคิดแยก)
    Logger.log('🔎 ตรวจวันที่ขาด ทุกเดือนที่มีข้อมูล ('+info.rows.length+' เดือน):');
    info.rows.forEach(function(r){
      Logger.log('   • '+r.ym+': มี '+r.have+' วัน · ขาด '+r.miss.length+' วัน'+
                 (r.miss.length?' → '+r.miss.join(', '):' ✅ ครบ')+
                 (r.closed.length?'  (ไม่นับวันร้านหยุด '+r.closed.length+' วัน: '+r.closed.join(', ')+')':'')+
                 (r.minD>1?'  (เริ่มเก็บวันที่ '+r.minD+')':''));
    });
    if(info.all.length) Logger.log('   👉 กดปุ่มเดียวจบ: เลือกฟังก์ชัน fillMissingDays แล้วกด ▷ '+
                                   '(หาวันที่ขาดเอง → กู้ → rebuildNow ให้ครบ · รันซ้ำได้)'+
                                   '\n   ℹ️ ถ้าวันไหนคือวันร้านหยุด ให้ใส่ใน CLOSED_DAYS แทนการไปไล่กู้ (ตอนนี้มี '+CLOSED_DAYS.length+' วัน)');
    else Logger.log('   ✅ ไม่มีวันขาดในทุกเดือนที่เก็บไว้');
  }

  var f=getFile_(), arr=[]; if(f){try{arr=JSON.parse(f.getBlob().getDataAsString('UTF-8'))||[];}catch(e){}}
  Logger.log('📊 saisang_data.json มี '+arr.length+' เดือน — เช็ก daily_totals:');
  arr.forEach(function(m){
    var dt=m.daily_totals; var pd=m.payment_days;
    Logger.log('   • '+m.period+' → daily_totals: '+(Array.isArray(dt)?(dt.length+' วัน'):'❌ ไม่มีฟิลด์')+
               '  | payment_days: '+(Array.isArray(pd)?(pd.length+' วัน'):'ไม่มี')+
               '  | ยอดขาย: '+Math.round(m.total_sales||0).toLocaleString());
  });
  // เดือนที่ 'ไม่มีบรรทัด' คือเดือนที่มองไม่เห็น — ต้องพูดออกมา ไม่ใช่ปล่อยให้นับเอง
  var yms2=arr.map(function(m){return _ymOfPeriod_(m.period);}).filter(function(x){return x;}).sort();
  if(yms2.length>=2){
    var gap=[], cur=yms2[0], last=yms2[yms2.length-1], guard=0;
    while(cur<last && guard++<240){
      var yy=parseInt(cur.slice(0,4),10), mm=parseInt(cur.slice(5,7),10)+1;
      if(mm>12){mm=1;yy++;}
      cur=yy+'-'+('0'+mm).slice(-2);
      if(cur<last && yms2.indexOf(cur)<0) gap.push(cur);
    }
    if(gap.length) Logger.log('🔴 เดือนที่หายไปทั้งเดือน ('+gap.length+'): '+gap.join(', ')+
                              '\n   👉 ยอดรวมข้ามเดือน/กราฟรายปี จะขาดไปเท่าเดือนพวกนี้ — ต้องกู้หรือยืนยันว่าร้านปิดจริง');
    else Logger.log('✅ เดือนต่อเนื่องกันครบ ไม่มีเดือนไหนหายทั้งเดือน');
  }
}

// ===== ดูข้อความจริงในใบขาย เฉพาะรอบๆ คำที่ระบุ — OCR แค่ใบเดียว (ประหยัดโควตา) =====
// ใช้ตอนรู้แล้วว่าเมนูไหนเพี้ยน (จาก debugMenuVsCat) แล้วอยากเห็นว่าในใบจริงบรรทัดนั้นหน้าตายังไง
// ตัวอย่าง: debugSaleAround('2026-07-31', 'ผัดผักรวม')
function debugSaleAround(iso, keyword, span){
  span=span||8;
  var found=_findPosMsg_(iso);
  if(!found){ Logger.log('❌ ไม่พบเมลรายงานของ '+iso); return; }
  var sale=null;
  found.msg.getAttachments().forEach(function(a){
    if(!sale && /SaleReport/i.test(a.getName()) && /\.pdf$/i.test(a.getName())) sale=a;
  });
  if(!sale){ Logger.log('❌ เมลนี้ไม่มีไฟล์ SaleReport'); return; }
  var txt;
  try{ txt=pdfToText_(sale.copyBlob()); }
  catch(e){ Logger.log('❌ OCR ไม่ผ่าน: '+e+'  → พักแล้วลองใหม่'); return; }
  var lines=txt.split(/[\n\r]+/);
  var hits=[];
  for(var i=0;i<lines.length;i++) if(lines[i].indexOf(keyword)>=0) hits.push(i);
  if(!hits.length){ Logger.log('⚠️ ไม่เจอคำว่า "'+keyword+'" ในใบ (OCR อาจอ่านตัวอักษรเพี้ยน)'); return; }
  Logger.log('🔎 '+iso+' — เจอ "'+keyword+'" '+hits.length+' แห่ง (โชว์รอบละ ±'+span+' บรรทัด)');
  hits.forEach(function(h, n){
    Logger.log('───── แห่งที่ '+(n+1)+' (บรรทัด '+h+') ─────');
    for(var j=Math.max(0,h-span); j<=Math.min(lines.length-1,h+span); j++){
      Logger.log((j===h?'>> ':'   ')+j+': '+lines[j]);
    }
  });
}

// ===== เจาะหาว่า "รายเมนู" ของวันหนึ่งเพี้ยนตรงไหน — ไม่ยิง OCR (ใช้ข้อมูลที่บันทึกไว้แล้ว) =====
// ใช้ตอน checkSaleTotals ขึ้น 🔵 (ยอดขายถูก แต่รายเมนูไม่ตรง)
// เทียบรายหมวด: ยอดรวมหมวด (จากตารางสรุป) vs ผลบวกรายเมนูในหมวดนั้น — หมวดไหนต่างคือจุดที่ตัวแกะพลาด
// แล้วโชว์เมนูยอดสูงสุดในหมวดนั้น เพื่อดูว่ามี "แถวยอดรวม" หลุดมาเป็นเมนูหรือเปล่า
function debugMenuVsCat(iso){
  iso=iso||'';
  var day=null;
  loadDaily_().forEach(function(d){ if(d.date===iso) day=d; });
  if(!day){ Logger.log('❌ ไม่มีข้อมูลวันที่ '+iso+' — ใส่แบบ debugMenuVsCat("2026-07-31")'); return; }

  var catTot={}, catOrder=[];
  (day.sales||[]).forEach(function(c){
    var k=c.category||'(ไม่มีชื่อหมวด)';
    if(!(k in catTot)){ catTot[k]=0; catOrder.push(k); }
    catTot[k]+=c.amount||0;
  });
  var menuTot={}, byCat={};
  (day.menu||[]).forEach(function(m){
    var k=m.category||'(ไม่มีชื่อหมวด)';
    menuTot[k]=(menuTot[k]||0)+(m.amount||0);
    (byCat[k]=byCat[k]||[]).push(m);
    if(catOrder.indexOf(k)<0) catOrder.push(k);
  });

  var sumC=0,sumM=0;
  Logger.log('🔬 '+iso+' — เทียบรายหมวด (ยอดรวมหมวด vs ผลบวกรายเมนู)');
  catOrder.forEach(function(k){
    var c=catTot[k]||0, m=menuTot[k]||0, d=m-c; sumC+=c; sumM+=m;
    var mark=(Math.abs(d)<=Math.max(50,c*0.005))?'  ':(d>0?'🔺':'🔻');
    Logger.log(mark+' '+k+'  หมวด '+Math.round(c).toLocaleString()+
               '  | เมนู '+Math.round(m).toLocaleString()+
               '  | ต่าง '+Math.round(d).toLocaleString()+
               '  ('+((byCat[k]||[]).length)+' รายการ)');
  });
  Logger.log('รวม: หมวด '+Math.round(sumC).toLocaleString()+' | เมนู '+Math.round(sumM).toLocaleString()+
             ' | ต่าง '+Math.round(sumM-sumC).toLocaleString());

  // หมวดที่เพี้ยน → โชว์ 5 เมนูยอดสูงสุด · แถวที่ยอดโตผิดปกติมักคือ 'ยอดรวมหมวด' ที่หลุดมาเป็นเมนู
  catOrder.forEach(function(k){
    var c=catTot[k]||0, m=menuTot[k]||0;
    if(Math.abs(m-c)<=Math.max(50,c*0.005)) return;
    var list=(byCat[k]||[]).slice().sort(function(a,b){return (b.amount||0)-(a.amount||0);}).slice(0,5);
    Logger.log('   ↳ 5 เมนูยอดสูงสุดใน "'+k+'":');
    list.forEach(function(m2){
      Logger.log('      · '+String(m2.name).slice(0,40)+'  x'+m2.qty+'  = '+Math.round(m2.amount||0).toLocaleString());
    });
  });
  Logger.log('ℹ️ ถ้าเห็นแถวที่ยอดใกล้เคียง "ยอดรวมหมวด" = แถวสรุปหลุดมาเป็นเมนู (ตัวแกะตัดขอบเขตพลาด)');
  Logger.log('   ถ้าเมนูรวมต่ำกว่าหมวด = มีเมนูบางรายการถูกข้าม (มักเป็นแถวที่คร่อมหน้ากระดาษ)');
}

// ===== ตรวจว่า "ยอดขายที่บันทึกไว้" วันไหนเพี้ยนบ้าง — ไม่ยิง OCR เลย ไม่กินโควตา =====
// ที่มา: ตัวอ่านใบ POS เคยทำ "หมวดหายทั้งหมวด" (เคสจริง 11/08/26 หายไป 70,266.30)
// แก้โค้ดแล้วข้อมูลที่บันทึกไปก่อนหน้า "ไม่ได้ถูกแก้ตาม" — ต้องสั่งอ่านใบใหม่ทับเท่านั้น
// แต่การอ่านใหม่กินโควตา OCR (~4 ครั้ง/วัน) จึงต้องรู้ก่อนว่าวันไหนพังบ้าง ไม่ใช่ไล่อ่านใหม่ทั้งเดือน
//
// วิธีจับ: ในข้อมูลวันเดียวกันมีตัวเลข 4 ชุดที่โดยธรรมชาติต้องใกล้เคียงกัน
//   (ก) ยอดรวมรายหมวด = sales   ← ชุดที่เคยพัง
//   (ข) ยอดรวมรายเมนู  = menu
//   (ค) เงินที่รับจริง  = payments (BalanceCashDrawer)
//   (ง) ยอดแยกโซน      = zones
// หมวดหายทั้งหมวด → (ก) ต่ำกว่าชุดอื่นอย่างชัดเจน · ต่างเกิน 3% และเกิน 500 บาท = น่าสงสัย
function checkSaleTotals(){
  var daily=loadDaily_();
  if(!daily.length){ Logger.log('❌ pos_daily.json ว่าง — ยังไม่มีข้อมูลให้ตรวจ'); return; }
  daily.sort(function(a,b){ return a.date<b.date?-1:1; });

  var sum_=function(arr){ return (arr||[]).reduce(function(a,c){ return a+(c.amount||0); },0); };
  var sumObj_=function(o){ var t=0; o=o||{};
    Object.keys(o).forEach(function(k){ if(typeof o[k]==='number') t+=o[k]; }); return t; };

  var bad=[], soft=[], noRef=[], menuOdd=[];
  Logger.log('🔍 ตรวจ '+daily.length+' วัน (ไม่ใช้ OCR):');
  daily.forEach(function(d){
    var cat=sum_(d.sales), menu=sum_(d.menu), pay=sumObj_(d.payments), zone=sumObj_(d.zones);
    if(menu<=0 && pay<=0 && zone<=0){ noRef.push(d.date); return; }   // ไม่มีตัวเทียบ = ตรวจไม่ได้ ต้องบอก
    var row={date:d.date, cat:cat, menu:menu, pay:pay, zone:zone};
    // ใบ BalanceCashDrawer (เงินรับ/โซน) เป็นคนละไฟล์กับใบขาย — ถ้ายอดหมวดตรงกับมัน = ยืนยันข้ามไฟล์แล้ว
    // เคสจริง 19/08/26: 31/07 หมวด=เงินรับ=โซน=129,277 เป๊ะ แต่รายเมนู 136,388 → ตัวที่เพี้ยนคือ 'รายเมนู'
    // ถ้าไม่แยกข้อนี้ ตัวตรวจจะสั่งให้อ่านใหม่ทุกครั้ง แล้วได้เลขเดิม = วนลูปเสียโควตาไม่จบ
    var payRef=Math.max(pay, zone);
    if(payRef>0 && Math.abs(cat-payRef)<=Math.max(200, payRef*0.01)){
      if(menu>0 && Math.abs(menu-cat)>Math.max(500, cat*0.03)) menuOdd.push(row);
      return;                                   // ยอดขายเชื่อถือได้แล้ว ไม่ต้องอ่านใหม่
    }
    // 🔴 ไม่มีใบเงินรับมายืนยัน + รายเมนูสูงกว่าหมวด = แกะหมวดตกไปจริง
    if(menu>0 && menu-cat>500 && menu-cat>menu*0.03){ row.miss=menu-cat; bad.push(row); return; }
    // 🟡 เงินรับสูงกว่ายอดขาย = คนละใบกัน อธิบายได้หลายทางที่ไม่ใช่บั๊ก
    //    (ลูกหนี้เก่ามาจ่ายวันนี้ · ใบ Balance ที่ export เป็นช่วงวันที่ · มัดจำ) → ห้ามเหมาว่าพัง
    if(pay>0 && pay-Math.max(cat,menu)>500 && pay-Math.max(cat,menu)>pay*0.03){
      row.miss=pay-Math.max(cat,menu); soft.push(row);
    }
  });

  var fmtRow_=function(b){
    return '   • '+b.date+'  ยอดขายที่บันทึก '+Math.round(b.cat).toLocaleString()+
           '  | รายเมนู '+Math.round(b.menu).toLocaleString()+
           '  | เงินรับ '+Math.round(b.pay).toLocaleString()+
           '  | โซน '+Math.round(b.zone).toLocaleString()+
           '  → ต่าง '+Math.round(b.miss).toLocaleString()+' บาท';
  };

  if(!bad.length){
    Logger.log('✅ ไม่มีวันไหน "ขาดหมวด" — ยอดหมวดตรงกับรายเมนูทุกวันที่ตรวจได้');
  }else{
    var lost=bad.reduce(function(a,b){return a+b.miss;},0);
    Logger.log('🔴 ต้องอ่านใหม่ '+bad.length+' วัน — ยอดขายขาดหายรวม ~'+Math.round(lost).toLocaleString()+' บาท');
    Logger.log('   (หลักฐาน: หมวดกับรายเมนูมาจากใบขายใบเดียวกัน ต้องเท่ากัน — ไม่เท่า = แกะตกไปแน่นอน)');
    bad.sort(function(a,b){ return b.miss-a.miss; }).forEach(function(b){ Logger.log(fmtRow_(b)); });
    // ให้ก๊อปไปวางใน importPosByDate ได้เลย ไม่ต้องพิมพ์วันที่เองทีละตัว (พิมพ์ผิด = อ่านผิดวัน เสียโควตาฟรี)
    var iso=bad.map(function(b){ return b.date; }).sort();
    Logger.log('\n👉 ก๊อปบรรทัดนี้ไปแทนใน importPosByDate() แล้วรัน:');
    for(var s=0;s<iso.length;s+=8){    // ซอยทีละ 8 วัน — กันชนลิมิต OCR กลางคัน (ราว 4 ครั้ง/วัน)
      Logger.log("   var DATES = ['"+iso.slice(s,s+8).join("','")+"'];"+
                 (iso.length>8?'   // ชุดที่ '+(s/8+1)+' จาก '+Math.ceil(iso.length/8):''));
    }
    if(iso.length>8) Logger.log('   ⚠️ รันทีละชุด เว้นห่างกันสัก 5 นาที กันชนลิมิต OCR');
  }
  if(soft.length){
    Logger.log('\n🟡 '+soft.length+' วัน "เงินรับ > ยอดขาย" — ยังไม่ใช่หลักฐานว่าพัง อย่าเพิ่งเสียโควตาอ่านใหม่:');
    soft.sort(function(a,b){ return b.miss-a.miss; }).forEach(function(b){ Logger.log(fmtRow_(b)); });
    Logger.log('   สาเหตุที่ไม่ใช่บั๊ก: ลูกหนี้เก่ามาจ่ายวันนี้ · มัดจำ · ใบ Balance ที่ export เป็นช่วงวันที่ (From..To)');
    Logger.log('   👉 เช็กก่อนด้วย debugReports() ว่าเมลวันนั้นมาช้าไหม (ใบส่งย้อนหลัง = ฟอร์แมตอังกฤษ ตัวอ่านเคยพัง)');
  }
  if(menuOdd.length){
    Logger.log('\n🔵 '+menuOdd.length+' วัน ยอดขายถูกต้องแล้ว (ตรงกับเงินรับ/โซน) แต่ "ยอดรายเมนู" ไม่ตรง');
    menuOdd.sort(function(a,b){ return Math.abs(b.menu-b.cat)-Math.abs(a.menu-a.cat); }).forEach(function(b){
      Logger.log('   • '+b.date+'  ยอดขาย '+Math.round(b.cat).toLocaleString()+
                 '  | รายเมนู '+Math.round(b.menu).toLocaleString()+
                 '  → ต่าง '+Math.round(b.menu-b.cat).toLocaleString()+' บาท');
    });
    Logger.log('   ⚠️ อย่าอ่านใหม่ — อ่านกี่รอบก็ได้เลขเดิม · เป็นบั๊กของตัวแกะ "รายเมนู" คนละตัวกับยอดขาย');
    Logger.log('   กระทบเฉพาะหน้า "เมนูขายดี" · ยอดขายรวม/รายงานการเงินไม่กระทบ');
  }
  if(noRef.length) Logger.log('⚠️ ตรวจไม่ได้ '+noRef.length+' วัน (ไม่มีเมนู/เงินรับ/โซนให้เทียบ): '+noRef.join(', '));
  Logger.log('ℹ️ ต่างกันเล็กน้อย (<3%) ถือว่าปกติ — ค่าบริการ/ส่วนลด/ปัดเศษทำให้ไม่เท่ากันเป๊ะ');
}

// ==========================================================================
//  แจ้งเตือน LINE เจ้าของ (ส่งผ่าน bot /api/push_owner — reuse token จาก SLIP_API_URL)
// ==========================================================================
function fmtT_(n){ return Math.round(n||0).toLocaleString('en-US'); }

// [แก้ 17/08/26] คืนข้อความ error ('' = สำเร็จ) เพื่อให้ผู้เรียกรู้ว่า LINE ส่งไม่ออก
// ของเดิม: กลืน error ไว้เงียบๆ → สรุปไม่เข้า LINE หลายวันโดยไม่มีใครรู้ (เห็นแต่อีเมล)
function pushOwner_(msg){
  var s=PropertiesService.getScriptProperties().getProperty('SLIP_API_URL');
  if(!s||!msg){ var e0='ยังไม่ตั้ง SLIP_API_URL หรือข้อความว่าง'; Logger.log(e0); return e0; }
  var url=s.replace('/api/slip_daily','/api/push_owner');
  try{
    var r=UrlFetchApp.fetch(url,{method:'post',contentType:'application/json',payload:JSON.stringify({message:msg}),muteHttpExceptions:true});
    var code=r.getResponseCode(), body=r.getContentText(), d={};
    try{ d=JSON.parse(body)||{}; }catch(e2){}   // ถ้า host ผิดจะได้ HTML 404 → parse ไม่ได้ ก็ยังรายงาน code ได้
    if(!d.ok){
      var e1='HTTP '+code+' → '+String(body).substring(0,150);
      Logger.log('push ไม่สำเร็จ: '+e1);
      if(code===401) Logger.log('   ↳ token ไม่ตรง: เทียบ SLIP_API_TOKEN บน Render กับ token ใน SLIP_API_URL (รัน showSlipUrl)');
      if(code===403) Logger.log('   ↳ บอทยังไม่ตั้ง env SLIP_API_TOKEN/DASHBOARD_PASSWORD');
      if(code===400) Logger.log('   ↳ บอทยังไม่ตั้ง env LINE_ADMIN_USER_ID');
      if(code===404) Logger.log('   ↳ host ผิด/บอทตัวเก่า: รัน showSlipUrl() แล้ว fixSlipUrl()');
      return e1;
    }
    Logger.log('✅ ส่ง LINE เจ้าของแล้ว');
    return '';
  }catch(e){ var e3=String(e); Logger.log('push error: '+e3+'  ↳ host เข้าไม่ได้? รัน showSlipUrl()'); return e3; }
}

// expKnown=false เมื่อ d.expenses เป็น null (ใบ Payout ใช้ไม่ได้ตอน import — ดู importPosReports())
// exp คืน 0 เผื่อโค้ดเก่าที่ยังไม่เช็ค expKnown ไม่พัง แต่ตัวเรียกใหม่ทุกตัวต้องเช็ค expKnown ก่อนเชื่อเลขนี้
function daySum_(d){
  var expKnown=Array.isArray(d.expenses);
  return {
    sales:(d.sales||[]).reduce(function(a,c){return a+c.amount;},0),
    exp:expKnown?d.expenses.reduce(function(a,c){return a+c.amount;},0):0,
    expKnown:expKnown }; }

function _avg_(arr){ return arr.length? arr.reduce(function(a,b){return a+b;},0)/arr.length : 0; }
function _leakOf_(x){ var v=x.voids||{}; return (v.deleted||0)+(v.cancelled||0)+(v.returns||0)+(v.discount||0); }

// รวมเงินรับ 'ทุกช่องทาง' ที่ใบ BalanceCashDrawer แกะออกมาได้
function _payTotal_(pm){ var t=0; pm=pm||{};
  Object.keys(pm).forEach(function(k){ if(typeof pm[k]==='number') t+=pm[k]; }); return t; }

// บรรทัด 'ช่องทางรับเงิน' — ต้องโชว์ทุกช่องที่มียอด ไม่ใช่แค่ 3 ช่องที่เลือกไว้ตายตัว
//
// 🪤 เคสจริง 12/09/26: รายงานขึ้น 'โอน 73,292 · สด 4,224 · บัตร 8,590' = 86,106
//    แต่ยอดขาย 88,823 → เงิน 2,717 หายไปจากสายตาโดยไม่มีใครรู้ว่าอยู่ช่องไหน
//    ของเดิมพิมพ์แค่ 3 คีย์ ทั้งที่ PAY_MAP แกะมา 5 คีย์ — 'ค้างชำระ' กับ 'อื่นๆ' ถูกทิ้งเงียบ
//    (parseBalance_ ถึงกับมีคอมเมนต์ว่า 'อื่นๆ' โผล่ 2 แถวต้องบวกสะสม = รู้อยู่แล้วว่ามีคีย์นี้)
// ⚖️ 'ค้างชำระ' คือเงินที่ยังเก็บไม่ได้ = ตัวเลขที่เจ้าของต้องเห็นที่สุด กลับเป็นตัวที่ถูกซ่อน
function _payLine_(pm){
  pm=pm||{};
  var main=['เงินโอน','เงินสด','บัตรเครดิต'], lbl={'เงินโอน':'โอน','เงินสด':'สด','บัตรเครดิต':'บัตร'};
  var parts=main.map(function(k){ return lbl[k]+' '+fmtT_(pm[k]||0); });
  // ช่องอื่นโชว์เฉพาะที่มียอดจริง (0 = ไม่มี ไม่ต้องรก) — แต่ห้ามตัดทิ้งเมื่อมียอด
  Object.keys(pm).sort().forEach(function(k){
    if(main.indexOf(k)>=0) return;
    if(typeof pm[k]==='number' && pm[k]!==0) parts.push(k+' '+fmtT_(pm[k]));
  });
  return '💳 '+parts.join(' · ');
}

// สรุปวันล่าสุด + เตือนอัจฉริยะ (เทียบกับค่าเฉลี่ยของร้านเอง)
function buildDailyMsg_(){
  var daily=loadDaily_(); if(!daily.length) return null;
  var d=daily.reduce(function(a,b){return b.date>a.date?b:a;});
  var hist=daily.filter(function(x){return x.date!==d.date;});   // ค่าฐานจากวันก่อนๆ
  var s=daySum_(d), pm=d.payments||{}, v=d.voids||{}, leak=_leakOf_(d);
  // ค่าใช้จ่ายไม่ทราบ (ใบ Payout ใช้ไม่ได้) → กำไรคำนวณไม่ได้เช่นกัน ห้ามเดาว่า 0
  var prof = s.expKnown ? (s.sales-s.exp) : null;
  var lines=['📊 สรุปยอดขาย '+d.date,'─────────────',
    '💰 ยอดขาย: ฿'+fmtT_(s.sales),
    s.expKnown ? ('💸 ค่าใช้จ่าย: ฿'+fmtT_(s.exp))
               : '💸 ค่าใช้จ่าย: — (ใบจ่ายเงินอ่านเป็นวันเดียวไม่ได้ ไม่ใช่ 0)',
    prof===null ? '⚠️ กำไร: — (คำนวณไม่ได้จนกว่าจะรู้ค่าใช้จ่ายจริง)'
                : (prof>=0?'✅ กำไร: +฿':'🔻 ขาดทุน: -฿')+fmtT_(Math.abs(prof)),
    _payLine_(pm)];
  if((d.bills||0)>0) lines.push('🧾 ยอดต่อบิล: ฿'+fmtT_(s.sales/d.bills)+' ('+d.bills+' บิล)');
  var smart=hist.length>=3;   // มีข้อมูลพอค่อยเทียบค่าเฉลี่ย (กันเตือนมั่วช่วงข้อมูลน้อย)
  var avgS=_avg_(hist.map(function(x){return daySum_(x).sales;}));
  var avgCan=_avg_(hist.map(function(x){return (x.voids||{}).cancelled||0;}));
  var avgLeak=_avg_(hist.map(_leakOf_));
  if(smart && avgS>0){ var dS=(s.sales-avgS)/avgS*100;
    lines.push('📊 เทียบค่าเฉลี่ยร้าน: ยอดขาย '+(dS>=0?'+':'')+dS.toFixed(0)+'%'+(dS>=25?' 🔥':(dS<=-25?' ⚠️':''))); }
  var al=[];
  // 🔴 เงินที่ 'รับไม่ครบ/ยังไม่ได้รับ' ต้องดังที่สุด ไม่ใช่ตัวที่ถูกซ่อน
  if((pm['ค้างชำระ']||0)>0)
    al.push('🧾 ค้างชำระ ฿'+fmtT_(pm['ค้างชำระ'])+' — ยังเก็บเงินไม่ได้ ต้องตามเก็บ');
  var payTot=_payTotal_(pm), payGap=s.sales-payTot;
  if(payTot>0 && Math.abs(payGap)>Math.max(200, s.sales*0.01))
    al.push('💳 เงินรับรวม ฿'+fmtT_(payTot)+' ไม่เท่ายอดขาย ฿'+fmtT_(s.sales)+
            ' (ต่าง '+(payGap>0?'ขาด ':'เกิน ')+'฿'+fmtT_(Math.abs(payGap))+
            ') — อาจมีช่องทางจ่ายที่ตัวอ่านใบยังไม่รู้จัก (ดู PAY_MAP)');
  if((v.deleted||0)>0) al.push('🗑️ ลบบิลหลังขาย ฿'+fmtT_(v.deleted)+' — ควรตรวจ (เสี่ยงทุจริต)');
  if(smart && avgCan>500 && (v.cancelled||0)>avgCan*2 && (v.cancelled||0)>1500)
    al.push('❌ ยกเลิกสูงผิดปกติ ฿'+fmtT_(v.cancelled)+' (~'+((v.cancelled||0)/avgCan).toFixed(1)+'× ค่าเฉลี่ย)');
  else if((v.cancelled||0)>3000) al.push('❌ ยกเลิกสูง ฿'+fmtT_(v.cancelled));
  if(smart && avgS>0 && s.sales<avgS*0.65) al.push('📉 ยอดขายต่ำกว่าปกติมาก (ต่ำกว่าเฉลี่ย '+(100-s.sales/avgS*100).toFixed(0)+'%)');
  if(prof!==null && prof<0) al.push('🔻 วันนี้ขาดทุน ฿'+fmtT_(Math.abs(prof)));
  if(smart && avgLeak>500 && leak>avgLeak*2 && leak>2000)
    al.push('💧 เงินรั่วรวม (ยกเลิก+ลบบิล+ส่วนลด) สูงผิดปกติ ฿'+fmtT_(leak)+' ('+(s.sales>0?(leak/s.sales*100).toFixed(1):0)+'% ของยอดขาย)');
  if(!s.expKnown) al.push('⛔ ค่าใช้จ่ายวันนี้ยังไม่ทราบ — เปิด Execution log ของ importPosReports() ดูเหตุผล (ใบจ่ายเงินน่าจะครอบหลายวัน)');
  if(al.length){ lines.push('─────────────','⚠️ ข้อควรระวัง:'); al.forEach(function(a){lines.push('  '+a);}); }
  else { lines.push('─────────────','✅ ทุกอย่างอยู่ในเกณฑ์ปกติ'); }
  return lines.join('\n');
}

function _todayIso_(){ return Utilities.formatDate(new Date(),'GMT+7','yyyy-MM-dd'); }

// กัน 'รายงานออกสองใบ'
// 🔴 trigger ของ Apps Script เป็นของ 'แต่ละบัญชี' — getProjectTriggers() เห็นแค่ของคนที่รัน
//    สองบัญชีกด setupTriggers คนละครั้ง = trigger สองตัว ลบของกันไม่ได้ ต่างคนต่างยิง
//    (เคสจริง 23/11/69: สรุปรายสัปดาห์ออก 09:01 กับ 09:03)
// ⚖️ ScriptProperties ใช้ร่วมกันทั้งโปรเจกต์ → มาร์คไว้ตรงนี้กันซ้ำได้ ไม่ว่าบัญชีไหนเป็นคนยิง
//    มาร์ค 'ก่อนส่ง' เพราะอาการที่ต้องกันคือส่งซ้ำ · ถ้า LINE ส่งไม่ออก ยังมีอีเมลสำรองอยู่แล้ว
function _alertOnce_(tag, stamp){
  var lock=null;
  try{ lock=LockService.getScriptLock(); lock.waitLock(20000); }
  catch(e){ Logger.log('⏭️ '+tag+': อีกรอบกำลังส่งอยู่ → ไม่ส่งซ้ำ'); return false; }
  try{
    var p=PropertiesService.getScriptProperties(), k='SENT_'+tag;
    if(p.getProperty(k)===stamp){ Logger.log('⏭️ '+tag+': ส่งไปแล้วรอบ '+stamp+' → ไม่ส่งซ้ำ'); return false; }
    p.setProperty(k, stamp);
    return true;
  } finally { if(lock){ try{ lock.releaseLock(); }catch(e2){} } }
}

// สรุป 7 วันล่าสุด (ช่วงวันที่ตายตัว จบที่ 'เมื่อวาน')
function buildWeeklyMsg_(){
  var daily=loadDaily_(); if(!daily.length) return null;
  // 🔴 ของเดิมหยิบ '7 วันล่าสุดที่มีข้อมูล' (เรียงวันแล้ว slice) → พอมีแถววันใหม่โผล่
  //    ระหว่างรายงานสองรอบ หน้าต่างเลื่อน วันเก่าสุดหลุดออก ยอดรวมเปลี่ยนทันที
  //    เคสจริง 23/11/69: ส่งห่างกัน 2 นาที ได้ ฿697,944 กับ ฿600,003
  //    (ต่างกัน 97,941 = ยอดขายของวันที่หลุดออกไปพอดี · 'วันขายดีสุด' กับ 'ลบบิล' เท่าเดิม
  //     เพราะวันที่หลุดไม่ได้เป็นวันขายดีและไม่มีบิลถูกลบ — ตรงกับที่เจ้าของเห็นทุกตัว)
  // ⚖️ ยึดช่วงวันที่ตายตัว 'จบที่เมื่อวาน' แล้วพิมพ์ช่วงบนการ์ด → รันกี่รอบก็ได้ตัวเลขเดียวกัน
  //    และไม่เอาวันนี้ที่ยังขายไม่จบมาถัวค่าเฉลี่ย
  var end=_shiftIso_(_todayIso_(), -1), start=_shiftIso_(end, -6);
  var wk=daily.filter(function(d){ return d.date>=start && d.date<=end; });
  if(!wk.length){   // ห้ามเงียบ — ไม่มีข้อมูลเลยทั้งสัปดาห์ = เส้นนำเข้า POS พัง ต้องรู้
    return '📅 สรุปรายสัปดาห์ '+start+' → '+end+'\n─────────────\n'+
           '🔴 ไม่มีข้อมูลสักวันในช่วงนี้ — เส้นนำเข้า POS น่าจะไม่ทำงาน\n'+
           '   เปิด Apps Script → รัน checkPosPipeline() ดูสาเหตุ';
  }
  var sales=0,exp=0,del=0,best=null,unknownDays=0;
  wk.forEach(function(d){ var s=daySum_(d); sales+=s.sales;
    if(s.expKnown) exp+=s.exp; else unknownDays++;   // วันที่ไม่ทราบค่าใช้จ่าย ห้ามนับเป็น 0 (จะรวมยอดต่ำกว่าจริงเงียบๆ)
    del+=(d.voids||{}).deleted||0;
    if(!best||s.sales>best.s) best={date:d.date,s:s.sales}; });
  var lines=['📅 สรุปรายสัปดาห์ '+start+' → '+end,'─────────────',
    '💰 ยอดขายรวม: ฿'+fmtT_(sales)];
  // มีวันไหนไม่ทราบค่าใช้จ่ายในสัปดาห์นี้ → รวมยอด/กำไรทั้งสัปดาห์เชื่อไม่ได้ ต้องบอกตรงๆ ไม่ใช่โชว์ยอดที่ขาดวันนั้นไปเงียบๆ
  if(unknownDays>0){
    lines.push('💸 ค่าใช้จ่ายรวม: — (ไม่ทราบ '+unknownDays+'/'+wk.length+' วัน — ดูเหตุผลที่สรุปรายวันของวันนั้น)');
    lines.push('⚠️ กำไร: — (คำนวณไม่ได้จนกว่าจะรู้ค่าใช้จ่ายครบทุกวัน)');
  } else {
    var prof=sales-exp;
    lines.push('💸 ค่าใช้จ่ายรวม: ฿'+fmtT_(exp));
    lines.push((prof>=0?'✅ กำไร: +฿':'🔻 ขาดทุน: -฿')+fmtT_(Math.abs(prof)));
  }
  lines.push('📈 เฉลี่ย/วัน: ฿'+fmtT_(sales/(wk.length||1))+' (จาก '+wk.length+' วัน)');
  // วันที่หายไปจากช่วง = ยอดรวมต่ำกว่าจริง ต้องบอก ไม่ใช่หารด้วยจำนวนวันที่มีแล้วเงียบ
  if(wk.length<7){
    var have={}; wk.forEach(function(d){have[d.date]=true;});
    var miss=[]; for(var i=0;i<7;i++){ var x=_shiftIso_(start,i); if(!have[x]) miss.push(x); }
    lines.push('⚠️ ไม่มีข้อมูล '+miss.length+' วัน ('+miss.join(', ')+') — ยอดรวมต่ำกว่าจริง');
  }
  if(best) lines.push('🏆 วันขายดีสุด: '+best.date+' (฿'+fmtT_(best.s)+')');
  if(del>0) lines.push('🗑️ ลบบิลรวมสัปดาห์: ฿'+fmtT_(del)+' — ตรวจสอบ');
  return lines.join('\n');
}

// ส่งอีเมลสรุปให้เจ้าของ (ฟรี ไม่กินโควตา LINE) — ตั้งอีเมลด้วย setOwnerEmails()
function emailOwners_(subject, body){
  var to=PropertiesService.getScriptProperties().getProperty('OWNER_EMAILS');
  if(!to){ try{ to=Session.getEffectiveUser().getEmail(); }catch(e){} }   // ไม่ตั้ง = เมลเจ้าของ Apps Script
  if(!to){ Logger.log('ยังไม่ตั้ง OWNER_EMAILS'); return; }
  try{ MailApp.sendEmail(to, subject, body); Logger.log('✉️ อีเมลสรุปส่งแล้ว → '+to); }
  catch(e){ Logger.log('อีเมลพลาด: '+e); }
}
// ตั้งอีเมลผู้รับ (คั่นด้วยคอมมา) — แก้แล้วรันครั้งเดียว
function setOwnerEmails(){
  PropertiesService.getScriptProperties().setProperty('OWNER_EMAILS','ใส่อีเมล1@gmail.com,อีเมล2@gmail.com'); // <<< แก้ตรงนี้
  Logger.log('✅ ตั้งอีเมลเจ้าของแล้ว: '+PropertiesService.getScriptProperties().getProperty('OWNER_EMAILS'));
}

// [แก้ 17/08/26] ถ้า LINE ส่งไม่ออก → ฟ้องใน "หัวเรื่องอีเมล" + ต่อท้ายเนื้อหา
// (ของเดิม try{}catch(e){} กลืนเงียบ → ได้แต่อีเมล ไม่รู้ว่าไลน์พัง)
function sendDailyAlert(){ var m=buildDailyMsg_(); if(!m) return;
  // มาร์คด้วย 'วันที่ของการ์ด' ไม่ใช่วันที่รัน — คืนเดียวอาจนำเข้าหลายวัน (ตอนเติมวันที่ขาด)
  // แต่ละวันต้องได้การ์ดของตัวเอง · ที่ต้องกันคือ 'วันเดิมส่งสองรอบ' เท่านั้น
  if(!_alertOnce_('daily', (m.match(/(\d{4}-\d{2}-\d{2})/)||[])[1]||_todayIso_())) return;
  var err=''; try{ err=pushOwner_(m)||''; }catch(e){ err=String(e); }
  var subj='📊 สรุปยอดขายเมื่อวาน — ไส้ย่างซอย๔'+(err?' ⚠️ (LINE ส่งไม่ออก)':'');
  emailOwners_(subj, m+(err?('\n\n─────────────\n⚠️ ส่งเข้า LINE ไม่สำเร็จ: '+err+
    '\nวิธีเช็ก: เปิด Apps Script → รัน showSlipUrl() ดู host → ถ้าเป็นบอทตัวเก่าให้รัน fixSlipUrl()'):''));
}
function sendWeeklyAlert(){ var m=buildWeeklyMsg_(); if(!m) return;
  // ผูกกับ 'วันสุดท้ายของช่วง' → รันกี่รอบในวันเดียวกันก็ส่งใบเดียว
  if(!_alertOnce_('weekly', _shiftIso_(_todayIso_(), -1))) return;
  var err=''; try{ err=pushOwner_(m)||''; }catch(e){ err=String(e); }
  var subj='📅 สรุปรายสัปดาห์ — ไส้ย่างซอย๔'+(err?' ⚠️ (LINE ส่งไม่ออก)':'');
  emailOwners_(subj, m+(err?('\n\n─────────────\n⚠️ ส่งเข้า LINE ไม่สำเร็จ: '+err):''));
}

// [แก้ 17/08/26] ทดสอบเฉพาะ LINE (ไม่ยิงอีเมลซ้ำ) + บอกผลชัดเจน
function testPushOwner(){
  var m=buildDailyMsg_();
  if(!m){ Logger.log('❌ ไม่มีข้อมูลรายวัน — รัน backfillPos() ก่อน'); return; }
  Logger.log(m);
  Logger.log('─────────────');
  var err=pushOwner_(m);
  Logger.log(err ? ('🔴 LINE ไม่เข้า: '+err) : '🎉 LINE เข้าเรียบร้อย — จบ');
}

// ===== ตั้งเวลาอัตโนมัติ ตี 1:00 ทุกวัน (หลัง POS ส่งเมล 00:30 เผื่อ 30 นาที) — รันครั้งเดียว =====
function setupDailyTrigger(){
  ScriptApp.getProjectTriggers().forEach(function(t){var h=t.getHandlerFunction();
    if(h==='importPosReports'||h==='sendWeeklyAlert') ScriptApp.deleteTrigger(t);});
  // ดึง POS ตี 1 + ลองซ้ำ ตี 2/3/4/5 — เผื่อรอบตี 1 พลาดด้วยเหตุใดก็ตาม (ไม่ยิง / สะดุดชั่วคราว / อีเมลเข้าช้า)
  // importPosReports กันทำซ้ำเอง (เช็ค LAST_IMPORTED_EMAIL_MS) → รอบที่ import แล้วจะข้ามก่อน OCR ไม่เปลืองโควต้า
  [1,2,3,4,5].forEach(function(hr){
    ScriptApp.newTrigger('importPosReports').timeBased().atHour(hr).nearMinute(0).everyDays(1).create();
  });
  ScriptApp.newTrigger('sendWeeklyAlert').timeBased().onWeekDay(ScriptApp.WeekDay.MONDAY).atHour(9).nearMinute(0).create(); // สรุปรายสัปดาห์ จันทร์ 9 โมง
  Logger.log('✅ ตั้งเวลา: ดึง POS ตี 1–5 (ลองซ้ำจนสำเร็จ) · สรุปรายสัปดาห์ จันทร์ 9 โมง');
}

// ===== 🩺 ปุ่มเดียว: บอกว่าทำไม POS ไม่ลง + กู้วันที่ขาด + ตั้งตัวซ่อมอัตโนมัติ =====
// ทำไมต้องมี (10-11 ต.ค. 69): เจ้าของแจ้ง "เมื่อคืนอีเมลสรุปยอดเข้าแล้ว แต่บอทแจ้งว่ายอด POS ไม่มี"
//   บอทขึ้น: ⚠️ ไม่เจอยอด POS ของวันที่ 2026-10-09 ในระบบ — เทียบไม่ได้
//
// 🔍 ไล่โค้ดแล้วตัดออกได้ 1 ข้อ: `payDays = b.days.map(...)` ใส่ **ทุกวัน** ลง payment_days
//    แม้ใบ BalanceCashDrawer อ่านไม่ได้ (payments={}) วันนั้นก็ยังมีแถว
//    → posday จะคืน cash/transfer/card = 0 ไม่ใช่ day:null
//    แปลว่า "ไม่เจอยอด POS" = **วันนั้นไม่มีใน pos_daily.json จริงๆ** = รอบนำเข้าไม่สำเร็จ
//    (ไม่ใช่แค่อ่านใบยอดเงินไม่ออก)
//
// ⚠️ ใบ Close Shift ของ 9/10 ปิดกะตอน 10/10 00:41 พิมพ์ 00:56 → อีเมลออกราวตี 1
//    trigger ตั้งไว้ ตี 1-5 (5 รอบ) ซึ่งควรจะทัน — เหลือ 3 ทางที่ยังเป็นไปได้ ต้องดูของจริง:
//    (1) ชนโควตา OCR  (2) ด่าน LAST_IMPORTED_EMAIL_MS กันเอาไว้  (3) หาอีเมลไม่เจอ
//    ตัวนี้พิมพ์ทั้งสามอย่างออกมาให้เห็นพร้อมกัน จะได้ไม่ต้องเดาอีก
function fixPosNightly(){
  Logger.log('🩺 ตรวจเส้นนำเข้า POS รายคืน');
  Logger.log('═════════════════════════════');

  // ── 1) trigger ที่ตั้งไว้จริง ──
  // (Apps Script ไม่เปิดให้อ่าน 'ชั่วโมง' ของ trigger — ดูได้แค่ว่ามีกี่ตัว ชื่ออะไร)
  var byFn={};
  ScriptApp.getProjectTriggers().forEach(function(t){
    var h=t.getHandlerFunction(); byFn[h]=(byFn[h]||0)+1;
  });
  Logger.log('⏰ trigger ที่มีอยู่:');
  if(!Object.keys(byFn).length) Logger.log('   🔴 ไม่มี trigger เลย — นี่คือสาเหตุ (กด setupDailyTrigger)');
  Object.keys(byFn).forEach(function(h){ Logger.log('   • '+h+' × '+byFn[h]); });
  if(!byFn['importPosReports']) Logger.log('   🔴 ไม่มี importPosReports — POS จะไม่ลงเองเลย (กด setupDailyTrigger)');
  else if(byFn['importPosReports']<5) Logger.log('   ⚠️ importPosReports มีแค่ '+byFn['importPosReports']+' ตัว (ปกติ 5 ตัว ตี 1-5)');

  // ── 2) ด่านกันนำเข้าซ้ำ vs อีเมลใบใหม่ที่สุด ──
  var props=PropertiesService.getScriptProperties();
  var lastMs=Number(props.getProperty('LAST_IMPORTED_EMAIL_MS')||0);
  Logger.log('📌 อีเมลใบล่าสุดที่นำเข้าไปแล้ว: '+(lastMs?new Date(lastMs):'(ยังไม่เคย)'));
  var s=findLatestPdf_('SaleReport');
  if(!s) Logger.log('🔴 หาไฟล์ SaleReport ในเมลไม่เจอเลย (กรอบค้น newer_than:35d, 40 เธรด)');
  else {
    Logger.log('📧 SaleReport ใบใหม่ที่สุดในเมล: "'+s.name+'" (เข้ามา '+new Date(s.time)+')');
    if(lastMs && s.time<=lastMs)
      Logger.log('   ⛔ ใบนี้ถูกนำเข้าไปแล้ว → รอบถัดไปจะข้าม (ถ้ามีวันขาด ต้องใช้ fillMissingDays เท่านั้น)');
    else
      Logger.log('   ✅ ใบนี้ยังไม่ถูกนำเข้า → รอบ trigger ถัดไปจะหยิบไปทำ');
  }

  // ── 3) 7 วันล่าสุดมีครบไหม ──
  var daily=loadDaily_(), have={};
  daily.forEach(function(d){ if(d.date) have[d.date]=true; });
  var today=new Date(), line=[];
  for(var i=1;i<=7;i++){
    var dt=new Date(today.getTime()-i*86400000);
    var iso=Utilities.formatDate(dt,'GMT+7','yyyy-MM-dd');
    line.push(iso.slice(5)+(have[iso]?' ✅':' ❌'));
  }
  Logger.log('📅 7 วันล่าสุดใน pos_daily.json: '+line.join('  '));
  Logger.log('═════════════════════════════');

  // ── 4) กู้วันที่ขาดเดี๋ยวนี้ ──
  Logger.log('🔧 กู้วันที่ขาด...');
  try { fillMissingDays(); }
  catch(e){ Logger.log('❌ กู้ไม่สำเร็จรอบนี้: '+e); }

  // ── 5) ตั้งตัวซ่อมอัตโนมัติทุกเช้า ──
  Logger.log('═════════════════════════════');
  setupDailyRepair();
}


// ===== 🛠️ ตัวซ่อมอัตโนมัติทุกเช้า — ถูกต้องไม่ว่าคืนนั้นพลาดเพราะอะไร =====
// trigger ตี 1-5 แก้ได้แค่ "รอบนั้นยิงพลาด" แต่แก้ไม่ได้เลยถ้า **อีเมลมาหลังตี 5**
// หรือชนโควตา OCR ทั้ง 5 รอบ — วันนั้นจะถูกข้ามถาวร เพราะคืนถัดไป
// findLatestPdf_ จะเห็นแต่ใบใหม่กว่า ไม่มีใครย้อนกลับไปเก็บวันที่ตกหล่น
// fillMissingDays มองจาก "วันไหนไม่มีในไฟล์" ไม่ได้มองจากอีเมล → เก็บตกได้ทุกกรณี
var DAILY_REPAIR_FN = 'dailyRepair';

function setupDailyRepair(){
  var n=0;
  ScriptApp.getProjectTriggers().forEach(function(t){
    if(t.getHandlerFunction()===DAILY_REPAIR_FN){ ScriptApp.deleteTrigger(t); n++; }
  });
  ScriptApp.newTrigger(DAILY_REPAIR_FN).timeBased().atHour(7).nearMinute(0).everyDays(1).create();
  Logger.log('🛠️ ตั้งตัวซ่อมอัตโนมัติแล้ว — ทุกเช้า ~7 โมง จะไล่เก็บวันที่ขาดให้เอง'+
             (n?' (ลบตัวเก่า '+n+' ตัว)':''));
  Logger.log('   เลือก 7 โมง เพราะพ้นช่วง trigger ปกติ (ตี 1-5) และพ้นเวลาที่อีเมลมาช้าแล้ว');
}

// ตัวที่ trigger เรียกทุกเช้า — ไม่ต้องกดเอง
// 📌 จบแบบ "โยน error" ถ้ายังขาด เพื่อให้ Apps Script ส่งเมลแจ้งเจ้าของเอง
//    (เงียบแล้วไม่มีใครรู้ = ปัญหาเดิมที่เพิ่งเจอ · log ที่ไม่มีคนเปิดอ่าน ไม่ต่างจากไม่มี log)
function dailyRepair(){
  var before=_missingDays_().all;
  var inc0=_incompleteDays_();
  if(inc0.gaveup.length)
    Logger.log('🟠 วันที่มาไม่ครบและเลิกพยายามแล้ว: '+inc0.gaveup.join(', ')+
               ' — ต้องใช้ตาคน (ไม่เตือนซ้ำทุกเช้า · QA ยังถือรายการไว้เป็น 🟠)');
  if(!before.length && !inc0.todo.length){
    Logger.log('✅ ไม่มีวันที่ขาด และไม่มีวันที่มาไม่ครบ');
    return;                       // 🔴 มีแต่ของที่เลิกพยายามแล้ว = ไม่ throw (เตือนทุกวันเรื่องที่เครื่องแก้ไม่ได้ = ไม่มีใครเชื่ออีก)
  }
  if(before.length){
    Logger.log('🔧 ซ่อมประจำวัน — ขาด '+before.length+' วัน: '+before.join(', '));
    try { fillMissingDays(); } catch(e){ Logger.log('❌ '+e); }
  }
  var inc1={still:inc0.todo, gaveup:inc0.gaveup};
  if(inc0.todo.length){
    // fillMissingDays ข้างบนเรียก _fillIncompleteDays_ ไปแล้วถ้ามีวันขาด — เรียกอีกรอบไม่เสียหาย
    // (ตัวมันเช็คจากไฟล์จริงทุกครั้ง · ครบแล้วจะไม่มีอะไรให้ทำ)
    Logger.log('🔧 ซ่อมวันที่มาไม่ครบ '+inc0.todo.length+' วัน');
    try { var r=_fillIncompleteDays_(); inc1={still:r.still||[], gaveup:r.gaveup||[]}; }
    catch(e){ Logger.log('❌ ซ่อมวันที่มาไม่ครบพัง: '+e); }
  }
  var left=_missingDays_().all;
  if(!left.length && !inc1.still.length){
    Logger.log('✅ เก็บครบแล้ว');
    if(inc1.gaveup.length) Logger.log('🟠 ยังเหลือวันที่เลิกพยายามแล้ว: '+inc1.gaveup.join(', '));
    return;
  }
  var why=[];
  if(left.length) why.push('ขาดข้อมูล POS '+left.length+' วัน: '+left.join(', '));
  if(inc1.still.length) why.push('วันที่ข้อมูลไม่ครบ (ไม่มีวิธีชำระ หรืออ่านใบไม่สำเร็จ) '+inc1.still.length+' วัน: '+inc1.still.join(', '));
  throw new Error(why.join(' · ') +
                  ' — เปิด Apps Script > การดำเนินการ ดู log ว่าติดอะไร ' +
                  '(ถ้าเป็นวันร้านหยุด ให้ใส่ใน CLOSED_DAYS)');
}

function testFetch() {
  var r = UrlFetchApp.fetch('https://www.google.com', {muteHttpExceptions:true});
  Logger.log('external_request OK: ' + r.getResponseCode());
}


// ==========================================================================
//  QA ตรวจความถูกต้องของข้อมูล POS  (จุด 2-4 ของแผน QA · §3.45)
//  🔴 อ่านอย่างเดียว ห้ามเขียนข้อมูลเด็ดขาด — ตัวตรวจที่แก้ของที่ตรวจเองไม่ใช่ตัวตรวจ
//  ตรวจได้โดย "ไม่ต้องมีอีเมล" ทั้ง 3 จุด:
//    จุด 4  ใบต้องบวกลบกันเองได้         → จับ OCR อ่านเลขเพี้ยนโดยไม่ต้องมีแหล่งที่สอง
//    จุด 3  ข้อมูลที่บอทเห็น vs ที่มีจริง  → จับการจับคู่ช่องเงิน/วันที่บอทมองไม่เห็น
//    จุด 2  pos_daily.json ↔ saisang_data.json → จับ rebuildMonths_ รวมเดือนเพี้ยน/ทำวันหาย
// ==========================================================================

var QA_PAY_TOL   = 5;        // พื้นขั้นต่ำ — ต่างน้อยกว่านี้ไม่สนใจเลย (ปัดเศษรายหมวด)
// 🪤 บทเรียน 21 ต.ค.: เดิมใช้แต่เกณฑ์บาท → ฟ้องแดง 18 วันจาก 110 วัน
//   เจาะดู 10/11 แล้วพบว่าเลขทุกตัวสะอาด ทศนิยมครบ (52,797.8) ไม่ใช่ OCR เพี้ยน
//   ต้นเหตุคือ "เทียบผิดคู่": วิธีชำระรวม = Paid on sale · ผลบวกหมวด = Total Sale By Group
//   สองบรรทัดนี้ใบไม่ได้บังคับให้เท่ากัน ต่างด้วยปัดเศษบิล/ค่าบริการ/มัดจำ
//   (ใบ 13 ส.ค. ต่าง 0.50 ก็เรื่องเดียวกัน) → ต่างระดับ 0.1-2% เป็นเรื่องปกติของเอกสาร
// → ไม่มี pay_total: ใช้เปอร์เซ็นต์ตัด · มี pay_total: เทียบในใบเดียวกันได้ ใช้เกณฑ์แน่น
var QA_PAY_PCT   = 0.025;    // ไม่มียอดรวมในใบ → ต่างเกิน 2.5% ของยอดขายถึงนับว่าผิดจริง
var QA_PAY_TOTAL_TOL = 20;   // มียอดรวมในใบ → เทียบในใบเดียวกัน ต่างได้แค่ปัดเศษ
var QA_ROLLUP_TOL= 0.5;      // ยอดรวมเดือน vs ผลบวกรายวัน — คนละทางคำนวณ ต่างได้แค่ปัดทศนิยม
var QA_MAX_SHOW  = 12;       // โชว์กี่รายการใน log (ที่เหลือบอกเป็นจำนวน) — log ยาวเกินคือ log ที่ไม่มีใครอ่าน
var QA_PAY_KEYS  = ['เงินสด','เงินโอน','บัตรเครดิต','ค้างชำระ','อื่นๆ'];
var QA_BOT_KEYS  = ['เงินสด','เงินโอน','บัตรเครดิต'];   // 3 ช่องเดียวที่ action=posday ส่งให้บอท

function _qaSum_(o, keys){
  var t=0; (keys||Object.keys(o||{})).forEach(function(k){ t+=Number((o||{})[k]||0); }); return t;
}
function _qaDaySales_(d){
  return (d.sales||[]).reduce(function(a,c){ return a+Number(c.amount||0); }, 0);
}

/** ตรวจทั้งชุด → คืน array ของ {level,code,date,msg} · level: 'แดง' = ผิดแน่/ข้อมูลหาย · 'เหลือง' = ต้องให้คนดู
 *  ไม่แตะ Drive ไม่แตะ Gmail — รับ data เข้ามาเฉยๆ จึงเทสต์ด้วย node ได้ทั้งหมด */
var _qaGaveUpSet_={};

function qaFindings_(daily, months){
  daily=daily||[]; months=months||[];
  // อ่านรายการ "วันที่ตัวซ่อมเลิกพยายามแล้ว" ครั้งเดียว — QA อ่านอย่างเดียว ไม่เขียน
  _qaGaveUpSet_={};
  try { (_incompleteDays_(daily).gaveup||[]).forEach(function(x){ _qaGaveUpSet_[x]=true; }); }
  catch(e){ _qaGaveUpSet_={}; }
  var f=[], add=function(level,code,date,msg){ f.push({level:level,code:code,date:date||'',msg:msg}); };

  // ───────── จุด 4 + 3 : ตรวจรายวันจาก pos_daily.json ─────────
  var seen={};
  daily.forEach(function(d){
    var dt=d.date||'(ไม่มีวันที่)';
    if(seen[dt]) add('แดง','DUP_DAY',dt,'วันนี้มีซ้ำใน pos_daily.json → rebuildMonths_ จะบวกซ้ำทั้งวัน');
    seen[dt]=true;

    var pm=d.payments||{}, keys=Object.keys(pm);
    var sales=_qaDaySales_(d);

    // ชื่อช่องแปลกปลอม = ตัวแกะ/OCR เพี้ยน → เงินไปนอนในช่องที่ action=posday ไม่ส่งให้บอท
    // และโผล่เป็นแถววิธีชำระเงินปลอมบนแดชบอร์ด · มีเงินติดอยู่ = แดง (ของใหม่ที่ไม่ควรมี)
    // ต่างจาก HIDDEN_PAY ข้างล่างที่เป็นช่องรู้จักและมีทุกวัน = ช่องว่างเชิงดีไซน์ ไม่ใช่ของพัง
    keys.forEach(function(k){
      if(QA_PAY_KEYS.indexOf(k)<0){
        var amt=Number(pm[k]||0);
        add(amt?'แดง':'เหลือง','PAY_KEY',dt,'มีช่องชำระเงินที่ไม่รู้จัก: "'+k+'" = '+Math.round(amt).toLocaleString()+
            (amt?' → เงินก้อนนี้บอทไม่เห็น และโผล่เป็นวิธีชำระเงินปลอมบนแดชบอร์ด':' (ยอด 0 ไม่มีเงินติดอยู่)'));
      }
      if(Number(pm[k]||0)<0) add('แดง','PAY_NEG',dt,'ช่อง "'+k+'" ติดลบ ('+pm[k]+') — ช่อง "รับ" ติดลบไม่ได้');
    });

    if((d.ocr_fail||[]).length)
      add((_qaGaveUpSet_||{})[dt]===true?'เหลือง':'แดง','OCR_FAIL',dt,
          'มีใบในเมลแต่อ่านไม่สำเร็จ ('+d.ocr_fail.join(', ')+') → ตัวเลขส่วนนั้นคือ "ไม่ทราบ" ไม่ใช่ 0');
    if(!keys.length){
      // ยอดขายรู้แล้วแต่ไม่มีวิธีชำระ → action=posday คืน day:null → บอทบอก "ไม่มียอด POS"
      // ทั้งที่ยอดขายอยู่ในระบบแล้ว (อาการเดียวกับเคส 9/10 ที่เจ้าของแจ้ง)
      if(sales>0){
        // เลิกพยายามกู้แล้ว = เครื่องแก้ไม่ได้ ต้องใช้ตาคน → 🟠 (รายงานไว้ ไม่ส่งเมลทุกเช้า)
        // ยังไม่เลิก = ตัวซ่อมควรเก็บได้คืนนี้ → 🔴 ให้มีเมลเตือน
        var gaveup = (_qaGaveUpSet_||{})[dt] === true;
        add(gaveup?'เหลือง':'แดง','NO_PAY',dt,'มียอดขาย '+Math.round(sales).toLocaleString()+' แต่ไม่มีวิธีชำระเลย '+
            '→ บอทจะรายงานว่า "ไม่มียอด POS" ทั้งที่ข้อมูลมีอยู่'+
            (gaveup?(' · ลองกู้ครบ '+NOPAY_MAX_TRIES+' ครั้งแล้วไม่สำเร็จ — ใบ BalanceCashDrawer ของวันนั้นน่าจะไม่มีในเมล ต้องใช้ตาคน'):''));
      }
    } else {
      // จุด 4: ตรวจทานในใบเดียวกัน
      var pay=_qaSum_(pm);   // ⚠️ ทุกช่อง ไม่ใช่แค่ช่องที่รู้จัก — เงินคือเงินไม่ว่าป้ายจะเขียนว่าอะไร
                             // ชื่อช่องผิดเป็นงานของ PAY_KEY
      var ptot=(d.pay_total===undefined||d.pay_total===null)?null:Number(d.pay_total);
      if(ptot!==null){
        // ✅ ของจริง: เทียบผลบวกวิธีชำระกับ "ยอดรวมที่ใบพิมพ์ไว้เอง" — ต่างกัน = อ่านเลขผิดแน่
        var dt2=pay-ptot;
        if(Math.abs(dt2)>QA_PAY_TOTAL_TOL)
          add('แดง','PAY_SUM',dt,'ผลบวกวิธีชำระ '+Math.round(pay).toLocaleString()+
                                 ' ≠ ยอดรวมที่ใบพิมพ์ไว้ '+Math.round(ptot).toLocaleString()+
                                 ' (ต่าง '+Math.round(dt2).toLocaleString()+') — ตรวจทานในใบเดียวกันไม่ผ่าน อ่านเลขผิดอย่างน้อย 1 ช่อง');
      } else if(sales>0){
        // ยังไม่มียอดรวมในใบ (ข้อมูลที่นำเข้าก่อน 21 ต.ค.) → เทียบกับผลบวกหมวดได้แบบหยาบเท่านั้น
        var diff=pay-sales, pct=Math.abs(diff)/sales;
        if(Math.abs(diff)>QA_PAY_TOL && pct>QA_PAY_PCT)
          add('แดง','PAY_SUM',dt,'วิธีชำระรวม '+Math.round(pay).toLocaleString()+
                                 ' vs ผลบวกหมวด '+Math.round(sales).toLocaleString()+
                                 ' ต่าง '+Math.round(diff).toLocaleString()+' ('+(pct*100).toFixed(1)+'%) '+
                                 '— มากเกินกว่าจะเป็นปัดเศษ/ค่าบริการ · เจาะดูด้วย qaDay(\''+dt+'\') ก่อนสรุป '+
                                 '(ยังไม่ฟันธงสาเหตุ: อาจลงผิดวัน · ลูกหนี้มาจ่าย · หมวดขาดหาย · อ่านเลขผิด)');
        else if(Math.abs(diff)>QA_PAY_TOL)
          add('เหลือง','PAY_SUM_SMALL',dt,'วิธีชำระรวมต่างจากผลบวกหมวด '+Math.round(diff).toLocaleString()+
                                 ' ('+(pct*100).toFixed(1)+'%) — อธิบายได้ด้วยปัดเศษบิล/ค่าบริการ/มัดจำ '+
                                 'ที่ตัวแกะยังไม่เก็บ (ยอดรวมในใบจะเก็บตั้งแต่ที่นำเข้าใหม่)');
      }
      // จุด 3: เงินที่อยู่ในช่องที่บอท "ไม่เคยเอาไปเทียบ"
      var hidden=_qaSum_(pm, ['ค้างชำระ','อื่นๆ']);
      if(hidden>0) add('เหลือง','HIDDEN_PAY',dt,'มีเงิน '+Math.round(hidden).toLocaleString()+
                                                ' ในช่องค้างชำระ/อื่นๆ ที่ action=posday ไม่ส่งให้บอท → การเทียบสมุดจดมือไม่ครบยอดนี้');
    }
    if(d.period && _ymOfPeriod_(d.period) && String(dt).slice(0,7)!==_ymOfPeriod_(d.period))
      add('แดง','PERIOD_MISMATCH',dt,'วันที่กับงวดไม่ตรงกัน (งวด "'+d.period+'") → ยอดไปโผล่ผิดเดือนบนแดชบอร์ด');
  });

  // ───────── จุด 2 : pos_daily.json ↔ saisang_data.json ─────────
  var inMonthPay={}, inMonthTot={};
  months.forEach(function(m){
    (m.payment_days||[]).forEach(function(p){ inMonthPay[p.date]=m.period; });
    (m.daily_totals||[]).forEach(function(t){ inMonthTot[t.date]=m.period; });

    // 🪤 เดือนที่นำเข้าจากใบ "รายเดือน" (buildMonth_/writeMonth_ — เช่น ม.ค.-มิ.ย. 69 ที่อัปมือ)
    //   ไม่มี daily_totals/payment_days โดยธรรมชาติ และ writeMonths_ ตั้งใจคงไว้ไม่ทับ
    //   ฟ้องว่า 'ผลบวกรายวัน 0' = เตือนหลอก 11 เรื่องรวดในการกวาดรอบแรก (เจอจริง 21 ต.ค.)
    //   → ไม่มีรายวันเลย = บอกเฉยๆ ว่าตรวจรายวันไม่ได้ · มีบางส่วนแล้วไม่ตรง = ของจริง
    var hasDays=((m.daily_totals||[]).length>0)||((m.payment_days||[]).length>0);
    if(!hasDays){
      add('เหลือง','MONTH_NO_DAYS',m.period,'มาจากใบรายเดือน (ไม่มีข้อมูลรายวัน) → ตรวจทาน "รวมเดือน vs รายวัน" ไม่ได้');
    }
    // ชื่อช่องชำระเงินระดับเดือนที่ไม่ถูกแปลงด้วย PAY_MAP → เงินไปนอนใต้ป้ายที่ไม่มีใครอ่าน
    (m.payment_methods||[]).forEach(function(x){
      if(QA_PAY_KEYS.indexOf(x.method)<0)
        add(Number(x.amount||0)?'แดง':'เหลือง','PAY_KEY_MONTH',m.period,
            'ช่องชำระเงิน "'+x.method+'" = '+Math.round(x.amount||0).toLocaleString()+
            ' ไม่ได้ถูกแปลงเป็นชื่อไทยด้วย PAY_MAP → โค้ดที่อ่าน "เงินโอน" ของเดือนนี้จะได้ 0');
    });
    if(!hasDays) return;   // เดือนรายเดือน — เช็ครายวันข้างล่างใช้ไม่ได้

    // ยอดรวมเดือน ต้องเท่าผลบวกรายวัน (คนละทางคำนวณในฟังก์ชันเดียวกัน — ต่างกันคือรวมเพี้ยน)
    var sumDays=(m.daily_totals||[]).reduce(function(a,t){ return a+Number(t.sales||0); },0);
    if(Math.abs(Number(m.total_sales||0)-sumDays)>QA_ROLLUP_TOL)
      add('แดง','MONTH_SUM',m.period,'ยอดขายรวมเดือน '+Math.round(m.total_sales||0).toLocaleString()+
                                     ' ≠ ผลบวกรายวัน '+Math.round(sumDays).toLocaleString());

    // payment_methods (รวมเดือน) ต้องเท่าผลบวก payment_days รายวัน ทีละช่อง
    var byM={}; (m.payment_methods||[]).forEach(function(x){ byM[x.method]=Number(x.amount||0); });
    var acc={}; (m.payment_days||[]).forEach(function(p){
      Object.keys(p.payments||{}).forEach(function(k){ acc[k]=(acc[k]||0)+Number(p.payments[k]||0); }); });
    var allK={}; Object.keys(byM).forEach(function(k){allK[k]=1;}); Object.keys(acc).forEach(function(k){allK[k]=1;});
    Object.keys(allK).forEach(function(k){
      if(Math.abs((byM[k]||0)-(acc[k]||0))>QA_ROLLUP_TOL)
        add('แดง','PAY_ROLLUP',m.period,'ช่อง "'+k+'" รวมเดือน '+Math.round(byM[k]||0).toLocaleString()+
                                        ' ≠ ผลบวกรายวัน '+Math.round(acc[k]||0).toLocaleString());
    });
  });

  Object.keys(seen).forEach(function(dt){
    if(!inMonthPay[dt] && !inMonthTot[dt])
      add('แดง','LOST_DAY',dt,'มีใน pos_daily.json แต่หายไปจาก saisang_data.json → แดชบอร์ดกับบอทมองไม่เห็นวันนี้');
    else if(!inMonthTot[dt])
      add('แดง','NO_SALES',dt,'ไม่มีใน daily_totals → action=posday จะคืน sales=0 ซึ่งอ่านว่า "ขายได้ 0" ไม่ใช่ "ไม่รู้"');
    else if(!inMonthPay[dt])
      add('แดง','NO_PAYDAY',dt,'ไม่มีใน payment_days → action=posday คืน day:null บอทเทียบยอดไม่ได้');
  });
  Object.keys(inMonthPay).forEach(function(dt){
    if(!seen[dt]) add('เหลือง','ORPHAN_DAY',dt,'อยู่ใน saisang_data.json แต่ไม่มีใน pos_daily.json แล้ว (ข้อมูลค้างจากรอบก่อน)');
  });

  f.sort(function(a,b){ return (a.date<b.date?1:(a.date>b.date?-1:0)); });   // วันล่าสุดก่อน
  return f;
}

function _qaBaht_(msg){
  // ดึงยอดเงินก้อนแรกในข้อความออกมารวม (ใช้สรุปว่า 'ทั้งกองนี้เป็นเงินเท่าไหร่')
  var m=String(msg||'').match(/(\d[\d,]*)/);
  return m?Number(m[1].replace(/,/g,'')):0;
}

/** รายงานแบบ "รวมกลุ่มตามรหัส" — 108 บรรทัดที่พูดเรื่องเดียวกันคือ log ที่ไม่มีใครอ่าน
 *  showAll=true → กางทุกรายการ (ใช้ตอนกวาดรอบแรก) · ปกติโชว์ตัวอย่างกลุ่มละไม่กี่รายการ */
function _qaReport_(f, showAll){
  var red=f.filter(function(x){return x.level==='แดง';});
  var yel=f.filter(function(x){return x.level==='เหลือง';});
  Logger.log('🔎 QA ข้อมูล POS — 🔴 '+red.length+' เรื่อง · 🟠 '+yel.length+' เรื่อง');
  [['🔴',red],['🟠',yel]].forEach(function(g){
    var by={}, order=[];
    g[1].forEach(function(x){ if(!by[x.code]){by[x.code]=[]; order.push(x.code);} by[x.code].push(x); });
    order.forEach(function(code){
      var arr=by[code], baht=arr.reduce(function(a,x){return a+_qaBaht_(x.msg);},0);
      Logger.log('  '+g[0]+' ['+code+'] '+arr.length+' รายการ'+(baht?(' · รวม ~'+baht.toLocaleString()+' บาท'):''));
      var show=showAll?arr.length:Math.min(arr.length, code==='HIDDEN_PAY'?2:QA_MAX_SHOW);
      arr.slice(0,show).forEach(function(x){ Logger.log('        '+(x.date||'-')+' — '+x.msg); });
      if(arr.length>show) Logger.log('        ...อีก '+(arr.length-show)+' รายการ (กาง: qaPosDataAll())');
    });
  });
  return {red:red, yellow:yel};
}

/** ปุ่มกดตรวจเอง — รันเมื่อไหร่ก็ได้ ไม่แก้ข้อมูลอะไรเลย */
function qaPosData(showAll){
  var daily=loadDaily_();
  var f0=getFile_();
  var months=[];
  if(f0){ try{ months=JSON.parse(f0.getBlob().getDataAsString('UTF-8'))||[]; }catch(e){ months=[]; } }
  if(!Array.isArray(months)) months=[];
  Logger.log('ข้อมูลที่ตรวจ: pos_daily '+daily.length+' วัน · saisang_data '+months.length+' เดือน');
  if(!daily.length && !months.length){
    Logger.log('⚠️ ไม่มีข้อมูลให้ตรวจเลย — เช็คว่าอยู่บัญชี saiyangsoi และโฟลเดอร์ "'+FOLDER_NAME+'" ถูกต้อง');
    return {red:[], yellow:[]};
  }
  return _qaReport_(qaFindings_(daily, months), showAll);
}

/** กางทุกรายการ — ใช้ตอนกวาดรอบแรก/ตามเรื่องแดงให้ครบ */
function qaPosDataAll(){ return qaPosData(true); }

/** เจาะดูวันเดียวว่าตัวเลขมาจากไหน — เรื่องเงินห้ามเดา ต้องเห็นของจริงก่อนตัดสิน
 *  ใช้ตอน PAY_SUM ฟ้องว่าบวกลบไม่ลงตัว แล้วต้องรู้ว่าช่องไหนเพี้ยน
 *  วิธีใช้: แก้บรรทัด QA_DAY ด้านล่างเป็นวันที่ต้องการ แล้วกดรัน qaDayRun */
var QA_DAY='2026-10-11';
function qaDayRun(){ return qaDay(QA_DAY); }
function qaDay(iso){
  var d=null; loadDaily_().forEach(function(x){ if(x.date===iso) d=x; });
  if(!d){ Logger.log('❌ ไม่มีวันที่ '+iso+' ใน pos_daily.json'); return null; }
  Logger.log('📅 '+iso+'  (งวด '+(d.period||'-')+')');
  var pm=d.payments||{}, pay=0;
  Logger.log('— วิธีชำระเงิน —');
  Object.keys(pm).forEach(function(k){ pay+=Number(pm[k]||0);
    Logger.log('   '+k+' = '+Number(pm[k]||0).toLocaleString()); });
  Logger.log('   รวมวิธีชำระ = '+Math.round(pay).toLocaleString());
  var sales=0;
  Logger.log('— ยอดขายรายหมวด —');
  (d.sales||[]).forEach(function(c){ sales+=Number(c.amount||0);
    Logger.log('   '+c.category+' = '+Number(c.amount||0).toLocaleString()); });
  Logger.log('   รวมยอดขาย = '+Math.round(sales).toLocaleString());
  Logger.log('— ส่วนต่าง —');
  Logger.log('   วิธีชำระ − ยอดขาย = '+Math.round(pay-sales).toLocaleString()+
             ' (เกณฑ์ที่ยอมรับ '+QA_PAY_TOL+' บาท)');
  var v=d.voids||{};
  Logger.log('— ตัวเลขที่อาจอธิบายส่วนต่างได้ (ยกเลิก/ลบ/คืน/ส่วนลด) —');
  Logger.log('   ยกเลิก '+Number(v.cancelled||0).toLocaleString()+
             ' · ลบ '+Number(v.deleted||0).toLocaleString()+
             ' · คืน '+Number(v.returns||0).toLocaleString()+
             ' · ส่วนลด '+Number(v.discount||0).toLocaleString());
  Logger.log('   จำนวนบิล '+(d.bills||0));
  return {date:iso, pay:pay, sales:sales, diff:pay-sales, payments:pm, voids:v};
}

var QA_DAILY_FN='dailyQa';

/** ตรวจทุกเช้า — เจอ 🔴 แล้ว throw เพื่อให้ Apps Script ส่งเมลแจ้งเจ้าของเอง
 *  (log ที่ไม่มีคนเปิดอ่าน ไม่ต่างจากไม่มี log — บทเรียนเดียวกับ dailyRepair §3.40)
 *  🟠 ไม่ throw: มันคือ "ต้องให้คนดู" ไม่ใช่ "ผิดแน่" · เตือนทุกวันเรื่องที่ไม่ผิด = ไม่มีใครเชื่ออีก */
function dailyQa(){
  var r=qaPosData();
  if(!r.red.length){ Logger.log('✅ QA ผ่าน ไม่มีเรื่องแดง'); return; }
  var head=r.red.slice(0,5).map(function(x){ return x.date+' ['+x.code+']'; }).join(', ');
  throw new Error('QA ข้อมูล POS เจอปัญหา '+r.red.length+' เรื่อง: '+head+
                  (r.red.length>5?(' ...อีก '+(r.red.length-5)):'')+
                  ' — เปิด Apps Script > การดำเนินการ แล้วรัน qaPosData() ดูรายละเอียด');
}

/** ตั้งตรวจทุกเช้า 08:00 (หลัง dailyRepair 07:00 เก็บวันที่ขาดเสร็จแล้ว) · กดซ้ำไม่ซ้อน */
function setupDailyQa(){
  ScriptApp.getProjectTriggers().forEach(function(t){
    if(t.getHandlerFunction()===QA_DAILY_FN) ScriptApp.deleteTrigger(t);   // ลบแค่ตัวของตัวเอง
  });
  ScriptApp.newTrigger(QA_DAILY_FN).timeBased().atHour(8).nearMinute(10).everyDays(1).create();
  Logger.log('✅ ตั้ง '+QA_DAILY_FN+' ทุกวัน ~08:10 แล้ว (เจอเรื่องแดงจะมีเมลเข้า)');
}
