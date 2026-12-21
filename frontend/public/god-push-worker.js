function safeTarget(path) {
  if (typeof path !== "string" ||
      (path !== "/join" && path !== "/staff/applications" &&
        !/^\/(dashboard|staff)\/support(?:\/[a-f0-9-]{36})?$/.test(path))) {
    return new URL("/dashboard/notifications", self.location.origin).href;
  }
  return new URL(path, self.location.origin).href;
}

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data?.json() || {};
  } catch {
    // Older queued messages can be opened from the same-origin cabinet.
  }
  const title = typeof payload.title === "string" ? payload.title.slice(0, 100) : "GOD Dynasty";
  const body = typeof payload.body === "string" ? payload.body.slice(0, 180) : "В кабинете появилось обновление.";
  const tag = typeof payload.tag === "string" && /^[A-Za-z0-9_-]{24}$/.test(payload.tag) ? payload.tag : undefined;
  const display = self.registration.showNotification(title, {
    body, tag, icon: "/community.svg", data: { url: safeTarget(payload.path ?? payload.url) },
  });
  const testId = payload.test_id;
  if (typeof testId !== "string" || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(testId)) {
    event.waitUntil(display);
    return;
  }
  async function report(shown) {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of windows) client.postMessage({ type: "god-push-test", testId, shown });
  }
  event.waitUntil(display.then(() => report(true), () => report(false)));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const requested = new URL(event.notification.data?.url || "/", self.location.origin);
    const target = safeTarget(requested.origin === self.location.origin ? requested.pathname : "");
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const open = windows.find(client => client.url === target);
    if (open) return open.focus();
    return self.clients.openWindow(target);
  })());
});
