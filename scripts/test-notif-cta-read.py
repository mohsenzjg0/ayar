#!/usr/bin/env python3
"""scripts/test-notif-cta-read.py
---------------------------------
Regression test for marking notifications as read when clicking CTAs or buttons inside .notif-card:
  1. Clicking a notification CTA (such as 'مشاهدهٔ فاکتور' notif-invoice, 'مشاهدهٔ گفتگو' notif-support,
     or 'مشاهدهٔ آفر' notif-offer) must immediately mark that specific notification as read.
  2. The unread dot (.notif-unread-dot) and .unread class must be removed from the DOM card immediately.
  3. Unread count (S.data.notifications.unread_count) and badge (#notifBadge, #notifbar) must synchronize.
  4. The read status must be queued and persisted via notifMarkRead.
  5. Other unread notifications must NOT be marked read (strictly isolated, no mark-all-read side effect).
  6. The target destination navigation (e.g. billInvoiceSheet, supportThread, proSheet) must continue.
  7. Clicking an already-read notification or a CTA inside it must NOT decrement count or send redundant read.
  8. Direct click on an unread notification card body also marks it as read.
"""
import os
import pathlib
import sys
import time
import unittest

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "scripts"))

from _cdp_driver import HeadlessChromium

GOLD_HTML_PATH = str(BASE / "public" / "gold.html")


class TestNotificationCtaRead(unittest.TestCase):
    def test_cta_and_card_click_marks_notification_read(self):
        with HeadlessChromium() as browser:
            tab = browser.new_tab()
            tab.enable_all()
            tab.navigate(f"file://{GOLD_HTML_PATH}")
            time.sleep(1)

            # Setup notification test environment with 3 unread notifications
            setup_script = """
            (() => {
                window.RELEASE = 'test-rel';
                window.S = window.S || {};
                window.S.data = {
                    release_features: { pro_billing: true, pro_hub: true },
                    notifications: {
                        unread_count: 3,
                        prominent_unread: []
                    }
                };
                window.NOTIF = {
                    tab: 'all',
                    shown: 20,
                    cache: [
                        {
                            id: 101,
                            title: 'فاکتور تمدید',
                            body: 'فاکتور شماره ۱۲ صادر شد.',
                            audience: 'billing:inv:12',
                            mode: 'silent',
                            read_at: null,
                            created_at: '2026-09-20T08:00:00Z'
                        },
                        {
                            id: 102,
                            title: 'پاسخ تیکت',
                            body: 'پاسخ تیکت شماره ۵۵ ارسال شد.',
                            audience: 'support:ticket:55',
                            mode: 'silent',
                            read_at: null,
                            created_at: '2026-09-20T08:05:00Z'
                        },
                        {
                            id: 103,
                            title: 'پیشنهاد ویژه عیار',
                            body: 'تخفیف اشتراک سالانه برای شما فعال شد.',
                            audience: 'billing:offer',
                            mode: 'silent',
                            read_at: null,
                            created_at: '2026-09-20T08:10:00Z'
                        }
                    ]
                };

                // Mock navigation functions to track calls
                window.__called = {};
                window.billInvoiceSheet = function(id){ window.__called['billInvoiceSheet'] = id; };
                window.supportThread = function(id){ window.__called['supportThread'] = id; };
                window.proSheet = function(){ window.__called['proSheet'] = true; };

                // Track notifRead calls
                window.__readCalls = [];
                const origFetch = window.fetch;
                window.fetch = function(url, opts){
                    if(typeof url === 'string' && url.includes('notifications/read')){
                        const body = JSON.parse((opts && opts.body) || '{}');
                        window.__readCalls.push({url: url, body: body});
                        return Promise.resolve({
                            ok: true,
                            status: 200,
                            json: () => Promise.resolve({ok: true, unread_count: S.data.notifications.unread_count})
                        });
                    }
                    return origFetch(url, opts);
                };

                // Open sheet and render notifications
                openSheet(notifShellHTML());
                notifPatch();

                return {
                    rendered: document.querySelectorAll('.notif-card').length,
                    unread: document.querySelectorAll('.notif-card.unread').length,
                    unread_count: S.data.notifications.unread_count
                };
            })()
            """
            init_res = tab.eval_js(setup_script)
            self.assertEqual(init_res["rendered"], 3)
            self.assertEqual(init_res["unread"], 3)
            self.assertEqual(init_res["unread_count"], 3)

            # -------------------------------------------------------------
            # STEP 1: Click on invoice CTA inside notification 101
            # -------------------------------------------------------------
            click_invoice_js = """
            (() => {
                const btn = document.querySelector('.notif-card[data-id="101"] .notif-inv-btn[data-act="notif-invoice"]');
                if(!btn) return {error: 'invoice button not found'};
                btn.click();
                return {ok: true};
            })()
            """
            res1 = tab.eval_js(click_invoice_js)
            self.assertTrue(res1.get("ok"), res1.get("error"))
            time.sleep(0.5)

            status1_js = """
            (() => {
                const c101 = document.querySelector('.notif-card[data-id="101"]');
                const c102 = document.querySelector('.notif-card[data-id="102"]');
                const c103 = document.querySelector('.notif-card[data-id="103"]');
                return {
                    c101_unread: c101 ? c101.classList.contains('unread') : null,
                    c101_dot: c101 ? !!c101.querySelector('.notif-unread-dot') : null,
                    c102_unread: c102 ? c102.classList.contains('unread') : null,
                    c102_dot: c102 ? !!c102.querySelector('.notif-unread-dot') : null,
                    c103_unread: c103 ? c103.classList.contains('unread') : null,
                    c103_dot: c103 ? !!c103.querySelector('.notif-unread-dot') : null,
                    cache101_read_at: NOTIF.cache[0].read_at,
                    cache102_read_at: NOTIF.cache[1].read_at,
                    cache103_read_at: NOTIF.cache[2].read_at,
                    unread_count: S.data.notifications.unread_count,
                    unread_tab_text: (document.querySelector('#notifbar button[data-tab="unread"]') || {}).textContent,
                    badge_text: (document.getElementById('notifBadge') || {}).textContent,
                    badge_hidden: document.getElementById('notifBadge') ? document.getElementById('notifBadge').hasAttribute('hidden') : null,
                    read_calls: window.__readCalls.slice(),
                    nav_called: Object.assign({}, window.__called)
                };
            })()
            """
            s1 = tab.eval_js(status1_js)

            # Notification 101 should be marked read
            self.assertFalse(s1["c101_unread"], "Card 101 must not have 'unread' class")
            self.assertFalse(s1["c101_dot"], "Card 101 must not have '.notif-unread-dot'")
            self.assertIsNotNone(s1["cache101_read_at"], "NOTIF.cache[0].read_at must be populated")
            self.assertIn("۲", s1["unread_tab_text"] or "", "Unread tab must show 2 unread items")

            # Notifications 102 and 103 must remain untouched (unread)
            self.assertTrue(s1["c102_unread"], "Card 102 must remain unread")
            self.assertTrue(s1["c102_dot"], "Card 102 must still have unread dot")
            self.assertIsNone(s1["cache102_read_at"], "NOTIF.cache[1].read_at must remain null")

            self.assertTrue(s1["c103_unread"], "Card 103 must remain unread")
            self.assertTrue(s1["c103_dot"], "Card 103 must still have unread dot")
            self.assertIsNone(s1["cache103_read_at"], "NOTIF.cache[2].read_at must remain null")

            # Unread count decremented by exactly 1
            self.assertEqual(s1["unread_count"], 2, "Unread count must be 2")

            # Server call made for 101
            read_ids1 = [c["body"].get("id") for c in s1["read_calls"] if "id" in c.get("body", {})]
            self.assertIn(101, read_ids1, "POST to notifications/read for 101 must be made")
            self.assertNotIn(102, read_ids1, "No call for 102")
            self.assertNotIn(103, read_ids1, "No call for 103")

            # Navigation triggered for invoice 12
            self.assertEqual(s1["nav_called"].get("billInvoiceSheet"), 12, "billInvoiceSheet(12) must be called")

            # -------------------------------------------------------------
            # STEP 2: Click on support CTA inside notification 102
            # -------------------------------------------------------------
            # Reopen notif sheet
            tab.eval_js("openSheet(notifShellHTML()); notifPatch();")
            click_support_js = """
            (() => {
                const btn = document.querySelector('.notif-card[data-id="102"] .notif-inv-btn[data-act="notif-support"]');
                if(!btn) return {error: 'support button not found'};
                btn.click();
                return {ok: true};
            })()
            """
            res2 = tab.eval_js(click_support_js)
            self.assertTrue(res2.get("ok"), res2.get("error"))
            time.sleep(0.5)

            s2 = tab.eval_js(status1_js)
            self.assertFalse(s2["c102_unread"], "Card 102 must now be read")
            self.assertFalse(s2["c102_dot"], "Card 102 dot must be removed")
            self.assertIsNotNone(s2["cache102_read_at"], "NOTIF.cache[1].read_at must be populated")
            self.assertEqual(s2["unread_count"], 1, "Unread count must now be 1")

            read_ids2 = [c["body"].get("id") for c in s2["read_calls"] if "id" in c.get("body", {})]
            self.assertIn(102, read_ids2, "POST to notifications/read for 102 must be made")
            self.assertEqual(s2["nav_called"].get("supportThread"), 55, "supportThread(55) must be called")

            # -------------------------------------------------------------
            # STEP 3: Click on offer CTA inside notification 103
            # -------------------------------------------------------------
            tab.eval_js("openSheet(notifShellHTML()); notifPatch();")
            click_offer_js = """
            (() => {
                const btn = document.querySelector('.notif-card[data-id="103"] .notif-inv-btn[data-act="notif-offer"]');
                if(!btn) return {error: 'offer button not found'};
                btn.click();
                return {ok: true};
            })()
            """
            res3 = tab.eval_js(click_offer_js)
            self.assertTrue(res3.get("ok"), res3.get("error"))
            time.sleep(0.5)

            s3 = tab.eval_js(status1_js)
            self.assertFalse(s3["c103_unread"], "Card 103 must now be read")
            self.assertFalse(s3["c103_dot"], "Card 103 dot must be removed")
            self.assertIsNotNone(s3["cache103_read_at"], "NOTIF.cache[2].read_at must be populated")
            self.assertEqual(s3["unread_count"], 0, "Unread count must now be 0")

            read_ids3 = [c["body"].get("id") for c in s3["read_calls"] if "id" in c.get("body", {})]
            self.assertIn(103, read_ids3, "POST to notifications/read for 103 must be made")
            self.assertTrue(s3["nav_called"].get("proSheet"), "proSheet() must be called")

            # -------------------------------------------------------------
            # STEP 4: Clicking an already-read notification CTA is a no-op for read status
            # -------------------------------------------------------------
            prev_call_count = len(s3["read_calls"])
            tab.eval_js("openSheet(notifShellHTML()); notifPatch();")
            tab.eval_js("""
            (() => {
                const btn = document.querySelector('.notif-card[data-id="101"] .notif-inv-btn[data-act="notif-invoice"]');
                if(btn) btn.click();
            })()
            """)
            time.sleep(0.5)
            s4 = tab.eval_js(status1_js)
            self.assertEqual(len(s4["read_calls"]), prev_call_count, "No redundant read request on already-read card")
            self.assertEqual(s4["unread_count"], 0, "Unread count stays 0")

    def test_card_body_click_marks_notification_read(self):
        with HeadlessChromium() as browser:
            tab = browser.new_tab()
            tab.enable_all()
            tab.navigate(f"file://{GOLD_HTML_PATH}")
            time.sleep(1)

            setup_script = """
            (() => {
                window.RELEASE = 'test-rel';
                window.S = window.S || {};
                window.S.data = {
                    release_features: {},
                    notifications: {
                        unread_count: 1,
                        prominent_unread: []
                    }
                };
                window.NOTIF = {
                    tab: 'all',
                    shown: 20,
                    cache: [
                        {
                            id: 201,
                            title: 'اعلان ساده',
                            body: 'متن اعلان ساده بدون دکمه.',
                            audience: '',
                            mode: 'silent',
                            read_at: null,
                            created_at: '2026-09-20T08:00:00Z'
                        }
                    ]
                };
                window.__readCalls = [];
                const origFetch = window.fetch;
                window.fetch = function(url, opts){
                    if(typeof url === 'string' && url.includes('notifications/read')){
                        const body = JSON.parse((opts && opts.body) || '{}');
                        window.__readCalls.push({url: url, body: body});
                        return Promise.resolve({
                            ok: true,
                            status: 200,
                            json: () => Promise.resolve({ok: true, unread_count: S.data.notifications.unread_count})
                        });
                    }
                    return origFetch(url, opts);
                };
                openSheet(notifShellHTML());
                notifPatch();
            })()
            """
            tab.eval_js(setup_script)

            # Click card body directly
            click_card_js = """
            (() => {
                const card = document.querySelector('.notif-card[data-id="201"]');
                if(!card) return {error: 'card not found'};
                card.click();
                return {ok: true};
            })()
            """
            tab.eval_js(click_card_js)
            time.sleep(0.5)

            check_js = """
            (() => {
                const card = document.querySelector('.notif-card[data-id="201"]');
                return {
                    unread: card.classList.contains('unread'),
                    has_dot: !!card.querySelector('.notif-unread-dot'),
                    cache_read_at: NOTIF.cache[0].read_at,
                    unread_count: S.data.notifications.unread_count,
                    calls: window.__readCalls
                };
            })()
            """
            res = tab.eval_js(check_js)
            self.assertFalse(res["unread"], "Card must not have 'unread' class")
            self.assertFalse(res["has_dot"], "Card dot must be removed")
            self.assertIsNotNone(res["cache_read_at"], "Cache read_at must be populated")
            self.assertEqual(res["unread_count"], 0, "Unread count must be 0")
            self.assertEqual(len(res["calls"]), 1, "Exactly 1 read call")
            self.assertEqual(res["calls"][0]["body"].get("id"), 201)


if __name__ == "__main__":
    unittest.main()

