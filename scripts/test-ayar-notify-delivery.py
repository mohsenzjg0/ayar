#!/usr/bin/env python3
"""scripts/test-ayar-notify-delivery.py
---------------------------------------
Regression test for release system Telegram notifications:
  1. deploy/ayar.py must run ayar_notify with SYNC=True so CLI does not exit
     and kill the notification thread mid-flight.
  2. ayar_notify.send in SYNC mode immediately dispatches via transport/send.
  3. ayar_notify in async mode does not use killable daemon threads, and flush()
     waits for pending delivery.
  4. test_updated formats commit, subject, and trailers properly.
  5. Missing credentials return False cleanly without raising.
"""

import os
import pathlib
import sys
import threading
import time
import unittest

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import ayar_notify


class TestAyarNotifyDelivery(unittest.TestCase):
    def setUp(self):
        self.sent = []
        ayar_notify.TRANSPORT = lambda t, c, text: self.sent.append((t, c, text))
        os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_TOKEN"
        os.environ["TELEGRAM_ADMIN_ID"] = "999888"

    def tearDown(self):
        ayar_notify.TRANSPORT = None
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        os.environ.pop("TELEGRAM_ADMIN_ID", None)

    def test_sync_mode_delivers_immediately(self):
        ayar_notify.SYNC = True
        ok = ayar_notify.test_updated("ea751f87c7f425be4a4105c38d772c16f0530e53",
                                     "اعلان‌ها: تست استقرار",
                                     ["notif_cta_mark_read"])
        self.assertTrue(ok)
        self.assertEqual(len(self.sent), 1)
        token, chat, text = self.sent[0]
        self.assertEqual(token, "123456:TEST_TOKEN")
        self.assertEqual(chat, "999888")
        self.assertIn("سایت تست به‌روز شد", text)
        self.assertIn("ea751f87c7", text)
        self.assertIn("notif_cta_mark_read", text)

    def test_ayar_cli_defaults_to_sync(self):
        """deploy/ayar.py must ensure AYAR_NOTIFY_SYNC=1 and ayar_notify.SYNC=True."""
        # Read deploy/ayar.py source to verify contractual requirement
        src = (BASE / "deploy" / "ayar.py").read_text(encoding="utf-8")
        self.assertTrue(
            "AYAR_NOTIFY_SYNC" in src or "ayar_notify.SYNC = True" in src,
            "deploy/ayar.py must configure ayar_notify to be synchronous"
        )

    def test_flush_waits_for_async_delivery(self):
        ayar_notify.SYNC = False
        finished = []

        def slow_transport(t, c, text):
            time.sleep(0.1)
            finished.append(text)

        ayar_notify.TRANSPORT = slow_transport
        ok = ayar_notify.send("تست ارسال پس‌زمینه")
        self.assertTrue(ok)
        self.assertEqual(len(finished), 0, "Should still be in flight")
        ayar_notify.flush(timeout=2.0)
        self.assertEqual(len(finished), 1, "flush must wait for thread to finish")

    def test_missing_credentials_returns_false(self):
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        ok = ayar_notify.send("پیام بدون توکن")
        self.assertFalse(ok)
        self.assertEqual(len(self.sent), 0)


if __name__ == "__main__":
    unittest.main()
