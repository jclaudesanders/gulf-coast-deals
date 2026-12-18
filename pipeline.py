"""Main CLI orchestrator, <25-line report renderer, and Azure drop basket optimizer."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from atl_cache import (
    DEFAULT_ATL_CACHE_PATH,
    apply_atl_and_drop_badges,
    load_atl_cache,
    restore_missing_sections_from_cache,
    update_atl_cache_from_db,
)
from classifier import DEFAULT_CATEGORY_CACHE_PATH, classify_deals_in_db
from collectors.ace_hardware import collect_ace_hardware
from collectors.azure import collect_azure_prices, get_azure_drop_fee_pct
from collectors.common import setup_logging
from collectors.coupons import collect_coupons
from collectors.flyers import collect_flyers
from collectors.gas import collect_gas_prices
from collectors.harbor_freight import collect_harbor_freight
from collectors.rss_deals import collect_rss_deals
from dashboard import write_dashboard_files
from db import DealsDB, PROJECT_ROOT, load_config, resolve_db_path
from importer import import_receipts
from matcher import run_matcher
from notifier import (
    check_and_push_ntfy_alerts,
    dispatch_alerts,
    resolve_github_pages_url,
    resolve_ntfy_url,
    send_daily_imessage_summary,
    send_daily_ntfy_summary,
    send_ntfy_push,
    send_test_notifications,
)
from publisher import publish_to_github_pages
from units import convert_quantity, parse_pack_size

DEFAULT_FIXTURES_DIR = PROJECT_ROOT / "data" / "snapshots"

COLLECTOR_REGISTRY = {
    "gas": collect_gas_prices,
    "flyers": collect_flyers,
    "azure": collect_azure_prices,
    "harbor_freight": collect_harbor_freight,
    "ace_hardware": collect_ace_hardware,
    "rss_deals": collect_rss_deals,
    "coupons": collect_coupons,
}


def run_pipeline(
    config: Dict[str, Any],
    db_path: Optional[Path] = None,
    fixtures_dir: Optional[Path] = None,
    emit_console_alerts: bool = False,
    only_collectors: Optional[List[str]] = None,
    write_html: bool = False,
    publish_pages: bool = False,
    send_imessage_summary: bool = False,
    force_imessage: bool = False,
    atl_cache_path: Optional[Path] = None,
    category_cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    logger = setup_logging(config)
    target_db = resolve_db_path(config, db_path=db_path)

    selected = (
        [c for c in only_collectors if c in COLLECTOR_REGISTRY]
        if only_collectors
        else list(COLLECTOR_REGISTRY.keys())
    )
    retention_cfg = config.get("retention", {})
    max_age_days = int(retention_cfg.get("deals_max_age_days", 45))
    cache_path = atl_cache_path or DEFAULT_ATL_CACHE_PATH
    prior_atl_cache = (
        {}
        if (fixtures_dir is not None and atl_cache_path is None)
        else load_atl_cache(cache_path, max_age_days=max_age_days)
    )

    with DealsDB(target_db) as db:
        db.seed_from_config(config)

        collector_results: List[Dict[str, Any]] = []
        for name in selected:
            fn = COLLECTOR_REGISTRY[name]
            try:
                if name in ("gas", "ace_hardware"):
                    res = fn(db, config, fixtures_dir=fixtures_dir, atl_cache=prior_atl_cache)
                else:
                    res = fn(db, config, fixtures_dir=fixtures_dir)
                collector_results.append(res)
            except Exception as exc:  # pragma: no cover - defensive isolation
                logger.exception("Collector %s raised unexpected error: %s", name, exc)
                collector_results.append(
                    {"collector": name, "status": "error", "saved": 0, "errors": [str(exc)]}
                )

        fallback_stats = {"gas_restored": 0, "deals_restored": 0, "flyers_restored": 0}
        if fixtures_dir is None or atl_cache_path is not None:
            if not only_collectors:
                fallback_stats = restore_missing_sections_from_cache(db, prior_atl_cache)

        match_stats = run_matcher(db, config)
        atl_badge_stats = apply_atl_and_drop_badges(db, prior_atl_cache)
        cat_stats: Dict[str, Any] = {}
        if fixtures_dir is None or category_cache_path is not None:
            cat_stats = classify_deals_in_db(
                db, config, cache_path=category_cache_path or DEFAULT_CATEGORY_CACHE_PATH
            )
        prune_stats = db.prune_stale_records(
            deals_max_age_days=max_age_days,
            tracking_start_date=str(retention_cfg.get("tracking_start_date") or ""),
        )
        atl_updated = 0
        if fixtures_dir is None or atl_cache_path is not None:
            _, atl_updated = update_atl_cache_from_db(
                db, prior_atl_cache, path=cache_path, max_age_days=max_age_days
            )
        alert_stats = dispatch_alerts(db, config, emit_console=emit_console_alerts)

        html_stats: Optional[Dict[str, Any]] = None
        if write_html:
            footer = format_flyers_status_footer(db, config)
            html_stats = write_dashboard_files(db, config, flyers_footer=footer)

        publish_stats: Optional[Dict[str, Any]] = None
        if publish_pages:
            pub_path = Path(html_stats["public_path"]) if (html_stats and html_stats.get("public_path")) else None
            publish_stats = publish_to_github_pages(config, public_html_path=pub_path)

        imessage_stats: Optional[Dict[str, Any]] = None
        if send_imessage_summary:
            report_text = generate_report(db, config)
            imessage_stats = send_daily_imessage_summary(
                report_text, config, db=db, force=force_imessage
            )

    return {
        "collectors": collector_results,
        "matcher": match_stats,
        "classifier": cat_stats,
        "atl_cache": {**atl_badge_stats, **fallback_stats, "updated": atl_updated},
        "prune": prune_stats,
        "alerts": alert_stats,
        "html": html_stats,
        "publish": publish_stats,
        "imessage": imessage_stats,
    }


def run_health_check(
    db: DealsDB,
    config: Dict[str, Any],
    *,
    notify: bool = True,
) -> Dict[str, Any]:
    """Check if total extracted deals or flyers dropped to 0 and push an ntfy alert."""
    deals_cnt = int(
        db.conn.execute(
            "SELECT COUNT(*) FROM deals_found WHERE tags_json NOT LIKE '%suppressed-fake-discount%'"
        ).fetchone()[0]
    )
    flyers_cnt = int(
        db.conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT id FROM price_history WHERE source = 'flyer'
                UNION ALL
                SELECT id FROM deals_found WHERE source = 'flyer'
            )
            """
        ).fetchone()[0]
    )
    gas_cnt = int(
        db.conn.execute("SELECT COUNT(*) FROM price_history WHERE source = 'gas'").fetchone()[0]
    )

    problems: List[str] = []
    if deals_cnt == 0:
        problems.append("total extracted deals dropped to 0")
    if flyers_cnt == 0:
        problems.append("total extracted flyers dropped to 0")

    healthy = not problems
    alert_sent = False
    alert_info = ""

    if not healthy and notify:
        ntfy_url = resolve_ntfy_url(config)
        if ntfy_url:
            pages_url = resolve_github_pages_url(config)
            msg = (
                f"Gulf Coast Deals daily health check detected empty extraction:\n"
                f"- Issues: {'; '.join(problems)}\n"
                f"- Counts: deals={deals_cnt}, flyers={flyers_cnt}, gas={gas_cnt}\n"
                f"Check GitHub Actions logs for collector/endpoint changes."
            )
            alert_sent, alert_info = send_ntfy_push(
                "Gulf Coast Deals Health Alert (0 deals/flyers)",
                msg,
                ntfy_url,
                click_url=pages_url,
                priority="high",
                tags="warning,rotating_light",
            )
        else:
            alert_info = "NTFY_TOPIC not set"

    return {
        "healthy": healthy,
        "deals": deals_cnt,
        "flyers": flyers_cnt,
        "gas": gas_cnt,
        "problems": problems,
        "alert_sent": alert_sent,
        "alert_info": alert_info,
    }


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


_FLYER_SHORT_LABELS = {
    "Rouses Markets": "Rouses",
    "Neco's Family Market": "Neco's",
    "Save A Lot": "SaveALot",
    "Froogle's": "Froogle's",
    "Greer's CashSaver": "Greer's",
    "Ollie's Bargain Outlet": "Ollie's",
    "Tractor Supply": "TSC",
    "Dollar General": "DG",
    "Winn-Dixie": "Winn-Dixie",
    "Dick's Sporting Goods": "Dick's",
    "Office Depot / OfficeMax": "OfficeDepot",
    "O'Reilly Auto Parts": "O'Reilly",
    "Advance Auto Parts": "Advance",
    "Academy Sports": "Academy",
    "Ace Hardware": "Ace",
}

_FLYER_MONITOR_CORE = [
    "Rouses Markets",
    "Aldi",
    "Walmart",
    "Dollar General",
    "Greer's CashSaver",
    "Neco's Family Market",
    "Froogle's",
    "Save A Lot",
    "Ollie's Bargain Outlet",
    "Tractor Supply",
    "Lowe's",
    "Home Depot",
    "Target",
]


def format_flyers_status_footer(db: DealsDB, config: Dict[str, Any]) -> str:
    """Build a compact 1-line [FLYERS] status footer showing fetched item counts per store."""
    rows = db.conn.execute(
        """
        SELECT store, COUNT(DISTINCT lower(item_name)) AS cnt
        FROM (
            SELECT store, item_name FROM price_history
            WHERE source = 'flyer' AND observed_at >= datetime('now', '-14 days')
            UNION ALL
            SELECT store, COALESCE(item_name, title) AS item_name FROM deals_found
            WHERE source = 'flyer' AND found_at >= datetime('now', '-14 days')
        )
        GROUP BY store
        """
    ).fetchall()
    counts: Dict[str, int] = {str(r["store"]): int(r["cnt"]) for r in rows}

    # Show core monitored stores (so any 0 is immediately visible) + top extra active retail stores
    ordered: List[str] = []
    for st in _FLYER_MONITOR_CORE:
        ordered.append(st)
    extras = sorted(
        (st for st in counts.keys() if st not in ordered and counts[st] > 0),
        key=lambda s: (-counts[s], s),
    )
    ordered.extend(extras[:3])

    parts = [f"{_FLYER_SHORT_LABELS.get(st, st)}: {counts.get(st, 0)}" for st in ordered]
    return "[FLYERS] " + " | ".join(parts)


def generate_report(
    db: DealsDB,
    config: Dict[str, Any],
    as_of: Optional[datetime] = None,
) -> str:
    """Build a compact (< 25 lines) Gulf Coast Deals summary report."""
    loc = config.get("location", {})
    zip_code = loc.get("home_zip", loc.get("primary_zip", "39560"))
    loc_name = loc.get("name", "MS Gulf Coast (25-30 mi radius)")
    drop_fee_pct = get_azure_drop_fee_pct(config) * 100.0

    lines: List[str] = [
        f"=== GULF COAST DEALS | {loc_name} | Home {zip_code} ===",
    ]

    # 1. Cheapest Gas ranked by NET $/gal after rewards with City/ZIP — max 3 lines
    lines.append("[GAS GULF COAST (NET AFTER REWARDS)]")
    gas_rows = db.conn.execute(
        """
        SELECT store, brand, raw_price, effective_price, unit_price, metadata_json
        FROM price_history
        WHERE source = 'gas'
        ORDER BY observed_at DESC, unit_price ASC
        """
    ).fetchall()
    best_gas: Dict[str, Any] = {}
    for r in gas_rows:
        ftype = str(r["brand"] or "regular").lower()
        if ftype not in best_gas or float(r["unit_price"]) < float(best_gas[ftype]["unit_price"]):
            best_gas[ftype] = r
    if best_gas:
        for ftype in ("regular", "diesel"):
            if ftype not in best_gas:
                continue
            r = best_gas[ftype]
            meta = json.loads(r["metadata_json"] or "{}")
            net_p = float(r["unit_price"])
            pump_p = float(meta.get("pump_price", r["raw_price"]))
            r_note = str(meta.get("reward_note") or "").strip()
            st_city = str(meta.get("city") or "").split(",")[0].strip()
            st_zip = str(meta.get("zip") or zip_code).strip()
            loc_tag = f"{st_city} {st_zip}".strip()
            avg = meta.get("area_avg")
            detail_parts = [p for p in (loc_tag, f"pump ${pump_p:.2f} {r_note}".strip() if r_note and net_p < pump_p else "") if p]
            detail_s = f" ({', '.join(detail_parts)})" if detail_parts else ""
            avg_s = f" vs ${float(avg):.2f} avg" if avg else ""
            lines.append(f"  {ftype.title()}: ${net_p:.2f} net @ {_truncate(r['store'], 18)}{detail_s}{avg_s}")
    else:
        lines.append("  No gas data collected yet (run ./manage.sh run)")

    # 2. Azure Standard (+8.5% drop fee) vs Local Unit-Price Winners — top 3 (4 lines)
    lines.append(f"[AZURE (+{drop_fee_pct:.1f}% FEE) vs LOCAL WINNERS]")
    comp_rows = db.conn.execute(
        """
        SELECT s.canonical_name, cm.local_store, cm.local_unit_price,
               cm.compare_store, cm.compare_unit_price, cm.unit, cm.savings_pct, cm.winner
        FROM comparable_matches cm
        JOIN staples s ON s.id = cm.staple_id
        WHERE cm.compare_store = 'Azure Standard'
        ORDER BY cm.savings_pct DESC
        LIMIT 3
        """
    ).fetchall()
    if comp_rows:
        for r in comp_rows:
            u = r["unit"]
            spct = float(r["savings_pct"])
            win_tag = "AZURE" if r["winner"] == "Azure Standard" else r["local_store"].upper()
            sign = "-" if spct >= 0 else "+"
            lines.append(
                f"  {_truncate(r['canonical_name'].title(), 18)}: "
                f"Az ${float(r['compare_unit_price']):.2f}/{u} vs {r['local_store']} ${float(r['local_unit_price']):.2f}/{u} "
                f"({sign}{abs(spct):.0f}% -> {win_tag})"
            )
    else:
        lines.append("  No Azure vs local comparisons yet (import receipts + run)")

    # 3. Top Active Coupons & Promo Codes — top 4 (5 lines)
    lines.append("[ACTIVE COUPONS & PROMO CODES]")
    coupon_rows = db.conn.execute(
        """
        SELECT store, code, discount_summary, min_spend, expires_at
        FROM coupons
        WHERE expires_at IS NULL OR TRIM(expires_at) = '' OR substr(expires_at, 1, 10) >= date('now')
        ORDER BY
            CASE WHEN expires_at IS NULL OR TRIM(expires_at) = '' THEN 1 ELSE 0 END ASC,
            substr(expires_at, 1, 10) ASC,
            fetched_at DESC
        LIMIT 4
        """
    ).fetchall()
    if coupon_rows:
        for r in coupon_rows:
            spend_s = ""
            if r["min_spend"] is not None:
                ms = float(r["min_spend"])
                ms_str = f"${int(ms)}" if ms.is_integer() else f"${ms:.2f}"
                if ms_str not in str(r["discount_summary"]):
                    spend_s = f" (min {ms_str})"
            exp_s = f" exp {r['expires_at']}" if r["expires_at"] else ""
            lines.append(
                f"  [{r['store']}] {_truncate(r['discount_summary'], 34)}{spend_s} [{r['code']}]{exp_s}"
            )
    else:
        lines.append("  No active coupons cached yet")

    # 4. Top Big-Deal Clearance, Markdown, [TODAY ONLY] & Auto Rebate Hits — top 5 across stores (6 lines)
    lines.append("[BIG DEALS & CLEARANCE]")
    candidate_deals = db.conn.execute(
        """
        SELECT source, store, category, title, price, discount_pct, score, tags_json, is_itc, is_watchlist
        FROM deals_found
        WHERE category != 'restaurant'
          AND (source IN ('rss_deals', 'harbor_freight', 'flyer', 'ace_hardware') OR (source = 'matcher' AND category = 'auto'))
          AND (is_big_deal = 1 OR is_watchlist = 1)
          AND tags_json NOT LIKE '%suppressed-fake-discount%'
        ORDER BY score DESC, COALESCE(discount_pct, 0) DESC, found_at DESC
        LIMIT 30
        """
    ).fetchall()
    deal_rows: List[Any] = []
    store_counts: Dict[str, int] = {}
    for r in candidate_deals:
        st = str(r["store"])
        if store_counts.get(st, 0) >= 1:
            continue
        deal_rows.append(r)
        store_counts[st] = store_counts.get(st, 0) + 1
        if len(deal_rows) >= 5:
            break
    if len(deal_rows) < 5:
        for r in candidate_deals:
            if r not in deal_rows:
                deal_rows.append(r)
                if len(deal_rows) >= 5:
                    break
    if deal_rows:
        high_priority_order = (
            "hd-penny-out(.01)",
            "hd-final-markdown(.03)",
            "hd-final-markdown(.04)",
            "hd-mid-clearance(.06)",
            "local-gulf-coast",
            "TODAY-ONLY",
            "high-signal-clearance",
            "auto-rebate-stack",
            "ATL",
            "ITC",
            "below-target",
        )
        for r in deal_rows:
            raw_tags = [t for t in json.loads(r["tags_json"] or "[]") if t not in ("watchlist", "deep-60%+", "circular")]
            raw_tags.sort(key=lambda t: (high_priority_order.index(t) if t in high_priority_order else 99, t))
            priority_tags = raw_tags[:2]
            tag_s = f"({','.join(priority_tags)})" if priority_tags else ""
            price_s = f"${float(r['price']):.2f}" if r["price"] is not None else ""
            disc_s = f"-{float(r['discount_pct']):.0f}%" if r["discount_pct"] else ""
            wl = "*" if r["is_watchlist"] else ""
            clean_title = r["title"]
            badge_prefix = ""
            for b in ("[TODAY ONLY] ", "[ATL] "):
                if clean_title.startswith(b):
                    badge_prefix = b
                    clean_title = clean_title[len(b):]
                    break
            prefix = f"{r['store']}:"
            if clean_title.lower().startswith(prefix.lower()):
                clean_title = clean_title[len(prefix):].strip()
            display_t = f"{badge_prefix}{clean_title}"
            parts = [p for p in (f"{wl}[{r['store']}]", _truncate(display_t, 38), price_s, disc_s, tag_s) if p]
            lines.append("  " + " ".join(parts))
    else:
        lines.append("  No big-deal clearance hits cached")

    # 5. High-Signal Restaurant Steals — strictly capped at 0-2 highlights
    max_rest = min(2, int(config.get("collectors", {}).get("rss_deals", {}).get("restaurant_deals", {}).get("max_report_items", 2)))
    if max_rest > 0:
        rest_rows = db.conn.execute(
            """
            SELECT store, title, price, score, tags_json
            FROM deals_found
            WHERE category = 'restaurant'
            ORDER BY score DESC, found_at DESC
            LIMIT ?
            """,
            (max_rest,),
        ).fetchall()
        if rest_rows:
            lines.append("[RESTAURANT STEALS]")
            for r in rest_rows:
                tags = [t for t in json.loads(r["tags_json"] or "[]") if t != "restaurant-steal"][:2]
                tag_s = f"({','.join(tags)})" if tags else ""
                clean_t = r["title"]
                prefix = f"{r['store']}:"
                if clean_t.lower().startswith(prefix.lower()):
                    clean_t = clean_t[len(prefix):].strip()
                parts = [p for p in (f"[{r['store']}]", _truncate(clean_t, 44), tag_s) if p]
                lines.append("  " + " ".join(parts))

    # 6. Compact 1-line [FLYERS] status footer + tracking-span DB summary (strictly < 25 lines total)
    lines.append(format_flyers_status_footer(db, config))
    win = db.get_tracking_window_info(config, as_of=as_of)
    counts = {
        "staples": db.conn.execute("SELECT COUNT(*) FROM staples").fetchone()[0],
        "coupons": db.conn.execute("SELECT COUNT(*) FROM coupons").fetchone()[0],
        "deals": db.conn.execute("SELECT COUNT(*) FROM deals_found").fetchone()[0],
        "alerts": db.conn.execute("SELECT COUNT(*) FROM alerts_sent").fetchone()[0],
    }
    lines.append(
        f"Summary: {win['label']} | {counts['staples']} staples | {counts['coupons']} coupons | "
        f"{counts['deals']} deals | {counts['alerts']} deduped"
    )
    pages_url = resolve_github_pages_url(config)
    if pages_url and len(lines) < 24:
        lines.append(f"Full list: {pages_url}")

    if len(lines) >= 25:
        lines = lines[:24]
    return "\n".join(lines)


def generate_basket(
    db: DealsDB,
    config: Dict[str, Any],
    min_savings_pct: Optional[float] = None,
    as_of: Optional[datetime] = None,
) -> str:
    """Build the Azure Standard drop-cutoff basket listing only winning staples."""
    stores_cfg = config.get("stores", {})
    drop_fee_pct = get_azure_drop_fee_pct(config)
    cutoff_str = str(stores_cfg.get("azure_drop_cutoff_date") or "").strip()
    threshold = (
        float(min_savings_pct)
        if min_savings_pct is not None
        else float(stores_cfg.get("azure_basket_min_savings_pct", 10.0))
    )

    countdown = ""
    if cutoff_str:
        try:
            ref = (as_of or datetime.now(timezone.utc)).date()
            cutoff_date = datetime.strptime(cutoff_str[:10], "%Y-%m-%d").date()
            delta_days = (cutoff_date - ref).days
            if delta_days > 0:
                countdown = f" ({delta_days}d left)"
            elif delta_days == 0:
                countdown = " (TODAY!)"
            else:
                countdown = f" ({abs(delta_days)}d past — update azure_drop_cutoff_date)"
        except ValueError:
            pass

    rows = db.conn.execute(
        """
        SELECT s.canonical_name, cm.local_store, cm.local_unit_price,
               cm.compare_item, cm.compare_base_price, cm.compare_effective_price,
               cm.compare_unit_price, cm.unit, cm.savings_per_unit, cm.savings_pct
        FROM comparable_matches cm
        JOIN staples s ON s.id = cm.staple_id
        WHERE cm.compare_store = 'Azure Standard'
          AND cm.winner = 'Azure Standard'
          AND cm.savings_pct >= ?
        ORDER BY cm.savings_pct DESC
        """,
        (threshold,),
    ).fetchall()

    header_cutoff = f"Cutoff: {cutoff_str}{countdown}" if cutoff_str else "Cutoff: not set"
    lines: List[str] = [
        f"=== AZURE STANDARD DROP BASKET (+{drop_fee_pct * 100:.1f}% Fee) | {header_cutoff} ===",
        f"Filter: Azure beats local retail baseline by >= {threshold:.0f}%",
    ]

    if not rows:
        lines.append("  No staples currently beat local retail by the threshold. Run ./manage.sh import && ./manage.sh run.")
        return "\n".join(lines)

    total_base = 0.0
    total_eff = 0.0
    total_local_equiv = 0.0

    for r in rows:
        item = str(r["compare_item"])
        unit = str(r["unit"])
        pack = parse_pack_size(item)
        qty_in_unit = convert_quantity(pack.total_quantity, pack.unit, unit) or pack.total_quantity

        base_p = float(r["compare_base_price"])
        eff_p = float(r["compare_effective_price"])
        local_equiv = round(float(r["local_unit_price"]) * qty_in_unit, 2)
        pack_savings = round(local_equiv - eff_p, 2)

        total_base += base_p
        total_eff += eff_p
        total_local_equiv += local_equiv

        lines.append(
            f"  - {_truncate(item, 42)} | "
            f"Eff ${eff_p:.2f} (${float(r['compare_unit_price']):.2f}/{unit} vs ${float(r['local_unit_price']):.2f} {r['local_store']}) | "
            f"Save ${pack_savings:.2f} (-{float(r['savings_pct']):.0f}%)"
        )

    total_fee = round(total_eff - total_base, 2)
    total_savings = round(total_local_equiv - total_eff, 2)
    total_pct = round((total_savings / total_local_equiv) * 100.0, 1) if total_local_equiv > 0 else 0.0

    lines.append(
        f"Totals ({len(rows)} items): Base ${total_base:.2f} + Drop Fee ${total_fee:.2f} = "
        f"${total_eff:.2f} vs Local ${total_local_equiv:.2f} -> Est. Savings: ${total_savings:.2f} (-{total_pct:.1f}%)"
    )
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Gulf Coast Deals Pipeline CLI")
    parser.add_argument("--config", type=str, default=None, help="Path to config.yaml")
    parser.add_argument("--db", type=str, default=None, help="Override SQLite deals.db path")

    sub = parser.add_subparsers(dest="command", required=True)

    p_imp = sub.add_parser("import", help="Import Walmart/Sam's receipts from data/receipts/")
    p_imp.add_argument("--receipts-dir", type=str, default=None)

    p_run = sub.add_parser("run", help="Run collectors, matcher, pruning, and deduplicated notifier")
    p_run.add_argument(
        "--fixtures",
        nargs="?",
        const=str(DEFAULT_FIXTURES_DIR),
        default=None,
        help="Parse local snapshot fixtures instead of live HTTP (for offline/demo runs)",
    )
    p_run.add_argument(
        "--only",
        type=str,
        default=None,
        help="Comma-separated subset of collectors (e.g. rss_deals or gas,flyers,azure,harbor_freight,coupons)",
    )
    p_run.add_argument("--console-alerts", action="store_true", help="Print new alerts to stdout")
    p_run.add_argument("--no-html", action="store_true", help="Skip regenerating index.html")
    p_run.add_argument("--no-publish", action="store_true", help="Skip pushing public index.html to GitHub Pages")
    p_run.add_argument("--no-imessage", action="store_true", help="Skip sending daily iMessage summary")
    p_run.add_argument("--force-imessage", action="store_true", help="Send iMessage summary even if already sent today")

    sub.add_parser("report", help="Print compact (<25 lines) Gulf Coast Deals summary")

    p_basket = sub.add_parser("basket", help="Print Azure Standard drop-cutoff basket & estimated savings")
    p_basket.add_argument(
        "--min-savings",
        type=float,
        default=None,
        help="Minimum % savings vs local baseline (defaults to config stores.azure_basket_min_savings_pct)",
    )

    p_html = sub.add_parser("html", help="Generate public index.html + personal private.html to iCloud Drive & data/")
    p_html.add_argument("--public-only", action="store_true", help="Write public index.html only (for GitHub Actions)")
    p_html.add_argument("--out", type=str, default=None, help="Output path for public index.html (e.g. docs/index.html)")

    sub.add_parser("publish", help="Copy public index.html to GitHub Pages repo docs/ and commit/push if changed")

    p_chk = sub.add_parser("check-alerts", help="Poll fast deal feeds and push new high-signal deals via ntfy.sh")
    p_chk.add_argument("--no-fetch", action="store_true", help="Skip live collector poll and only check unalerted DB rows")
    p_chk.add_argument("--no-html", action="store_true", help="Skip regenerating HTML dashboard (preserves daily docs/index.html)")
    p_chk.add_argument("--max-pushes", type=int, default=8, help="Max ntfy pushes per cycle")
    p_chk.add_argument("--public-only", action="store_true", help="Write only public HTML (for GitHub Actions)")
    p_chk.add_argument("--out", type=str, default=None, help="Output path for public HTML (e.g. docs/index.html)")

    sub.add_parser("ntfy-summary", help="Push concise daily summary report via ntfy.sh with GitHub Pages Click link")
    sub.add_parser("health-check", help="Alert via ntfy.sh if total extracted deals or flyers dropped to 0")
    sub.add_parser("notify-test", help="Send a test ping via both osascript iMessage and ntfy.sh")

    args = parser.parse_args(argv)
    config = load_config(args.config)
    db_path = resolve_db_path(config, db_path=args.db)

    if args.command == "import":
        with DealsDB(db_path) as db:
            stats = import_receipts(db, config, receipts_dir=args.receipts_dir)
        print(
            f"Imported {stats['lines_parsed']} receipt lines from {stats['files_processed']} files "
            f"({stats['rows_inserted']} new records, {stats['staples_updated']} staples updated)."
        )
        return 0

    if args.command == "run":
        fx_dir = Path(args.fixtures) if args.fixtures else None
        only_list = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
        result = run_pipeline(
            config,
            db_path=db_path,
            fixtures_dir=fx_dir,
            emit_console_alerts=args.console_alerts,
            only_collectors=only_list,
            write_html=not args.no_html,
            publish_pages=(not args.no_publish and not args.no_html and fx_dir is None),
            send_imessage_summary=(not args.no_imessage and fx_dir is None and not only_list),
            force_imessage=args.force_imessage,
        )
        for c in result["collectors"]:
            err_note = f" ({len(c.get('errors', []))} warnings)" if c.get("errors") else ""
            print(f"  [{c['collector']}] status={c['status']} saved={c.get('saved', 0)}{err_note}")
        m = result["matcher"]
        p = result["prune"]
        a = result["alerts"]
        print(
            f"  [matcher] comparisons={m['comparisons_written']} deals={m['deals_flagged']} "
            f"azure_winners={m['azure_winners']} atl={m.get('atl_flagged', 0)} "
            f"suppressed={m.get('fake_suppressed', 0)} auto_rebates={m.get('auto_rebates_stacked', 0)}"
        )
        print(f"  [prune] expired_coupons={p['coupons_pruned']} old_deals={p['deals_pruned']}")
        print(
            f"  [notifier] sent={a['sent']} urgent={a.get('urgent_sent', 0)} "
            f"deduped={a['skipped_duplicates']}"
        )
        if result.get("html"):
            h = result["html"]
            print(
                f"  [html] wrote {len(h['written'])} file(s) "
                f"(public={h['bytes']}B, private={h.get('private_bytes', 0)}B)"
            )
        if result.get("publish"):
            pub = result["publish"]
            err_s = f" error={pub['error']}" if pub.get("error") else ""
            print(f"  [publish] status={pub['status']} published={pub['published']}{err_s}")
        if result.get("imessage"):
            im = result["imessage"]
            if im.get("skipped"):
                print(f"  [imessage] skipped ({im.get('reason')})")
            else:
                print(f"  [imessage] sent={im['sent']} failed={im['failed']}")
        return 0

    if args.command == "report":
        with DealsDB(db_path) as db:
            db.seed_from_config(config)
            print(generate_report(db, config))
        return 0

    if args.command == "basket":
        with DealsDB(db_path) as db:
            db.seed_from_config(config)
            print(generate_basket(db, config, min_savings_pct=args.min_savings))
        return 0

    if args.command == "html":
        out_path = Path(args.out) if args.out else None
        with DealsDB(db_path) as db:
            db.seed_from_config(config)
            classify_deals_in_db(db, config)
            footer = format_flyers_status_footer(db, config)
            h = write_dashboard_files(
                db,
                config,
                flyers_footer=footer,
                public_only=args.public_only,
                public_out_path=out_path,
            )
        for path in h["written"]:
            print(f"  wrote {path}")
        for err in h["errors"]:
            print(f"  warning: {err}", file=sys.stderr)
        print(f"Dashboards generated (public={h['bytes']}B, private={h.get('private_bytes', 0)}B).")
        return 0

    if args.command == "publish":
        with DealsDB(db_path) as db:
            db.seed_from_config(config)
            footer = format_flyers_status_footer(db, config)
            h = write_dashboard_files(db, config, flyers_footer=footer)
        pub = publish_to_github_pages(config, public_html_path=Path(h["public_path"]))
        err_s = f" error={pub['error']}" if pub.get("error") else ""
        url_s = f" url={pub['url']}" if pub.get("url") else ""
        print(f"  [publish] status={pub['status']} published={pub['published']}{url_s}{err_s}")
        return 0 if pub["status"] in ("published", "unchanged", "skipped") else 1

    if args.command == "check-alerts":
        setup_logging(config)
        if not args.no_fetch:
            run_pipeline(
                config,
                db_path=db_path,
                only_collectors=["rss_deals", "harbor_freight"],
                write_html=(not args.no_html and not args.public_only),
                publish_pages=False,
                send_imessage_summary=False,
            )
        with DealsDB(db_path) as db:
            if args.public_only and not args.no_html:
                footer = format_flyers_status_footer(db, config)
                out_path = Path(args.out) if args.out else None
                write_dashboard_files(
                    db, config, flyers_footer=footer, public_only=True, public_out_path=out_path
                )
            res = check_and_push_ntfy_alerts(db, config, max_pushes=args.max_pushes)
        if res.get("reason"):
            print(f"  [check-alerts] skipped ({res['reason']})")
        else:
            print(
                f"  [check-alerts] pushed={res['pushed']} failed={res['failed']} "
                f"candidates={res['candidates']} skipped_persisted={res.get('skipped_persisted', 0)}"
            )
        return 0

    if args.command == "ntfy-summary":
        with DealsDB(db_path) as db:
            db.seed_from_config(config)
            report_text = generate_report(db, config)
        res = send_daily_ntfy_summary(report_text, config)
        if res.get("skipped"):
            print(f"  [ntfy-summary] skipped ({res.get('info')})")
            return 0
        print(f"  [ntfy-summary] ok={res['ok']} info={res['info']} click={res.get('click_url')}")
        return 0 if res["ok"] else 1

    if args.command == "health-check":
        with DealsDB(db_path) as db:
            res = run_health_check(db, config, notify=True)
        status = "ok" if res["healthy"] else "ALERT"
        print(
            f"  [health-check] status={status} deals={res['deals']} flyers={res['flyers']} "
            f"gas={res['gas']} alert_sent={res['alert_sent']}"
        )
        return 0

    if args.command == "notify-test":
        res = send_test_notifications(config)
        im = res["imessage"]
        nf = res["ntfy"]
        if im.get("skipped"):
            print(f"  [imessage] skipped ({im.get('reason')})")
        else:
            err_s = f" errors={im['errors']}" if im.get("errors") else ""
            print(f"  [imessage] sent={im['sent']} failed={im['failed']}{err_s}")
        print(f"  [ntfy] ok={nf['ok']} info={nf['info']}")
        return 0 if (nf["ok"] or im.get("sent", 0) > 0) else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
