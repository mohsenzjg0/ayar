#!/usr/bin/env python3
"""Regression and verification tests for Great UI Split Theme transition in Ayar.

Tests cover:
1. Static code contracts in public/gold.html:
   - View Transition base styles (old/new root, isolation, z-index).
   - Great UI in-to-out split keyframes with clip-path and -webkit-clip-path.
   - Guard against overlapping transitions (_themeSplitBusy).
   - document.startViewTransition integration with cleanup.
   - Reduced motion fallback (respects reduced()).
   - Selection clearing before transition.
2. Dynamic browser tests via HeadlessChromium & IsolatedServer:
   - Desktop viewport (1280x800): toggle theme on home screen, verify split transition,
     DOM class toggling, localStorage persistence, and busy lock.
   - Mobile viewport (393x852): verify responsive button size and split transition on phone.
   - Reduced motion: verify instantaneous theme toggle without view transition animation.
   - Rapid-fire guard: verify second click during transition is rejected by busy lock.
"""
import base64
import os
import pathlib
import re
import sys
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from _cdp_driver import HeadlessChromium
from _test_server_harness import IsolatedServer
from _gold_demo_fixture import seed_tab

GOLD_HTML_PATH = REPO_ROOT / "public" / "gold.html"


class GoldSplitThemeStaticTests(unittest.TestCase):
    """Static contracts in public/gold.html for Great UI Split Theme."""

    @classmethod
    def setUpClass(cls):
        with open(GOLD_HTML_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()

    def test_base_view_transition_styles_exist(self):
        """Root view transition pseudo-elements are configured."""
        self.assertIn("::view-transition-old(root)", self.html)
        self.assertIn("::view-transition-new(root)", self.html)
        self.assertIn("::view-transition-image-pair(root)", self.html)
        self.assertIn("mix-blend-mode: normal !important", self.html)
        self.assertIn("object-fit: cover !important", self.html)

    def test_split_keyframes_exist(self):
        """great-ui-split-in-to-out keyframes defined with horizontal in-to-out clip-path."""
        self.assertIn("@keyframes great-ui-split-in-to-out", self.html)
        self.assertIn("clip-path: inset(0 50% 0 50%)", self.html)
        self.assertIn("-webkit-clip-path: inset(0 50% 0 50%)", self.html)
        self.assertIn("clip-path: inset(0 0 0 0)", self.html)
        self.assertIn("-webkit-clip-path: inset(0 0 0 0)", self.html)

    def test_toggle_theme_uses_start_view_transition(self):
        """toggleTheme uses document.startViewTransition."""
        self.assertIn("document.startViewTransition", self.html)
        self.assertIn("_themeSplitBusy", self.html)
        self.assertIn("great-ui-split-anim-style", self.html)

    def test_reduced_motion_is_respected(self):
        """toggleTheme checks reduced() before attempting view transition."""
        pattern = r"if\s*\(\s*!document\.startViewTransition\s*\|\|\s*reduced\(\)\s*\)"
        self.assertTrue(re.search(pattern, self.html), "Missing reduced() guard in toggleTheme")

    def test_selection_clearing_is_present(self):
        """Window selection is cleared to avoid snapshot artifacts."""
        self.assertIn("window.getSelection().removeAllRanges()", self.html)


class GoldSplitThemeBrowserTests(unittest.TestCase):
    """Dynamic browser execution tests in Headless Chromium."""

    @classmethod
    def setUpClass(cls):
        cls.server = IsolatedServer()
        cls.server.__enter__()
        cls.browser = HeadlessChromium()
        cls.browser.__enter__()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.__exit__(None, None, None)
        finally:
            cls.server.__exit__(None, None, None)

    def _prepare_tab(self, width=1280, height=800):
        tab = self.browser.new_tab()
        tab.enable_all()
        tab.set_viewport(width, height)
        tab.navigate(self.server.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})})"
            ".then(r=>r.json())" % (self.server.username, self.server.password),
            await_promise=True,
        )
        tab.navigate(self.server.base_url + "/apps/gold/")
        for _ in range(60):
            tab.drain_events(0.2)
            if tab.eval_js("typeof window.toggleTheme === 'function' && !!document.getElementById('topctl')"):
                break
        if not getattr(self.__class__, "_seeded", False):
            seed_tab(self.server, tab)
            self.__class__._seeded = True
        tab.drain_events(1.5)
        return tab

    def test_desktop_split_theme_toggle(self):
        """Theme button on home screen toggles theme via Great UI Split Transition on desktop."""
        tab = self._prepare_tab(width=1280, height=800)
        try:
            # Home screen topctl theme button must be visible
            btn_visible = tab.eval_js(
                "var b = document.querySelector('#topctl [data-act=theme]');"
                "b && b.offsetParent !== null"
            )
            self.assertTrue(btn_visible, "Theme button in #topctl is not visible on home screen")

            # Ensure starting in dark mode
            tab.eval_js("applyTheme('dark', false); localStorage.setItem(THEME_KEY, 'dark')")
            tab.drain_events(0.3)

            is_light_0 = tab.eval_js("document.documentElement.classList.contains('theme-light')")
            self.assertFalse(is_light_0, "Expected dark theme initially")

            # Click theme button
            toggle_res = tab.eval_js("""(async function(){
                var btn = document.querySelector('#topctl [data-act=theme]');
                btn.click();
                var busyImmediately = _themeSplitBusy;
                var animStylePresent = !!document.getElementById('great-ui-split-anim-style');
                
                // Wait until animation finishes
                var t0 = performance.now();
                while (_themeSplitBusy && (performance.now() - t0) < 3000) {
                    await new Promise(r => requestAnimationFrame(r));
                }
                return {
                    busyImmediately: busyImmediately,
                    animStylePresent: animStylePresent,
                    busyAfter: _themeSplitBusy,
                    styleAfter: !!document.getElementById('great-ui-split-anim-style'),
                    isLight: document.documentElement.classList.contains('theme-light'),
                    storedTheme: localStorage.getItem(THEME_KEY)
                };
            })()""", await_promise=True)

            self.assertTrue(toggle_res["busyImmediately"], "Should be busy immediately on toggle")
            self.assertTrue(toggle_res["animStylePresent"], "Split anim style element should be injected")
            self.assertFalse(toggle_res["busyAfter"], "Should not be busy after transition finishes")
            self.assertFalse(toggle_res["styleAfter"], "Split anim style element should be cleaned up")
            self.assertTrue(toggle_res["isLight"], "Root element should have .theme-light")
            self.assertEqual(toggle_res["storedTheme"], "light", "localStorage should have light theme")

            # Toggle back to dark
            toggle_back = tab.eval_js("""(async function(){
                var btn = document.querySelector('#topctl [data-act=theme]');
                btn.click();
                var t0 = performance.now();
                while (_themeSplitBusy && (performance.now() - t0) < 3000) {
                    await new Promise(r => requestAnimationFrame(r));
                }
                return {
                    busyAfter: _themeSplitBusy,
                    isLight: document.documentElement.classList.contains('theme-light'),
                    storedTheme: localStorage.getItem(THEME_KEY)
                };
            })()""", await_promise=True)

            self.assertFalse(toggle_back["busyAfter"])
            self.assertFalse(toggle_back["isLight"], "Root element should not have .theme-light")
            self.assertEqual(toggle_back["storedTheme"], "dark")
        finally:
            tab.close()

    def test_mobile_split_theme_toggle(self):
        """Theme button behaves responsively and transitions cleanly on mobile phone viewport."""
        tab = self._prepare_tab(width=393, height=852)
        try:
            # Check button size on mobile (should be responsive <= 33px)
            btn_rect = tab.eval_js("""(function(){
                var b = document.querySelector('#topctl [data-act=theme]');
                if (!b) return null;
                var r = b.getBoundingClientRect();
                return { width: r.width, height: r.height, visible: b.offsetParent !== null };
            })()""")
            self.assertIsNotNone(btn_rect)
            self.assertTrue(btn_rect["visible"])
            self.assertLessEqual(btn_rect["width"], 34.0, "Theme button should be compact on phone")

            # Toggle theme on mobile
            res = tab.eval_js("""(async function(){
                var btn = document.querySelector('#topctl [data-act=theme]');
                btn.click();
                var t0 = performance.now();
                while (_themeSplitBusy && (performance.now() - t0) < 3000) {
                    await new Promise(r => requestAnimationFrame(r));
                }
                return {
                    isLight: document.documentElement.classList.contains('theme-light'),
                    busy: _themeSplitBusy
                };
            })()""", await_promise=True)

            self.assertFalse(res["busy"])
            self.assertTrue(res["isLight"])
        finally:
            tab.close()

    def test_rapid_clicks_guarded(self):
        """Rapid clicks during animation are ignored by _themeSplitBusy."""
        tab = self._prepare_tab(width=1280, height=800)
        try:
            tab.eval_js("applyTheme('dark', false); localStorage.setItem(THEME_KEY, 'dark')")
            tab.drain_events(0.3)
            res = tab.eval_js("""(async function(){
                var btn = document.querySelector('#topctl [data-act=theme]');
                btn.click();
                var firstBusy = _themeSplitBusy;
                // Immediate second click while busy
                btn.click();
                var themeAfterSecondClick = localStorage.getItem(THEME_KEY);
                // Wait for finish
                var t0 = performance.now();
                while (_themeSplitBusy && (performance.now() - t0) < 3000) {
                    await new Promise(r => requestAnimationFrame(r));
                }
                return {
                    firstBusy: firstBusy,
                    themeAfterSecondClick: themeAfterSecondClick,
                    finalTheme: localStorage.getItem(THEME_KEY),
                    isLight: document.documentElement.classList.contains('theme-light')
                };
            })()""", await_promise=True)

            self.assertTrue(res["firstBusy"])
            self.assertEqual(res["themeAfterSecondClick"], "light", "Second click must not toggle theme back to dark")
            self.assertEqual(res["finalTheme"], "light")
            self.assertTrue(res["isLight"])
        finally:
            tab.close()

    def test_reduced_motion_fallback(self):
        """When reduced motion is preferred, theme switches immediately without view transition."""
        tab = self._prepare_tab(width=1280, height=800)
        try:
            tab.eval_js("applyTheme('dark', false); localStorage.setItem(THEME_KEY, 'dark')")
            tab.drain_events(0.3)
            # Temporarily stub reduced() to return true
            res = tab.eval_js("""(function(){
                var origReduced = window.reduced;
                window.reduced = function() { return true; };
                try {
                    var btn = document.querySelector('#topctl [data-act=theme]');
                    btn.click();
                    return {
                        busy: _themeSplitBusy,
                        stylePresent: !!document.getElementById('great-ui-split-anim-style'),
                        isLight: document.documentElement.classList.contains('theme-light'),
                        theme: localStorage.getItem(THEME_KEY)
                    };
                } finally {
                    window.reduced = origReduced;
                }
            })()""")

            self.assertFalse(res["busy"], "Must not be busy when reduced motion is on")
            self.assertFalse(res["stylePresent"], "Must not inject animation style when reduced motion is on")
            self.assertTrue(res["isLight"], "Theme must be applied immediately")
            self.assertEqual(res["theme"], "light")
        finally:
            tab.close()


if __name__ == "__main__":
    unittest.main()
