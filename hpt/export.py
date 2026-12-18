"""Output writers: CSV (Excel-friendly), JSON, and a Markdown digest."""

from __future__ import annotations

import csv
import json
import os

from .models import COLUMNS


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return " | ".join(str(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return value


def _ensure(path):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def write_csv(rows, path, columns=None):
    columns = columns or COLUMNS
    _ensure(path)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({c: _cell(row.get(c)) for c in columns})
    return path


def write_json(rows, path, pretty=True):
    _ensure(path)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=2 if pretty else None)
    return path


def write_text(text, path):
    _ensure(path)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def money(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M".replace(".0M", "M")
    if v >= 1_000:
        return f"{v / 1_000:.0f}K"
    return f"{v:.0f}"


def num(value):
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return ""
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M".replace(".0M", "M")
    if v >= 1000:
        return f"{v / 1000:.1f}K".replace(".0K", "K")
    return str(v)


def _clip(text, limit):
    text = str(text or "").replace("|", "/").replace("\n", " ")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def markdown_table(rows, columns):
    if not rows:
        return "_(chưa có dữ liệu)_"
    head = "| " + " | ".join(c[1] for c in columns) + " |"
    sep = "|" + "|".join("---" for _ in columns) + "|"
    lines = [head, sep]
    for i, row in enumerate(rows):
        cells = []
        for key, _label in columns:
            if key == "#":
                cells.append(str(i + 1))
            elif key == "_fmt_price":
                cells.append(money(row.get("price")))
            elif key == "_fmt_sold":
                cells.append(num(row.get("sold")))
            elif key == "_fmt_per_day":
                v = row.get("sold_per_day")
                cells.append("" if not v else (f"+{v:g}" if v > 0 else f"{v:g}"))
            elif key == "_fmt_delta":
                d = row.get("sold_delta")
                cells.append("" if d is None else (f"+{d}" if d > 0 else str(d)))
            elif key == "_fmt_score":
                cells.append(f"{row.get('score') or 0:.1f}")
            else:
                cells.append(_clip(row.get(key), 60))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)
