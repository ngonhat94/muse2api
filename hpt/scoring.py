"""Hot-score: turn raw counters into one 0-100 number you can sort by.

Two formulas, because the two platforms expose different things:

Shopee  -> real sold counters, so momentum is measurable.
    popularity  40 pts : log10(total sold) scaled, 1M sold == full marks
    momentum    30 pts : log10(sold gained per day) scaled, 1000/day == full
    quality     15 pts : rating 3.0 -> 0, 5.0 -> full
    rank        15 pts : position in the best-seller list we captured

TikTok  -> Creative Center publishes ad performance, no sales, so we score how
           hard a product is being PUSHED and how well the ad lands.
    ctr         40 pts : CTR % scaled, 3% == full
    likes       25 pts : engagement
    ad density  20 pts : same product advertised by many creatives == demand
    completeness 15 pts: has video (10) / has landing page (5)

Both are clamped to 0..100 and never depend on other rows, so a single row is
scoreable in isolation -- that keeps the store simple and testable.
"""

from __future__ import annotations

import math


def _clamp(value, lo=0.0, hi=1.0):
    return max(lo, min(hi, value))


def _log_scale(value, ceiling, floor=10):
    """log10(value)/log10(ceiling), clamped; value<=0 -> 0."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v <= 0:
        return 0.0
    return _clamp(math.log10(v + floor) / math.log10(ceiling))


def score_row(row: dict, gap_hours=None, platform=None) -> float:
    platform = platform or row.get("platform") or ""
    if platform == "shopee":
        return _score_shopee(row, gap_hours)
    return _score_tiktok(row)


def _score_shopee(row, gap_hours):
    sold = row.get("sold") or 0
    popularity = _log_scale(sold, ceiling=1_000_000, floor=1) * 40

    momentum = 0.0
    delta = row.get("sold_delta")
    if delta is not None and delta > 0 and gap_hours:
        days = max((gap_hours or 24.0) / 24.0, 1 / 24.0)
        per_day = delta / days
        momentum = _log_scale(per_day, ceiling=1000, floor=1) * 30

    rating = row.get("rating")
    quality = _clamp((float(rating) - 3.0) / 2.0) * 15 if rating else 0.0

    rank = row.get("rank")
    rank_pts = _clamp(1.0 - (int(rank) - 1) / 100.0) * 15 if rank else 0.0

    total = popularity + momentum + quality + rank_pts
    return round(_clamp(total, 0, 100), 1)


def _score_tiktok(row):
    ctr = row.get("ads_ctr") or 0
    ctr_pts = _clamp(float(ctr) / 3.0) * 40

    likes = row.get("ads_likes") or 0
    like_pts = _log_scale(likes, ceiling=100_000, floor=1) * 25

    ads = row.get("ads_count") or 1
    density = _clamp(math.log2(int(ads) + 1) / 3.0) * 20

    completeness = (10 if row.get("video_url") else 0) + (5 if row.get("landing_page") else 0)

    total = ctr_pts + like_pts + density + completeness
    return round(_clamp(total, 0, 100), 1)


def explain(row: dict, gap_hours=None) -> dict:
    """Same maths, itemised -- used by `run.py why <product_id>`."""
    platform = row.get("platform")
    out = {"platform": platform}
    if platform == "shopee":
        delta = row.get("sold_delta") or 0
        days = max((gap_hours or 24.0) / 24.0, 1 / 24.0)
        out.update({
            "popularity": round(_log_scale(row.get("sold") or 0, 1_000_000, 1) * 40, 1),
            "momentum": round(_log_scale((delta / days) if delta > 0 else 0, 1000, 1) * 30, 1),
            "quality": round(_clamp(((float(row.get("rating") or 3) - 3) / 2)) * 15, 1),
            "rank": round(_clamp(1 - (int(row["rank"]) - 1) / 100) * 15, 1) if row.get("rank") else 0,
            "sold": row.get("sold"),
            "sold_per_day": round(delta / days, 1) if delta else 0,
        })
    else:
        out.update({
            "ctr": round(_clamp((row.get("ads_ctr") or 0) / 3) * 40, 1),
            "likes": round(_log_scale(row.get("ads_likes") or 0, 100_000, 1) * 25, 1),
            "ad_density": round(_clamp(math.log2((row.get("ads_count") or 1) + 1) / 3) * 20, 1),
            "completeness": (10 if row.get("video_url") else 0) + (5 if row.get("landing_page") else 0),
        })
    out["score"] = score_row(row, gap_hours)
    return out
