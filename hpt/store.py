"""SQLite snapshot store: every run is kept, so "what got hot" is a diff.

Tables
    runs       one row per collection run (source + params + row count)
    products   slowly changing product identity (title, shop, url, image)
    snapshots  one row per product per run: counters + score + sold delta

Design notes
    * sold delta is computed at write time against the previous snapshot of the
      same product_id, and the gap in hours is stored implicitly (prev ts), so
      the scorer can turn a delta into "per day" without guessing.
    * nothing is overwritten: history is the whole point of the tool.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid

from . import scoring
from .models import COLUMNS
from .util import hours_since, now_iso, now_day

MIN_GAP_HOURS = 1.0

DEFAULT_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hot.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
    run_id   TEXT PRIMARY KEY,
    ts       TEXT NOT NULL,
    day      TEXT NOT NULL,
    source   TEXT,
    params   TEXT,
    n_rows   INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS products(
    product_id TEXT PRIMARY KEY,
    platform   TEXT,
    title      TEXT,
    shop       TEXT,
    currency   TEXT,
    country    TEXT,
    category   TEXT,
    image      TEXT,
    url        TEXT,
    first_seen TEXT,
    last_seen  TEXT
);
CREATE TABLE IF NOT EXISTS snapshots(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT,
    product_id TEXT,
    ts         TEXT,
    sold       INTEGER,
    price      REAL,
    rating     REAL,
    reviews    INTEGER,
    rank       INTEGER,
    ads_count  INTEGER,
    ads_ctr    REAL,
    score      REAL,
    sold_delta INTEGER,
    sold_per_day REAL,
    is_new     INTEGER DEFAULT 0
);
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_snap_product ON snapshots(product_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_snap_run ON snapshots(run_id);
"""


class Store:
    def __init__(self, path: str = DEFAULT_DB):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.executescript(INDEXES)
        self.conn.commit()

    SNAP_COLUMNS = {
        "run_id": "TEXT", "ts": "TEXT", "sold": "INTEGER", "price": "REAL",
        "rating": "REAL", "reviews": "INTEGER", "rank": "INTEGER",
        "ads_count": "INTEGER", "ads_ctr": "REAL", "score": "REAL",
        "sold_delta": "INTEGER", "sold_per_day": "REAL", "is_new": "INTEGER DEFAULT 0",
        "data": "TEXT",
    }
    PRODUCT_COLUMNS = {
        "platform": "TEXT", "title": "TEXT", "shop": "TEXT", "currency": "TEXT",
        "country": "TEXT", "category": "TEXT", "image": "TEXT", "url": "TEXT",
        "first_seen": "TEXT", "last_seen": "TEXT",
    }

    def _migrate(self):
        """Bring an older DB file up to the current shape instead of crashing."""
        for table, wanted in (("snapshots", self.SNAP_COLUMNS),
                              ("products", self.PRODUCT_COLUMNS)):
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in wanted.items():
                if name not in cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    # ------------------------------------------------------------------ runs
    def start_run(self, source: str, params: dict | None = None) -> str:
        run_id = uuid.uuid4().hex[:16]
        self.conn.execute(
            "INSERT INTO runs(run_id, ts, day, source, params, n_rows) VALUES(?,?,?,?,?,0)",
            (run_id, now_iso(), now_day(), source, json.dumps(params or {}, ensure_ascii=False)))
        self.conn.commit()
        return run_id

    def finish_run(self, run_id: str, n_rows: int):
        self.conn.execute("UPDATE runs SET n_rows=? WHERE run_id=?", (n_rows, run_id))
        self.conn.commit()

    # ----------------------------------------------------------------- write
    def _previous(self, product_id: str, run_id: str):
        return self.conn.execute(
            "SELECT ts, sold, score FROM snapshots WHERE product_id=? AND run_id!=?"
            " ORDER BY id DESC LIMIT 1", (product_id, run_id)).fetchone()

    def add_rows(self, run_id: str, rows: list, gap_hint_hours=None) -> list:
        """Write rows for one run; return them enriched with delta/score/seen."""
        ts = now_iso()
        out = []
        for row in rows:
            pid = row.get("product_id")
            if not pid:
                continue
            prev = self._previous(pid, run_id)
            gap_hours = None
            if prev is not None:
                gap_hours = max(hours_since(prev["ts"]), 1 / 60.0)
                if row.get("sold") is not None and prev["sold"] is not None:
                    row["sold_delta"] = int(row["sold"]) - int(prev["sold"])
                row["_prev_score"] = prev["score"]
                row["_is_new"] = False
                first_seen = self.conn.execute(
                    "SELECT first_seen FROM products WHERE product_id=?", (pid,)).fetchone()
                row["first_seen"] = first_seen["first_seen"] if first_seen else ts
            else:
                row["_is_new"] = True
                row["first_seen"] = ts
                if row.get("sold_delta") is None:
                    row["sold_delta"] = 0 if row.get("sold") is not None else None

            row["last_seen"] = ts
            row["score"] = scoring.score_row(
                row, gap_hours if (gap_hours and gap_hours >= MIN_GAP_HOURS) else None)
            # A run minutes after the previous one says nothing about per-day
            # velocity; below one hour we keep the raw delta and let the scorer
            # ignore momentum instead of extrapolating nonsense.
            if row.get("sold_delta") not in (None, 0):
                if gap_hours and gap_hours >= MIN_GAP_HOURS:
                    row["sold_per_day"] = round(row["sold_delta"] / (gap_hours / 24.0), 1)
                else:
                    row["sold_per_day"] = float(row["sold_delta"])
            else:
                row["sold_per_day"] = 0.0
            row["gap_hours"] = gap_hours
            if row.get("_is_new") and "new" not in str(row.get("tags") or ""):
                row["tags"] = "|".join(p for p in [str(row.get("tags") or ""), "new"] if p)

            self.conn.execute(
                "INSERT OR REPLACE INTO products(product_id, platform, title, shop, currency,"
                " country, category, image, url, first_seen, last_seen)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pid, row.get("platform"), row.get("title"), row.get("shop"),
                 row.get("currency"), row.get("country"), row.get("category"),
                 row.get("image"), row.get("url"), row.get("first_seen"), ts))
            snapshot = {c: row.get(c) for c in COLUMNS}
            if row.get('gallery'):
                snapshot['gallery'] = row['gallery']
            payload = json.dumps(snapshot, ensure_ascii=False,
                                 default=str)
            self.conn.execute(
                "INSERT INTO snapshots(run_id, product_id, ts, sold, price, rating, reviews,"
                " rank, ads_count, ads_ctr, score, sold_delta, sold_per_day, is_new, data)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, pid, ts, row.get("sold"), row.get("price"), row.get("rating"),
                 row.get("reviews"), row.get("rank"), row.get("ads_count"),
                 row.get("ads_ctr"), row.get("score"), row.get("sold_delta"),
                 row.get("sold_per_day"), 1 if row.get("_is_new") else 0, payload))
            out.append(row)
        self.conn.commit()
        return out

    # ------------------------------------------------------------------ read
    def latest(self, platform=None, hours=None, run_id=None) -> list:
        sql = """
        SELECT p.*, s.ts as snap_ts, s.sold, s.price, s.rating, s.reviews, s.rank,
               s.ads_count, s.ads_ctr, s.score, s.sold_delta, s.sold_per_day,
               s.is_new, s.data as snap_data, r.run_id, r.source
        FROM products p
        JOIN snapshots s ON s.product_id = p.product_id
        JOIN (
            SELECT product_id, MAX(id) AS max_id FROM snapshots GROUP BY product_id
        ) last ON last.max_id = s.id
        LEFT JOIN runs r ON r.run_id = s.run_id
        WHERE 1=1
        """
        args = []
        if platform:
            sql += " AND p.platform = ?"
            args.append(platform)
        if run_id:
            sql += " AND s.run_id = ?"
            args.append(run_id)
        if hours:
            sql += " AND s.ts >= datetime('now', ?) "
            args.append(f"-{int(hours)} hours")
            # timestamps carry an offset, so compare in python too
        rows = [dict(r) for r in self.conn.execute(sql, args)]
        for r in rows:
            raw = r.pop("snap_data", None)
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            for key, value in payload.items():
                if value not in (None, "") and key not in ("product_id", "platform"):
                    r[key] = value
        if hours:
            from .util import parse_ts
            cutoff = None
            rows = [r for r in rows if hours_since(r["snap_ts"]) <= float(hours)]
        return rows

    def history(self, product_id: str, limit=200) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT s.*, r.source FROM snapshots s LEFT JOIN runs r ON r.run_id=s.run_id"
            " WHERE s.product_id=? ORDER BY s.id DESC LIMIT ?", (product_id, limit))]

    def runs(self, limit=20) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM runs ORDER BY ts DESC LIMIT ?", (limit,))]

    def stats(self) -> dict:
        one = lambda sql: self.conn.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "products": one("SELECT COUNT(*) FROM products"),
            "snapshots": one("SELECT COUNT(*) FROM snapshots"),
            "runs": one("SELECT COUNT(*) FROM runs"),
            "last_run": one("SELECT MAX(ts) FROM runs"),
            "db": self.path,
        }

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


def to_csv_rows(rows: list) -> list:
    """Strip internal keys before export."""
    clean = []
    for r in rows:
        clean.append({c: r.get(c) for c in COLUMNS})
    return clean
