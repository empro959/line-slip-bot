// วิธีรัน:  node dashboard/test_daily_repair.js   (จากรากรีโป)
// .gs ไม่มี CI — รันมือก่อน paste ขึ้น Apps Script ทุกครั้งที่แก้ตัวซ่อมอัตโนมัติ
const fs=require('fs'), vm=require('vm');
const src=fs.readFileSync('dashboard/Code_full.gs','utf8');
let fails=0, logs=[];
const chk=(n,c,x)=>{ if(c) console.log('  ✅ '+n); else {fails++; console.log('  ❌ '+n+(x?'  → '+x:''));} };

function ctxFor(o){
  const triggers=(o.triggers||[]).slice(), props=Object.assign({}, o.props||{});
  const c={ console,
    Logger:{log:m=>logs.push(String(m))},
    Utilities:{formatDate:(d,tz,f)=>new Date(d).toISOString().slice(0,10), getUuid:()=>'x', sleep:()=>{}},
    PropertiesService:{getScriptProperties:()=>({
      getProperty:k=>(k in props?props[k]:null), setProperty:(k,v)=>{props[k]=v;}, deleteProperty:k=>{delete props[k];}})},
    ScriptApp:{ getProjectTriggers:()=>triggers.slice(),
      deleteTrigger:t=>{const i=triggers.indexOf(t); if(i>=0)triggers.splice(i,1);},
      newTrigger:fn=>({timeBased:()=>({atHour:()=>({nearMinute:()=>({everyDays:()=>({create:()=>{
        const t={getHandlerFunction:()=>fn}; triggers.push(t); return t;}})})}),
        everyHours:()=>({create:()=>{const t={getHandlerFunction:()=>fn}; triggers.push(t); return t;}})})})},
    _t:triggers, _p:props };
  vm.createContext(c); vm.runInContext(src, c);
  c._missingDays_=()=>({rows:[], all:o.missing(), first:'2026-10-01'});
  c.fillMissingDays=()=>{ logs.push('[fillMissingDays]'); return o.fill&&o.fill(); };
  c.loadDaily_=()=>(o.dailyNow?o.dailyNow():(o.daily||[]));
  // สตับเส้นนำเข้า/เขียน เพื่อทดสอบ "วันที่มาไม่ครบ" โดยไม่แตะ Drive/Gmail จริง
  c._importPosOneDate_=(iso)=>{ logs.push('[import]'+iso); if(o.onImport) o.onImport(iso); };
  c.writeMonths_=()=>{ logs.push('[writeMonths]'); };
  c.rebuildMonths_=()=>[];
  c.fetchSlipMap_=()=>({});
  c.rebuildNow=()=>{};
  c.findLatestPdf_=()=>o.latest===undefined?{name:'SaleReport_09102026.pdf',time:Date.parse('2026-10-10T01:29:00Z')}:o.latest;
  return c;
}

console.log('1) setupDailyRepair ตั้ง trigger 1 ตัว · กดซ้ำไม่ซ้อน');
{ logs=[]; const c=ctxFor({missing:()=>[]});
  c.setupDailyRepair(); c.setupDailyRepair(); c.setupDailyRepair();
  const mine=c._t.filter(t=>t.getHandlerFunction()==='dailyRepair');
  chk('มี dailyRepair ตัวเดียว', mine.length===1, mine.length); }

console.log('2) setupDailyRepair ห้ามลบ trigger ตัวอื่น');
{ logs=[]; const imp={getHandlerFunction:()=>'importPosReports'};
  const wk={getHandlerFunction:()=>'sendWeeklyAlert'};
  const c=ctxFor({missing:()=>[], triggers:[imp,wk]});
  c.setupDailyRepair();
  chk('importPosReports ยังอยู่', c._t.indexOf(imp)>=0);
  chk('sendWeeklyAlert ยังอยู่', c._t.indexOf(wk)>=0); }

console.log('3) dailyRepair: ไม่มีวันขาด → เงียบ ไม่ throw');
{ logs=[]; const c=ctxFor({missing:()=>[]});
  let threw=false; try{ c.dailyRepair(); }catch(e){ threw=true; }
  chk('ไม่ throw', !threw);
  chk('ไม่เรียก fillMissingDays', !logs.join('').includes('[fillMissingDays]')); }

console.log('4) dailyRepair: กู้ครบ → ไม่ throw');
{ logs=[]; let left=['2026-10-09'];
  const c=ctxFor({missing:()=>left, fill:()=>{ left=[]; }});
  let threw=false; try{ c.dailyRepair(); }catch(e){ threw=true; }
  chk('ไม่ throw', !threw);
  chk('บอกว่าเก็บครบ', logs.join('').includes('เก็บครบแล้ว')); }

console.log('5) dailyRepair: ยังขาด → ต้อง throw (ให้ Apps Script ส่งเมลแจ้ง ห้ามเงียบ)');
{ logs=[]; let left=['2026-10-09','2026-10-10'];
  const c=ctxFor({missing:()=>left});
  let msg=''; try{ c.dailyRepair(); }catch(e){ msg=String(e.message||e); }
  chk('throw จริง', !!msg, msg);
  chk('บอกวันที่ขาดในข้อความ', msg.includes('2026-10-09') && msg.includes('2026-10-10'), msg);
  chk('บอกทางแก้ถ้าเป็นวันร้านหยุด', msg.includes('CLOSED_DAYS')); }

console.log('6) dailyRepair: fillMissingDays พัง → ยังต้อง throw ไม่กลืนเงียบ');
{ logs=[]; let left=['2026-10-09'];
  const c=ctxFor({missing:()=>left, fill:()=>{ throw new Error('OCR quota'); }});
  let msg=''; try{ c.dailyRepair(); }catch(e){ msg=String(e.message||e); }
  chk('throw จริง', !!msg, msg);
  chk('log เก็บ error ไว้', logs.join('').includes('OCR quota')); }

console.log('7) fixPosNightly: ด่านกันซ้ำบล็อกอยู่ → ต้องบอกออกมา');
{ logs=[]; const c=ctxFor({missing:()=>[], props:{LAST_IMPORTED_EMAIL_MS:String(Date.parse('2026-10-11T00:00:00Z'))}});
  c.fixPosNightly();
  chk('เตือนว่าใบนี้นำเข้าไปแล้ว', logs.join('').includes('ถูกนำเข้าไปแล้ว')); }

console.log('8) fixPosNightly: ไม่มี trigger importPosReports → ต้องฟ้อง');
{ logs=[]; const c=ctxFor({missing:()=>[]});
  c.fixPosNightly();
  chk('ฟ้องว่าไม่มี importPosReports', logs.join('').includes('ไม่มี importPosReports')); }

console.log('9) fixPosNightly: หาอีเมลไม่เจอ → ต้องฟ้อง');
{ logs=[]; const c=ctxFor({missing:()=>[], latest:null});
  c.fixPosNightly();
  chk('ฟ้องว่าหาไฟล์ SaleReport ไม่เจอ', logs.join('').includes('หาไฟล์ SaleReport ในเมลไม่เจอ')); }

console.log('10) fixPosNightly ต้องตั้งตัวซ่อมให้ด้วยในตัวเดียว');
{ logs=[]; const c=ctxFor({missing:()=>[]});
  c.fixPosNightly();
  chk('มี dailyRepair แล้ว', c._t.some(t=>t.getHandlerFunction()==='dailyRepair')); }

// ═══ "วันที่มาไม่ครบ" — QA เจอ 14/09 ที่ตัวซ่อมมองไม่เห็นตลอดกาล (§3.46) ═══
const DAY_NOPAY={date:'2026-09-14',period:'กันยายน 2569',payments:{},sales:[{category:'ส้มตำ',amount:34926}]};
const DAY_OK   ={date:'2026-09-15',period:'กันยายน 2569',payments:{'เงินสด':100},sales:[{category:'ส้มตำ',amount:100}]};

console.log('11) _incompleteDays_: มียอดขายแต่ไม่มีวิธีชำระ → todo · วันครบ → ไม่นับ');
{ const c=ctxFor({missing:()=>[], daily:[DAY_NOPAY,DAY_OK]});
  const r=c._incompleteDays_();
  chk('เจอ 14/09', r.todo.join()==='2026-09-14', JSON.stringify(r));
  chk('ไม่นับวันที่ครบ', r.todo.indexOf('2026-09-15')<0); }

console.log('12) ยอดขาย 0 + ไม่มีวิธีชำระ → ไม่นับ (ไม่มีข้อมูลเลย คนละโรค)');
{ const c=ctxFor({missing:()=>[], daily:[{date:'2026-09-20',payments:{},sales:[]}]});
  chk('ไม่นับ', c._incompleteDays_().todo.length===0); }

console.log('13) expenses=null แต่มีวิธีชำระ → ไม่นับ (ตั้งใจ · กู้ใหม่ก็ยัง null = วนเปล่า)');
{ const c=ctxFor({missing:()=>[], daily:[{date:'2026-09-21',payments:{'เงินสด':5},expenses:null,sales:[{category:'ก',amount:5}]}]});
  chk('ไม่นับ', c._incompleteDays_().todo.length===0); }

console.log('14) ลองกู้ครบโควตาแล้ว → ไป gaveup ไม่ใช่ todo (ห้ามวนกู้ตลอดกาล)');
{ const c=ctxFor({missing:()=>[], daily:[DAY_NOPAY], props:{POS_NOPAY_TRIES:'{"2026-09-14":3}'}});
  const r=c._incompleteDays_();
  chk('ไม่อยู่ใน todo', r.todo.length===0, JSON.stringify(r));
  chk('อยู่ใน gaveup', r.gaveup.join()==='2026-09-14'); }

console.log('15) _fillIncompleteDays_: เรียกตัวนำเข้า + นับครั้งที่พยายาม');
{ logs=[]; const c=ctxFor({missing:()=>[], daily:[DAY_NOPAY]});
  c._fillIncompleteDays_();
  chk('เรียกตัวนำเข้าของวันนั้น', logs.join().indexOf('[import]2026-09-14')>=0, logs.join(' | '));
  chk('จดครั้งที่พยายาม = 1', JSON.parse(c._p.POS_NOPAY_TRIES||'{}')['2026-09-14']===1, c._p.POS_NOPAY_TRIES); }

console.log('16) กู้สำเร็จ → ล้างตัวนับ + สร้างเดือนใหม่');
{ logs=[]; let data=[JSON.parse(JSON.stringify(DAY_NOPAY))];
  const c=ctxFor({missing:()=>[], dailyNow:()=>data,
    onImport:()=>{ data=[Object.assign({},DAY_NOPAY,{payments:{'เงินสด':34926}})]; }});
  const r=c._fillIncompleteDays_();
  chk('นับว่าสำเร็จ 1 วัน', r.done===1, JSON.stringify(r));
  chk('ล้างตัวนับแล้ว', !JSON.parse(c._p.POS_NOPAY_TRIES||'{}')['2026-09-14'], c._p.POS_NOPAY_TRIES);
  chk('สร้างข้อมูลเดือนใหม่', logs.join().indexOf('[writeMonths]')>=0); }

console.log('17) dailyRepair: ไม่มีวันขาด แต่มีวันมาไม่ครบ → ต้องลองกู้ และ throw ถ้ายังไม่ครบ');
{ logs=[]; const c=ctxFor({missing:()=>[], daily:[DAY_NOPAY]});
  let msg=''; try{ c.dailyRepair(); }catch(e){ msg=String(e.message||e); }
  chk('ลองกู้จริง', logs.join().indexOf('[import]2026-09-14')>=0);
  chk('throw จริง', !!msg, msg);
  chk('ข้อความบอกว่าเป็นโรค "ไม่มีวิธีชำระ"', msg.indexOf('ไม่มีวิธีชำระ')>=0, msg); }

console.log('18) dailyRepair: เหลือแต่วันที่เลิกพยายามแล้ว → ห้าม throw แต่ต้องรายงาน');
{ logs=[]; const c=ctxFor({missing:()=>[], daily:[DAY_NOPAY], props:{POS_NOPAY_TRIES:'{"2026-09-14":3}'}});
  let msg=''; try{ c.dailyRepair(); }catch(e){ msg=String(e.message||e); }
  chk('ไม่ throw (ไม่เตือนทุกเช้าเรื่องที่เครื่องแก้ไม่ได้)', !msg, msg);
  chk('ยังรายงานใน log', logs.join().indexOf('เลิกพยายามแล้ว')>=0, logs.join(' | '));
  chk('ไม่เรียกตัวนำเข้าซ้ำ', logs.join().indexOf('[import]')<0); }

console.log('19) dailyRepair: กู้วันมาไม่ครบสำเร็จ → ไม่ throw');
{ logs=[]; let data=[JSON.parse(JSON.stringify(DAY_NOPAY))];
  const c=ctxFor({missing:()=>[], dailyNow:()=>data,
    onImport:()=>{ data=[Object.assign({},DAY_NOPAY,{payments:{'เงินสด':34926}})]; }});
  let msg=''; try{ c.dailyRepair(); }catch(e){ msg=String(e.message||e); }
  chk('ไม่ throw', !msg, msg);
  chk('บอกว่าเก็บครบแล้ว', logs.join().indexOf('เก็บครบแล้ว')>=0); }

console.log('20) ทิศกลับ: ไม่มีทั้งวันขาดและวันมาไม่ครบ → เงียบ ไม่ throw ไม่เรียกอะไร');
{ logs=[]; const c=ctxFor({missing:()=>[], daily:[DAY_OK]});
  let msg=''; try{ c.dailyRepair(); }catch(e){ msg=String(e.message||e); }
  chk('ไม่ throw', !msg, msg);
  chk('ไม่เรียกตัวนำเข้า', logs.join().indexOf('[import]')<0);
  chk('ไม่เรียก fillMissingDays', logs.join().indexOf('[fillMissingDays]')<0); }

// ═══ fillMissingDays ตัวจริง + _missingDays_ ตัวจริง (พบ 23 พ.ย. 69: "กู้สำเร็จ 3 · เหลือขาด 3") ═══
// สตับแค่ขอบ Drive/Gmail — ตัวนับและ CLOSED_DAYS ต้องเป็นของจริง
function ctxReal(o){
  const c={ console, Logger:{log:m=>logs.push(String(m))},
    PropertiesService:{getScriptProperties:()=>({getProperty:()=>null,setProperty:()=>{},deleteProperty:()=>{}})} };
  vm.createContext(c); vm.runInContext(src, c);
  c.loadDaily_=()=>o.data();
  c._importPosOneDate_=(iso)=>{ logs.push('[import]'+iso); if(o.onImport) o.onImport(iso); };
  c.rebuildNow=()=>{ logs.push('[rebuildNow]'); };
  c._fillIncompleteDays_=()=>({done:0, still:[], gaveup:[]});
  return c;
}
// ต.ค.+พ.ย. 2026 ครบทุกวัน ยกเว้นวันที่ส่งมา
const monthsExcept=(skip)=>{ const out=[];
  [['2026-10',31],['2026-11',30]].forEach(([ym,n])=>{ for(let d=1;d<=n;d++){
    const k=ym+'-'+('0'+d).slice(-2); if(skip.indexOf(k)<0) out.push({date:k}); }});
  return out; };

console.log('21) CLOSED_DAYS: 26 ต.ค. หยุด · 5 พ.ย. และ 18 พ.ย. ร้านเปิด ห้ามอยู่ในลิสต์');
{ const c=ctxReal({data:()=>[]});
  const cd=vm.runInContext('CLOSED_DAYS', c);
  chk('มี 2026-10-26', cd.indexOf('2026-10-26')>=0, cd.join());
  chk('ไม่มี 2026-11-05', cd.indexOf('2026-11-05')<0);
  chk('ไม่มี 2026-11-18', cd.indexOf('2026-11-18')<0); }

console.log('22) _missingDays_ จริง: 26 ต.ค. = วันหยุด ไม่ใช่วันขาด · 5/18 พ.ย. ยังขาด');
{ const c=ctxReal({data:()=>monthsExcept(['2026-10-26','2026-11-05','2026-11-18'])});
  const r=c._missingDays_();
  chk('ขาดแค่ 5 กับ 18 พ.ย.', r.all.join()==='2026-11-05,2026-11-18', r.all.join());
  chk('26 ต.ค. ไปอยู่ช่อง closed', r.rows.some(x=>x.closed.indexOf('2026-10-26')>=0)); }

console.log('23) fillMissingDays: หาเมลไม่เจอ → ต้องนับ "กู้สำเร็จ 0" และไม่ rebuild');
{ logs=[]; const c=ctxReal({data:()=>monthsExcept(['2026-11-05','2026-11-18'])});
  c.fillMissingDays();
  const L=logs.join(' | ');
  chk('เรียกนำเข้าทั้ง 2 วัน', L.includes('[import]2026-11-05') && L.includes('[import]2026-11-18'), L);
  chk('สรุป กู้สำเร็จ 0 วัน', L.includes('กู้สำเร็จ 0 วัน · เหลือขาดอีก 2 วัน'), L);
  chk('ไม่ rebuild เปล่าๆ', !L.includes('[rebuildNow]')); }

console.log('24) ทิศกลับ: กู้ได้ 1 ใน 2 วัน → นับ 1 และ rebuild');
{ logs=[]; let data=monthsExcept(['2026-11-05','2026-11-18']);
  const c=ctxReal({data:()=>data,
    onImport:iso=>{ if(iso==='2026-11-05') data=data.concat([{date:iso}]); }});
  c.fillMissingDays();
  const L=logs.join(' | ');
  chk('สรุป กู้สำเร็จ 1 วัน', L.includes('กู้สำเร็จ 1 วัน · เหลือขาดอีก 1 วัน'), L);
  chk('rebuild 1 ครั้ง', (L.match(/\[rebuildNow\]/g)||[]).length===1, L); }

// ═══ ใบมีในเมลแต่อ่านไม่สำเร็จ → "ไม่ทราบ" ไม่ใช่ 0 (เคสจริง 18/11 · พบ 2 ธ.ค. 69) ═══
// เรียก _importPosOneDate_ / pdfToText_ / _fillIncompleteDays_ / rebuildMonths_ ตัวจริง · สตับแค่ Drive/เมล/ตัวแกะข้อความ
function ctxOcr(o){
  const props={}; let data=(o.daily||[]).slice();
  const att=n=>({getName:()=>n, copyBlob:()=>n});
  const c={ console, Logger:{log:m=>logs.push(String(m))},
    Utilities:{getUuid:()=>'x', sleep:()=>{}, formatDate:()=>''},
    PropertiesService:{getScriptProperties:()=>({getProperty:k=>(k in props?props[k]:null),setProperty:(k,v)=>{props[k]=v;},deleteProperty:k=>{delete props[k];}})},
    Drive:{Files:{insert:(m,blob)=>{ const e=(o.bad()||{})[blob.split('_')[0]]; if(e&&e!=='blank') throw new Error(e); return {id:blob}; }, remove:()=>{}}},
    DocumentApp:{openById:id=>({getBody:()=>({getText:()=>((o.bad()||{})[id.split('_')[0]]==='blank'?' ':id)})})},
    _p:props };
  vm.createContext(c); vm.runInContext(src, c);
  const files=o.files||['SaleReport_1.PDF','PayoutReport_1.PDF','BalanceCashDrawer_1.PDF','SalesSummaryReportByCustomer_1.PDF'];
  c._findPosMsg_=()=>({how:'หัวเรื่อง', msg:{getSubject:()=>'s', getDate:()=>'d', getAttachments:()=>files.map(att)}});
  c.dailyDate_=()=>({key:'2026-11-18', period:'พฤศจิกายน 2569'});
  c.parseSale_=()=>({cats:[{category:'ส้มตำ',amount:45755.3}]});
  c.parsePayout_=()=>({records:[{category:'วัตถุดิบ',amount:55938.5}]});
  c.parseBalance_=()=>({'เงินสด':45755.3}); c.parseBalanceTotal_=()=>45755.3; c.parseBalanceZones_=()=>({});
  c.parseSaleItems_=()=>[]; c.parseVoids_=()=>({}); c.parseBills_=()=>7; c.parseCustomerCredit_=()=>[{name:'ก',amount:1}];
  c.loadDaily_=()=>data; c.saveDaily_=d=>{data=d;}; c.fetchSlipMap_=()=>({});
  c.writeMonths_=m=>{ c._months=m; };
  c._day=()=>data.find(x=>x.date==='2026-11-18');
  return c;
}
const QUOTA='User rate limit exceeded for OCR';

console.log('25) Payout ชนโควตา วันใหม่ → ค่าใช้จ่าย = ไม่ทราบ ไม่ใช่ 0 · dashboard ก็ต้องไม่ทราบ');
{ logs=[]; const c=ctxOcr({bad:()=>({PayoutReport:QUOTA})});
  c._importPosOneDate_('2026-11-18');
  chk('expenses = null', c._day().expenses===null, JSON.stringify(c._day().expenses));
  chk('จดว่าอ่าน pay ไม่สำเร็จ', (c._day().ocr_fail||[]).join()==='pay', JSON.stringify(c._day().ocr_fail));
  chk('log ไม่โกหกว่าไม่มีไฟล์', !logs.join().includes('ไม่มี PayoutReport ในอีเมลนี้'));
  const t=c._months[0].daily_totals[0];
  chk('dashboard: expenses/profit = null', t.expenses===null && t.profit===null, JSON.stringify(t));
  chk('อยู่ในคิวกู้ แม้วิธีชำระครบ', c._incompleteDays_().todo.join()==='2026-11-18'); }

console.log('26) ใบลูกค้าอ่านไม่ได้ → บิล/ลูกหนี้ = null · rebuild ไม่พัง');
{ logs=[]; const c=ctxOcr({bad:()=>({SalesSummaryReportByCustomer:QUOTA})});
  c._importPosOneDate_('2026-11-18');
  chk('บิล/ลูกหนี้ = null', c._day().bills===null && c._day().credit===null);
  chk('rebuild ผ่าน', !!c._months); }

console.log('27) รอบหน้าอ่านได้ครบ → เลขจริงเข้า ธงหาย ออกจากคิว');
{ logs=[]; let bad={PayoutReport:QUOTA,BalanceCashDrawer:QUOTA,SalesSummaryReportByCustomer:QUOTA};
  const c=ctxOcr({bad:()=>bad});
  c._importPosOneDate_('2026-11-18'); chk('ธง 3 ใบ', c._day().ocr_fail.length===3, JSON.stringify(c._day().ocr_fail));
  bad={}; c._fillIncompleteDays_();
  chk('ค่าใช้จ่ายจริง', c._day().expenses[0].amount===55938.5);
  chk('บิลจริง', c._day().bills===7);
  chk('ธงหาย', !c._day().ocr_fail);
  chk('ออกจากคิว', c._incompleteDays_().todo.length===0); }

console.log('28) เศษโค้ดเก่า expenses=[] + Payout อ่านไม่ได้อีก → ต้องเป็นไม่ทราบ ไม่ค้างที่ 0');
{ logs=[]; const c=ctxOcr({daily:[{date:'2026-11-18',period:'พฤศจิกายน 2569',sales:[{category:'ส',amount:1}],expenses:[],payments:{}}], bad:()=>({PayoutReport:QUOTA})});
  c._importPosOneDate_('2026-11-18');
  chk('expenses = null', c._day().expenses===null); }

console.log('29) ทิศกลับ: มีค่าเดิมที่เชื่อได้ → คงไว้ ไม่ติดธง');
{ logs=[]; const c=ctxOcr({daily:[{date:'2026-11-18',period:'พฤศจิกายน 2569',sales:[{category:'ส',amount:1}],expenses:[{category:'x',amount:9}],payments:{'เงินสด':1},bills:3,credit:[]}],
    bad:()=>({PayoutReport:QUOTA,BalanceCashDrawer:QUOTA,SalesSummaryReportByCustomer:QUOTA})});
  c._importPosOneDate_('2026-11-18'); const d=c._day();
  chk('คงค่าใช้จ่าย/วิธีชำระ/บิล', d.expenses[0].amount===9 && d.payments['เงินสด']===1 && d.bills===3, JSON.stringify(d));
  chk('ไม่ติดธง', !d.ocr_fail); }

console.log('30) ทิศกลับ: ไม่มีไฟล์ Payout ในเมลจริงๆ → เหมือนเดิม ([]) ไม่ติดธง');
{ logs=[]; const c=ctxOcr({files:['SaleReport_1.PDF','BalanceCashDrawer_1.PDF','SalesSummaryReportByCustomer_1.PDF'], bad:()=>({})});
  c._importPosOneDate_('2026-11-18');
  chk('[] และไม่มีธง', Array.isArray(c._day().expenses) && !c._day().ocr_fail); }

console.log('31) ชนโควตาไม่นับครั้ง · ใบเสียจริงนับแล้วเลิกที่ 3');
{ logs=[]; let bad={PayoutReport:QUOTA}; const c=ctxOcr({bad:()=>bad});
  c._importPosOneDate_('2026-11-18');
  for(let i=0;i<5;i++) c._fillIncompleteDays_();
  chk('โควตา 5 รอบ ยังอยู่ในคิว', c._incompleteDays_().todo.length===1, c._p.POS_NOPAY_TRIES);
  bad={PayoutReport:'blank'};
  for(let i=0;i<3;i++) c._fillIncompleteDays_();
  chk('ใบว่าง 3 รอบ → gaveup', c._incompleteDays_().gaveup.length===1, c._p.POS_NOPAY_TRIES);
  chk('ยังเป็นไม่ทราบ ไม่ใช่ 0', c._day().expenses===null);
  chk('QA ถือเป็นเหลือง', c.qaFindings_([c._day()],[]).some(x=>x.code==='OCR_FAIL'&&x.level==='เหลือง')); }

console.log(fails? '\n🔴 ตก '+fails+' เคส' : '\n🟢 ผ่านทุกเคส');
process.exit(fails?1:0);
