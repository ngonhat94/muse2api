"""Shopee adapter: best-selling lists + product counters.

Why a browser is unavoidable
    Shopee signs its JSON API from page JavaScript (see `af-ac-enc-dat`), and
    the product pages are gated behind a login for datacenter IPs. Calling
    /api/v4/search/search_items with plain HTTP therefore returns
    {"error": 90309999, ...} no matter what headers you send. What DOES work is
    letting the real page make its own signed calls and reading the responses:
    that is what `capture()` does. It needs a residential connection and, on
    most accounts, one manual login (kept in --profile afterwards).

What we extract per item
    id, title, description, shop, price, rating, reviews, sold (lifetime), monthly sold,
    rank inside the list we captured, image, url, category.

Offline path
    --from-json capture.json   (list of {url, body} or one raw payload)
    --from-html page.html      (saved Shopee page, we dig the JSON out of it)
    Both run the exact same parser, so you can capture once by hand and reprocess.
"""

from __future__ import annotations

import json
import os
import re
import time

from .. import browser
from ..models import finalise, make_product_id, merge_duplicates
from ..util import first_key, norm_text, to_float, to_int, walk_dicts

REGION = "vn"
BASE = "https://shopee.vn"

SEARCH_URL = BASE + "/search?keyword={kw}&sortBy=sales&page={page}"
TOP_URL = BASE + "/top_products?catId={cat}&page={page}"

# endpoints whose responses carry item objects
CAPTURE_PATTERNS = (
    "/api/v4/search/search_items",
    "/api/v4/recommend/recommend",
    "/api/v4/pdp/get_pc",
    "/api/v4/item/get",
    "/api/v2/item/get",
    "/api/v4/search/search_hint",
)

CDN = "https://cf.shopee.vn/file/"


class ShopeeError(RuntimeError):
    pass


# --------------------------------------------------------------------- parse
def _price(value):
    """Shopee returns price in units of 1/100000 VND."""
    v = to_float(value)
    if v is None:
        return None
    # Shopee's scaled form: even a 1.000 VND item is 1e8, so anything at or
    # above 1e8 is certainly scaled, anything below is already VND.
    if v >= 100_000_000:
        v = v / 100000.0
    return round(v, 2)


def _find_items(payload):
    """Pull every product-shaped dict out of an arbitrary Shopee payload.

    Shopee wraps items differently per endpoint (`item_basic`, `data.items`,
    flat list, ...). Walking for dicts that carry an item id + a name is the
    only version-proof way; it has survived every payload shape we have seen.
    """
    found = []
    for node in walk_dicts(payload):
        item_id = first_key(node, "itemid", "item_id", "itemId")
        name = first_key(node, "name", "title", "item_name")
        if item_id is None or not name or not isinstance(name, str):
            continue
        if len(name.strip()) < 3:
            continue
        shop_id = first_key(node, "shopid", "shop_id", "shopId")
        # guard against unrelated objects that happen to have both keys
        if not any(k in node for k in ("price", "price_min", "sold", "historical_sold",
                                       "item_rating", "image")):
            continue
        found.append((item_id, shop_id, node))
    return found


def _product_description(node):
    best = ''
    for key in ('description', 'item_description', 'desc', 'extended_description', 'rich_text_description'):
        value = node.get(key)
        if isinstance(value, dict):
            value = value.get('field_list', value.get('text'))
        if isinstance(value, list):
            value = '\n'.join(field['text'] for field in value
                              if isinstance(field, dict) and isinstance(field.get('text'), str))
        if not isinstance(value, str):
            continue
        value = re.sub(r'https?://\S+|www\.\S+', '', value, flags=re.I)
        lines = [' '.join(line.split()) for line in value.splitlines()]
        text = '\n'.join(line for line in lines if line and not re.search(
            r'\b(?:hotline|zalo|email|freeship|miễn phí vận chuyển)\b|\S@\S', line, re.I))
        if len(text) > len(best):
            best = text
    if len(best) > 1800:
        benefits = re.search(r'\b(?:công dụng|lợi ích|tác dụng|ưu điểm|đặc điểm nổi bật)\b', best, re.I)
        if benefits and benefits.start() > 900:
            best = best[benefits.start():]
        if len(best) > 1800:
            best = re.sub(r'\s+\S*$', '', best[:1800])
    return best.strip()

def gallery(node):
    images = node.get('images')
    files = [node.get('image'), *(images[:12] if isinstance(images, list) else [])]
    urls = []
    for value in files:
        if not isinstance(value, str):
            continue
        key = re.fullmatch(r'(?:https://(?:cf\.shopee\.vn|down-vn\.img\.susercontent\.com)/file/)?([\w.-]{3,180})', value, re.ASCII)
        if key and CDN + key[1] not in urls:
            urls.append(CDN + key[1])
    return urls[:10]


def shop_clip(node):
    for field in ('video_info_list', 'videos', 'video_info'):
        videos = node.get(field)
        for video in videos if isinstance(videos, list) else [videos]:
            if not isinstance(video, dict):
                continue
            formats = video.get('formats')
            for entry in [video, *(formats if isinstance(formats, list) else [])]:
                url = entry.get('url') if isinstance(entry, dict) else None
                if isinstance(url, str) and re.fullmatch(
                    r'https://(?:[a-z0-9-]+\.)+vod\.susercontent\.com/[\w./-]{1,500}\.mp4', url, re.ASCII
                ):
                    return url
    return ''


def _map_item(item_id, shop_id, node, rank=None, keyword=None, category=None):
    rating_block = node.get("item_rating") or {}
    rating = to_float(first_key(node, "rating_star") or rating_block.get("rating_star"))
    reviews = to_int(first_key(node, "rating_count", "cmt_count"))
    if reviews is None and isinstance(rating_block.get("rating_count"), list):
        try:
            reviews = int(sum(int(x or 0) for x in rating_block["rating_count"]))
        except (TypeError, ValueError):
            reviews = None
    if reviews is None:
        reviews = to_int(rating_block.get("rating_count"))

    sold = to_int(first_key(node, "sold", "sold_count"))
    hist = to_int(first_key(node, "historical_sold", "hist_sold"))
    lifetime = hist if hist is not None else sold

    image = first_key(node, "image", "image_url", "cover")
    if image and not str(image).startswith("http"):
        image = CDN + str(image)

    price = _price(first_key(node, "price", "price_min", "price_max"))
    title = str(first_key(node, "name", "title", "item_name")).strip()

    row = {
        "platform": "shopee",
        "ext_id": f"{shop_id}-{item_id}" if shop_id else str(item_id),
        "title": title,
        "description": _product_description(node),
        "shop": first_key(node, "shop_name", "shop_location") or "",
        "price": price,
        "currency": "VND",
        "rating": rating,
        "reviews": reviews,
        "sold": lifetime,
        "rank": rank,
        "category": category or first_key(node, "catid", "cat_id") or "",
        "image": image,
        "url": f"{BASE}/product/{shop_id}/{item_id}" if shop_id else f"{BASE}/product/{item_id}",
        "landing_page": "",
        "gallery": gallery(node),
        "video_url": shop_clip(node),
        "ads_count": None,
        "ads_ctr": None,
        "ads_likes": None,
        "country": REGION.upper(),
        "tags": "monthly-sold" if (hist is None and sold is not None) else "",
    }
    if keyword:
        row["tags"] = "|".join(p for p in [row["tags"], f"kw:{keyword}"] if p)
    if sold is not None and hist is not None:
        row["sold_30d"] = sold
    row["product_id"] = make_product_id("shopee", row["ext_id"], title)
    return finalise(row)


def parse_payload(payload, keyword=None, category=None, offset=0):
    """Return rows from one Shopee JSON payload (search, recommend or PDP)."""
    rows = []
    for idx, (item_id, shop_id, node) in enumerate(_find_items(payload)):
        rows.append(_map_item(item_id, shop_id, node, rank=offset + idx + 1,
                              keyword=keyword, category=category))
    return rows


def meta_from_url(url):
    """(keyword, category) out of a captured request URL."""
    kw = cat = None
    m = re.search(r"keyword=([^&]+)", url or "")
    if m:
        from urllib.parse import unquote
        kw = unquote(m.group(1))
    m = re.search(r"catid=(\d+)", url or "")
    if m:
        cat = m.group(1)
    return kw, cat


def parse_json_file(path):
    raw = json.load(open(path, "r", encoding="utf-8"))
    if isinstance(raw, dict) and "captures" in raw:
        entries = raw["captures"]
    elif isinstance(raw, list):
        entries = raw
    else:
        entries = [{"body": raw}]
    rows = []
    for entry in entries:
        body = entry.get("body") if isinstance(entry, dict) else entry
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                continue
        kw = cat = None
        if isinstance(entry, dict):
            kw, cat = meta_from_url(entry.get("url", ""))
            kw = entry.get("keyword") or kw
        rows.extend(parse_payload(body, keyword=kw, category=cat))
    return merge_duplicates(rows, "shopee")


def parse_html_file(path):
    """Dig Shopee JSON out of a saved page (Ctrl+S / view-source)."""
    with open(path, "r", encoding="utf-8", errors="replace") as source:
        html = source.read()
    candidates = []
    for marker in ("window.__INITIAL_STATE__", "__NEXT_DATA__", "mfe-initial-data",
                   "window.__SHP_STATE__"):
        idx = html.find(marker)
        if idx == -1:
            continue
        brace = html.find("{", idx)
        if brace == -1:
            continue
        blob = _balanced_json(html, brace)
        if blob:
            candidates.append(blob)
    # last resort: any inline JSON mentioning itemid
    for m in re.finditer(r"\{[^{}]{0,4000}\"itemid\"[^{}]{0,4000}\}", html):
        candidates.append(m.group(0))
    rows = []
    for blob in candidates:
        try:
            rows.extend(parse_payload(json.loads(blob)))
        except ValueError:
            continue
    return merge_duplicates(rows, "shopee")


def _balanced_json(text, start):
    depth, in_str, esc = 0, False, False
    for i in range(start, min(len(text), start + 8_000_000)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


# ------------------------------------------------------------------- capture
def handle_response(url, body, captured, status=200):
    """Keep a response if it looks like it carries items. Returns True if kept.

    Split out from the Playwright callback so it can be unit-tested without a
    browser (and reused by --from-json).
    """
    if not any(p in url for p in CAPTURE_PATTERNS):
        return False
    if not isinstance(body, (dict, list)):
        return False
    if not _find_items(body):
        return False
    captured.append({"url": url, "status": status, "body": body,
                     "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
    return True


def capture(keywords=None, categories=None, pages=1, max_scroll=6, scroll_wait=1200,
            headful=True, profile=None, browser_name="auto", wait_login=180,
            debug_dir=None, progress=None):
    """Open Shopee in a real browser and collect the JSON the page itself loads."""
    progress = progress or (lambda m: None)
    sync_playwright = browser.playwright_or_die()

    captured = []

    def on_response(resp):
        try:
            body = resp.json()
        except Exception:
            return
        handle_response(resp.url, body, captured, status=resp.status)

    targets = []
    for kw in (keywords or []):
        for page in range(1, pages + 1):
            targets.append(SEARCH_URL.format(kw=kw.replace(" ", "%20"), page=page))
    for cat in (categories or []):
        for page in range(1, pages + 1):
            targets.append(TOP_URL.format(cat=cat, page=page))
    if not targets:
        targets = [BASE + "/top_products"]

    with sync_playwright() as pw:
        ctx = browser.new_context(pw, headless=not headful, profile=profile,
                                  browser=browser_name)
        try:
            page = ctx.pages[0] if getattr(ctx, "pages", None) else ctx.new_page()
            page.on("response", on_response)
            for target in targets:
                progress(f"  mở {target}")
                try:
                    page.goto(target, wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:
                    progress(f"  lỗi mở trang: {exc}")
                    continue
                deadline = time.time() + (wait_login if headful else 25)
                first_seen = 0
                while time.time() < deadline:
                    page.wait_for_timeout(1000)
                    if len(captured) > first_seen:
                        break
                    if first_seen == 0:
                        progress("  chờ trang gọi API (nếu bị hỏi đăng nhập, đăng nhập trong cửa sổ này)...")
                if not captured and headful:
                    progress("  chưa thấy dữ liệu — kiểm tra cửa sổ trình duyệt")
                for _ in range(max_scroll):
                    page.mouse.wheel(0, 3000)
                    page.wait_for_timeout(scroll_wait)
                    # click the "next page" arrow when the list is not infinite
                    try:
                        page.click("[aria-label='page next'], .shopee-page-controller button:last-child",
                                   timeout=400)
                        page.wait_for_timeout(scroll_wait)
                    except Exception:
                        pass
                    if debug_dir:
                        os.makedirs(debug_dir, exist_ok=True)
                        with open(os.path.join(debug_dir, f"page-{len(captured)}.html"),
                                  "w", encoding="utf-8") as fh:
                            fh.write(page.content())
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    if not captured:
        raise ShopeeError(
            "Không lấy được dữ liệu Shopee.\n"
            "  - Chạy lại với --headful, đăng nhập Shopee trong cửa sổ vừa mở (giữ phiên bằng --profile .browser-profile)\n"
            "  - Shopee chặn IP datacenter: dùng mạng nhà / 4G\n"
            "  - Hoặc tự lưu trang rồi chạy lại với --from-html <file>"
        )
    if debug_dir:
        os.makedirs(debug_dir, exist_ok=True)
        with open(os.path.join(debug_dir, "capture.json"), "w", encoding="utf-8") as fh:
            json.dump({"captures": captured}, fh, ensure_ascii=False)
    return captured


def collect(keywords=None, categories=None, pages=1, headful=True, profile=None,
            browser_name="auto", raw=None, max_scroll=6, debug_dir=None,
            progress=None, session_cache=None):
    """Full path: live capture (or cached raw) -> normalised rows."""
    progress = progress or (lambda m: None)
    if raw is None:
        if session_cache and os.path.exists(session_cache):
            raw = json.load(open(session_cache, encoding="utf-8")).get("captures", [])
        else:
            raw = capture(keywords=keywords, categories=categories, pages=pages,
                          headful=headful, profile=profile, browser_name=browser_name,
                          max_scroll=max_scroll, debug_dir=debug_dir, progress=progress)
            if session_cache:
                with open(session_cache, "w", encoding="utf-8") as fh:
                    json.dump({"captures": raw}, fh, ensure_ascii=False)

    rows = []
    for entry in raw:
        body = entry.get("body", entry)
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                continue
        url = entry.get("url", "") if isinstance(entry, dict) else ""
        kw, cat = meta_from_url(url)
        rows.extend(parse_payload(body, keyword=kw, category=cat))

    rows = merge_duplicates(rows, "shopee")
    for i, row in enumerate(sorted(rows, key=lambda r: -(r.get("sold") or 0))):
        if not row.get("rank"):
            row["rank"] = i + 1
    progress(f"  Shopee: {len(rows)} sản phẩm")
    return rows
