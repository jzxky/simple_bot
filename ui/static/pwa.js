// No zooming, and register the service worker so the panel can be installed
// as an app. Loaded by every page through templates/_pwa_head.html.
(function () {
  // The viewport tag stops zoom on Android; iOS Safari ignores
  // user-scalable=no, so block its pinch gestures and two-finger moves here.
  // Double-tap zoom is turned off in CSS (touch-action: manipulation).
  function stop(e) { e.preventDefault(); }
  ['gesturestart', 'gesturechange', 'gestureend'].forEach(function (t) {
    document.addEventListener(t, stop, { passive: false });
  });
  document.addEventListener('touchmove', function (e) {
    if (e.touches && e.touches.length > 1) e.preventDefault();
    else if (e.scale !== undefined && e.scale !== 1) e.preventDefault();
  }, { passive: false });
  // Ctrl + wheel / trackpad pinch on desktop browsers.
  document.addEventListener('wheel', function (e) { if (e.ctrlKey) e.preventDefault(); }, { passive: false });

  // Service workers only exist on https:// or localhost. Pages relayed from
  // Player Hub skip it: the hub's address is not this bot's own.
  if ('serviceWorker' in navigator && !document.documentElement.hasAttribute('data-remote')) {
    window.addEventListener('load', function () {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () {});
    });
  }
})();
