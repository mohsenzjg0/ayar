/* Run «عیار»'s own render functions outside a browser.
 *
 * The browser suite is the real check, and it needs a real chromium. This is
 * the cheap half: the card builders are pure string functions, so they can be
 * called against a stub DOM and their OUTPUT read. It catches the class of
 * mistake that a syntax check cannot — a function that throws the first time
 * it runs, a field that renders empty, a number that comes out rounded.
 *
 * Usage: node scripts/_gold_render_probe.js  (needs the extracted inline JS)
 */
'use strict';

const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(
  path.join(__dirname, '..', 'public', 'gold.html'), 'utf8');
const blocks = html.match(/<script>\n([\s\S]*?)\n<\/script>/g) || [];
const src = blocks.map(b => b.replace(/^<script>\n/, '')
                             .replace(/\n<\/script>$/, '')).join('\n');

/* ── the smallest DOM the file will start against ─────────────────────── */
function el(){
  const e = {
    style:{ setProperty(){}, }, classList:{
      add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    children:[], childNodes:[], value:'', textContent:'', innerHTML:'',
    scrollTop:0, scrollHeight:0, clientWidth:0, scrollWidth:0, offsetWidth:0,
    offsetHeight:0, offsetParent:null,
    appendChild(){}, removeChild(){}, setAttribute(){}, removeAttribute(){},
    getAttribute(){ return null; }, addEventListener(){},
    querySelector(){ return null; }, querySelectorAll(){ return []; },
    closest(){ return null; }, contains(){ return false; },
    getBoundingClientRect(){
      return { top:0, left:0, width:0, height:0, bottom:0, right:0 }; },
    focus(){}, blur(){}, click(){}, insertBefore(){},
  };
  return e;
}
const doc = {
  documentElement: el(), body: el(), head: el(),
  addEventListener(){}, removeEventListener(){},
  /* The file wires listeners onto a handful of elements at load time; they
     have to exist or the module never finishes evaluating. */
  _by:{}, getElementById(id){
    return (this._by[id] = this._by[id] || el()); },
  querySelector(){ return null; }, querySelectorAll(){ return []; },
  createElement(){ return el(); }, createTextNode(){ return el(); },
  cookie:'', readyState:'complete',
};
global.document = doc;
global.window = {
  addEventListener(){}, removeEventListener(){},
  matchMedia(){ return { matches:false, addListener(){} }; },
  requestAnimationFrame(f){ return 0; },
  location:{ pathname:'/apps/gold/', href:'', replace(){} },
  history:{ pushState(){}, back(){}, state:null },
  innerWidth:390, innerHeight:844,
};
for (const k of Object.keys(global.window)) global[k] = global.window[k];
/* Node 22 exposes a read-only `navigator` getter on the global. */
Object.defineProperty(global, 'navigator', {
  value: { vibrate(){}, userAgent:'probe' }, configurable: true, writable: true });
global.localStorage = { getItem(){ return null; }, setItem(){},
                        removeItem(){} };
global.fetch = () => Promise.resolve({ ok:true, status:200,
                                       json:() => Promise.resolve({ ok:true }) });
global.requestAnimationFrame = f => 0;
global.setTimeout = setTimeout;
global.PointerEvent = function(){};

/* The file is `"use strict"` at top level and declares with `var`, so it has
 * to be evaluated in the global scope for the probe to reach its functions. */
const vm = require('vm');
vm.runInThisContext(src, { filename: 'gold.inline.js' });

/* ── the fixture ──────────────────────────────────────────────────────── */
S.data = {
  settings:{ currency:'ریال', gram18:7000000, purity:750 },
  customers:[], items:[], banks:[], cats:[], txns:[], currencies:{ USD:'دلار' },
  customer_kinds:['مشتری','همکار'], position:{}, balance:{}, rates:[],
};

let pass = 0; const fails = [];
function check(name, cond, detail){
  if (cond) { pass++; console.log('  ✓ ' + name); }
  else { fails.push(name); console.log('  ✗ ' + name + '  → '
                                       + JSON.stringify(detail)); }
}

console.log('\n── سطر گردش حساب ─────────────────────────────────────────');
const row = {
  id: 7, kind:'sell', title:'فروش', day:'2026-08-24',
  weight:12.34, purity:750, rate:97_000_000, trade:'item',
  total:1_234_567_890,
  money: 1_234_567_890, gold: 0, pend: 0, unit:'',
  run_money: 2_100_500_000, run_gold: 12.345,
  bank_name:'', delivered:0, tag:'',
};
const out = stmtRow(row);
check('دو خطِ مشخصات دارد', (out.match(/class="t2"/g) || []).length === 2, out);
check('مظنه کامل نوشته می‌شود و گرد نمی‌شود',
      out.indexOf('مظنه') >= 0 && out.indexOf('میلیون') < 0,
      out.slice(out.indexOf('مظنه'), out.indexOf('مظنه') + 60));
check('عیار روی خط دوم هست', out.indexOf('عیار') >= 0);
check('مانده‌ی ریالی کامل است',
      out.indexOf(money(2_100_500_000)) >= 0, money(2_100_500_000));
check('مانده‌ی وزنی هم هست', out.indexOf(gr(12.345) + ' گرم') >= 0);
check('تیک انتخاب همیشه در متن هست', out.indexOf('data-act="pick"') >= 0);
check('و بدون حالت انتخاب، تیک‌خورده نیست', out.indexOf('class="pk on"') < 0);
PICK.ids[7] = true;
check('و با انتخاب، تیک می‌خورد', stmtRow(row).indexOf('pk on') >= 0);
PICK.ids = {};

console.log('\n── جمع زندهٔ سطرهای انتخابی ─────────────────');
const paid = {
  id:8, kind:'money_in', title:'واریز', day:'2026-08-25',
  weight:0, purity:0, rate:0, trade:'', total:234_567_890,
  money:-234_567_890, gold:2.5, pend:0, unit:'',
  run_money:1_000_000_000, run_gold:2.5,
};
S.statement = [row, paid];
PICK.ids = {7:true, 8:true};
const sums = pickTotals();
check('جمع ستون مبلغ هر دو سطر را می‌شمارد',
      sums.columnMoney === 1_469_135_780, sums);
check('جمع ستون وزن از خود معامله می‌آید',
      Math.abs(sums.columnWeight - 12.34) < 0.0001, sums);
check('پول بدهکار و طلبکار جدا و خالص هم تفریق می‌شوند',
      sums.moneyDebt === 1_234_567_890
      && sums.moneyCredit === 234_567_890
      && sums.money === 1_000_000_000, sums);
check('وزن بدهکار و طلبکار هم جداست',
      sums.goldDebt === 2.5 && sums.goldCredit === 0
      && sums.gold === 2.5, sums);
const summary = pickSummaryHTML();
check('خلاصه در خود صفحه هر چهار معنا را می‌گوید',
      summary.indexOf('جمع ستون مبلغ') >= 0
      && summary.indexOf('جمع ستون وزن') >= 0
      && summary.indexOf('بدهکار') >= 0
      && summary.indexOf('طلبکار') >= 0, summary);
PICK.ids = {};
S.statement = [];

console.log('\n── کارت مشتری، پیش از رسیدن جواب ─────────────────────────');
const cust = { id:3, name:'کاظمی', kind:'مشتری', money:-5_000_000,
               gold:2.5, pend:{}, open_money:0, open_gold:0 };
S.data.customers = [cust];
const card = custCard(3, cust, null);
check('اسم مشتری همان لحظه روی کارت است', card.indexOf('کاظمی') >= 0);
check('و هر دو ترازو', card.indexOf('حساب پولی') >= 0
      && card.indexOf('حساب وزنی') >= 0);
check('و می‌گوید طلبکار است', card.indexOf('طلبکار') >= 0);
check('جای سطرها خالی نگه داشته شده', card.indexOf('id="custrows"') >= 0
      && card.indexOf('class="skel"') >= 0);
check('دکمهٔ تسویهٔ وزن هم آمده (چون وزن دارد)',
      card.indexOf('settle-sheet') >= 0);
const filled = custCard(3, cust, { money:-5_000_000, gold:2.5, pend:{},
                                   rows:[row], total_rows:4 });
check('و با رسیدن جواب، سطر می‌نشیند', filled.indexOf('row stmt') >= 0);
check('و شمارنده هم درست است',
      filled.indexOf('گردش حساب (' + gr(1) + ' از ' + gr(4) + ')') >= 0,
      custCount({ rows:[row], total_rows:4 }));

console.log('\n── مانده اول دوره، بی کیبوردِ منفی ───────────────────────');
const f = openField('پول', 'cu_om', -5_000_000);
check('مبلغ بدون منها در جعبه می‌نشیند', f.indexOf('value="5000000"') >= 0, f);
check('و سمتِ «طلبکار» از قبل روشن است',
      f.indexOf('data-v="-1" class="on"') >= 0, f);
check('سمتِ مثبت برای مانده‌ی مثبت',
      openField('پول','cu_om',400).indexOf('data-v="1" class="on"') >= 0);
/* The whole point of the switch: the number in the box is never negative, so
   the sign has to come from somewhere a thumb can reach. */
document.getElementById('cu_om').value = '5,000,000';
CUSIDE.cu_om = -1;
check('«طلبکار است» مانده را منفی می‌کند', openVal('cu_om') === -5000000,
      openVal('cu_om'));
CUSIDE.cu_om = 1;
check('و «بدهکار است» مثبتش می‌کند', openVal('cu_om') === 5000000,
      openVal('cu_om'));
/* …and a minus that got in anyway wins over the switch: somebody who managed
   to type one meant it. */
document.getElementById('cu_om').value = '-400';
check('منهای تایپ‌شده هم محترم است', openVal('cu_om') === -400,
      openVal('cu_om'));

console.log('\n── تاریخچهٔ جنس ──────────────────────────────────────────');
const coin = { id:11, name:'ربع ۸۶', cls:'coin', count:7, weight:2.03,
               purity:900, archived:0 };
S.data.items = [coin];
const hc = itemHistCard(coin, null);
check('موجودیِ الان بالای کارت است', hc.indexOf('الان روی قفسه') >= 0);
check('و بازهٔ تاریخِ خودش را دارد', hc.indexOf('data-ctx="item"') >= 0);
check('و جای سطرها خالی است', hc.indexOf('id="ithrows"') >= 0);
const hrows = itemHistRows({ counted:true, total_rows:2, rows:[
  { id:1, kind:'buy', day:'2026-08-01', customer_name:'امیر', moved:10,
    pend:0, run:10, weight:0, purity:0 },
  { id:2, kind:'sell', day:'2026-08-20', customer_name:'کاظمی', moved:0,
    pend:-2, run:7, weight:0, purity:0 },
]});
check('طرفِ معامله اولِ سطر است', hrows.indexOf('امیر') >= 0
      && hrows.indexOf('کاظمی') >= 0);
/* `signed()` wraps the sign and the digits in an LTR isolate and leaves the
   Persian word outside it — see the note on that function — so the run in the
   markup is «⁦+۱۰⁩ عدد», not «+۱۰ عدد». Asserting the un-isolated string was
   asserting a bug. */
check('ورودی با علامت مثبت', hrows.indexOf('+' + gr(10)) >= 0
      && hrows.indexOf(gr(10) + '\u2069 عدد') >= 0, hrows);
check('و تحویل‌نشده را صدا می‌زند', hrows.indexOf('هنوز تحویل نشده') >= 0);
check('و مانده‌ی قفسه روی هر سطر هست', hrows.indexOf('مانده') >= 0);

console.log('\n── بخش سرمایه‌گذاران ─────────────────────────────────────');
const investor = { id:21, customer_id:3, customer_name:'علی', direction:'pay',
  principal_unit:'gold', principal_qty:50, principal_fa:'طلای ۷۵۰',
  principal_suffix:'گرم', profit_mode:'fixed', profit_value:1,
  profit_unit:'gold', monthly_profit:1, profit_fa:'طلای ۷۵۰',
  profit_suffix:'گرم', next_due_day:'2026-08-28', days_left:0, active:1,
  settlements:[], settlement_count:0, note:'قرارداد تست' };
S.data.investments = [investor];
S.data.investment_summary = {active:1,pay:1,receive:0,due:1,soon:0};
const iview = viewInvestments(S.data);
check('قرارداد، اصل و سود ماهانه را کنار هم نشان می‌دهد',
      iview.indexOf('اصل:') >= 0 && iview.indexOf('۱') >= 0
      && iview.indexOf('سود هر ماه') < 0, iview);
check('سررسید امروز با متن روشن دیده می‌شود',
      iview.indexOf('امروز سررسید است') >= 0, iview);
check('جهت پرداخت سود قرمز و صریح است',
      iview.indexOf('پرداخت') >= 0 && iview.indexOf('neg') >= 0, iview);
S.data.customers = [{id:3,name:'علی',money:0,gold:-100,pend:{}}];
const assets = investmentAssets(S.data.customers[0],'gold',0);
check('فرم از مانده ۱۰۰ گرمی فقط ۵۰ گرم آزاد نشان می‌دهد',
      assets.indexOf(qty(50)) >= 0 && assets.indexOf('آزاد') >= 0, assets);
const protectedTxn = Object.assign({}, paid, {investment_settlement_id:9});
check('سند سود سپرده به جزئیات تسویه می‌رود، نه ویرایش آزاد',
      txnRow(protectedTxn).indexOf('investment-settlement-open') >= 0);

console.log('\n══════════════════════════════════════════════════════════');
console.log('  ' + pass + ' گذشت، ' + fails.length + ' افتاد');
if (fails.length) { fails.forEach(f => console.log('   ✗ ' + f));
                    process.exit(1); }
/* The real app now keeps its market quote fresh with a long-lived interval.
   Browsers own that lifecycle; this VM render probe has finished its work and
   must not stay alive just because the extracted script registered a timer. */
process.exit(0);
