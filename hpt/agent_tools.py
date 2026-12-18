"""Agent-facing layer: functions an LLM can call safely.

    from hpt.agent_tools import TOOLS, call
    call("hp_hot_now", {"hours": 24, "limit": 10})

Every call returns a JSON-serialisable dict; failures come back as
{"ok": false, "error": "..."} instead of raising, so an agent can react.
"""

from __future__ import annotations

import os

from . import report
from .models import link_cross_platform
from .store import Store

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hot.db")

TOOLS = [
    {
        "name": "hp_hot_now",
        "description": ("Sản phẩm hot nhất hiện tại (tổng hợp Shopee + TikTok) trong N giờ gần nhất, "
                        "xếp theo điểm hot 0-100. Dùng khi người dùng hỏi 'đang hot gì / bán chạy gì'."),
        "parameters": {
            "type": "object",
            "properties": {
                "hours": {"type": "integer", "default": 48, "description": "Khoảng thời gian (giờ)"},
                "limit": {"type": "integer", "default": 10},
                "platform": {"type": "string", "enum": ["shopee", "tiktok"], "description": "Bỏ trống = cả hai"},
            },
            "required": [],
        },
    },
    {
        "name": "hp_rising",
        "description": "Sản phẩm có số lượng bán tăng nhanh nhất giữa hai lần thu thập.",
        "parameters": {
            "type": "object",
            "properties": {
                "hours": {"type": "integer", "default": 24},
                "limit": {"type": "integer", "default": 10},
            },
            "required": [],
        },
    },
    {
        "name": "hp_new_products",
        "description": "Sản phẩm mới xuất hiện trong bảng theo dõi trong N giờ gần nhất.",
        "parameters": {
            "type": "object",
            "properties": {"hours": {"type": "integer", "default": 24}, "limit": {"type": "integer", "default": 10}},
            "required": [],
        },
    },
    {
        "name": "hp_product_history",
        "description": "Lịch sử giá / đã bán / điểm hot của một sản phẩm theo thời gian.",
        "parameters": {
            "type": "object",
            "properties": {"product_id": {"type": "string"}, "limit": {"type": "integer", "default": 30}},
            "required": ["product_id"],
        },
    },
    {
        "name": "hp_track_shopee",
        "description": ("Thu thập danh sách sản phẩm bán chạy Shopee theo từ khóa hoặc category, "
                        "lưu vào DB rồi trả về top. Cần chạy trên máy có mạng dân dụng; "
                        "lần đầu nên để headful=true để đăng nhập."),
        "parameters": {
            "type": "object",
            "properties": {
                "keywords": {"type": "array", "items": {"type": "string"}},
                "categories": {"type": "array", "items": {"type": "string"}},
                "headful": {"type": "boolean", "default": True},
                "pages": {"type": "integer", "default": 1},
                "limit": {"type": "integer", "default": 20},
            },
            "required": [],
        },
    },
    {
        "name": "hp_track_tiktok",
        "description": ("Thu thập Top Ads của TikTok Creative Center và gộp thành sản phẩm đang được "
                        "đẩy mạnh (số ad, CTR, like, video). Không cần đăng nhập."),
        "parameters": {
            "type": "object",
            "properties": {
                "countries": {"type": "array", "items": {"type": "string"}, "default": ["VN"]},
                "periods": {"type": "array", "items": {"type": "integer"}, "default": [7, 30]},
                "max_items": {"type": "integer", "default": 200},
                "limit": {"type": "integer", "default": 20},
            },
            "required": [],
        },
    },
    {
        "name": "hp_report",
        "description": "Báo cáo markdown tổng hợp: top hot, tăng mạnh, mới, trùng giữa 2 nền tảng.",
        "parameters": {
            "type": "object",
            "properties": {"days": {"type": "integer", "default": 7}, "limit": {"type": "integer", "default": 15}},
            "required": [],
        },
    },
]


def _brief(row):
    return {
        "product_id": row.get("product_id"), "platform": row.get("platform"),
        "title": row.get("title"), "shop": row.get("shop"), "price": row.get("price"),
        "sold": row.get("sold"), "sold_delta": row.get("sold_delta"),
        "ads_count": row.get("ads_count"), "score": row.get("score"),
        "url": row.get("url") or row.get("landing_page") or "",
    }


def call(name, args=None):
    args = args or {}
    store = Store(args.get("db") or DB)
    try:
        if name == "hp_hot_now":
            hours = int(args.get("hours", 48))
            limit = int(args.get("limit", 10))
            rows = store.latest(platform=args.get("platform"), hours=hours)
            rows.sort(key=lambda r: -(r.get("score") or 0))
            return {"ok": True, "hours": hours, "count": len(rows),
                    "items": [_brief(r) for r in rows[:limit]]}

        if name == "hp_rising":
            hours = int(args.get("hours", 24))
            limit = int(args.get("limit", 10))
            rows = [r for r in store.latest(hours=hours) if (r.get("sold_delta") or 0) > 0]
            rows.sort(key=lambda r: -(r.get("sold_delta") or 0))
            return {"ok": True, "hours": hours, "items": [_brief(r) for r in rows[:limit]]}

        if name == "hp_new_products":
            from .util import hours_since
            hours = int(args.get("hours", 24))
            limit = int(args.get("limit", 10))
            rows = [r for r in store.latest()
                    if r.get("first_seen") and hours_since(r["first_seen"]) <= hours]
            rows.sort(key=lambda r: -(r.get("score") or 0))
            return {"ok": True, "hours": hours, "items": [_brief(r) for r in rows[:limit]]}

        if name == "hp_product_history":
            rows = store.history(args["product_id"], limit=int(args.get("limit", 30)))
            return {"ok": bool(rows), "product_id": args["product_id"],
                    "points": [{"ts": r["ts"], "sold": r.get("sold"), "price": r.get("price"),
                                "score": r.get("score")} for r in rows]}

        if name == "hp_track_shopee":
            from .sources import shopee
            rows = shopee.collect(keywords=args.get("keywords") or [],
                                  categories=args.get("categories") or [],
                                  pages=int(args.get("pages", 1)),
                                  headful=bool(args.get("headful", True)),
                                  profile=args.get("profile"))
            run_id = store.start_run("shopee", args)
            stored = store.add_rows(run_id, rows)
            store.finish_run(run_id, len(stored))
            stored.sort(key=lambda r: -(r.get("sold") or 0))
            return {"ok": True, "collected": len(stored),
                    "items": [_brief(r) for r in stored[:int(args.get("limit", 20))]]}

        if name == "hp_track_tiktok":
            from .sources import tiktok_ads
            rows = tiktok_ads.collect(countries=args.get("countries") or ["VN"],
                                      periods=[int(p) for p in (args.get("periods") or [7, 30])],
                                      max_items=int(args.get("max_items", 200)))
            run_id = store.start_run("tiktok", args)
            stored = store.add_rows(run_id, rows)
            store.finish_run(run_id, len(stored))
            stored.sort(key=lambda r: -(r.get("score") or 0))
            return {"ok": True, "collected": len(stored),
                    "items": [_brief(r) for r in stored[:int(args.get("limit", 20))]]}

        if name == "hp_report":
            md, _ = report.build(store, days=int(args.get("days", 7)),
                                 limit=int(args.get("limit", 15)))
            return {"ok": True, "markdown": md}

        if name == "hp_link_now":
            rows = store.latest()
            hits = link_cross_platform(rows)
            return {"ok": True, "cross_platform": hits}

        return {"ok": False, "error": f"unknown tool: {name}"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        store.close()
