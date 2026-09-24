#!/usr/bin/env python3
"""«عیار AI» — the pulse is arithmetic, and only two people may open it.

Two halves, and they fail for very different reasons.

THE ENGINE. Every card on that screen is a claim about somebody's money, so
nothing here asks «did a card appear». It plants a ledger with one of each
problem in it — a cheque past its date, a debtor over the limit he was given,
a shelf that went negative, a coin promised and never handed over, the same
purchase written twice on one morning — and then asks whether the finding is
the RIGHT one: the right money, the right grams, the right rows cited, and a
confidence that says how sure it is. It also checks the two guards that stop
the screen crying wolf: severity outranks size in the top three, and a shop
that sells the same ring every few days is not told it has fifty duplicates.

THE DOOR. This is a test-phase feature over a whole shop's books, so the gate
is tested from the outside: two named accounts get it, everybody else gets the
«به‌زودی» card they had yesterday, an expired plan gets nothing, an account
switched off gets nothing, and the admin standing inside somebody ELSE's
ledger gets nothing — that shop did not agree to be summarised.

No network. Nothing here calls Gemini: the model is stubbed where it is
needed, because what has to be true is that a model OUTAGE degrades the
screen rather than emptying it.

Run: python3 scripts/test-gold-ai.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

# The module reaches for `data/gold-shop.sqlite` under whatever base directory
# it is given, and the default is the REPO — which is the live ledger with real
# shopkeepers in it. Set before the import, never after.
TMP = tempfile.mkdtemp(prefix="gold-ai-test-")
os.environ["MOHSEN_BASE_DIR"] = TMP
os.environ["GOLD_RATE_ONLINE"] = "0"

from _test_server_harness import IsolatedServer   # noqa: E402
import gold_shop                                   # noqa: E402
import gold_ai                                     # noqa: E402

BAD = []
OWNER = 3


def check(name, ok, detail=""):
    print(("  ✓ " if ok else "  ✗ ") + name
          + (("  → " + str(detail)) if detail and not ok else ""))
    if not ok:
        BAD.append(name)


def find(body, check_key):
    for f in body["findings"]:
        if f["check"] == check_key:
            return f
    return None


# ══════════════════════════════════════════════════════════════════════════
# a ledger with one of everything wrong in it
# ══════════════════════════════════════════════════════════════════════════
def seed():
    import _gold_demo_fixture
    _gold_demo_fixture.seed(OWNER)
    conn = gold_shop.db()
    today = gold_shop.tehran_today()
    now = gold_shop.now_iso()

    def day(n):
        return (today - timedelta(days=n)).isoformat()

    cid = conn.execute("SELECT id FROM gs_customer WHERE owner=? ORDER BY id "
                       "LIMIT 1", (OWNER,)).fetchone()["id"]
    # چک: one long past its date, one due in three days, one bounced.
    for direction, due, status, amount in (
            ("in", day(20), "pending", 180_000_000),
            ("out", day(-3), "pending", 90_000_000),
            ("in", day(60), "returned", 55_000_000)):
        conn.execute(
            "INSERT INTO gs_cheque(customer_id,dir,amount,due_day,bank_name,"
            "serial,status,created_at,owner) VALUES(?,?,?,?,?,?,?,?,?)",
            (cid, direction, amount, due, "ملت", "8812", status, now, OWNER))
    # a contract whose profit day has gone by
    conn.execute(
        "INSERT INTO gs_investment(owner,customer_id,direction,principal_unit,"
        "principal_qty,profit_mode,profit_value,profit_unit,start_day,"
        "next_due_day,active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,"
        "1,?,?)",
        (OWNER, cid, "pay", "money", 500_000_000, "percent", 3.0, "money",
         day(120), day(9), now, now))
    # an old debtor, over the ceiling he was given, holding three coins he
    # was promised and never handed
    conn.execute("INSERT INTO gs_customer(name,kind,credit_limit,created_at,"
                 "owner) VALUES(?,?,?,?,?)",
                 ("حاج رضا", "همکار", 100_000_000, now, OWNER))
    old = conn.execute("SELECT id FROM gs_customer WHERE owner=? AND name=?",
                       (OWNER, "حاج رضا")).fetchone()["id"]
    conn.execute(
        "INSERT INTO gs_txn(ts,day,kind,customer_id,money,gold,total,title,"
        "created_at,owner) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (now, day(75), "sell", old, 320_000_000, 4.2, 320_000_000, "دستبند",
         now, OWNER))
    coin = conn.execute("SELECT id FROM gs_item WHERE owner=? AND cls='coin' "
                        "LIMIT 1", (OWNER,)).fetchone()
    conn.execute(
        "INSERT INTO gs_txn(ts,day,kind,customer_id,unit,pend,count,total,"
        "money,created_at,owner) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (now, day(70), "sell", old, "item:%d" % coin["id"], -3, 3,
         120_000_000, 120_000_000, now, OWNER))
    # a shelf that went below zero, and one nobody has touched since winter
    conn.execute("INSERT INTO gs_item(name,cls,purity,weight,created_at,owner) "
                 "VALUES(?,?,?,?,?,?)",
                 ("النگو ۷۵۰", "gold", 750, -12.5, now, OWNER))
    conn.execute("INSERT INTO gs_item(name,cls,purity,weight,created_at,owner) "
                 "VALUES(?,?,?,?,?,?)",
                 ("سرویس قدیمی", "gold", 750, 220.0, "2026-01-04", OWNER))
    conn.execute("INSERT INTO gs_bank(name,kind,opening,created_at,owner) "
                 "VALUES(?,?,?,?,?)",
                 ("کارت پاسارگاد", "bank", -8_000_000, now, OWNER))
    # the same purchase, twice, on one morning
    for _ in range(2):
        conn.execute(
            "INSERT INTO gs_txn(ts,day,kind,customer_id,money,total,title,"
            "created_at,owner) VALUES(?,?,?,?,?,?,?,?,?)",
            (now, day(2), "buy", cid, -47_000_000, 47_000_000, "خرید آبشده",
             now, OWNER))
    # …and the same ring sold every few days for a month, which is a HABIT
    for i in range(9):
        conn.execute(
            "INSERT INTO gs_txn(ts,day,kind,customer_id,money,total,title,"
            "created_at,owner) VALUES(?,?,?,?,?,?,?,?,?)",
            (now, day(4 + i * 3), "sell", cid, 9_500_000, 9_500_000,
             "حلقهٔ ساده", now, OWNER))
    # twelve invoices, one of them at a wage nobody in this shop charges,
    # three with the tax box left at zero, one with a big discount
    for i in range(12):
        wage = 0.12 if i < 11 else 0.55
        base = 100_000_000
        conn.execute(
            "INSERT INTO gs_txn(ts,day,kind,customer_id,gold_value,wage_amt,"
            "profit_amt,vat_amt,total,disc_amt,weight,purity,rate,trade,title,"
            "created_at,owner) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, day(30 + i), "sell", cid, base, base * wage, base * 0.07,
             0 if i > 8 else base * 0.019, base * 1.2,
             base * 0.09 if i == 3 else 0, 10.0, 750, 10_000_000, "item",
             "فاکتور %d" % i, now, OWNER))
    conn.commit()
    return {"customer": cid, "old": old, "coin": coin["id"]}


print("── نبض دفتر: هر بررسی، روی دفتری که همان اشکال را دارد ──────────────")
ids = seed()
body = gold_ai.pulse(OWNER)
check("هیچ بررسی‌ای نمی‌ترکد", not body["broken"], body["broken"])
check("همهٔ نُه خانوادهٔ بررسی اجرا شده‌اند", body["checks"] == 9, body["checks"])

expected = {
    "cheque_overdue": "چک سررسیدگذشته",
    "cheque_soon": "چک نزدیک سررسید",
    "cheque_returned": "چک برگشتی",
    "invest_overdue": "قرارداد سررسید گذشته",
    "credit_over": "رد شدن از سقف اعتبار",
    "recv_old": "بدهکار قدیمی",
    "gold_recv_old": "طلب وزنی قدیمی",
    "pend_old": "تعهد جنسی تحویل‌نشده",
    "stock_negative": "موجودی منفی",
    "idle_item": "سرمایهٔ خوابیده در یک قلم",
    "bank_negative": "ماندهٔ منفی بانک",
    "close_diff": "اختلاف بستن شب",
    "duplicate": "ثبت تکراری",
    "wage_odd": "اجرت غیرعادی",
    "vat_missing": "مالیات ثبت‌نشده",
    "discount_big": "تخفیف بزرگ",
    "concentration": "تمرکز سرمایه",
    "cash_idle": "نقد خوابیده",
}
for key, fa in expected.items():
    check("پیدا می‌کند: " + fa, find(body, key) is not None)

print("\n── عددها، نه فقط هشدارها ───────────────────────────────────────────")
cheque = find(body, "cheque_overdue")
check("مبلغ چک سررسیدگذشته دقیق است",
      cheque and abs(cheque["money"] - 180_000_000) < 1, cheque and cheque["money"])
check("معادل گرمِ همان مبلغ هم آمده",
      cheque and cheque["gold"] > 0, cheque and cheque["gold"])
check("سند چک به ردیف واقعی اشاره می‌کند",
      cheque and cheque["sources"] and cheque["sources"][0]["kind"] == "cheque",
      cheque and cheque["sources"])
limit = find(body, "credit_over")
owed = next(c["money"] for c in gold_shop.customer_balances(OWNER)
            if c["id"] == ids["old"])
check("عددِ «رد شدن از سقف» است، نه کل بدهی",
      limit and abs(limit["money"] - (owed - 100_000_000)) < 1
      and limit["money"] < owed, (limit and limit["money"], owed))
neg = find(body, "stock_negative")
check("موجودی منفی با وزن خودش گزارش می‌شود",
      neg and abs(neg["gold"] - 12.5) < 0.01, neg and neg["gold"])
recv = find(body, "recv_old")
check("بدهکار قدیمی به کارت خودش لینک دارد",
      recv and recv["action"].get("go") == "cust"
      and recv["action"].get("id") == ids["old"], recv and recv["action"])

print("\n── اعتماد: هر ادعا با درجهٔ اطمینان خودش ───────────────────────────")
check("یک واقعیتِ روی ردیف، ۱۰۰ است", cheque and cheque["confidence"] == 100)
dup = find(body, "duplicate")
check("یک قضاوت آماری زیر ۱۰۰ است",
      dup and dup["confidence"] < 100, dup and dup["confidence"])
wage = find(body, "wage_odd")
check("«اجرت غیرعادی» هم قضاوت است، نه حکم",
      wage and wage["confidence"] <= 75, wage and wage["confidence"])
check("هیچ اطمینانی خارج از ۰ تا ۱۰۰ نیست",
      all(0 <= f["confidence"] <= 100 for f in body["findings"]))

print("\n── چه چیزی بالای صفحه می‌نشیند ─────────────────────────────────────")
rank = {"high": 0, "mid": 1, "low": 2}
levels = [rank[f["level"]] for f in body["findings"]]
check("شدت بر اندازه مقدم است (فهرست بر اساس شدت مرتب است)",
      levels == sorted(levels), levels)
check("«۳ کار مهم امروز» سه‌تا است", len(body["top"]) == 3)
check("هیچ کارت کم‌اهمیتی بالای یک کارت فوری نیست",
      all(f["level"] == "high" for f in body["top"]),
      [f["level"] for f in body["top"]])
conc = find(body, "concentration")
check("تمرکز سرمایه — بزرگ‌ترین عددِ دفتر — بالا نمی‌آید",
      conc not in body["top"], conc and conc["title"])

print("\n── دو نگهبانی که جلوی گرگ‌گویی را می‌گیرند ─────────────────────────")
check("فروش تکراریِ همیشگی، «تکراری» شمرده نمی‌شود",
      dup and "حلقهٔ ساده" not in json.dumps(dup["sources"], ensure_ascii=False),
      dup and dup["sources"])
check("همان خرید در یک روز، هست",
      dup and any("آبشده" in s["label"] for s in dup["sources"]),
      dup and dup["sources"])

print("\n── نوشتنِ عدد، روی سرور ────────────────────────────────────────────")
check("جدا‌کنندهٔ هزارگان فارسی", gold_ai._fa(1234567) == "۱٬۲۳۴٬۵۶۷",
      gold_ai._fa(1234567))
check("اعشار با «٫»", gold_ai._fa(12.5, 3) == "۱۲٫۵", gold_ai._fa(12.5, 3))
check("صفرهای دنبالهٔ اعشار حذف می‌شوند", gold_ai._fa(4.200, 3) == "۴٫۲")
check("علامت منفی در ایزولهٔ دوسویه است",
      gold_ai._fa(-5).startswith("⁦") and gold_ai._fa(-5).endswith("⁩"))
check("در پی‌لود، ایزوله نمی‌آید",
      gold_ai._fa(-5, isolate=False) == "−۵", gold_ai._fa(-5, isolate=False))
check("هیچ رقم لاتینی در متن کارت‌ها نمانده",
      not any(ch.isdigit() and ch.isascii()
              for f in body["findings"] for ch in (f["title"] + f["why"])),
      [f["title"] for f in body["findings"]
       if any(c.isdigit() and c.isascii() for c in f["title"] + f["why"])])

print("\n── جوابِ مدل، پیش از آنکه دیده شود ─────────────────────────────────")
check("عدد بلند گروه‌بندی می‌شود",
      gold_ai._polish("مبلغ 318071074.0 ریال") == "مبلغ ۳۱۸٬۰۷۱٬۰۷۴ ریال",
      gold_ai._polish("مبلغ 318071074.0 ریال"))
check("«۱۵۲۹۵۰۰۰۰» هم همان‌طور",
      gold_ai._polish("۱۵۲۹۵۰۰۰۰ ریال") == "۱۵۲٬۹۵۰٬۰۰۰ ریال",
      gold_ai._polish("۱۵۲۹۵۰۰۰۰ ریال"))
check("تاریخ گروه‌بندی نمی‌شود",
      gold_ai._polish("2026-09-06") == "۲۰۲۶-۰۹-۰۶", gold_ai._polish("2026-09-06"))
check("عیار ۷۵۰ و سال ۱۴۰۴ دست‌نخورده می‌مانند",
      gold_ai._polish("عیار 750 سال 1404") == "عیار ۷۵۰ سال ۱۴۰۴")
check("مارک‌داون سرکش پاک می‌شود",
      gold_ai._polish("**مهم** است") == "مهم است", gold_ai._polish("**مهم** است"))
check("منفی، ایزوله می‌گیرد",
      "⁦−" in gold_ai._polish("مبلغ -230742518 ریال"))

print("\n── چیزی که به مدل داده می‌شود ──────────────────────────────────────")
facts = gold_ai.facts(OWNER, body)
shaped = gold_ai._figures(facts)
check("هر رقمِ پولی از پیش نوشته شده است",
      isinstance(shaped["position"]["net_gold_value"], str),
      shaped["position"]["net_gold_value"])
check("شمارنده‌ها عدد می‌مانند",
      isinstance(shaped["trading"]["trades"], int),
      shaped["trading"]["trades"])
check("شناسه‌ها عدد می‌مانند",
      all(isinstance(c["id"], int) for c in shaped["customers"]["debtors"]))
blob = gold_ai._compact(facts)
check("پی‌لود از ۴۰ کیلوبایت کوچک‌تر است", len(blob.encode()) < 40000,
      len(blob.encode()))
check("شمارهٔ تلفن مشتری به مدل نمی‌رود", "phone" not in blob)
check("یادداشت خصوصی مشتری هم نه", '"note"' not in blob)
check("سناریوی نوسان قیمت آماده است",
      "-5" in (facts["scenarios"]["gold"] or {}), facts["scenarios"]["gold"])

print("\n── در ورودی: یک شرط، و آن هم «فعال بودن» ────────────────────────")
# The screen shipped to everybody, so the only thing left to prove is the one
# rule that remains — a ledger that has been switched off answers nothing —
# and that the rule is asked about the LEDGER on screen, not about who is
# holding the session.
gold_shop.db().execute(
    "INSERT INTO gs_user(username,salt,hash,iters,created_at,plan,plan_until,"
    "active,token_ver) VALUES('روشن','a','b',1,'2026-01-01','demo',"
    "'2030-01-01',1,1)")
gold_shop.db().execute(
    "INSERT INTO gs_user(username,salt,hash,iters,created_at,plan,plan_until,"
    "active,token_ver) VALUES('خاموش','a','b',1,'2026-01-01','pro','',0,1)")
gold_shop.db().commit()
_on = gold_shop.find_user("روشن")["id"]
_off = gold_shop.find_user("خاموش")["id"]


def _sess(owner, **kw):
    base = {"username": "", "admin": False, "owner": owner,
            "viewing": None, "plan": {"expired": False, "locked": False}}
    base.update(kw)
    return base


check("یک طلافروش عادی حالا دارد", gold_ai.available(_sess(_on)) is True)
check("ولی وقتی دوره‌اش تمام شده، ندارد",
      gold_ai.available(_sess(_on, plan={"expired": True,
                                         "locked": True})) is False)
check("و حسابِ خاموش‌شده هم ندارد", gold_ai.available(_sess(_off)) is False)
check("مدیر روی دفتر خودش دارد",
      gold_ai.available(_sess(0, admin=True)) is True)
check("مدیرِ داخل دفتر یک نفر دیگر، همان صفحه را می‌بیند",
      gold_ai.available(_sess(_on, admin=True,
                              viewing={"id": _on})) is True)
check("…ولی نه اگر آن دفتر خاموش شده باشد",
      gold_ai.available(_sess(_off, admin=True,
                              viewing={"id": _off})) is False)
check("بدون نشست، هیچ", gold_ai.available(None) is False)

print("\n── «تو کی هستی؟» — جوابی که مدل نمی‌دهد ───────────────────────────")
# Twice, told «when the question is about you, say this», the model reached
# for that sentence whenever it could not answer ANYTHING — «قیمت دلار فردا
# چقدر می‌شود؟» came back as an introduction. The one question whose answer
# never changes is answered by the server instead: instant, free, and it
# cannot leak into the questions around it.
for q in ("تو کی هستی؟", "کی هستی", "شما کی هستید؟", "اسمت چیه؟",
          "نامت چیست", "خودت رو معرفی کن", "چه کارهایی بلدی؟",
          "چیکار می‌کنی؟", "who are you?", "What are you", "Your Name?"):
    check("شناخته می‌شود: «%s»" % q, gold_ai._is_identity(q) is True)
for q in ("قیمت دلار فردا چقدر می‌شود؟", "سرمایه‌ام کجا خوابیده؟",
          "حاج رضا کیست؟", "بدهکاران بالای ۳۰ روز را نشان بده",
          "چرا سود نسبت به ماه قبل کم شد؟", "مشتری‌هایم چند نفرند؟"):
    check("سؤال دفتر است، نه معرفی: «%s»" % q[:24],
          gold_ai._is_identity(q) is False)
said = gold_ai.ask(OWNER, "تو کی هستی؟")
check("و بدون هیچ درخواستی از مدل جواب می‌گیرد",
      said["answer"] == gold_ai.WHO_AM_I and said["model"] == "server", said)
check("خودش را «عیار» می‌نامد، نه چیز دیگری",
      "عیار" in gold_ai.WHO_AM_I and "روزنامه" not in gold_ai.WHO_AM_I)
check("و در تاریخچه هم می‌نشیند",
      gold_ai.chat_history(OWNER, 1)[0]["answer"] == gold_ai.WHO_AM_I)
gold_ai.chat_clear(OWNER)

print("\n── نامِ روی کاغذ، و ردیفی که در دفتر هست ───────────────────────────")
rows = [{"id": 4, "name": "مرتضی کریمی"}, {"id": 5, "name": "حاج رضا امیری"},
        {"id": 6, "name": "کارگاه ونک"}, {"id": 7, "name": "رضا امیری"}]
check("«آقای» از روی نام برداشته می‌شود",
      gold_ai._match_customer(rows[:3], "آقای مرتضی کریمی") == 4)
check("ی و ک عربی هم همان نام است",
      gold_ai._match_customer(rows[:3], "مرتضي كريمي") == 4)
check("«حاج» هم همین‌طور",
      gold_ai._match_customer(rows[:3], "حاج رضا امیری") == 5)
check("نامِ بلندتر، به ردیف کوتاه‌ترش می‌رسد",
      gold_ai._match_customer(rows[:3], "کارگاه ونک — طبقهٔ دوم") == 6)
check("نامی که در دفتر نیست، به هیچ‌کس وصل نمی‌شود",
      gold_ai._match_customer(rows[:3], "یک غریبه") == 0)
check("نامی که به دو نفر می‌خورد، به هیچ‌کدام نمی‌خورد",
      gold_ai._match_customer(rows, "رضا امیری") == 0,
      gold_ai._match_customer(rows, "رضا امیری"))
check("عکسِ فاکتور هیچ مشتری تازه‌ای نمی‌سازد",
      gold_ai._match_customer([], "کسی") == 0)

print("\n── زبان بازار: پولی، تحویل و مظنه ─────────────────────────────────")
for phrase, kind in (("صد گرم از مهران بخر", "buy"),
                     ("صد گرم به مهران بفروش", "sell"),
                     ("صد گرم از مهران بخر", "buy")): # typed and voice transcript share this path
    got = gold_ai._market_intent(phrase)
    check("«%s» پولی است" % phrase, got["kind"] == kind and got["cash"] is True, got)
physical = gold_ai._market_intent("صد گرم از مهران بخر، تحویل گرفتم")
check("تحویل صریح، فیزیکی است", physical["kind"] == "buy" and physical["cash"] is False, physical)
check("خروج جنس صریح، خروج فیزیکی است",
      gold_ai._market_intent("جنس خارج شد")["kind"] == "gold_out",
      gold_ai._market_intent("جنس خارج شد"))
for phrase in ("100 grams buy at 99/500", "۱۰۰ گرم از مهران بخر روی ۹۹/۵۰۰",
               "صد گرم از مهران بخر با نود و نه و پونصد",
               "صد گرم از مهران بخر در نود و نه و پانصد"):
    check("مظنهٔ بازار خوانده می‌شود: «%s»" % phrase,
          gold_ai._market_intent(phrase)["mesghal"] == 99_500_000,
          gold_ai._market_intent(phrase))
for phrase in ("تاریخ 1405/07/01", "تلفن 0912/1234567", "هر گرم 99/500",
               "از مهران بخر، تاریخ 1405/07/01", "از مهران بخر، تلفن 0912/1234567"):
    check("عدد عادی مزنه نمی‌شود: «%s»" % phrase,
          not gold_ai._market_intent(phrase)["mesghal"], gold_ai._market_intent(phrase))
known = {"txn":set()}
for phrase in ("صد گرم طلا به ارزش ده میلیون از مهران بخر", "صد گرم از مهران ارزون بخر",
               "صد گرم به مهران ارزان بفروش", "از دلارام صد گرم بخر"):
    got = gold_ai._market_intent(phrase)
    check("«%s» معاملهٔ ارز نیست" % phrase,
          got["trade"] == "gold" and got["trade_explicit"] is False, got)
for phrase in ("۱۰۰ دلار از مهران بخر", "۵۰ یورو به علی بفروش", "هزار تتر از مهران بخر",
               "ارز از مهران بخر", "buy 100 dollars"):
    got = gold_ai._market_intent(phrase)
    check("«%s» ارز صریح است" % phrase,
          got["trade"] == "currency" and got["trade_explicit"] is True, got)
dollar = gold_ai._draft(OWNER, {"draft":{"op":"add","kind":"buy","trade":"currency",
                                         "customer":"","count":100}}, known,
                        gold_ai._market_intent("۱۰۰ دلار از مهران بخر"))
check("دلار در draft ارز می‌ماند و طلا نمی‌شود",
      dollar and dollar["fields"].get("trade") == "currency"
      and dollar["fields"].get("cash") is True, dollar)
worth = gold_ai._draft(OWNER, {"draft":{"op":"add","kind":"buy","trade":"gold",
                                        "customer":"","weight":100}}, known,
                       gold_ai._market_intent("صد گرم طلا به ارزش ده میلیون از مهران بخر"))
check("«به ارزش» draft طلا را ارز نمی‌کند",
      worth and worth["fields"].get("trade") == "gold", worth)
model_doc = {"draft":{"op":"add","kind":"sell","trade":"melted","customer":"",
                      "rate":99500,"weight":100,"cash":False}}
forced = gold_ai._draft(OWNER, model_doc, known,
                        {"kind":"buy","cash":True,"mesghal":99_500_000})
check("مدل نمی‌تواند پولی/نوع/مظنه را عوض کند",
      forced and forced["fields"].get("kind")=="buy" and forced["fields"].get("trade")=="gold"
      and forced["fields"].get("cash") is True and forced["fields"].get("mesghal")==99_500_000
      and "rate" not in forced["fields"], forced)
old_draft = gold_ai._draft(OWNER, model_doc, known)
check("تا وقتی سوییچ خاموش است، cash/mesghal تازه وارد draft نمی‌شود",
      old_draft and "cash" not in old_draft["fields"] and "mesghal" not in old_draft["fields"], old_draft)
coin = gold_ai._draft(OWNER, model_doc, known,
                      {"kind":"buy","cash":True,"trade":"coin","trade_explicit":True,"mesghal":0})
check("سکهٔ صریح، طلا بازنویسی نمی‌شود", coin and coin["fields"].get("trade")=="coin", coin)

print("\n── وقتی مدل نیست ───────────────────────────────────────────────────")
check("بدون ربات، دستیار خودش را «خاموش» گزارش می‌کند", gold_ai.ai_ready() is False)
try:
    gold_ai.ask(OWNER, "سرمایه‌ام کجاست؟")
    check("پرسش بدون مدل، خطای فارسی می‌دهد", False, "no error raised")
except gold_shop.GoldError as exc:
    check("پرسش بدون مدل، خطای فارسی می‌دهد", "دستیار" in str(exc), str(exc))
for bad_image, why in ((None, "بدون عکس"), ("data:text/plain;base64,YQ==", "فرمت غلط"),
                       ("data:image/png;base64," + "A" * 9_000_000, "عکس خیلی بزرگ")):
    try:
        gold_ai.read_invoice(OWNER, {"image": bad_image})
        check("خواندن فاکتور: %s رد می‌شود" % why, False, "no error raised")
    except gold_shop.GoldError as exc:
        check("خواندن فاکتور: %s رد می‌شود" % why, True)
ranked = gold_ai.collect(OWNER)
check("وصول مطالبات بدون مدل هم رتبه‌بندی را می‌دهد",
      len(ranked["debtors"]) > 0 and ranked["model"] == "server", ranked["model"])
check("متن پیام خالی می‌ماند، نه جعلی",
      all(r["message"] == "" for r in ranked["debtors"]))
check("کسی که رویِ هم بستانکار است، در فهرست وصول نیست",
      all(r["value"] > 0 for r in ranked["debtors"]))
check("مهم‌ترین بدهکار، بزرگ‌ترین «مبلغ در کنار کهنگی» است",
      ranked["debtors"][0]["id"] == ids["old"], ranked["debtors"][0])

print("\n── صدا به متن: نیمهٔ آیفونیِ دکمهٔ ویس ──────────────────────────────")
# Safari has no usable speech recogniser inside an installed app, so an iPhone
# records and posts the recording here. What has to be true on this side: the
# payload is checked before anything expensive happens, the browser's own
# container is accepted (Safari says `audio/mp4`, Chrome says
# `audio/webm;codecs=opus`), the recording is DELETED in the same request, and
# the answer is a sentence for the question box — never a question that was
# asked on the shopkeeper's behalf.
for bad_audio, why in ((None, "بدون صدا"),
                       ("data:text/plain;base64,YQ==", "فرمت غیرصوتی"),
                       ("data:audio/mp4;base64,", "خالی"),
                       ("data:audio/mp4;base64," + "A" * 12_000_000,
                        "خیلی بلند")):
    try:
        gold_ai.transcribe(OWNER, {"audio": bad_audio})
        check("صدا: %s رد می‌شود" % why, False, "no error raised")
    except gold_shop.GoldError as exc:
        check("صدا: %s رد می‌شود" % why, True)

check("قالب‌های واقعی مرورگرها پذیرفته‌اند",
      {"audio/mp4", "audio/webm", "audio/ogg"} <= gold_ai._VOICE_MIME)

# The header Safari and Chrome actually send carries a codec parameter, and a
# reader that does not expect one rejects every recording Chrome makes.
_mime_of = lambda raw: gold_ai.re.match(
    r"^data:([\w/+.-]+)(;[\w=.-]+)*;base64,(.*)$", raw, gold_ai.re.S)
check("«;codecs=opus» روی قالب، خودِ قالب را خراب نمی‌کند",
      (_mime_of("data:audio/webm;codecs=opus;base64,QQ==") or [None, ""]
       ).group(1) == "audio/webm")
check("قالب بدون پارامتر هم خوانده می‌شود",
      (_mime_of("data:audio/mp4;base64,QQ==") or [None, ""]
       ).group(1) == "audio/mp4")

# A real recording, made here rather than pasted in as bytes: ffmpeg is in the
# image because the bot's «تبدیل به MP3» needs it, and this path leans on the
# same binary. Without it there is nothing honest to assert, so the section
# says so instead of passing.
_wav = os.path.join(TMP, "said.wav")
_made = subprocess.run(
    ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
     "-f", "lavfi", "-i", "sine=frequency=440:duration=1", _wav],
    capture_output=True)
if _made.returncode != 0 or not os.path.exists(_wav):
    check("ffmpeg برای آماده‌سازی صدا هست", False, "ffmpeg missing")
else:
    import base64 as _b64
    _clip = ("data:audio/wav;base64,"
             + _b64.b64encode(open(_wav, "rb").read()).decode("ascii"))

    class _Heard:
        """The bot's router, with only the one call this path makes."""

        CTX = True
        seen = []

        @staticmethod
        def _gemini_transcribe(path, mime, purpose="voice", **kw):
            _Heard.seen.append({"mime": mime, "purpose": purpose,
                                "size": os.path.getsize(path),
                                "dir": os.path.dirname(path)})
            return "  موجودی طلای امروز چقدر است  "

    sys.modules["telegram_bot"] = _Heard
    try:
        said = gold_ai.transcribe(OWNER, {"audio": _clip})
        check("ضبط واقعی، متن برمی‌گرداند",
              said["said"] == "موجودی طلای امروز چقدر است", said)
        check("…و فاصله‌های اضافه از دو سرش رفته",
              said["said"] == said["said"].strip())
        check("پاسخ، زمان خودش را هم دارد", bool(said.get("at")), said)
        check("مسیرِ رونویسی همان «transcribe» است",
              _Heard.seen[0]["purpose"] == "transcribe", _Heard.seen)
        check("چیزی که به مدل می‌رسد MP3 است، نه قالبِ مرورگر",
              _Heard.seen[0]["mime"] == "audio/mpeg", _Heard.seen)
        check("و واقعاً صدا دارد", _Heard.seen[0]["size"] > 200, _Heard.seen)
        check("هیچ فایلی از ضبط باقی نمی‌ماند",
              not os.path.exists(_Heard.seen[0]["dir"]), _Heard.seen[0]["dir"])

        # WebKit names its recording «audio/mp4; codecs="mp4a.40.2"» — a
        # space and quotes. The old pattern refused both and said «صدا
        # فرستاده نشد» about a recording that had arrived whole.
        _raw = _clip.split(";base64,", 1)[1]
        for _typed in ('audio/wav; codecs="1"', "audio/wav;codecs=1",
                       "AUDIO/WAV ; rate=16000"):
            try:
                got = gold_ai.transcribe(OWNER, {"audio": "data:%s;base64,%s"
                                                 % (_typed, _raw)})
                check("قالبِ «%s» پذیرفته می‌شود" % _typed, bool(got.get("said")), got)
            except gold_shop.GoldError as exc:
                check("قالبِ «%s» پذیرفته می‌شود" % _typed, False, str(exc))

        # A model that answers with nothing is not a blank question: it is a
        # failed one, and the app has to be told so it can say «دوباره بگو».
        _Heard._gemini_transcribe = staticmethod(lambda *a, **k: "   ")
        try:
            gold_ai.transcribe(OWNER, {"audio": _clip})
            check("رونویسیِ خالی، خطاست نه جوابِ سفید", False, "no error")
        except gold_shop.GoldError as exc:
            check("رونویسیِ خالی، خطاست نه جوابِ سفید", "دوباره" in str(exc),
                  str(exc))
    finally:
        sys.modules.pop("telegram_bot", None)

try:
    gold_ai.transcribe(OWNER, {"audio": "data:audio/mp4;base64,QUJD"})
    check("بدون ربات، صدا هم خطای فارسی می‌دهد", False, "no error raised")
except gold_shop.GoldError as exc:
    check("بدون ربات، صدا هم خطای فارسی می‌دهد",
          "دستیار" in str(exc) or "خوانده نشد" in str(exc), str(exc))

print("\n── حافظه‌ای که پر نمی‌شود ──────────────────────────────────────────")
for i in range(gold_ai.CHAT_KEEP + 15):
    gold_ai._chat_save(OWNER, "پرسش %d" % i, "جواب %d" % i, {"model": "t"})
kept = gold_shop.db().execute(
    "SELECT COUNT(*) n FROM gs_ai_chat WHERE owner=?", (OWNER,)).fetchone()["n"]
check("تاریخچهٔ پرسش‌ها روی سقف می‌ایستد", kept == gold_ai.CHAT_KEEP, kept)
check("جدیدترین‌ها مانده‌اند",
      gold_ai.chat_history(OWNER, 1)[0]["question"]
      == "پرسش %d" % (gold_ai.CHAT_KEEP + 14))
gold_ai._doc_put(OWNER, "brief", "2020-01-01", "x", "کهنه", "t")
gold_ai._prune(OWNER)
check("سندهای کهنه پاک می‌شوند",
      gold_shop.db().execute(
          "SELECT COUNT(*) n FROM gs_ai_doc WHERE day='2020-01-01'"
      ).fetchone()["n"] == 0)
check("پاک کردن گفت‌وگو کار می‌کند",
      gold_ai.chat_clear(OWNER) and gold_ai.chat_history(OWNER) == [])

print("\n── مدل: فقط و فقط یکی ──────────────────────────────────────────────")
check("مدل عیار AI همان Flash Lite است",
      gold_ai.MODEL == "gemini-3.5-flash-lite", gold_ai.MODEL)
env = dict(os.environ, MOHSEN_BASE_DIR=TMP)
out = subprocess.run(
    [sys.executable, "-c",
     "import os,sys,pathlib,tempfile;"
     "t=tempfile.mkdtemp();os.environ['MOHSEN_BASE_DIR']=t;"
     "sys.path.insert(0,'/opt/mohsen-app');"
     "import app,telegram_bot as tb,gemini_policy as p;"
     "tb.CTX.update({'db_path':os.path.join(t,'b.sqlite'),"
     "'now_iso':app.now_iso,'tmp_dir':pathlib.Path(t)});"
     "tb.init_tables();p.ensure_schema(tb.CTX['db_path']);"
     "tb._gemini_seed_model_config();"
     "print(tb._gemini_route_models('gold'));"
     "print(tb._gemini_smart_ladder('gold')[0]);"
     "print(tb._gemini_route_is_pinned('gold'))"],
    cwd="/opt/mohsen-app", env=env, capture_output=True, text=True)
lines = [l for l in out.stdout.strip().splitlines() if l]
check("نردبان مدل دقیقاً یک مدل دارد",
      len(lines) == 3 and lines[0] == "['gemini-3.5-flash-lite']", out.stdout or out.stderr)
check("مسیریابیِ هوشمند هم همان یکی را می‌دهد",
      len(lines) == 3 and lines[1] == "['gemini-3.5-flash-lite']", out.stdout)
check("مسیر «سنجاق‌شده» است تا بازچینی نشود",
      len(lines) == 3 and lines[2] == "True", out.stdout)

print("\n── مسیرِ ذخیره‌شدهٔ مالک، نه یک مدلِ سیمانی ─────────────────────────")
# 2026-09-23: Google timed gemini-3.5-flash-lite out; the owner put
# gemini-3.1-flash-lite behind it on the «gold» route — and nothing changed,
# because `_generate` pinned `only_models=[MODEL]` and refused any other
# answer. A one-model ladder is also exactly what the router's shared circuit
# breaker can empty («all Gemini model circuits are open … for gold»).
class _Route:
    CTX = True
    route = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    parked = set()
    asked = []
    answer_from = None

    @staticmethod
    def _gemini_route_models(purpose):
        return list(_Route.route) if purpose == "gold" else []

    @staticmethod
    def _gemini_model_busy(model):
        return model in _Route.parked

    @staticmethod
    def _gemini_generate(body, **kw):
        _Route.asked.append(kw)
        return {"candidates": []}, (_Route.answer_from or kw["only_models"][0])

sys.modules["telegram_bot"] = _Route
try:
    gold_ai._generate({"x": 1})
    check("همهٔ مدل‌های مسیر به موتور داده می‌شوند، به همان ترتیب",
          _Route.asked[-1].get("only_models") == _Route.route, _Route.asked[-1])
    check("…با همان هدفِ «gold»", _Route.asked[-1].get("purpose") == "gold")
    _Route.parked = {"gemini-3.5-flash-lite"}
    gold_ai._generate({"x": 1})
    check("مدلِ پارک‌شده پشتِ مدلِ سالم می‌رود",
          _Route.asked[-1].get("only_models")
          == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"], _Route.asked[-1])
    _Route.parked = set(_Route.route)
    gold_ai._generate({"x": 1})
    check("همه پارک باشند، ترتیبِ مالک می‌ماند",
          _Route.asked[-1].get("only_models") == _Route.route, _Route.asked[-1])
    _Route.parked = set()
    _Route.answer_from = "gemini-3.1-flash-lite"
    data, model = gold_ai._generate({"x": 1})
    check("جوابِ مدلِ دومِ مسیر پذیرفته می‌شود", model == "gemini-3.1-flash-lite", model)
    _Route.answer_from = "gemini-3.6-flash"
    try:
        gold_ai._generate({"x": 1})
        check("جوابی از مدلی بیرون از مسیر رد می‌شود", False, "accepted")
    except gold_ai.AIUnavailable as exc:
        check("جوابی از مدلی بیرون از مسیر رد می‌شود", "مسیر" in str(exc), str(exc))
    _Route.answer_from = None
    _Route.route = []
    gold_ai._generate({"x": 1})
    check("مسیری ذخیره نشده باشد، همان مدلِ پیش‌فرض",
          _Route.asked[-1].get("only_models") == [gold_ai.MODEL], _Route.asked[-1])
finally:
    sys.modules.pop("telegram_bot", None)


# ══════════════════════════════════════════════════════════════════════════
# the door
# ══════════════════════════════════════════════════════════════════════════
def call(base, path, body=None, cookie=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data,
                                 method="POST" if body is not None else "GET")
    req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
        for part in cookie.split(";"):
            name, _, val = part.strip().partition("=")
            if name == "gold_csrf" and val:
                req.add_header("X-CSRF-Token", val)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}"), r.headers
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}"), e.headers
        except ValueError:
            return e.code, {}, e.headers


def cookies(headers):
    jar = []
    for key, val in headers.items():
        if key.lower() == "set-cookie" and (val.startswith("gold_session=")
                                            or val.startswith("gold_csrf=")):
            jar.append(val.split(";")[0])
    return "; ".join(jar) or None


def enrol(base, username):
    data = json.dumps({"username": username, "password": "hunter22222",
                       "email": "%s@test.example" % username,
                       "phone": "0912%07d" % (abs(hash(username)) % 10**7)}).encode()
    req = urllib.request.Request(base + "/api/gold/auth/signup", data=data,
                                 method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read()), cookies(r.headers)


def login(base, username):
    data = json.dumps({"username": username,
                       "password": "hunter22222"}).encode()
    req = urllib.request.Request(base + "/api/gold/auth/login", data=data,
                                 method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read()), cookies(r.headers)
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}"), None


print("\n── همان در، از بیرون ───────────────────────────────────────────────")
os.environ.pop("MOHSEN_BASE_DIR", None)
with IsolatedServer(extra_env={"GOLD_ADMINS": "mohsenadmin"}) as srv:
    base = srv.base_url
    env = dict(os.environ, MOHSEN_BASE_DIR=str(srv.tmp_dir))
    subprocess.run(
        [sys.executable, "-c",
         "import gold_shop; gold_shop.provision_admin('mohsenadmin',"
         "'hunter22222')"],
        cwd="/opt/mohsen-app", env=env, capture_output=True, text=True)

    _, keeper = enrol(base, "shopkeeper")
    _, other = enrol(base, "othershop")
    _, admin = login(base, "mohsenadmin")

    st, got, _h = call(base, "/api/gold/state", cookie=keeper)
    check("یک طلافروش عادی صفحه را دارد",
          (got.get("state") or {}).get("ai", {}).get("available") is True,
          (got.get("state") or {}).get("ai"))
    st, got, _h = call(base, "/api/gold/state", cookie=admin)
    check("مدیر هم دارد", (got.get("state") or {}).get("ai", {})
          .get("available") is True, (got.get("state") or {}).get("ai"))

    st, got, _h = call(base, "/api/gold/ai/pulse", cookie=keeper)
    check("و نبضش جواب می‌دهد",
          st == 200 and got.get("ok") and "pulse" in got, (st, list(got)))
    check("پاسخِ نبض، پیشنهادهای پرسش را هم دارد",
          len(got.get("suggestions") or []) >= 4, got.get("suggestions"))
    st, got, _h = call(base, "/api/gold/ai/pulse")
    check("بدون نشست، ۴۰۱", st == 401, st)

    # The route itself, not the function behind it. A `transcribe()` that works
    # and an `ai/voice` that was never wired look identical from Python and
    # identical on an iPhone: the button records, uploads, and is told «not
    # found». The junk payload is deliberate — this asks WHICH refusal comes
    # back, and 404 is the one that means the route is missing.
    st, got, _h = call(base, "/api/gold/ai/voice",
                       {"audio": "data:text/plain;base64,YQ=="}, cookie=keeper)
    check("مسیر ai/voice وصل است (۴۰۴ نمی‌دهد)",
          got.get("error") != "not found" and st != 404, (st, got))
    check("…و پیام ردش فارسی است",
          got.get("ok") is False and "صدا" in str(got.get("error") or ""),
          (st, got))
    # A recording longer than ~15 s is more than 256 KB of base64. The door
    # used to cut every /api/gold/ body over 256 KB to `{}`, and the module
    # then said «صدا فرستاده نشد» about a file the phone HAD sent.
    _long = "data:audio/mp4;base64," + ("QUJD" * 150000)          # ~600 KB
    st, got, _h = call(base, "/api/gold/ai/voice", {"audio": _long}, cookie=keeper)
    check("ضبطِ بلند (۶۰۰ کیلوبایت) کامل به سرور می‌رسد",
          "فرستاده نشد" not in str(got.get("error") or ""), (st, got))
    _huge = "data:audio/mp4;base64," + ("QUJD" * 3300000)         # ~13 MB
    st, got, _h = call(base, "/api/gold/ai/voice", {"audio": _huge}, cookie=keeper)
    check("ضبطِ بیش از حد، ۴۱۳ با پیامِ روشن — نه «فرستاده نشد»",
          st == 413 and "بزرگ" in str(got.get("error") or ""), (st, got))
    st, got, _h = call(base, "/api/gold/ai/invoice",
                       {"image": "data:image/jpeg;base64," + ("QUJD" * 150000)},
                       cookie=keeper)
    check("عکسِ فاکتورِ ۶۰۰ کیلوبایتی هم کامل می‌رسد",
          "فرستاده نشد" not in str(got.get("error") or ""), (st, got))
    st, got, _h = call(base, "/api/gold/state", cookie=keeper)
    check("…و بعدش همان اتصال سالم جواب می‌دهد", st == 200 and got.get("ok"), st)
    # A POST with no cookie is stopped by CSRF (403) before the session check
    # (401) ever runs, so both codes are the same correct answer here: nobody
    # uploads a recording to this route without a session.
    st, got, _h = call(base, "/api/gold/ai/voice",
                       {"audio": "data:audio/mp4;base64,QUJD"})
    check("بدون نشست، صدا هم رد می‌شود", st in (401, 403), st)

    # An expired demo cannot use Ayar AI: only active, unexpired accounts may use it.
    subprocess.run(
        [sys.executable, "-c",
         "import gold_shop as g;u=g.find_user('shopkeeper');"
         "g.db().execute(\"UPDATE gs_user SET plan_until='2020-01-01' \"\n"
         "               'WHERE id=?', (u['id'],));g.db().commit()"],
        cwd="/opt/mohsen-app", env=env, capture_output=True, text=True)
    st, got, _h = call(base, "/api/gold/state", cookie=keeper)
    check("حساب منقضی، دستیار را از دست می‌دهد",
          (got.get("state") or {}).get("ai", {}).get("available") is False,
          (got.get("state") or {}).get("ai"))
    st, got, _h = call(base, "/api/gold/ai/pulse", cookie=keeper)
    check("…و نبضش هم بسته می‌شود", got.get("ok") is False and got.get("gate") == "expired", (st, got))

    # …but an account the admin has switched off answers nothing.
    subprocess.run(
        [sys.executable, "-c",
         "import gold_shop as g;u=g.find_user('othershop');"
         "g.set_user_active(u['id'], 0)"],
        cwd="/opt/mohsen-app", env=env, capture_output=True, text=True)
    st, got, _h = call(base, "/api/gold/state", cookie=other)
    # Switching an account off does not end its cookie, so the session is
    # still good and the state still answers — which is exactly why the flag
    # has to be false rather than the request failing. If a future change
    # DOES invalidate the session, the 401 below is the honest pass.
    ai_flag = (got.get("state") or {}).get("ai")
    check("حساب خاموش‌شده صفحه را از دست می‌دهد",
          (ai_flag or {}).get("available") is False if ai_flag is not None
          else st in (401, 403), (st, ai_flag))
    st, got, _h = call(base, "/api/gold/ai/pulse", cookie=other)
    check("و نبضش هم بسته می‌شود", got.get("ok") is False, (st, got))

print("\n" + ("همه درست است ✅" if not BAD
              else "شکست: %d — %s" % (len(BAD), " | ".join(BAD))))
sys.exit(1 if BAD else 0)
