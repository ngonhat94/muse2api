"""Unified product row used by every source.

A "row" is the smallest unit the tracker understands: one product, on one
platform, at one moment in time. Sources normalise their raw payloads into this
shape so the store, the scorer and the exporters never need platform knowledge.
"""

from __future__ import annotations

from .util import norm_text, short_hash, tokens

# Order matters: it is the CSV column order too.
COLUMNS = [
    "product_id", "platform", "title", "shop", "price", "currency", "rating",
    "reviews", "sold", "sold_delta", "rank", "country", "category",
    "ads_count", "ads_ctr", "ads_likes", "video_url", "landing_page",
    "image", "url", "score", "tags", "first_seen", "last_seen",
]

INT_FIELDS = ("reviews", "sold", "sold_delta", "rank", "ads_count")
FLOAT_FIELDS = ("price", "rating", "ads_ctr", "score", "ads_likes")


def new_row(**kw) -> dict:
    row = {c: None for c in COLUMNS}
    row.update({k: v for k, v in kw.items() if k in row})
    row["platform"] = row.get("platform") or ""
    row["title"] = (row.get("title") or "").strip()
    row["tags"] = row.get("tags") or ""
    return row


def make_product_id(platform: str, ext_id, title: str) -> str:
    """Stable id: real platform id when we have one, else a hash of the title.

    The hash fallback keeps rows from TikTok ads (which have no product id)
    stable across runs, which is what makes delta tracking possible there.
    """
    platform = (platform or "").lower()
    if ext_id not in (None, "", 0, "0"):
        return f"{platform}:{ext_id}"
    return f"{platform}:t{short_hash(norm_text(title), 14)}"


def finalise(row: dict) -> dict:
    """Cast numbers, drop empty strings, derive the id and the title key."""
    for key in INT_FIELDS:
        if row.get(key) in ("", "None"):
            row[key] = None
        elif row.get(key) is not None:
            try:
                row[key] = int(float(row[key]))
            except (TypeError, ValueError):
                row[key] = None
    for key in FLOAT_FIELDS:
        if row.get(key) in ("", "None"):
            row[key] = None
        elif row.get(key) is not None:
            try:
                row[key] = float(row[key])
            except (TypeError, ValueError):
                row[key] = None
    for key, value in list(row.items()):
        if isinstance(value, str):
            row[key] = value.strip()
    row["product_id"] = row.get("product_id") or make_product_id(
        row.get("platform", ""), None, row.get("title", ""))
    row["title_key"] = norm_text(row.get("title", ""))
    row["_tokens"] = tokens(row.get("title", ""))
    return row


def merge_duplicates(rows, platform: str):
    """Union rows that are literally the same product seen in several queries.

    Happens a lot: the same Shopee item shows up under two keywords, the same
    TikTok ad under five industries. Keep the best number of each field and add
    the ad counters together.
    """
    merged = {}
    for row in rows:
        key = row.get("product_id")
        if not key:
            continue
        cur = merged.get(key)
        if not cur:
            merged[key] = dict(row)
            continue
        if platform == 'shopee' and len(row.get('description') or '') > len(cur.get('description') or ''):
            cur['description'] = row['description']
        if platform == 'shopee' and len(row.get('gallery') or []) > len(cur.get('gallery') or []):
            cur['gallery'] = row['gallery']
        for field in ("sold", "reviews"):
            a, b = cur.get(field), row.get(field)
            if a is None:
                cur[field] = b
            elif b is not None:
                cur[field] = max(a, b)
        for field in ("rating", "ads_ctr", "ads_likes", "price"):
            a, b = cur.get(field), row.get(field)
            if a is None:
                cur[field] = b
            elif b is not None and field in ("rating", "ads_ctr", "ads_likes"):
                cur[field] = max(a, b)
        if not cur.get("rank") or (row.get("rank") and row["rank"] < cur["rank"]):
            cur["rank"] = row.get("rank") or cur.get("rank")
        if platform == "tiktok":
            # each row is one creative, so surfaces are additive: this is the
            # number of ads currently pushing the product
            cur["ads_count"] = (cur.get("ads_count") or 1) + (row.get("ads_count") or 1)
        else:
            a, b = cur.get("ads_count"), row.get("ads_count")
            cur["ads_count"] = max(a or 0, b or 0) or None
        for field in ("image", "url", "landing_page", "video_url", "category"):
            if not cur.get(field) and row.get(field):
                cur[field] = row[field]
    return list(merged.values())


def link_cross_platform(rows, threshold: float = 0.55, min_shared: int = 2):
    """Flag products that look like the same item on TikTok and Shopee.

    Pure title similarity (Jaccard on accent-stripped tokens). Cheap, offline,
    and good enough for "is this the same product" on shop titles -- it is a
    hint for a human, never a hard join, so the tag wording says "match".
    """
    shopee = [r for r in rows if r.get("platform") == "shopee"]
    tiktok = [r for r in rows if r.get("platform") == "tiktok"]
    hits = 0

    # stage 1: hard match -- the ad's landing page *is* a Shopee product URL
    by_ref = {r.get("ext_id"): r for r in shopee}
    for tt in list(tiktok):
        ref = tt.get("_shopee_ref")
        if ref and ref in by_ref:
            sp = by_ref[ref]
            hits += 1
            sp["tags"] = _add_tags(sp.get("tags"), "cross-platform")
            tt["tags"] = _add_tags(tt.get("tags"), "cross-platform")
            sp["tags"] = _add_tags(sp.get("tags"), f"match:{tt['product_id']}")
            tt["tags"] = _add_tags(tt.get("tags"), f"match:{sp['product_id']}")
            tiktok.remove(tt)

    # stage 2: soft match -- same product name on both sides
    shopee = [r for r in shopee if r.get("_tokens")]
    tiktok = [r for r in tiktok if r.get("_tokens")]
    for sp in shopee:
        best, best_score = None, 0.0
        for tt in tiktok:
            shared = len(sp["_tokens"] & tt["_tokens"])
            if shared < min_shared:
                continue
            score = 0.0
            union = len(sp["_tokens"] | tt["_tokens"]) or 1
            score = shared / union
            if score > best_score:
                best, best_score = tt, score
        if best and best_score >= threshold:
            hits += 1
            sp["tags"] = _add_tags(sp.get("tags"), "cross-platform")
            best["tags"] = _add_tags(best.get("tags"), "cross-platform")
            sp["tags"] = _add_tags(sp.get("tags"), f"match:{best['product_id']}")
            best["tags"] = _add_tags(best.get("tags"), f"match:{sp['product_id']}")
    return hits


def _add_tags(existing, tag):
    parts = [p for p in str(existing or "").split("|") if p]
    if tag not in parts:
        parts.append(tag)
    return "|".join(parts)
