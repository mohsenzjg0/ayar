/*
 * The shared PWA layer: register each app's worker, and own an install path
 * that nothing can hide.
 *
 * The bug this file exists to close: «حذفش کردم و دیگر نصب نمی‌شود — فقط
 * شورتکات می‌سازد». Three separate things produce that one sentence, and only
 * one of them is a broken manifest:
 *
 *   1. The page holds `beforeinstallprompt` back (which tells Chromium to drop
 *      ITS install banner) and then fails to show a button of its own. The
 *      browser's offer is gone and ours never arrives, so there is nothing
 *      anywhere to press. We never preventDefault here: Chromium keeps its own
 *      UI, and the saved event still works for our button. Two ways in, not
 *      one that can fail closed.
 *   2. The app is still installed. Dragging a tile off the Android home screen
 *      REMOVES THE TILE, not the WebAPK — the app is still in Settings → Apps,
 *      so Chromium correctly refuses to offer an install it has already done
 *      and the menu is left offering «Create shortcut» alone. Nothing on the
 *      server can fix that, but `getInstalledRelatedApps()` can SAY it, which
 *      is the difference between a mystery and a two-step instruction.
 *   3. There is no automatic prompt on this platform at all — iOS/iPadOS Safari
 *      and desktop Safari never fire one, and an in-app browser (Telegram,
 *      Instagram) cannot install anything. Each needs different words, and
 *      silence is the worst of them.
 *
 * The UI lives in a shadow root so five apps with five stylesheets can share
 * one affordance without any of them being restyled, and so nothing here can
 * leak into a page that already has its own look.
 */
(function () {
  'use strict';

  if (window.MOHSEN_PWA) return;

  // «عیار» carries its own install surfaces (the card on خانه, the row in
  // تنظیمات) and says so before this file loads. Registering twice is
  // harmless; offering twice is clutter.
  var SILENT = !!window.MOHSEN_PWA_SILENT;

  var UA = navigator.userAgent || '';
  var IS_IOS = /iphone|ipad|ipod/i.test(UA) ||
    (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  var IS_ANDROID = /android/i.test(UA);
  var IS_MAC = !IS_IOS && /macintosh|mac os x/i.test(UA);
  var IS_WINDOWS = /windows/i.test(UA);
  // A WebView cannot install anything, and the «install» menu it shows belongs
  // to the host app. Telling somebody to look harder inside Telegram is how an
  // afternoon gets lost.
  var IN_APP = /\bFBAN|FBAV|Instagram|\bLine\/|Telegram|MicroMessenger|Twitter|\bwv\b/i
    .test(UA);
  var IS_SAFARI = /safari/i.test(UA) &&
    !/crios|fxios|edgios|chrome|chromium|android/i.test(UA);

  var PLATFORM = IS_IOS ? 'ios'
    : IS_ANDROID ? 'android'
      : IS_MAC ? 'mac'
        : IS_WINDOWS ? 'windows' : 'other';

  function standalone() {
    try {
      // Inside the Android app «مدار محسن» the page IS an installed app.
      if (window.__MN_APP === true) return true;
      if (navigator.standalone === true) return true;
      return !!(window.matchMedia &&
        (matchMedia('(display-mode: standalone)').matches ||
          matchMedia('(display-mode: fullscreen)').matches ||
          matchMedia('(display-mode: minimal-ui)').matches ||
          matchMedia('(display-mode: window-controls-overlay)').matches));
    } catch (e) {
      return false;
    }
  }

  function lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) { } }
  function lsDel(k) { try { localStorage.removeItem(k); } catch (e) { } }

  // ── the app this page belongs to ────────────────────────────────────────
  // Read off the manifest link rather than a list kept here, so an app added
  // to the system is installable the moment it has a manifest — the fixed
  // allowlist this file used to carry is exactly how «عیار» ended up being the
  // one app with no worker for a month.
  var manifestLink = document.querySelector('link[rel="manifest"]');
  var manifestUrl = manifestLink ? manifestLink.href : '';
  var manifest = null;

  var DISMISS_KEY = 'mohsenPwaDismissedAt:' + location.pathname;
  var DONE_KEY = 'mohsenPwaInstalledAt:' + location.pathname;
  var DISMISS_DAYS = 7;

  var state = {
    platform: PLATFORM,
    inAppBrowser: IN_APP,
    standalone: standalone(),
    promptEvent: null,
    relatedInstalled: null,   // null = not asked yet / unsupported
    workerReady: null,
    manifestUrl: manifestUrl
  };

  // ── service worker ──────────────────────────────────────────────────────
  // Scope comes from the manifest link: the server already decided which door
  // this page came in by, and a second spelling kept here could only ever fall
  // out of step with it.
  var scope = null;
  if (manifestUrl) {
    try {
      var m = new URL(manifestUrl);
      // The manifest's own `scope` is authoritative; the folder it sits in is
      // only a fallback for the apps whose manifest lives at the root.
      scope = m.pathname.replace(/[^/]*$/, '');
    } catch (e) { scope = null; }
  }

  var APP_SCOPES = [
    '/apps/finance/', '/apps/accounts/', '/apps/comments/',
    '/apps/exchanges/', '/apps/files/', '/apps/music/', '/notes/'
  ];
  var here = location.pathname;
  var ownScope = null;
  for (var i = 0; i < APP_SCOPES.length; i++) {
    if (here.indexOf(APP_SCOPES[i]) === 0) { ownScope = APP_SCOPES[i]; break; }
  }
  // The manifest's own folder, even when this page is not inside it. That is
  // «یادداشت‌ها»: its gate lives in Caddy, so its login form is answered at
  // /login?pwa=/notes/ rather than in place, and a scope taken from
  // location.pathname would be none at all. A worker script under /notes/ can
  // only ever claim /notes/, so acting on the app's behalf from its door is
  // safe by construction.
  if (!ownScope && scope) ownScope = scope;

  function registerWorker() {
    // The check page must not change what it is measuring — and on «عیار»'s
    // own domain the app's scope IS the root, where a stray registration or
    // unregistration would take the shop's worker with it.
    // Inside the Android app «سیستم محسن» the phone keeps the page itself; a
    // worker there would be a second cache arguing with it.
    if (window.MOHSEN_PWA_NO_REGISTER || window.MohsenNative) {
      state.workerReady = Promise.resolve(
        !!(navigator.serviceWorker && navigator.serviceWorker.controller));
      return;
    }
    if (!('serviceWorker' in navigator) || !ownScope) {
      state.workerReady = Promise.resolve(false);
      return;
    }
    state.workerReady = new Promise(function (resolve) {
      navigator.serviceWorker
        .register(ownScope + 'service-worker.js', { scope: ownScope })
        .then(function (registration) {
          if (registration.update) registration.update().catch(function () { });
          return navigator.serviceWorker.ready;
        })
        .then(function () { resolve(true); }, function () { resolve(false); });
    });

    // A worker left at the origin root predates per-app scopes and would
    // answer for every app at once — unless the root IS this app's scope,
    // which is «عیار» on its own domain. Sweeping there would unregister the
    // shop's own worker and call it housekeeping.
    if (ownScope === '/') return;
    navigator.serviceWorker.getRegistrations().then(function (list) {
      var root = new URL('/', location.origin).href;
      list.forEach(function (registration) {
        if (registration.scope === root) registration.unregister();
      });
    }).catch(function () { });
  }

  // ── what the browser will actually do ───────────────────────────────────
  // `ready`        — Chromium handed us an install event; one tap does it.
  // `installed`    — the browser says this app is already on the device. On
  //                  Android that is the answer to «چرا فقط شورتکات می‌دهد».
  // `manual`       — a real browser with no automatic prompt (iOS/desktop
  //                  Safari): tell them where the menu item is.
  // `in-app`       — a WebView. Nothing to do but leave it.
  // `waiting`      — Chromium has not decided yet.
  function installState() {
    if (state.standalone) return 'running';
    if (state.relatedInstalled) return 'installed';
    if (IN_APP) return 'in-app';
    if (state.promptEvent) return 'ready';
    if (IS_IOS || (IS_MAC && IS_SAFARI)) return 'manual';
    return 'waiting';
  }

  // ── the words, per platform ─────────────────────────────────────────────
  function steps() {
    if (IN_APP) {
      return ['این صفحه داخل مرورگرِ یک برنامهٔ دیگر باز شده و از اینجا نصب ممکن نیست.',
        'از منوی همان برنامه گزینهٔ «باز کردن در مرورگر» را بزن، بعد از Chrome یا Safari نصب کن.'];
    }
    if (PLATFORM === 'ios') {
      if (!IS_SAFARI) {
        return ['روی آیفون و آیپد فقط Safari می‌تواند برنامه را نصب کند.',
          'همین آدرس را در Safari باز کن.',
          'بعد دکمهٔ اشتراک‌گذاری → «Add to Home Screen».'];
      }
      return ['در Safari دکمهٔ اشتراک‌گذاری (مربع با فلش رو به بالا) را بزن.',
        'کمی پایین برو و «Add to Home Screen» یا «افزودن به صفحهٔ اصلی» را انتخاب کن.',
        'روی «Add» بزن. برنامه با آیکون خودش نصب می‌شود و اعلان‌ها هم فقط در همین حالت کار می‌کنند.'];
    }
    if (PLATFORM === 'android') {
      return ['منوی سه‌نقطهٔ Chrome را باز کن.',
        '«Install app» یا «نصب برنامه» را بزن — نه «Create shortcut».',
        'اگر فقط «shortcut» دیده می‌شود، یعنی همین برنامه هنوز روی گوشی نصب است: از تنظیمات اندروید → برنامه‌ها پیدایش کن و کامل Uninstall کن، بعد دوباره امتحان کن.'];
    }
    if (PLATFORM === 'mac') {
      return IS_SAFARI
        ? ['در Safari از نوار منو File → Add to Dock را بزن.',
          'اسم را تأیید کن؛ برنامه در Dock و Launchpad می‌نشیند.']
        : ['در نوار آدرس Chrome آیکون نصب (یک صفحه با فلش) را بزن.',
          'یا از منوی سه‌نقطه → Cast, Save and Share → Install page as app.'];
    }
    if (PLATFORM === 'windows') {
      return ['در نوار آدرس Chrome یا Edge آیکون نصب را بزن.',
        'یا از منوی سه‌نقطه → Apps → Install this site as an app.',
        'برنامه در Start Menu می‌نشیند و پنجرهٔ خودش را دارد.'];
    }
    return ['از منوی مرورگر گزینهٔ نصب برنامه (Install app) را بزن.'];
  }

  function headline() {
    var name = (manifest && (manifest.short_name || manifest.name)) ||
      document.title || 'این برنامه';
    switch (installState()) {
      case 'installed':
        return { title: name + ' همین حالا روی این دستگاه نصب است',
          body: 'برای نصب دوباره، اول نسخهٔ نصب‌شده را کامل حذف کن. برداشتن آیکون از صفحهٔ اصلی کافی نیست — برنامه هنوز در تنظیمات دستگاه باقی می‌ماند و مرورگر به همین دلیل فقط «شورتکات» پیشنهاد می‌دهد.' };
      case 'ready':
        return { title: name + ' را مثل یک برنامه نصب کن',
          body: 'آیکون خودش، پنجرهٔ خودش، بدون نوار مرورگر — و اعلان‌ها فقط در همین حالت کار می‌کنند.' };
      case 'in-app':
        return { title: 'اینجا نمی‌شود نصب کرد',
          body: 'این صفحه در مرورگرِ داخلی یک برنامهٔ دیگر باز است.' };
      default:
        return { title: name + ' را روی این دستگاه نصب کن',
          body: 'مرورگر این دستگاه دکمهٔ خودکار ندارد؛ با همین چند قدم نصب می‌شود.' };
    }
  }

  // ── UI (shadow DOM: nothing in, nothing out) ────────────────────────────
  var host = null;
  var root = null;
  var barTimer = null;

  function ensureHost() {
    if (host) return root;
    host = document.createElement('div');
    host.setAttribute('data-mohsen-pwa', '');
    // A zero-size anchor: every visible piece inside the shadow root is
    // itself `position:fixed`, so the host must never cover the page or
    // swallow a tap meant for the app underneath it.
    host.style.cssText = 'position:fixed;top:0;left:0;width:0;height:0;z-index:2147483000;pointer-events:none';
    root = host.attachShadow ? host.attachShadow({ mode: 'open' }) : host;
    root.innerHTML =
      '<style>' +
      ':host{all:initial}' +
      '*{box-sizing:border-box;font-family:Vazirmatn,system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif}' +
      // TOP, not bottom: every one of these apps keeps its navigation at the
      // bottom of the screen, and an install offer that covers the tab bar is
      // a worse bug than the one it is advertising a fix for.
      '.wrap{position:fixed;inset:calc(8px + env(safe-area-inset-top,0px)) 0 auto 0;' +
      'display:flex;justify-content:center;padding:0 12px;pointer-events:none}' +
      '.bar{pointer-events:auto;direction:rtl;display:flex;align-items:center;gap:10px;' +
      'width:100%;max-width:520px;background:#111827;color:#f8fafc;border-radius:16px;' +
      'padding:12px 14px;box-shadow:0 10px 30px rgba(0,0,0,.35);font-size:14px;' +
      'animation:rise .25s ease-out both}' +
      '@keyframes rise{from{transform:translateY(-14px);opacity:0}to{transform:none;opacity:1}}' +
      '@keyframes sink{from{transform:translateY(24px);opacity:0}to{transform:none;opacity:1}}' +
      '@media (prefers-reduced-motion:reduce){.bar{animation:none}}' +
      '.bar .txt{flex:1;min-width:0;line-height:1.6}' +
      '.bar b{display:block;font-weight:700;font-size:14px}' +
      '.bar small{display:block;opacity:.72;font-size:12px}' +
      '.go{flex:none;border:0;border-radius:11px;padding:9px 14px;font:inherit;font-weight:700;' +
      'background:#f8fafc;color:#111827;cursor:pointer}' +
      '.x{flex:none;border:0;background:transparent;color:inherit;opacity:.6;' +
      'font-size:20px;line-height:1;cursor:pointer;padding:4px 6px}' +
      '.scrim{position:fixed;inset:0;background:rgba(2,6,23,.62);pointer-events:auto;' +
      'display:flex;align-items:flex-end;justify-content:center}' +
      '.sheet{direction:rtl;width:100%;max-width:520px;background:#0f172a;color:#e2e8f0;' +
      'border-radius:20px 20px 0 0;padding:20px 20px calc(20px + env(safe-area-inset-bottom,0px));' +
      'max-height:86vh;overflow:auto;animation:rise .24s ease-out both}' +
      '.sheet{animation-name:sink}' +
      '.sheet h2{margin:0 0 6px;font-size:17px}' +
      '.sheet p{margin:0 0 14px;font-size:13.5px;line-height:1.9;opacity:.85}' +
      '.sheet ol{margin:0 0 16px;padding:0 20px 0 0;font-size:13.5px;line-height:2}' +
      '.sheet li{margin-bottom:6px}' +
      '.row{display:flex;gap:10px;flex-wrap:wrap}' +
      '.row button,.row a{flex:1;min-width:140px;text-align:center;text-decoration:none;' +
      'border:0;border-radius:12px;padding:12px;font:inherit;font-weight:700;cursor:pointer}' +
      '.primary{background:#f8fafc;color:#0f172a}' +
      '.ghost{background:rgba(148,163,184,.16);color:#e2e8f0}' +
      '</style><div id="slot"></div>';
    (document.body || document.documentElement).appendChild(host);
    return root;
  }

  // A real Telegram mini app, not merely a browser that looks like one: the
  // apps here self-host telegram-web-app.js, so the object exists everywhere
  // and only `initData` tells the two apart.
  function miniApp() {
    try {
      return !!(window.Telegram && window.Telegram.WebApp &&
        window.Telegram.WebApp.initData);
    } catch (e) {
      return false;
    }
  }

  function dismissed() {
    var t = Number(lsGet(DISMISS_KEY) || 0);
    return !!(t && Date.now() - t < DISMISS_DAYS * 864e5);
  }

  function renderBar() {
    if (SILENT) return;
    var slot = ensureHost().getElementById('slot');
    if (!slot) return;
    var mode = installState();
    // A bar is an advertisement and may be dismissed. The sheet — reached from
    // the app's own menu or from /install — is the feature, and never is.
    //
    // An allowlist, not a blocklist: it appears only where it has something
    // useful to say. Inside a Telegram mini app, or any other WebView, an
    // «you cannot install here» bar over somebody's ledger is noise about a
    // thing they did not ask for — that sentence belongs on /install, which
    // is only ever opened on purpose.
    if ((mode !== 'ready' && mode !== 'manual') || dismissed() || miniApp()) {
      slot.innerHTML = '';
      return;
    }
    var h = headline();
    slot.innerHTML =
      '<div class="wrap"><div class="bar">' +
      '<div class="txt"><b>' + esc(h.title) + '</b><small>' + esc(h.body) + '</small></div>' +
      '<button class="go" id="go">' + (mode === 'ready' ? 'نصب' : 'راهنما') + '</button>' +
      '<button class="x" id="x" aria-label="بستن">×</button>' +
      '</div></div>';
    slot.querySelector('#go').addEventListener('click', function () {
      if (installState() === 'ready') api.prompt(); else api.openSheet();
    });
    slot.querySelector('#x').addEventListener('click', function () {
      lsSet(DISMISS_KEY, String(Date.now()));
      slot.innerHTML = '';
    });
    // It leaves on its own. An offer that has to be dismissed before the app
    // can be used is a toll gate; this one states its case and goes. Pressing
    // × is what keeps it away for a week — walking past it costs nothing, and
    // «بررسی نصب» is still there for whoever wants it later.
    clearTimeout(barTimer);
    barTimer = setTimeout(function () {
      if (slot.querySelector('.bar')) slot.innerHTML = '';
    }, 12000);
  }

  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  function openSheet() {
    var r = ensureHost();
    var slot = r.getElementById('slot');
    var h = headline();
    var list = steps().map(function (s) { return '<li>' + esc(s) + '</li>'; }).join('');
    var canPrompt = installState() === 'ready';
    slot.innerHTML =
      '<div class="scrim" id="scrim"><div class="sheet" role="dialog" aria-modal="true">' +
      '<h2>' + esc(h.title) + '</h2><p>' + esc(h.body) + '</p>' +
      '<ol>' + list + '</ol>' +
      '<div class="row">' +
      (canPrompt ? '<button class="primary" id="doit">نصب همین حالا</button>' : '') +
      '<a class="ghost" href="/install">بررسی وضعیت نصب</a>' +
      '<button class="ghost" id="close">بستن</button>' +
      '</div></div></div>';
    slot.querySelector('#close').addEventListener('click', function () { slot.innerHTML = ''; });
    slot.querySelector('#scrim').addEventListener('click', function (e) {
      if (e.target && e.target.id === 'scrim') slot.innerHTML = '';
    });
    var doit = slot.querySelector('#doit');
    if (doit) doit.addEventListener('click', function () { slot.innerHTML = ''; api.prompt(); });
  }

  // ── events ──────────────────────────────────────────────────────────────
  window.addEventListener('beforeinstallprompt', function (e) {
    // Deliberately NOT prevented: Chromium keeps its own install UI and this
    // event stays usable for our button. Suppressing it buys a tidier page and
    // costs the only install path a user has when our own button fails to
    // render — which is the whole reason this file was rewritten.
    state.promptEvent = e;
    // An offer to install means the browser does NOT have it installed, so a
    // stale «already installed» note from a previous session is wrong.
    lsDel(DONE_KEY);
    state.relatedInstalled = false;
    renderBar();
  });

  window.addEventListener('appinstalled', function () {
    state.promptEvent = null;
    state.relatedInstalled = true;
    lsSet(DONE_KEY, String(Date.now()));
    lsDel(DISMISS_KEY);
    renderBar();
  });

  // ── API ─────────────────────────────────────────────────────────────────
  var api = window.MOHSEN_PWA = {
    platform: PLATFORM,
    inAppBrowser: IN_APP,
    get standalone() { return state.standalone || standalone(); },
    get state() { return installState(); },
    steps: steps,
    openSheet: openSheet,
    refresh: renderBar,
    prompt: function () {
      var e = state.promptEvent;
      if (!e) { openSheet(); return Promise.resolve('unavailable'); }
      state.promptEvent = null;
      renderBar();
      try {
        e.prompt();
        return Promise.resolve(e.userChoice).then(function (choice) {
          return (choice && choice.outcome) || 'unknown';
        });
      } catch (x) {
        return Promise.resolve('error');
      }
    },
    // Everything the /install page prints, in one object, so the page and the
    // bar can never disagree about what the browser said.
    diagnose: function () {
      var regs = (navigator.serviceWorker &&
        navigator.serviceWorker.getRegistrations)
        ? navigator.serviceWorker.getRegistrations().then(function (list) {
          return list.map(function (r) { return r.scope; });
        }, function () { return []; })
        : Promise.resolve([]);
      return Promise.resolve(askRelated()).then(function () {
        return Promise.all([state.workerReady, regs]).then(function (both) {
          var worker = both[0];
          var scopes = both[1] || [];
          // A registration for THIS scope is the honest answer. «Is it
          // controlling this tab?» is not: the check page is opened cold, and
          // a worker that has not claimed it yet would be reported missing.
          var mine = ownScope
            ? scopes.some(function (u) {
              try { return new URL(u).pathname === ownScope; } catch (e) { return false; }
            })
            : false;
          return {
            workerScopes: scopes,
            scopeRegistered: mine,
            platform: PLATFORM,
            inAppBrowser: IN_APP,
            secure: window.isSecureContext === true,
            standalone: standalone(),
            manifestUrl: manifestUrl,
            manifest: manifest,
            serviceWorkerSupported: 'serviceWorker' in navigator,
            serviceWorkerReady: worker,
            controller: !!(navigator.serviceWorker &&
              navigator.serviceWorker.controller),
            pushSupported: 'PushManager' in window,
            notificationPermission: (window.Notification &&
              Notification.permission) || 'unsupported',
            relatedApiSupported: !!navigator.getInstalledRelatedApps,
            relatedInstalled: state.relatedInstalled,
            promptAvailable: !!state.promptEvent,
            state: installState()
          };
        });
      });
    }
  };

  // ── «آیا از قبل نصب است؟» ───────────────────────────────────────────────
  // The one question a server can never answer and the one that explains the
  // shortcut. Needs `related_applications` in the manifest, which every app
  // here now carries.
  function askRelated() {
    if (!navigator.getInstalledRelatedApps) {
      state.relatedInstalled = null;
      return Promise.resolve(null);
    }
    return navigator.getInstalledRelatedApps().then(function (apps) {
      state.relatedInstalled = !!(apps && apps.length);
      return state.relatedInstalled;
    }, function () {
      state.relatedInstalled = null;
      return null;
    });
  }

  function boot() {
    registerWorker();
    if (manifestUrl) {
      fetch(manifestUrl, { credentials: 'include' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) { manifest = data; renderBar(); })
        .catch(function () { });
    }
    askRelated().then(renderBar);
    // Chromium can take a moment to decide; iOS never fires anything at all.
    // One late pass means the iOS bar is not lost to a race with page boot.
    setTimeout(renderBar, 2500);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
}());
