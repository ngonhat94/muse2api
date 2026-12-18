/* Shared pure helpers for Muse Shopee Capture extension (browser + Node tests). */
(function (root) {
  'use strict';

  const SHOPEE_API_PATTERNS = Object.freeze([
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
  ]);

  function isShopeeApiUrl(url) {
    if (!url || typeof url !== 'string') return false;
    return SHOPEE_API_PATTERNS.some((pat) => url.includes(pat));
  }

  function extractKeyword(apiUrl, pageUrl) {
    for (const raw of [apiUrl, pageUrl]) {
      if (!raw || typeof raw !== 'string') continue;
      try {
        const u = new URL(raw, 'https://shopee.vn');
        const kw = u.searchParams.get('keyword') || u.searchParams.get('q');
        if (kw && kw.trim()) return kw.trim();
      } catch (_) {
        const m = raw.match(/[?&]keyword=([^&#]+)/i);
        if (m) {
          try {
            return decodeURIComponent(m[1].replace(/\+/g, ' ')).trim();
          } catch (_) {
            return m[1].trim();
          }
        }
      }
    }
    return '';
  }

  function normalizePrice(val) {
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return null;
    return n >= 100000000 ? Math.round(n / 100000) : Math.round(n);
  }

  function extractItemPreviews(payload, maxItems) {
    const limit = maxItems || 120;
    const seen = new Set();
    const out = [];
    const stack = [payload];
    let visited = 0;

    while (stack.length && out.length < limit && visited < 25000) {
      const node = stack.pop();
      visited++;
      if (!node || typeof node !== 'object') continue;
      if (Array.isArray(node)) {
        for (let i = node.length - 1; i >= 0; i--) {
          if (node[i] && typeof node[i] === 'object') stack.push(node[i]);
        }
        continue;
      }

      const itemId = node.itemid ?? node.item_id ?? node.itemId;
      const name = node.name ?? node.title ?? node.item_name;
      const hasProductSignal =
        'price' in node ||
        'price_min' in node ||
        'sold' in node ||
        'historical_sold' in node ||
        'item_rating' in node ||
        'image' in node;

      if (
        itemId != null &&
        typeof name === 'string' &&
        name.trim().length >= 3 &&
        hasProductSignal
      ) {
        const shopId = node.shopid ?? node.shop_id ?? node.shopId ?? '';
        const key = `${shopId}:${itemId}`;
        if (!seen.has(key)) {
          seen.add(key);
          const price = normalizePrice(node.price ?? node.price_min ?? node.price_max);
          const sold = Number(node.historical_sold ?? node.hist_sold ?? node.sold ?? node.sold_count);
          out.push({
            id: key,
            title: name.trim(),
            price,
            sold: Number.isFinite(sold) && sold >= 0 ? Math.round(sold) : null
          });
        }
      }

      for (const val of Object.values(node)) {
        if (val && typeof val === 'object') stack.push(val);
      }
    }
    return out;
  }

  function mergeCaptureBuffer(existing, incoming, maxCaptures) {
    const cap = maxCaptures || 20;
    const list = Array.isArray(existing) ? existing.slice() : [];
    const keyOf = (entry) => `${entry.url || ''}::${entry.keyword || ''}`;
    const incomingKey = keyOf(incoming);
    const idx = list.findIndex((e) => keyOf(e) === incomingKey);
    if (idx >= 0) {
      list[idx] = incoming;
    } else {
      list.push(incoming);
    }
    while (list.length > cap) {
      list.shift();
    }
    return list;
  }

  function summarizeBuffer(captures) {
    const byId = new Map();
    for (const c of captures || []) {
      for (const p of c.previews || []) {
        byId.set(p.id, { ...p, keyword: c.keyword || '' });
      }
    }
    const items = Array.from(byId.values()).reverse();
    return {
      captureCount: (captures || []).length,
      productCount: items.length,
      previews: items.slice(0, 20)
    };
  }

  function normalizeServerUrl(raw) {
    const trimmed = String(raw || '').trim().replace(/\/+$/, '');
    if (!trimmed) return '';
    try {
      const u = new URL(trimmed);
      if (u.protocol !== 'https:' && u.protocol !== 'http:') return '';
      if (u.username || u.password) return '';
      return u.origin + (u.pathname === '/' ? '' : u.pathname.replace(/\/+$/, ''));
    } catch (_) {
      return '';
    }
  }

  const api = {
    SHOPEE_API_PATTERNS,
    isShopeeApiUrl,
    extractKeyword,
    normalizePrice,
    extractItemPreviews,
    mergeCaptureBuffer,
    summarizeBuffer,
    normalizeServerUrl
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  } else {
    root.MuseShopeeCore = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : self);
