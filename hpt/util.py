"""Small shared helpers: text normalisation, time, tolerant JSON walking."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone

VN_TZ = timezone(timedelta(hours=7))


def now_iso(aware: bool = True) -> str:
    dt = datetime.now(VN_TZ) if aware else datetime.now()
    return dt.strftime("%Y-%m-%dT%H:%M:%S%z" if aware else "%Y-%m-%dT%H:%M:%S")


def now_day() -> str:
    return datetime.now(VN_TZ).strftime("%Y-%m-%d")


def parse_ts(value: str) -> datetime:
    """Parse the timestamps we write ourselves (ISO-8601, tz optional)."""
    txt = str(value or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(txt, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=VN_TZ)
        except ValueError:
            continue
    return datetime.now(VN_TZ)


def hours_since(value: str) -> float:
    return (datetime.now(VN_TZ) - parse_ts(value)).total_seconds() / 3600.0


def strip_accents(text: str) -> str:
    """Vietnamese-friendly accent removal: 'Áo Thun' -> 'ao thun', 'Đẹp' -> 'dep'."""
    if not text:
        return ""
    text = str(text).replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


_STOP = {
    "va", "voi", "cho", "cua", "cac", "nhung", "loai", "set", "combo", "hang",
    "chinh", "hang", "san", "pham", "moi", "free", "ship", "giam", "gia", "sale",
    "the", "loai", "size", "mau", "new", "hot", "top", "cao", "cap",
}


def norm_text(text: str) -> str:
    txt = strip_accents(str(text or "")).lower()
    txt = re.sub(r"[^a-z0-9]+", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def tokens(text: str) -> set:
    return {t for t in norm_text(text).split() if len(t) > 1 and t not in _STOP}


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def short_hash(text: str, size: int = 12) -> str:
    return hashlib.sha1(str(text).encode("utf-8")).hexdigest()[:size]


def to_int(value, default=None):
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def to_float(value, default=None):
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def money_short(value):
    """1200 -> '1.2K', 3200000 -> '3.2M' (used in markdown reports only)."""
    v = to_float(value)
    if v is None:
        return ""
    for cut, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if abs(v) >= cut:
            return f"{v / cut:.1f}".rstrip("0").rstrip(".") + suffix
    return f"{v:.0f}"


def walk_dicts(node, max_nodes=200000):
    """Yield every dict inside an arbitrary JSON payload (breadth-first, guarded)."""
    stack = [node]
    seen = 0
    while stack:
        cur = stack.pop()
        seen += 1
        if seen > max_nodes:
            return
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def load_json(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def first_key(d: dict, *names):
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return None
