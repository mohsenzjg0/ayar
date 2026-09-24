/*
 * App-shell Service Worker used from separate /apps/<name>/ URLs.
 * Every installed application receives a non-overlapping worker scope.
 *
 * Loading contract (the owner asked for instant opens on PWA and desktop):
 *   - App shells and their scripts are NETWORK-FIRST WITH A DEADLINE: the
 *     network gets a fraction of a second to answer, and the cached copy is
 *     served the moment it does not. Online, you are always running today's
 *     code; offline or on a dead connection, the app still opens instantly.
 *     Shells are static templates — every piece of personal data still
 *     arrives through the network APIs below.
 *
 *     This replaced stale-while-revalidate, which was a trap nobody could see
 *     from the outside: a deploy landed on the launch AFTER the next one, so
 *     an owner who opened the app, saw yesterday's build, force-quit and
 *     opened it again could go round that loop forever if the WebView dropped
 *     the background revalidation each time — which a WebView that is closed
 *     the moment you leave it does. A whole day's work appeared not to exist.
 *   - API/data requests stay fully network-only ('no-store'): private data
 *     is NEVER written to any cache.
 */
// Bump whenever a shell starts pointing at a new content-hashed stylesheet:
// the activate handler drops every non-matching mohsen-* cache, so a bump is
// how a device is guaranteed a clean slate rather than a shell whose
// stylesheet URL is already a 404.
//
// Since shells and scripts became network-first this is no longer the only
// thing standing between a deploy and the device — but it is still the way to
// throw away everything cached under the old contract, which is exactly what
// the move off stale-while-revalidate needs.
const WORKER_VERSION = 'mohsen-shell-netfirst-v19';

// How long the network gets before the cached copy is served instead. Short
// enough that a bad connection never feels like a hang; long enough that any
// ordinary connection answers inside it and the device runs current code.
const NETWORK_DEADLINE_MS = 1500;

const SCOPE_PATH =
  new URL(self.registration.scope).pathname;

// A worker at the root used to mean exactly one thing: a leftover from before
// each app got its own scope, and it unregisters itself below. That stopped
// being true when «عیار» moved onto a domain of its own, where the root IS the
// app's scope and self-unregistering there kills the shell with nothing to
// show for it. A registration that MEANT to claim the root says so in its
// query string; an inherited one cannot, because it never had it.
const LEGACY_ROOT_SCOPE =
  SCOPE_PATH === '/' &&
  !new URL(self.location.href).searchParams.has('app');

const SHELL_CACHE =
  WORKER_VERSION + ':' + SCOPE_PATH;

// «عیار» is the only app installed as a standalone tile on a domain of its
// own, so every launch is a COLD navigation and the deadline above is paid in
// full — as a browser loading bar that fills before a single row is drawn.
// Mohsen: «انگار داره لود میشه مثل سایت؛ قبلا این شکلی نبود». The apps inside
// Telegram never show it because they open from an already-warm WebView and
// never make that navigation at all.
//
// So here, and ONLY here, the shell is served from cache first and the network
// answer is acted on afterwards. That is the stale-while-revalidate trap this
// worker was written to escape, and it is only safe because the page that
// receives the cached shell is watching for what comes back and reloads
// itself (`shell-stale` below, handled in gold.html). The Telegram-hosted
// apps keep the deadline: their WebView is destroyed the moment you leave the
// mini app, so a background revalidation there may never land at all, and
// they have no watcher to be told.
const SHELL_CACHE_FIRST = SCOPE_PATH === '/';

// Tell every open page under this scope that what it is running is no longer
// what the server would send. The two reasons are not equally urgent:
// «session» has to be acted on at once, because the ledger on screen belongs
// to a session that has ended; «build» can wait for a moment when the user is
// not in the middle of something.
function tellShellStale(reason) {
  return self.clients.matchAll({ type: 'window' }).then(function (all) {
    all.forEach(function (c) {
      c.postMessage({ type: 'shell-stale', reason: reason });
    });
  });
}

self.addEventListener('install', function () {
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  if (LEGACY_ROOT_SCOPE) {
    event.waitUntil(
      self.registration.unregister()
    );

    return;
  }

  // Drop every cache from an OLDER worker version, and keep the ones this
  // version owns — including the sibling apps'.
  //
  // Each installed app runs this same file under its own scope, and the caches
  // are shared per-origin, so matching on "not my scope" made every app delete
  // all the others the moment it activated. With five apps installed, one
  // deploy updates five workers and they take turns wiping each other: the app
  // you open next has to refetch its shell no matter how recently you used it,
  // which is exactly the instant-open this cache exists to provide. Keying the
  // sweep on the version keeps the clean-slate guarantee a bump is for.
  const VERSION_PREFIX = WORKER_VERSION + ':';

  event.waitUntil((async function () {
    const names = await caches.keys();
    await Promise.all(
      names
        .filter(function (name) {
          return name.indexOf('mohsen-') === 0 &&
                 name.indexOf(VERSION_PREFIX) !== 0;
        })
        .map(function (name) { return caches.delete(name); })
    );
    await self.clients.claim();
  })());
});

// An API call is never the app shell, and neither is a file. On a scope of
// `/` — which is what «عیار» has on its own domain — every one of these is
// inside the scope, so without these two lines a navigation to an endpoint
// was answered with the cached HTML page. Cheap to state, and the whole
// difference between a downloaded receipt and a downloaded home screen.
//
// THE SHELL IS ONE DOCUMENT, NOT A SUBTREE. This used to answer «yes» to
// anything whose path merely STARTED with the scope, and there is exactly one
// cached shell per scope, so:
//
//   • On «عیار»'s own domain the scope is the root, and the root is a FORK —
//     the sales SITE for a browser, the LEDGER for the installed tile, told
//     apart only by `?app=1`. Both spellings are the same path, so both hit
//     the same cache entry. The tile filled it with the app; after that, any
//     visit to the site whose network did not answer inside the deadline was
//     handed the app instead. Mohsen: «گاهی سایت بالا نمیاد و مستقیم وارد اپ
//     میشه؛ رفرش که می‌کنم درست می‌شه» — the refresh was the network winning
//     the race the second time.
//   • The same shape, less visibly, for `/apps/gold/login` and
//     `/apps/gold/landing`: both are inside that scope and both could be
//     answered with the app.
//
// So: the shell is the scope's OWN document and nothing else, and where the
// path cannot tell the two apart, the query has to.
function isShellNavigation(event, url) {
  if (url.pathname.indexOf('/api/') === 0) return false;
  if (/\.pdf$/i.test(url.pathname)) return false;
  if (event.request.mode !== 'navigate') return false;
  // Every app is served at exactly its scope: `/apps/finance/`,
  // `/apps/comments/`, `/` on the shop's own domain. Nothing deeper is a
  // shell. (The old `.html` spelling went with this: no scope ends in
  // `.html`, so it could never have matched an exact test anyway.)
  if (url.pathname !== SCOPE_PATH) return false;
  // A root scope is the only place two different documents share one path.
  // `?app=1` is what the tile's `start_url` says and what the landing page
  // redirects a standalone window to; a plain `/` is somebody READING the
  // site and must always come from the network.
  if (SCOPE_PATH === '/' && !url.searchParams.has('app')) return false;
  return true;
}

// Resolves with the network's answer, or with null once the deadline passes —
// never rejects, and never cancels the request it is racing. The loser keeps
// running under waitUntil() so the cache is still brought up to date.
function withDeadline(promise, ms) {
  return new Promise(function (resolve) {
    let settled = false;
    const done = function (value) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(value);
    };
    const timer = setTimeout(function () { done(null); }, ms);
    promise.then(done, function () { done(null); });
  });
}

async function serveShell(event) {
  const cache = await caches.open(SHELL_CACHE);
  // One shell per scope: normalize away query strings so every navigation
  // inside this app hits the same cached copy.
  const shellKey = new Request(SCOPE_PATH);

  const network = fetch(event.request, {cache: 'no-cache'})
    .then(function (response) {
      // Only a clean, same-URL 200 becomes the new shell. Redirects (e.g.
      // an expired session bouncing to /login) and errors must never be
      // cached — and they invalidate any stale copy.
      // A page that says it is not the shell is not allowed to become one.
      // «عیار» serves its login form and its landing page from inside its own
      // scope — on its own domain the scope IS the root — so without this a
      // visitor who read the sales page and then signed in would have the
      // SALES PAGE as their offline app, with nothing anywhere saying why.
      // The header is set in gold_shop.py; every other app sends none and is
      // unaffected.
      // Two answers, two meanings. «1» is the login form: this session is
      // over, so the shell cached under it goes with it. «keep» is the sales
      // page at the same root — it must never BECOME the shell, and it must
      // never destroy one either, or a shopkeeper who opens the domain in a
      // browser to show somebody the product has just deleted the offline
      // copy of his own ledger.
      const notShell = response && response.headers.get('X-Not-Shell');
      if (notShell) {
        if (notShell !== 'keep') cache.delete(shellKey);
      } else if (response && response.status === 200 && !response.redirected) {
        cache.put(shellKey, response.clone());
      } else if (response && (response.redirected || response.status === 401)) {
        cache.delete(shellKey);
      }
      return response;
    });

  // Cache first where the page can be told to catch up (see SHELL_CACHE_FIRST).
  // The session rule below is not waived, only deferred by one paint: if the
  // answer turns out to be a redirect or a 401, the cached shell that was
  // already handed over is revoked by a reload rather than left standing.
  if (SHELL_CACHE_FIRST) {
    const warm = await cache.match(shellKey);
    if (warm) {
      const had = await warm.clone().text();
      event.waitUntil(network.then(function (response) {
        if (!response) return;
        // «keep» is the sales page answering at the same root. It is not this
        // app, so it says nothing about whether this app is out of date.
        const notShell = response.headers.get('X-Not-Shell');
        if (notShell === 'keep') return;
        if (notShell || response.redirected || response.status === 401)
          return tellShellStale('session');
        if (response.status !== 200) return;
        return response.clone().text().then(function (now) {
          if (now !== had) return tellShellStale('build');
        });
      }).catch(function () {}));
      return warm;
    }
  }

  // A redirect or a 401 is an answer about this session, not a slow network:
  // it has to reach the browser rather than be papered over with a cached
  // page that the session is no longer entitled to.
  const fresh = await withDeadline(network, NETWORK_DEADLINE_MS);
  if (fresh) return fresh;

  const cached = await cache.match(shellKey);
  if (cached) {
    event.waitUntil(network.catch(function () {}));
    return cached;
  }
  return network;
}

// The app's stylesheet now lives outside the shell, so it has to be kept
// alongside it or an offline launch would come up unstyled — which was never
// possible while the CSS was inline in the page. The filename carries a hash of
// the contents, so a cached copy is ALWAYS the right copy and a deploy that
// changes the CSS simply asks for a different name.
const APP_STYLESHEET = /^\/app-[a-z]+\.[0-9a-f]{10}\.css$/;

// Anything a <video>/<audio> element streams by range. See the fetch handler.
const MEDIA_STREAM = /^\/api\/music\/stream\//;

async function serveStylesheet(event, url) {
  const cache = await caches.open(SHELL_CACHE);
  const cached = await cache.match(url.pathname);
  if (cached) return cached;
  const response = await fetch(event.request);
  if (response && response.status === 200 && !response.redirected) {
    cache.put(url.pathname, response.clone());
  }
  return response;
}

// The rest of an app shell: its script, an un-hashed stylesheet, its webfonts
// and its icons. None of these is anybody's data — they are the same bytes for
// every visitor — and without them a cached shell opens unstyled and inert,
// which is worse than not caching it at all.
//
// Network-first with a deadline, the same contract the shell itself has — and
// for the same reason. A shell and the script it loads must be the same age:
// a fresh script talking to a stale shell asks for buttons and SVG symbols
// that are not in the page.
const APP_STATIC =
  /^\/(app-[a-z-]+\.(?:css|js)|fonts\/[\w.-]+\.woff2|icons\/[\w.-]+\.(?:png|svg))$/;
// Ayar is served both below /apps/gold/ and from the root of its own domain.
// These names are versioned at their call sites and contain no private data.
const GOLD_BRAND =
  /^\/(?:apps\/gold\/)?(?:mark|icon-(?:32|64|180|192|512))\.png$/;

// Fonts and icons never change under a name, so they answer from the cache and
// cost nothing. Only an app's own script and stylesheet are worth waiting for.
const APP_CODE = /^\/app-[a-z-]+\.(?:css|js)$/;

async function serveStatic(event, url) {
  const cache = await caches.open(SHELL_CACHE);

  const network = fetch(event.request, {cache: 'no-cache'})
    .then(function (response) {
      if (response && response.status === 200 && !response.redirected) {
        cache.put(url.pathname, response.clone());
      }
      return response;
    });

  if (APP_CODE.test(url.pathname)) {
    const fresh = await withDeadline(network, NETWORK_DEADLINE_MS);
    if (fresh && fresh.status === 200 && !fresh.redirected) return fresh;
  }

  const cached = await cache.match(url.pathname);
  if (cached) {
    event.waitUntil(network.catch(function () {}));
    return cached;
  }
  return network;
}

/* ══ Web Push ══════════════════════════════════════════════════════════════
 * Only «عیار» subscribes today, but nothing below is gold-specific: the app's
 * own icons and its own scope are read off this registration, so any app that
 * later asks for a subscription inherits a worker that already knows what to
 * do with one.
 *
 * THE RULE THAT IS NOT NEGOTIABLE: a push MUST end in a visible notification.
 * The permission was granted `userVisibleOnly`, and a browser that receives a
 * push and sees nothing displayed shows «this site has been updated in the
 * background» on the app's behalf — and, after a few of those, takes the
 * permission away. So every path here, including the one where the payload is
 * unreadable, ends in showNotification().
 */

// The scope is the app's home, so this resolves on both of «عیار»'s doors:
// `/apps/gold/icon-192.png` inside the system, `/icon-192.png` on its own
// domain. One expression, no host to keep in step.
var PUSH_ICON = SCOPE_PATH + 'icon-192.png?v=ayar3';

// Android's monochrome status-bar glyph. It is drawn from the alpha channel
// alone, so the full-colour icon becomes a white square up there; the small
// favicon has the mark on transparent ground and reads correctly.
var PUSH_BADGE = SCOPE_PATH + 'icon-64.png?v=ayar3';

// Two short taps and a longer one. A signature, not an alarm — the shop hears
// this every night and it has to survive being heard every night.
var PUSH_VIBRATE = [18, 60, 18, 60, 42];

function pushPayload(event) {
  var fallback = {
    title: 'عیار',
    body: 'یک پیام تازه داری.',
    tag: 'ayar-push',
    kind: 'notice'
  };
  if (!event.data) return fallback;
  try {
    var parsed = event.data.json();
    if (!parsed || typeof parsed !== 'object') return fallback;
    parsed.title = parsed.title || fallback.title;
    parsed.body = parsed.body || fallback.body;
    parsed.tag = parsed.tag || fallback.tag;
    return parsed;
  } catch (e) {
    try {
      return {title: fallback.title, body: event.data.text() || fallback.body,
              tag: fallback.tag, kind: 'notice'};
    } catch (e2) {
      return fallback;
    }
  }
}

// Where a tap on the notification lands. On the shop's own domain the scope IS
// the root, and the root is a fork — the sales SITE unless the URL says it is
// the app asking. Without `app=1` a tapped notification opens the advert.
function pushTarget(payload) {
  var url = SCOPE_PATH + '?app=1&notif=1';
  if (payload && payload.id) url += '&n=' + encodeURIComponent(payload.id);
  return url;
}

// An open window plays the app's OWN notification cue and repaints its bell,
// which is a different and better experience than a system banner over the
// page you are already looking at. The banner is still shown — the permission
// requires it — but the page hears the arrival either way.
async function tellClients(message) {
  try {
    var list = await self.clients.matchAll({
      type: 'window', includeUncontrolled: true
    });
    list.forEach(function (client) {
      try { client.postMessage(message); } catch (e) {}
    });
    return list;
  } catch (e) {
    return [];
  }
}

self.addEventListener('push', function (event) {
  var payload = pushPayload(event);
  event.waitUntil((async function () {
    await tellClients({type: 'ayar-push', payload: payload});
    return self.registration.showNotification(payload.title, {
      body: payload.body,
      icon: payload.icon || PUSH_ICON,
      badge: PUSH_BADGE,
      // A second reminder REPLACES the first rather than stacking under it —
      // waking up to four identical «write today's book» banners is how a
      // person turns notifications off for good. `renotify` is what still
      // buzzes the phone when a tagged notification is replaced.
      tag: payload.tag,
      renotify: true,
      vibrate: PUSH_VIBRATE,
      dir: 'rtl',
      lang: 'fa',
      timestamp: Date.now(),
      requireInteraction: false,
      data: {url: pushTarget(payload), id: payload.id || 0,
             kind: payload.kind || 'notice'}
    });
  })());
});

self.addEventListener('notificationclick', function (event) {
  var data = (event.notification && event.notification.data) || {};
  var url = data.url || (SCOPE_PATH + '?app=1&notif=1');
  event.notification.close();
  event.waitUntil((async function () {
    var list = await self.clients.matchAll({
      type: 'window', includeUncontrolled: true
    });
    // A shop with the app already open must be brought to it, not given a
    // second copy of it in a new window with its own unsaved form.
    for (var i = 0; i < list.length; i++) {
      var client = list[i];
      try {
        if (new URL(client.url).pathname.indexOf(SCOPE_PATH) === 0) {
          try { client.postMessage({type: 'ayar-push-open', id: data.id || 0}); } catch (e) {}
          if (client.focus) return client.focus();
        }
      } catch (e) {}
    }
    if (self.clients.openWindow) return self.clients.openWindow(url);
  })());
});

/* The browser is allowed to throw a subscription away and mint a new one —
 * on its own schedule, with the app closed. Without this the phone goes quiet
 * and nothing anywhere reports it: the server keeps pushing to an endpoint
 * that answers 410, deletes it, and the person is left with a switch that
 * says «on». */
self.addEventListener('pushsubscriptionchange', function (event) {
  event.waitUntil((async function () {
    try {
      var old = event.oldSubscription ||
                (await self.registration.pushManager.getSubscription());
      var key = old && old.options && old.options.applicationServerKey;
      if (!key) return;
      var fresh = await self.registration.pushManager.subscribe({
        userVisibleOnly: true, applicationServerKey: key
      });
      // The endpoint moved, so the old row has to go with it — otherwise the
      // ceiling on devices per person fills up with ghosts.
      if (old && old.endpoint && old.endpoint !== fresh.endpoint) {
        await pushApi('/api/gold/push/unsubscribe', {endpoint: old.endpoint});
      }
      await pushApi('/api/gold/push/subscribe', fresh.toJSON());
    } catch (e) {}
  })());
});

// A worker cannot read document.cookie, and every /api/gold/ POST has to echo
// the CSRF cookie back in a header. The token route hands it over to anyone
// who already carries the cookie, which a same-origin fetch does.
async function pushApi(path, body) {
  var token = '';
  try {
    var r = await fetch('/api/gold/auth/csrf',
                        {credentials: 'include', cache: 'no-store'});
    token = ((await r.json()) || {}).csrfToken || '';
  } catch (e) {}
  return fetch(path, {
    method: 'POST',
    credentials: 'include',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': token},
    body: JSON.stringify(body || {})
  });
}

self.addEventListener('fetch', function (event) {
  if (LEGACY_ROOT_SCOPE) return;
  if (event.request.method !== 'GET') return;

  const url =
    new URL(event.request.url);

  if (url.origin !== self.location.origin) return;

  // Audio playback must NEVER be routed through this worker.
  //
  // Measured on the live server: with the worker in the path every request
  // for a song arrived with Sec-Fetch-Dest "empty" and a Referer of
  // service-worker.js, and the proxy logged «aborting with incomplete
  // response … stream closed» milliseconds later. A media element holds one
  // long, ranged, seekable connection; a worker is a thread the browser is
  // free to shut down whenever it looks idle — which is precisely what it
  // looks like once the phone is put down. The song that was already playing
  // survived, the next one never loaded, and playback stopped after one
  // track. Returning without respondWith() hands the request back to the
  // browser, which streams and seeks it natively.
  if (MEDIA_STREAM.test(url.pathname)) return;

  // Neither is a PDF, for the same reason. «عیار» is sold on its own domain,
  // where this worker's scope is the ROOT — so `/api/gold/receipt.pdf` opened
  // in a new tab was a navigation inside the scope and came back as the
  // cached app SHELL: an HTML page saved under a .pdf name, or nothing at
  // all. Under `/apps/gold/` the same URL falls outside the scope, which is
  // exactly why the button worked «from the site» and only there. A file the
  // browser is about to hand to a viewer or a share sheet has no business
  // passing through a thread that can be shut down mid-download.
  if (/\.pdf$/i.test(url.pathname)) return;

  if (APP_STYLESHEET.test(url.pathname)) {
    event.respondWith(serveStylesheet(event, url));
    return;
  }

  if (APP_STATIC.test(url.pathname) || GOLD_BRAND.test(url.pathname)) {
    event.respondWith(serveStatic(event, url));
    return;
  }

  const privateRequest =
    event.request.mode === 'navigate' ||
    url.pathname === '/' ||
    url.pathname.endsWith('.html') ||
    url.pathname.startsWith('/apps/') ||
    url.pathname.startsWith('/api/') ||
    url.pathname === '/login' ||
    url.pathname === '/logout' ||
    url.pathname.startsWith('/f/') ||
    url.pathname.startsWith('/d/') ||
    url.pathname.startsWith('/share/') ||
    url.pathname.startsWith('/classdrop/');

  if (!privateRequest) return;

  if (isShellNavigation(event, url)) {
    event.respondWith(serveShell(event));
    return;
  }

  // Everything else that is private (APIs, login, downloads, navigations
  // outside this scope) is network-only and never cached anywhere.
  event.respondWith(
    fetch(
      event.request,
      {
        cache: 'no-store'
      }
    )
  );
});
