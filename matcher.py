"""Cross-store staple matcher, ATL/fake-discount filter, and auto-rebate stacker.

Normalizes sizes and matches store brands across Walmart (Great Value),
Sam's Club (Member's Mark), Aldi, Rouses Markets, Winn-Dixie, Dollar General,
and Azure Standard (Azure Market).

Capabilities:
  1. Compares Azure (+8.5% drop fee) and Gulf Coast flyer specials against each
     staple's 30-day rolling baseline unit price and target_price.
  2. All-Time Low (ATL) & fake-discount filter: checks never-pruned price_history
     to tag genuine 90-day / all-time lows as [ATL] and suppress inflated promos
     that aren't actually cheaper than baseline.
  3. Auto rebate stacking: combines Walmart/AutoZone/O'Reilly/Advance prices (or
     active store promo codes) with configured manufacturer rebates (Mobil 1,
     Pennzoil Platinum, Valvoline) to compute true net $/qt.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from collectors.rss_deals import extract_local_cities_and_zips, score_clearance_signals
from db import DealsDB
from units import convert_quantity, parse_pack_size

logger = logging.getLogger("gulf_coast_deals.matcher")

STORE_BRAND_EQUIVALENTS = {
    "walmart": "Great Value",
    "sam's club": "Member's Mark",
    "aldi": "Aldi Private Label",
    "rouses markets": "Rouses",
    "winn-dixie": "SE Grocers",
    "dollar general": "Clover Valley",
    "azure standard": "Azure Market",
}


def canonical_brand_group(store: str, brand: Optional[str] = None) -> str:
    if brand and brand.strip():
        return brand.strip()
    return STORE_BRAND_EQUIVALENTS.get(store.strip().lower(), store)


def normalize_unit_price_to(
    unit_price: float,
    from_unit: str,
    to_unit: str,
) -> Optional[float]:
    """Convert a $/from_unit price into $/to_unit (e.g., $/oz -> $/lb)."""
    if from_unit == to_unit:
        return round(unit_price, 4)
    ratio = convert_quantity(1.0, to_unit, from_unit)
    if not ratio or ratio <= 0:
        return None
    return round(unit_price * ratio, 4)


def _best_local_receipt_baseline(
    db: DealsDB,
    staple_id: int,
    target_unit: str,
    window_days: int,
) -> Optional[Tuple[str, str, float]]:
    """Return (local_store, local_item, rolling_baseline_unit_price) for a staple."""
    baseline = db.get_rolling_baseline(
        staple_id=staple_id,
        window_days=window_days,
        sources=("receipt",),
    )
    if baseline is None:
        return None

    row = db.conn.execute(
        """
        SELECT store, item_name, unit_price, normalized_unit
        FROM price_history
        WHERE staple_id = ? AND source = 'receipt'
        ORDER BY observed_at DESC, unit_price ASC
        LIMIT 1
        """,
        (staple_id,),
    ).fetchone()
    if row:
        return str(row["store"]), str(row["item_name"]), float(baseline)
    return "Local Baseline", "Baseline", float(baseline)


def check_staple_atl(
    db: DealsDB,
    staple_id: int,
    staple_unit: str,
    candidate_unit_price: float,
    as_of: Optional[datetime] = None,
) -> Tuple[bool, bool, Optional[float]]:
    """Check never-pruned price_history for All-Time Low & 90-day low status.

    Returns (is_atl, is_90d_low, historical_min_unit_price).
    """
    ref = as_of or datetime.now(timezone.utc)
    cutoff_90d = (ref - timedelta(days=90)).isoformat()

    rows = db.conn.execute(
        """
        SELECT unit_price, normalized_unit, observed_at
        FROM price_history
        WHERE staple_id = ?
          AND source IN ('receipt', 'flyer', 'azure')
        """,
        (staple_id,),
    ).fetchall()

    all_prices: List[float] = []
    recent_90d_prices: List[float] = []
    for r in rows:
        up = normalize_unit_price_to(float(r["unit_price"]), str(r["normalized_unit"]), staple_unit)
        if up is None or up <= 0:
            continue
        all_prices.append(up)
        if str(r["observed_at"]) >= cutoff_90d:
            recent_90d_prices.append(up)

    if not all_prices:
        # Day 1 startup: first observed price immediately serves as the baseline (never blank/error)
        return True, True, round(candidate_unit_price, 4)

    atl_min = min(all_prices)
    min_90d = min(recent_90d_prices) if recent_90d_prices else atl_min
    is_atl = candidate_unit_price <= (atl_min + 1e-4)
    is_90d = candidate_unit_price <= (min_90d + 1e-4)
    return is_atl, is_90d, round(atl_min, 4)


def compute_auto_rebate_net_per_qt(
    retail_price: float,
    quarts: float,
    rebate_amount: float,
    *,
    promo_pct: float = 0.0,
    promo_flat: float = 0.0,
) -> Tuple[float, float]:
    """Return (net_total_price, net_price_per_qt) after stacking promo + manufacturer rebate."""
    if quarts <= 0:
        raise ValueError(f"Quarts must be positive, got {quarts}")
    promo_savings = (retail_price * (promo_pct / 100.0)) + promo_flat
    net_total = max(0.0, retail_price - promo_savings - rebate_amount)
    net_per_qt = net_total / quarts
    return round(net_total, 2), round(net_per_qt, 4)


def _extract_promo_savings_for_store(
    db: DealsDB,
    store: str,
    price: float,
    today_str: str,
) -> Tuple[float, float, Optional[str]]:
    """Find best active store coupon from `coupons` applicable to `price`.

    Returns (promo_pct, promo_flat, coupon_code).
    """
    rows = db.conn.execute(
        """
        SELECT code, discount_summary, min_spend
        FROM coupons
        WHERE lower(store) = lower(?)
          AND (expires_at IS NULL OR TRIM(expires_at) = '' OR substr(expires_at, 1, 10) >= ?)
        """,
        (store, today_str),
    ).fetchall()

    best_savings = 0.0
    best_pct = 0.0
    best_flat = 0.0
    best_code: Optional[str] = None

    for r in rows:
        min_spend = float(r["min_spend"]) if r["min_spend"] is not None else 0.0
        if min_spend > 0 and price < min_spend:
            continue
        summary = str(r["discount_summary"] or "")
        pct = 0.0
        flat = 0.0
        m_pct = re.search(r"(\d{1,2}(?:\.\d+)?)\s*%\s*off", summary, re.IGNORECASE)
        m_flat = re.search(r"\$(\d+(?:\.\d{2})?)\s*off", summary, re.IGNORECASE)
        if m_pct:
            pct = float(m_pct.group(1))
        elif m_flat:
            flat = float(m_flat.group(1))
        savings = (price * (pct / 100.0)) + flat
        if savings > best_savings:
            best_savings = savings
            best_pct = pct
            best_flat = flat
            best_code = str(r["code"])

    return best_pct, best_flat, best_code


def evaluate_auto_rebate_stacking(
    db: DealsDB,
    config: Dict[str, Any],
    as_of: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Combine Walmart/AutoZone/O'Reilly/Advance oil prices + coupons with active manufacturer rebates."""
    rebates = config.get("auto_rebates", [])
    if not rebates:
        return {"stacked_deals": 0}

    ref = as_of or datetime.now(timezone.utc)
    today_str = ref.strftime("%Y-%m-%d")

    # Determine auto oil target_price from auto_watchlist (default $4.50/qt)
    oil_target_qt = 4.50
    for item in config.get("auto_watchlist", []):
        if "oil" in str(item.get("name", "")).lower() and item.get("unit") == "qt":
            oil_target_qt = float(item.get("target_price", 4.50))
            break

    # Gather candidate motor oil listings from price_history and rss_deals
    candidates: List[Dict[str, Any]] = []
    ph_rows = db.conn.execute(
        """
        SELECT store, item_name, raw_price, pack_size, pack_unit, url
        FROM price_history
        WHERE category = 'auto' OR lower(item_name) LIKE '%motor oil%'
        ORDER BY observed_at DESC
        """
    ).fetchall()
    for r in ph_rows:
        quarts = convert_quantity(float(r["pack_size"]), str(r["pack_unit"]), "qt")
        if quarts and quarts > 0:
            candidates.append(
                {
                    "store": str(r["store"]),
                    "item_name": str(r["item_name"]),
                    "price": float(r["raw_price"]),
                    "quarts": quarts,
                    "url": r["url"],
                    "already_has_promo": False,
                }
            )

    rss_rows = db.conn.execute(
        """
        SELECT store, title, price, tags_json, url
        FROM deals_found
        WHERE source = 'rss_deals'
          AND price IS NOT NULL
          AND (category = 'auto' OR lower(title) LIKE '%motor oil%' OR lower(title) LIKE '%oil%')
        ORDER BY found_at DESC
        """
    ).fetchall()
    for r in rss_rows:
        title = str(r["title"])
        pack = parse_pack_size(title)
        quarts = convert_quantity(pack.total_quantity, pack.unit, "qt")
        if not quarts or quarts <= 0:
            continue
        tags = json.loads(r["tags_json"] or "[]")
        candidates.append(
            {
                "store": str(r["store"]),
                "item_name": title,
                "price": float(r["price"]),
                "quarts": quarts,
                "url": r["url"],
                "already_has_promo": "promo code" in tags,
            }
        )

    stacked_deals = 0
    seen_keys = set()

    for cand in candidates:
        low_item = cand["item_name"].lower()
        store = cand["store"]
        quarts = float(cand["quarts"])
        price = float(cand["price"])

        for reb in rebates:
            exp = str(reb.get("expires_at") or "")
            if exp and exp[:10] < today_str:
                continue
            eligible = [s.lower() for s in reb.get("eligible_stores", [])]
            if eligible and store.lower() not in eligible:
                continue
            kws = [k.lower() for k in reb.get("keywords", [reb.get("brand", "")])]
            if not any(kw and kw in low_item for kw in kws):
                continue
            min_qt = float(reb.get("min_quarts", 5.0))
            if quarts < min_qt:
                continue

            dedup_k = (store.lower(), str(reb.get("brand", "")).lower(), round(price, 2), round(quarts, 2))
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)

            promo_pct, promo_flat, coupon_code = (0.0, 0.0, None)
            if not cand["already_has_promo"]:
                promo_pct, promo_flat, coupon_code = _extract_promo_savings_for_store(
                    db, store, price, today_str
                )

            rebate_amt = float(reb.get("rebate_amount", 0.0))
            net_total, net_per_qt = compute_auto_rebate_net_per_qt(
                price,
                quarts,
                rebate_amt,
                promo_pct=promo_pct,
                promo_flat=promo_flat,
            )

            eff_disc_pct = round(((price - net_total) / price) * 100.0, 1) if price > 0 else 0.0
            if net_per_qt > oil_target_qt and eff_disc_pct < 20.0:
                continue

            brand = str(reb.get("brand", "Oil"))
            code_note = f" + [{coupon_code}]" if coupon_code else ""
            title = (
                f"{brand} {quarts:g}qt ({store}): ${net_per_qt:.2f}/qt net "
                f"(${price:.2f} - ${rebate_amt:.0f} rebate{code_note})"
            )
            tags = ["auto-rebate-stack", "oil"]
            if net_per_qt <= oil_target_qt:
                tags.append("below-target")
            if coupon_code:
                tags.append("promo-stacked")

            db.upsert_deal(
                source="matcher",
                store=store,
                category="auto",
                title=title,
                item_name=f"{brand} {quarts:g}qt motor oil",
                price=net_total,
                regular_price=price,
                discount_pct=eff_disc_pct,
                unit_price=net_per_qt,
                unit="qt",
                coupon_code=coupon_code,
                expires_at=exp or None,
                is_big_deal=eff_disc_pct >= 35.0 or net_per_qt <= (oil_target_qt * 0.7),
                is_watchlist=True,
                score=int(eff_disc_pct) + 20,
                tags=tags,
                url=cand.get("url"),
                raw={
                    "retail_price": price,
                    "rebate_amount": rebate_amt,
                    "promo_pct": promo_pct,
                    "promo_flat": promo_flat,
                    "quarts": quarts,
                    "net_total": net_total,
                    "net_per_qt": net_per_qt,
                    "rebate_note": reb.get("note", ""),
                },
            )
            stacked_deals += 1

    return {"stacked_deals": stacked_deals}


def apply_harbor_freight_atl_filter(
    db: DealsDB,
    config: Dict[str, Any],
    as_of: Optional[datetime] = None,
) -> Dict[str, int]:
    """Tag Harbor Freight all-time lows [ATL] and suppress inflated fake discounts.

    Compares each active HF deal against never-pruned `price_history` rows for
    that SKU/item. If a promo advertises a large discount (e.g. '40% off') but
    its price is NOT lower than the item's historical baseline average (and does
    not hit a watched target_price), suppress it (`is_big_deal = 0`, tag
    `suppressed-fake-discount`).
    """
    ref = as_of or datetime.now(timezone.utc)
    cutoff_90d = (ref - timedelta(days=90)).isoformat()

    watched_targets = {
        str(w["sku"]).strip(): float(w["target_price"])
        for w in config.get("collectors", {}).get("harbor_freight", {}).get("watched_skus", [])
        if w.get("sku") and w.get("target_price") is not None
    }

    hf_deals = db.conn.execute(
        """
        SELECT id, title, item_name, price, discount_pct, sku, is_big_deal, tags_json
        FROM deals_found
        WHERE source = 'harbor_freight' AND price IS NOT NULL
        """
    ).fetchall()

    atl_tagged = 0
    suppressed = 0

    for d in hf_deals:
        deal_id = int(d["id"])
        price = float(d["price"])
        sku = str(d["sku"] or "").strip()
        item_name = str(d["item_name"] or d["title"])
        tags = list(json.loads(d["tags_json"] or "[]"))

        if sku:
            hist_rows = db.conn.execute(
                """
                SELECT unit_price, observed_at
                FROM price_history
                WHERE source = 'harbor_freight'
                  AND json_extract(metadata_json, '$.sku') = ?
                """,
                (sku,),
            ).fetchall()
        else:
            hist_rows = db.conn.execute(
                """
                SELECT unit_price, observed_at
                FROM price_history
                WHERE source = 'harbor_freight'
                  AND lower(item_name) = lower(?)
                """,
                (item_name,),
            ).fetchall()

        prices = [float(r["unit_price"]) for r in hist_rows if r["unit_price"] is not None]
        if not prices:
            # Day 1 startup: treat the first observed price since Day 1 as the ATL baseline
            prices = [price]

        atl_min = min(prices)
        recent_90d = [float(r["unit_price"]) for r in hist_rows if str(r["observed_at"]) >= cutoff_90d]
        min_90d = min(recent_90d) if recent_90d else atl_min
        hist_baseline = sum(prices) / len(prices)

        # Check whether this hits a watched SKU target price
        hits_target = any(
            (s in watched_targets and price <= watched_targets[s])
            for s in sku.split(",")
            if s
        )

        # Fake-discount suppression: multiple historical data points exist, and current price
        # is strictly worse than historical baseline (even if advertised as "40% off")
        is_fake_discount = (
            len(prices) >= 2
            and price > (hist_baseline + 1e-4)
            and not hits_target
        )

        new_title = str(d["title"])
        new_is_big = int(d["is_big_deal"])

        if is_fake_discount:
            new_is_big = 0
            if "suppressed-fake-discount" not in tags:
                tags.append("suppressed-fake-discount")
            if "ATL" in tags:
                tags.remove("ATL")
            suppressed += 1
        elif price <= (atl_min + 1e-4):
            if "ATL" not in tags:
                tags.append("ATL")
            if not new_title.startswith("[ATL] "):
                new_title = f"[ATL] {new_title}"
            atl_tagged += 1
        elif price <= (min_90d + 1e-4):
            if "90d-low" not in tags:
                tags.append("90d-low")

        db.conn.execute(
            """
            UPDATE deals_found
            SET title = ?, is_big_deal = ?, tags_json = ?
            WHERE id = ?
            """,
            (new_title, new_is_big, json.dumps(sorted(set(tags))), deal_id),
        )

    db.conn.commit()
    return {"hf_atl_tagged": atl_tagged, "hf_fake_suppressed": suppressed}


def run_matcher(db: DealsDB, config: Dict[str, Any]) -> Dict[str, Any]:
    """Match Azure & flyer observations against 30-day baselines, ATL history, and auto rebates."""
    m_cfg = config.get("matcher", {})
    window_days = int(m_cfg.get("baseline_window_days", 30))
    min_savings_pct = float(m_cfg.get("min_savings_pct", 10.0))
    strong_savings_pct = float(m_cfg.get("strong_savings_pct", 15.0))

    staples = db.get_staples()
    comparisons_written = 0
    deals_flagged = 0
    azure_winners = 0
    atl_flagged = 0
    fake_suppressed = 0

    for staple in staples:
        staple_id = int(staple["id"])
        staple_unit = staple["unit"]
        target_price = staple.get("target_price")

        local_info = _best_local_receipt_baseline(db, staple_id, staple_unit, window_days)
        if not local_info:
            continue
        local_store, local_item, baseline_up = local_info
        if baseline_up <= 0:
            continue

        candidates = db.conn.execute(
            """
            SELECT ph.*
            FROM price_history ph
            WHERE ph.staple_id = ?
              AND ph.source IN ('azure', 'flyer')
            ORDER BY ph.observed_at DESC, ph.unit_price ASC
            """,
            (staple_id,),
        ).fetchall()

        best_by_key: Dict[Tuple[str, str], Any] = {}
        for cand in candidates:
            norm_up = normalize_unit_price_to(
                float(cand["unit_price"]),
                str(cand["normalized_unit"]),
                staple_unit,
            )
            if norm_up is None or norm_up <= 0:
                continue
            key = (str(cand["store"]), str(cand["item_name"]))
            if key not in best_by_key or norm_up < best_by_key[key][1]:
                best_by_key[key] = (cand, norm_up)

        for (compare_store, compare_item), (cand, comp_up) in best_by_key.items():
            savings_per_unit = round(baseline_up - comp_up, 4)
            savings_pct = round((savings_per_unit / baseline_up) * 100.0, 1)
            winner = compare_store if comp_up < baseline_up else local_store
            fee_pct = float(cand["fee_applied_pct"] or 0.0)
            meta = json.loads(cand["metadata_json"] or "{}")

            db.upsert_comparable_match(
                staple_id=staple_id,
                local_store=local_store,
                local_item=local_item,
                local_unit_price=round(baseline_up, 4),
                compare_store=compare_store,
                compare_item=compare_item,
                compare_base_price=round(float(cand["raw_price"]), 2),
                compare_effective_price=round(float(cand["effective_price"]), 2),
                compare_unit_price=comp_up,
                fee_pct=fee_pct,
                unit=staple_unit,
                savings_per_unit=savings_per_unit,
                savings_pct=savings_pct,
                winner=winner,
            )
            comparisons_written += 1
            if winner == "Azure Standard" and savings_pct > 0:
                azure_winners += 1

            # Fake-discount filter: suppress promos that claim a big % off regular_price
            # but are NOT actually cheaper than the local rolling baseline!
            advertised_reg = meta.get("regular_price")
            if advertised_reg and float(advertised_reg) > float(cand["raw_price"]) and comp_up >= baseline_up:
                fake_suppressed += 1
                continue

            # Flag deal if >= 10% (or >= 15% strong) below 30-day rolling baseline OR <= target_price
            meets_pct = savings_pct >= min_savings_pct
            meets_target = target_price is not None and comp_up <= float(target_price)
            if not (meets_pct or meets_target):
                continue

            is_atl, is_90d_low, hist_min = check_staple_atl(db, staple_id, staple_unit, comp_up)

            tags: List[str] = ["staple-deal"]
            if savings_pct >= strong_savings_pct:
                tags.append("15%+-below-baseline")
            elif meets_pct:
                tags.append("10%+-below-baseline")
            if meets_target:
                tags.append("below-target")
            if fee_pct > 0:
                tags.append(f"incl-{fee_pct * 100:.1f}%-fee")
            if meta.get("is_front_page"):
                tags.append("front-page")
            if meta.get("is_loss_leader"):
                tags.append("loss-leader")
            if is_atl:
                tags.append("ATL")
                atl_flagged += 1
            elif is_90d_low:
                tags.append("90d-low")

            brand_label = canonical_brand_group(compare_store, cand["brand"])
            atl_prefix = "[ATL] " if is_atl else ""
            title = (
                f"{atl_prefix}{compare_item} ({compare_store} / {brand_label}) "
                f"${comp_up:.2f}/{staple_unit} vs ${baseline_up:.2f}/{staple_unit} {local_store} baseline"
            )

            db.upsert_deal(
                source="matcher",
                store=compare_store,
                category=staple.get("category", "pantry"),
                title=title,
                item_name=compare_item,
                staple_id=staple_id,
                price=round(float(cand["effective_price"]), 2),
                regular_price=round(baseline_up * float(cand["pack_size"] or 1.0), 2),
                discount_pct=max(0.0, savings_pct),
                unit_price=comp_up,
                unit=staple_unit,
                is_big_deal=savings_pct >= strong_savings_pct or is_atl,
                is_watchlist=True,
                score=int(max(0.0, savings_pct)) + (15 if is_atl else 0),
                tags=tags,
                url=cand["url"],
                raw={
                    "staple": staple["canonical_name"],
                    "local_store": local_store,
                    "baseline_unit_price": baseline_up,
                    "compare_unit_price": comp_up,
                    "fee_pct": fee_pct,
                    "is_atl": is_atl,
                    "hist_min": hist_min,
                },
            )
            deals_flagged += 1

    # Evaluate Harbor Freight ATL + fake-discount filter
    hf_stats = apply_harbor_freight_atl_filter(db, config)
    # Evaluate Home Depot markdown ladder & local Gulf Coast city boost across deals_found
    ladder_tagged = apply_clearance_ladder_tags(db, config)
    # Evaluate Auto manufacturer rebate stacking (net $/qt)
    rebate_stats = evaluate_auto_rebate_stacking(db, config)

    return {
        "comparisons_written": comparisons_written,
        "deals_flagged": deals_flagged + rebate_stats["stacked_deals"],
        "azure_winners": azure_winners,
        "atl_flagged": atl_flagged + hf_stats["hf_atl_tagged"],
        "fake_suppressed": fake_suppressed + hf_stats["hf_fake_suppressed"],
        "auto_rebates_stacked": rebate_stats["stacked_deals"],
        "ladder_tagged": ladder_tagged,
    }


def apply_clearance_ladder_tags(db: DealsDB, config: Dict[str, Any]) -> int:
    """Ensure Home Depot .06/.03/.04/.01 penny tags and local Gulf Coast city boosts apply consistently."""
    local_cities, local_zips = extract_local_cities_and_zips(config)
    rows = db.conn.execute(
        """
        SELECT id, store, title, price, discount_pct, score, is_big_deal, tags_json, raw_json
        FROM deals_found
        WHERE source IN ('rss_deals', 'flyer')
        """
    ).fetchall()
    updated = 0
    for r in rows:
        existing_tags = set(json.loads(r["tags_json"] or "[]"))
        raw = json.loads(r["raw_json"] or "{}")
        desc = str(raw.get("description") or "")
        extra_tags, boost, is_high = score_clearance_signals(
            str(r["store"]),
            str(r["title"]),
            desc,
            float(r["price"]) if r["price"] is not None else None,
            float(r["discount_pct"]) if r["discount_pct"] is not None else None,
            local_cities=local_cities,
            local_zips=local_zips,
        )
        new_tags = set(extra_tags) - existing_tags
        if not new_tags:
            continue
        merged = sorted(existing_tags | set(extra_tags))
        new_score = int(r["score"] or 0) + boost
        new_big = 1 if (is_high or int(r["is_big_deal"] or 0)) else 0
        db.conn.execute(
            "UPDATE deals_found SET tags_json = ?, score = ?, is_big_deal = ? WHERE id = ?",
            (json.dumps(merged), new_score, new_big, int(r["id"])),
        )
        updated += 1
    if updated:
        db.conn.commit()
    return updated
