// OpenBot service worker. It exists so the control panel can be installed as
// an app. Nothing is cached: the panel shows live bot data and must always
// come from the bot itself. When the bot can't be reached, page loads get a
// small "offline" page instead of the browser's error screen.
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });

var OFFLINE = '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">' +
  '<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">' +
  '<meta name="theme-color" content="#161e2c"><title>OpenBot</title>' +
  '<style>html,body{height:100%;margin:0}body{background:#161e2c;color:#e6e9ef;font:16px -apple-system,system-ui,sans-serif;' +
  'display:flex;align-items:center;justify-content:center;text-align:center;padding:24px;box-sizing:border-box}' +
  'h1{color:#d4b25a;font-size:22px;margin:0 0 8px}p{color:#9aa4b5;margin:0 0 20px}' +
  'button{background:#d4b25a;color:#161e2c;border:0;border-radius:8px;padding:10px 22px;font-size:15px;font-weight:600}</style>' +
  '</head><body><div><h1>OpenBot is not reachable</h1><p>The bot\'s computer may be off, or you are not on its network.</p>' +
  '<button onclick="location.reload()">Try again</button></div></body></html>';

self.addEventListener('fetch', function (e) {
  if (e.request.mode !== 'navigate') return;   // everything else goes straight to the network
  e.respondWith(fetch(e.request).catch(function () {
    return new Response(OFFLINE, { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } });
  }));
});
