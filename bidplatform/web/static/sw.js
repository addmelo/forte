/* Forte board service worker: makes the board installable ("Add to Home Screen") and quick to open.
   Only the look of the app is cached (styles, icons, fonts). Pages and data always come fresh from the
   board and are never stored on the phone, so nothing private stays behind after signing out. */
const CACHE = "forte-shell-v1";
const OFFLINE = "/offline";
const SHELL = [OFFLINE, "/static/brand/icon-192.png", "/static/brand/logo.svg"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

function isAsset(url) {
  return (url.origin === self.location.origin && url.pathname.startsWith("/static/")) ||
         url.origin === "https://fonts.googleapis.com" || url.origin === "https://fonts.gstatic.com";
}

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (req.mode === "navigate") {
    // pages: always from the board; if it can't be reached, a friendly page instead of the browser's error
    e.respondWith(fetch(req).catch(() => caches.match(OFFLINE)));
    return;
  }
  if (isAsset(url)) {
    // styles, icons, fonts: from the phone at once, refreshed in the background
    e.respondWith(caches.open(CACHE).then((c) => c.match(req).then((hit) => {
      const net = fetch(req).then((res) => { if (res.ok || res.type === "opaque") c.put(req, res.clone()); return res; })
                            .catch(() => hit);
      return hit || net;
    })));
  }
});
