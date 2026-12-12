/* Curabook service worker — handles push notifications only. No caching, no offline data. */
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });

self.addEventListener('push', function (event) {
  var data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) {}
  var title = data.title || 'Curabook';
  event.waitUntil(self.registration.showNotification(title, {
    body: data.body || 'You have a new update in Curabook.',
    icon: '/icon-192.png',
    badge: '/icon-192.png',
    tag: data.tag || 'curabook',
    data: { url: data.url || '/app' }
  }));
});

self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  var url = (event.notification.data && event.notification.data.url) || '/app';
  event.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (list) {
    for (var i = 0; i < list.length; i++) {
      var c = list[i];
      if (c.url.indexOf('/app') !== -1 && 'focus' in c) return c.focus();
    }
    return self.clients.openWindow(url);
  }));
});
