#!/usr/bin/env python3
"""
test-gold-receipt-footer.py
---------------------------
Regression test for the Ayar receipt & statement branded footer update:
  1. Footers on customer receipts, bank statements, category statements, and
     full exports (export.pdf / پایان عیار) contain the official Ayar branding:
     - The Ayar logo mark
     - "عیار . سیستم حسابداری آنلاین"
     - "AyarDevelop.com"
  2. The old default "صادرشده از سامانهٔ عیار" is removed.
  3. The footer cannot be cleared or customized via parameters or query string.
  4. The receipt options form in public/gold.html no longer has the customizable
     footer input (#rc_footer or «پانویس»).
"""

import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "scripts"))

import gold_pdf
import gold_receipt as R
import _pdf_read


class TestReceiptBrandedFooter(unittest.TestCase):
    def setUp(self):
        self.spec = {
            "shop": "طلافروشی عیار",
            "subtitle": "دفتر حساب طلا و جواهر",
            "title": "صورتحساب مشتری",
            "issued_day": "2026-09-16",
            "issued_time": "14:30",
            "serial": "14050625-1-001",
            "party": {"name": "مشتری نمونه", "kind": "مشتری"},
            "rows": [
                {
                    "n": 1, "day": "2026-09-16", "desc": "خرید طلا", "detail": "",
                    "money": -50000000.0, "gold": 10.5, "pend": 0.0, "unit_fa": "",
                    "run_money": -50000000.0, "run_gold": 10.5
                }
            ],
            "totals": {"debit": 0, "credit": 50000000.0, "net": -50000000.0,
                       "run": -50000000.0, "gold": 10.5},
            "opts": {}
        }

    def test_customer_receipt_has_new_branding(self):
        receipt = R.Receipt(self.spec)
        blob = receipt.build()
        text = _pdf_read.text(blob)

        self.assertIn("عیار . سیستم حسابداری آنلاین", text,
                      "Brand title missing from customer receipt footer")
        self.assertIn("AyarDevelop.com", text,
                      "Website URL missing from customer receipt footer")
        self.assertNotIn("صادرشده از سامانهٔ عیار", text,
                         "Old footer text still present on customer receipt")

    def test_footer_cannot_be_overridden_or_cleared(self):
        # Even if a caller passes custom footer or empty string in spec
        spec_custom = dict(self.spec)
        spec_custom["footer"] = "پانویس دلخواه من"
        receipt = R.Receipt(spec_custom)
        blob = receipt.build()
        text = _pdf_read.text(blob)

        self.assertNotIn("پانویس دلخواه من", text,
                         "Footer should not be customizable via spec")
        self.assertIn("عیار . سیستم حسابداری آنلاین", text)
        self.assertIn("AyarDevelop.com", text)

        spec_empty = dict(self.spec)
        spec_empty["footer"] = ""
        receipt_empty = R.Receipt(spec_empty)
        blob_empty = receipt_empty.build()
        text_empty = _pdf_read.text(blob_empty)

        self.assertIn("عیار . سیستم حسابداری آنلاین", text_empty,
                      "Footer should not be clearable")
        self.assertIn("AyarDevelop.com", text_empty)

    def test_logo_image_embedded_in_pdf(self):
        receipt = R.Receipt(self.spec)
        blob = receipt.build()
        objs = _pdf_read._objects(blob)

        has_image_do = False
        for obj_num, body in objs.items():
            stream = _pdf_read._stream_of(body)
            if stream and b"/Im" in stream and b"Do" in stream:
                has_image_do = True
                break

        self.assertTrue(has_image_do,
                        "PDF page content stream must contain /Im Do to render the logo image")

    def test_multi_page_receipt_has_footer_on_every_page(self):
        # Build multi-page receipt with many rows
        rows = []
        for i in range(1, 40):
            rows.append({
                "n": i, "day": "2026-09-16", "desc": "معامله شماره %d" % i,
                "detail": "شرح معامله", "money": 1000000.0, "gold": 1.0,
                "pend": 0.0, "unit_fa": "", "run_money": i * 1000000.0,
                "run_gold": i * 1.0
            })
        spec_multi = dict(self.spec, rows=rows)
        receipt = R.Receipt(spec_multi)
        blob = receipt.build()

        # Check all pages
        objs = _pdf_read._objects(blob)
        # Verify text on page 1 and page 2
        p1_text = _pdf_read.text(blob, page=1)
        p2_text = _pdf_read.text(blob, page=2)

        self.assertIn("عیار . سیستم حسابداری آنلاین", p1_text)
        self.assertIn("AyarDevelop.com", p1_text)
        self.assertIn("عیار . سیستم حسابداری آنلاین", p2_text)
        self.assertIn("AyarDevelop.com", p2_text)

    def test_export_book_has_branded_footer(self):
        book_spec = {
            "shop": "طلافروشی عیار",
            "title": "پایان عیار",
            "issued_day": "2026-09-16",
            "parts": ["customers"],
            "data": {
                "customers": [
                    {"name": "مشتری اول", "phone": "09120000000", "money": 10000, "gold": 0}
                ]
            },
            "opts": {}
        }
        book = R.Book(book_spec)
        blob = book.build()
        text = _pdf_read.text(blob)

        self.assertIn("عیار . سیستم حسابداری آنلاین", text,
                      "Export book footer must have brand title")
        self.assertIn("AyarDevelop.com", text,
                      "Export book footer must have website URL")
        self.assertNotIn("صادرشده از سامانهٔ عیار", text)

    def test_ui_no_custom_footer_input(self):
        gold_html = os.path.join(BASE, "public", "gold.html")
        with open(gold_html, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertNotIn('id="rc_footer"', content,
                         "rc_footer input element must be removed from gold.html")
        self.assertNotIn('label>پانویس<', content,
                         "«پانویس» label must be removed from the receipt options in gold.html")
        self.assertNotIn("footer=", content.split("function rcpUrl()")[1].split("return ")[0],
                         "rcpUrl should not append footer= parameter")


if __name__ == "__main__":
    unittest.main()
