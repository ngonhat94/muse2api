'use strict';

const PROD_SERVER = 'https://18610-agq7oogrt4nfem7wmwfcgpvanm.instabox.tech';
const LOCAL_SERVER = 'https://localhost:18610';

const $ = (id) => document.getElementById(id);

function formatVnd(price) {
  if (price == null) return '—';
  return Number(price).toLocaleString('vi-VN') + 'đ';
}

function showMsg(kind, text) {
  const el = $('statusMsg');
  el.className = 'msg ' + kind;
  el.textContent = text;
}

function clearMsg() {
  const el = $('statusMsg');
  el.className = 'msg';
  el.textContent = '';
}

async function ensureHostPermission(serverUrl) {
  try {
    const u = new URL(serverUrl);
    const originPattern = `${u.origin}/*`;
    const has = await chrome.permissions.contains({ origins: [originPattern] });
    if (has) return true;
    return await chrome.permissions.request({ origins: [originPattern] });
  } catch (_) {
    return true;
  }
}

function renderStatus(res) {
  if (!res || !res.ok) return;
  $('productCount').textContent = String(res.productCount || 0);
  $('captureCount').textContent = `${res.captureCount || 0} trang`;
  $('serverUrl').value = res.config.serverUrl || PROD_SERVER;
  $('autoSync').checked = Boolean(res.config.autoSync);
  $('apiKeyLabel').textContent = res.config.hasApiKey
    ? 'API Key Muse Studio (đã lưu — để trống nếu giữ nguyên)'
    : 'API Key Muse Studio (chưa lưu)';

  const list = $('previewList');
  list.innerHTML = '';
  const previews = res.previews || [];
  $('emptyHint').style.display = previews.length ? 'none' : 'block';
  for (const item of previews.slice(0, 12)) {
    const div = document.createElement('div');
    div.className = 'item';
    const title = document.createElement('div');
    title.className = 'item-title';
    title.textContent = item.title;
    const meta = document.createElement('div');
    meta.className = 'item-meta';
    const price = document.createElement('span');
    price.className = 'price';
    price.textContent = formatVnd(item.price);
    const sold = document.createElement('span');
    sold.textContent = item.sold != null ? `Đã bán ${item.sold.toLocaleString('vi-VN')}` : '';
    meta.appendChild(price);
    meta.appendChild(sold);
    div.appendChild(title);
    div.appendChild(meta);
    list.appendChild(div);
  }

  $('syncBtn').disabled = !res.productCount || Boolean(res.syncing);
  if (res.lastSync) {
    const d = new Date(res.lastSync.at);
    $('lastSyncInfo').textContent =
      `Lần gửi gần nhất: ${res.lastSync.imported} SP lúc ${d.toLocaleTimeString('vi-VN')}`;
  } else {
    $('lastSyncInfo').textContent = '';
  }
}

async function refresh() {
  const res = await chrome.runtime.sendMessage({ type: 'shopee.status' });
  renderStatus(res);
}

$('saveBtn').addEventListener('click', async () => {
  clearMsg();
  const serverUrl = $('serverUrl').value.trim();
  const apiKey = $('apiKey').value.trim();
  const autoSync = $('autoSync').checked;
  if (serverUrl) {
    await ensureHostPermission(serverUrl);
  }
  const res = await chrome.runtime.sendMessage({
    type: 'shopee.saveConfig',
    serverUrl,
    apiKey,
    autoSync
  });
  if (res && res.ok) {
    $('apiKey').value = '';
    showMsg('ok', 'Đã lưu cấu hình kết nối Muse Studio.');
    await refresh();
  } else {
    showMsg('err', (res && res.error) || 'Không lưu được cấu hình.');
  }
});

$('autoSync').addEventListener('change', async () => {
  const serverUrl = $('serverUrl').value.trim() || PROD_SERVER;
  await ensureHostPermission(serverUrl);
  await chrome.runtime.sendMessage({
    type: 'shopee.saveConfig',
    serverUrl,
    apiKey: $('apiKey').value.trim(),
    autoSync: $('autoSync').checked
  });
});

$('syncBtn').addEventListener('click', async () => {
  clearMsg();
  const serverUrl = $('serverUrl').value.trim() || PROD_SERVER;
  const granted = await ensureHostPermission(serverUrl);
  if (!granted) {
    showMsg('err', 'Bạn cần cấp quyền truy cập tên miền server để gửi dữ liệu.');
    return;
  }
  // Save any unsaved key/url first
  if ($('apiKey').value.trim()) {
    await chrome.runtime.sendMessage({
      type: 'shopee.saveConfig',
      serverUrl,
      apiKey: $('apiKey').value.trim(),
      autoSync: $('autoSync').checked
    });
    $('apiKey').value = '';
  }
  $('syncBtn').disabled = true;
  $('syncBtn').textContent = 'Đang gửi...';
  const res = await chrome.runtime.sendMessage({ type: 'shopee.syncNow' });
  $('syncBtn').textContent = 'Gửi về Muse Studio';
  if (res && res.ok) {
    showMsg('ok', `Đã nhập thành công ${res.imported} sản phẩm Shopee vào mục Affiliate & UGC!`);
    await refresh();
  } else {
    showMsg('err', (res && res.error) || 'Gửi thất bại.');
    await refresh();
  }
});

$('clearBtn').addEventListener('click', async () => {
  clearMsg();
  await chrome.runtime.sendMessage({ type: 'shopee.clear' });
  await refresh();
});

$('presetProd').addEventListener('click', () => {
  $('serverUrl').value = PROD_SERVER;
});

$('presetLocal').addEventListener('click', () => {
  $('serverUrl').value = LOCAL_SERVER;
});

$('openShopeeBtn').addEventListener('click', () => {
  chrome.tabs.create({ url: 'https://shopee.vn/top_products' });
});

$('openMuseBtn').addEventListener('click', () => {
  chrome.tabs.create({ url: 'https://muse.dntrip.xyz/' });
});

refresh();
