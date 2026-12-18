"""Active coupons & promo codes collector across the 11 Gulf Coast target stores.

Pulls active promo codes, % off coupons, $X off $Y thresholds, and expiration
dates from public coupon RSS/HTML feeds and Slickdeals RSS for:
  Harbor Freight, AutoZone, O'Reilly Auto Parts, Advance Auto Parts, Lowe's,
  Home Depot, Michaels, Best Buy, Academy Sports, Walmart, and Sam's Club.
Explicitly excludes HomeGoods and T.J. Maxx.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from collectors.common import fetch_urls_parallel, fetch_with_retry, load_fixture_file, strip_html
from collectors.rss_deals import detect_allowed_store, is_excluded_store, parse_rss_xml
from db import DealsDB, utc_now_iso

logger = logging.getLogger("gulf_coast_deals.collectors.coupons")

_CODE_STOPWORDS = {
    "CODE",
    "PROMO",
    "COUPON",
    "ONLINE",
    "STORE",
    "INSTORE",
    "VALID",
    "EXPIRES",
    "EXPIRED",
    "OFF",
    "THE",
    "FOR",
    "AND",
    "WITH",
    "YOUR",
    "ORDER",
    "ORDERS",
    "ITEMS",
    "SELECT",
    "FREE",
    "SHIPPING",
    "DEAL",
    "DEALS",
    "SAVE",
    "DISCOUNT",
    "TODAY",
    "ONLY",
    "MEMBER",
    "MEMBERS",
    "CLIP",
    "APPLY",
    "CHECKOUT",
}

# Match explicit promo/coupon code mentions:
#   "promo code OIL20", "coupon code: SAVE-25", "use code 'WINTER15'", "w/ code 44812901"
_EXPLICIT_CODE_RE = re.compile(
    r"""(?:promo(?:\s+code)?|coupon(?:\s+code)?|use\s+code|w/\s*code|with\s+code|code)\s*[:=#]?\s*["'`\[]?([A-Z0-9][A-Z0-9\-]{3,19})["'`\]]?""",
    re.IGNORECASE,
)

# Match "$X off $Y" or "$X off orders of $Y+"
_DOLLAR_OFF_SPEND_RE = re.compile(
    r"\$(\d+(?:\.\d{2})?)\s*off\s*(?:your\s+|any\s+|an\s+|select\s+)?(?:orders?\s*(?:of\s*)?|purchases?\s*(?:of\s*)?|when\s+you\s+spend\s+)?\$(\d+(?:,\d{3})*(?:\.\d{2})?)\+?",
    re.IGNORECASE,
)

# Match standalone "$X off"
_DOLLAR_OFF_RE = re.compile(
    r"\$(\d+(?:\.\d{2})?)\s*off(?:\s+([^.,;|(\n]{3,40}))?",
    re.IGNORECASE,
)

# Match "X% off" optionally followed by a short qualifier
_PCT_OFF_RE = re.compile(
    r"(\d{1,2}(?:\.\d+)?)\s*%\s*off(?:\s+([^.,;|(\n]{3,45}))?",
    re.IGNORECASE,
)

# Standalone minimum-spend threshold (e.g. "min spend $75", "orders $100+", "spend $50+", "on $75+")
_MIN_SPEND_RE = re.compile(
    r"(?:min(?:imum)?\.?\s*(?:spend|purchase|order)|orders?\s*(?:of\s*|over\s*)?|when\s+you\s+spend|spend|on\s+(?:orders?\s*(?:of\s*)?)?)\s*\$(\d+(?:,\d{3})*(?:\.\d{2})?)\+?",
    re.IGNORECASE,
)

# Expiration date extraction
_EXPIRES_RE = re.compile(
    r"(?:exp(?:ires|ired|iration)?\.?|valid\s+(?:through|thru|until)|ends(?:\s+on)?|good\s+(?:through|thru))\s*[:#]?\s*"
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})",
    re.IGNORECASE,
)


@dataclass
class ParsedCoupon:
    store: str
    code: str
    discount_summary: str
    min_spend: Optional[float] = None
    expires_at: Optional[str] = None
    source_url: str = ""


def normalize_coupon_date(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = raw.strip().replace(",", "")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def extract_promo_code(text: str) -> Optional[str]:
    """Extract an explicit promo/coupon code from text, ignoring common English words."""
    for m in _EXPLICIT_CODE_RE.finditer(text):
        token = m.group(1).strip().strip("-").upper()
        if len(token) < 4 or token in _CODE_STOPWORDS:
            continue
        # Reject pure lowercase English words that happened to match case-insensitively
        orig = m.group(1).strip().strip("-")
        if orig.islower() and orig.isalpha():
            continue
        # Valid promo codes typically contain a digit OR are all-uppercase letters/hyphens
        if any(ch.isdigit() for ch in token) or orig.isupper():
            return token
    return None


def extract_discount_and_min_spend(text: str) -> Tuple[Optional[str], Optional[float]]:
    """Extract a concise discount_summary and optional numeric min_spend."""
    min_spend: Optional[float] = None

    # 1. "$X off $Y+" pattern (captures both discount and min_spend cleanly)
    m_ds = _DOLLAR_OFF_SPEND_RE.search(text)
    if m_ds:
        off_amt = m_ds.group(1)
        spend_val = float(m_ds.group(2).replace(",", ""))
        min_spend = round(spend_val, 2)
        spend_label = f"${int(spend_val)}" if spend_val.is_integer() else f"${spend_val:.2f}"
        return f"${off_amt} off {spend_label}+", min_spend

    # Look for standalone min_spend anywhere in the text
    m_ms = _MIN_SPEND_RE.search(text)
    if m_ms:
        min_spend = round(float(m_ms.group(1).replace(",", "")), 2)

    # 2. "X% off ..." pattern
    m_pct = _PCT_OFF_RE.search(text)
    if m_pct:
        pct = m_pct.group(1)
        tail = (m_pct.group(2) or "").strip(" -:")
        # Trim trailing promo/code/exp noise from qualifier
        tail = re.split(r"(?<!\w)(?:w/|with|code|promo|coupon|exp|valid|ends)(?!\w)", tail, maxsplit=1, flags=re.IGNORECASE)[0].strip(" -:")
        if tail and len(tail) <= 32:
            summary = f"{pct}% off {tail}"
        else:
            summary = f"{pct}% off"
        if min_spend and f"${int(min_spend)}" not in summary:
            spend_label = f"${int(min_spend)}" if min_spend.is_integer() else f"${min_spend:.2f}"
            summary = f"{summary} ({spend_label}+)"
        return summary[:80], min_spend

    # 3. "$X off ..." pattern
    m_do = _DOLLAR_OFF_RE.search(text)
    if m_do:
        amt = m_do.group(1)
        tail = (m_do.group(2) or "").strip(" -:")
        tail = re.split(r"(?<!\w)(?:w/|with|code|promo|coupon|exp|valid|ends)(?!\w)", tail, maxsplit=1, flags=re.IGNORECASE)[0].strip(" -:")
        summary = f"${amt} off {tail}".strip() if tail and len(tail) <= 32 else f"${amt} off"
        return summary[:80], min_spend

    return None, min_spend


def parse_coupon_text(
    title: str,
    description: str,
    source_url: str,
    *,
    allowed_stores: Optional[List[str]] = None,
    excluded_stores: Optional[List[str]] = None,
    store_hint: Optional[str] = None,
) -> Optional[ParsedCoupon]:
    """Parse a single RSS item or HTML coupon card into a ParsedCoupon."""
    combined = f"{title} {description}".strip()
    if not combined:
        return None

    # Strictly reject HomeGoods, T.J. Maxx, etc.
    if is_excluded_store(combined, extra_excluded=excluded_stores):
        return None

    store = detect_allowed_store(combined, allowed_stores=allowed_stores) or store_hint
    if not store:
        return None
    if allowed_stores and store.lower() not in {s.lower() for s in allowed_stores}:
        return None

    code = extract_promo_code(combined)
    discount_summary, min_spend = extract_discount_and_min_spend(combined)

    # Support Target Circle & Ace Rewards digital offers (no alphanumeric promo code required)
    is_target_circle = store == "Target" and bool(re.search(r"\btarget\s+circle\b|\bcircle\s+(?:offer|deal|bonus)\b", combined, re.IGNORECASE))
    is_ace_rewards = store == "Ace Hardware" and bool(re.search(r"\bace\s+rewards\b|\brewards\s+members?\b", combined, re.IGNORECASE))

    # Must have either an explicit promo code, Target Circle / Ace Rewards offer, or a structured coupon discount
    has_coupon_cue = bool(re.search(r"\b(?:coupon|promo\s*code|voucher|code|target\s+circle|circle\s+offer|ace\s+rewards|rewards\s+member)\b", combined, re.IGNORECASE))
    if not code and not (discount_summary and has_coupon_cue):
        return None

    if not discount_summary:
        # Derive compact summary from title without the store prefix
        cleaned_title = re.sub(rf"^{re.escape(store)}\s*[:\-–]\s*", "", title, flags=re.IGNORECASE).strip()
        discount_summary = cleaned_title[:80] or "Promo Code Discount"

    exp_m = _EXPIRES_RE.search(combined)
    expires_at = normalize_coupon_date(exp_m.group(1)) if exp_m else None

    default_code = "TARGET-CIRCLE" if is_target_circle else ("ACE-REWARDS" if is_ace_rewards else "CLIP-COUPON")
    return ParsedCoupon(
        store=store,
        code=code or default_code,
        discount_summary=discount_summary,
        min_spend=min_spend,
        expires_at=expires_at,
        source_url=source_url,
    )


def parse_coupons_rss(
    xml_text: str,
    *,
    allowed_stores: Optional[List[str]] = None,
    excluded_stores: Optional[List[str]] = None,
    default_url: str = "",
) -> List[ParsedCoupon]:
    entries = parse_rss_xml(xml_text)
    results: List[ParsedCoupon] = []
    for entry in entries:
        c = parse_coupon_text(
            title=entry.get("title", ""),
            description=entry.get("description", ""),
            source_url=entry.get("link") or default_url,
            allowed_stores=allowed_stores,
            excluded_stores=excluded_stores,
        )
        if c:
            results.append(c)
    return _dedupe_parsed(results)


def parse_coupons_html(
    html_text: str,
    *,
    source_url: str = "",
    store_hint: Optional[str] = None,
    allowed_stores: Optional[List[str]] = None,
    excluded_stores: Optional[List[str]] = None,
) -> List[ParsedCoupon]:
    """Parse coupon cards/rows from public HTML coupon pages."""
    results: List[ParsedCoupon] = []
    card_re = re.compile(
        r'<(?:article|div|li|tr)[^>]+class="[^"]*(?:coupon|promo|voucher|offer|deal-card)[^"]*"[^>]*>(.*?)</(?:article|div|li|tr)>',
        re.IGNORECASE | re.DOTALL,
    )
    for m in card_re.finditer(html_text):
        block = m.group(1)
        h_m = re.search(r"<h[1-5][^>]*>(.*?)</h[1-5]>", block, re.IGNORECASE | re.DOTALL)
        title = strip_html(h_m.group(1)) if h_m else ""
        body = strip_html(block)
        href_m = re.search(r'href="(https?://[^"]+)"', block, re.IGNORECASE)
        link = href_m.group(1) if href_m else source_url
        c = parse_coupon_text(
            title=title or body[:100],
            description=body,
            source_url=link,
            allowed_stores=allowed_stores,
            excluded_stores=excluded_stores,
            store_hint=store_hint,
        )
        if c:
            results.append(c)
    return _dedupe_parsed(results)


def _dedupe_parsed(coupons: List[ParsedCoupon]) -> List[ParsedCoupon]:
    seen = set()
    unique: List[ParsedCoupon] = []
    for c in coupons:
        key = (c.store.lower(), c.code.upper(), c.discount_summary.lower())
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def sync_coupons_from_deals(db: DealsDB, config: Dict[str, Any]) -> int:
    """Cross-populate promo codes & coupons extracted by harbor_freight.py and rss_deals.py into coupons."""
    cfg = config.get("collectors", {}).get("coupons", {})
    allowed = cfg.get("allowed_stores")
    excluded = cfg.get("excluded_stores", [])

    rows = db.conn.execute(
        """
        SELECT source, store, title, price, regular_price, discount_pct,
               coupon_code, expires_at, url, raw_json
        FROM deals_found
        WHERE source IN ('harbor_freight', 'rss_deals')
        ORDER BY found_at DESC
        LIMIT 120
        """
    ).fetchall()

    now = utc_now_iso()
    synced = 0
    for r in rows:
        store = str(r["store"] or "")
        title = str(r["title"] or "")
        raw = json.loads(r["raw_json"] or "{}")
        desc = str(raw.get("description") or "")
        url = str(r["url"] or "")
        explicit_code = str(r["coupon_code"] or "").strip()

        if explicit_code:
            disc_summary, min_spend = extract_discount_and_min_spend(f"{title} {desc}")
            if not disc_summary:
                if r["discount_pct"] and r["price"] is not None:
                    disc_summary = f"{float(r['discount_pct']):.0f}% off {title[:36]} (${float(r['price']):.2f})"
                elif r["price"] is not None:
                    disc_summary = f"${float(r['price']):.2f} {title[:40]}"
                else:
                    disc_summary = title[:60]
            db.upsert_coupon(
                store=store,
                code=explicit_code,
                discount_summary=disc_summary,
                min_spend=min_spend,
                expires_at=r["expires_at"],
                source_url=url,
                fetched_at=now,
            )
            synced += 1
            continue

        parsed = parse_coupon_text(
            title=title,
            description=desc,
            source_url=url,
            allowed_stores=allowed,
            excluded_stores=excluded,
            store_hint=store,
        )
        if parsed:
            db.upsert_coupon(
                store=parsed.store,
                code=parsed.code,
                discount_summary=parsed.discount_summary,
                min_spend=parsed.min_spend,
                expires_at=parsed.expires_at or r["expires_at"],
                source_url=parsed.source_url,
                fetched_at=now,
            )
            synced += 1

    return synced


def collect_coupons(
    db: DealsDB,
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Collect active coupons & promo codes across the 11 stores with retry/backoff."""
    cfg = config.get("collectors", {}).get("coupons", {})
    if not cfg.get("enabled", True):
        return {"collector": "coupons", "status": "disabled", "saved": 0}

    allowed = cfg.get("allowed_stores")
    excluded = cfg.get("excluded_stores", [])
    feeds = cfg.get("feeds", [])
    errors: List[str] = []
    parsed: List[ParsedCoupon] = []

    fixture_xml = load_fixture_file(fixtures_dir, "coupons_rss.xml")
    if fixture_xml is not None:
        parsed.extend(
            parse_coupons_rss(
                fixture_xml,
                allowed_stores=allowed,
                excluded_stores=excluded,
                default_url="https://slickdeals.net/coupons/",
            )
        )
    else:
        valid_feeds = [f for f in feeds if f.get("url")]
        specs = [{"url": f["url"]} for f in valid_feeds]
        for feed, res in zip(valid_feeds, fetch_urls_parallel(specs, config, logger=logger)):
            url = feed["url"]
            name = feed.get("name", url)
            ftype = str(feed.get("type", "rss")).lower()
            store_hint = feed.get("store_hint")
            if not res.ok:
                errors.append(f"Coupons({name}): {res.error}")
                continue
            if ftype == "html":
                parsed.extend(
                    parse_coupons_html(
                        res.text,
                        source_url=url,
                        store_hint=store_hint,
                        allowed_stores=allowed,
                        excluded_stores=excluded,
                    )
                )
            else:
                parsed.extend(
                    parse_coupons_rss(
                        res.text,
                        allowed_stores=allowed,
                        excluded_stores=excluded,
                        default_url=url,
                    )
                )

    now = utc_now_iso()
    saved = 0
    for c in _dedupe_parsed(parsed):
        db.upsert_coupon(
            store=c.store,
            code=c.code,
            discount_summary=c.discount_summary,
            min_spend=c.min_spend,
            expires_at=c.expires_at,
            source_url=c.source_url,
            fetched_at=now,
        )
        saved += 1

    # Also cross-populate active promo codes / coupons discovered by harbor_freight.py and rss_deals.py
    synced_from_deals = sync_coupons_from_deals(db, config)
    saved += synced_from_deals

    return {
        "collector": "coupons",
        "status": "ok" if saved > 0 or not errors else "degraded",
        "saved": saved,
        "synced_from_deals": synced_from_deals,
        "errors": errors,
    }
