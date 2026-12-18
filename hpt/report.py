"""Digest builder: answers "what is hot, what is new, what is climbing"."""

from __future__ import annotations

from .export import markdown_table
from .util import hours_since

COLS_TOP = [("#", "#"), ("title", "Sản phẩm"), ("platform", "Nền tảng"),
            ("_fmt_price", "Giá"), ("_fmt_sold", "Đã bán"), ("_fmt_per_day", "+bán/ngày"),
            ("_fmt_score", "Điểm hot")]

COLS_SOLD = [("#", "#"), ("title", "Sản phẩm"), ("shop", "Shop"),
             ("_fmt_price", "Giá"), ("_fmt_sold", "Đã bán"), ("rating", "Sao"),
             ("_fmt_delta", "+bán")]

COLS_ADS = [("#", "#"), ("title", "Sản phẩm / mẫu quảng cáo"), ("shop", "Brand"),
            ("ads_count", "Số ad"), ("ads_ctr", "CTR %"), ("ads_likes", "Like"),
            ("landing_page", "Landing")]


def _sorted(rows, key, reverse=True, limit=None):
    out = sorted([r for r in rows if r.get("sold") is not None], key=lambda r: r.get(key) or 0,
                 reverse=reverse)
    return out[:limit] if limit else out


def build(store, days=7, limit=15):
    """Return (markdown, sections) for one digest."""
    rows = store.latest(hours=days * 24)
    shopee = [r for r in rows if r.get("platform") == "shopee"]
    tiktok = [r for r in rows if r.get("platform") == "tiktok"]

    top = sorted(rows, key=lambda r: -(r.get("score") or 0))[:limit]

    with_delta = [r for r in rows if r.get("sold_delta") not in (None, 0)]
    climbers = sorted(with_delta, key=lambda r: -(r.get("sold_delta") or 0))[:limit]

    # "new" = first sighting happened on the latest collection, not merely
    # within the window (otherwise the whole first day looks new)
    fresh = sorted([r for r in rows if r.get("is_new")], key=lambda r: -(r.get("score") or 0))[:limit]

    cross = [r for r in rows if "cross-platform" in str(r.get("tags") or "")][:limit]

    ads = sorted([r for r in tiktok if r.get("ads_count")],
                 key=lambda r: (-(r.get("ads_count") or 0), -(r.get("ads_ctr") or 0)))[:limit]
    best_sellers = _sorted(shopee, "sold", limit=limit)

    stats = store.stats()
    last = store.runs(3)

    md = []
    md.append(f"# Báo cáo sản phẩm hot ({days} ngày gần nhất)\n")
    md.append(f"- Tổng sản phẩm theo dõi: **{stats['products']}** "
              f"(Shopee {len(shopee)} · TikTok {len(tiktok)} trong kỳ)")
    md.append(f"- Số lần thu thập: **{stats['runs']}** · lần cuối: {stats.get('last_run') or '—'}")
    md.append("- Điểm hot: 0–100, xem `README-vi.md` để biết công thức\n")

    def section(title, note, rows_, cols):
        md.append(f"## {title}\n")
        if note:
            md.append(f"{note}\n")
        md.append(markdown_table(rows_, cols))
        md.append("")

    section("🔥 Top sản phẩm hot (mọi nền tảng)", None, top, COLS_TOP)
    section("📈 Tăng mạnh nhất (so với lần thu thập trước)",
            "Cần ít nhất 2 lần chạy cách nhau vài giờ mới có số liệu.", climbers, COLS_SOLD)
    section("🆕 Sản phẩm mới xuất hiện trong kỳ", None, fresh, COLS_TOP)
    section("🔗 Xuất hiện trên cả TikTok (đang chạy ads) và Shopee",
            "Ghép theo độ giống tên sản phẩm — là gợi ý, không phải khớp tuyệt đối.",
            cross, COLS_TOP)
    section("🛒 Shopee: bán chạy nhất (tổng đã bán)", None, best_sellers, COLS_SOLD)
    section("📱 TikTok: sản phẩm được đẩy quảng cáo mạnh nhất", None, ads, COLS_ADS)

    if last:
        md.append("## Lần thu thập gần đây\n")
        for run in last:
            md.append(f"- `{run['ts']}` · {run['source']} · {run['n_rows']} dòng · {run['params']}")
        md.append("")

    return "\n".join(md), {
        "top": top, "climbers": climbers, "new": fresh, "cross": cross,
        "shopee_best": best_sellers, "tiktok_ads": ads, "stats": stats,
    }


def briefing(store, hours=48, limit=10):
    """Short text used by the agent tool: what changed since the last run."""
    rows = store.latest(hours=hours)
    if not rows:
        return {"ok": True, "message": "chưa có dữ liệu trong khoảng này", "items": []}
    climbers = sorted([r for r in rows if (r.get("sold_delta") or 0) > 0],
                      key=lambda r: -(r.get("sold_delta") or 0))[:limit]
    top = sorted(rows, key=lambda r: -(r.get("score") or 0))[:limit]
    fresh = [r for r in rows if r.get("first_seen") and hours_since(r["first_seen"]) <= hours][:limit]
    return {
        "ok": True,
        "window_hours": hours,
        "count": len(rows),
        "top": [_brief(r) for r in top],
        "climbing": [_brief(r) for r in climbers],
        "new": [_brief(r) for r in fresh],
    }


def _brief(row):
    return {
        "product_id": row.get("product_id"),
        "platform": row.get("platform"),
        "title": row.get("title"),
        "shop": row.get("shop"),
        "price": row.get("price"),
        "sold": row.get("sold"),
        "sold_delta": row.get("sold_delta"),
        "ads_count": row.get("ads_count"),
        "score": row.get("score"),
        "url": row.get("url") or row.get("landing_page") or "",
    }
