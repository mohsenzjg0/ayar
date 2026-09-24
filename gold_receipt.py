"""«چاپ رسید» — the printable statement «عیار» hands to a customer.

Part of the «عیار» module (docs/GOLD-SHOP-REMOVAL.md). `gold_pdf.py` knows how
to put a shaped Persian line on a page; this file knows what a receipt is.

The thing that makes this document different from a generic statement is the
same thing that makes the whole app different: **a gold shop keeps books that
are not interchangeable.** A customer can owe money AND owe weight AND owe
three coins at once, and settling one says nothing about the others. So the
summary at the top is a row of separate scales rather than one total, the
weight column carries its own debit/credit, and nothing anywhere nets the
books against each other to produce a single reassuring number that would be
a lie.

Two smaller rules the layout obeys, both learned from screenshots:
  * every amount that can be negative says بد/طلب next to it in words. Colour
    is the fast signal, but a receipt gets PRINTED, and a red number and a
    green number are the same grey on a mono laser printer.
  * a date range narrows what is SHOWN, never what is counted — same as every
    other history in this app. The balance at the top is today's balance, and
    the running total on each line is the one it really had. A statement that
    restarted at zero on the first of the month would disagree with the card
    it is printed on.
"""

import math
import os

import gold_pdf as P

# ── the palette ─────────────────────────────────────────────────────────────
# Warm, low-chroma, and it prints. The dark band is the app's own surface
# colour so a receipt and the screen it came from feel like one thing.

INK = (0.11, 0.11, 0.13)
SOFT_INK = (0.32, 0.32, 0.36)
MUTED = (0.52, 0.52, 0.57)
LINE = (0.85, 0.85, 0.87)
HAIR = (0.92, 0.92, 0.93)
GOLD = (0.66, 0.50, 0.13)
GOLD_LT = (0.85, 0.70, 0.33)
GOLD_BG = (0.985, 0.965, 0.90)
DARK = (0.125, 0.112, 0.086)
ZEBRA = (0.972, 0.972, 0.976)
POS = (0.06, 0.44, 0.22)
POS_BG = (0.93, 0.97, 0.94)
NEG = (0.68, 0.13, 0.11)
NEG_BG = (0.99, 0.94, 0.94)
PAPER = (1, 1, 1)

MARGIN = 34.0
# The table's own measurements. `DESC_MIN` is what شرح wants — enough for a
# short sentence — and `DESC_HARD_MIN` is what it is never squeezed below.
HEAD_SIZE = 8.3
HEAD_UNIT = 6.6
CELL_PAD = 6.0
# Half a point of slack on every measured column. `_ellipsize` cuts on
# `width > max_width`, and a column sized to EXACTLY its widest string loses
# that comparison to the last bit of a float: «۲٬۸۲۰٬۰۰۰٬۰۰۰» measured 53.850
# against a 53.850 cell and printed «۲٬۸۲۰٬۰۰۰٬۰…».
CELL_SLACK = 0.5
DESC_MIN = 96.0
DESC_HARD_MIN = 72.0
# A شرح detail may run to two lines before it is cut (with «…» to say so),
# and the row grows with it. Three lines fit more and cost a whole extra sheet
# on an ordinary nine-row statement — the tail that gets dropped is the اجرت /
# سود / مالیات breakdown, which the جمع column already carries.
DETAIL_MAX_LINES = 2
# Exactly what the footer occupies. It was 40 for no reason and the extra
# fourteen points were enough to push a signature block that fitted onto a
# blank page of its own.
FOOT_H = 26.0


# ── Persian numerals and Jalali dates ───────────────────────────────────────
#
# The ledger stores ISO days because that is what sorts; nobody writing a
# receipt has ever said «2026-08-19». Roozbeh Pournader's 33-year-cycle
# algorithm, the same one `gold.html` uses on screen — the two have to agree
# to the day or the paper and the phone will disagree about when something
# happened.

_GDM = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_JDM = (31, 31, 31, 31, 31, 31, 30, 30, 30, 30, 30, 29)
_JMONTH = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
           "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")
_WEEKDAY = ("شنبه", "یک‌شنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه",
            "پنج‌شنبه", "جمعه")
_FA_DIGITS = "۰۱۲۳۴۵۶۷۸۹"


def g2j(gy, gm, gd):
    y, m, d = gy - 1600, gm - 1, gd - 1
    n = (365 * y + (y + 3) // 4 - (y + 99) // 100 + (y + 399) // 400)
    for i in range(m):
        n += _GDM[i]
    if m > 1 and ((gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0):
        n += 1
    n += d
    jn = n - 79
    np_ = jn // 12053
    jn %= 12053
    jy = 979 + 33 * np_ + 4 * (jn // 1461)
    jn %= 1461
    if jn >= 366:
        jy += (jn - 1) // 365
        jn = (jn - 1) % 365
    i = 0
    while i < 11 and jn >= _JDM[i]:
        jn -= _JDM[i]
        i += 1
    return jy, i + 1, jn + 1


def _jparts(iso):
    bits = str(iso or "").split("-")
    if len(bits) != 3:
        return None
    try:
        return g2j(int(bits[0]), int(bits[1]), int(bits[2]))
    except ValueError:
        return None


def fa_digits(s):
    return "".join(_FA_DIGITS[int(c)] if c.isdigit() else c for c in str(s))


_EN_DIGIT_MAP = {ord(c): str(i) for i, c in enumerate("۰۱۲۳۴۵۶۷۸۹")}
_EN_DIGIT_MAP.update({ord(c): str(i) for i, c in enumerate("٠١٢٣٤٥٦٧٨٩")})


def en_digits(s):
    if s is None:
        return ""
    return str(s).translate(_EN_DIGIT_MAP)


def jdate(iso):
    """«۱۴۰۵/۰۶/۰۳» — the form that fits in a table cell."""
    j = _jparts(iso)
    if not j:
        return ""
    return fa_digits("%04d/%02d/%02d" % j)


def jdate_long(iso):
    """«۳ شهریور ۱۴۰۵» — the form a header uses."""
    j = _jparts(iso)
    if not j:
        return ""
    return "%s %s %s" % (fa_digits(j[2]), _JMONTH[j[1] - 1], fa_digits(j[0]))


def jweekday(iso):
    bits = str(iso or "").split("-")
    if len(bits) != 3:
        return ""
    try:
        import datetime
        wd = datetime.date(int(bits[0]), int(bits[1]), int(bits[2])).weekday()
    except (ValueError, TypeError):
        return ""
    # Python's Monday=0 → the Persian week, which starts on Saturday.
    return _WEEKDAY[(wd + 2) % 7]


def money(v, decimals=0):
    """Grouped Persian digits: ۱٬۲۳۴٬۵۶۷. Always the absolute value.

    Sign is never printed by this function. On a receipt a bare minus in front
    of a number in a right-to-left cell is a sign nobody can locate reliably —
    the direction is carried by the COLUMN the number is in, or by the word
    beside it, and never by a character floating at the edge of a cell.
    """
    try:
        v = abs(float(v))
    except (TypeError, ValueError):
        return "۰"
    if decimals:
        # Round to the printed precision FIRST. Taking `int(v)` off an
        # unrounded float and formatting the remainder separately means a
        # carry can happen in the fraction and never reach the whole part:
        # a total that floats up to 12.999999999999998 printed «۱۲», a whole
        # gram short, and looked like a perfectly ordinary number.
        v = round(v, decimals)
        whole = int(v)
        txt = "{:,}".format(whole).replace(",", "٬")
        tail = ("%.*f" % (decimals, v - whole))[2:].rstrip("0")
        if tail:
            txt += "٫" + tail
    else:
        txt = "{:,}".format(int(round(v))).replace(",", "٬")
    return fa_digits(txt)


def grams(v):
    return money(v, 3)


def side_word(v, eps=0.5):
    """Whose side is short, in the customer's own words."""
    v = float(v or 0)
    if v > eps:
        return "بدهکار"
    if v < -eps:
        return "طلبکار"
    return "تسویه"


def side_short(v, eps=0.5):
    """«بد» / «طلب» — the word that survives a black-and-white printer.

    Empty, not a dash, when the balance is flat: «۰ —» in a مانده column reads
    as a missing value rather than as a settled account.
    """
    v = float(v or 0)
    return "بد" if v > eps else ("طلب" if v < -eps else "")


def side_color(v, eps=0.5):
    v = float(v or 0)
    return NEG if v > eps else (POS if v < -eps else MUTED)


def signed(txt, v, eps=0.5):
    """A figure with the side it falls on, and no dangling space when flat."""
    word = side_short(v, eps)
    return (txt + " " + word) if word else txt


def _ayar_logo_path():
    base = os.environ.get("MOHSEN_BASE_DIR") or os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(base, "public", "icons", "ayar-mark-256.png"),
        os.path.join(base, "public", "icons", "ayar-mark.png"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "public", "icons", "ayar-mark-256.png"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "public", "icons", "ayar-mark.png"),
        "/opt/mohsen-app/public/icons/ayar-mark-256.png",
        "/opt/mohsen-app/public/icons/ayar-mark.png",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


# ── the document ────────────────────────────────────────────────────────────

class Receipt(object):
    """One statement, flowed over as many pages as it needs."""

    def __init__(self, spec):
        self.s = spec
        self.opt = spec.get("opts") or {}
        landscape = bool(self.opt.get("landscape"))
        size = P.Document.A4
        if landscape:
            size = (size[1], size[0])
        self.doc = P.Document(
            size=size,
            title=spec.get("title") or "رسید",
            author=spec.get("shop") or "عیار",
            subject=(spec.get("party") or {}).get("name") or "")
        self.W, self.H = self.doc.size
        self.left = MARGIN
        self.right = self.W - MARGIN
        self.width = self.right - self.left
        self.page = None
        self.y = 0.0
        self.page_no = 0

    # ── page furniture ───────────────────────────────────────────────────

    def new_page(self, first=False):
        self.page = self.doc.page()
        self.page_no += 1
        self.page.rect(0, 0, self.W, self.H, color=PAPER)
        self.y = self._banner(first)
        return self.page

    def _banner(self, first):
        p, s = self.page, self.s
        h = 92.0 if first else 46.0
        top = self.H - h
        p.rect(0, top, self.W, h, color=DARK)
        p.rect(0, top, self.W, 2.4, color=GOLD_LT)

        shop = s.get("shop") or "عیار"
        if first:
            self._emblem(self.right - 21, top + h - 34, 21, shop)
            p.text(shop, self.right - 50, top + h - 40, 19, "B", GOLD_LT)
            p.text(s.get("subtitle") or "دفتر حساب طلا و جواهر",
                   self.right - 50, top + h - 58, 8.6, "R", (0.62, 0.60, 0.55))
            p.text(s.get("title") or "صورتحساب", self.left, top + h - 36,
                   15, "B", (0.95, 0.94, 0.92), align="left")
            # The serial is drawn as its own left-to-right run rather than
            # glued to its label. «شمارهٔ رسید: ۱۴۰۵۰۶۰۳-۰۰۷» is a Persian
            # sentence, so bidi correctly re-reads the digits after an Arabic
            # letter as an Arabic number — and a hyphen is not a digit
            # separator to Arabic numbers, so the two halves swapped and the
            # receipt printed a serial that was not its serial.
            # The serial goes down FIRST, at the left edge, and the label to
            # the right of it — because this is a right-to-left line and the
            # eye starts on the right. Drawn the other way round, a reader
            # meets the number before the words that say what it is.
            serial = s.get("serial") or "—"
            wser = self.doc.font("R").width(serial, 8.4, rtl=False)
            p.text(serial, self.left, top + h - 54, 8.4, "R",
                   (0.78, 0.74, 0.66), align="left", rtl=False)
            p.text("شمارهٔ رسید:", self.left + wser + 5, top + h - 54, 8.4,
                   "R", (0.66, 0.64, 0.60), align="left")
            p.text("تاریخ صدور: %s %s — ساعت %s"
                   % (jweekday(s.get("issued_day")),
                      jdate_long(s.get("issued_day")),
                      fa_digits(s.get("issued_time") or "")),
                   self.left, top + h - 68, 8.4, "R", (0.66, 0.64, 0.60),
                   align="left")
            return top - 22
        p.text(shop, self.right, top + 17, 11, "B", GOLD_LT)
        p.text("%s — %s" % (s.get("title") or "صورتحساب",
                            (s.get("party") or {}).get("name") or ""),
               self.left, top + 17, 9, "R", (0.72, 0.70, 0.66), align="left")
        return top - 18

    def _emblem(self, cx, cy, r, shop):
        """Store custom logo or fallback AYAR mark in the receipt header."""
        p = self.page
        logo = self.s.get("logo") or _ayar_logo_path()
        if logo:
            try:
                img = self.doc.image(logo)
                aspect = float(img.w) / float(img.h) if img.h else 1.0
            except Exception:
                img, aspect = None, 1.0
                if logo != _ayar_logo_path():
                    fallback = _ayar_logo_path()
                    if fallback:
                        try:
                            img = self.doc.image(fallback)
                            aspect = float(img.w) / float(img.h) if img.h else 1.0
                            logo = fallback
                        except Exception:
                            img = None

            if img:
                max_w = 2.0 * r
                max_h = 2.0 * r
                if aspect > (max_w / max_h):
                    draw_w = max_w
                    draw_h = max_w / aspect
                else:
                    draw_h = max_h
                    draw_w = max_h * aspect
                draw_x = cx - draw_w / 2.0
                draw_y = cy - draw_h / 2.0
                p.image(logo, draw_x, draw_y, draw_w, draw_h)
                return

        p.circle(cx, cy, r, color=(0.19, 0.17, 0.12), border=GOLD, bw=1.2)
        p.circle(cx, cy, r - 4.5, border=(0.42, 0.34, 0.12), bw=0.6)
        letter = (shop.strip() or "ز")[0]
        p.text(letter, cx, cy - 6.5, 17, "B", GOLD_LT, align="center")

    def _footer(self, total_pages):
        p = self.page
        y = MARGIN - 4
        p.line(self.left, y + 20, self.right, y + 20, HAIR, 0.6)
        p.text("صفحهٔ %s از %s" % (fa_digits(self.page_no),
                                   fa_digits(total_pages)),
               self.left, y + 6, 8, "R", MUTED, align="left")
        p.text("%s • %s" % (self.s.get("shop") or "عیار",
                            jdate(self.s.get("issued_day"))),
               self.right, y + 6, 8, "R", MUTED)

        title = "عیار . سیستم حسابداری آنلاین"
        url = "AyarDevelop.com"
        font_size = 6.8
        url_size = 6.0

        logo = _ayar_logo_path()
        f_r = self.doc.font("R")
        w_title = f_r.width(title, font_size)
        logo_size = 8.5
        gap = 3.5
        tot_w = (logo_size + gap + w_title) if logo else w_title

        cx = self.W / 2.0
        y_title = y + 10.0
        y_url = y + 2.0

        if logo:
            right_edge = cx + tot_w / 2.0
            logo_x = right_edge - logo_size
            logo_y = y_title - 1.5
            p.image(logo, logo_x, logo_y, logo_size, logo_size)
            text_right = logo_x - gap
            p.text(title, text_right, y_title, font_size, "R", MUTED, align="right")
        else:
            p.text(title, cx, y_title, font_size, "R", MUTED, align="center")

        p.text(url, cx, y_url, url_size, "R", MUTED, align="center", rtl=False)

    def _watermark(self):
        if not self.opt.get("draft"):
            return
        p = self.page
        p.ops.append("q")
        # Rotated 30°, centred. A draft stamp has to be readable and has to be
        # impossible to mistake for part of the statement.
        a = math.radians(30)
        cos, sin = math.cos(a), math.sin(a)
        p.ops.append("%.4f %.4f %.4f %.4f %.2f %.2f cm"
                     % (cos, sin, -sin, cos, self.W * 0.30, self.H * 0.34))
        p.text("پیش‌نویس", 0, 0, 68, "B", (0.93, 0.90, 0.84), align="left")
        p.ops.append("Q")

    def room(self, need):
        return self.y - need > MARGIN + FOOT_H

    # ── building ─────────────────────────────────────────────────────────

    def build(self):
        self.new_page(first=True)
        self._watermark()
        if self.opt.get("summary", True):
            self._party_block()
            self._scales()
        else:
            self._party_block()
        self._range_line()
        self._table()
        self._totals()
        self._note()
        if self.opt.get("signature", True):
            self._signature()
        total = self.page_no
        for i, pg in enumerate(self.doc.pages, start=1):
            self.page, self.page_no = pg, i
            self._footer(total)
        return self.doc.build()

    # ── who this is about ────────────────────────────────────────────────

    def _party_block(self):
        p, party = self.page, (self.s.get("party") or {})
        rows = [("نام", party.get("name") or "—")]
        if party.get("kind"):
            rows.append(("نوع", party["kind"]))
        if self.opt.get("phone") and party.get("phone"):
            rows.append(("تماس", en_digits(party["phone"])))
        if party.get("note"):
            rows.append(("توضیح", party["note"]))

        h = 20 + 15.5 * len(rows)
        top = self.y - h
        p.rect(self.left, top, self.width, h, color=(0.995, 0.99, 0.975),
               radius=7, border=(0.90, 0.87, 0.78))
        p.rect(self.right - 6.5, top + 7, 3.2, h - 14, color=GOLD_LT, radius=1.6)
        yy = self.y - 21
        for label, value in rows:
            p.text(label, self.right - 14, yy, 8.4, "R", MUTED)
            rtl = False if label == "تماس" else None
            p.text(str(value), self.right - 52, yy, 10.4, "B", INK,
                   max_width=self.width - 70, rtl=rtl)
            yy -= 15.5
        self.y = top - 14

    def _scales(self):
        """The books, side by side and never added together."""
        scales = self.s.get("scales") or []
        if not scales:
            return
        p = self.page
        n = min(len(scales), 4)
        gap = 9.0
        w = (self.width - gap * (n - 1)) / n
        h = 54.0
        top = self.y - h
        for i, sc in enumerate(scales[:n]):
            x = self.right - w - i * (w + gap)
            colour = sc.get("color") or MUTED
            bg = NEG_BG if colour == NEG else (POS_BG if colour == POS
                                               else (0.975, 0.975, 0.978))
            p.rect(x, top, w, h, color=bg, radius=7,
                   border=(0.88, 0.88, 0.90))
            p.text(sc.get("label") or "", x + w - 10, top + h - 16, 8.2,
                   "R", MUTED, max_width=w - 20)
            p.text(sc.get("value") or "", x + w - 10, top + h - 34, 13,
                   "B", colour, max_width=w - 20)
            p.text(sc.get("word") or "", x + w - 10, top + 8, 8.4, "R",
                   colour, max_width=w - 20)
        self.y = top - 15

    def _range_line(self):
        rng = self.s.get("range") or {}
        frm, to = rng.get("from"), rng.get("to")
        shown = self.s.get("shown_note")
        bits = []
        if frm or to:
            bits.append("بازهٔ گزارش: از %s تا %s"
                        % (jdate_long(frm) if frm else "ابتدای حساب",
                           jdate_long(to) if to else "امروز"))
        if shown:
            bits.append(shown)
        if not bits:
            return
        p = self.page
        h = 20.0
        top = self.y - h
        p.rect(self.left, top, self.width, h, color=(0.97, 0.97, 0.975),
               radius=5)
        p.text(" • ".join(bits), self.right - 10, top + 6.5, 8.6, "R",
               SOFT_INK, max_width=self.width - 20)
        self.y = top - 13

    # ── the table ────────────────────────────────────────────────────────

    def _columns(self):
        """Column widths MEASURED from what the selected rows actually print.

        Fixed widths were a guess, and the guess was wrong in both directions
        at once. On a statement carrying وزن and تعهد they added up to more
        than the paper: 460pt of columns plus a 72pt floor under شرح on a
        527pt table, so the last column hung five points past the left margin
        and «مانده» printed half off the page. On a cash-only statement the
        same numbers left شرح holding a whole sentence in 72pt while three
        money columns sat two-thirds empty. Both are the same mistake —
        nobody asked the content how wide it is.

        So every column is asked. Each one is measured against its own header
        and every string it is going to print (the totals row included), شرح
        takes whatever is left, and if what is left is too little the layout
        RELAXES in a fixed order rather than clipping a number: first the side
        words shorten («بدهکار» → «بد»), then the columns give width back in
        proportion. A clipped figure on a receipt is not a cosmetic problem —
        «۲٬۴۸۳٬۴۶۳٬۳۰۴ ط…» is a number the customer cannot check.
        """
        opt = self.opt
        rows = self.s.get("rows") or []
        has_gold = any(abs(r.get("gold") or 0) > 0.0005 for r in rows)
        has_pend = any(abs(r.get("pend") or 0) > 0.0005 for r in rows)
        unit = self.s.get("currency") or "ریال"
        # The two money columns are named by whoever asked for the receipt.
        # «بدهکار/بستانکار» is right for a customer and actively misleading on
        # a bank statement, where the same two sides are واریز and برداشت.
        lab = self.s.get("labels") or {}

        # The unit goes on a line of its OWN under the header word. Glued on
        # as «بدهکار (تومان)» it is half again as wide as the word it
        # qualifies, and it was the widest thing in the column — a header
        # forcing a column wider than any number in it.
        cols = [{"k": "n", "t": "ردیف", "u": "", "w": 0, "a": "center",
                 "min": 26.0},
                {"k": "day", "t": "تاریخ", "u": "", "w": 0, "a": "center",
                 "min": 46.0},
                {"k": "desc", "t": "شرح", "u": "", "w": 0, "a": "right"}]
        if has_gold and opt.get("gold_col", True):
            cols.append({"k": "gold", "t": "وزن", "u": "(گرم)", "w": 0,
                         "a": "left", "min": 52.0})
        if has_pend and opt.get("gold_col", True):
            cols.append({"k": "pend", "t": "تعهد", "u": "", "w": 0,
                         "a": "left", "min": 46.0})
        if opt.get("split", True):
            cols.append({"k": "debit", "t": lab.get("debit", "بدهکار"),
                         "u": "(%s)" % unit, "w": 0, "a": "left",
                         "min": 58.0})
            cols.append({"k": "credit", "t": lab.get("credit", "بستانکار"),
                         "u": "(%s)" % unit, "w": 0, "a": "left",
                         "min": 58.0})
        else:
            cols.append({"k": "amount", "t": lab.get("amount", "مبلغ"),
                         "u": "(%s)" % unit, "w": 0, "a": "left",
                         "min": 66.0})
        if opt.get("balance", True):
            cols.append({"k": "run", "t": "مانده", "u": "", "w": 0,
                         "a": "left", "min": 62.0})

        self.head_h = 26.0 if any(c["u"] for c in cols) else 21.0
        # Relax in a fixed order until شرح has room to be a description.
        for long_side in (True, False):
            self.long_side = long_side
            fixed = self._measure(cols, rows)
            rest = self.width - fixed
            if rest >= DESC_MIN or not long_side:
                break
        if rest < DESC_HARD_MIN:
            # Still over: every column gives back the same PROPORTION of what
            # it asked for, so the widest one — which is the one that caused
            # it — gives back the most. Ellipsis is still possible here and
            # is the honest outcome; it is no longer the FIRST outcome.
            short = DESC_HARD_MIN - rest
            spare = sum(max(0.0, c["w"] - c["min"])
                        for c in cols if c["k"] != "desc")
            if spare > 0:
                take = min(1.0, short / spare)
                for c in cols:
                    if c["k"] == "desc":
                        continue
                    c["w"] -= max(0.0, c["w"] - c["min"]) * take
            fixed = sum(c["w"] for c in cols if c["k"] != "desc")
            rest = self.width - fixed
        for c in cols:
            if c["k"] == "desc":
                c["w"] = max(DESC_HARD_MIN, rest)
        return cols

    def _measure(self, cols, rows):
        """Give every non-شرح column the width its own content needs."""
        total = 0.0
        probe = dict(self.s.get("totals") or {})
        for c in cols:
            if c["k"] == "desc":
                continue
            need = self.doc.font("B").width(c["t"], HEAD_SIZE)
            if c["u"]:
                need = max(need, self.doc.font("R").width(c["u"], HEAD_UNIT))
            for r in rows:
                cell = self._cell_of(c, r)
                if not cell:
                    continue
                need = max(need, self.doc.font(cell["font"])
                           .width(cell["txt"], cell["size"]))
                if cell.get("sub"):
                    need = max(need, self.doc.font("R")
                               .width(cell["sub"], cell["sub_size"]))
            cell = self._cell_total(c, probe, rows)
            if cell:
                need = max(need, self.doc.font(cell["font"])
                           .width(cell["txt"], cell["size"]))
            c["w"] = max(c["min"], need + CELL_PAD * 2 + CELL_SLACK)
            total += c["w"]
        return total

    def _side(self, v, eps=0.5):
        """«بدهکار» in full, or «بد» when the paper genuinely cannot hold it.

        Mohsen read «بد» as a clipped «بدهکار», which is exactly what it looks
        like beside a column that really was clipping. The full word is the
        default now and the column is measured for it.

        **Whose books** decides the words, exactly as it decides the column
        headings. A مانده of ۸۰ میلیون on a BANK statement is money the shop
        HAS; calling it «بدهکار» — or «بد», which is what it used to say —
        asks the reader to work out a perspective. `side_labels` carries the
        pair the same way `labels` carries the two column names.
        """
        v = float(v or 0)
        if abs(v) <= eps:
            return ""
        pair = self.s.get("side_labels") or {}
        if v > 0:
            word = pair.get("pos", "بدهکار")
            short = pair.get("pos_short", "بد")
        else:
            word = pair.get("neg", "طلبکار")
            short = pair.get("neg_short", "طلب")
        return word if getattr(self, "long_side", True) else short

    def _side_color(self, v, eps=0.5):
        """Red and green mean «bad» and «good», and which is which depends on
        whose account it is. A customer's positive money column is a debt —
        red. A bank's positive balance is the shop's own money — green. The
        words already flip (`side_labels`); the colour has to flip with them
        or the same figure is printed «موجودی» in red.
        """
        c = side_color(v, eps)
        if self.s.get("side_flip"):
            return POS if c is NEG else (NEG if c is POS else c)
        return c

    def _signed(self, txt, v, eps=0.5):
        word = self._side(v, eps)
        return (txt + " " + word) if word else txt

    def _cell_of(self, c, r):
        """The one description of what a column prints for a row.

        Measuring and drawing read this same function, which is the only way
        a measured layout can be trusted: a width computed from one string and
        a cell drawn with another is a table that fits in the arithmetic and
        overflows on the paper.
        """
        key = c["k"]
        if key == "n":
            txt = fa_digits(r.get("n") or "")
            return {"txt": txt, "size": 8.4, "font": "R", "color": MUTED,
                    "sub": ""} if txt else None
        if key == "day":
            txt = jdate(r.get("day"))
            return {"txt": txt, "size": 8.6, "font": "R", "color": SOFT_INK,
                    "sub": ""} if txt else None
        if key == "debit":
            v = float(r.get("money") or 0)
            if v <= 0.5:
                return None
            return {"txt": money(v), "size": 9.4, "font": "B", "color": INK,
                    "sub": ""}
        if key == "credit":
            v = float(r.get("money") or 0)
            if v >= -0.5:
                return None
            return {"txt": money(v), "size": 9.4, "font": "B", "color": INK,
                    "sub": ""}
        if key == "amount":
            v = float(r.get("money") or 0)
            if abs(v) <= 0.5:
                return None
            txt = money(v) if self.s.get("neutral") else self._signed(money(v), v)
            return {"txt": txt, "size": 9.2, "font": "B",
                    "color": self._tone(v), "sub": ""}
        if key == "gold":
            v = float(r.get("gold") or 0)
            if abs(v) <= 0.0005:
                return None
            return {"txt": self._signed(grams(v), v, 0.0005), "size": 8.8,
                    "font": "B", "color": side_color(v, 0.0005), "sub": ""}
        if key == "pend":
            v = float(r.get("pend") or 0)
            if abs(v) <= 0.0005:
                return None
            return {"txt": grams(v), "size": 8.6, "font": "B",
                    "color": side_color(v, 0.0005),
                    "sub": r.get("unit_fa") or "", "sub_size": 6.8,
                    "sub_color": MUTED}
        if key == "run":
            v = float(r.get("run_money") or 0)
            rg = float(r.get("run_gold") or 0)
            sub = (self._signed(grams(rg) + " گرم", rg, 0.0005)
                   if abs(rg) > 0.0005 else "")
            return {"txt": self._signed(money(v), v), "size": 8.8, "font": "R",
                    "color": self._side_color(v), "sub": sub, "sub_size": 7,
                    "sub_color": self._side_color(rg, 0.0005)}
        return None

    def _cell_total(self, c, t, rows):
        """The same, for the جمع row under the table."""
        key = c["k"]
        if key == "day":
            return {"txt": "جمع", "size": 9.4, "font": "B", "color": GOLD}
        if key == "desc":
            # «نقل از قبل» is counted in the money columns — that is what
            # makes بدهکار − بستانکار come out at the closing balance — but
            # it is not one of the entries, so it is not one of the سطرها.
            n = len([r for r in rows if not r.get("carry")])
            return {"txt": "%s سطر در این رسید" % fa_digits(n), "size": 8.6,
                    "font": "R", "color": SOFT_INK}
        if key == "debit":
            return {"txt": money(t.get("debit")), "size": 9.6, "font": "B",
                    "color": INK}
        if key == "credit":
            return {"txt": money(t.get("credit")), "size": 9.6, "font": "B",
                    "color": INK}
        if key == "amount":
            v = float(t.get("net") or 0)
            txt = money(v) if self.s.get("neutral") else self._signed(money(v), v)
            return {"txt": txt, "size": 9.6, "font": "B",
                    "color": self._tone(v)}
        if key == "gold":
            v = float(t.get("gold") or 0)
            return {"txt": self._signed(grams(v), v, 0.0005), "size": 9,
                    "font": "B", "color": side_color(v, 0.0005)}
        if key == "run":
            # A مانده column does not have a SUM, it has a closing balance —
            # and «بدهکار − بستانکار» is only that when «نقل از قبل» is on.
            # The account's own closing figure is right either way, and is
            # the same number the scales at the top and the sentence at the
            # bottom already state.
            v = float(t.get("run", t.get("net")) or 0)
            return {"txt": self._signed(money(v), v), "size": 9.2, "font": "B",
                    "color": self._side_color(v)}
        return None

    def _head(self, cols):
        p = self.page
        h = getattr(self, "head_h", 24.0)
        top = self.y - h
        p.rect(self.left, top, self.width, h, color=DARK, radius=0)
        two = any(c["u"] for c in cols)
        x = self.right
        for c in cols:
            self._cell_text(c["t"], x, c["w"], top + (h - 13 if two else 8),
                            HEAD_SIZE, "B", (0.93, 0.92, 0.89), c["a"])
            if c["u"]:
                self._cell_text(c["u"], x, c["w"], top + 6, HEAD_UNIT, "R",
                                (0.70, 0.68, 0.63), c["a"])
            x -= c["w"]
            if x > self.left + 0.5:
                p.line(x, top + 4, x, top + h - 4, (0.33, 0.30, 0.24), 0.5)
        self.y = top
        return top

    def _cell_text(self, txt, right_edge, width, y, size, font, colour,
                   align, rtl=None):
        p = self.page
        pad = CELL_PAD
        if align == "center":
            p.text(txt, right_edge - width / 2.0, y, size, font, colour,
                   "center", rtl, width - 4)
        elif align == "left":
            # Numbers hug the column's left edge, which in a right-to-left
            # table is the side the eye scans a money column down.
            p.text(txt, right_edge - width + pad, y, size, font, colour,
                   "left", rtl, width - pad * 2)
        else:
            p.text(txt, right_edge - pad, y, size, font, colour, "right",
                   rtl, width - pad * 2)

    def _amount(self, v):
        """A figure in the «مبلغ» column, with a side only when it HAS one.

        A customer's balance leans one way or the other, so «بدهکار»/«طلبکار»
        is the whole point. A folder's does not: every line in «آب و برق» is
        an electricity bill, and stamping «طلبکار» on one says the shop is
        owed money by its own utility bill.
        """
        return money(v) if self.s.get("neutral") else self._signed(money(v), v)

    def _tone(self, v):
        if self.s.get("neutral"):
            return self.s.get("tone") or INK
        return self._side_color(v)

    def _table(self):
        cols = self.s["_cols"] = self._columns()
        rows = self.s.get("rows") or []
        if not rows:
            p = self.page
            p.rect(self.left, self.y - 46, self.width, 46,
                   color=(0.975, 0.975, 0.978), radius=7)
            p.text("در این بازه هیچ سطری ثبت نشده است.",
                   self.W / 2.0, self.y - 28, 10, "R", MUTED, align="center")
            self.y -= 60
            return

        self._head(cols)
        for i, r in enumerate(rows):
            h = self._row_height(r)
            if not self.room(h):
                self.new_page()
                self._watermark()
                self._head(cols)
            self._row(r, i, cols, h)
        self.page.line(self.left, self.y, self.right, self.y, LINE, 0.8)
        self.y -= 12

    def _row_height(self, r):
        """21pt bare, 30 with one line under the figures, 38 with two.

        The شرح column is whatever width the other columns leave it, so a long
        detail is allowed a second line rather than an ellipsis — cutting it
        loses exactly the part a customer would want to check (the rate, the
        انگ, the bank).

        And شرح is not the only column with a second line: مانده prints the
        weight balance under the money one, and تعهد names its unit. A row
        with no detail was 21pt tall and drew that second line 1.5pt under the
        first — «۱۷٬۸۶۳٬۳۰۴ طلبکار» and «۲۷٬۸۶۳ گرم طلبکار» printed ON TOP of
        each other. Any column's sub-line buys the row its space now.
        """
        lines = self._detail_lines(r) if r.get("detail") else 0
        if self._has_sub(r):
            lines = max(lines, 1)
        if not lines:
            return 21.0
        return 21.0 + 9.0 * lines

    def _has_sub(self, r):
        for c in (self.s.get("_cols") or []):
            if c["k"] == "desc":
                continue
            cell = self._cell_of(c, r)
            if cell and cell.get("sub"):
                return True
        return False

    def _detail_text(self, r):
        """The شرح detail, shortened at a LIST BOUNDARY if it must be.

        The line is a list — «وزن: ۸٫۹ گرم عیار ۷۵۰، نرخ ۲۰٬۰۰۰٬۰۰۰، مظنه
        ۸۶٬۶۳۶٬۰۰۰» — and cutting a list at whatever word happens to fall on
        the edge leaves «… مظنه …»: a label with its number missing, which
        reads as a value the receipt failed to compute rather than as a
        detail that did not fit. Whole items or nothing, with «…» to say
        some were left out.
        """
        if "_dt" in r:
            return r["_dt"]
        raw = r.get("detail") or ""
        width = self._detail_width(r)

        def fits(txt):
            return len(self.page.wrap_lines(txt, width, 7.4, "R")) \
                <= DETAIL_MAX_LINES

        text = raw
        if not fits(raw):
            bits = [b for b in raw.split("، ") if b]
            while len(bits) > 1:
                bits.pop()
                if fits("، ".join(bits) + " …"):
                    break
            text = "، ".join(bits) + " …"
        r["_dt"] = text
        r["_dl"] = max(1, min(DETAIL_MAX_LINES,
                              len(self.page.wrap_lines(text, width, 7.4,
                                                       "R"))))
        return text

    def _detail_lines(self, r):
        """How many lines the شرح detail needs, once it has been fitted."""
        if "_dl" not in r:
            self._detail_text(r)
        return r["_dl"]

    def _detail_width(self, r):
        """How far left the شرح detail may run on THIS row.

        It used to be locked inside the شرح column, which is the narrowest
        thing on the page — so a sale carrying وزن، عیار، نرخ and مظنه spent
        both its lines on the numbers and dropped the انگ, the name of the
        piece and the shopkeeper's own note.

        But look at a statement: a فروش row leaves وزن and تعهد empty, a
        دریافت پول leaves everything but one money column empty. The grey line
        is allowed into whatever its own row does not use — it stops at the
        first column to its left that has something in it, so it can never
        run under a figure.
        """
        if "_dw" in r:
            return r["_dw"]
        cols = self.s.get("_cols") or []
        w, started = 0.0, False
        for c in cols:                       # laid out right → left
            if c["k"] == "desc":
                started = True
                w += c["w"]
                continue
            if not started:
                continue
            if self._cell_of(c, r):
                break
            w += c["w"]
        r["_dw"] = max(60.0, w - CELL_PAD * 2)
        return r["_dw"]

    def _row(self, r, i, cols, h):
        p = self.page
        top = self.y - h
        if r.get("carry"):
            # A brought-forward is not one of the entries and must not read as
            # one: it gets the shaded band and a rule under it saying
            # «everything below this line is what happened since».
            p.rect(self.left, top, self.width, h, color=GOLD_BG)
            p.line(self.left, top, self.right, top, (0.82, 0.74, 0.52), 0.9)
        else:
            if i % 2:
                p.rect(self.left, top, self.width, h, color=ZEBRA)
            p.line(self.left, top, self.right, top, HAIR, 0.5)

        base = top + h - 13.5
        x = self.right
        for c in cols:
            if c["k"] == "desc":
                p.text(r.get("desc") or "", x - CELL_PAD, base, 9.2, "R", INK,
                       "right", None, c["w"] - CELL_PAD * 2)
                if r.get("detail"):
                    lines = self._detail_lines(r)
                    p.wrap(self._detail_text(r), x - CELL_PAD,
                           top + 6 + 9.5 * (lines - 1),
                           self._detail_width(r), 7.4, "R", MUTED, 9.5,
                           "right", None, lines)
                x -= c["w"]
                continue
            cell = self._cell_of(c, r)
            if cell:
                self._cell_text(cell["txt"], x, c["w"], base, cell["size"],
                                cell["font"], cell["color"], c["a"])
                if cell.get("sub"):
                    # Directly under its own figure, not at the foot of the
                    # row: on a tall row (a three-line شرح) the bottom of the
                    # cell is nowhere near the number the line belongs to.
                    self._cell_text(cell["sub"], x, c["w"], base - 9.5,
                                    cell["sub_size"], "R", cell["sub_color"],
                                    c["a"])
            x -= c["w"]
        self.y = top

    # ── the sums under it ────────────────────────────────────────────────

    def _totals(self):
        if not self.opt.get("totals", True) or not (self.s.get("rows") or []):
            return
        t = self.s.get("totals") or {}
        cols = self.s.get("_cols") or []
        rows = self.s.get("rows") or []
        if not self.room(60):
            self.new_page()
            self._watermark()

        p = self.page
        h = 26.0
        top = self.y - h
        p.rect(self.left, top, self.width, h, color=GOLD_BG, radius=0,
               border=(0.88, 0.82, 0.62))
        base = top + 9
        x = self.right
        for c in cols:
            cell = self._cell_total(c, t, rows)
            if cell:
                txt = cell["txt"]
                if c["k"] == "desc":
                    # The short form says the same thing whole when the long
                    # one would not fit: «۳ سطر در این ر…» lost the only word
                    # it needed.
                    if self.doc.font("R").width(
                            txt, cell["size"]) > c["w"] - CELL_PAD * 2:
                        txt = "%s سطر" % fa_digits(
                            len([r for r in rows if not r.get("carry")]))
                self._cell_text(txt, x, c["w"], base, cell["size"],
                                cell["font"], cell["color"],
                                "right" if c["k"] == "desc" else c["a"])
            x -= c["w"]
        self.y = top - 12

        # The sentence the table cannot say: what the whole thing comes to,
        # per book, in words rather than in columns.
        lines = self.s.get("closing") or []
        if lines:
            need = 18 + 15 * len(lines)
            if not self.room(need):
                self.new_page()
                self._watermark()
            top = self.y - need
            p = self.page
            p.rect(self.left, top, self.width, need, color=(0.975, 0.975, 0.978),
                   radius=7)
            yy = self.y - 17
            for label, value, colour in lines:
                p.text(label, self.right - 12, yy, 9, "R", SOFT_INK)
                p.text(value, self.left + 12, yy, 10.4, "B", colour,
                       align="left")
                yy -= 15
            self.y = top - 14

    def _note(self):
        note = (self.s.get("note") or "").strip()
        if not note:
            return
        p = self.page
        f = self.doc.font("R")
        # Measure before committing to a page: a note that starts three lines
        # from the bottom should begin on the next page whole, not orphaned.
        approx = 34 + 14 * (1 + int(f.width(note, 9.4) / max(self.width - 40, 1)))
        if not self.room(approx):
            self.new_page()
            self._watermark()
            p = self.page
        top = self.y - approx
        p.rect(self.left, top, self.width, approx, color=(0.995, 0.985, 0.955),
               radius=7, border=(0.90, 0.86, 0.74))
        p.text("یادداشت", self.right - 12, self.y - 16, 8.6, "B", GOLD)
        p.wrap(note, self.right - 12, self.y - 32, self.width - 24, 9.4, "R",
               SOFT_INK, 14)
        self.y = top - 14

    def _signature(self):
        """Two places to sign — and never a page of its own for them.

        A statement that ends 90pt from the bottom used to push the signature
        block onto a second sheet, which then carried a banner, a footer and
        two empty boxes. Nobody prints that page twice on purpose. So when the
        full block will not fit but a strip will, the strip is what gets
        drawn: the same two names over the same two dotted rules, without the
        cards around them.
        """
        h, gap = 52.0, 16.0
        if not self.room(h + 12):
            if self.room(30):
                return self._signature_strip()
            self.new_page()
            self._watermark()
        p = self.page
        top = self.y - h
        w = (self.width - gap) / 2.0
        for i, label in enumerate(("مهر و امضای فروشنده", "امضای مشتری")):
            x = self.right - w - i * (w + gap)
            p.rect(x, top, w, h, radius=7, border=(0.86, 0.86, 0.88))
            p.text(label, x + w - 12, top + h - 17, 8.6, "R", MUTED)
            p.line(x + 14, top + 16, x + w - 14, top + 16, (0.80, 0.80, 0.82),
                   0.7, dash=(2.2, 2.2))
        self.y = top - 12

    def _signature_strip(self):
        p = self.page
        h, gap = 26.0, 16.0
        top = self.y - h
        w = (self.width - gap) / 2.0
        for i, label in enumerate(("مهر و امضای فروشنده", "امضای مشتری")):
            x = self.right - w - i * (w + gap)
            lw = p.text(label, x + w, top + 9, 8.4, "R", MUTED)
            p.line(x + 6, top + 6, x + w - lw - 8, top + 6,
                   (0.80, 0.80, 0.82), 0.7, dash=(2.2, 2.2))
        self.y = top - 8


def build(spec):
    return Receipt(spec).build()


# ══ «پایان عیار» — the whole ledger, as one document ═════════════════════════
#
# Mohsen's brief: «کاربر یک خروجی از اطلاعاتش داشته باشد — بکاپ حساب نمی‌شود.»
# That last clause decides the shape of this file. A backup is for a machine
# and is restored; this is for a PERSON, and is read. So it is not a dump: it
# is the same document the receipt engine already knows how to make — a
# banner, real tables, columns measured from their contents, sums that add up
# — repeated once per part of the ledger, with a cover page saying what is in
# it and a page number on every sheet.
#
# It reuses `Receipt` outright rather than growing a second PDF writer beside
# it: the page furniture, the Persian shaping, the column fitting and the
# statement table are all things that took real work to get right, and a
# second copy of any of them would drift within a month.

BOOK_PARTS = [
    ("summary",    "خلاصهٔ وضعیت",              "نقد، طلب، بدهی، وزن و موجودی — یک صفحه"),
    ("customers",  "مشتری‌ها و مانده‌شان",       "هر سه دفتر: پول، وزن و تعهد جنسی"),
    ("statements", "ریز گردش حساب مشتری‌ها",     "سطر به سطر، برای هر مشتری جدا"),
    ("stock",      "موجودی",                    "آبشده، جنس، سکه، ارز، نقره و نگین"),
    ("banks",      "حساب‌های بانکی و صندوق",     "مانده و گردش هر حساب"),
    ("cats",       "پوشه‌های هزینه و درآمد",     "جمع هر پوشه"),
    ("txns",       "همهٔ کارها، از اول تا امروز", "دفتر روزنامه — کامل"),
    ("cheques",    "چک‌ها",                      "سررسید، مبلغ و وضعیت"),
    ("invest",     "قراردادهای سرمایه‌گذاری",    "اصل، سود و سررسید"),
    ("melt",       "ذوب‌ها",                     "ورودی، خروجی، کسر و سود هر ذوب"),
    ("balance",    "بیلان",                     "دارایی‌ها و بدهی‌ها، رو در رو"),
    ("rates",      "نرخ‌های ثبت‌شده",            "گرم، مظنه، سکه و ارز، روز به روز"),
]
BOOK_KEYS = [p[0] for p in BOOK_PARTS]


class Book(Receipt):
    """One PDF holding whichever parts of the ledger were ticked."""

    def build(self):
        self.new_page(first=True)
        self._watermark()
        self._cover()
        for key in self.s.get("parts") or []:
            rows = (self.s.get("data") or {}).get(key)
            fn = getattr(self, "_part_" + key, None)
            if fn:
                fn(rows)
        total = self.page_no
        for i, pg in enumerate(self.doc.pages, start=1):
            self.page, self.page_no = pg, i
            self._footer(total)
        return self.doc.build()

    # ── the cover ────────────────────────────────────────────────────────

    def _cover(self):
        p = self.page
        names = [t for k, t, _ in BOOK_PARTS if k in (self.s.get("parts") or [])]
        h = 34 + 15.5 * len(names)
        top = self.y - h
        p.rect(self.left, top, self.width, h, color=(0.995, 0.99, 0.975),
               radius=7, border=(0.90, 0.87, 0.78))
        p.rect(self.right - 6.5, top + 8, 3.2, h - 16, color=GOLD_LT,
               radius=1.6)
        p.text("در این خروجی چه چیزهایی هست", self.right - 14, self.y - 20,
               9.4, "B", GOLD)
        yy = self.y - 38
        for i, name in enumerate(names, start=1):
            p.text(fa_digits(i) + ".", self.right - 14, yy, 8.6, "R", MUTED)
            p.text(name, self.right - 32, yy, 9.4, "R", INK,
                   max_width=self.width - 60)
            yy -= 15.5
        self.y = top - 14

    # ── the generic table every part is drawn with ───────────────────────

    def _section(self, title, note="", count=None):
        """A band naming the part, kept WITH what follows it.

        A heading that lands at the foot of a page is a heading for nothing,
        so it takes its first two rows' worth of room with it or moves on.
        """
        if not self.room(72):
            self.new_page()
            self._watermark()
        p = self.page
        h = 27.0
        top = self.y - h
        p.rect(self.left, top, self.width, h, color=DARK, radius=6)
        p.text(title, self.right - 12, top + (14 if note else 9), 11, "B",
               (0.96, 0.95, 0.93))
        if note:
            p.text(note, self.right - 12, top + 5, 7.4, "R",
                   (0.66, 0.64, 0.60), max_width=self.width - 120)
        if count is not None:
            p.text(fa_digits(count) + " مورد", self.left + 12, top + 9.5, 8.4,
                   "R", GOLD_LT, align="left")
        self.y = top - 11

    def _empty(self, what):
        p = self.page
        top = self.y - 34
        p.rect(self.left, top, self.width, 34, color=(0.975, 0.975, 0.978),
               radius=7)
        p.text(what, self.W / 2.0, top + 13, 9.4, "R", MUTED, align="center")
        self.y = top - 12

    def _grid(self, cols, rows):
        """A table whose columns are measured from their own contents.

        `cols` are `{t, u?, a, min?, grow?}`; a cell is a string, or a dict
        `{t, c?, b?}` when it needs a colour or bold. Exactly one column may
        carry `grow` — it absorbs whatever the others leave, and is the one
        allowed to wrap.
        """
        fixed = 0.0
        grow = None
        for c in cols:
            if c.get("grow"):
                grow = c
                continue
            need = self.doc.font("B").width(c["t"], HEAD_SIZE)
            if c.get("u"):
                need = max(need, self.doc.font("R").width(c["u"], HEAD_UNIT))
            for r in rows:
                cell = r.get(c["k"])
                if cell is None:
                    continue
                txt = cell["t"] if isinstance(cell, dict) else str(cell)
                fnt = "B" if (isinstance(cell, dict) and cell.get("b")) else "R"
                need = max(need, self.doc.font(fnt).width(txt, 8.8))
            c["w"] = max(c.get("min", 34.0), need + CELL_PAD * 2 + CELL_SLACK)
            fixed += c["w"]
        if grow is not None:
            grow["w"] = max(DESC_HARD_MIN, self.width - fixed)
        elif fixed > self.width:
            # No column volunteered to give way, so they all do, in proportion.
            for c in cols:
                c["w"] *= self.width / fixed
        head_h = 22.0 if any(c.get("u") for c in cols) else 19.0

        def head():
            p = self.page
            top = self.y - head_h
            p.rect(self.left, top, self.width, head_h, color=DARK)
            x = self.right
            two = any(c.get("u") for c in cols)
            for c in cols:
                self._cell_text(c["t"], x, c["w"],
                                top + (head_h - 12 if two else 6.5),
                                HEAD_SIZE, "B", (0.93, 0.92, 0.89), c["a"])
                if c.get("u"):
                    self._cell_text(c["u"], x, c["w"], top + 5, HEAD_UNIT, "R",
                                    (0.70, 0.68, 0.63), c["a"])
                x -= c["w"]
                if x > self.left + 0.5:
                    p.line(x, top + 3, x, top + head_h - 3,
                           (0.33, 0.30, 0.24), 0.5)
            self.y = top

        # A `wrap` column is allowed a second line rather than an ellipsis —
        # a rates row listing every coin and currency of the day is a list,
        # and half a list is worse than a small font.
        wrapper = next((c for c in cols if c.get("wrap")), None)

        def lines_of(r):
            if not wrapper:
                return 1
            cell = r.get(wrapper["k"])
            if cell is None:
                return 1
            txt = cell["t"] if isinstance(cell, dict) else str(cell)
            n = len(self.page.wrap_lines(txt, wrapper["w"] - CELL_PAD * 2,
                                         8.2, "R"))
            return max(1, min(2, n))

        head()
        for i, r in enumerate(rows):
            n = lines_of(r)
            rh = 19.0 + (10.0 if n > 1 else 0.0)
            if not self.room(rh):
                self.new_page()
                self._watermark()
                head()
            p = self.page
            top = self.y - rh
            if i % 2:
                p.rect(self.left, top, self.width, rh, color=ZEBRA)
            p.line(self.left, top, self.right, top, HAIR, 0.5)
            base = top + rh - 13.0
            x = self.right
            for c in cols:
                cell = r.get(c["k"])
                if cell is not None:
                    d = cell if isinstance(cell, dict) else {"t": str(cell)}
                    if c is wrapper and n > 1:
                        p.wrap(d["t"], x - CELL_PAD, base + 1.5,
                               c["w"] - CELL_PAD * 2, 8.2, "R",
                               d.get("c", INK), 10, "right", None, n)
                    else:
                        self._cell_text(d["t"], x, c["w"], base, 8.8,
                                        "B" if d.get("b") else "R",
                                        d.get("c", INK), c["a"], c.get("rtl"))
                x -= c["w"]
            self.y = top
        self.page.line(self.left, self.y, self.right, self.y, LINE, 0.8)
        self.y -= 14

    def _kv_block(self, title, pairs):
        """Two columns of «label … value», for the figures that are not a
        table — a position, a balance sheet's own totals."""
        need = 22 + 15.5 * len(pairs)
        if not self.room(need):
            self.new_page()
            self._watermark()
        p = self.page
        top = self.y - need
        p.rect(self.left, top, self.width, need, color=(0.975, 0.975, 0.978),
               radius=7)
        if title:
            p.text(title, self.right - 12, self.y - 15, 8.8, "B", GOLD)
        yy = self.y - (30 if title else 16)
        for label, value, colour in pairs:
            p.text(label, self.right - 12, yy, 9, "R", SOFT_INK)
            p.text(value, self.left + 12, yy, 9.6, "B", colour or INK,
                   align="left")
            yy -= 15.5
        self.y = top - 12

    # ── the parts ────────────────────────────────────────────────────────

    def _part_summary(self, d):
        if not d:
            return
        self._section("خلاصهٔ وضعیت", "این‌ها جمعِ همهٔ دفترهاست، در روز خروجی")
        self._kv_block("", [(k, v, c) for k, v, c in d])

    def _part_customers(self, rows):
        self._section("مشتری‌ها و مانده‌شان",
                      "هر سه دفتر کنار هم — پول، وزن و تعهد جنسی",
                      len(rows or []))
        if not rows:
            return self._empty("هنوز مشتری‌ای ثبت نشده است.")
        self._grid([
            {"k": "n", "t": "ردیف", "a": "center", "min": 28.0},
            {"k": "name", "t": "نام", "a": "right", "grow": True},
            {"k": "phone", "t": "تماس", "a": "center", "min": 62.0, "rtl": False},
            {"k": "money", "t": "مانده پول",
             "u": "(%s)" % self.s.get("currency", "ریال"), "a": "left"},
            {"k": "gold", "t": "مانده وزن", "u": "(گرم)", "a": "left"},
            {"k": "pend", "t": "تعهد جنسی", "a": "left", "min": 60.0},
        ], rows)

    def _part_statements(self, books):
        note = ((self.s.get("data") or {}).get("statements_note")
                or "برای هر مشتری، سطر به سطر و با مانده پس از هر سطر")
        self._section("ریز گردش حساب مشتری‌ها", note, len(books or []))
        if not books:
            return self._empty("حسابی برای گزارش کردن نیست.")
        for b in books:
            self._statement(b)

    def _statement(self, b):
        """One customer's ledger, drawn with the receipt's own table."""
        if not self.room(96):
            self.new_page()
            self._watermark()
        p = self.page
        top = self.y - 24
        p.rect(self.left, top, self.width, 24, color=GOLD_BG, radius=5,
               border=(0.88, 0.82, 0.62))
        p.text(b["name"], self.right - 12, top + 8, 10, "B", INK,
               max_width=self.width * 0.5)
        p.text(b["balance"], self.left + 12, top + 8, 9, "B",
               b.get("color") or INK, align="left")
        self.y = top - 9
        # `_table` and `_totals` read the spec, so the spec becomes this
        # customer for the length of the block. Reusing them is the point:
        # this is the same table, fitted the same way, as the receipt.
        self.s["rows"] = b["rows"]
        self.s["totals"] = b["totals"]
        self.s["closing"] = []
        self.s["_cols"] = None
        for r in b["rows"]:
            for k in ("_dl", "_dw", "_dt"):
                r.pop(k, None)
        self._table()
        self._totals()

    def _part_stock(self, rows):
        self._section("موجودی", "آنچه همین حالا در مغازه هست", len(rows or []))
        if not rows:
            return self._empty("قفسه خالی است.")
        self._grid([
            {"k": "cls", "t": "دسته", "a": "center", "min": 52.0},
            {"k": "name", "t": "نام", "a": "right", "grow": True},
            {"k": "purity", "t": "عیار", "a": "center", "min": 40.0},
            {"k": "qty", "t": "مقدار", "a": "left", "min": 62.0},
            {"k": "w750", "t": "معادل ۷۵۰", "u": "(گرم)", "a": "left"},
            {"k": "value", "t": "ارزش",
             "u": "(%s)" % self.s.get("currency", "ریال"), "a": "left"},
        ], rows)

    def _part_banks(self, rows):
        self._section("حساب‌های بانکی و صندوق", "", len(rows or []))
        if not rows:
            return self._empty("حسابی ثبت نشده است.")
        self._grid([
            {"k": "name", "t": "نام حساب", "a": "right", "grow": True},
            {"k": "card", "t": "کارت / شماره", "a": "center", "min": 96.0},
            {"k": "n", "t": "تعداد گردش", "a": "center", "min": 62.0},
            {"k": "balance", "t": "مانده",
             "u": "(%s)" % self.s.get("currency", "ریال"), "a": "left"},
        ], rows)

    def _part_cats(self, rows):
        self._section("پوشه‌های هزینه و درآمد", "", len(rows or []))
        if not rows:
            return self._empty("پوشه‌ای ساخته نشده است.")
        self._grid([
            {"k": "name", "t": "پوشه", "a": "right", "grow": True},
            {"k": "side", "t": "نوع", "a": "center", "min": 52.0},
            {"k": "n", "t": "تعداد", "a": "center", "min": 48.0},
            {"k": "total", "t": "جمع",
             "u": "(%s)" % self.s.get("currency", "ریال"), "a": "left"},
        ], rows)

    def _part_txns(self, rows):
        cut = (self.s.get("data") or {}).get("txns_note") or ""
        self._section("همهٔ کارها، از اول تا امروز",
                      cut or "دفتر روزنامه — به ترتیب تاریخ", len(rows or []))
        if not rows:
            return self._empty("هنوز کاری ثبت نشده است.")
        self._grid([
            {"k": "n", "t": "ردیف", "a": "center", "min": 30.0},
            {"k": "day", "t": "تاریخ", "a": "center", "min": 54.0},
            {"k": "kind", "t": "نوع", "a": "center", "min": 62.0},
            {"k": "who", "t": "طرف حساب", "a": "right", "grow": True},
            {"k": "weight", "t": "وزن", "u": "(گرم)", "a": "left"},
            {"k": "total", "t": "مبلغ",
             "u": "(%s)" % self.s.get("currency", "ریال"), "a": "left"},
        ], rows)

    def _part_cheques(self, rows):
        self._section("چک‌ها", "", len(rows or []))
        if not rows:
            return self._empty("چکی ثبت نشده است.")
        self._grid([
            {"k": "due", "t": "سررسید", "a": "center", "min": 56.0},
            {"k": "dir", "t": "جهت", "a": "center", "min": 56.0},
            {"k": "who", "t": "طرف حساب", "a": "right", "grow": True},
            {"k": "serial", "t": "شماره", "a": "center", "min": 70.0},
            {"k": "status", "t": "وضعیت", "a": "center", "min": 56.0},
            {"k": "amount", "t": "مبلغ",
             "u": "(%s)" % self.s.get("currency", "ریال"), "a": "left"},
        ], rows)

    def _part_invest(self, rows):
        self._section("قراردادهای سرمایه‌گذاری", "", len(rows or []))
        if not rows:
            return self._empty("قراردادی ثبت نشده است.")
        self._grid([
            {"k": "who", "t": "سرمایه‌گذار", "a": "right", "grow": True},
            {"k": "unit", "t": "واحد", "a": "center", "min": 56.0},
            {"k": "qty", "t": "اصل", "a": "left", "min": 62.0},
            {"k": "profit", "t": "سود دوره", "a": "left", "min": 62.0},
            {"k": "due", "t": "سررسید بعدی", "a": "center", "min": 66.0},
            {"k": "status", "t": "وضعیت", "a": "center", "min": 52.0},
        ], rows)

    def _part_melt(self, rows):
        self._section("ذوب‌ها", "ورودی، خروجی، کسر کوره و سود", len(rows or []))
        if not rows:
            return self._empty("ذوبی ثبت نشده است.")
        self._grid([
            {"k": "day", "t": "تاریخ", "a": "center", "min": 54.0},
            {"k": "title", "t": "شرح", "a": "right", "grow": True},
            {"k": "in_w", "t": "ورودی", "u": "(گرم)", "a": "left"},
            {"k": "out_w", "t": "خروجی", "u": "(گرم)", "a": "left"},
            {"k": "purity", "t": "عیار خروجی", "a": "center", "min": 52.0},
            {"k": "profit", "t": "سود ذوب", "u": "(گرم ۷۵۰)", "a": "left"},
        ], rows)

    def _part_balance(self, d):
        if not d:
            return
        self._section("بیلان", d.get("note") or "")
        rows = d.get("lines") or []
        if rows:
            self._grid([
                {"k": "name", "t": "قلم", "a": "right", "grow": True},
                {"k": "group", "t": "دسته", "a": "center", "min": 62.0},
                {"k": "qty", "t": "مقدار", "a": "left", "min": 70.0},
                {"k": "value", "t": "ارزش",
                 "u": "(%s)" % self.s.get("currency", "ریال"), "a": "left"},
            ], rows)
        if d.get("totals"):
            self._kv_block("", d["totals"])

    def _part_rates(self, rows):
        self._section("نرخ‌های ثبت‌شده", "روز به روز", len(rows or []))
        if not rows:
            return self._empty("نرخی ثبت نشده است.")
        self._grid([
            {"k": "day", "t": "تاریخ", "a": "center", "min": 56.0},
            {"k": "gram18", "t": "گرم ۷۵۰", "a": "left"},
            {"k": "mesghal", "t": "مظنه", "a": "left"},
            {"k": "silver", "t": "نقره", "a": "left"},
            {"k": "extra", "t": "سکه و ارز", "a": "right", "grow": True,
             "wrap": True},
        ], rows)


def book(spec):
    return Book(spec).build()
