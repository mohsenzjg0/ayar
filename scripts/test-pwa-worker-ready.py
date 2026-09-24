#!/usr/bin/env python3
"""The install path must be reachable — especially when something goes wrong.

This file used to assert the opposite rule: «hide the button until an ACTIVE
worker exists». That was wrong twice over. Chromium has not required a service
worker to install since 108, and the gate itself was the bug — on «یادداشت‌ها»
the worker script sat behind `forward_auth` and answered a registration with a
302, so `register()` rejected, the button stayed hidden for ever, and the page
had ALREADY told Chromium to drop its own install banner. Two install paths,
both closed, on the one app whose owner had just deleted it.

So the contract these checks defend is:

  * every door registers the worker for its own scope (now through /pwa.js);
  * the install button exists and is visible whether or not that succeeds;
  * nothing suppresses Chromium's own offer;
  * the manifest is clean, and «عیار» carries its three real screenshots so
    Android shows the rich install sheet rather than the ambiguous one-liner.
"""
import json
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT)]

from _cdp_driver import HeadlessChromium  # noqa: E402
from _test_server_harness import IsolatedServer  # noqa: E402


def assert_ok(condition, message, detail=None):
    if not condition:
        raise AssertionError("%s: %r" % (message, detail))
    print("✓", message)


def registrations(tab):
    return tab.eval_js(
        "navigator.serviceWorker.getRegistrations().then(function(rs){"
        "return rs.map(function(r){return {scope:r.scope,"
        "active:!!r.active,state:r.active&&r.active.state}})})",
        await_promise=True)


def visible(tab, element_id):
    return tab.eval_js(
        "(function(){var b=document.getElementById(%s);"
        "return !!b && !b.hidden})()" % json.dumps(element_id))


def manifest_clean(tab):
    manifest = tab.send("Page.getAppManifest")
    errors = tab.send("Page.getInstallabilityErrors").get(
        "installabilityErrors") or []
    assert_ok(not manifest.get("errors"), "مانیفست بدون خطای Chrome است",
              manifest.get("errors"))
    assert_ok(not errors, "Chrome مانع installability گزارش نمی‌کند", errors)
    data = json.loads(manifest.get("data") or "{}")
    assert_ok(data.get("related_applications"),
              "مانیفست می‌گذارد مرورگر بگوید از قبل نصب است یا نه",
              data.get("related_applications"))
    if data.get("name") == "عیار":
        assert_ok(len(data.get("screenshots") or []) == 3,
                  "صفحهٔ نصب Android تصاویر واقعی عیار را دارد",
                  data.get("screenshots"))


def source_checks():
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    assert_ok('<script src="/pwa.js" defer></script>' in app
              and 'id="pwaInstall"' in app,
              "فرم ورود هر اپ موتور مشترک نصب را می‌آورد")
    assert_ok('id="pwaInstall" type="button">' in app,
              "دکمهٔ نصبِ درِ ورود از اول پنهان نیست")

    pwa = (ROOT / "public" / "pwa.js").read_text(encoding="utf-8")
    assert_ok("ownScope + 'service-worker.js'" in pwa,
              "worker هر اپ از scope خودش ساخته می‌شود")
    assert_ok(".preventDefault()" not in pwa,
              "پیشنهاد خودِ مرورگر هیچ‌جا خفه نمی‌شود")
    assert_ok("getInstalledRelatedApps" in pwa,
              "صفحه می‌تواند بپرسد آیا از قبل نصب است")

    for name in ("gold-login.html", "gold-landing.html", "gold.html"):
        source = (ROOT / "public" / name).read_text(encoding="utf-8")
        install = source.split("beforeinstallprompt", 1)[1][:400] \
            if "beforeinstallprompt" in source else ""
        assert_ok(".preventDefault()" not in install,
                  "%s پیشنهاد مرورگر را نگه نمی‌دارد" % name)

    install_page = (ROOT / "public" / "install.html").read_text(encoding="utf-8")
    assert_ok("<!--PWA-HEAD-->" in install_page
              and "getInstalledRelatedApps" in (install_page + pwa),
              "صفحهٔ «بررسی نصب» مانیفستِ همان اپ را می‌گیرد")


def door_checks():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(412, 915)

        # No system session: the URL stays inside Exchanges' scope while the
        # body is the login form — exactly the user's shortcut regression.
        tab.navigate(srv.base_url + "/apps/exchanges/")
        tab.drain_events(3.0)
        time.sleep(1.5)
        regs = registrations(tab)
        assert_ok(any(r["scope"].endswith("/apps/exchanges/")
                      and r["active"] for r in regs),
                  "درِ صرافی‌ها worker فعال دارد", regs)
        assert_ok(visible(tab, "pwaInstall"),
                  "دکمهٔ نصب صرافی‌ها دیده می‌شود")
        manifest_clean(tab)
        assert_ok(not tab.exceptions, "درِ صرافی‌ها استثنای JavaScript ندارد",
                  tab.exceptions)

        # The regression itself: make the worker script unreachable, exactly
        # as `forward_auth` did on «یادداشت‌ها», and the way in must survive.
        tab.send("Network.setBlockedURLs",
                 {"urls": ["*/apps/comments/service-worker.js"]})
        tab.navigate(srv.base_url + "/apps/comments/")
        tab.drain_events(3.0)
        time.sleep(1.5)
        assert_ok(visible(tab, "pwaInstall"),
                  "با worker از کار افتاده هم دکمهٔ نصب سرِ جایش است")
        tab.send("Network.setBlockedURLs", {"urls": []})

        # And the page it points at answers, inside the app's own scope.
        tab.navigate(srv.base_url + "/apps/exchanges/install")
        tab.drain_events(2.0)
        time.sleep(1.0)
        assert_ok(tab.eval_js(
            "(document.querySelector('link[rel=manifest]')||{}).href||''")
            .endswith("/exchanges.webmanifest"),
            "«بررسی نصب» مانیفست صرافی‌ها را دارد")
        assert_ok("بررسی نصب" in (tab.eval_js("document.title") or ""),
                  "«بررسی نصب» همان صفحه است")


def gold_checks():
    # A separate origin mode: GOLD_HOSTS makes this server behave exactly like
    # ayardevelop.com, where the shop owns / and the worker scope is the root.
    with IsolatedServer(extra_env={"GOLD_HOSTS": "127.0.0.1,localhost"}) as srv, \
            HeadlessChromium() as browser:
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(412, 915)
        tab.navigate(srv.base_url + "/login")
        tab.drain_events(3.0)
        time.sleep(1.5)
        regs = registrations(tab)
        assert_ok(any(r["scope"].rstrip("/") == srv.base_url
                      and r["active"] for r in regs),
                  "درِ عیار worker ریشهٔ فعال دارد", regs)
        assert_ok(visible(tab, "installRow"), "دکمهٔ نصب عیار دیده می‌شود")
        manifest_clean(tab)
        assert_ok(not tab.exceptions, "درِ عیار استثنای JavaScript ندارد",
                  tab.exceptions)

        tab.navigate(srv.base_url + "/install")
        tab.drain_events(2.0)
        time.sleep(1.0)
        assert_ok(tab.eval_js(
            "(document.querySelector('link[rel=manifest]')||{}).href||''")
            .endswith("/gold.webmanifest"),
            "«بررسی نصب» عیار مانیفست خودش را دارد")


def main():
    source_checks()
    if not HeadlessChromium.BIN:
        print("Chromium نیست؛ بخش مرورگر رد شد")
        return
    door_checks()
    gold_checks()
    print("PWA_WORKER_READY_OK")


if __name__ == "__main__":
    main()
