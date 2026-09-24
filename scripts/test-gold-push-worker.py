#!/usr/bin/env python3
"""«عیار» — a REAL push event, delivered into the REAL service worker.

Everything else about this feature can be tested from Python. This half
cannot: the encryption is verified against the RFC vector in
`test-gold-push.py`, but what the browser DOES with the plaintext afterwards
lives in `public/service-worker.js`, and the only honest way to check it is to
hand a running Chromium a push and watch.

Chrome DevTools can do exactly that — `ServiceWorker.deliverPushMessage`
invokes the worker's `push` handler for a registration, with no push service
involved. So the four things that would each fail silently in production are
asserted here:

  1. **A notification is always shown.** The permission is `userVisibleOnly`;
     a push that displays nothing makes Chrome post «this site has been
     updated in the background» on the app's behalf, and after a few of those
     it takes the permission away. That has to hold for a good payload, for
     an EMPTY one, and for one that is not JSON at all.
  2. **The open page hears it.** A banner over a page you are already reading
     is not the right answer on its own; the app plays its own cue and its
     bell goes up by one, and both hang off the worker's postMessage.
  3. **The banner is replaceable.** Two reminders share one tag, so the
     second REPLACES the first instead of stacking under it.
  4. **A tap lands in the app, not the sales site.** On «عیار»'s own domain
     the root is a fork, and a notification whose URL forgets `?app=1` opens
     the advert.

Needs a real chromium, so run it OUTSIDE the tool sandbox.
Run: python3 scripts/test-gold-push-worker.py
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, "/opt/mohsen-app")

from _cdp_driver import HeadlessChromium          # noqa: E402
from _test_server_harness import IsolatedServer   # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name
          + (("  → " + str(detail)) if (detail and not cond) else ""))
    return bool(cond)


def wait_for(tab, expr, tries=80, step=0.2):
    for _ in range(tries):
        tab.drain_events(step)
        if tab.eval_js(expr):
            return True
    return False


def registration_id(tab, scope_tail="/apps/gold/"):
    """The worker registration DevTools will deliver a push to.

    Collected from the `workerRegistrationUpdated` event rather than guessed:
    the browser's own extensions register workers too, and «0» is one of
    theirs.
    """
    seen = []
    original = tab._handle_event

    def spy(msg):
        if msg.get("method") == "ServiceWorker.workerRegistrationUpdated":
            seen.extend(msg["params"].get("registrations", []))
        return original(msg)

    tab._handle_event = spy
    tab.send("ServiceWorker.enable")
    tab.drain_events(1.5)
    tab._handle_event = original
    for reg in seen:
        if reg.get("scopeURL", "").endswith(scope_tail) \
                and not reg.get("isDeleted"):
            return reg["registrationId"]
    return None


# What the page and the worker between them ended up with.
SHOWN = """(function(){
  return navigator.serviceWorker.ready.then(function(reg){
    return reg.getNotifications({}).then(function(list){
      return list.map(function(n){
        return {title: n.title, body: n.body, tag: n.tag,
                dir: n.dir, url: (n.data||{}).url,
                icon: (n.icon||'').replace(location.origin,'')};
      });
    });
  });
})()"""


def main():
    with IsolatedServer() as srv, HeadlessChromium() as browser:
        srv.login()
        tab = browser.new_tab()
        tab.enable_all()
        tab.set_viewport(393, 852)
        tab.navigate(srv.base_url + "/login")
        tab.eval_js(
            "fetch('/api/login',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:%r,password:%r})}).then(r=>r.json())"
            % (srv.username, srv.password), await_promise=True)
        tab.navigate(srv.base_url + "/apps/gold/")

        print("\n── سرویس‌ورکر ────────────────────────────────────────────")
        check("اپ با داده بالا می‌آید", wait_for(tab, "!!(window.S && S.data)"))
        check("سرویس‌ورکر صفحه را در دست می‌گیرد",
              wait_for(tab, "!!navigator.serviceWorker.controller", 60, 0.25))
        scope = tab.eval_js(
            "navigator.serviceWorker.ready.then(function(r){return r.scope})",
            await_promise=True)
        check("و دامنه‌اش همان مسیر اپ است",
              str(scope).endswith("/apps/gold/"), scope)

        # Headless Chromium answers `Notification.permission` with «default»,
        # and `showNotification()` REJECTS on anything but «granted» — the
        # worker would run, postMessage would arrive, and every banner
        # assertion below would fail for a reason that has nothing to do with
        # the code. DevTools can grant it for the origin.
        try:
            tab.send("Browser.grantPermissions",
                     {"origin": srv.base_url, "permissions": ["notifications"]})
            granted = True
        except Exception as exc:
            granted = str(exc)[:120]
        check("اجازهٔ اعلان برای این دامنه داده شد", granted is True, granted)

        reg_id = registration_id(tab)
        check("شناسهٔ ثبت سرویس‌ورکر پیدا شد", reg_id is not None, reg_id)
        if reg_id is None:
            return 1

        def deliver(data):
            tab.eval_js("window.__got = [];"
                        "if(!window.__wired){ window.__wired = true;"
                        "navigator.serviceWorker.addEventListener('message',"
                        "function(e){ window.__got.push(e.data); }); }")
            tab.send("ServiceWorker.deliverPushMessage",
                     {"origin": srv.base_url, "registrationId": reg_id,
                      "data": data})
            tab.drain_events(1.4)
            return tab.eval_js("window.__got")

        def clear():
            tab.eval_js(
                "navigator.serviceWorker.ready.then(function(r){"
                "return r.getNotifications({}).then(function(l){"
                "l.forEach(function(n){n.close();}); return true;});})",
                await_promise=True)
            tab.drain_events(0.4)

        # ── 1. an ordinary notice ─────────────────────────────────────────
        print("\n── یک اعلان معمولی ──────────────────────────────────────")
        clear()
        before = tab.eval_js("((S.data&&S.data.notifications)||{}).unread_count||0")
        # A REAL row on the server behind the push, so «the bell goes up» is a
        # round trip rather than a number the page invented from the payload.
        # Sent silent: there is no subscription here, and the push this test
        # delivers is the synthetic one below.
        sent = srv.post("/api/gold/notifications/send",
                        {"title": "قیمت تازه", "body": "نرخ امروز به‌روز شد",
                         "mode": "silent"})
        check("اعلانی واقعی روی سرور ثبت شد", sent.get("ok"), sent)
        nid = (sent.get("notification") or {}).get("id") or 0
        got = deliver(json.dumps(
            {"title": "قیمت تازه", "body": "نرخ امروز به‌روز شد",
             "kind": "notice", "id": nid, "tag": "ayar-notice-%d" % nid},
            ensure_ascii=False))
        check("صفحهٔ باز، پیام ورکر را می‌گیرد",
              len(got) == 1 and got[0].get("type") == "ayar-push", got)
        check("و بستهٔ فارسی دست‌نخورده به آن می‌رسد",
              got and (got[0].get("payload") or {}).get("title") == "قیمت تازه",
              got)
        shown = tab.eval_js(SHOWN, await_promise=True)
        check("و یک اعلان واقعی هم روی سیستم نشان داده می‌شود",
              len(shown) == 1, shown)
        check("با همان عنوان و متن",
              shown and shown[0]["title"] == "قیمت تازه"
              and shown[0]["body"] == "نرخ امروز به‌روز شد", shown)
        check("راست‌به‌چپ علامت خورده",
              shown and shown[0]["dir"] == "rtl", shown)
        check("آیکون از دلِ همین اپ می‌آید، نه از ریشهٔ دامنه",
              shown and shown[0]["icon"].startswith("/apps/gold/icon-192.png"),
              shown)
        check("و لمسش به خودِ اپ می‌رسد، نه به صفحهٔ فروش",
              shown and "app=1" in (shown[0]["url"] or "")
              and "notif=1" in (shown[0]["url"] or ""), shown)
        check("زنگ اپ هم بالا می‌رود",
              wait_for(tab,
                       "(((S.data&&S.data.notifications)||{}).unread_count||0)"
                       " >= %d" % (before + 1), 30, 0.2),
              tab.eval_js("((S.data&&S.data.notifications)||{}).unread_count"))

        # ── 2. the same tag replaces, it does not stack ───────────────────
        print("\n── دو یادآوری، یک بنر ───────────────────────────────────")
        clear()
        deliver(json.dumps({"title": "دفتر امروز", "body": "شب اول",
                            "kind": "reminder", "tag": "ayar-reminder"},
                           ensure_ascii=False))
        deliver(json.dumps({"title": "دفتر امروز", "body": "شب دوم",
                            "kind": "reminder", "tag": "ayar-reminder"},
                           ensure_ascii=False))
        shown = tab.eval_js(SHOWN, await_promise=True)
        check("دو یادآوری روی هم تلنبار نمی‌شوند", len(shown) == 1, shown)
        check("و آخری همان است که دیده می‌شود",
              shown and shown[0]["body"] == "شب دوم", shown)

        # ── 3. the payloads that must not go silent ───────────────────────
        print("\n── بسته‌های خراب ─────────────────────────────────────────")
        clear()
        tab.send("ServiceWorker.deliverPushMessage",
                 {"origin": srv.base_url, "registrationId": reg_id, "data": ""})
        tab.drain_events(1.2)
        shown = tab.eval_js(SHOWN, await_promise=True)
        check("پوشِ بی‌محتوا هم یک اعلان نشان می‌دهد (شرط مرورگر)",
              len(shown) == 1 and shown[0]["title"] == "عیار", shown)

        clear()
        tab.send("ServiceWorker.deliverPushMessage",
                 {"origin": srv.base_url, "registrationId": reg_id,
                  "data": "این JSON نیست"})
        tab.drain_events(1.2)
        shown = tab.eval_js(SHOWN, await_promise=True)
        check("بستهٔ غیر JSON هم ساکت نمی‌ماند",
              len(shown) == 1 and shown[0]["body"] == "این JSON نیست", shown)
        clear()

        errs = list(tab.exceptions)
        check("هیچ خطای جاوااسکریپتی نداد", not errs, errs[:3])

    print("\n" + "═" * 62)
    print("  ✓ %d   ✗ %d" % (len(PASS), len(FAIL)))
    for name in FAIL:
        print("    ✗ " + name)
    print("═" * 62)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
