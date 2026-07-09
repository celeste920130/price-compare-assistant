"""
SQLite 資料庫操作
比價以「型號 + variant_key」雙欄分組，確保同規格才配對
"""

import csv
import io
import os
import re
import sqlite3
from contextlib import contextmanager

DB_PATH = os.getenv("DB_PATH", "price_compare.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS extractions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at          DATETIME DEFAULT CURRENT_TIMESTAMP,
    platform            TEXT NOT NULL DEFAULT 'unknown',
    brand               TEXT DEFAULT '',
    model_id            TEXT DEFAULT '',
    model_id_normalized TEXT DEFAULT '',
    variant             TEXT DEFAULT '',
    variant_key         TEXT DEFAULT '',
    full_title          TEXT DEFAULT '',
    price               REAL,
    currency            TEXT DEFAULT 'TWD',
    specs               TEXT DEFAULT '',
    is_official         INTEGER DEFAULT 0,
    confidence          REAL DEFAULT 0,
    notes               TEXT DEFAULT '',
    source_file         TEXT DEFAULT '',
    parse_error         INTEGER DEFAULT 0
)
"""

_EDITABLE_FIELDS = {
    "platform", "brand", "model_id", "model_id_normalized",
    "variant", "variant_key",
    "full_title", "price", "specs", "is_official", "confidence", "notes",
}

_SCHEMA_WATCHLIST = """
CREATE TABLE IF NOT EXISTS watchlist (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword     TEXT NOT NULL,
    label       TEXT DEFAULT '',
    enabled     INTEGER DEFAULT 1,
    last_run_at DATETIME,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
)
"""

_SCHEMA_SETTINGS = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT DEFAULT ''
)
"""

_DEFAULT_SETTINGS = {
    "slack_webhook":    "",
    "notify_email":     "",
    "notify_threshold": "0",
}


@contextmanager
def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _migrate(conn):
    """為已存在的舊資料庫補充新欄位（不影響既有資料）"""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(extractions)").fetchall()}
    for col, defn in [("variant", "TEXT DEFAULT ''"), ("variant_key", "TEXT DEFAULT ''")]:
        if col not in existing:
            conn.execute(f"ALTER TABLE extractions ADD COLUMN {col} {defn}")


def init_db():
    with _conn() as conn:
        conn.execute(_SCHEMA)
        conn.execute(_SCHEMA_WATCHLIST)
        conn.execute(_SCHEMA_SETTINGS)
        _migrate(conn)
        for k, v in _DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v)
            )


def save_extractions(records: list[dict]) -> list[int]:
    ids = []
    with _conn() as conn:
        for r in records:
            cur = conn.execute(
                """
                INSERT INTO extractions
                  (platform, brand, model_id, model_id_normalized, variant, variant_key,
                   full_title, price, currency, specs, is_official, confidence,
                   notes, source_file, parse_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r.get("platform", "unknown"),
                    r.get("brand", ""),
                    r.get("model_id", ""),
                    r.get("model_id_normalized", ""),
                    r.get("variant", ""),
                    r.get("variant_key", ""),
                    r.get("full_title", ""),
                    r.get("price"),
                    r.get("currency", "TWD"),
                    r.get("specs", ""),
                    1 if r.get("is_official") else 0,
                    r.get("confidence", 0),
                    r.get("notes", ""),
                    r.get("source_file", ""),
                    1 if r.get("parse_error") else 0,
                ),
            )
            ids.append(cur.lastrowid)
    return ids


def get_all_extractions() -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM extractions ORDER BY created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_extraction(record_id: int, data: dict) -> bool:
    updates = {k: v for k, v in data.items() if k in _EDITABLE_FIELDS}
    if not updates:
        return False
    if "model_id" in updates and "model_id_normalized" not in updates:
        updates["model_id_normalized"] = re.sub(r"[^A-Za-z0-9]", "", updates["model_id"]).upper()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    with _conn() as conn:
        conn.execute(
            f"UPDATE extractions SET {set_clause} WHERE id = ?",
            [*updates.values(), record_id],
        )
    return True


def delete_extraction(record_id: int):
    with _conn() as conn:
        conn.execute("DELETE FROM extractions WHERE id = ?", (record_id,))


def clear_all_extractions():
    with _conn() as conn:
        conn.execute("DELETE FROM extractions")


def get_compare_table() -> list[dict]:
    """
    以「型號 + variant_key」雙欄分組，確保只有同規格版本才被比較。
    蝦皮和 momo 各取最低價，計算差額與需補貼金額。
    """
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT
                model_id_normalized,
                variant_key,
                MAX(variant)  AS variant,
                MAX(brand)    AS brand,
                MIN(CASE WHEN platform='蝦皮'   AND price IS NOT NULL THEN price END) AS shopee_price,
                MIN(CASE WHEN platform='momo'   AND price IS NOT NULL THEN price END) AS momo_price,
                MIN(CASE WHEN platform='Amazon' AND price IS NOT NULL THEN price END) AS amazon_price,
                MAX(CASE WHEN platform='蝦皮'   THEN full_title END) AS shopee_title,
                MAX(CASE WHEN platform='momo'   THEN full_title END) AS momo_title,
                MAX(CASE WHEN platform='Amazon' THEN full_title END) AS amazon_title,
                AVG(confidence) AS confidence
            FROM extractions
            WHERE model_id_normalized != '' AND parse_error = 0
            GROUP BY model_id_normalized, variant_key
            ORDER BY model_id_normalized, variant_key
            """
        ).fetchall()

    result = []
    for row in rows:
        d = dict(row)
        prices = [p for p in [d.get("shopee_price"), d.get("momo_price"), d.get("amazon_price")] if p is not None]
        if len(prices) >= 2:
            d["price_diff"]     = round(max(prices) - min(prices), 2)
            d["cheapest"]       = min(prices)
            d["most_expensive"] = max(prices)
        else:
            d["price_diff"]     = None
            d["cheapest"]       = prices[0] if prices else None
            d["most_expensive"] = prices[0] if prices else None
        result.append(d)
    return result


def get_compare_csv() -> str:
    rows = get_compare_table()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["型號", "規格版本", "品牌", "蝦皮價", "momo價", "Amazon價", "最大差額", "最低價", "信心分數", "蝦皮標題", "momo標題", "Amazon標題"])
    for r in rows:
        conf = r.get("confidence")
        writer.writerow([
            r["model_id_normalized"],
            r.get("variant_key") or "",
            r.get("brand") or "",
            r["shopee_price"]    if r["shopee_price"]    is not None else "",
            r["momo_price"]      if r["momo_price"]      is not None else "",
            r["amazon_price"]    if r["amazon_price"]    is not None else "",
            r["price_diff"]      if r["price_diff"]      is not None else "",
            r["cheapest"]        if r["cheapest"]        is not None else "",
            f"{conf * 100:.0f}%" if conf is not None else "",
            r.get("shopee_title")  or "",
            r.get("momo_title")    or "",
            r.get("amazon_title")  or "",
        ])
    return "﻿" + buf.getvalue()  # UTF-8 BOM for Excel


# ── 監控清單 ───────────────────────────────────────────────────────────────

def get_watchlist() -> list[dict]:
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM watchlist ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


def add_watchlist(keyword: str, label: str = "") -> int:
    with _conn() as conn:
        cur = conn.execute(
            "INSERT INTO watchlist (keyword, label) VALUES (?, ?)",
            (keyword.strip(), label.strip()),
        )
    return cur.lastrowid


def delete_watchlist_item(item_id: int):
    with _conn() as conn:
        conn.execute("DELETE FROM watchlist WHERE id = ?", (item_id,))


def toggle_watchlist_item(item_id: int) -> bool:
    with _conn() as conn:
        conn.execute(
            "UPDATE watchlist SET enabled = 1 - enabled WHERE id = ?", (item_id,)
        )
        row = conn.execute("SELECT enabled FROM watchlist WHERE id = ?", (item_id,)).fetchone()
    return bool(row["enabled"]) if row else False


def touch_watchlist_run(item_id: int):
    with _conn() as conn:
        conn.execute(
            "UPDATE watchlist SET last_run_at = CURRENT_TIMESTAMP WHERE id = ?", (item_id,)
        )


# ── 設定 ───────────────────────────────────────────────────────────────────

def get_all_settings() -> dict:
    with _conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def get_setting(key: str, default: str = "") -> str:
    with _conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_settings(data: dict):
    with _conn() as conn:
        for k, v in data.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, str(v)),
            )
