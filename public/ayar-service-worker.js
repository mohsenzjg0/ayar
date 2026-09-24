/* Ayar release worker.
 *
 * The authenticated ledger is never cached: changing account or publishing a
 * build must not leave another shop's shell on a shared phone. Just as
 * importantly, ordinary browser visits are NOT proxied through this worker.
 * A transient fetch/HTTP3 failure on the public site must remain a retryable
 * browser request, not be rewritten as the lie «your internet is offline».
 */
var SCOPE_PATH = new URL(self.registration.scope).pathname;

self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (event) {
  event.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (key) {
      return key.indexOf('mohsen-') === 0 &&
             (key.endsWith(':/') || key.indexOf('/apps/gold') >= 0);
    }).map(function (key) { return caches.delete(key); }));
  }).then(function () { return self.clients.claim(); }));
});

/* Only the manifest's installed-app launch (`?app=1`) gets an offline page.
 * `/`, `/login`, assets and APIs all stay on the browser's native network
 * path. This also avoids putting a short-lived worker between Chrome and the
 * manifest/icons while Android is preparing a WebAPK. */
self.addEventListener('fetch', function (event) {
  if (event.request.method !== 'GET' || event.request.mode !== 'navigate') return;
  var url = new URL(event.request.url);
  if (url.origin !== self.location.origin ||
      url.pathname !== SCOPE_PATH || url.searchParams.get('app') !== '1') return;
  event.respondWith(fetch(event.request, {cache: 'no-store'}).catch(function () {
    return new Response(
      '<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8">' +
      '<meta name="viewport" content="width=device-width">' +
      '<title>عیار — اتصال قطع است</title>' +
      '<body style="font:18px Tahoma;padding:40px;background:#101826;color:#fff">' +
      '<h1>اتصال برقرار نیست</h1>' +
      '<p>برای ورود امن به نسخهٔ حساب خود، به اینترنت متصل شوید.</p>' +
      '<button onclick="location.reload()">تلاش دوباره</button></body></html>',
      {status: 503, headers: {'Content-Type': 'text/html; charset=utf-8',
                              'Cache-Control': 'no-store'}}
    );
  }));
});

/* Web Push must live in the worker that is actually served by the release
 * gateway. The application worker already had these handlers, but the
 * release-isolation worker replaced that file and silently removed them from
 * ayardevelop.com. */
var PUSH_ICON = SCOPE_PATH + 'icon-192.png?v=ayar3';
var PUSH_BADGE = SCOPE_PATH + 'icon-64.png?v=ayar3';
var PUSH_VIBRATE = [18, 60, 18, 60, 42];

function pushPayload(event) {
  var fallback = {title: 'عیار', body: 'یک پیام تازه داری.',
                  tag: 'ayar-push', kind: 'notice'};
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
    } catch (e2) { return fallback; }
  }
}

function pushTarget(payload) {
  var url = SCOPE_PATH + '?app=1&notif=1';
  if (payload && payload.id) url += '&n=' + encodeURIComponent(payload.id);
  return url;
}

async function tellClients(message) {
  try {
    var list = await self.clients.matchAll({type: 'window',
                                            includeUncontrolled: true});
    list.forEach(function (client) {
      try { client.postMessage(message); } catch (e) {}
    });
    return list;
  } catch (e) { return []; }
}

self.addEventListener('push', function (event) {
  var payload = pushPayload(event);
  event.waitUntil((async function () {
    await tellClients({type: 'ayar-push', payload: payload});
    return self.registration.showNotification(payload.title, {
      body: payload.body,
      icon: payload.icon || PUSH_ICON,
      badge: PUSH_BADGE,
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
    var list = await self.clients.matchAll({type: 'window',
                                            includeUncontrolled: true});
    for (var i = 0; i < list.length; i++) {
      var client = list[i];
      try {
        if (new URL(client.url).pathname.indexOf(SCOPE_PATH) === 0) {
          try { client.postMessage({type: 'ayar-push-open',
                                    id: data.id || 0}); } catch (e) {}
          if (client.focus) return client.focus();
        }
      } catch (e) {}
    }
    if (self.clients.openWindow) return self.clients.openWindow(url);
  })());
});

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
      if (old && old.endpoint && old.endpoint !== fresh.endpoint)
        await pushApi('/api/gold/push/unsubscribe', {endpoint: old.endpoint});
      await pushApi('/api/gold/push/subscribe', fresh.toJSON());
    } catch (e) {}
  })());
});

async function pushApi(path, body) {
  var token = '';
  try {
    var response = await fetch('/api/gold/auth/csrf',
                               {credentials: 'include', cache: 'no-store'});
    token = ((await response.json()) || {}).csrfToken || '';
  } catch (e) {}
  return fetch(path, {
    method: 'POST', credentials: 'include',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': token},
    body: JSON.stringify(body || {})
  });
}
