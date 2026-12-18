"""Command line interface.

    python run.py track --keywords "ao thun,giay sneaker" --headful
    python run.py report --days 7 --out bao-cao.md --csv bao-cao.csv
    python run.py rising --hours 24
    python run.py top --metric delta
    python run.py why shopee:325696535-54815938358
    python run.py doctor
    python run.py mcp
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import browser, report, scoring
from .export import write_csv, write_json, write_text
from .models import COLUMNS, link_cross_platform
from .store import Store, to_csv_rows
from .util import hours_since


def _progress(msg):
    sys.stderr.write(str(msg) + "\n")
    sys.stderr.flush()


def _split(value):
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _stamp():
    return time.strftime("%Y%m%d-%H%M")


# ------------------------------------------------------------------- track
def cmd_track(args):
    sources = [s.lower() for s in _split(args.sources)] or ["shopee", "tiktok"]
    store = Store(args.db)
    collected = {}

    if "tiktok" in sources:
        _progress("TikTok · Creative Center: lấy chữ ký và danh sách Top Ads...")
        from .sources import tiktok_ads
        try:
            rows = tiktok_ads.collect(
                countries=_split(args.countries) or ["VN"],
                periods=[int(p) for p in _split(args.periods)] or [7, 30],
                orders=_split(args.orders) or ["ctr", "for_you"],
                max_items=args.max_items or 400,
                sleep=args.sleep,
                progress=_progress,
            )
            collected["tiktok"] = rows
        except Exception as exc:
            _progress(f"TikTok lỗi: {exc}")

    if "shopee" in sources:
        _progress("Shopee: mở trình duyệt và đọc dữ liệu trang tự tải...")
        from .sources import shopee
        raw = None
        if args.from_json:
            _progress(f"  đọc {args.from_json}")
            rows = shopee.parse_json_file(args.from_json)
            collected["shopee"] = rows
        elif args.from_html:
            _progress(f"  đọc {args.from_html}")
            rows = shopee.parse_html_file(args.from_html)
            collected["shopee"] = rows
        else:
            try:
                rows = shopee.collect(
                    keywords=_split(args.keywords),
                    categories=_split(args.categories),
                    pages=args.pages,
                    headful=not args.headless,
                    profile=args.profile,
                    browser_name=args.browser,
                    max_scroll=args.max_scroll,
                    debug_dir=args.debug_dir,
                    progress=_progress,
                )
                collected["shopee"] = rows
            except Exception as exc:
                _progress(f"Shopee lỗi: {exc}")

    if not collected or not any(collected.values()):
        _progress("Không lấy được dữ liệu từ nguồn nào.")
        return 1

    all_rows = [r for rows in collected.values() for r in rows]
    if len(collected) > 1:
        hits = link_cross_platform(all_rows)
        if hits:
            _progress(f"  ghép được {hits} sản phẩm xuất hiện trên cả hai nền tảng")

    stored = []
    for source, rows in collected.items():
        run_id = store.start_run(source, {
            "keywords": _split(args.keywords), "countries": _split(args.countries),
            "categories": _split(args.categories), "pages": args.pages,
        })
        enriched = store.add_rows(run_id, rows)
        store.finish_run(run_id, len(enriched))
        stored.extend(enriched)
        _progress(f"  {source}: lưu {len(enriched)} dòng")

    for row in stored:
        if row.get("_is_new"):
            row["tags"] = "|".join(p for p in [str(row.get("tags") or ""), "new"] if p)

    out = args.out or f"hot-{_stamp()}.csv"
    write_csv(to_csv_rows(stored), out)
    if args.json:
        write_json(to_csv_rows(stored), args.json)
    _progress(f"Đã ghi {out}")

    stats = store.stats()
    print(json.dumps({
        "ok": True,
        "rows": len(stored),
        "by_source": {k: len(v) for k, v in collected.items()},
        "cross_platform": sum(1 for r in stored if "cross-platform" in str(r.get("tags") or "")),
        "new": sum(1 for r in stored if r.get("_is_new")),
        "csv": out,
        "db": stats["db"],
        "runs_total": stats["runs"],
    }, ensure_ascii=False, indent=2))
    store.close()
    return 0


# ------------------------------------------------------------------ report
def cmd_report(args):
    store = Store(args.db)
    md, sections = report.build(store, days=args.days, limit=args.limit)
    md_path = args.out or f"bao-cao-{_stamp()}.md"
    write_text(md, md_path)
    out = {"ok": True, "markdown": md_path,
           "rows": len(store.latest(hours=args.days * 24))}
    if args.csv:
        write_csv(to_csv_rows(sections["top"]), args.csv)
        out["csv"] = args.csv
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print()
    print(md)
    store.close()
    return 0


def cmd_rising(args):
    store = Store(args.db)
    rows = store.latest(platform=args.platform, hours=args.hours)
    movers = sorted([r for r in rows if (r.get("sold_delta") or 0) > 0],
                    key=lambda r: -(r.get("sold_delta") or 0))[:args.limit]
    if args.out:
        write_csv(to_csv_rows(movers), args.out)
    payload = [{
        "product_id": r["product_id"], "platform": r["platform"], "title": r["title"],
        "sold": r.get("sold"), "sold_delta": r.get("sold_delta"), "score": r.get("score"),
        "url": r.get("url") or r.get("landing_page") or "",
    } for r in movers]
    print(json.dumps({"ok": True, "window_hours": args.hours, "items": payload},
                     ensure_ascii=False, indent=2))
    store.close()
    return 0


def cmd_top(args):
    store = Store(args.db)
    rows = store.latest(platform=args.platform, hours=args.hours)
    metric = args.metric
    key = {"score": "score", "sold": "sold", "delta": "sold_delta",
           "ads": "ads_count", "ctr": "ads_ctr"}.get(metric, "score")
    rows = [r for r in rows if r.get(key) is not None]
    rows.sort(key=lambda r: -(r.get(key) or 0))
    rows = rows[:args.limit]
    if args.out:
        write_csv(to_csv_rows(rows), args.out)
    for r in rows:
        print(f"{(r.get(key) or 0):>10}  [{r['platform']:<6}] {r['title'][:60]}")
    store.close()
    return 0


def cmd_history(args):
    store = Store(args.db)
    rows = store.history(args.product_id, limit=args.limit)
    if not rows:
        print(json.dumps({"ok": False, "error": "không có lịch sử cho " + args.product_id},
                         ensure_ascii=False))
        return 1
    prev = None
    print(f"{'thời điểm':<22}{'đã bán':>10}{'delta':>8}{'giá':>10}{'điểm':>7}")
    for r in reversed(rows):
        delta = (r.get("sold") - prev) if (prev is not None and r.get("sold") is not None) else None
        print(f"{r['ts']:<22}{str(r.get('sold') or ''):>10}{str(delta if delta is not None else ''):>8}"
              f"{str(r.get('price') or ''):>10}{str(r.get('score') or ''):>7}")
        prev = r.get("sold")
    store.close()
    return 0


def cmd_why(args):
    store = Store(args.db)
    rows = store.latest()
    row = next((r for r in rows if r["product_id"] == args.product_id), None)
    if not row:
        print(json.dumps({"ok": False, "error": "không thấy sản phẩm trong lần chụp gần nhất"},
                         ensure_ascii=False, indent=2))
        return 1
    gap = None
    hist = store.history(args.product_id, limit=2)
    if len(hist) >= 2:
        gap = hours_since(hist[1]["ts"])
    print(json.dumps({"product_id": args.product_id,
                      "parts": scoring.explain(row, gap)}, ensure_ascii=False, indent=2))
    store.close()
    return 0


def cmd_filters(args):
    from .sources import tiktok_ads
    session = tiktok_ads.Session()
    session.ensure()
    data = tiktok_ads.filters(session)
    if args.json:
        write_json(data, args.json)
    for key in ("industry", "country", "objective", "period"):
        rows = data.get(key) or []
        print(f"\n[{key}] {len(rows)} mục")
        for row in rows[:args.limit]:
            print(f"  {row.get('id')!s:<14} {row.get('value') or row.get('name')}")
    return 0


# ------------------------------------------------------------------ doctor
def cmd_doctor(args):
    info = {"python": sys.version.split()[0]}
    try:
        import playwright  # noqa: F401
        info["playwright"] = "ok"
    except Exception:
        info["playwright"] = "thiếu (pip install playwright)"
    exe = browser.find_browser()
    info["browser"] = exe or "không tìm thấy (dùng --browser chrome)"
    store = Store(args.db)
    info.update(store.stats())
    runs = store.runs(3)
    info["recent_runs"] = [{"ts": r["ts"], "source": r["source"], "rows": r["n_rows"]} for r in runs]
    from .sources import tiktok_ads
    if os.path.exists(tiktok_ads.CACHE):
        info["cc_session"] = "có"
    info["hint"] = ("Shopee cần mạng dân dụng + đăng nhập 1 lần (--headful --profile .browser-profile). "
                    "TikTok Creative Center không cần đăng nhập.")
    print(json.dumps(info, ensure_ascii=False, indent=2))
    store.close()
    return 0


def cmd_init(args):
    store = Store(args.db)
    print(json.dumps({"ok": True, "db": store.stats()}, ensure_ascii=False, indent=2))
    store.close()
    return 0


def cmd_mcp(args):
    from .mcp_server import main
    return main()


# -------------------------------------------------------------------- build
def build_parser():
    p = argparse.ArgumentParser(prog="hot-tracker",
                                description="Theo dõi sản phẩm bán chạy / hot trên Shopee và TikTok")
    p.add_argument("--db", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hot.db"))
    sub = p.add_subparsers(dest="cmd")

    t = sub.add_parser("track", help="thu thập dữ liệu mới và lưu vào DB")
    t.add_argument("--sources", default="shopee,tiktok")
    t.add_argument("--keywords", default="")
    t.add_argument("--categories", default="")
    t.add_argument("--countries", default="VN")
    t.add_argument("--periods", default="7,30")
    t.add_argument("--orders", default="ctr,for_you")
    t.add_argument("--max-items", type=int, default=400)
    t.add_argument("--pages", type=int, default=1)
    t.add_argument("--max-scroll", type=int, default=6)
    t.add_argument("--headless", action="store_true", help="chạy ẩn (mặc định là hiện cửa sổ)")
    t.add_argument("--profile", default=None)
    t.add_argument("--browser", default="auto", choices=["auto", "chromium", "chrome", "msedge"])
    t.add_argument("--from-json", default=None, help="phân tích lại file capture đã lưu")
    t.add_argument("--from-html", default=None, help="phân tích lại trang HTML đã lưu")
    t.add_argument("--debug-dir", default=None)
    t.add_argument("--sleep", type=float, default=1.0)
    t.add_argument("--out", default=None)
    t.add_argument("--json", default=None)
    t.set_defaults(func=cmd_track)

    r = sub.add_parser("report", help="báo cáo markdown")
    r.add_argument("--days", type=int, default=7)
    r.add_argument("--limit", type=int, default=15)
    r.add_argument("--out", default=None)
    r.add_argument("--csv", default=None)
    r.set_defaults(func=cmd_report)

    g = sub.add_parser("rising", help="sản phẩm đang tăng bán nhanh")
    g.add_argument("--hours", type=int, default=24)
    g.add_argument("--platform", default=None)
    g.add_argument("--limit", type=int, default=20)
    g.add_argument("--out", default=None)
    g.set_defaults(func=cmd_rising)

    tp = sub.add_parser("top", help="bảng xếp hạng theo chỉ số")
    tp.add_argument("--metric", default="score", choices=["score", "sold", "delta", "ads", "ctr"])
    tp.add_argument("--platform", default=None)
    tp.add_argument("--hours", type=int, default=None)
    tp.add_argument("--limit", type=int, default=20)
    tp.add_argument("--out", default=None)
    tp.set_defaults(func=cmd_top)

    h = sub.add_parser("history", help="lịch sử của một sản phẩm")
    h.add_argument("product_id")
    h.add_argument("--limit", type=int, default=50)
    h.set_defaults(func=cmd_history)

    w = sub.add_parser("why", help="giải thích điểm hot của một sản phẩm")
    w.add_argument("product_id")
    w.set_defaults(func=cmd_why)

    f = sub.add_parser("filters", help="danh mục ngành / quốc gia của Creative Center")
    f.add_argument("--json", default=None)
    f.add_argument("--limit", type=int, default=40)
    f.set_defaults(func=cmd_filters)

    sub.add_parser("doctor", help="kiểm tra môi trường").set_defaults(func=cmd_doctor)
    sub.add_parser("init", help="tạo DB").set_defaults(func=cmd_init)
    sub.add_parser("mcp", help="chạy MCP server (stdio)").set_defaults(func=cmd_mcp)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        parser.print_help()
        return 0
    return args.func(args) or 0
