'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');

const extDir = path.resolve(__dirname, '..', 'shopee_extension');
const core = require(path.join(extDir, 'capture_core.js'));

// 1. Manifest sanity check (MV3, no cookie permission, MAIN + ISOLATED content scripts)
const manifest = JSON.parse(fs.readFileSync(path.join(extDir, 'manifest.json'), 'utf8'));
assert.strictEqual(manifest.manifest_version, 3);
assert.ok(!manifest.permissions.includes('cookies'), 'Shopee capture extension must not request cookies permission');
assert.ok(manifest.content_scripts.some((cs) => cs.world === 'MAIN' && cs.js.includes('inject.js')));
assert.ok(manifest.content_scripts.some((cs) => cs.world === 'ISOLATED' && cs.js.includes('bridge.js')));

// 2. URL matching & keyword extraction
assert.strictEqual(core.isShopeeApiUrl('https://shopee.vn/api/v4/search/search_items?keyword=xoai%20say&sortBy=sales'), true);
assert.strictEqual(core.isShopeeApiUrl('https://shopee.vn/api/v4/recommend/recommend?bundle=daily_discover'), true);
assert.strictEqual(core.isShopeeApiUrl('https://shopee.vn/api/v4/user/profile'), false);
assert.strictEqual(
  core.extractKeyword('https://shopee.vn/api/v4/search/search_items?keyword=xo%C3%A0i+s%E1%BA%A5y&limit=60', ''),
  'xoài sấy'
);

// 3. Item preview extraction & price scaling
const samplePayload = {
  items: [
    {
      item_basic: {
        itemid: 123456,
        shopid: 777,
        name: 'Xoài sấy dẻo Shop Mẹ Rô 500gr',
        price: 9900000000,
        historical_sold: 4200,
        item_rating: { rating_star: 4.9 }
      }
    },
    {
      item_basic: {
        itemid: 123456,
        shopid: 777,
        name: 'Xoài sấy dẻo Shop Mẹ Rô 500gr',
        price: 9900000000,
        historical_sold: 4200
      }
    },
    {
      item_basic: {
        itemid: 654321,
        shopid: 888,
        name: 'Khô gà lá chanh túi zip 500g',
        price: 85000,
        sold: 310
      }
    }
  ]
};
const previews = core.extractItemPreviews(samplePayload);
assert.strictEqual(previews.length, 2);
assert.strictEqual(previews[0].price, 99000);
assert.strictEqual(previews[0].sold, 4200);
assert.strictEqual(previews[1].price, 85000);
assert.strictEqual(previews[1].sold, 310);

// 4. Buffer merge, deduplication & cap
let buf = [];
buf = core.mergeCaptureBuffer(buf, { url: 'u1', keyword: 'xoai', body: samplePayload, previews }, 2);
buf = core.mergeCaptureBuffer(buf, { url: 'u1', keyword: 'xoai', body: samplePayload, previews }, 2);
assert.strictEqual(buf.length, 1);
const summary = core.summarizeBuffer(buf);
assert.strictEqual(summary.captureCount, 1);
assert.strictEqual(summary.productCount, 2);

// 5. Server URL validation
assert.strictEqual(
  core.normalizeServerUrl('https://18610-agq7oogrt4nfem7wmwfcgpvanm.instabox.tech/'),
  'https://18610-agq7oogrt4nfem7wmwfcgpvanm.instabox.tech'
);
assert.strictEqual(core.normalizeServerUrl('javascript:alert(1)'), '');
assert.strictEqual(core.normalizeServerUrl('https://user:pass@example.com'), '');

console.log('PASS: Shopee capture extension manifest, parser, dedupe buffer and URL validation');
