"""TikTok adapter: Creative Center "Top Ads" -> product demand signals.

Status check (verified live, 2026-12)
    alive : top_ads/v2/list, top_ads/v2/detail, top_ads/v2/filters,
            initial/location_list
    dead  : the whole popular_trend family and the Top Products grid -- the
            server answers {"code":0,"data":null,"msg":"deprecated"}.

So "sản phẩm bán chạy TikTok" can no longer be read from a public sales
ranking. What is public, and is arguably a better signal for "what is hot right
now", is which products are being pushed hardest in ads: how many creatives a
product has running, their CTR and their engagement. We aggregate ads into one
row per product and score that.

Signature
    creative_radar_api needs (timestamp, user-sign, anonymous-user-id). The
    signature does not depend on the URL, so one browser visit mints a token
    that works for every endpoint for ~20 minutes; after that the client
    refreshes it automatically. No login, no account.
"""

from __future__ import annotations

import json
import re
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import browser
from ..models import finalise, make_product_id, merge_duplicates
from ..util import norm_text, short_hash, to_float, to_int

API_HOST = "https://ads.tiktok.com"
CC_URL = "https://ads.tiktok.com/business/creativecenter/inspiration/topads/pc/en"
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CACHE = os.path.join(BASE_DIR, ".cc_session.json")

SIGN_TTL_SECONDS = 20 * 60
MAX_LIMIT = 20
SIGN_KEYS = ("timestamp", "user-sign", "anonymous-user-id")

DEFAULT_COUNTRIES = ["VN", "TH", "ID", "PH", "MY", "SG", "US"]
DEFAULT_PERIODS = [7, 30]
DEFAULT_ORDERS = ["ctr", "for_you"]


class TikTokError(RuntimeError):
    pass


# ------------------------------------------------------------------- session
class Session:
    def __init__(self, cache_path=CACHE, verbose=False):
        self.cache_path = cache_path
        self.verbose = verbose
        self._data = {}
        self._load()

    def _load(self):
        try:
            d = json.load(open(self.cache_path, encoding="utf-8"))
            if all(d.get(k) for k in SIGN_KEYS):
                self._data = d
        except Exception:
            self._data = {}

    def _save(self):
        try:
            json.dump(self._data, open(self.cache_path, "w", encoding="utf-8"), indent=1)
        except Exception:
            pass

    @property
    def valid(self):
        if not self._data:
            return False
        return time.time() - float(self._data.get("captured_at", 0)) < SIGN_TTL_SECONDS

    def from_headers(self, headers, persist=True):
        low = {k.lower(): v for k, v in headers.items()}
        missing = [k for k in SIGN_KEYS if not low.get(k)]
        if missing:
            raise TikTokError("thiếu header: " + ", ".join(missing))
        self._data = {k: low[k] for k in SIGN_KEYS}
        self._data["captured_at"] = time.time()
        if persist:
            self._save()
        return self

    def refresh(self):
        sync_playwright = browser.playwright_or_die()
        captured = {}

        def hook(req):
            if "/top_ads/v2/" in req.url and not captured:
                h = {k.lower(): v for k, v in req.headers.items()}
                if h.get("user-sign"):
                    captured.update(h)

        with sync_playwright() as pw:
            ctx = browser.new_context(pw, headless=True, locale="en-US")
            try:
                page = ctx.pages[0] if getattr(ctx, "pages", None) else ctx.new_page()
                page.on("request", hook)
                try:
                    page.goto(CC_URL, wait_until="networkidle", timeout=60000)
                except Exception:
                    pass
                for _ in range(24):
                    if captured:
                        break
                    page.wait_for_timeout(500)
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
        if not captured:
            raise TikTokError("không lấy được chữ ký Creative Center (trang bị chặn?)")
        return self.from_headers(captured)

    def ensure(self):
        return self if self.valid else self.refresh()

    def headers(self, referer=CC_URL):
        if not self._data:
            raise TikTokError("chưa có chữ ký")
        return {
            "user-agent": browser.UA,
            "accept": "application/json, text/plain, */*",
            "accept-language": "en-US,en;q=0.9",
            "lang": "en",
            "referer": referer,
            "timestamp": str(self._data["timestamp"]),
            "user-sign": str(self._data["user-sign"]),
            "anonymous-user-id": str(self._data["anonymous-user-id"]),
        }

    def get(self, url, retries=3, timeout=30):
        if not self._data:
            self.ensure()
        attempt = 0
        last = {}
        while attempt <= retries:
            attempt += 1
            req = urllib.request.Request(url, headers=self.headers())
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace") if exc.fp else ""
                if exc.code == 429:
                    time.sleep(3 * attempt)
                    continue
                if exc.code in (401, 403) and attempt == 1:
                    self.refresh()
                    continue
                raise TikTokError(f"HTTP {exc.code}: {body[:200]}") from exc
            except urllib.error.URLError as exc:
                time.sleep(2 * attempt)
                last = {"code": -1, "msg": str(exc)}
                continue
            try:
                data = json.loads(body)
            except ValueError:
                raise TikTokError(f"phản hồi không phải JSON: {body[:200]}")
            code = data.get("code")
            if code in (0, None):
                return data
            msg = str(data.get("msg", "")).lower()
            if (code == 40101 or "sign" in msg or "permission" in msg) and attempt == 1:
                self.refresh()
                continue
            if "too many" in msg:
                time.sleep(4 * attempt)
                last = data
                continue
            return data
        return last

    def api(self, path, params=None):
        url = API_HOST + "/creative_radar_api/v1/" + path.lstrip("/")
        if params:
            clean = {k: v for k, v in params.items() if v not in (None, "")}
            url += "?" + urllib.parse.urlencode(clean)
        return self.get(url)


# ----------------------------------------------------------------------- api
def list_ads(session, country="VN", period=7, order_by="ctr", offset=0, limit=MAX_LIMIT,
             industry=None, objective=None, ad_language=None, search=None):
    raw = session.api("top_ads/v2/list", {
        "period": period, "offset": offset, "limit": min(limit, MAX_LIMIT),
        "country_code": country, "order_by": order_by, "industry": industry,
        "objective": objective, "ad_language": ad_language, "search": search,
    })
    data = raw.get("data") or {}
    return data.get("materials") or [], data.get("pagination") or {}


def detail(session, material_id):
    return (session.api("top_ads/v2/detail", {"material_id": material_id}).get("data") or {})


def filters(session):
    return (session.api("top_ads/v2/filters").get("data") or {})


def industries(session):
    out = []
    for row in filters(session).get("industry") or []:
        out.append({"id": row.get("id"), "name": row.get("value"),
                    "parent_id": row.get("parent_id")})
    return out


# --------------------------------------------------------------------- rows
_TAG_RE = re.compile(r"[#@]\S+")
_URL_RE = re.compile(r"https?://\S+")
_EMOJI_RE = re.compile("["+"\U0001F300-\U0001FAFF\U00002600-\U000027BF"+"\uFE0F\u200d]+")


def clean_title(raw, limit=90):
    """Ad captions are long and hashtagged; keep the human-readable core."""
    text = _URL_RE.sub(" ", str(raw or ""))
    text = _TAG_RE.sub(" ", text)
    text = _EMOJI_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" -|·,")
    if len(text) > limit:
        cut = text[:limit]
        if " " in cut:
            cut = cut[:cut.rfind(" ")]
        text = cut + "…"
    return text


_SHOPEE_RE = re.compile(r"shopee\.[a-z.]+/(?:product/)?(\d{5,})/(\d{5,})")
_SHOPEE_SLUG_RE = re.compile(r"shopee\.[a-z.]+/[^\s\"']*?-i\.(\d{5,})\.(\d{5,})")
_SHOPEE_SHORT_RE = re.compile(r"shp\.ee/(\w+)")


def shopee_ref_from_url(url):
    """Pull (shop_id, item_id) out of any Shopee link used as an ad landing page."""
    if not url:
        return None
    for pattern in (_SHOPEE_RE, _SHOPEE_SLUG_RE):
        m = pattern.search(url)
        if m:
            return f"{m.group(1)}-{m.group(2)}"
    return None


_FAKE_BRANDS = {"", "not mention", "not mentioned", "unknown", "n/a", "na", "none",
                "no brand", "khong ro"}


def _brand_name(material):
    brand = norm_text(material.get("brand_name") or "")
    return "" if brand in _FAKE_BRANDS else str(material.get("brand_name") or "").strip()


def _product_key(material):
    """Stable identity for the product behind ad creatives.

    Two things used to break "same product across runs":
      * brand_name is empty on some creatives and filled on others -> the id
        flipped between runs, and every run looked like 100% new products.
      * a placeholder like "Not Mention" was taken as a real brand.

    So the key is the normalised title head ONLY: title comes from the ad
    creative and does not change between calls. Landing page is deliberately
    not part of the key -- it is fetched by a separate detail call that can
    fail or be skipped by the enrich limit, and a key that flips when that
    call fails would break history again. (The Shopee link is still kept in
    `_shopee_ref` and drives the cross-platform join.)
    """
    title = norm_text(clean_title(material.get("ad_title") or "", 200))
    head = " ".join(t for t in title.split() if len(t) > 2)[:48]
    if head:
        return f"p{short_hash(head, 14)}"
    return f"m{short_hash(str(material.get('id')), 14)}"


def to_rows(materials, country="", period=None, category=None):
    rows = []
    seen = {}
    for m in materials:
        title = clean_title(m.get("ad_title") or "")
        if not title:
            continue
        key = _product_key(m)
        vinfo = m.get("video_info") or {}
        vurl = vinfo.get("video_url") or {}
        video = ""
        for q in ("720p", "540p", "480p", "360p", "1080p"):
            if vurl.get(q):
                video = vurl[q]
                break
        if not video and vurl:
            video = list(vurl.values())[0]

        ref = shopee_ref_from_url(m.get("landing_page") or "")
        row = {
            "platform": "tiktok",
            "ext_id": key,
            "title": title,
            "shop": _brand_name(m),
            "price": None,
            "currency": "",
            "rating": None,
            "reviews": None,
            "sold": None,
            "rank": None,
            "category": category or (m.get("industry_key") or ""),
            "image": (m.get("cover_url") or vinfo.get("cover_url")
                      or (m.get("video_info") or {}).get("cover_url") or ""),
            "url": "",
            "landing_page": m.get("landing_page") or "",
            "video_url": video,
            "ads_count": 1,
            "ads_ctr": to_float(m.get("ctr")),
            "ads_likes": to_int(m.get("like")),
            "country": country,
            "tags": f"period:{period}" if period else "",
            "product_id": make_product_id("tiktok", key, title),
        }
        row = finalise(row)
        if ref:
            row["_shopee_ref"] = ref
        rows.append(row)
        seen[m.get("id")] = row
    return merge_duplicates(rows, "tiktok")


def enrich_materials(session, materials, limit=40, progress=None):
    """Fetch landing page / shares per ad. The list endpoint does not include it."""
    progress = progress or (lambda m: None)
    done = 0
    for m in materials:
        if done >= limit:
            break
        if m.get("landing_page"):
            continue
        mid = m.get("id")
        if not mid:
            continue
        try:
            data = detail(session, mid)
        except Exception:
            continue
        done += 1
        if not isinstance(data, dict):
            continue
        m["landing_page"] = data.get("landing_page") or ""
        for key in ("ctr", "like", "comment", "share"):
            if data.get(key) is not None and m.get(key) is None:
                m[key] = data.get(key)
        time.sleep(0.4)
    if done:
        progress(f"  chi tiết {done} ad (landing page)")
    return materials


def collect(countries=None, periods=None, orders=None, max_items=400, sleep=1.0,
            progress=None, session=None, enrich=True, enrich_limit=40):
    """Crawl Top Ads across country x period x order and merge into product rows."""
    progress = progress or (lambda m: None)
    session = session or Session()
    session.ensure()

    countries = countries or ["VN"]
    periods = periods or DEFAULT_PERIODS
    orders = orders or DEFAULT_ORDERS

    raw = []                  # (material, country, period)
    seen_materials = set()
    for country in countries:
        for period in periods:
            for order in orders:
                if max_items and len(seen_materials) >= max_items:
                    break
                try:
                    materials, _ = list_ads(session, country=country, period=period,
                                            order_by=order)
                except TikTokError as exc:
                    progress(f"  {country}/{period}/{order}: {exc}")
                    continue
                fresh = [m for m in materials if str(m.get("id")) not in seen_materials]
                for m in fresh:
                    seen_materials.add(str(m.get("id")))
                    raw.append((m, country, period))
                progress(f"  {country} {period}d {order}: {len(fresh)} ads")
                time.sleep(sleep)

    if enrich and raw:
        targets = [m for m, _c, _p in raw[:enrich_limit]]
        enrich_materials(session, targets, limit=enrich_limit, progress=progress)

    all_rows = []
    for material, country, period in raw:
        all_rows.extend(to_rows([material], country=country, period=period))

    rows = merge_duplicates(all_rows, "tiktok")
    rows.sort(key=lambda r: (-(r.get("ads_count") or 0), -(r.get("ads_ctr") or 0)))
    for i, row in enumerate(rows):
        row["rank"] = i + 1
    progress(f"  TikTok: {len(seen_materials)} ads -> {len(rows)} sản phẩm")
    return rows
