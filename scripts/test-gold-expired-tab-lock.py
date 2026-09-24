#!/usr/bin/env python3
"""
test-gold-expired-tab-lock.py
------------------------------
Regression test for the «قفل تب‌های منقضی» fix.

Verifies that gold.html:
  1. Defines accountAllowed() with correct expiry logic
  2. Calls accountAllowed() in the tab click handler for ana / tag / tools
  3. Calls accountAllowed() in render() for the auto-redirect case
  4. Calls accountAllowed() inside viewAnalysis, viewTag, viewTools
  5. Does NOT break the existing ai / aiAllowed path

No docker, no network, no browser needed — pure static analysis.
"""

import re
import sys
import unittest
from pathlib import Path

GOLD = Path(__file__).parent.parent / "public" / "gold.html"


def src():
    return GOLD.read_text(encoding="utf-8")


class TestAccountAllowedDefinition(unittest.TestCase):
    """accountAllowed() must exist and contain the right logic."""

    def test_function_defined(self):
        text = src()
        self.assertIn("function accountAllowed(d)", text,
                      "accountAllowed() function not found in gold.html")

    def test_checks_expired(self):
        text = src()
        # Extract the function body
        m = re.search(r'function accountAllowed\(d\)\{(.+?)\}', text, re.DOTALL)
        self.assertIsNotNone(m, "Could not extract accountAllowed body")
        body = m.group(1)
        self.assertIn("p.expired", body,
                      "accountAllowed does not check p.expired")

    def test_checks_active_false(self):
        text = src()
        m = re.search(r'function accountAllowed\(d\)\{(.+?)\}', text, re.DOTALL)
        self.assertIsNotNone(m, "Could not extract accountAllowed body")
        body = m.group(1)
        self.assertIn("p.active", body,
                      "accountAllowed does not check p.active")

    def test_does_not_call_aiOn(self):
        """accountAllowed should NOT gate on aiOn() — that is only for AI."""
        text = src()
        m = re.search(r'function accountAllowed\(d\)\{(.+?)\}', text, re.DOTALL)
        self.assertIsNotNone(m)
        body = m.group(1)
        self.assertNotIn("aiOn(", body,
                         "accountAllowed must not call aiOn() — it would wrongly "
                         "block shops that have an expired plan but no AI module")

    def test_placed_near_aiAllowed(self):
        """accountAllowed should live next to aiAllowed so a reader finds both."""
        text = src()
        ai_pos = text.index("function aiAllowed(d)")
        acc_pos = text.index("function accountAllowed(d)")
        # Within 500 chars of each other
        self.assertLess(abs(ai_pos - acc_pos), 800,
                        "accountAllowed is unexpectedly far from aiAllowed")


class TestTabClickHandler(unittest.TestCase):
    """The tab click handler must block ana / tag / tools for expired accounts."""

    def _tab_handler(self):
        text = src()
        # Extract the a==='tab' block: look ahead until the next if(a===
        m = re.search(r"if\(a==='tab'\)\{(.+?)if\(a===", text, re.DOTALL)
        self.assertIsNotNone(m, "Could not find a==='tab' handler block")
        return m.group(1)

    def test_ai_still_blocked(self):
        block = self._tab_handler()
        self.assertIn("aiAllowed", block,
                      "ai tab no longer calls aiAllowed — regression!")

    def test_ana_blocked(self):
        block = self._tab_handler()
        self.assertIn("'ana'", block,
                      "ana tab not checked in click handler")
        self.assertIn("accountAllowed", block,
                      "accountAllowed not called in tab handler for ana/tag/tools")

    def test_tag_blocked(self):
        block = self._tab_handler()
        self.assertIn("'tag'", block,
                      "tag tab not checked in click handler")

    def test_tools_blocked(self):
        block = self._tab_handler()
        self.assertIn("'tools'", block,
                      "tools tab not checked in click handler")

    def test_proSheet_called_on_block(self):
        block = self._tab_handler()
        # proSheet() must appear after the accountAllowed check
        acc_pos = block.find("accountAllowed")
        pro_pos = block.find("proSheet", acc_pos)
        self.assertGreater(pro_pos, acc_pos,
                           "proSheet() not called after accountAllowed check in tab handler")


class TestRenderRedirect(unittest.TestCase):
    """render() must redirect ana / tag / tools back to home when expired."""

    def _render_body(self):
        text = src()
        # Find the section around accountAllowed in render context
        # Look for the comment we added
        m = re.search(
            r'Mirror.*?تحلیل.*?accountAllowed.*?setTimeout\(proSheet',
            text, re.DOTALL)
        return m

    def test_redirect_present(self):
        m = self._render_body()
        self.assertIsNotNone(m,
                             "render() does not contain the accountAllowed redirect for "
                             "ana/tag/tools — the auto-redirect when session expires is missing")

    def test_sets_view_to_home(self):
        text = src()
        # Find accountAllowed in render block and check S.view='home' is nearby
        m = re.search(
            r"S\.view === 'ana'.*?accountAllowed.*?S\.view = 'home'",
            text, re.DOTALL)
        self.assertIsNotNone(m,
                             "render() does not set S.view='home' when ana/tag/tools is expired")


class TestViewFunctionGuards(unittest.TestCase):
    """viewAnalysis / viewTag / viewTools must call accountAllowed at their top."""

    def _first_lines(self, fn_name, n=3):
        """Return the first n significant lines inside the named function."""
        text = src()
        pattern = rf'function {fn_name}\(d\)\{{(.+?)(?=\nfunction |\Z)'
        m = re.search(pattern, text, re.DOTALL)
        if not m:
            return ""
        # Take the first ~300 chars — if the guard is at the top it will be here
        return m.group(1)[:300]

    def test_viewAnalysis_guard(self):
        body = self._first_lines("viewAnalysis")
        self.assertIn("accountAllowed", body,
                      "viewAnalysis does not call accountAllowed at its start")
        self.assertIn("proPitch", body,
                      "viewAnalysis does not return proPitch() when account is expired")

    def test_viewTag_guard(self):
        body = self._first_lines("viewTag")
        self.assertIn("accountAllowed", body,
                      "viewTag does not call accountAllowed at its start")
        self.assertIn("proPitch", body,
                      "viewTag does not return proPitch() when account is expired")

    def test_viewTools_guard(self):
        body = self._first_lines("viewTools")
        self.assertIn("accountAllowed", body,
                      "viewTools does not call accountAllowed at its start")
        self.assertIn("proPitch", body,
                      "viewTools does not return proPitch() when account is expired")

    def test_viewAI_still_uses_aiAllowed(self):
        """Make sure viewAI still uses aiAllowed (not accountAllowed) — regression."""
        text = src()
        m = re.search(r'function viewAI\(d\)\{(.+?)(?=\nfunction )', text, re.DOTALL)
        self.assertIsNotNone(m)
        body = m.group(1)[:200]
        self.assertIn("aiAllowed", body,
                      "viewAI regression: aiAllowed no longer called at start of viewAI")


class TestNoRegressionOnValidAccounts(unittest.TestCase):
    """Sanity: tabs that should NOT require a paid plan are untouched."""

    def _tab_block(self):
        text = src()
        m = re.search(r"if\(a==='tab'\)\{(.+?)if\(a===", text, re.DOTALL)
        return m.group(1) if m else ""

    def test_home_not_gated(self):
        block = self._tab_block()
        # The guard we added specifically lists 'ana','tag','tools'
        gated_tabs = re.search(
            r"target === 'ana'.*?target === 'tag'.*?target === 'tools'",
            block, re.DOTALL)
        self.assertIsNotNone(gated_tabs,
                             "Could not find the ana/tag/tools gate condition in tab handler")
        # Confirm 'home' is not in the same condition
        condition = gated_tabs.group(0)
        self.assertNotIn("'home'", condition,
                         "home is wrongly included in the expired-tab lock condition")

    def test_cust_not_gated(self):
        block = self._tab_block()
        gated_tabs = re.search(
            r"target === 'ana'.*?target === 'tag'.*?target === 'tools'",
            block, re.DOTALL)
        if gated_tabs:
            condition = gated_tabs.group(0)
            self.assertNotIn("'cust'", condition,
                             "cust is wrongly included in the expired-tab lock")



if __name__ == "__main__":
    print(f"Testing: {GOLD}")
    unittest.main(verbosity=2)
