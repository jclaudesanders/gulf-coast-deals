"""Harbor Freight public coupon & Inside Track Club (ITC) collector.

Polls public coupon/promo pages on go.harborfreight.com and hfqpdb.com, parses
active item coupons, ITC deals, promo/regular prices, discount percentages,
coupon codes, SKUs, and expiration dates. Flags deep discounts (>= 25%-40% off)
and watched tool SKUs from config.yaml.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from collectors.common import fetch_urls_parallel, fetch_with_retry, load_fixture_file, strip_html
from db import DealsDB, utc_now_iso

logger = logging.getLogger("gulf_coast_deals.collectors.harbor_freight")


@dataclass
class HFCoupon:
    title: str
    promo_price: Optional[float] = None
    regular_price: Optional[float] = None
    discount_pct: Optional[float] = None
    coupon_code: Optional[str] = None
    skus: List[str] = field(default_factory=list)
    expires_at: Optional[str] = None
    is_itc: bool = False
    source_site: str = "go.harborfreight.com"
    url: str = ""

    def compute_discount_pct(self) -> Optional[float]:
        if self.discount_pct is not None:
            return round(self.discount_pct, 1)
        if self.promo_price is not None and self.regular_price and self.regular_price > self.promo_price:
            return round(((self.regular_price - self.promo_price) / self.regular_price) * 100.0, 1)
        return None


_EXP_DATE_RE = re.compile(
    r"(?:valid\s+(?:through|thru|until)|exp(?:ires|iration)?\.?:?)\s*"
    r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})",
    re.IGNORECASE,
)
_COUPON_CODE_RE = re.compile(
    r"(?:coupon(?:\s+code)?|code|promo(?:\s+code)?)\s*[:#]?\s*([A-Z0-9]{5,12})\b",
    re.IGNORECASE,
)
_SKU_RE = re.compile(r"(?:item|sku|#)\s*[:#]?\s*(\d{5,6}(?:\s*[,/&]\s*\d{5,6})*)", re.IGNORECASE)
_PCT_OFF_RE = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%\s*off", re.IGNORECASE)
_SAVE_DOLLARS_RE = re.compile(r"save\s*\$(\d+(?:\.\d{2})?)", re.IGNORECASE)
_REG_PRICE_RE = re.compile(
    r"(?:reg(?:ular)?\.?|compare\s+(?:at|to)|was|normally|orig(?:inal)?\.?)\s*[:$]?\s*\$(\d+(?:\.\d{2})?)",
    re.IGNORECASE,
)
_PROMO_PRICE_RE = re.compile(
    r"(?:now|sale|promo|itc|coupon\s+price|for\s+only|only)?\s*\$(\d+(?:\.\d{2})?)",
    re.IGNORECASE,
)


def normalize_exp_date(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = raw.strip().replace(",", "")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return cleaned[:20]


def _extract_coupon_fields(block_html: str, source_site: str, default_url: str) -> Optional[HFCoupon]:
    text = strip_html(block_html)
    if len(text) < 8:
        return None

    # Title: prefer heading tag or data-title / alt text if present
    title_m = re.search(r"<h[1-5][^>]*>(.*?)</h[1-5]>", block_html, re.IGNORECASE | re.DOTALL)
    if title_m:
        title = strip_html(title_m.group(1))
    else:
        alt_m = re.search(r'(?:data-title|title|alt)="([^"]{5,160})"', block_html, re.IGNORECASE)
        if alt_m:
            title = strip_html(alt_m.group(1))
        else:
            title = re.split(r"\$|coupon|code|valid|exp|item|sku", text, maxsplit=1, flags=re.IGNORECASE)[0].strip(" -|:")

    if not title or len(title) < 4:
        return None

    is_itc = bool(re.search(r"\b(?:inside\s+track\s+club|itc\s+member|itc\s+deal|itc\b)", text, re.IGNORECASE))

    # Extract regular/compare price first
    reg_price = None
    reg_m = _REG_PRICE_RE.search(text)
    if reg_m:
        reg_price = float(reg_m.group(1))

    # Extract promo price (exclude the regular price match)
    promo_price = None
    text_wo_reg = _REG_PRICE_RE.sub(" ", text)
    text_wo_save = _SAVE_DOLLARS_RE.sub(" ", text_wo_reg)
    prices = [float(p) for p in re.findall(r"\$(\d+(?:\.\d{2})?)", text_wo_save)]
    if prices:
        promo_price = min(prices)
    if reg_price is None and len(prices) >= 2:
        reg_price = max(prices)

    # Check "Save $X" to infer regular price if only promo price is shown
    save_m = _SAVE_DOLLARS_RE.search(text)
    if save_m and promo_price is not None and reg_price is None:
        reg_price = round(promo_price + float(save_m.group(1)), 2)

    # Discount percentage
    disc_pct = None
    pct_m = _PCT_OFF_RE.search(text)
    if pct_m:
        disc_pct = float(pct_m.group(1))
    elif promo_price is not None and reg_price and reg_price > promo_price:
        disc_pct = round(((reg_price - promo_price) / reg_price) * 100.0, 1)

    # Coupon code
    code = None
    code_m = _COUPON_CODE_RE.search(text)
    if code_m:
        candidate = code_m.group(1).upper()
        if candidate not in ("COUPON", "ONLINE", "STORE", "VALID", "MEMBER"):
            code = candidate

    # SKUs (5-6 digit Harbor Freight item numbers)
    skus: List[str] = []
    for sku_m in _SKU_RE.finditer(text):
        for token in re.findall(r"\d{5,6}", sku_m.group(1)):
            if token not in skus and token != code:
                skus.append(token)

    # Expiration date
    exp_m = _EXP_DATE_RE.search(text)
    expires_at = normalize_exp_date(exp_m.group(1)) if exp_m else None

    href_m = re.search(r'href="(https?://[^"]+|/[^"]+)"', block_html, re.IGNORECASE)
    url = default_url
    if href_m:
        href = href_m.group(1)
        if href.startswith("/"):
            base = "https://go.harborfreight.com" if "harborfreight" in source_site else "https://www.hfqpdb.com"
            url = f"{base}{href}"
        else:
            url = href

    if promo_price is None and disc_pct is None and not code:
        return None
    if "/expired/" in url.lower():
        return None

    return HFCoupon(
        title=title[:140],
        promo_price=round(promo_price, 2) if promo_price is not None else None,
        regular_price=round(reg_price, 2) if reg_price is not None else None,
        discount_pct=round(disc_pct, 1) if disc_pct is not None else None,
        coupon_code=code,
        skus=skus,
        expires_at=expires_at,
        is_itc=is_itc,
        source_site=source_site,
        url=url,
    )


def parse_go_harborfreight_html(html_text: str, source_url: str = "https://go.harborfreight.com/cpi/digital/coupons/") -> List[HFCoupon]:
    """Parse go.harborfreight.com coupon cards."""
    coupons: List[HFCoupon] = []
    block_re = re.compile(
        r'<(?:article|div|li)[^>]+class="[^"]*(?:coupon|promo-card|deal-card|itc-card|post)[^"]*"[^>]*>(.*?)</(?:article|div|li)>',
        re.IGNORECASE | re.DOTALL,
    )
    for m in block_re.finditer(html_text):
        c = _extract_coupon_fields(m.group(1), "go.harborfreight.com", source_url)
        if c:
            coupons.append(c)
    return _dedupe_coupons(coupons)


def parse_hfqpdb_html(html_text: str, source_url: str = "https://www.hfqpdb.com/") -> List[HFCoupon]:
    """Parse hfqpdb.com coupon rows / cards."""
    coupons: List[HFCoupon] = []
    block_re = re.compile(
        r'<(?:tr|div|article)[^>]+class="[^"]*(?:coupon|item|deal|card|row)[^"]*"[^>]*>(.*?)</(?:tr|div|article)>',
        re.IGNORECASE | re.DOTALL,
    )
    for m in block_re.finditer(html_text):
        c = _extract_coupon_fields(m.group(1), "hfqpdb.com", source_url)
        if c:
            coupons.append(c)
    return _dedupe_coupons(coupons)


def _dedupe_coupons(coupons: List[HFCoupon]) -> List[HFCoupon]:
    seen = set()
    unique: List[HFCoupon] = []
    for c in coupons:
        key = (c.title.lower(), c.promo_price, c.coupon_code or "", tuple(c.skus))
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def collect_harbor_freight(
    db: DealsDB,
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Poll go.harborfreight.com and hfqpdb.com, flagging >=25%-40% off and watched SKUs."""
    hf_cfg = config.get("collectors", {}).get("harbor_freight", {})
    if not hf_cfg.get("enabled", True):
        return {"collector": "harbor_freight", "status": "disabled", "saved": 0}

    min_disc = float(hf_cfg.get("min_discount_pct", 25.0))
    deep_disc = float(hf_cfg.get("deep_discount_pct", 40.0))
    urls = hf_cfg.get("urls", {})
    watched_map = {
        str(w["sku"]).strip(): w for w in hf_cfg.get("watched_skus", []) if w.get("sku")
    }

    errors: List[str] = []
    coupons: List[HFCoupon] = []

    # Fetch go.harborfreight.com and hfqpdb.com in parallel when live
    go_fixture = load_fixture_file(fixtures_dir, "hf_go_coupons.html")
    qpdb_fixture = load_fixture_file(fixtures_dir, "hf_hfqpdb.html")
    if go_fixture is not None:
        coupons.extend(parse_go_harborfreight_html(go_fixture))
    if qpdb_fixture is not None:
        coupons.extend(parse_hfqpdb_html(qpdb_fixture))

    if go_fixture is None or qpdb_fixture is None:
        live_targets: List[tuple[str, str]] = []
        if go_fixture is None:
            if urls.get("official_coupons"):
                live_targets.append(("official_coupons", urls["official_coupons"]))
            elif urls.get("official_home"):
                live_targets.append(("official_home", urls["official_home"]))
        if qpdb_fixture is None and urls.get("hfqpdb"):
            live_targets.append(("hfqpdb", urls["hfqpdb"]))

        if live_targets:
            specs = [{"url": u} for _, u in live_targets]
            go_found = False
            for (key, u), res in zip(live_targets, fetch_urls_parallel(specs, config, logger=logger)):
                if res.ok:
                    if key == "hfqpdb":
                        coupons.extend(parse_hfqpdb_html(res.text, source_url=u))
                    else:
                        parsed = parse_go_harborfreight_html(res.text, source_url=u)
                        coupons.extend(parsed)
                        if parsed:
                            go_found = True
                else:
                    errors.append(f"HF({key}): {res.error}")
            # Fallback to official_home if official_coupons yielded 0 items
            if go_fixture is None and not go_found and urls.get("official_home") and urls.get("official_coupons"):
                res_home = fetch_with_retry(urls["official_home"], config, logger=logger)
                if res_home.ok:
                    coupons.extend(parse_go_harborfreight_html(res_home.text, source_url=urls["official_home"]))
                else:
                    errors.append(f"HF(official_home): {res_home.error}")

    saved = 0
    flagged = 0

    for c in _dedupe_coupons(coupons):
        disc = c.compute_discount_pct()
        matched_skus = [s for s in c.skus if s in watched_map]
        is_watched = bool(matched_skus)
        target_hit = False
        for s in matched_skus:
            t_price = watched_map[s].get("target_price")
            if t_price is not None and c.promo_price is not None and c.promo_price <= float(t_price):
                target_hit = True

        tags: List[str] = []
        if c.is_itc:
            tags.append("ITC")
        if disc is not None and disc >= deep_disc:
            tags.append("deep-40%+")
        elif disc is not None and disc >= min_disc:
            tags.append("25%+-off")
        if is_watched:
            tags.append("watched-sku")
        if target_hit:
            tags.append("below-target")

        is_big = bool((disc is not None and disc >= min_disc) or is_watched or target_hit)
        if not is_big and not c.is_itc:
            continue

        sku_str = ",".join(c.skus) if c.skus else None
        if c.promo_price is not None:
            db.record_price(
                item_name=c.title,
                store="Harbor Freight",
                brand="Harbor Freight",
                category="tools",
                raw_price=c.promo_price,
                effective_price=c.promo_price,
                pack_size=1.0,
                pack_unit="ea",
                normalized_unit="ea",
                unit_price=c.promo_price,
                observed_at=utc_now_iso(),
                source="harbor_freight",
                url=c.url,
                metadata={"sku": sku_str, "regular_price": c.regular_price, "is_itc": c.is_itc},
            )

        db.upsert_deal(
            source="harbor_freight",
            store="Harbor Freight",
            category="tools",
            title=c.title,
            item_name=c.title,
            price=c.promo_price,
            regular_price=c.regular_price,
            discount_pct=disc,
            coupon_code=c.coupon_code,
            sku=sku_str,
            expires_at=c.expires_at,
            is_itc=c.is_itc,
            is_big_deal=is_big,
            is_watchlist=is_watched,
            score=int(disc or 0) + (30 if is_watched else 0),
            tags=tags,
            url=c.url,
            raw={
                "source_site": c.source_site,
                "skus": c.skus,
                "target_hit": target_hit,
            },
        )
        saved += 1
        if is_big:
            flagged += 1

    return {
        "collector": "harbor_freight",
        "status": "ok" if saved > 0 or not errors else "degraded",
        "saved": saved,
        "flagged": flagged,
        "errors": errors,
    }
