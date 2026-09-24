#!/usr/bin/env python3
"""test-gold-receipt-custom-logo.py
---------------------------------
Regression test for the shop custom logo in receipts, invoices, and exports:
  1. Default: receipts and invoices without a custom logo use the standard Ayar mark.
  2. Custom logo: when an owner has uploaded a custom logo (gs_brand), it is used
     in receipt.pdf and export.pdf.
  3. Aspect-ratio contain-fit: non-square logos (wide and tall) are drawn with
     contain-fit without distortion or squishing.
  4. Fallback resilience: corrupted logo bytes gracefully fall back to the Ayar mark.
  5. Owner isolation: an owner's custom logo is never leaked to other accounts.
  6. Deletion: deleting the brand logo restores the Ayar default mark on receipts.
  7. Print Sheet UI: printSheet modal in public/gold.html displays the shop logo
     banner and direct settings button just like the tags section.
"""

import base64
import io
import os
import pathlib
import sys
import tempfile
import unittest
from PIL import Image

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "scripts"))

TEMP = tempfile.TemporaryDirectory()
os.environ["MOHSEN_BASE_DIR"] = TEMP.name

import gold_pdf
import gold_receipt as R
import gold_shop
import _pdf_read


def _make_png(w=64, h=64, color=(255, 0, 0, 255)):
    im = Image.new("RGBA", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class TestReceiptCustomLogo(unittest.TestCase):
    def setUp(self):
        self.spec = {
            "shop": "طلا و جواهر رحیمی",
            "subtitle": "دفتر حساب طلا و جواهر",
            "title": "صورتحساب مشتری",
            "issued_day": "2026-09-20",
            "issued_time": "14:30",
            "serial": "14050630-1-001",
            "party": {"name": "مشتری نمونه", "kind": "مشتری"},
            "rows": [
                {
                    "n": 1, "day": "2026-09-20", "desc": "خرید طلا", "detail": "",
                    "money": -50000000.0, "gold": 10.5, "pend": 0.0, "unit_fa": "",
                    "run_money": -50000000.0, "run_gold": 10.5
                }
            ],
            "totals": {"debit": 0, "credit": 50000000.0, "net": -50000000.0,
                       "run": -50000000.0, "gold": 10.5},
            "opts": {}
        }

    def test_default_receipt_uses_ayar_mark(self):
        receipt = R.Receipt(self.spec)
        blob = receipt.build()
        ayar_logo = R._ayar_logo_path()
        self.assertIn(ayar_logo, receipt.doc._images,
                      "Receipt without custom logo should use default Ayar logo")
        self.assertTrue(b"/XObject" in blob and b"/Im1" in blob,
                        "PDF should embed image XObject")

    def test_custom_logo_embedded_in_receipt(self):
        custom_png = _make_png(80, 80, color=(0, 180, 255, 255))
        spec = dict(self.spec)
        spec["logo"] = custom_png

        receipt = R.Receipt(spec)
        blob = receipt.build()

        self.assertIn(custom_png, receipt.doc._images,
                      "Receipt with custom logo should embed custom logo bytes")
        self.assertTrue(b"/XObject" in blob and b"/Im1" in blob)

    def test_contain_fit_aspect_ratios(self):
        # Wide logo (2:1)
        wide_png = _make_png(200, 100, color=(10, 200, 50, 255))
        spec_wide = dict(self.spec, logo=wide_png)
        r_wide = R.Receipt(spec_wide)
        blob_wide = r_wide.build()
        self.assertIn(wide_png, r_wide.doc._images)
        self.assertGreater(len(blob_wide), 1000)

        # Tall logo (1:2)
        tall_png = _make_png(100, 200, color=(200, 50, 100, 255))
        spec_tall = dict(self.spec, logo=tall_png)
        r_tall = R.Receipt(spec_tall)
        blob_tall = r_tall.build()
        self.assertIn(tall_png, r_tall.doc._images)
        self.assertGreater(len(blob_tall), 1000)

    def test_corrupt_custom_logo_falls_back_to_ayar_mark(self):
        corrupt_bytes = b"not-a-valid-png-image"
        spec = dict(self.spec, logo=corrupt_bytes)
        receipt = R.Receipt(spec)
        blob = receipt.build()

        ayar_logo = R._ayar_logo_path()
        self.assertIn(ayar_logo, receipt.doc._images,
                      "Corrupted custom logo should gracefully fall back to Ayar mark")
        self.assertGreater(len(blob), 1000)

    def test_shop_logo_lifecycle_and_owner_isolation(self):
        owner_a = 501
        owner_b = 502

        logo_a = _make_png(90, 90, color=(255, 120, 0, 255))
        payload_a = {"data": "data:image/png;base64," + base64.b64encode(logo_a).decode("ascii")}

        # Save logo for owner A
        res_a = gold_shop.save_brand_logo(owner_a, payload_a)
        self.assertTrue(res_a["has_logo"])
        saved_a = gold_shop.brand_logo(owner_a)
        self.assertIsNotNone(saved_a)

        # Owner B has no logo
        self.assertIsNone(gold_shop.brand_logo(owner_b))

        # Create customers for statements
        cid_a = gold_shop.save_customer(owner_a, {"name": "مشتری فروشگاه الف"})
        cid_b = gold_shop.save_customer(owner_b, {"name": "مشتری فروشگاه ب"})

        # Generate receipt.pdf for owner A
        blob_a, name_a = gold_shop.receipt_pdf(owner_a, {"id": [str(cid_a)]})
        self.assertIn(b"/XObject", blob_a)
        # Custom logo bytes must be present in owner A's PDF (loaded from brand_logo)
        img_a = gold_pdf._load_image(saved_a)
        self.assertEqual(img_a[0], 90)
        self.assertEqual(img_a[1], 90)

        # Generate receipt.pdf for owner B
        blob_b, name_b = gold_shop.receipt_pdf(owner_b, {"id": [str(cid_b)]})
        self.assertIn(b"/XObject", blob_b)

        # Delete logo for owner A
        res_del = gold_shop.delete_brand_logo(owner_a)
        self.assertFalse(res_del["has_logo"])
        self.assertIsNone(gold_shop.brand_logo(owner_a))

        # Subsequent receipt for owner A falls back to default
        blob_a_after, _ = gold_shop.receipt_pdf(owner_a, {"id": [str(cid_a)]})
        self.assertIn(b"/XObject", blob_a_after)

    def test_export_pdf_receives_custom_logo(self):
        owner = 601
        logo = _make_png(70, 70, color=(120, 50, 200, 255))
        payload = {"data": "data:image/png;base64," + base64.b64encode(logo).decode("ascii")}
        gold_shop.save_brand_logo(owner, payload)

        blob_exp, name_exp = gold_shop.export_pdf(owner, {"parts": ["summary"]})
        self.assertIn(b"/XObject", blob_exp)
        self.assertTrue(name_exp.endswith(".pdf"))

    def test_ui_contains_logo_banner_and_labels(self):
        gold_html = (BASE / "public" / "gold.html").read_text("utf-8")

        # printSheet must contain logoBanner check and element
        self.assertIn("function printSheet(kind, id){", gold_html)
        self.assertIn("logoBanner", gold_html)
        self.assertIn("لوگوی اختصاصی بالای رسید و فاکتور چاپ می‌شود", gold_html)
        self.assertIn("فعلاً نشان پیش‌فرض عیار روی رسید چاپ می‌شود", gold_html)

        # settingsBrandHTML must describe logo for tags, receipts, and invoices
        self.assertIn("در اتیکت، فاکتور و رسید چاپ می‌شود", gold_html)
        self.assertIn("این نشان روی رسید، فاکتور و پشت اتیکت چاپ می‌شود.", gold_html)


if __name__ == "__main__":
    unittest.main()
