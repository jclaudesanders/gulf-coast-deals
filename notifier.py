"""Deduplicated local alert notifier, safe argv iMessage summary, and ntfy.sh pushes.

Supports:
  1. Daily summary via macOS Messages.app (`osascript` with `on run argv` so $,
     quotes, and newlines never break quoting) using IMESSAGE_RECIPIENTS from .env.
  2. Instant deal-drop push via ntfy.sh (NTFY_TOPIC from .env) with store, item,
     price, % off, and Click link, tracking `alerted_at` in deals.db so each
     brand-new high-signal deal (.01/.03/.04/.06 endings, >= 60% off, or a
     tracked staple below baseline) only alerts once.
  3. Local alert log deduplication via alerts_sent.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from collectors.common import is_date_expired_cst, is_expired_text_or_url, resolve_deal_url
from dashboard import is_expired_url, sanitize_url
from db import DealsDB, PROJECT_ROOT, utc_now_iso
from units import calculate_unit_price, parse_pack_size

logger = logging.getLogger("gulf_coast_deals.notifier")

DEFAULT_ALERTED_IDS_PATH = PROJECT_ROOT / "data" / "alerted_ids.json"


def load_alerted_ids(path: Optional[Path] = None, max_age_days: int = 45) -> Dict[str, str]:
    """Load persisted {deal_hash: alerted_at_iso} map, auto-pruning entries older than max_age_days."""
    target = path or DEFAULT_ALERTED_IDS_PATH
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
    except (OSError, ValueError):
        return {}

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    cleaned: Dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str) and v >= cutoff:
            cleaned[k] = v
    return cleaned


def save_alerted_ids(alerted: Dict[str, str], path: Optional[Path] = None) -> None:
    target = path or DEFAULT_ALERTED_IDS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(alerted, indent=2, sort_keys=True) + "\n", encoding="utf-8")

# Passes recipient (item 1) and message text (item 2) via argv so $, quotes, and newlines are 100% safe
_IMESSAGE_APPLESCRIPT = """on run argv
    set targetHandle to item 1 of argv
    set msgText to item 2 of argv
    tell application "Messages"
        set targetService to 1st account whose service type = iMessage
        set targetBuddy to participant targetHandle of targetService
        send msgText to targetBuddy
    end tell
end run"""


def load_env_file(env_path: Optional[Path]) -> Dict[str, str]:
    """Minimal stdlib .env parser (never overrides already-set process env vars)."""
    values: Dict[str, str] = {}
    if not env_path or not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def _resolve_env_map(config: Dict[str, Any]) -> Dict[str, str]:
    env_rel = config.get("notifier", {}).get("env_file", ".env")
    env_path = Path(env_rel) if Path(env_rel).is_absolute() else PROJECT_ROOT / env_rel
    return load_env_file(env_path)


def resolve_ntfy_url(config: Dict[str, Any]) -> Optional[str]:
    """Resolve optional ntfy.sh endpoint from process env or .env file."""
    file_env = _resolve_env_map(config)
    full_url = os.environ.get("NTFY_URL") or file_env.get("NTFY_URL")
    if full_url:
        return full_url.strip()
    topic = os.environ.get("NTFY_TOPIC") or file_env.get("NTFY_TOPIC")
    if topic:
        clean_topic = topic.strip().lstrip("/")
        return f"https://ntfy.sh/{clean_topic}"
    return None


def resolve_imessage_recipients(config: Dict[str, Any]) -> List[str]:
    """Read comma-separated IMESSAGE_RECIPIENTS strictly from env / .env (never config.yaml)."""
    file_env = _resolve_env_map(config)
    raw = os.environ.get("IMESSAGE_RECIPIENTS") or file_env.get("IMESSAGE_RECIPIENTS") or ""
    return [r.strip() for r in raw.split(",") if r.strip()]


def resolve_github_pages_url(config: Dict[str, Any]) -> Optional[str]:
    """Read public GITHUB_PAGES_URL from env / .env."""
    file_env = _resolve_env_map(config)
    raw = (os.environ.get("GITHUB_PAGES_URL") or file_env.get("GITHUB_PAGES_URL") or "").strip()
    return raw or None


def _convert_unit_price_for_target(
    unit_price: Optional[float],
    unit_name: Optional[str],
    target_unit: str,
) -> Optional[float]:
    """Convert an item's unit_price to the target's unit (lb/oz/qt/gal/ea) when compatible."""
    if unit_price is None or unit_price <= 0:
        return None
    u = str(unit_name or "").strip().lower().lstrip("/").rstrip(".")
    tu = str(target_unit or "").strip().lower().lstrip("/").rstrip(".")
    if not tu or tu == "ea":
        return float(unit_price) if u in ("", "ea", "each", "pkg", "ct") else None
    if u == tu:
        return float(unit_price)
    # Weight conversions
    if u == "oz" and tu == "lb":
        return round(float(unit_price) * 16.0, 4)
    if u == "lb" and tu == "oz":
        return round(float(unit_price) / 16.0, 4)
    # Volume conversions (especially motor oil: qt <-> gal <-> fl_oz)
    if u == "gal" and tu == "qt":
        return round(float(unit_price) / 4.0, 4)
    if u == "qt" and tu == "gal":
        return round(float(unit_price) * 4.0, 4)
    if u in ("fl_oz", "fl oz", "oz") and tu == "qt":
        return round(float(unit_price) * 32.0, 4)
    return None


def match_price_target(deal: Dict[str, Any], config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return matching non-personal price_targets entry if deal meets keyword & max_price threshold.

    Compares normalized unit price ($/lb, $/qt, etc.) when the target specifies a unit,
    converting pack sizes parsed from the title when unit_price is absent on the deal row.
    """
    targets = config.get("price_targets") or []
    if not targets:
        return None

    text = f"{deal.get('title') or ''} {deal.get('item_name') or ''}".strip()
    if not text:
        return None
    text_low = text.lower()

    raw_price = float(deal["price"]) if deal.get("price") is not None else None
    deal_unit_price = float(deal["unit_price"]) if deal.get("unit_price") is not None else None
    deal_unit = str(deal.get("unit") or "").strip().lower()

    for rule in targets:
        if not isinstance(rule, dict):
            continue
        keywords = [str(k).strip().lower() for k in (rule.get("keywords") or []) if str(k).strip()]
        if not keywords:
            continue
        if not any(re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", text_low) for kw in keywords):
            continue
        excludes = [str(k).strip().lower() for k in (rule.get("exclude_keywords") or []) if str(k).strip()]
        if any(re.search(rf"(?<!\w){re.escape(ex)}(?!\w)", text_low) for ex in excludes):
            continue

        try:
            max_price = float(rule["max_price"])
        except (KeyError, TypeError, ValueError):
            continue
        if max_price <= 0:
            continue

        target_unit = str(rule.get("unit") or "ea").strip().lower().lstrip("/").rstrip(".")
        compare_price: Optional[float] = None

        if target_unit in ("", "ea", "each"):
            if raw_price is not None and raw_price > 0:
                compare_price = raw_price
            elif deal_unit_price is not None and deal_unit_price > 0 and deal_unit in ("", "ea", "each"):
                compare_price = deal_unit_price
        else:
            # 1. Try existing deal unit_price first
            compare_price = _convert_unit_price_for_target(deal_unit_price, deal_unit, target_unit)
            # 2. Otherwise parse pack size from title (e.g., "5 qt" or "3 lb") with raw_price
            if compare_price is None and raw_price is not None and raw_price > 0:
                pack = parse_pack_size(text)
                if pack and pack.unit and pack.unit != "ea":
                    u_price, norm_u, _ = calculate_unit_price(raw_price, pack, target_unit=target_unit)
                    compare_price = _convert_unit_price_for_target(u_price, norm_u, target_unit)
                elif target_unit == "lb" and re.search(r"(?:/\s*lb\b|per\s+lb\b)", text_low):
                    compare_price = raw_price
                elif target_unit == "qt" and re.search(r"(?:/\s*qt\b|per\s+qt\b|per\s+quart\b)", text_low):
                    compare_price = raw_price

        if compare_price is not None and 0 < compare_price <= max_price:
            return {
                "target_name": str(rule.get("name") or keywords[0]),
                "max_price": max_price,
                "unit": target_unit or "ea",
                "matched_price": round(compare_price, 2),
            }

    return None


def is_urgent_steal(deal: Dict[str, Any], config: Dict[str, Any]) -> bool:
    """Return True for high-signal steals warranting instant ntfy.sh alert.

    Triggers on:
      - Home Depot markdown/penny endings (.01, .03, .04, .06) or penny/price mistake
      - >= 60% off clearance / deal drop
      - Tracked staple below baseline (source == 'matcher' and staple_id present)
      - Watched Harbor Freight SKU below target price
      - Non-personal price_targets match at or below max_price
    """
    noti_cfg = config.get("notifier", {})
    urgent_min_disc = float(noti_cfg.get("urgent_min_discount_pct", 60.0))

    tags = {str(t).lower() for t in json.loads(deal.get("tags_json") or "[]")}
    if "suppressed-fake-discount" in tags:
        return False

    title_low = str(deal.get("title") or "").lower()
    source = str(deal.get("source") or "").lower()
    disc = float(deal["discount_pct"]) if deal.get("discount_pct") is not None else 0.0

    # 0. Configured price_targets hit (e.g., ribeye <= $8.99/lb, 5W-30 <= $4.50/qt)
    if match_price_target(deal, config) is not None:
        return True

    # 1. Home Depot markdown/penny endings (.01/.03/.04/.06) or penny/price mistake
    if any(
        t in tags
        for t in (
            "hd-penny-out(.01)",
            "hd-final-markdown(.03)",
            "hd-final-markdown(.04)",
            "hd-mid-clearance(.06)",
            "penny",
            "price mistake",
        )
    ) or "price mistake" in title_low or "penny item" in title_low or "penny-out" in title_low:
        return True

    # 2. Watched Harbor Freight SKU below target price
    if source == "harbor_freight" and "below-target" in tags and int(deal.get("is_watchlist") or 0) == 1:
        return True

    # 3. Tracked staple below baseline
    if source == "matcher" and deal.get("staple_id") is not None and disc >= 10.0:
        return True

    # 4. >= 60% off deal / clearance drop
    if disc >= urgent_min_disc:
        return True

    return False


def send_imessage(recipient: str, message: str) -> tuple[bool, str]:
    """Send an iMessage safely using osascript argv (safe for $, quotes, and newlines)."""
    if sys.platform != "darwin":
        return False, "non-macOS platform"
    try:
        proc = subprocess.run(
            ["osascript", "-e", _IMESSAGE_APPLESCRIPT, recipient, message],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            return True, "ok"
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        logger.warning("iMessage send to %s failed: %s", recipient, err)
        return False, err
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("iMessage osascript error: %s", exc)
        return False, str(exc)


def send_daily_imessage_summary(
    report_text: str,
    config: Dict[str, Any],
    *,
    db: Optional[DealsDB] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Send concise daily report to each recipient in IMESSAGE_RECIPIENTS via osascript."""
    recipients = resolve_imessage_recipients(config)
    if not recipients:
        return {"sent": 0, "failed": 0, "skipped": True, "reason": "no IMESSAGE_RECIPIENTS in .env"}

    today_key = f"daily-imessage-summary-{datetime.now().astimezone().strftime('%Y-%m-%d')}"
    if db is not None and not force and db.was_alert_sent(today_key, window_hours=20):
        return {"sent": 0, "failed": 0, "skipped": True, "reason": "already sent today"}

    sent = 0
    failed = 0
    errors: List[str] = []
    for recipient in recipients:
        ok, info = send_imessage(recipient, report_text)
        if ok:
            sent += 1
        else:
            failed += 1
            errors.append(info)

    if db is not None and sent > 0:
        db.record_alert_sent(
            dedup_key=today_key,
            summary=f"Daily iMessage summary sent to {sent} recipient(s)",
            channel="imessage",
        )

    return {"sent": sent, "failed": failed, "skipped": False, "errors": errors}


def send_macos_notification(title: str, message: str) -> bool:
    """Trigger a native macOS Notification Center alert via osascript argv."""
    if sys.platform != "darwin":
        return False
    script = 'on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run'
    try:
        subprocess.run(["osascript", "-e", script, title, message], check=True, capture_output=True, timeout=5)
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("macOS osascript notification failed: %s", exc)
        return False


def send_ntfy_push(
    title: str,
    message: str,
    ntfy_url: str,
    *,
    click_url: Optional[str] = None,
    priority: str = "high",
    tags: str = "rotating_light,money_with_wings",
) -> tuple[bool, str]:
    """Send an HTTP POST push via ntfy.sh with optional Click link."""
    # HTTP header values must be latin-1 safe
    safe_title = title.encode("ascii", errors="ignore").decode("ascii").strip() or "Gulf Coast Deal"
    headers = {
        "Title": safe_title[:120],
        "Priority": priority,
        "Tags": tags,
    }
    if click_url and click_url.startswith(("http://", "https://")):
        headers["Click"] = click_url
    try:
        resp = requests.post(
            ntfy_url,
            data=message.encode("utf-8"),
            headers=headers,
            timeout=8,
        )
        if 200 <= resp.status_code < 300:
            return True, f"HTTP {resp.status_code}"
        return False, f"HTTP {resp.status_code}: {resp.text[:120]}"
    except requests.RequestException as exc:
        logger.warning("ntfy.sh push failed (gracefully skipped): %s", exc)
        return False, str(exc)


def format_ntfy_deal_payload(
    deal: Dict[str, Any],
    *,
    target_match: Optional[Dict[str, Any]] = None,
) -> tuple[str, str, str]:
    """Return (title, body, priority) for a high-signal deal ntfy.sh push."""
    store = str(deal.get("store") or "Deal")
    item = str(deal.get("title") or deal.get("item_name") or "Special")
    disc = f"{float(deal['discount_pct']):.0f}% off" if deal.get("discount_pct") else ""
    if target_match:
        tu = target_match["unit"]
        price_str = (
            f"${float(target_match['matched_price']):.2f}/{tu}"
            if tu and tu != "ea"
            else f"${float(target_match['matched_price']):.2f}"
        )
        if deal.get("price") is not None and tu and tu != "ea":
            price_str += f" (${float(deal['price']):.2f} total)"
    elif deal.get("unit_price") is not None and deal.get("unit"):
        price_str = f"${float(deal['unit_price']):.2f}/{deal['unit']}"
        if deal.get("price") is not None:
            price_str += f" (${float(deal['price']):.2f} total)"
    elif deal.get("price") is not None:
        price_str = f"${float(deal['price']):.2f}"
    else:
        price_str = "Promo"

    tags = {str(t).lower() for t in json.loads(deal.get("tags_json") or "[]")}
    priority = "urgent" if ("hd-penny-out(.01)" in tags or "penny" in tags) else "high"
    label = f"TARGET HIT: {target_match['target_name']}" if target_match else (disc or "Deal Drop")
    title = f"[{store}] {label} — {price_str}"
    body_parts = [f"Store: {store}", f"Item: {item}", f"Price: {price_str}"]
    if target_match:
        tu = target_match["unit"]
        thresh = f"${float(target_match['max_price']):.2f}/{tu}" if tu and tu != "ea" else f"${float(target_match['max_price']):.2f}"
        body_parts.append(f"Target: {target_match['target_name']} <= {thresh}")
    if disc:
        body_parts.append(f"Discount: {disc}")
    if deal.get("coupon_code"):
        body_parts.append(f"Code: {deal['coupon_code']}")
    return title, "\n".join(body_parts), priority


def check_and_push_ntfy_alerts(
    db: DealsDB,
    config: Dict[str, Any],
    *,
    max_pushes: int = 8,
    alerted_ids_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Push unalerted high-signal deals to ntfy.sh and persist alerted_at + alerted_ids.json."""
    ntfy_url = resolve_ntfy_url(config)
    if not ntfy_url:
        return {"pushed": 0, "skipped": 0, "reason": "NTFY_TOPIC not set in .env"}

    fallback_click_url = resolve_github_pages_url(config)
    max_age_days = int(config.get("retention", {}).get("deals_max_age_days", 45))
    ids_path = alerted_ids_path or DEFAULT_ALERTED_IDS_PATH
    persisted = load_alerted_ids(ids_path, max_age_days=max_age_days)
    persisted_dirty = False

    rows = db.conn.execute(
        """
        SELECT * FROM deals_found
        WHERE alerted_at IS NULL
          AND tags_json NOT LIKE '%suppressed-fake-discount%'
        ORDER BY COALESCE(discount_pct, 0) DESC, score DESC, found_at DESC
        """
    ).fetchall()

    pushed = 0
    failed = 0
    evaluated = 0
    skipped_persisted = 0
    now = utc_now_iso()

    for row in rows:
        deal = dict(row)
        deal_hash = str(deal.get("deal_hash") or build_dedup_key(deal))
        if deal_hash in persisted:
            db.mark_deal_alerted(int(deal["id"]), alerted_at=persisted[deal_hash])
            skipped_persisted += 1
            continue
        if is_expired_url(deal.get("url")) or is_date_expired_cst(deal.get("expires_at")) or is_expired_text_or_url(deal.get("title"), deal.get("url")):
            continue
        target_hit = match_price_target(deal, config)
        if not target_hit and not is_urgent_steal(deal, config):
            continue
        evaluated += 1
        if pushed >= max_pushes:
            break

        title, body, priority = format_ntfy_deal_payload(deal, target_match=target_hit)
        deal_store = str(deal.get("store") or "")
        deal_title = str(deal.get("title") or "")
        click_target = (
            sanitize_url(deal.get("url"), store=deal_store)
            or resolve_deal_url(deal_store, deal_title, deal.get("url"))
            or fallback_click_url
        )
        ok, _ = send_ntfy_push(
            title,
            body,
            ntfy_url,
            click_url=click_target,
            priority=priority,
        )
        if ok:
            db.mark_deal_alerted(int(deal["id"]), alerted_at=now)
            persisted[deal_hash] = now
            persisted_dirty = True
            pushed += 1
        else:
            failed += 1

    if persisted_dirty or ids_path.exists():
        save_alerted_ids(persisted, ids_path)

    return {
        "pushed": pushed,
        "failed": failed,
        "candidates": evaluated,
        "skipped_persisted": skipped_persisted,
        "ntfy_url": ntfy_url,
    }


def send_daily_ntfy_summary(
    report_text: str,
    config: Dict[str, Any],
) -> Dict[str, Any]:
    """Push the concise daily summary report via ntfy.sh with the GitHub Pages Click link."""
    ntfy_url = resolve_ntfy_url(config)
    if not ntfy_url:
        return {"ok": False, "skipped": True, "info": "NTFY_TOPIC not set"}
    pages_url = resolve_github_pages_url(config)
    stamp = datetime.now().astimezone().strftime("%b %d")
    ok, info = send_ntfy_push(
        f"Gulf Coast Deals Daily ({stamp})",
        report_text,
        ntfy_url,
        click_url=pages_url,
        priority="default",
        tags="newspaper,shopping_cart",
    )
    return {"ok": ok, "skipped": False, "info": info, "click_url": pages_url}


def send_test_notifications(config: Dict[str, Any]) -> Dict[str, Any]:
    """Send a single test ping via both osascript iMessage and ntfy.sh."""
    stamp = datetime.now().astimezone().strftime("%b %d %I:%M %p")
    test_msg = f"Gulf Coast Deals test ping ({stamp}): iMessage + ntfy alerts are live! ($0.01 check, 'quotes' ok)"

    imsg_res = send_daily_imessage_summary(test_msg, config, db=None, force=True)

    ntfy_url = resolve_ntfy_url(config)
    pages_url = resolve_github_pages_url(config)
    if ntfy_url:
        ok, info = send_ntfy_push(
            "Gulf Coast Deals Test Ping",
            f"Store: Gulf Coast Deals\nItem: Test Notification ({stamp})\nPrice: $0.00 | 100% off",
            ntfy_url,
            click_url=pages_url or "https://slickdeals.net/",
            priority="default",
            tags="white_check_mark,tada",
        )
        ntfy_res = {"ok": ok, "info": info, "url": ntfy_url}
    else:
        ntfy_res = {"ok": False, "info": "NTFY_TOPIC not set in .env", "url": None}

    return {"imessage": imsg_res, "ntfy": ntfy_res}


def build_dedup_key(deal: Dict[str, Any]) -> str:
    """Deterministic dedup key preventing repeat log alerts for the same deal."""
    source = str(deal.get("source", "")).lower()
    store = str(deal.get("store", "")).lower()
    sku = str(deal.get("sku") or "").lower()
    code = str(deal.get("coupon_code") or "").lower()
    item = " ".join(str(deal.get("item_name") or deal.get("title") or "").lower().split())[:100]
    price_part = (
        f"{float(deal['unit_price']):.2f}/{deal.get('unit') or 'ea'}"
        if deal.get("unit_price") is not None
        else (f"{float(deal['price']):.2f}" if deal.get("price") is not None else "na")
    )
    raw = f"{source}|{store}|{sku}|{code}|{item}|{price_part}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def format_alert_line(deal: Dict[str, Any]) -> str:
    store = deal.get("store", "Unknown")
    title = deal.get("title", "")[:90]
    disc = f"{float(deal['discount_pct']):.0f}% off" if deal.get("discount_pct") else ""
    if deal.get("unit_price") is not None and deal.get("unit"):
        price_str = f"${float(deal['unit_price']):.2f}/{deal['unit']}"
    elif deal.get("price") is not None:
        price_str = f"${float(deal['price']):.2f}"
    else:
        price_str = ""
    parts = [p for p in (f"[{store}]", title, price_str, disc) if p]
    return " | ".join(parts)


def dispatch_alerts(
    db: DealsDB,
    config: Dict[str, Any],
    *,
    emit_console: bool = False,
) -> Dict[str, Any]:
    """Log deduplicated alerts to alerts.log and alerts_sent (instant ntfy runs via check-alerts)."""
    dedup_hours = int(config.get("matcher", {}).get("dedup_window_hours", 72))
    noti_cfg = config.get("notifier", {})
    log_rel = noti_cfg.get("log_file", config.get("logging", {}).get("alerts_log", "logs/alerts.log"))
    alerts_log_path = Path(log_rel) if Path(log_rel).is_absolute() else PROJECT_ROOT / log_rel
    alerts_log_path.parent.mkdir(parents=True, exist_ok=True)
    webhook_url = str(noti_cfg.get("webhook_url") or "").strip()
    instant_macos = bool(noti_cfg.get("instant_macos", False))

    rows = db.conn.execute(
        """
        SELECT * FROM deals_found
        WHERE is_big_deal = 1 OR is_watchlist = 1 OR source = 'matcher'
        ORDER BY discount_pct DESC, score DESC, found_at DESC
        """
    ).fetchall()

    sent_count = 0
    urgent_count = 0
    skipped_duplicates = 0
    sent_messages: List[str] = []

    for row in rows:
        deal = dict(row)
        tags = {str(t).lower() for t in json.loads(deal.get("tags_json") or "[]")}
        if "suppressed-fake-discount" in tags:
            continue

        dedup_key = build_dedup_key(deal)
        if db.was_alert_sent(dedup_key, window_hours=dedup_hours):
            skipped_duplicates += 1
            continue

        msg = format_alert_line(deal)
        urgent = is_urgent_steal(deal, config)
        prefix = "URGENT " if urgent else ""
        sent_messages.append(msg)

        with open(alerts_log_path, "a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{msg}\n")

        if emit_console and noti_cfg.get("console", True):
            print(f"{prefix}ALERT: {msg}")

        channels = ["log"]
        if emit_console:
            channels.append("console")

        if urgent:
            urgent_count += 1
            if instant_macos and send_macos_notification("Gulf Coast Deal Steal", msg):
                channels.append("macos")

        if webhook_url:
            try:
                requests.post(
                    webhook_url,
                    json={"text": msg, "urgent": urgent, "deal": json.loads(deal.get("raw_json") or "{}")},
                    timeout=5,
                )
                channels.append("webhook")
            except requests.RequestException as exc:
                logger.warning("Webhook delivery failed (gracefully skipped): %s", exc)

        db.record_alert_sent(
            dedup_key=dedup_key,
            summary=msg,
            deal_id=int(deal["id"]),
            channel="+".join(channels),
        )
        sent_count += 1

    return {
        "sent": sent_count,
        "urgent_sent": urgent_count,
        "skipped_duplicates": skipped_duplicates,
        "messages": sent_messages,
    }
