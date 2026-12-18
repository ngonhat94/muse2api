/* Passively observes Shopee's own search/recommend/PDP JSON responses in MAIN world. */
(function () {
  'use strict';
  if (window.__MUSE_SHOPEE_INJECTED__) return;
  window.__MUSE_SHOPEE_INJECTED__ = true;

  const PATTERNS = [
    '/api/v4/search/search_items',
    '/api/v4/recommend/recommend',
    '/api/v4/pdp/get_pc',
    '/api/v4/item/get',
    '/api/v2/item/get',
    '/api/v4/shop/rcmd_items',
    '/api/v4/shop/search_items',
    '/api/v4/flash_sale/flash_sale_batch_get_items',
    '/api/v4/top_products/',
    '/api/v4/collection/'
  ];

  function matches(url) {
    if (!url || typeof url !== 'string') return false;
    return PATTERNS.some((p) => url.includes(p));
  }

  function emit(url, rawText) {
    if (!rawText || typeof rawText !== 'string' || rawText.length < 20) return;
    // Cap individual payload at 2.5 MiB so page memory stays light.
    if (rawText.length > 2621440) return;
    try {
      window.postMessage(
        {
          source: 'muse-shopee-capture',
          url: String(url),
          pageUrl: window.location.href,
          rawText
        },
        window.location.origin
      );
    } catch (_) {
      // Ignore postMessage failures on unusual frames.
    }
  }

  // Hook fetch
  const origFetch = window.fetch;
  if (typeof origFetch === 'function') {
    window.fetch = function (input, init) {
      const reqUrl = typeof input === 'string' ? input : (input && input.url) || '';
      const promise = origFetch.apply(this, arguments);
      if (matches(reqUrl)) {
        promise
          .then((res) => {
            if (!res || !res.ok) return;
            return res.clone().text().then((txt) => emit(res.url || reqUrl, txt));
          })
          .catch(() => {});
      }
      return promise;
    };
  }

  // Hook XMLHttpRequest
  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__museShopeeUrl = typeof url === 'string' ? url : String(url || '');
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    const url = this.__museShopeeUrl || '';
    if (matches(url)) {
      this.addEventListener('load', function () {
        try {
          if (this.status >= 200 && this.status < 300) {
            if (!this.responseType || this.responseType === 'text') {
              emit(this.responseURL || url, this.responseText);
            } else if (this.responseType === 'json' && this.response) {
              emit(this.responseURL || url, JSON.stringify(this.response));
            }
          }
        } catch (_) {}
      });
    }
    return origSend.apply(this, arguments);
  };
})();
