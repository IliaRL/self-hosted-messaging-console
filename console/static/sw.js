// Alerts only: shows a push from the console and opens it when tapped.
// It caches nothing, so pages and data still come from the server every time.
self.addEventListener("push", (event) => {
  let d = {};
  try { d = event.data.json(); } catch { /* not ours */ }
  event.waitUntil(self.registration.showNotification(d.title || "Messaging console", {
    body: d.body || "You got a message",
    icon: "/static/icon-192.png",
    badge: "/static/icon-192.png",
    data: { url: d.url || "/" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  // only ever the console itself, whatever the alert says
  let url = new URL(event.notification.data?.url || "/", self.location.origin);
  if (url.origin !== self.location.origin) url = new URL("/", self.location.origin);
  url = url.href;
  event.waitUntil((async () => {
    const open = await clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const c of open) {
      if ("focus" in c) { await c.focus(); if ("navigate" in c) await c.navigate(url).catch(() => {}); return; }
    }
    await clients.openWindow(url);
  })());
});
