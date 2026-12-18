/* ISOLATED world bridge: validates captured Shopee payloads and sends to background worker. */
(function () {
  'use strict';
  const core = globalThis.MuseShopeeCore;
  if (!core) return;

  window.addEventListener('message', (event) => {
    if (event.source !== window) return;
    const data = event.data;
    if (!data || data.source !== 'muse-shopee-capture') return;
    if (!core.isShopeeApiUrl(data.url)) return;

    let body;
    try {
      body = JSON.parse(data.rawText);
    } catch (_) {
      return;
    }

    const previews = core.extractItemPreviews(body, 100);
    if (!previews.length) return;

    const keyword = core.extractKeyword(data.url, data.pageUrl);
    try {
      chrome.runtime.sendMessage({
        type: 'shopee.captured',
        capture: {
          url: data.url,
          pageUrl: data.pageUrl || '',
          keyword,
          body,
          previews,
          capturedAt: Date.now()
        }
      });
    } catch (_) {
      // Extension context may be reloading.
    }
  });
})();
