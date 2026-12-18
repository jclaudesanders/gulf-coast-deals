"""Persistent public price ledger (data/atl_cache.json) for rolling ATL & fallback state.

Stores strictly public store/item observations keyed by `store|item`:
  {
    "store|item": {
      "lowest_price": 2.49,
      "last_price": 2.69,
      "last_seen": "2026-12-17T13:05:00+00:00",
      "source": "flyer",
      "store": "Rouses Markets",
      "item": "boneless pork chops",
      "unit": "lb",
      "meta": { ... public fields only ... }
    }
  }

Never stores personal receipt prices, staple purchase counts, or private baselines.
Auto-prunes entries older than 45 days.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from collectors.common import resolve_deal_url
from db import DealsDB, PROJECT_ROOT, utc_now_iso

logger = logging.getLogger("gulf_coast_deals.atl_cache")

DEFAULT_ATL_CACHE_PATH = PROJECT_ROOT / "data" / "atl_cache.json"

PUBLIC_PRICE_SOURCES = ("gas", "flyer", "azure", "harbor_freight", "ace_hardware")
PUBLIC_DEAL_SOURCES = ("flyer", "harbor_freight", "ace_hardware", "rss_deals")


def make_ledger_key(store: str, item: str) -> str:
    """Build deterministic lowercase `store|item` key."""
    s = re.sub(r"\s+", " ", str(store or "").strip().lower())
    i = re.sub(r"\s+", " ", str(item or "").strip().lower())
    # Strip transient badge prefixes like [ATL] or [TODAY ONLY]
    i = re.sub(r"^(?:\[(?:atl|today only)\]\s*)+", "", i, flags=re.IGNORECASE).strip()
    return f"{s}|{i[:140]}"


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        try:
            return datetime.strptime(raw[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def _is_aaa_fallback_entry(store: str, meta: Optional[Dict[str, Any]] = None) -> bool:
    st_low = str(store or "").strip().lower()
    if st_low.startswith("aaa ") or "aaa gulfport" in st_low or "aaa ms " in st_low:
        return True
    if isinstance(meta, dict) and meta.get("is_fallback_avg"):
        return True
    return False


def prune_atl_cache(
    ledger: Dict[str, Dict[str, Any]],
    *,
    max_age_days: int = 45,
    as_of: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return a copy of ledger with stale (>max_age_days) and AAA average fallback entries removed."""
    ref = as_of or datetime.now(timezone.utc)
    cutoff = ref - timedelta(days=max_age_days)
    cleaned: Dict[str, Dict[str, Any]] = {}
    for key, entry in ledger.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        last_seen = _parse_iso(entry.get("last_seen"))
        if last_seen is not None and last_seen < cutoff:
            continue
        if entry.get("lowest_price") is None or entry.get("last_price") is None:
            continue
        # Never persist AAA metro/state averages in atl_cache.json as if they were station quotes
        if str(entry.get("source") or "") == "gas" and _is_aaa_fallback_entry(
            str(entry.get("store") or ""), entry.get("meta")
        ):
            continue
        # Enforce strict official retailer domain allowlist on loaded/saved cached deal URLs
        meta = entry.get("meta")
        if isinstance(meta, dict) and entry.get("source") != "gas" and meta.get("url"):
            store_name = str(entry.get("store") or "")
            item_title = str(meta.get("title") or entry.get("item") or "")
            if store_name:
                meta = dict(meta)
                meta["url"] = resolve_deal_url(store_name, item_title, meta.get("url"))
                entry = dict(entry)
                entry["meta"] = meta
        cleaned[key] = entry
    return cleaned


def load_atl_cache(
    path: Optional[Path] = None,
    *,
    max_age_days: int = 45,
    as_of: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """Load and prune data/atl_cache.json (returns {} if missing or invalid)."""
    target = path or DEFAULT_ATL_CACHE_PATH
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read ATL cache %s: %s", target, exc)
        return {}
    return prune_atl_cache(raw, max_age_days=max_age_days, as_of=as_of)


def save_atl_cache(
    ledger: Dict[str, Dict[str, Any]],
    path: Optional[Path] = None,
    *,
    max_age_days: int = 45,
    as_of: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """Prune and write data/atl_cache.json deterministically."""
    target = path or DEFAULT_ATL_CACHE_PATH
    cleaned = prune_atl_cache(ledger, max_age_days=max_age_days, as_of=as_of)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(cleaned, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return cleaned


def get_cached_gas_entries(
    ledger: Dict[str, Dict[str, Any]],
    *,
    fuel_type: Optional[str] = None,
    max_age_days: int = 7,
    as_of: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Extract cached public gas quotes from atl_cache.json for graceful fallback."""
    ref = as_of or datetime.now(timezone.utc)
    cutoff = ref - timedelta(days=max_age_days)
    results: List[Dict[str, Any]] = []
    for entry in ledger.values():
        if str(entry.get("source") or "") != "gas":
            continue
        if _is_aaa_fallback_entry(str(entry.get("store") or ""), entry.get("meta")):
            continue
        dt = _parse_iso(entry.get("last_seen"))
        if dt is not None and dt < cutoff:
            continue
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        ft = str(meta.get("fuel_type") or entry.get("item") or "").strip().lower()
        if fuel_type and ft != fuel_type.lower():
            continue
        results.append(entry)
    results.sort(key=lambda e: float(e.get("last_price") or 999.0))
    return results


def restore_missing_sections_from_cache(
    db: DealsDB,
    prior_ledger: Dict[str, Dict[str, Any]],
    *,
    max_fallback_age_days: int = 7,
    as_of: Optional[datetime] = None,
) -> Dict[str, int]:
    """If any public section or store returned 0 rows, restore yesterday's last-known-good public items."""
    if not prior_ledger:
        return {"gas_restored": 0, "deals_restored": 0, "flyers_restored": 0}

    ref = as_of or datetime.now(timezone.utc)
    cutoff = ref - timedelta(days=max_fallback_age_days)
    now = utc_now_iso()

    gas_restored = 0
    deals_restored = 0
    flyers_restored = 0

    # 1. Check which fuel types are already present in price_history
    existing_fuels = {
        str(r["brand"] or "").lower()
        for r in db.conn.execute("SELECT DISTINCT brand FROM price_history WHERE source = 'gas'").fetchall()
    }
    for entry in get_cached_gas_entries(prior_ledger, max_age_days=max_fallback_age_days, as_of=ref):
        meta = dict(entry.get("meta") or {})
        ft = str(meta.get("fuel_type") or entry.get("item") or "regular").lower()
        if ft in existing_fuels:
            continue
        net_p = float(entry["last_price"])
        pump_p = float(meta.get("pump_price") or net_p)
        store = str(entry.get("store") or "Cached Station")
        city = str(meta.get("city") or "Gulf Coast")
        z = str(meta.get("zip") or "39560")
        meta["is_cached_fallback"] = True
        meta["cached_from"] = entry.get("last_seen")
        note = str(meta.get("reward_note") or "").strip()
        if "cached" not in note.lower():
            meta["reward_note"] = f"{note} (cached)".strip() if note else "cached fallback"
        inserted = db.record_price(
            item_name=f"{ft.title()} Fuel - {store} ({city} {z})",
            store=store,
            brand=ft,
            category="fuel",
            raw_price=pump_p,
            effective_price=net_p,
            pack_size=1.0,
            pack_unit="gal",
            normalized_unit="gal",
            unit_price=net_p,
            observed_at=now,
            source="gas",
            url=str(meta.get("url") or ""),
            metadata=meta,
        )
        if inserted:
            gas_restored += 1

    # 2. Check active stores in deals_found & flyer price_history
    active_deal_stores = {
        str(r["store"]).lower()
        for r in db.conn.execute("SELECT DISTINCT store FROM deals_found").fetchall()
    }
    active_flyer_stores = {
        str(r["store"]).lower()
        for r in db.conn.execute("SELECT DISTINCT store FROM price_history WHERE source = 'flyer'").fetchall()
    }

    restored_per_store: Dict[str, int] = {}
    for entry in prior_ledger.values():
        src = str(entry.get("source") or "")
        if src not in ("flyer", "harbor_freight", "ace_hardware", "rss_deals"):
            continue
        dt = _parse_iso(entry.get("last_seen"))
        if dt is not None and dt < cutoff:
            continue
        store = str(entry.get("store") or "").strip()
        item = str(entry.get("item") or "").strip()
        if not store or not item:
            continue
        store_low = store.lower()
        if restored_per_store.get(store_low, 0) >= 8:
            continue
        meta = dict(entry.get("meta") or {})
        price = float(entry["last_price"])

        if src == "flyer" and store_low not in active_flyer_stores and store_low not in active_deal_stores:
            unit = str(entry.get("unit") or "ea")
            inserted = db.record_price(
                item_name=item,
                store=store,
                brand=str(meta.get("brand") or store),
                category=str(meta.get("category") or "pantry"),
                raw_price=float(meta.get("raw_price") or price),
                effective_price=float(meta.get("effective_price") or price),
                pack_size=float(meta.get("pack_size") or 1.0),
                pack_unit=str(meta.get("pack_unit") or unit),
                normalized_unit=unit,
                unit_price=price,
                observed_at=now,
                source="flyer",
                url=str(meta.get("url") or ""),
                metadata={**meta, "is_cached_fallback": True, "cached_from": entry.get("last_seen")},
            )
            if inserted:
                flyers_restored += 1
                restored_per_store[store_low] = restored_per_store.get(store_low, 0) + 1

        if store_low not in active_deal_stores and meta.get("is_deal"):
            tags = list(meta.get("tags") or [])
            if "cached-fallback" not in tags:
                tags.append("cached-fallback")
            db.upsert_deal(
                source=src,
                store=store,
                category=str(meta.get("category") or "deal"),
                title=str(meta.get("title") or item),
                item_name=item,
                price=price,
                regular_price=meta.get("regular_price"),
                discount_pct=meta.get("discount_pct"),
                unit_price=meta.get("unit_price"),
                unit=entry.get("unit"),
                coupon_code=meta.get("coupon_code"),
                expires_at=meta.get("expires_at"),
                is_big_deal=bool(meta.get("is_big_deal", True)),
                is_watchlist=bool(meta.get("is_watchlist", False)),
                score=int(meta.get("score") or 20),
                tags=tags,
                url=str(meta.get("url") or ""),
                raw={"cached_from": entry.get("last_seen"), "is_cached_fallback": True},
            )
            deals_restored += 1
            restored_per_store[store_low] = restored_per_store.get(store_low, 0) + 1

    return {
        "gas_restored": gas_restored,
        "deals_restored": deals_restored,
        "flyers_restored": flyers_restored,
    }


def apply_atl_and_drop_badges(
    db: DealsDB,
    prior_ledger: Dict[str, Dict[str, Any]],
) -> Dict[str, int]:
    """Compare current deals_found against prior atl_cache.json for [ATL] & Dropped $X badges.

    Works even when deals.db starts fresh on GitHub Actions!
    """
    atl_tagged = 0
    dropped_tagged = 0

    rows = db.conn.execute(
        """
        SELECT id, source, store, title, item_name, price, unit_price, tags_json, raw_json
        FROM deals_found
        WHERE tags_json NOT LIKE '%suppressed-fake-discount%'
        """
    ).fetchall()

    for r in rows:
        price_val = r["unit_price"] if r["unit_price"] is not None else r["price"]
        if price_val is None or float(price_val) <= 0:
            continue
        current = float(price_val)
        store = str(r["store"] or "")
        item = str(r["item_name"] or r["title"] or "")
        key = make_ledger_key(store, item)
        prior = prior_ledger.get(key)
        if not prior:
            continue

        tags = list(json.loads(r["tags_json"] or "[]"))
        raw = json.loads(r["raw_json"] or "{}")
        new_title = str(r["title"] or "")
        changed = False

        prior_lowest = float(prior["lowest_price"])
        prior_last = float(prior["last_price"])

        # True rolling ATL check against persisted history
        if current <= (prior_lowest + 1e-4):
            if "ATL" not in tags:
                tags.append("ATL")
                atl_tagged += 1
                changed = True
            if not new_title.startswith("[ATL] ") and not new_title.startswith("[TODAY ONLY] "):
                new_title = f"[ATL] {new_title}"
                changed = True
            raw["atl_lowest_price"] = round(min(prior_lowest, current), 4)

        # Price drop since yesterday / previous run
        drop_amt = round(prior_last - current, 2)
        if drop_amt >= 0.01:
            drop_tag = f"Dropped ${drop_amt:.2f} since yesterday"
            # Remove any stale "Dropped $..." tag first
            tags = [t for t in tags if not str(t).startswith("Dropped $")]
            tags.append(drop_tag)
            raw["price_drop_delta"] = drop_amt
            raw["previous_price"] = prior_last
            dropped_tagged += 1
            changed = True

        if changed:
            db.conn.execute(
                """
                UPDATE deals_found
                SET title = ?, tags_json = ?, raw_json = ?
                WHERE id = ?
                """,
                (new_title, json.dumps(sorted(set(tags))), json.dumps(raw), int(r["id"])),
            )

    if atl_tagged or dropped_tagged:
        db.conn.commit()
    return {"atl_tagged_from_cache": atl_tagged, "dropped_tagged": dropped_tagged}


def update_atl_cache_from_db(
    db: DealsDB,
    prior_ledger: Dict[str, Dict[str, Any]],
    *,
    path: Optional[Path] = None,
    max_age_days: int = 45,
    as_of: Optional[datetime] = None,
) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Merge current public DB observations into the rolling ledger and persist atl_cache.json."""
    ledger: Dict[str, Dict[str, Any]] = {k: dict(v) for k, v in prior_ledger.items()}
    now_dt = as_of or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    updated_count = 0

    def _upsert_entry(
        store: str,
        item: str,
        price: float,
        *,
        source: str,
        unit: str = "ea",
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        nonlocal updated_count
        if price <= 0 or not store or not item:
            return
        key = make_ledger_key(store, item)
        prev = ledger.get(key)
        lowest = round(min(float(prev["lowest_price"]), price), 4) if prev else round(price, 4)
        ledger[key] = {
            "lowest_price": lowest,
            "last_price": round(price, 4),
            "last_seen": now_iso,
            "source": source,
            "store": store,
            "item": item[:140],
            "unit": unit,
            "meta": meta or {},
        }
        updated_count += 1

    # 1. Public price_history rows (STRICTLY excluding source='receipt')
    ph_rows = db.conn.execute(
        """
        SELECT source, store, brand, category, item_name, raw_price, effective_price,
               pack_size, pack_unit, normalized_unit, unit_price, url, metadata_json
        FROM price_history
        WHERE source IN ('gas', 'flyer', 'azure', 'harbor_freight', 'ace_hardware')
        ORDER BY observed_at ASC
        """
    ).fetchall()
    for r in ph_rows:
        src = str(r["source"])
        meta = json.loads(r["metadata_json"] or "{}")
        if meta.get("is_cached_fallback"):
            continue
        if src == "gas":
            # Never store AAA metro/state fallback averages in atl_cache.json as station prices
            if _is_aaa_fallback_entry(str(r["store"]), meta):
                continue
            ft = str(meta.get("fuel_type") or r["brand"] or "regular").lower()
            _upsert_entry(
                store=str(r["store"]),
                item=ft,
                price=float(r["unit_price"]),
                source="gas",
                unit="gal",
                meta={
                    "fuel_type": ft,
                    "pump_price": float(meta.get("pump_price") or r["raw_price"]),
                    "cash_price": meta.get("cash_price"),
                    "credit_price": meta.get("credit_price"),
                    "address": meta.get("address", ""),
                    "city": meta.get("city", ""),
                    "zip": meta.get("zip", "39560"),
                    "area_avg": meta.get("area_avg"),
                    "reward_note": meta.get("reward_note", ""),
                    "reward_savings": meta.get("reward_savings", 0.0),
                    "last_updated": meta.get("last_updated", ""),
                    "url": r["url"] or "",
                },
            )
        else:
            _upsert_entry(
                store=str(r["store"]),
                item=str(r["item_name"]),
                price=float(r["unit_price"]),
                source=src,
                unit=str(r["normalized_unit"] or "ea"),
                meta={
                    "brand": r["brand"],
                    "category": r["category"],
                    "raw_price": float(r["raw_price"]),
                    "effective_price": float(r["effective_price"]),
                    "pack_size": float(r["pack_size"] or 1.0),
                    "pack_unit": r["pack_unit"],
                    "url": resolve_deal_url(str(r["store"]), str(r["item_name"]), r["url"]),
                },
            )

    # 2. Public deals_found rows (STRICTLY excluding matcher rows tied to personal staples)
    deal_rows = db.conn.execute(
        """
        SELECT source, store, category, title, item_name, price, regular_price,
               discount_pct, unit_price, unit, coupon_code, expires_at,
               is_big_deal, is_watchlist, score, tags_json, url, raw_json
        FROM deals_found
        WHERE source IN ('flyer', 'harbor_freight', 'ace_hardware', 'rss_deals')
          AND staple_id IS NULL
          AND tags_json NOT LIKE '%suppressed-fake-discount%'
        """
    ).fetchall()
    for r in deal_rows:
        raw = json.loads(r["raw_json"] or "{}")
        if raw.get("is_cached_fallback"):
            continue
        price_val = r["unit_price"] if r["unit_price"] is not None else r["price"]
        if price_val is None or float(price_val) <= 0:
            continue
        tags = [t for t in json.loads(r["tags_json"] or "[]") if not str(t).startswith("Dropped $")]
        _upsert_entry(
            store=str(r["store"]),
            item=str(r["item_name"] or r["title"]),
            price=float(price_val),
            source=str(r["source"]),
            unit=str(r["unit"] or "ea"),
            meta={
                "is_deal": True,
                "category": r["category"],
                "title": r["title"],
                "regular_price": r["regular_price"],
                "discount_pct": r["discount_pct"],
                "unit_price": r["unit_price"],
                "coupon_code": r["coupon_code"],
                "expires_at": r["expires_at"],
                "is_big_deal": bool(r["is_big_deal"]),
                "is_watchlist": bool(r["is_watchlist"]),
                "score": int(r["score"] or 0),
                "tags": tags,
                "url": resolve_deal_url(str(r["store"]), str(r["item_name"] or r["title"]), r["url"]),
            },
        )

    saved_ledger = save_atl_cache(ledger, path=path, max_age_days=max_age_days, as_of=now_dt)
    return saved_ledger, updated_count
