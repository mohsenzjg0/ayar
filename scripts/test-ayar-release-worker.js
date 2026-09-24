#!/usr/bin/env node
'use strict';

/* Execute the release worker itself with the browser APIs it relies on.  This
 * pins the two regressions that static text checks cannot: ordinary browser
 * pages are never intercepted, while an installed launch and Web Push still
 * run through their intended handlers. */
const fs = require('fs');
const vm = require('vm');

(async function () {
  const listeners = {};
  const notifications = [];
  const opened = [];

  global.Response = function (body, options) {
    this.body = body;
    this.status = options.status;
    this.headers = options.headers;
  };
  global.caches = {keys: async function () { return []; }};
  global.fetch = async function () { throw new Error('offline'); };
  global.self = {
    registration: {
      scope: 'https://ayardevelop.com/',
      showNotification: async function (title, options) {
        notifications.push([title, options]);
      }
    },
    clients: {
      claim: async function () {},
      matchAll: async function () { return []; },
      openWindow: async function (url) { opened.push(url); }
    },
    skipWaiting: function () {},
    addEventListener: function (name, handler) { listeners[name] = handler; },
    location: {origin: 'https://ayardevelop.com'}
  };

  const worker = fs.readFileSync(
    '/opt/mohsen-app/public/ayar-service-worker.js', 'utf8');
  vm.runInThisContext(worker);

  let intercepted = 0;
  function visit(url) {
    listeners.fetch({
      request: {method: 'GET', mode: 'navigate', url: url},
      respondWith: function () { intercepted += 1; }
    });
  }
  visit('https://ayardevelop.com/');
  visit('https://ayardevelop.com/login');
  if (intercepted) throw new Error('public browser navigation was intercepted');
  console.log('PASS public site and login stay on the native network path');

  let appResponse;
  listeners.fetch({
    request: {method: 'GET', mode: 'navigate',
              url: 'https://ayardevelop.com/?app=1'},
    respondWith: function (promise) { appResponse = promise; }
  });
  const fallback = await appResponse;
  if (fallback.status !== 503 ||
      fallback.body.indexOf('اتصال برقرار نیست') < 0)
    throw new Error('installed-app offline fallback is missing');
  console.log('PASS only a genuinely offline installed launch gets fallback');

  let pushDone;
  listeners.push({
    data: {json: function () {
      return {title: 'آزمون', body: 'پیام', id: 7};
    }},
    waitUntil: function (promise) { pushDone = promise; }
  });
  await pushDone;
  if (notifications.length !== 1 || notifications[0][0] !== 'آزمون' ||
      notifications[0][1].data.url !== '/?app=1&notif=1&n=7')
    throw new Error('push did not produce the expected visible notification');
  console.log('PASS push produces a visible Ayar notification');

  let clickDone;
  listeners.notificationclick({
    notification: {data: notifications[0][1].data, close: function () {}},
    waitUntil: function (promise) { clickDone = promise; }
  });
  await clickDone;
  if (opened[0] !== '/?app=1&notif=1&n=7')
    throw new Error('notification click did not open the installed app');
  console.log('PASS notification click opens the installed app');
  console.log('AYAR_RELEASE_WORKER_RUNTIME_OK');
})().catch(function (error) {
  console.error(error && error.stack || error);
  process.exit(1);
});
