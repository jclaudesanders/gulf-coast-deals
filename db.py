"""SQLite database layer (deals.db) and config loader for Gulf Coast Deals."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"


def load_config(config_path: Optional[str | Path] = None) -> Dict[str, Any]:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def resolve_db_path(config: Dict[str, Any], db_path: Optional[str | Path] = None) -> Path:
    if db_path:
        return Path(db_path)
    configured = config.get("database", {}).get("path", "deals.db")
    p = Path(configured)
    return p if p.is_absolute() else PROJECT_ROOT / p


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS staples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL DEFAULT 'pantry',
    unit TEXT NOT NULL DEFAULT 'lb',
    baseline_unit_price REAL,
    target_price REAL,
    purchase_count INTEGER NOT NULL DEFAULT 0,
    keywords_json TEXT NOT NULL DEFAULT '[]',
    azure_query TEXT,
    is_seeded INTEGER NOT NULL DEFAULT 0,
    last_purchased TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_hash TEXT NOT NULL UNIQUE,
    staple_id INTEGER REFERENCES staples(id) ON DELETE SET NULL,
    item_name TEXT NOT NULL,
    store TEXT NOT NULL,
    brand TEXT,
    category TEXT NOT NULL DEFAULT 'pantry',
    raw_price REAL NOT NULL,
    effective_price REAL NOT NULL,
    pack_size REAL NOT NULL DEFAULT 1.0,
    pack_unit TEXT NOT NULL DEFAULT 'ea',
    normalized_unit TEXT NOT NULL DEFAULT 'ea',
    unit_price REAL NOT NULL,
    fee_applied_pct REAL NOT NULL DEFAULT 0.0,
    observed_at TEXT NOT NULL,
    source TEXT NOT NULL,
    url TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_price_history_staple ON price_history(staple_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_price_history_source ON price_history(source, store, observed_at);

CREATE TABLE IF NOT EXISTS comparable_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staple_id INTEGER NOT NULL REFERENCES staples(id) ON DELETE CASCADE,
    local_store TEXT NOT NULL,
    local_item TEXT NOT NULL,
    local_unit_price REAL NOT NULL,
    compare_store TEXT NOT NULL,
    compare_item TEXT NOT NULL,
    compare_base_price REAL NOT NULL,
    compare_effective_price REAL NOT NULL,
    compare_unit_price REAL NOT NULL,
    fee_pct REAL NOT NULL DEFAULT 0.0,
    unit TEXT NOT NULL,
    savings_per_unit REAL NOT NULL,
    savings_pct REAL NOT NULL,
    winner TEXT NOT NULL,
    compared_at TEXT NOT NULL,
    UNIQUE(staple_id, local_store, compare_store, compare_item)
);

CREATE TABLE IF NOT EXISTS deals_found (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_hash TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    store TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    title TEXT NOT NULL,
    item_name TEXT,
    staple_id INTEGER REFERENCES staples(id) ON DELETE SET NULL,
    price REAL,
    regular_price REAL,
    discount_pct REAL,
    unit_price REAL,
    unit TEXT,
    coupon_code TEXT,
    sku TEXT,
    expires_at TEXT,
    is_itc INTEGER NOT NULL DEFAULT 0,
    is_big_deal INTEGER NOT NULL DEFAULT 0,
    is_watchlist INTEGER NOT NULL DEFAULT 0,
    score INTEGER NOT NULL DEFAULT 0,
    tags_json TEXT NOT NULL DEFAULT '[]',
    url TEXT,
    found_at TEXT NOT NULL,
    alerted_at TEXT,
    raw_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_deals_found_source ON deals_found(source, found_at);
CREATE INDEX IF NOT EXISTS idx_deals_found_flags ON deals_found(is_big_deal, is_watchlist, discount_pct);

CREATE TABLE IF NOT EXISTS alerts_sent (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    deal_id INTEGER REFERENCES deals_found(id) ON DELETE SET NULL,
    channel TEXT NOT NULL DEFAULT 'console',
    summary TEXT NOT NULL,
    sent_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alerts_sent_key ON alerts_sent(dedup_key, sent_at);

CREATE TABLE IF NOT EXISTS coupons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store TEXT NOT NULL,
    code TEXT NOT NULL,
    discount_summary TEXT NOT NULL,
    min_spend REAL,
    expires_at TEXT,
    source_url TEXT,
    fetched_at TEXT NOT NULL,
    UNIQUE(store, code, discount_summary)
);

CREATE INDEX IF NOT EXISTS idx_coupons_store_exp ON coupons(store, expires_at);
"""


class DealsDB:
    """Thin SQLite wrapper for deals.db."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.init_schema()

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        # Idempotent migration for existing deals.db files missing alerted_at
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(deals_found)").fetchall()}
        if "alerted_at" not in cols:
            self.conn.execute("ALTER TABLE deals_found ADD COLUMN alerted_at TEXT")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "DealsDB":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def seed_from_config(self, config: Dict[str, Any]) -> int:
        """Upsert configured staples from config.yaml without clobbering receipt baselines."""
        now = utc_now_iso()
        count = 0
        for item in config.get("staples", []):
            canonical = item["canonical_name"].strip().lower()
            keywords = json.dumps(item.get("keywords", [canonical]))
            self.conn.execute(
                """
                INSERT INTO staples (
                    canonical_name, category, unit, target_price,
                    keywords_json, azure_query, is_seeded, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(canonical_name) DO UPDATE SET
                    category = excluded.category,
                    unit = excluded.unit,
                    target_price = COALESCE(excluded.target_price, staples.target_price),
                    keywords_json = excluded.keywords_json,
                    azure_query = COALESCE(excluded.azure_query, staples.azure_query),
                    is_seeded = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    canonical,
                    item.get("category", "pantry"),
                    item.get("unit", "lb"),
                    item.get("target_price"),
                    keywords,
                    item.get("azure_query"),
                    now,
                ),
            )
            count += 1
        self.conn.commit()
        return count

    def get_staples(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM staples ORDER BY canonical_name ASC"
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["keywords"] = json.loads(d.get("keywords_json") or "[]")
            result.append(d)
        return result

    def upsert_staple(
        self,
        canonical_name: str,
        category: str,
        unit: str,
        baseline_unit_price: Optional[float],
        purchase_count: int,
        last_purchased: Optional[str] = None,
        target_price: Optional[float] = None,
        keywords: Optional[List[str]] = None,
    ) -> int:
        canonical = canonical_name.strip().lower()
        now = utc_now_iso()
        kw_json = json.dumps(keywords or [canonical])
        self.conn.execute(
            """
            INSERT INTO staples (
                canonical_name, category, unit, baseline_unit_price,
                target_price, purchase_count, keywords_json, last_purchased, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(canonical_name) DO UPDATE SET
                baseline_unit_price = COALESCE(excluded.baseline_unit_price, staples.baseline_unit_price),
                purchase_count = MAX(staples.purchase_count, excluded.purchase_count),
                last_purchased = COALESCE(excluded.last_purchased, staples.last_purchased),
                updated_at = excluded.updated_at
            """,
            (
                canonical,
                category,
                unit,
                baseline_unit_price,
                target_price,
                purchase_count,
                kw_json,
                last_purchased,
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM staples WHERE canonical_name = ?", (canonical,)
        ).fetchone()
        return int(row["id"])

    def record_price(
        self,
        *,
        item_name: str,
        store: str,
        raw_price: float,
        effective_price: float,
        pack_size: float,
        pack_unit: str,
        normalized_unit: str,
        unit_price: float,
        observed_at: str,
        source: str,
        staple_id: Optional[int] = None,
        brand: Optional[str] = None,
        category: str = "pantry",
        fee_applied_pct: float = 0.0,
        url: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        entry_hash: Optional[str] = None,
    ) -> bool:
        """Insert a price_history row idempotently. Returns True if newly inserted."""
        if not entry_hash:
            key = f"{source}|{store.lower()}|{item_name.lower()}|{raw_price:.4f}|{pack_size:.4f}|{pack_unit}|{observed_at[:10]}"
            entry_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]

        meta_json = json.dumps(metadata or {}, sort_keys=True)
        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO price_history (
                entry_hash, staple_id, item_name, store, brand, category,
                raw_price, effective_price, pack_size, pack_unit,
                normalized_unit, unit_price, fee_applied_pct,
                observed_at, source, url, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_hash,
                staple_id,
                item_name,
                store,
                brand,
                category,
                raw_price,
                effective_price,
                pack_size,
                pack_unit,
                normalized_unit,
                unit_price,
                fee_applied_pct,
                observed_at,
                source,
                url,
                meta_json,
            ),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def upsert_comparable_match(
        self,
        *,
        staple_id: int,
        local_store: str,
        local_item: str,
        local_unit_price: float,
        compare_store: str,
        compare_item: str,
        compare_base_price: float,
        compare_effective_price: float,
        compare_unit_price: float,
        fee_pct: float,
        unit: str,
        savings_per_unit: float,
        savings_pct: float,
        winner: str,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO comparable_matches (
                staple_id, local_store, local_item, local_unit_price,
                compare_store, compare_item, compare_base_price,
                compare_effective_price, compare_unit_price, fee_pct,
                unit, savings_per_unit, savings_pct, winner, compared_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(staple_id, local_store, compare_store, compare_item) DO UPDATE SET
                local_item = excluded.local_item,
                local_unit_price = excluded.local_unit_price,
                compare_base_price = excluded.compare_base_price,
                compare_effective_price = excluded.compare_effective_price,
                compare_unit_price = excluded.compare_unit_price,
                fee_pct = excluded.fee_pct,
                unit = excluded.unit,
                savings_per_unit = excluded.savings_per_unit,
                savings_pct = excluded.savings_pct,
                winner = excluded.winner,
                compared_at = excluded.compared_at
            """,
            (
                staple_id,
                local_store,
                local_item,
                local_unit_price,
                compare_store,
                compare_item,
                compare_base_price,
                compare_effective_price,
                compare_unit_price,
                fee_pct,
                unit,
                savings_per_unit,
                savings_pct,
                winner,
                now,
            ),
        )
        self.conn.commit()

    def upsert_deal(
        self,
        *,
        source: str,
        store: str,
        title: str,
        category: str = "general",
        item_name: Optional[str] = None,
        staple_id: Optional[int] = None,
        price: Optional[float] = None,
        regular_price: Optional[float] = None,
        discount_pct: Optional[float] = None,
        unit_price: Optional[float] = None,
        unit: Optional[str] = None,
        coupon_code: Optional[str] = None,
        sku: Optional[str] = None,
        expires_at: Optional[str] = None,
        is_itc: bool = False,
        is_big_deal: bool = False,
        is_watchlist: bool = False,
        score: int = 0,
        tags: Optional[List[str]] = None,
        url: Optional[str] = None,
        raw: Optional[Dict[str, Any]] = None,
        deal_hash: Optional[str] = None,
    ) -> int:
        now = utc_now_iso()
        if not deal_hash:
            price_key = f"{price:.2f}" if price is not None else "na"
            norm_title = " ".join(title.lower().split())[:120]
            key = f"{source}|{store.lower()}|{sku or ''}|{norm_title}|{price_key}|{coupon_code or ''}"
            deal_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]

        tags_json = json.dumps(sorted(set(tags or [])))
        raw_json = json.dumps(raw or {}, sort_keys=True)
        self.conn.execute(
            """
            INSERT INTO deals_found (
                deal_hash, source, store, category, title, item_name, staple_id,
                price, regular_price, discount_pct, unit_price, unit,
                coupon_code, sku, expires_at, is_itc, is_big_deal, is_watchlist,
                score, tags_json, url, found_at, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(deal_hash) DO UPDATE SET
                price = COALESCE(excluded.price, deals_found.price),
                regular_price = COALESCE(excluded.regular_price, deals_found.regular_price),
                discount_pct = COALESCE(excluded.discount_pct, deals_found.discount_pct),
                unit_price = COALESCE(excluded.unit_price, deals_found.unit_price),
                expires_at = COALESCE(excluded.expires_at, deals_found.expires_at),
                is_itc = MAX(deals_found.is_itc, excluded.is_itc),
                is_big_deal = MAX(deals_found.is_big_deal, excluded.is_big_deal),
                is_watchlist = MAX(deals_found.is_watchlist, excluded.is_watchlist),
                score = MAX(deals_found.score, excluded.score),
                tags_json = excluded.tags_json,
                url = COALESCE(excluded.url, deals_found.url),
                found_at = excluded.found_at
            """,
            (
                deal_hash,
                source,
                store,
                category,
                title,
                item_name or title,
                staple_id,
                price,
                regular_price,
                discount_pct,
                unit_price,
                unit,
                coupon_code,
                sku,
                expires_at,
                int(is_itc),
                int(is_big_deal),
                int(is_watchlist),
                int(score),
                tags_json,
                url,
                now,
                raw_json,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM deals_found WHERE deal_hash = ?", (deal_hash,)
        ).fetchone()
        return int(row["id"])

    def was_alert_sent(self, dedup_key: str, window_hours: int = 72) -> bool:
        row = self.conn.execute(
            "SELECT sent_at FROM alerts_sent WHERE dedup_key = ?", (dedup_key,)
        ).fetchone()
        if not row:
            return False
        if window_hours <= 0:
            return True
        try:
            sent_dt = datetime.fromisoformat(row["sent_at"])
            if sent_dt.tzinfo is None:
                sent_dt = sent_dt.replace(tzinfo=timezone.utc)
            cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
            return sent_dt >= cutoff
        except ValueError:
            return True

    def mark_deal_alerted(self, deal_id: int, alerted_at: Optional[str] = None) -> None:
        ts = alerted_at or utc_now_iso()
        self.conn.execute(
            "UPDATE deals_found SET alerted_at = ? WHERE id = ?",
            (ts, int(deal_id)),
        )
        self.conn.commit()

    def record_alert_sent(
        self,
        dedup_key: str,
        summary: str,
        deal_id: Optional[int] = None,
        channel: str = "console",
    ) -> bool:
        now = utc_now_iso()
        cur = self.conn.execute(
            """
            INSERT INTO alerts_sent (dedup_key, deal_id, channel, summary, sent_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(dedup_key) DO UPDATE SET
                sent_at = excluded.sent_at,
                summary = excluded.summary
            """,
            (dedup_key, deal_id, channel, summary, now),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def get_rolling_baseline(
        self,
        staple_id: int,
        window_days: int = 30,
        sources: tuple[str, ...] = ("receipt", "flyer"),
    ) -> Optional[float]:
        """Compute rolling average unit_price over the last `window_days` days."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
        placeholders = ",".join("?" for _ in sources)
        row = self.conn.execute(
            f"""
            SELECT AVG(unit_price) AS avg_up, COUNT(*) AS cnt
            FROM price_history
            WHERE staple_id = ?
              AND source IN ({placeholders})
              AND observed_at >= ?
            """,
            (staple_id, *sources, cutoff),
        ).fetchone()
        if row and row["cnt"] and row["avg_up"] is not None:
            return round(float(row["avg_up"]), 4)

        # Fallback to all-time receipt baseline or stored baseline_unit_price
        row_all = self.conn.execute(
            f"""
            SELECT AVG(unit_price) AS avg_up, COUNT(*) AS cnt
            FROM price_history
            WHERE staple_id = ? AND source IN ({placeholders})
            """,
            (staple_id, *sources),
        ).fetchone()
        if row_all and row_all["cnt"] and row_all["avg_up"] is not None:
            return round(float(row_all["avg_up"]), 4)

        staple_row = self.conn.execute(
            "SELECT baseline_unit_price FROM staples WHERE id = ?", (staple_id,)
        ).fetchone()
        if staple_row and staple_row["baseline_unit_price"] is not None:
            return round(float(staple_row["baseline_unit_price"]), 4)
        return None

    def upsert_coupon(
        self,
        *,
        store: str,
        code: str,
        discount_summary: str,
        min_spend: Optional[float] = None,
        expires_at: Optional[str] = None,
        source_url: Optional[str] = None,
        fetched_at: Optional[str] = None,
    ) -> int:
        """Insert or update an active coupon/promo code in the coupons table."""
        now = fetched_at or utc_now_iso()
        norm_code = code.strip().upper()
        norm_summary = " ".join(discount_summary.split())
        self.conn.execute(
            """
            INSERT INTO coupons (
                store, code, discount_summary, min_spend,
                expires_at, source_url, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(store, code, discount_summary) DO UPDATE SET
                min_spend = COALESCE(excluded.min_spend, coupons.min_spend),
                expires_at = COALESCE(excluded.expires_at, coupons.expires_at),
                source_url = COALESCE(excluded.source_url, coupons.source_url),
                fetched_at = excluded.fetched_at
            """,
            (
                store.strip(),
                norm_code,
                norm_summary,
                round(float(min_spend), 2) if min_spend is not None else None,
                expires_at,
                source_url,
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM coupons WHERE store = ? AND code = ? AND discount_summary = ?",
            (store.strip(), norm_code, norm_summary),
        ).fetchone()
        return int(row["id"])

    def get_tracking_window_info(
        self,
        config: Dict[str, Any],
        as_of: Optional[datetime] = None,
        log_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Compute current forward-growing tracking span anchored at tracking_start_date (or earliest log/DB run).

        Treats tracking_start_date ('2026-12-17') as Day 1, or uses an earlier
        collector/log timestamp from deals.db / logs/pipeline.log if present.
        Manually backdated receipt purchase dates in price_history do not shift Day 1.
        """
        ret_cfg = config.get("retention", {})
        window_days = int(ret_cfg.get("deals_max_age_days", 45))
        cfg_start_str = str(ret_cfg.get("tracking_start_date") or "2026-12-17")[:10]

        ref_dt = as_of or datetime.now().astimezone()
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        today_date = ref_dt.date()

        try:
            start_date = date.fromisoformat(cfg_start_str)
        except ValueError:
            start_date = today_date

        # Check earliest live collector/deal/coupon timestamp in deals.db
        candidates: List[date] = [start_date]
        for sql in (
            "SELECT MIN(substr(found_at, 1, 10)) FROM deals_found WHERE found_at IS NOT NULL",
            "SELECT MIN(substr(fetched_at, 1, 10)) FROM coupons WHERE fetched_at IS NOT NULL",
            "SELECT MIN(substr(observed_at, 1, 10)) FROM price_history WHERE source != 'receipt' AND observed_at IS NOT NULL",
        ):
            row = self.conn.execute(sql).fetchone()
            if row and row[0]:
                try:
                    candidates.append(date.fromisoformat(str(row[0])[:10]))
                except ValueError:
                    pass

        # Check earliest timestamp in existing pipeline log if present
        lpath = log_path
        if lpath is None:
            log_rel = config.get("logging", {}).get("path", "logs/pipeline.log")
            lpath = Path(log_rel) if Path(log_rel).is_absolute() else PROJECT_ROOT / log_rel
        if lpath and lpath.exists():
            try:
                with open(lpath, "r", encoding="utf-8", errors="ignore") as fh:
                    for _ in range(5):
                        line = fh.readline()
                        if not line:
                            break
                        m = re.match(r"^(\d{4}-\d{2}-\d{2})\b", line.strip())
                        if m:
                            candidates.append(date.fromisoformat(m.group(1)))
                            break
            except OSError:
                pass

        effective_start = min(candidates)
        day_number = max(1, (today_date - effective_start).days + 1)
        is_window_full = day_number > window_days

        if not is_window_full:
            label = f"Day {day_number} of {window_days}-day rolling window"
        else:
            label = f"Day {day_number} ({window_days}-day rolling window active)"

        return {
            "start_date": effective_start.isoformat(),
            "as_of_date": today_date.isoformat(),
            "day_number": day_number,
            "window_days": window_days,
            "is_window_full": is_window_full,
            "label": label,
        }

    def prune_stale_records(
        self,
        deals_max_age_days: int = 45,
        as_of: Optional[datetime] = None,
        tracking_start_date: Optional[str] = None,
    ) -> Dict[str, int]:
        """Auto-prune expired coupons and deals_found older than deals_max_age_days.

        Builds forward from tracking_start_date (Day 1) without requiring 45 days
        of backfill; deals recorded on/after Day 1 are kept until the log spans
        past 45 days. Never prunes `staples` or personal `price_history`.
        """
        ref = as_of or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)

        today_str = ref.strftime("%Y-%m-%d")
        deals_cutoff = (ref - timedelta(days=deals_max_age_days)).replace(microsecond=0).isoformat()

        cur_coupons = self.conn.execute(
            """
            DELETE FROM coupons
            WHERE expires_at IS NOT NULL
              AND TRIM(expires_at) != ''
              AND substr(expires_at, 1, 10) < ?
            """,
            (today_str,),
        )
        cur_deals = self.conn.execute(
            "DELETE FROM deals_found WHERE found_at < ?",
            (deals_cutoff,),
        )
        self.conn.commit()
        return {
            "coupons_pruned": int(cur_coupons.rowcount),
            "deals_pruned": int(cur_deals.rowcount),
        }
