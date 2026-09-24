"""Jewelry Product Tag Module for AYAR.

Supports real physical jewelry label media:
1. TYPE A — FOLD-OVER / BUTTERFLY (تاشو یکتکه):
   Continuous elongated label with FRONT on one half, BACK on the other half,
   and a central fold/wrap region.
2. TYPE B — TWO-PANEL / RAT-TAIL (دوطرفه دم‌باریک):
   Two printable panels (FRONT and BACK) connected by a narrow adhesive-free tail
   that wraps around the jewelry piece.

Information Architecture:
- FRONT: Customer-facing product data (Product name, Weight, Percentage).
- BACK: Merchant branding (Store logo, Full store name).
"""
import math
import re

import gold_pdf as P

MM = 72.0 / 25.4

# ══ Physical Label Families & Dimensions ═════════════════════════════════════

FAMILIES = {
    "fold_over": {
        "id": "fold_over",
        "name": "تاشو یکتکه",
        "hint": "پروانه‌ای با خط تا در وسط",
        "default_size": "fold_72x14",
    },
    "rat_tail": {
        "id": "rat_tail",
        "name": "دوطرفه دم‌باریک",
        "hint": "دو پنل متصل با دم باریک",
        "default_size": "tail_84x12",
    },
}

SIZES = {
    "fold_72x14": {
        "id": "fold_72x14",
        "family": "fold_over",
        "label": "۷۲×۱۴ میلی‌متر (استاندارد)",
        "width_mm": 72.0,
        "height_mm": 14.0,
        "front_w_mm": 34.0,
        "back_w_mm": 34.0,
        "fold_gap_mm": 4.0,
    },
    "fold_60x14": {
        "id": "fold_60x14",
        "family": "fold_over",
        "label": "۶۰×۱۴ میلی‌متر (متوسط)",
        "width_mm": 60.0,
        "height_mm": 14.0,
        "front_w_mm": 28.5,
        "back_w_mm": 28.5,
        "fold_gap_mm": 3.0,
    },
    "fold_56x13": {
        "id": "fold_56x13",
        "family": "fold_over",
        "label": "۵۶×۱۳ میلی‌متر (کلاسیک / Zebra)",
        "width_mm": 56.0,
        "height_mm": 13.0,
        "front_w_mm": 26.5,
        "back_w_mm": 26.5,
        "fold_gap_mm": 3.0,
    },
    "tail_84x12": {
        "id": "tail_84x12",
        "family": "rat_tail",
        "label": "۸۴×۱۲ میلی‌متر (استاندارد)",
        "width_mm": 84.0,
        "height_mm": 12.0,
        "front_w_mm": 25.0,
        "back_w_mm": 25.0,
        "tail_len_mm": 34.0,
        "tail_h_mm": 3.0,
    },
    "tail_74x10": {
        "id": "tail_74x10",
        "family": "rat_tail",
        "label": "۷۴×۱۰ میلی‌متر (ظریف)",
        "width_mm": 74.0,
        "height_mm": 10.0,
        "front_w_mm": 22.0,
        "back_w_mm": 22.0,
        "tail_len_mm": 30.0,
        "tail_h_mm": 2.6,
    },
}

# Backward compatibility aliases for old flat sizes
SIZE_ALIASES = {
    "60x30": "fold_72x14",
    "50x30": "fold_56x13",
}

TEMPLATES = {
    "signature": {"id": "signature", "name": "امضا", "hint": "نوار هویت و مهر درصد"},
    "halo": {"id": "halo", "name": "هاله", "hint": "مدال گرد و تعادل آرام"},
    "line": {"id": "line", "name": "خط", "hint": "چیدمان تحریری و خطوط شاخص"},
    "heritage": {"id": "heritage", "name": "میراث", "hint": "قاب کارتوش سنتی و اصالت"},
}

INK = (0.08, 0.075, 0.065)
SOFT = (0.32, 0.29, 0.24)
GOLD = (0.57, 0.40, 0.10)
GOLD_LIGHT = (0.965, 0.94, 0.86)
PAPER = (1.0, 1.0, 1.0)
FAINT = (0.72, 0.69, 0.63)
DARK_BAR = (0.12, 0.105, 0.08)


def public_config():
    return {
        "default_family": "fold_over",
        "default_size": "fold_72x14",
        "default_template": "signature",
        "families": list(FAMILIES.values()),
        "sizes": list(SIZES.values()),
        "templates": list(TEMPLATES.values()),
    }


# ══ Input Normalization & Validation ═════════════════════════════════════════

def normalize_number_str(s):
    """Normalize Persian, Arabic-Indic, and English digits and decimal separators."""
    if s is None:
        return ""
    s = str(s).strip()
    if not s:
        return ""
    # Map Persian digits (۰-۹) and Arabic-Indic digits (٠-٩) to ASCII 0-9
    trans = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    s = s.translate(trans)
    # Persian momayyez (٫) -> dot
    s = s.replace("٫", ".")
    # Arabic comma (،) and spaces
    s = s.replace("،", "")
    s = re.sub(r"\s+", "", s)
    # Decimal and thousand separators:
    if "," in s and "." in s:
        s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    return s


def _fa(s):
    return str(s).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def _weight_str(v):
    return _fa("%.3f" % v) + " گرم"


def _pct_str(v):
    formatted = ("%.2f" % v).rstrip("0").rstrip(".")
    if not formatted:
        formatted = "0"
    return _fa(formatted) + "٪"


def validate(body):
    body = body or {}
    name = re.sub(r"[\r\n\t]+", " ", str(body.get("product_name") or "")).strip()
    if not name or len(name) > 40:
        raise ValueError("نام محصول باید بین ۱ تا ۴۰ نویسه باشد.")

    raw_size = str(body.get("size") or "fold_72x14")
    size = SIZE_ALIASES.get(raw_size, raw_size)
    if size not in SIZES:
        raise ValueError("اندازهٔ اتیکت معتبر نیست.")

    template = str(body.get("template") or "signature")
    if template not in TEMPLATES:
        raise ValueError("طرح اتیکت معتبر نیست.")

    family = str(body.get("family") or SIZES[size]["family"])
    if family not in FAMILIES:
        family = SIZES[size]["family"]

    w_str = normalize_number_str(body.get("weight"))
    try:
        weight = float(w_str)
    except (TypeError, ValueError):
        raise ValueError("وزن وارد شده معتبر نیست.")
    if not math.isfinite(weight) or weight < 0.001 or weight > 9999.999:
        raise ValueError("وزن باید بین ۰٫۰۰۱ تا ۹۹۹۹٫۹۹۹ گرم باشد.")
    weight = round(weight, 3)

    p_str = normalize_number_str(body.get("percentage"))
    try:
        pct = float(p_str)
    except (TypeError, ValueError):
        raise ValueError("درصد وارد شده معتبر نیست.")
    if not math.isfinite(pct) or pct < 0.0 or pct > 100.0:
        raise ValueError("درصد باید بین ۰ تا ۱۰۰ باشد.")
    pct = round(pct, 2)

    c_str = normalize_number_str(body.get("copies") or 1)
    try:
        copies = int(float(c_str))
    except (TypeError, ValueError):
        copies = 0
    if not 1 <= copies <= 100:
        raise ValueError("تعداد نسخه باید بین ۱ تا ۱۰۰ باشد.")

    return {
        "product_name": name,
        "weight": weight,
        "percentage": pct,
        "size": size,
        "family": family,
        "template": template,
        "copies": copies,
    }


# ══ Drawing Primitives & Typography Auto-Fit ═════════════════════════════════

def _rect(p, x, y, w, h, **kw):
    p.rect(x * MM, y * MM, w * MM, h * MM, **kw)


def _line(p, x1, y1, x2, y2, **kw):
    p.line(x1 * MM, y1 * MM, x2 * MM, y2 * MM, **kw)


def _circle(p, cx, cy, r, **kw):
    p.circle(cx * MM, cy * MM, r * MM, **kw)


def _text(p, s, x, y, size=7.0, font="R", color=INK, align="right"):
    return p.text(s, x * MM, y * MM, size, font, color, align)


def fit_store_name(page, text, cx_mm, cy_mm, max_w_mm, max_h_mm,
                   target_size=7.2, min_size=4.8, font="B", color=INK, align="center"):
    """Auto-fit merchant store name without ever using ellipsis or truncation.

    1. Attempts full target font size on a single line.
    2. Progressively scales down font size to min_size.
    3. If still too wide, splits into a balanced two-line layout.
    4. Preserves the full store name completely.
    """
    f = page.doc.font(font)
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return target_size

    max_w_pt = max_w_mm * MM

    # 1. Try single line from target_size down to min_size
    sz = target_size
    while sz >= min_size:
        w_pt = f.width(text, sz)
        if w_pt <= max_w_pt:
            _text(page, text, cx_mm, cy_mm, sz, font, color, align)
            return sz
        sz -= 0.2

    # 2. Try 2-line split
    words = text.split(" ")
    if len(words) > 1:
        best_split = None
        best_diff = float("inf")
        for i in range(1, len(words)):
            l1 = " ".join(words[:i])
            l2 = " ".join(words[i:])
            w1 = f.width(l1, 1.0)
            w2 = f.width(l2, 1.0)
            diff = abs(w1 - w2)
            if diff < best_diff:
                best_diff = diff
                best_split = (l1, l2)

        if best_split:
            l1, l2 = best_split
            two_target = min(target_size * 0.85, 6.0)
            two_min = 4.4
            two_sz = two_target
            while two_sz >= two_min:
                w1 = f.width(l1, two_sz)
                w2 = f.width(l2, two_sz)
                if max(w1, w2) <= max_w_pt:
                    leading_mm = (two_sz * 1.18) / MM
                    _text(page, l1, cx_mm, cy_mm + leading_mm * 0.5, two_sz, font, color, align)
                    _text(page, l2, cx_mm, cy_mm - leading_mm * 0.5, two_sz, font, color, align)
                    return two_sz
                two_sz -= 0.2

            # Proportional scale for 2 lines if very long
            max_unit = max(f.width(l1, 1.0), f.width(l2, 1.0))
            fit_sz = max(4.0, max_w_pt / max_unit)
            leading_mm = (fit_sz * 1.18) / MM
            _text(page, l1, cx_mm, cy_mm + leading_mm * 0.5, fit_sz, font, color, align)
            _text(page, l2, cx_mm, cy_mm - leading_mm * 0.5, fit_sz, font, color, align)
            return fit_sz

    # 3. Fallback single line proportional fit
    unit = f.width(text, 1.0)
    fit_sz = max(4.0, max_w_pt / unit)
    _text(page, text, cx_mm, cy_mm, fit_sz, font, color, align)
    return fit_sz


def fit_product_name(page, text, rx_mm, cy_mm, max_w_mm,
                     target_size=8.4, min_size=6.6, font="B", color=INK, align="right"):
    """Render customer-facing product name prominently with responsive fit."""
    f = page.doc.font(font)
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return target_size

    max_w_pt = max_w_mm * MM
    sz = target_size
    while sz >= min_size:
        w_pt = f.width(text, sz)
        if w_pt <= max_w_pt:
            _text(page, text, rx_mm, cy_mm, sz, font, color, align)
            return sz
        sz -= 0.2

    # Proportional fit without clipping or ellipsis
    unit = f.width(text, 1.0)
    fit_sz = max(5.2, max_w_pt / unit)
    _text(page, text, rx_mm, cy_mm, fit_sz, font, color, align)
    return fit_sz


def _draw_logo(page, logo, cx_mm, cy_mm, max_w_mm, max_h_mm, circular_medallion=False):
    """Draw store logo with aspect-ratio contain-fit, or AYAR fallback mark."""
    if logo:
        try:
            img = page.doc.image(logo)
            aspect = float(img.w) / float(img.h) if img.h else 1.0
        except Exception:
            img = None
            aspect = 1.0

        if img:
            if aspect > (max_w_mm / max_h_mm):
                draw_w = max_w_mm
                draw_h = max_w_mm / aspect
            else:
                draw_h = max_h_mm
                draw_w = max_h_mm * aspect
            draw_x = cx_mm - draw_w / 2.0
            draw_y = cy_mm - draw_h / 2.0
            page.image(logo, draw_x * MM, draw_y * MM, draw_w * MM, draw_h * MM)
            return
    # Fallback AYAR mark
    r = min(max_w_mm, max_h_mm) / 2.0
    _circle(page, cx_mm, cy_mm, r, color=DARK_BAR, border=GOLD, bw=0.7)
    _text(page, "ع", cx_mm, cy_mm - r * 0.35, r * MM * 0.95, "B", (1, 0.84, 0.43), "center")


# ══ Template Renderers ═══════════════════════════════════════════════════════

def _draw_front_signature(page, fx, fy, fw, fh, product, weight, pct):
    """Front panel: Signature template."""
    safe_pad = 1.6
    px = fx + fw - safe_pad
    avail_w = fw - safe_pad * 2.0

    # 1. Product Name (Top)
    py = fy + fh - 3.7
    fit_product_name(page, product, px, py, avail_w, target_size=8.2, min_size=6.6, color=INK)

    # 2. Subtle separator rule with clear margin
    _line(page, fx + safe_pad, fy + fh - 5.5, fx + fw - safe_pad, fy + fh - 5.5, color=GOLD, w=0.6)

    # 3. Weight (Bottom Right) & Percentage badge (Bottom Left)
    wy = fy + 1.8
    _text(page, weight, px, wy, size=9.2, font="B", color=INK, align="right")

    # Percentage pill badge
    pw = 6.0
    ph = 3.9
    pill_x = fx + safe_pad
    pill_y = fy + 1.2
    _rect(page, pill_x, pill_y, pw, ph, color=GOLD_LIGHT, radius=1.0, border=GOLD, bw=0.6)
    _text(page, pct, pill_x + pw / 2.0, pill_y + 1.0, size=6.2, font="B", color=GOLD, align="center")


def _draw_back_signature(page, bx, by, bw, bh, shop, logo):
    """Back panel: Signature template."""
    pad = 1.5
    _rect(page, bx + pad, by + pad, bw - pad * 2, bh - pad * 2, color=DARK_BAR, radius=1.6)

    cx = bx + bw / 2.0
    # Store logo in upper half
    logo_cy = by + bh - 4.5
    _draw_logo(page, logo, cx, logo_cy, 8.0, min(bh * 0.48, 6.2))

    # Store name in lower half with auto-fit
    fit_store_name(page, shop, cx, by + 2.4, bw - pad * 3, 4.2,
                   target_size=7.0, min_size=4.8, color=(1.0, 0.90, 0.68), align="center")


def _draw_front_halo(page, fx, fy, fw, fh, product, weight, pct):
    """Front panel: Halo template (Bug 5 collision-free)."""
    safe_pad = 1.8
    avail_w = fw - safe_pad * 2.0
    cx = fx + fw / 2.0

    # 1. Product Name (centered with ample clear space)
    prod_y = fy + fh - 3.7
    fit_product_name(page, product, cx, prod_y, avail_w, target_size=8.2, min_size=6.6,
                     color=INK, align="center")

    # 2. Decorative rule strictly separated from text (clearance > 1.4 mm)
    rule_y = fy + fh - 5.8
    _line(page, fx + safe_pad + 2.0, rule_y, fx + fw - safe_pad - 2.0, rule_y, color=FAINT, w=0.55)

    # 3. Bottom row: Weight and Percentage
    bot_y = fy + 1.8
    _text(page, weight, fx + fw - safe_pad, bot_y, size=8.8, font="B", color=INK, align="right")
    _text(page, pct, fx + safe_pad, bot_y, size=7.4, font="B", color=GOLD, align="left")


def _draw_back_halo(page, bx, by, bw, bh, shop, logo):
    """Back panel: Halo template with circular medallion composition."""
    cx = bx + bw / 2.0
    # Circular medallion in upper portion
    r = min(bh * 0.28, 3.8)
    medallion_cy = by + bh - r - 1.4

    # Medallion background & gold ring
    _circle(page, cx, medallion_cy, r, color=(0.98, 0.96, 0.90), border=GOLD, bw=0.75)
    # Inner subtle rim
    _circle(page, cx, medallion_cy, r * 0.88, border=FAINT, bw=0.35)

    # Logo contain-fit inside medallion
    inscribed = r * 1.35
    _draw_logo(page, logo, cx, medallion_cy, inscribed, inscribed, circular_medallion=True)

    # Store name centered safely below the medallion (clearance > 1 mm)
    fit_store_name(page, shop, cx, by + 2.0, bw - 3.6, 4.0,
                   target_size=6.8, min_size=4.8, color=INK, align="center")


def _draw_front_line(page, fx, fy, fw, fh, product, weight, pct):
    """Front panel: Line template."""
    pad = 1.6
    px = fx + fw - pad
    avail_w = fw - pad * 2.0

    # 1. Product Name (Top)
    py = fy + fh - 3.7
    fit_product_name(page, product, px, py, avail_w, target_size=8.2, min_size=6.6, color=INK)

    # Vertical accent bar separating percentage block
    bar_x = fx + 7.2
    _line(page, bar_x, fy + 1.2, bar_x, fy + fh - 5.4, color=GOLD, w=0.8)

    # Weight
    wy = fy + 1.8
    _text(page, weight, px, wy, size=9.2, font="B", color=INK, align="right")

    # Percentage chip
    pw = 5.4
    ph = 3.9
    chip_x = fx + pad
    chip_y = fy + 1.2
    _rect(page, chip_x, chip_y, pw, ph, color=DARK_BAR, radius=1.0)
    _text(page, pct, chip_x + pw / 2.0, chip_y + 1.0, size=6.0, font="B", color=(1.0, 0.90, 0.68), align="center")


def _draw_back_line(page, bx, by, bw, bh, shop, logo):
    """Back panel: Line template."""
    pad = 1.5
    _line(page, bx + bw - pad, by + pad, bx + bw - pad, by + bh - pad, color=GOLD, w=1.0)

    cx = bx + (bw - pad) / 2.0
    logo_cy = by + bh - 4.4
    _draw_logo(page, logo, cx, logo_cy, 7.5, min(bh * 0.48, 6.0))

    fit_store_name(page, shop, cx, by + 2.2, bw - pad * 3, 4.0,
                   target_size=6.8, min_size=4.8, color=SOFT, align="center")


def _draw_front_heritage(page, fx, fy, fw, fh, product, weight, pct):
    """Front panel: Heritage template."""
    pad = 1.2
    # Fine jewelry cartouche double border
    _rect(page, fx + pad, fy + pad, fw - pad * 2, fh - pad * 2, border=INK, bw=0.6, radius=1.4)
    _rect(page, fx + pad + 0.9, fy + pad + 0.9, fw - (pad + 0.9) * 2, fh - (pad + 0.9) * 2,
          border=GOLD, bw=0.35, radius=1.0)

    avail_w = fw - (pad + 1.8) * 2
    cx = fx + fw / 2.0

    # Product Name
    fit_product_name(page, product, cx, fy + fh - 3.9, avail_w,
                     target_size=8.0, min_size=6.5, color=INK, align="center")

    # Decorative bottom pill cartouche
    pill_w = fw - (pad + 2.0) * 2
    pill_h = 4.2
    pill_x = fx + (fw - pill_w) / 2.0
    pill_y = fy + 1.8
    _rect(page, pill_x, pill_y, pill_w, pill_h, color=GOLD_LIGHT, radius=1.2, border=GOLD, bw=0.45)

    _text(page, weight, pill_x + pill_w - 1.2, pill_y + 1.1, size=8.2, font="B", color=INK, align="right")
    _text(page, pct, pill_x + 1.2, pill_y + 1.1, size=7.2, font="B", color=GOLD, align="left")


def _draw_back_heritage(page, bx, by, bw, bh, shop, logo):
    """Back panel: Heritage template."""
    pad = 1.2
    _rect(page, bx + pad, by + pad, bw - pad * 2, bh - pad * 2, border=INK, bw=0.6, radius=1.4)
    _rect(page, bx + pad + 0.9, by + pad + 0.9, bw - (pad + 0.9) * 2, bh - (pad + 0.9) * 2,
          border=GOLD, bw=0.35, radius=1.0)

    cx = bx + bw / 2.0
    r = min(bh * 0.26, 3.4)
    logo_cy = by + bh - r - 1.8
    _circle(page, cx, logo_cy, r, color=GOLD_LIGHT, border=GOLD, bw=0.5)
    inscribed = r * 1.35
    _draw_logo(page, logo, cx, logo_cy, inscribed, inscribed, circular_medallion=True)

    fit_store_name(page, shop, cx, by + 2.2, bw - (pad + 1.8) * 2, 4.0,
                   target_size=6.8, min_size=4.8, color=INK, align="center")


# ══ Master Drawing Dispatcher ═════════════════════════════════════════════════

DRAW_DISPATCH = {
    "signature": (_draw_front_signature, _draw_back_signature),
    "halo": (_draw_front_halo, _draw_back_halo),
    "line": (_draw_front_line, _draw_back_line),
    "heritage": (_draw_front_heritage, _draw_back_heritage),
}


def draw(page, spec, logo):
    sz = SIZES[spec["size"]]
    w_mm, h_mm = sz["width_mm"], sz["height_mm"]
    # Total background
    page.rect(0, 0, w_mm * MM, h_mm * MM, color=PAPER)

    shop = spec["shop"]
    product = spec["product_name"]
    weight = _weight_str(spec["weight"])
    pct = _pct_str(spec["percentage"])
    template = spec["template"]

    draw_front, draw_back = DRAW_DISPATCH.get(template, DRAW_DISPATCH["signature"])

    back_w = sz["back_w_mm"]
    front_w = sz["front_w_mm"]

    # BACK panel: Left side [0 .. back_w]
    draw_back(page, 0.0, 0.0, back_w, h_mm, shop, logo)

    # FRONT panel: Right side [w_mm - front_w .. w_mm]
    fx = w_mm - front_w
    draw_front(page, fx, 0.0, front_w, h_mm, product, weight, pct)

    # Central fold or neck area has NO text and safe boundaries


def build(body, shop, logo):
    spec = validate(body)
    spec["shop"] = (str(shop or "عیار").strip() or "عیار")[:60]
    s = SIZES[spec["size"]]
    doc = P.Document(
        size=(s["width_mm"] * MM, s["height_mm"] * MM),
        title="اتیکت",
        author=spec["shop"],
    )
    for _ in range(spec["copies"]):
        draw(doc.page(), spec, logo)
    return doc.build(), "etiket-%s.pdf" % spec["size"]
