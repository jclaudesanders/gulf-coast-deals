"""Ace Hardware Red Hot Buys, Sale & Weekly Ad collector for Gulf Coast (39560).

Data sources & graceful fallback chain:
  1. Direct acehardware.com Red Hot Buys / Sale pages (JSON-LD & product cards)
  2. Ace Hardware weekly/monthly circular via Flipp (ZIP 39560, matching "Ace Hardware" & "Ace")
  3. Optional Apify `moggedhq/ace-hardware-scraper` hook (ONLY when APIFY_API_TOKEN is set)
  4. Rolling public fallback from data/atl_cache.json if all live endpoints block ubuntu-latest

Tags every item under store "Ace Hardware" with accurate category detection
(tools, auto, outdoor, hardware) so they integrate cleanly with docs/index.html
store filter chips and category quick-chips (Tools, Auto, Today Only, etc.).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from atl_cache import DEFAULT_ATL_CACHE_PATH, load_atl_cache
from collectors.common import (
    clean_description,
    fetch_urls_parallel,
    fetch_with_retry,
    is_date_expired_cst,
    is_expired_text_or_url,
    load_fixture_file,
    resolve_deal_url,
    strip_html,
)
from collectors.flyers import normalize_flyer_store, parse_flipp_response
from db import DealsDB, PROJECT_ROOT, utc_now_iso

logger = logging.getLogger("gulf_coast_deals.collectors.ace_hardware")

_ACE_TOOLS_RE = re.compile(
    r"\b(?:dewalt|milwaukee|craftsman|makita|stihl|ego\s+power|stanley|irwin|klein|bosch|dremel|"
    r"drill|driver|impact|saw|wrench|socket|ratchet|screwdriver|bit\s+set|tape\s+measure|"
    r"hammer|plier|clamp|tool\s*(?:set|kit|bag|box)|battery|charger|blower|trimmer|chainsaw|mower|level|flashlight|pen\s+light|work\s+light)\b",
    re.IGNORECASE,
)
_ACE_AUTO_RE = re.compile(
    r"\b(?:antifreeze|coolant|peak|final\s+charge|motor\s+oil|synthetic\s+oil|5w-30|0w-20|10w-30|"
    r"valvoline|mobil\s*1|pennzoil|wiper|car\s+battery|jumper|jump\s+starter|tire\s+inflator|"
    r"auto|automotive|def\s+fluid|windshield|washer\s+fluid|fuel\s+additive|sea\s*foam|wd-40|brake\s+cleaner)\b",
    re.IGNORECASE,
)
_ACE_OUTDOOR_RE = re.compile(
    r"\b(?:weber|traeger|blackstone|big\s+green\s+egg|gozney|ooni|solo\s+stove|yeti|"
    r"grill|griddle|smoker|pellet|charcoal|propane|patio|bird\s+food|fertilizer|mulch|hose|sprinkler|cooler)\b",
    re.IGNORECASE,
)
_ACE_LOW_SIGNAL_RE = re.compile(
    r"\b(?:youtube|gift\s+card|socks?|slippers?|necklaces?|hand\s+soap|candle|ornament|wrapping\s+paper)\b",
    re.IGNORECASE,
)


@dataclass
class AceDeal:
    title: str
    price: float
    regular_price: Optional[float] = None
    discount_pct: Optional[float] = None
    sku: Optional[str] = None
    url: str = "https://www.acehardware.com/red-hot-buys"
    valid_to: Optional[str] = None
    description: str = ""
    is_red_hot_buy: bool = False
    is_cached_fallback: bool = False
    extra_tags: List[str] = field(default_factory=list)


def detect_ace_category(title: str, description: str = "") -> Tuple[str, List[str]]:
    """Classify an Ace Hardware item into (category, tags) for dashboard quick-chips."""
    combined = f"{title} {description}"
    tags: List[str] = []
    if _ACE_AUTO_RE.search(combined):
        tags.append("auto")
        if "oil" in combined.lower() or "coolant" in combined.lower() or "antifreeze" in combined.lower():
            tags.append("auto-maintenance")
        return "auto", tags
    if _ACE_TOOLS_RE.search(combined):
        tags.append("tools")
        return "tools", tags
    if _ACE_OUTDOOR_RE.search(combined):
        tags.append("grill-bbq")
        return "outdoor", tags
    return "hardware", tags


def parse_ace_html(
    html_text: str,
    *,
    source_url: str = "https://www.acehardware.com/red-hot-buys",
    is_red_hot_buy: bool = True,
) -> List[AceDeal]:
    """Parse Ace Hardware Red Hot Buys / Deals from JSON-LD or HTML product cards."""
    deals: List[AceDeal] = []
    if not html_text or not html_text.strip():
        return deals

    # Strategy 1: Schema.org JSON-LD Product / ItemList blocks
    ld_blocks = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    for block in ld_blocks:
        try:
            data = json.loads(block)
        except ValueError:
            continue
        nodes = data if isinstance(data, list) else data.get("itemListElement", [data])
        for node in nodes:
            obj = node.get("item", node) if isinstance(node, dict) else {}
            if not isinstance(obj, dict):
                continue
            if str(obj.get("@type", "")).lower() != "product":
                continue
            title = str(obj.get("name") or "").strip()
            offers = obj.get("offers", {})
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            if not isinstance(offers, dict):
                continue
            price_val = offers.get("price") or offers.get("lowPrice")
            if not title or price_val is None:
                continue
            try:
                price = float(str(price_val).replace("$", "").replace(",", "").strip())
            except ValueError:
                continue
            if price <= 0:
                continue
            reg_val = offers.get("highPrice") or obj.get("regularPrice")
            reg_p = None
            if reg_val is not None:
                try:
                    rp = float(str(reg_val).replace("$", "").replace(",", "").strip())
                    if rp > price:
                        reg_p = round(rp, 2)
                except ValueError:
                    pass
            disc = round(((reg_p - price) / reg_p) * 100.0, 1) if (reg_p and reg_p > price) else None
            url = str(obj.get("url") or offers.get("url") or source_url)
            if url.startswith("/"):
                url = f"https://www.acehardware.com{url}"
            deals.append(
                AceDeal(
                    title=title[:140],
                    price=round(price, 2),
                    regular_price=reg_p,
                    discount_pct=disc,
                    sku=str(obj.get("sku") or "") or None,
                    url=url,
                    description=str(obj.get("description") or "")[:240],
                    is_red_hot_buy=is_red_hot_buy,
                )
            )

    # Strategy 2: HTML product listing cards
    if not deals:
        card_re = re.compile(
            r'<(?:article|div|li)[^>]+class="[^"]*(?:product-card|mz-productlisting|red-hot-buy|product-tile|deal-card)[^"]*"[^>]*>(.*?)</(?:article|div|li)>',
            re.IGNORECASE | re.DOTALL,
        )
        for m in card_re.finditer(html_text):
            block = m.group(1)
            text = strip_html(block)
            if len(text) < 8:
                continue
            prices = [float(p.replace(",", "")) for p in re.findall(r"\$(\d+(?:,\d{3})*(?:\.\d{2})?)", text)]
            prices = [p for p in prices if 0.50 <= p <= 5000.0]
            if not prices:
                continue
            sale_price = min(prices)
            reg_price = max(prices) if len(prices) >= 2 and max(prices) > sale_price else None

            h_m = re.search(r"<h[1-5][^>]*>(.*?)</h[1-5]>", block, re.IGNORECASE | re.DOTALL)
            if h_m:
                title = strip_html(h_m.group(1))
            else:
                a_m = re.search(r"<a[^>]*>(.*?)</a>", block, re.IGNORECASE | re.DOTALL)
                title = strip_html(a_m.group(1)) if a_m else text.split("$")[0].strip(" -|:")
            title = re.sub(r"\s+", " ", title).strip()
            if len(title) < 4:
                continue

            pct_m = re.search(r"(\d{1,2}(?:\.\d+)?)\s*%\s*off", text, re.IGNORECASE)
            disc = float(pct_m.group(1)) if pct_m else (
                round(((reg_price - sale_price) / reg_price) * 100.0, 1) if reg_price else None
            )
            href_m = re.search(r'href=["\']([^"\']+)["\']', block, re.IGNORECASE)
            url = source_url
            if href_m:
                href = href_m.group(1).strip()
                if href.startswith("/"):
                    url = f"https://www.acehardware.com{href}"
                elif href.startswith(("http://", "https://")):
                    url = href

            sku_m = re.search(r"(?:item|sku|#)\s*[:#]?\s*(\d{5,8})\b", text, re.IGNORECASE)
            deals.append(
                AceDeal(
                    title=title[:140],
                    price=round(sale_price, 2),
                    regular_price=round(reg_price, 2) if reg_price else None,
                    discount_pct=round(disc, 1) if disc is not None else None,
                    sku=sku_m.group(1) if sku_m else None,
                    url=url,
                    description=text[:240],
                    is_red_hot_buy=is_red_hot_buy or ("red hot" in text.lower()),
                )
            )

    return _dedupe_ace_deals(deals)


def _dedupe_ace_deals(deals: List[AceDeal]) -> List[AceDeal]:
    seen = set()
    unique: List[AceDeal] = []
    for d in deals:
        key = (re.sub(r"\s+", " ", d.title.lower()).strip(), round(d.price, 2))
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


def _resolve_apify_token(config: Dict[str, Any]) -> Optional[str]:
    """Read optional APIFY_API_TOKEN from process env or .env (off by default when absent)."""
    tok = os.environ.get("APIFY_API_TOKEN", "").strip()
    if tok:
        return tok
    env_rel = config.get("notifier", {}).get("env_file", ".env")
    env_path = Path(env_rel) if Path(env_rel).is_absolute() else PROJECT_ROOT / env_rel
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "APIFY_API_TOKEN":
                val = v.strip().strip('"').strip("'")
                if val:
                    return val
    return None


def fetch_apify_ace_deals(
    config: Dict[str, Any],
    *,
    max_items: int = 25,
) -> Tuple[List[AceDeal], Optional[str]]:
    """Optional hook for Apify `moggedhq/ace-hardware-scraper` (strictly off unless APIFY_API_TOKEN is set)."""
    token = _resolve_apify_token(config)
    if not token:
        return [], None

    ace_cfg = config.get("collectors", {}).get("ace_hardware", {})
    actor = str(ace_cfg.get("apify_actor") or "moggedhq~ace-hardware-scraper").replace("/", "~")
    actor_url = f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items?token={token}"
    try:
        resp = requests.post(
            actor_url,
            json={
                "startUrls": [{"url": "https://www.acehardware.com/red-hot-buys"}],
                "maxItems": max_items,
            },
            timeout=45,
        )
        if not (200 <= resp.status_code < 300):
            return [], f"Apify Ace scraper HTTP {resp.status_code}"
        items = resp.json()
        if not isinstance(items, list):
            return [], "Apify Ace scraper returned non-list payload"
    except (requests.RequestException, ValueError) as exc:
        return [], f"Apify Ace scraper error: {exc}"

    deals: List[AceDeal] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or it.get("name") or "").strip()
        p_raw = it.get("salePrice") or it.get("price") or it.get("currentPrice")
        if not title or p_raw is None:
            continue
        try:
            price = float(str(p_raw).replace("$", "").replace(",", "").strip())
        except ValueError:
            continue
        if price <= 0:
            continue
        reg_raw = it.get("regularPrice") or it.get("listPrice") or it.get("originalPrice")
        reg_p = None
        if reg_raw is not None:
            try:
                rp = float(str(reg_raw).replace("$", "").replace(",", "").strip())
                if rp > price:
                    reg_p = round(rp, 2)
            except ValueError:
                pass
        disc = round(((reg_p - price) / reg_p) * 100.0, 1) if (reg_p and reg_p > price) else None
        deals.append(
            AceDeal(
                title=title[:140],
                price=round(price, 2),
                regular_price=reg_p,
                discount_pct=disc,
                sku=str(it.get("sku") or it.get("itemNumber") or "") or None,
                url=str(it.get("url") or "https://www.acehardware.com/red-hot-buys"),
                description=str(it.get("description") or "")[:240],
                is_red_hot_buy=True,
                extra_tags=["apify"],
            )
        )
    return _dedupe_ace_deals(deals), None


def fetch_ace_flipp_deals(
    config: Dict[str, Any],
    *,
    zip_code: str = "39560",
) -> Tuple[List[AceDeal], List[str]]:
    """Pull Ace Hardware's active monthly/weekly circular & Red Hot Buys via Flipp for ZIP 39560."""
    ace_cfg = config.get("collectors", {}).get("ace_hardware", {})
    urls = ace_cfg.get("urls", {})
    flipp_flyers_url = str(urls.get("flipp_flyers") or "https://backflipp.wishabi.com/flipp/flyers")
    flipp_items_tpl = str(urls.get("flipp_flyer_items") or "https://backflipp.wishabi.com/flipp/flyers/{flyer_id}")
    flipp_search_url = str(urls.get("flipp_search") or "https://backflipp.wishabi.com/flipp/items/search")

    errors: List[str] = []
    deals: List[AceDeal] = []

    res_list = fetch_with_retry(
        flipp_flyers_url,
        config,
        params={"locale": "en-us", "postal_code": zip_code},
        logger=logger,
    )
    ace_flyer_ids: List[int] = []
    if res_list.ok:
        try:
            for fm in json.loads(res_list.text).get("flyers", []):
                if is_date_expired_cst(fm.get("valid_to") or fm.get("expires_at") or fm.get("end_date")):
                    continue
                if is_expired_text_or_url(text=str(fm.get("name") or ""), url=str(fm.get("url") or "")):
                    continue
                if normalize_flyer_store(str(fm.get("merchant") or "")) == "Ace Hardware":
                    fid = fm.get("id")
                    if fid is not None and int(fid) not in ace_flyer_ids:
                        ace_flyer_ids.append(int(fid))
        except ValueError:
            errors.append("Ace Flipp flyers list: invalid JSON")
    else:
        errors.append(f"Ace Flipp flyers({zip_code}): {res_list.error}")

    if ace_flyer_ids:
        specs = [{"url": flipp_items_tpl.format(flyer_id=fid), "params": {"locale": "en-us"}} for fid in ace_flyer_ids[:2]]
        for fid, res_it in zip(ace_flyer_ids[:2], fetch_urls_parallel(specs, config, logger=logger)):
            if not res_it.ok:
                errors.append(f"Ace Flipp flyer({fid}): {res_it.error}")
                continue
            for it in parse_flipp_response(
                res_it.text, default_zip=zip_code, store_override="Ace Hardware", flyer_url=""
            ):
                if _ACE_LOW_SIGNAL_RE.search(it.item_name):
                    continue
                direct_url = resolve_deal_url("Ace Hardware", it.item_name, it.url)
                deals.append(
                    AceDeal(
                        title=it.item_name,
                        price=it.price,
                        regular_price=it.regular_price,
                        discount_pct=it.discount_pct,
                        url=direct_url,
                        valid_to=it.valid_to,
                        description=it.description or "Ace Hardware Red Hot Buys / Ad Special",
                        is_red_hot_buy=True,
                        extra_tags=["ace-ad"],
                    )
                )

    # Supplement via Flipp search for "Ace Hardware" if flyer list returned 0 priced items
    if not deals:
        res_s = fetch_with_retry(
            flipp_search_url,
            config,
            params={"locale": "en-us", "postal_code": zip_code, "q": "Ace Hardware"},
            logger=logger,
        )
        if res_s.ok:
            for it in parse_flipp_response(res_s.text, default_zip=zip_code):
                if it.store != "Ace Hardware" or _ACE_LOW_SIGNAL_RE.search(it.item_name):
                    continue
                deals.append(
                    AceDeal(
                        title=it.item_name,
                        price=it.price,
                        regular_price=it.regular_price,
                        discount_pct=it.discount_pct,
                        url=it.url or "https://www.acehardware.com/red-hot-buys",
                        valid_to=it.valid_to,
                        description=it.description or "Ace Hardware Sale",
                        is_red_hot_buy=True,
                        extra_tags=["ace-ad"],
                    )
                )
        else:
            errors.append(f"Ace Flipp search({zip_code}): {res_s.error}")

    return _dedupe_ace_deals(deals), errors


def load_cached_ace_deals(
    atl_cache: Dict[str, Dict[str, Any]],
    *,
    max_age_days: int = 14,
    as_of: Optional[datetime] = None,
) -> List[AceDeal]:
    """Fall back to cached Ace Hardware deals from data/atl_cache.json when live fetches fail."""
    ref = as_of or datetime.now(timezone.utc)
    cutoff = (ref - timedelta(days=max_age_days)).isoformat()
    cached: List[AceDeal] = []
    for entry in atl_cache.values():
        if str(entry.get("store") or "").strip().lower() != "ace hardware":
            continue
        if str(entry.get("last_seen") or "") < cutoff:
            continue
        price = float(entry.get("last_price") or 0.0)
        if price <= 0:
            continue
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        title = str(meta.get("title") or entry.get("item") or "").strip()
        if not title:
            continue
        if is_date_expired_cst(meta.get("expires_at")) or is_expired_text_or_url(title, meta.get("url")):
            continue
        cached.append(
            AceDeal(
                title=title,
                price=round(price, 2),
                regular_price=meta.get("regular_price"),
                discount_pct=meta.get("discount_pct"),
                url=resolve_deal_url("Ace Hardware", title, meta.get("url")),
                valid_to=meta.get("expires_at"),
                description="Ace Hardware cached fallback",
                is_red_hot_buy=True,
                is_cached_fallback=True,
                extra_tags=["cached-fallback"],
            )
        )
    return _dedupe_ace_deals(cached)


def _rank_ace_deal(d: AceDeal) -> Tuple[int, float, float]:
    cat, _ = detect_ace_category(d.title, d.description)
    # Prioritize tools & auto first, then outdoor/grills, then general hardware
    cat_rank = {"tools": 0, "auto": 0, "outdoor": 1, "hardware": 2}.get(cat, 2)
    return (cat_rank, -(d.discount_pct or 0.0), d.price)


def collect_ace_hardware(
    db: DealsDB,
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
    *,
    atl_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    atl_cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Collect Ace Hardware Red Hot Buys / Sale deals with Apify hook & atl_cache fallback."""
    ace_cfg = config.get("collectors", {}).get("ace_hardware", {})
    if not ace_cfg.get("enabled", True):
        return {"collector": "ace_hardware", "status": "disabled", "saved": 0}

    zip_code = str(ace_cfg.get("zip_code") or config.get("location", {}).get("home_zip") or "39560")
    max_items = int(ace_cfg.get("max_items", 25))
    urls = ace_cfg.get("urls", {})
    errors: List[str] = []
    deals: List[AceDeal] = []
    used_cache_fallback = False

    prior_cache = (
        atl_cache
        if atl_cache is not None
        else load_atl_cache(atl_cache_path or DEFAULT_ATL_CACHE_PATH)
    )

    fx_html = load_fixture_file(fixtures_dir, "ace_red_hot_buys.html")
    if fx_html is not None:
        deals.extend(parse_ace_html(fx_html, is_red_hot_buy=True))
    elif fixtures_dir is None:
        # 1. Try acehardware.com Red Hot Buys & Deals directly in parallel
        direct_urls = [
            u for u in (urls.get("red_hot_buys"), urls.get("sale")) if u
        ] or ["https://www.acehardware.com/red-hot-buys"]
        specs = [{"url": u} for u in direct_urls]
        for u, res in zip(direct_urls, fetch_urls_parallel(specs, config, logger=logger)):
            if res.ok:
                deals.extend(parse_ace_html(res.text, source_url=u, is_red_hot_buy=("red-hot" in u.lower())))
            else:
                errors.append(f"Ace({u}): {res.error}")

        # 2. Pull Ace Hardware's live Gulf Coast (39560) Red Hot Buys / Ad from Flipp
        flipp_deals, flipp_errors = fetch_ace_flipp_deals(config, zip_code=zip_code)
        deals.extend(flipp_deals)
        errors.extend(flipp_errors)

        # 3. Optional Apify moggedhq/ace-hardware-scraper hook (ONLY if APIFY_API_TOKEN is set)
        if not deals:
            apify_deals, apify_err = fetch_apify_ace_deals(config, max_items=max_items)
            if apify_err:
                errors.append(apify_err)
            deals.extend(apify_deals)

        # 4. Graceful fallback to data/atl_cache.json if all live Ace sources were blocked
        if not deals:
            cached = load_cached_ace_deals(prior_cache)
            if cached:
                deals.extend(cached)
                used_cache_fallback = True
                logger.info("Ace Hardware live sources blocked; restored %d item(s) from atl_cache.json", len(cached))

    deals = _dedupe_ace_deals(deals)
    deals.sort(key=_rank_ace_deal)
    selected = deals[:max_items]

    now = utc_now_iso()
    saved = 0
    for d in selected:
        cat, cat_tags = detect_ace_category(d.title, d.description)
        tags = sorted(
            set(
                (["red-hot-buy"] if d.is_red_hot_buy else ["ace-sale"])
                + cat_tags
                + d.extra_tags
                + ([f"{int(round(d.discount_pct))}%-off"] if d.discount_pct and d.discount_pct >= 15.0 else [])
            )
        )
        # Give tools/auto/grill Ace deals a clean score so they surface visibly on the dashboard
        base_score = int(d.discount_pct or 0) + (28 if cat in ("tools", "auto") else 18)
        if d.is_red_hot_buy:
            base_score += 10

        clean_title = clean_description(d.title, store="Ace Hardware")
        db.record_price(
            item_name=clean_title,
            store="Ace Hardware",
            brand="Ace Hardware",
            category=cat,
            raw_price=d.price,
            effective_price=d.price,
            pack_size=1.0,
            pack_unit="ea",
            normalized_unit="ea",
            unit_price=d.price,
            observed_at=now,
            source="ace_hardware",
            url=d.url,
            metadata={
                "sku": d.sku,
                "regular_price": d.regular_price,
                "is_red_hot_buy": d.is_red_hot_buy,
                "is_cached_fallback": d.is_cached_fallback,
            },
        )
        db.upsert_deal(
            source="ace_hardware",
            store="Ace Hardware",
            category=cat,
            title=clean_title,
            item_name=clean_title,
            price=d.price,
            regular_price=d.regular_price,
            discount_pct=d.discount_pct,
            sku=d.sku,
            expires_at=d.valid_to,
            is_big_deal=bool(cat in ("tools", "auto") or (d.discount_pct is not None and d.discount_pct >= 20.0) or d.is_red_hot_buy),
            is_watchlist=cat in ("tools", "auto"),
            score=base_score,
            tags=tags,
            url=d.url,
            raw={
                "description": d.description,
                "is_red_hot_buy": d.is_red_hot_buy,
                "is_cached_fallback": d.is_cached_fallback,
            },
        )
        saved += 1

    return {
        "collector": "ace_hardware",
        "status": "ok" if saved > 0 or not errors else "degraded",
        "saved": saved,
        "used_cache_fallback": used_cache_fallback,
        "errors": errors,
    }
