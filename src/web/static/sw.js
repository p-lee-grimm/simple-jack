'use strict';
// Service worker веб-интерфейса Claude: только пуши, без офлайн-кэша (всё живое).
// Отдаётся из корня приложения (/sw.js), чтобы его scope покрывал всю страницу.

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));

self.addEventListener('push', (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (_) { data = { title: 'Claude', body: event.data && event.data.text() }; }
  event.waitUntil((async () => {
    const target = new URL(data.url || './', self.registration.scope).href;
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    // этот диалог открыт и виден — уведомление лишнее
    if (wins.some((c) => c.visibilityState === 'visible' && c.url === target)) return;
    await self.registration.showNotification(data.title || 'Claude', {
      body: data.body || '', tag: data.tag || target, renotify: true,
      icon: 'static/icon-192.png', badge: 'static/icon-192.png', data: { url: target },
    });
  })());
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || self.registration.scope;
  event.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const c of wins) {
      if (c.url.startsWith(self.registration.scope)) {
        await c.focus();
        if (c.url !== url) await c.navigate(url).catch(() => c.postMessage({ open: url }));
        return;
      }
    }
    await self.clients.openWindow(url);
  })());
});
