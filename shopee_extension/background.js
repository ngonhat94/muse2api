/* Muse Shopee Capture — MV3 background service worker. */
'use strict';

importScripts('capture_core.js');

const core = globalThis.MuseShopeeCore;
const DEFAULT_SERVER_URL = 'https://18610-agq7oogrt4nfem7wmwfcgpvanm.instabox.tech';
const KEY_BUFFER = 'muse_shopee_buffer_v1';
const KEY_CONFIG = 'muse_shopee_config_v1';
const KEY_LAST_SYNC = 'muse_shopee_last_sync_v1';

let autoSyncTimer = null;
let syncingNow = false;

async function readState() {
  const data = await chrome.storage.local.get([KEY_BUFFER, KEY_CONFIG, KEY_LAST_SYNC]);
  const captures = Array.isArray(data[KEY_BUFFER]) ? data[KEY_BUFFER] : [];
  const rawCfg = data[KEY_CONFIG] && typeof data[KEY_CONFIG] === 'object' ? data[KEY_CONFIG] : {};
  const config = {
    serverUrl: core.normalizeServerUrl(rawCfg.serverUrl) || DEFAULT_SERVER_URL,
    apiKey: typeof rawCfg.apiKey === 'string' ? rawCfg.apiKey : '',
    autoSync: Boolean(rawCfg.autoSync)
  };
  const lastSync = data[KEY_LAST_SYNC] || null;
  return { captures, config, lastSync };
}

async function updateBadge(captures) {
  const summary = core.summarizeBuffer(captures);
  const text = summary.productCount > 0
    ? (summary.productCount > 999 ? '999+' : String(summary.productCount))
    : '';
  try {
    await chrome.action.setBadgeText({ text });
    await chrome.action.setBadgeBackgroundColor({ color: '#10b981' });
  } catch (_) {}
  return summary;
}

async function syncBuffer(overrideKeyword) {
  if (syncingNow) {
    return { ok: false, error: 'Đang đồng bộ về Muse Studio, vui lòng chờ vài giây...' };
  }
  const { captures, config } = await readState();
  if (!captures.length) {
    return { ok: false, error: 'Chưa có sản phẩm nào trong bộ đệm. Hãy lướt trang tìm kiếm hoặc Bán chạy trên shopee.vn trước.' };
  }
  if (!config.serverUrl || !config.apiKey.trim()) {
    return { ok: false, error: 'Chưa cấu hình Server URL hoặc API key của Muse Studio.' };
  }

  syncingNow = true;
  try {
    const keyword = (overrideKeyword || '').trim() ||
      (captures.find((c) => c.keyword)?.keyword || '');
    const payload = {
      format: 'json',
      keyword,
      content: JSON.stringify({
        captures: captures.map((c) => ({
          url: c.url,
          keyword: c.keyword || '',
          body: c.body
        }))
      })
    };

    const res = await fetch(`${config.serverUrl}/v1/affiliate/products/import-shopee`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${config.apiKey.trim()}`
      },
      body: JSON.stringify(payload)
    });

    if (res.status === 401 || res.status === 403) {
      return { ok: false, error: 'API key không hợp lệ hoặc đã hết hạn (HTTP ' + res.status + '). Kiểm tra lại API key Muse Studio.' };
    }
    const text = await res.text();
    let json = null;
    try { json = JSON.parse(text); } catch (_) {}
    if (!res.ok) {
      const detail = (json && (json.detail || json.message)) || `HTTP ${res.status}`;
      return { ok: false, error: `Server từ chối đồng bộ: ${detail}` };
    }

    const imported = Number(json && json.imported) || 0;
    const lastSync = {
      at: Date.now(),
      imported,
      keyword,
      serverUrl: config.serverUrl
    };
    await chrome.storage.local.set({
      [KEY_BUFFER]: [],
      [KEY_LAST_SYNC]: lastSync
    });
    await updateBadge([]);
    return { ok: true, imported, lastSync };
  } catch (err) {
    return {
      ok: false,
      error: 'Không kết nối được tới server Muse Studio. Kiểm tra Server URL, chứng chỉ HTTPS hoặc mạng.'
    };
  } finally {
    syncingNow = false;
  }
}

function scheduleAutoSync() {
  if (autoSyncTimer) clearTimeout(autoSyncTimer);
  autoSyncTimer = setTimeout(async () => {
    autoSyncTimer = null;
    const { captures, config } = await readState();
    if (config.autoSync && config.apiKey.trim() && captures.length > 0) {
      await syncBuffer('');
    }
  }, 2500);
}

chrome.runtime.onInstalled.addListener(async () => {
  const { captures } = await readState();
  await updateBadge(captures);
});

chrome.runtime.onStartup.addListener(async () => {
  const { captures } = await readState();
  await updateBadge(captures);
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg.type !== 'string') return false;

  if (msg.type === 'shopee.captured' && msg.capture) {
    (async () => {
      const { captures, config } = await readState();
      const next = core.mergeCaptureBuffer(captures, msg.capture, 16);
      // Trim oldest entries if JSON exceeds ~6MB to respect chrome.storage.local quota.
      let trimmed = next;
      while (trimmed.length > 1) {
        try {
          if (JSON.stringify(trimmed).length <= 6 * 1024 * 1024) break;
        } catch (_) {
          break;
        }
        trimmed = trimmed.slice(1);
      }
      await chrome.storage.local.set({ [KEY_BUFFER]: trimmed });
      const summary = await updateBadge(trimmed);
      if (config.autoSync && config.apiKey.trim()) {
        scheduleAutoSync();
      }
      sendResponse({ ok: true, ...summary });
    })();
    return true;
  }

  if (msg.type === 'shopee.status') {
    (async () => {
      const { captures, config, lastSync } = await readState();
      const summary = await updateBadge(captures);
      sendResponse({
        ok: true,
        config: {
          serverUrl: config.serverUrl,
          hasApiKey: Boolean(config.apiKey.trim()),
          autoSync: config.autoSync
        },
        lastSync,
        syncing: syncingNow,
        ...summary
      });
    })();
    return true;
  }

  if (msg.type === 'shopee.saveConfig') {
    (async () => {
      const { config: prev } = await readState();
      const normalized = core.normalizeServerUrl(msg.serverUrl);
      if (!normalized) {
        sendResponse({ ok: false, error: 'Server URL không hợp lệ (phải bắt đầu bằng https:// hoặc http://).' });
        return;
      }
      const nextKey = typeof msg.apiKey === 'string' && msg.apiKey.trim()
        ? msg.apiKey.trim()
        : prev.apiKey;
      const nextCfg = {
        serverUrl: normalized,
        apiKey: nextKey,
        autoSync: typeof msg.autoSync === 'boolean' ? msg.autoSync : prev.autoSync
      };
      await chrome.storage.local.set({ [KEY_CONFIG]: nextCfg });
      sendResponse({
        ok: true,
        config: {
          serverUrl: nextCfg.serverUrl,
          hasApiKey: Boolean(nextCfg.apiKey.trim()),
          autoSync: nextCfg.autoSync
        }
      });
    })();
    return true;
  }

  if (msg.type === 'shopee.syncNow') {
    syncBuffer(msg.keyword || '').then(sendResponse);
    return true;
  }

  if (msg.type === 'shopee.clear') {
    (async () => {
      await chrome.storage.local.set({ [KEY_BUFFER]: [] });
      await updateBadge([]);
      sendResponse({ ok: true });
    })();
    return true;
  }

  return false;
});
