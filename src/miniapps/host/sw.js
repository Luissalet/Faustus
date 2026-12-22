/* The mini apps without a network: their window, their page and their kit are kept as they are used. What the person does
   meanwhile is kept by the kit itself and goes up when the network comes back. */
const SHELL = 'miniapps-2';
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil((async () => { for (const k of await caches.keys()) if (k.startsWith('miniapps-') && k !== SHELL) await caches.delete(k); await self.clients.claim(); })()));
const bare = (url) => { const u = new URL(url); return u.origin + u.pathname; };
self.addEventListener('fetch', (e) => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET' || u.origin !== location.origin) return;
  const still = u.pathname.startsWith('/api/miniapps/kit/') && !u.pathname.startsWith('/api/miniapps/kit/1/') || /^\/api\/miniapps\/[^/]+\/files\//.test(u.pathname);
  const page = /^\/apps\/?$/.test(u.pathname) || /^\/apps\/[^/]+(\/(page|manifest\.webmanifest|icon\.(svg|png)))?$/.test(u.pathname) || u.pathname.startsWith('/apps/_/') || u.pathname.startsWith('/api/miniapps/kit/1/');
  if (!still && !page) return;
  e.respondWith((async () => {
    const box = await caches.open(SHELL), key = bare(e.request.url), had = await box.match(key);
    if (still && had) return had;
    try {
      const wait = had ? new Promise((_, no) => setTimeout(() => no(new Error('slow')), 4000)) : new Promise(() => {});
      const got = await Promise.race([fetch(e.request), wait]);
      if (got.ok && !got.redirected) box.put(key, got.clone());
      return got;
    } catch (err) { if (had) return had; throw err; }
  })());
});
