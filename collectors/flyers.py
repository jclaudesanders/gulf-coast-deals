"""Weekly digital circular / ad flyer collector across the MS Gulf Coast (25-30 mi).

Pulls public Flipp-indexed weekly circulars across a representative 5-ZIP subset
(39560, 39503, 39540, 39520, 39564), deduplicates identical regional chain ads,
adds a direct Rouses Gulfport #77 fallback, and parses Neco's Family Market's
weekly-ad / 4-day sale PDFs (failing gracefully on image-only PDFs).

Covers:
  - Grocery stores: Aldi, Walmart, Rouses Markets, Winn-Dixie, Dollar General
    (with Saturday $5 off $25 note), Neco's Family Market
  - Non-grocery & retail circulars: Lowe's, Home Depot, Academy Sports, Michaels,
    AutoZone, O'Reilly Auto Parts, Advance Auto Parts, Best Buy, Sam's Club,
    Target, JCPenney, Belk, Dick's Sporting Goods, Office Depot / OfficeMax
  - 1-day-only sales: tags Lowe's Daily Deals, Home Depot Special Buy of the Day,
    Best Buy Deal of the Day, and Target Deal of the Day with [TODAY ONLY].
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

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
from db import DealsDB, PROJECT_ROOT, utc_now_iso
from importer import detect_brand, match_existing_staple
from units import calculate_unit_price, parse_flyer_price_expression, parse_pack_size

logger = logging.getLogger("gulf_coast_deals.collectors.flyers")

GROCERY_FLYER_STORES = {
    "Aldi",
    "Walmart",
    "Rouses Markets",
    "Winn-Dixie",
    "Dollar General",
    "Neco's Family Market",
    "Save A Lot",
    "Froogle's",
    "Greer's CashSaver",
}

NON_GROCERY_FLYER_STORES = {
    "Lowe's",
    "Home Depot",
    "Academy Sports",
    "Michaels",
    "AutoZone",
    "O'Reilly Auto Parts",
    "Advance Auto Parts",
    "Best Buy",
    "Sam's Club",
    "Target",
    "JCPenney",
    "Belk",
    "Dick's Sporting Goods",
    "Office Depot / OfficeMax",
    "Ace Hardware",
    "Ollie's Bargain Outlet",
    "Tractor Supply",
}

DEFAULT_REPRESENTATIVE_ZIPS = ["39560", "39503", "39540", "39520", "39564"]

DEFAULT_LOSS_LEADER_KEYWORDS = [
    "pork chop",
    "pork chops",
    "roast",
    "chuck roast",
    "boston butt",
    "rice",
    "beans",
    "shrimp",
    "chicken",
    "ground beef",
    "steak",
    "ribs",
    "bacon",
    "sausage",
    "ham",
    "catfish",
    "flour",
    "oats",
    "yeast",
    "butter",
    "eggs",
]

_TODAY_ONLY_PATTERNS = {
    "Lowe's": re.compile(r"\b(?:daily\s+deals?|deal\s+of\s+the\s+day|one[\s-]day\s+only|1[\s-]day\s+only|today\s+only)\b", re.IGNORECASE),
    "Home Depot": re.compile(r"\b(?:special\s+buy\s+of\s+the\s+day|sbotd|special\s+buy|one[\s-]day\s+only|1[\s-]day\s+only|today\s+only)\b", re.IGNORECASE),
    "Best Buy": re.compile(r"\b(?:deal\s+of\s+the\s+day|dotd|one[\s-]day\s+only|1[\s-]day\s+only|today\s+only)\b", re.IGNORECASE),
    "Target": re.compile(r"\b(?:deal\s+of\s+the\s+day|circle\s+deal\s+of\s+the\s+day|daily\s+deals?|one[\s-]day\s+only|1[\s-]day\s+only|today\s+only)\b", re.IGNORECASE),
}


@dataclass
class FlyerItem:
    store: str
    item_name: str
    price: float
    regular_price: Optional[float] = None
    pack_size: Optional[str] = None
    valid_to: Optional[str] = None
    url: str = ""
    is_front_page: bool = False
    is_loss_leader: bool = False
    is_today_only: bool = False
    zip_code: str = "39560"
    zips: List[str] = field(default_factory=list)
    description: str = ""
    discount_pct: Optional[float] = None
    department: str = ""

    def __post_init__(self) -> None:
        if not self.zips and self.zip_code:
            self.zips = [self.zip_code]


def normalize_flyer_store(merchant: str) -> Optional[str]:
    low = merchant.strip().lower()
    # Explicit exclusions (never include HomeGoods, T.J. Maxx, Marshalls)
    if any(ex in low for ex in ("homegoods", "home goods", "t.j. maxx", "tj maxx", "tjmaxx", "marshalls")):
        return None
    if "aldi" in low:
        return "Aldi"
    if "walmart" in low:
        return "Walmart"
    if "rouses" in low:
        return "Rouses Markets"
    if "winn-dixie" in low or "winn dixie" in low:
        return "Winn-Dixie"
    if "dollar general" in low or low == "dg":
        return "Dollar General"
    if "neco" in low:
        return "Neco's Family Market"
    if "save a lot" in low or "save-a-lot" in low or "savealot" in low:
        return "Save A Lot"
    if "froogle" in low or "froogel" in low:
        return "Froogle's"
    if "greer" in low:
        return "Greer's CashSaver"
    if "ollie" in low:
        return "Ollie's Bargain Outlet"
    if "tractor supply" in low:
        return "Tractor Supply"
    if "lowe" in low:
        return "Lowe's"
    if "home depot" in low:
        return "Home Depot"
    if "academy" in low:
        return "Academy Sports"
    if "michaels" in low:
        return "Michaels"
    if "autozone" in low or "auto zone" in low:
        return "AutoZone"
    if "o'reilly" in low or "oreilly" in low:
        return "O'Reilly Auto Parts"
    if "advance auto" in low:
        return "Advance Auto Parts"
    if "best buy" in low:
        return "Best Buy"
    if "sam's club" in low or "sams club" in low:
        return "Sam's Club"
    if "target" in low:
        return "Target"
    if "jcpenney" in low or "jc penney" in low or "j.c. penney" in low:
        return "JCPenney"
    if re.search(r"\bbelk\b", low):
        return "Belk"
    if "dick's" in low or "dicks sporting" in low:
        return "Dick's Sporting Goods"
    if "office depot" in low or "officemax" in low or "office max" in low:
        return "Office Depot / OfficeMax"
    if "ace hardware" in low or low == "ace" or re.search(r"\bace\s+(?:hardware|home|store|deals?)\b", low):
        return "Ace Hardware"
    return None


def is_today_only_sale(store: str, title: str, description: str = "") -> bool:
    """Detect Lowe's Daily Deals, Home Depot SBOTD, Best Buy DOTD, and Target Deal of the Day."""
    pat = _TODAY_ONLY_PATTERNS.get(store)
    if not pat:
        return False
    return bool(pat.search(f"{title} {description}"))


def next_saturday_iso(ref: Optional[datetime] = None) -> str:
    """Return YYYY-MM-DD of the upcoming Saturday (or today if Saturday)."""
    now = ref or datetime.now(timezone.utc)
    days_ahead = (5 - now.weekday()) % 7
    return (now + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


def dedupe_regional_flyers(items: List[FlyerItem]) -> List[FlyerItem]:
    """Deduplicate identical regional chain flyer items across polled Gulf Coast ZIPs."""
    merged: Dict[tuple, FlyerItem] = {}
    for it in items:
        norm_name = " ".join(it.item_name.lower().split())
        norm_pack = (it.pack_size or "").strip().lower()
        key = (it.store.lower(), norm_name, round(it.price, 2), norm_pack, it.valid_to or "")
        if key not in merged:
            merged[key] = FlyerItem(
                store=it.store,
                item_name=it.item_name,
                price=it.price,
                regular_price=it.regular_price,
                pack_size=it.pack_size,
                valid_to=it.valid_to,
                url=it.url,
                is_front_page=it.is_front_page,
                is_loss_leader=it.is_loss_leader,
                is_today_only=it.is_today_only,
                zip_code=it.zip_code,
                zips=sorted(set(it.zips or [it.zip_code])),
                description=it.description,
                discount_pct=it.discount_pct,
                department=it.department,
            )
        else:
            existing = merged[key]
            existing.zips = sorted(set(existing.zips) | set(it.zips or [it.zip_code]))
            existing.is_front_page = existing.is_front_page or it.is_front_page
            existing.is_loss_leader = existing.is_loss_leader or it.is_loss_leader
            existing.is_today_only = existing.is_today_only or it.is_today_only
            if existing.regular_price is None and it.regular_price is not None:
                existing.regular_price = it.regular_price
            if existing.discount_pct is None and it.discount_pct is not None:
                existing.discount_pct = it.discount_pct
    return list(merged.values())


def _parse_flipp_price(entry: Dict[str, Any]) -> Tuple[Optional[float], Optional[str], Optional[str]]:
    """Extract effective unit price, pack/unit hint, and promo note from Flipp item JSON."""
    raw_val = entry.get("current_price")
    if raw_val is None or str(raw_val).strip() == "":
        raw_val = entry.get("price")

    base_price: Optional[float] = None
    if raw_val is not None and str(raw_val).strip() != "":
        cleaned = re.sub(r"[^0-9.]", "", str(raw_val))
        if cleaned:
            try:
                val = float(cleaned)
                if val > 0:
                    base_price = val
            except ValueError:
                base_price = None

    pre = str(entry.get("pre_price_text") or "").strip()
    post = str(entry.get("post_price_text") or entry.get("pack_size") or "").strip()
    sale_story = str(entry.get("sale_story") or entry.get("price_text") or "").strip()
    desc_text = " ".join(
        str(entry.get(k) or "").strip()
        for k in ("price_text", "name", "item_name", "description")
        if entry.get(k)
    )

    eff_price, size_hint, promo_note = parse_flyer_price_expression(
        desc_text,
        base_price=base_price,
        pre_price_text=pre,
        post_price_text=post,
        sale_story=sale_story,
    )
    return eff_price, size_hint, promo_note


def parse_flipp_response(
    raw_text: str,
    default_zip: str = "39560",
    store_override: Optional[str] = None,
    flyer_url: str = "",
    *,
    as_of_cst: Optional[datetime] = None,
) -> List[FlyerItem]:
    """Parse Flipp JSON payload (both /flipp/items/search and /flipp/flyers/{id}).

    Drops expired flyers/items (valid_to in past CST or expired/ended text/URL)
    and resolves every item to a direct retailer URL (never flipp.com/wishabi.com).
    """
    items: List[FlyerItem] = []
    try:
        data = json.loads(raw_text)
    except ValueError:
        return items

    # Skip whole flyer if top-level flyer metadata is already expired in CST
    if isinstance(data, dict):
        top_valid_to = data.get("valid_to") or data.get("expires_at") or data.get("end_date")
        if is_date_expired_cst(top_valid_to, as_of_cst=as_of_cst):
            return items
        if is_expired_text_or_url(
            text=f"{data.get('name') or ''} {data.get('description') or ''}",
            url=str(data.get("url") or ""),
        ):
            return items

    raw_items = data.get("items", []) if isinstance(data, dict) else data
    if not isinstance(raw_items, list):
        return items

    for entry in raw_items:
        merchant = store_override or str(entry.get("merchant_name") or entry.get("merchant") or entry.get("store") or "")
        store = normalize_flyer_store(merchant)
        if not store:
            continue

        # Drop expired items based on valid_to / expires_at / end_date (CST) or stale post_date
        raw_valid_to = entry.get("valid_to") or entry.get("expires_at") or entry.get("end_date")
        if is_date_expired_cst(raw_valid_to, as_of_cst=as_of_cst):
            continue
        post_date = entry.get("post_date")
        if not raw_valid_to and post_date:
            # Skip items whose post_date itself is older than 21 days with no valid_to
            from collectors.common import CST_TZ, parse_cst_date
            pd = parse_cst_date(post_date)
            ref_d = (as_of_cst.astimezone(CST_TZ) if (as_of_cst and as_of_cst.tzinfo) else (as_of_cst or datetime.now(CST_TZ))).date()
            if pd is not None and (ref_d - pd).days > 21:
                continue

        raw_name = str(entry.get("name") or entry.get("item_name") or "").strip()
        raw_desc = str(entry.get("description") or "")
        raw_story = str(entry.get("sale_story") or "")
        raw_urls_concat = " ".join(
            str(entry.get(k) or "")
            for k in ("external_url", "merchant_url", "product_url", "deep_link", "url")
        )
        if is_expired_text_or_url(text=f"{raw_name} {raw_desc} {raw_story}", url=raw_urls_concat):
            continue

        name = clean_description(raw_name, store=store)
        if not name:
            continue

        price, size_hint, promo_note = _parse_flipp_price(entry)
        if price is None:
            continue

        reg_val = entry.get("original_price") or entry.get("regular_price")
        reg_price = None
        if reg_val is not None and str(reg_val).strip() != "":
            try:
                reg_price = float(re.sub(r"[^0-9.]", "", str(reg_val)))
            except ValueError:
                reg_price = None

        disc_val = entry.get("discount_percent")
        disc_pct = None
        if disc_val is not None and str(disc_val).strip() != "":
            try:
                disc_pct = round(float(disc_val), 1)
            except ValueError:
                disc_pct = None
        if disc_pct is None and reg_price and reg_price > price:
            disc_pct = round(((reg_price - price) / reg_price) * 100.0, 1)

        valid_to = str(raw_valid_to or "")[:10] or None
        url = resolve_deal_url(
            store,
            name,
            raw_url=entry.get("url"),
            extra_candidates=(
                entry.get("external_url"),
                entry.get("merchant_url"),
                entry.get("product_url"),
                entry.get("deep_link"),
                flyer_url,
            ),
        )
        desc = raw_desc
        if promo_note and promo_note.lower() not in desc.lower():
            desc = f"{promo_note} · {desc}".strip(" ·")
        if promo_note and "bogo" in promo_note.lower() and disc_pct is None:
            disc_pct = 25.0 if "25%" in promo_note else 50.0
        item_zip = str(entry.get("zip") or entry.get("postal_code") or default_zip).strip()

        is_front_page = bool(
            entry.get("front_page")
            or entry.get("is_front_page")
            or entry.get("page_number") == 1
            or "front page" in desc.lower()
        )
        is_loss_leader = bool(
            entry.get("loss_leader")
            or is_front_page
            or (disc_pct is not None and disc_pct >= 25.0)
        )
        today_only = bool(entry.get("today_only") or is_today_only_sale(store, name, desc))

        raw_dept = entry.get("category_names") or entry.get("department") or entry.get("category") or ""
        if isinstance(raw_dept, list):
            dept_str = ", ".join(str(x).strip() for x in raw_dept if x)
        else:
            dept_str = str(raw_dept).strip()

        items.append(
            FlyerItem(
                store=store,
                item_name=name,
                price=price,
                regular_price=round(reg_price, 2) if reg_price else None,
                pack_size=size_hint,
                valid_to=valid_to,
                url=url,
                is_front_page=is_front_page,
                is_loss_leader=is_loss_leader,
                is_today_only=today_only,
                zip_code=item_zip,
                zips=[item_zip],
                description=desc,
                discount_pct=disc_pct,
                department=dept_str,
            )
        )
    return items


def select_primary_flyers_by_store(
    flyer_metas: List[Dict[str, Any]],
    allowed_stores: Optional[set[str]] = None,
    *,
    as_of_cst: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Pick the best 1 non-expired primary weekly/current circular per target merchant, deduplicated by flyer ID."""
    by_store: Dict[str, List[Dict[str, Any]]] = {}
    seen_ids: Dict[int, Dict[str, Any]] = {}

    for fm in flyer_metas:
        fid = fm.get("id")
        if fid is None:
            continue
        # Drop expired flyers before fetching items
        f_valid_to = fm.get("valid_to") or fm.get("expires_at") or fm.get("end_date")
        if is_date_expired_cst(f_valid_to, as_of_cst=as_of_cst):
            continue
        if is_expired_text_or_url(
            text=f"{fm.get('name') or ''} {fm.get('description') or ''}",
            url=str(fm.get("url") or fm.get("external_url") or ""),
        ):
            continue
        store = normalize_flyer_store(str(fm.get("merchant") or ""))
        if not store:
            continue
        if allowed_stores and store not in allowed_stores:
            continue
        fid_int = int(fid)
        if fid_int in seen_ids:
            z = str(fm.get("_zip") or "")
            if z and z not in seen_ids[fid_int]["_zips"]:
                seen_ids[fid_int]["_zips"].append(z)
            continue
        rec = dict(fm)
        rec["_store"] = store
        rec["_zips"] = [str(fm.get("_zip"))] if fm.get("_zip") else ["39560"]
        seen_ids[fid_int] = rec
        by_store.setdefault(store, []).append(rec)

    def _rank_flyer(fm: Dict[str, Any]) -> Tuple[int, str]:
        name = str(fm.get("name") or "").lower()
        if "weekly ad" in name or "weekly circular" in name:
            return (0, name)
        if name in ("flyer", "weekly flyer", "current ad", "current flyer", "store ads"):
            return (1, name)
        if "weekly" in name:
            return (2, name)
        return (3, name)

    chosen: List[Dict[str, Any]] = []
    for store, flist in sorted(by_store.items()):
        flist.sort(key=_rank_flyer)
        chosen.append(flist[0])
    return chosen


def parse_rouses_gulfport_fallback_html(html_text: str, source_url: str = "") -> Tuple[List[FlyerItem], Optional[str]]:
    """Parse Rouses Gulfport #77 weeklyad page for items or embedded Flipp merchant_id."""
    items: List[FlyerItem] = []
    # Check for embedded Flipp Enterprise merchant_id (e.g., aq.flippenterprise.net/2547/iframe.js)
    m_flipp = re.search(r"flippenterprise\.net/(\d+)/", html_text, re.IGNORECASE)
    merchant_id = m_flipp.group(1) if m_flipp else None

    # Parse any direct HTML product/special cards if rendered server-side
    card_re = re.compile(
        r'<(?:div|article|li)[^>]+class="[^"]*(?:product|item|special|ad-item|deal)[^"]*"[^>]*>(.*?)</(?:div|article|li)>',
        re.IGNORECASE | re.DOTALL,
    )
    for m in card_re.finditer(html_text):
        text = strip_html(m.group(1))
        price_m = re.search(r"\$(\d+\.\d{2})(?:\s*/?\s*(lb|ea|oz))?", text, re.IGNORECASE)
        if not price_m:
            continue
        price = float(price_m.group(1))
        unit_hint = f"1 {price_m.group(2).lower()}" if price_m.group(2) else None
        name = text[: price_m.start()].strip(" -|:")[:100]
        if len(name) >= 3 and price > 0:
            items.append(
                FlyerItem(
                    store="Rouses Markets",
                    item_name=name,
                    price=round(price, 2),
                    pack_size=unit_hint,
                    url=source_url,
                    is_front_page=True,
                    is_loss_leader=True,
                    zip_code="39503",
                )
            )
    return items, merchant_id


# ---------------- Neco's Family Market PDF Weekly Ad / 4-Day Sale ----------------

def find_necos_pdf_urls(html_text: str, base_url: str = "https://necosfamilymarket.com/") -> List[str]:
    """Extract linked weekly-ad and 4-day sale PDF URLs from necosfamilymarket.com."""
    raw_links = re.findall(r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', html_text, re.IGNORECASE)
    raw_links += re.findall(r'(https?://[^\s"\'<>]+\.pdf(?:\?[^\s"\'<>]*)?)', html_text, re.IGNORECASE)

    selected: List[str] = []
    seen = set()
    for link in raw_links:
        full = urljoin(base_url, link.strip())
        low = full.lower()
        # Exclude catering/menus/dinner forms
        if any(skip in low for skip in ("menu", "platter", "dinnerform", "catering", "application", "employment")):
            continue
        if any(cue in low for cue in ("weekly", "ad", "4day", "4-day", "4_day", "sale", "circular", "special")):
            if full not in seen:
                seen.add(full)
                selected.append(full)
    return selected


def _extract_pdf_text_stdlib(pdf_bytes: bytes) -> str:
    """Lightweight stdlib fallback extractor for simple text-based PDFs (FlateDecode + BT/ET)."""
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        return ""
    chunks: List[str] = []

    def _collect_literals(stream_bytes: bytes) -> None:
        # Find BT ... ET text blocks and extract (...) string literals
        for block in re.findall(rb"BT(.*?)ET", stream_bytes, flags=re.DOTALL):
            for lit in re.findall(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)", block):
                try:
                    decoded = lit.decode("latin-1", errors="ignore")
                except Exception:
                    continue
                decoded = decoded.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
                if decoded.strip():
                    chunks.append(decoded)

    _collect_literals(pdf_bytes)
    for stream in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, flags=re.DOTALL):
        try:
            decompressed = zlib.decompress(stream)
            _collect_literals(decompressed)
        except Exception:
            continue

    text = " ".join(chunks)
    return re.sub(r"\s+", " ", text).strip()


def find_weekly_ad_image_urls(html_text: str, base_url: str) -> List[str]:
    """Extract linked weekly-ad image URLs (PNG/JPG/WebP) from a grocer page."""
    raw_links = re.findall(
        r'(?:src|href)=["\']([^"\']+\.(?:png|jpe?g|webp)(?:\?[^"\']*)?)["\']',
        html_text,
        re.IGNORECASE,
    )
    selected: List[str] = []
    seen = set()
    for link in raw_links:
        full = urljoin(base_url, link.strip())
        low = full.lower()
        if any(skip in low for skip in ("favicon", "logo", "icon", "banner", "featured_image", "avatar")):
            continue
        if any(cue in low for cue in ("weekly", "ad", "circular", "flyer", "special", "sale", "4day", "4-day")):
            if full not in seen:
                seen.add(full)
                selected.append(full)
    return selected


DEFAULT_OCR_CACHE_JSON = PROJECT_ROOT / "data" / "ocr_cache.json"


def load_ocr_cache(
    cache_json_path: Optional[Path] = None,
    *,
    max_age_days: int = 45,
) -> Dict[str, Dict[str, Any]]:
    """Load cached OCR results (including optional Gemini structured_items) from data/ocr_cache.json."""
    target = cache_json_path or DEFAULT_OCR_CACHE_JSON
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
    except (OSError, ValueError):
        return {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    cleaned: Dict[str, Dict[str, Any]] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, dict) and (v.get("text") or v.get("structured_items")):
            ts = str(v.get("cached_at") or "")
            if not ts or ts >= cutoff:
                entry: Dict[str, Any] = {
                    "text": str(v.get("text") or ""),
                    "method": str(v.get("method") or "ocr"),
                    "cached_at": ts or utc_now_iso(),
                }
                if isinstance(v.get("structured_items"), list):
                    entry["structured_items"] = v["structured_items"]
                cleaned[k] = entry
    return cleaned


def save_ocr_cache(
    cache: Dict[str, Dict[str, Any]],
    cache_json_path: Optional[Path] = None,
    *,
    max_age_days: int = 45,
) -> None:
    target = cache_json_path or DEFAULT_OCR_CACHE_JSON
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    pruned = {
        k: v
        for k, v in cache.items()
        if isinstance(v, dict)
        and (v.get("text") or v.get("structured_items"))
        and str(v.get("cached_at") or cutoff) >= cutoff
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(pruned, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _structured_dicts_to_flyer_items(
    records: List[Dict[str, Any]],
    *,
    store: str,
    source_url: str,
    loss_leader_keywords: Optional[List[str]] = None,
) -> List[FlyerItem]:
    ll_kws = [k.lower() for k in (loss_leader_keywords or DEFAULT_LOSS_LEADER_KEYWORDS)]
    out: List[FlyerItem] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        raw_name = str(rec.get("item") or rec.get("name") or "").strip()
        name = clean_description(raw_name, store=store, max_len=90)
        if len(name) < 3:
            continue
        try:
            price = round(float(str(rec.get("price") or "").replace("$", "").strip()), 2)
        except ValueError:
            continue
        if not (0.25 <= price <= 150.0):
            continue
        unit_tok = str(rec.get("unit") or "").strip().lower().lstrip("/").rstrip(".")
        pack_hint = f"1 {unit_tok}" if unit_tok in ("lb", "oz", "ea") else None
        dept = str(rec.get("department") or "").strip().lower()
        is_ll = dept == "meat" or any(kw in name.lower() for kw in ll_kws)
        out.append(
            FlyerItem(
                store=store,
                item_name=name,
                price=price,
                pack_size=pack_hint,
                url=resolve_deal_url(store, name, source_url),
                is_front_page=is_ll,
                is_loss_leader=is_ll,
                zip_code="39560",
                zips=["39560", "39503"],
                description=f"{store} weekly ad (Gemini OCR)",
                department=dept,
            )
        )
    return dedupe_regional_flyers(out)


def extract_structured_ocr_items_with_gemini(
    raw_ocr_text: str,
    *,
    file_hash: str,
    store: str,
    source_url: str,
    config: Optional[Dict[str, Any]] = None,
    loss_leader_keywords: Optional[List[str]] = None,
    cache_json_path: Optional[Path] = None,
    timeout_seconds: int = 30,
) -> Tuple[List[FlyerItem], str]:
    """Use Gemini 2.5 Flash once per PDF SHA-256 to clean raw OCR text into structured FlyerItems.

    Caches `structured_items` inside data/ocr_cache.json so subsequent runs cost zero tokens.
    Returns ([], 'fallback_regex') if GEMINI_API_KEY is absent or the API errors.
    """
    if not raw_ocr_text or not raw_ocr_text.strip():
        return [], "empty_ocr"

    cache = load_ocr_cache(cache_json_path)
    existing = cache.get(file_hash)
    if existing and isinstance(existing.get("structured_items"), list) and existing["structured_items"]:
        return (
            _structured_dicts_to_flyer_items(
                existing["structured_items"],
                store=store,
                source_url=source_url,
                loss_leader_keywords=loss_leader_keywords,
            ),
            "gemini_ocr_cache",
        )

    from classifier import DEFAULT_GEMINI_MODEL, GEMINI_ENDPOINT_TEMPLATE, resolve_gemini_api_key
    import requests as _requests

    api_key = resolve_gemini_api_key(config)
    if not api_key:
        return [], "fallback_regex"

    model = str((config or {}).get("classifier", {}).get("model") or DEFAULT_GEMINI_MODEL)
    url = GEMINI_ENDPOINT_TEMPLATE.format(model=model)
    prompt = (
        f"You are extracting clean grocery specials from raw OCR text of a scanned {store} weekly ad.\n"
        "Fix OCR spacing/superscript prices (e.g., '$519' -> 5.19, '2/$5' -> 2.50 per ea), ignore store hours, "
        "addresses, disclaimers, and garbled fragments.\n"
        'Return ONLY a JSON array of objects with exact keys: "item" (clean readable product name), '
        '"price" (number), "unit" ("lb", "oz", "ea", or "pkg"), and "department" '
        '("meat", "pantry", "dairy_produce", "household", or "other").\n\n'
        f"Raw OCR text:\n{raw_ocr_text[:14000]}"
    )

    try:
        resp = _requests.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
            },
            timeout=timeout_seconds,
        )
        if not (200 <= resp.status_code < 300):
            logger.warning("Gemini OCR cleanup HTTP %d for %s; falling back to regex", resp.status_code, store)
            return [], "fallback_regex"
        payload = resp.json()
        parts = (payload.get("candidates", [{}])[0].get("content") or {}).get("parts") or []
        raw_json = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
        fence_m = re.search(r"```(?:json)?\s*(\[.*\])\s*```", raw_json, flags=re.DOTALL | re.IGNORECASE)
        if fence_m:
            raw_json = fence_m.group(1).strip()
        parsed_list = json.loads(raw_json)
        if isinstance(parsed_list, dict) and isinstance(parsed_list.get("items"), list):
            parsed_list = parsed_list["items"]
        if not isinstance(parsed_list, list):
            return [], "fallback_regex"
    except Exception as exc:
        logger.warning("Gemini OCR cleanup failed for %s (%s); falling back to regex", store, exc)
        return [], "fallback_regex"

    # Normalize & validate before caching
    valid_records: List[Dict[str, Any]] = []
    for rec in parsed_list:
        if not isinstance(rec, dict):
            continue
        name = clean_description(str(rec.get("item") or rec.get("name") or ""), store=store, max_len=90)
        if len(name) < 3:
            continue
        try:
            price = round(float(str(rec.get("price") or "").replace("$", "").strip()), 2)
        except ValueError:
            continue
        if not (0.25 <= price <= 150.0):
            continue
        unit = str(rec.get("unit") or "ea").strip().lower().lstrip("/").rstrip(".")
        if unit not in ("lb", "oz", "ea", "pkg"):
            unit = "ea"
        dept = str(rec.get("department") or "other").strip().lower()
        if dept not in ("meat", "pantry", "dairy_produce", "household", "other"):
            dept = "other"
        valid_records.append({"item": name, "price": price, "unit": unit, "department": dept})

    if not valid_records:
        return [], "fallback_regex"

    entry = dict(cache.get(file_hash) or {"text": raw_ocr_text, "method": "gemini_ocr", "cached_at": utc_now_iso()})
    entry["structured_items"] = valid_records
    entry["cached_at"] = utc_now_iso()
    cache[file_hash] = entry
    save_ocr_cache(cache, cache_json_path)

    return (
        _structured_dicts_to_flyer_items(
            valid_records, store=store, source_url=source_url, loss_leader_keywords=loss_leader_keywords
        ),
        "gemini_ocr",
    )


def _validate_structured_ocr_records(
    parsed_list: Any,
    *,
    store: str,
) -> List[Dict[str, Any]]:
    if isinstance(parsed_list, dict) and isinstance(parsed_list.get("items"), list):
        parsed_list = parsed_list["items"]
    if not isinstance(parsed_list, list):
        return []
    valid_records: List[Dict[str, Any]] = []
    for rec in parsed_list:
        if not isinstance(rec, dict):
            continue
        name = clean_description(str(rec.get("item") or rec.get("name") or ""), store=store, max_len=90)
        if len(name) < 3:
            continue
        try:
            price = round(float(str(rec.get("price") or "").replace("$", "").strip()), 2)
        except ValueError:
            continue
        if not (0.25 <= price <= 150.0):
            continue
        unit = str(rec.get("unit") or "ea").strip().lower().lstrip("/").rstrip(".")
        if unit not in ("lb", "oz", "ea", "pkg"):
            unit = "ea"
        dept = str(rec.get("department") or "other").strip().lower()
        if dept not in ("meat", "pantry", "dairy_produce", "household", "other"):
            dept = "other"
        valid_records.append({"item": name, "price": price, "unit": unit, "department": dept})
    return valid_records


def render_ad_to_inline_parts(
    file_bytes: bytes,
    *,
    ext: str = ".pdf",
    max_pages: int = 4,
) -> List[Dict[str, Any]]:
    """Convert PDF pages to inline PNG image parts (via pdftoppm) or inline PDF/image parts for Gemini."""
    if not file_bytes:
        return []
    suffix = (ext if ext.startswith(".") else f".{ext}").lower()
    if suffix == ".pdf":
        if shutil.which("pdftoppm"):
            try:
                with tempfile.TemporaryDirectory() as tmpdir:
                    tmp_path = Path(tmpdir)
                    in_pdf = tmp_path / "ad.pdf"
                    in_pdf.write_bytes(file_bytes)
                    prefix = tmp_path / "page"
                    proc = subprocess.run(
                        ["pdftoppm", "-png", "-r", "180", "-f", "1", "-l", str(max_pages), str(in_pdf), str(prefix)],
                        capture_output=True,
                        timeout=45,
                        check=False,
                    )
                    if proc.returncode == 0:
                        pngs = sorted(tmp_path.glob("page-*.png"))[:max_pages]
                        if pngs:
                            return [
                                {
                                    "inline_data": {
                                        "mime_type": "image/png",
                                        "data": base64.b64encode(p.read_bytes()).decode("ascii"),
                                    }
                                }
                                for p in pngs
                            ]
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("pdftoppm render failed; falling back to inline PDF: %s", exc)
        # Gemini 2.5 Flash natively supports inline application/pdf when pdftoppm is absent
        return [
            {
                "inline_data": {
                    "mime_type": "application/pdf",
                    "data": base64.b64encode(file_bytes).decode("ascii"),
                }
            }
        ]

    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
    mime = mime_map.get(suffix, "image/jpeg")
    return [
        {
            "inline_data": {
                "mime_type": mime,
                "data": base64.b64encode(file_bytes).decode("ascii"),
            }
        }
    ]


def extract_structured_ad_with_gemini_multimodal(
    file_bytes: bytes,
    *,
    ext: str = ".pdf",
    store: str,
    source_url: str,
    config: Optional[Dict[str, Any]] = None,
    loss_leader_keywords: Optional[List[str]] = None,
    cache_json_path: Optional[Path] = None,
    max_pages: int = 4,
    timeout_seconds: int = 45,
) -> Tuple[List[FlyerItem], str]:
    """Send multi-column weekly ad page image(s) directly to Gemini 2.5 Flash multimodal.

    Reads each product box spatially so adjacent columns never merge, caches
    the structured JSON list by SHA-256 in data/ocr_cache.json (zero repeat calls),
    and returns ([], 'fallback_ocr') if GEMINI_API_KEY is unset or the API fails.
    """
    if not file_bytes:
        return [], "empty_input"

    file_hash = hashlib.sha256(file_bytes).hexdigest()[:24]
    cache = load_ocr_cache(cache_json_path)
    existing = cache.get(file_hash)
    if existing and isinstance(existing.get("structured_items"), list) and existing["structured_items"]:
        return (
            _structured_dicts_to_flyer_items(
                existing["structured_items"],
                store=store,
                source_url=source_url,
                loss_leader_keywords=loss_leader_keywords,
            ),
            "gemini_vision_cache",
        )

    from classifier import DEFAULT_GEMINI_MODEL, GEMINI_ENDPOINT_TEMPLATE, resolve_gemini_api_key
    import requests as _requests

    api_key = resolve_gemini_api_key(config)
    if not api_key:
        return [], "fallback_ocr"

    inline_parts = render_ad_to_inline_parts(file_bytes, ext=ext, max_pages=max_pages)
    if not inline_parts:
        return [], "fallback_ocr"

    model = str((config or {}).get("classifier", {}).get("model") or DEFAULT_GEMINI_MODEL)
    url = GEMINI_ENDPOINT_TEMPLATE.format(model=model)
    prompt = (
        f"You are reading a multi-column scanned {store} weekly grocery ad.\n"
        "Inspect each individual product box SPATIALLY so items from separate columns or adjacent boxes "
        "are NEVER merged together. Pair each product ONLY with the exact price inside its own box.\n"
        "Convert multi-buy prices like '2/$5' to per-item price (2.50) and superscript newspaper cents like '$519' to 5.19.\n"
        "Ignore store hours, addresses, logos, and disclaimers.\n"
        'Return ONLY a JSON array of objects with exact keys: "item" (clean product name), '
        '"price" (number), "unit" ("lb", "oz", "ea", or "pkg"), and "department" '
        '("meat", "pantry", "dairy_produce", "household", or "other").'
    )

    try:
        resp = _requests.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            json={
                "contents": [{"parts": [{"text": prompt}, *inline_parts]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
            },
            timeout=timeout_seconds,
        )
        if not (200 <= resp.status_code < 300):
            logger.warning("Gemini multimodal ad OCR HTTP %d for %s; falling back to local OCR", resp.status_code, store)
            return [], "fallback_ocr"
        payload = resp.json()
        parts = (payload.get("candidates", [{}])[0].get("content") or {}).get("parts") or []
        raw_json = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
        fence_m = re.search(r"```(?:json)?\s*(\[.*\])\s*```", raw_json, flags=re.DOTALL | re.IGNORECASE)
        if fence_m:
            raw_json = fence_m.group(1).strip()
        parsed_list = json.loads(raw_json)
    except Exception as exc:
        logger.warning("Gemini multimodal ad OCR failed for %s (%s); falling back to local OCR", store, exc)
        return [], "fallback_ocr"

    valid_records = _validate_structured_ocr_records(parsed_list, store=store)
    if not valid_records:
        return [], "fallback_ocr"

    entry = dict(cache.get(file_hash) or {"text": "", "method": "gemini_vision", "cached_at": utc_now_iso()})
    entry["method"] = "gemini_vision"
    entry["structured_items"] = valid_records
    entry["cached_at"] = utc_now_iso()
    cache[file_hash] = entry
    save_ocr_cache(cache, cache_json_path)

    return (
        _structured_dicts_to_flyer_items(
            valid_records, store=store, source_url=source_url, loss_leader_keywords=loss_leader_keywords
        ),
        "gemini_vision",
    )


def run_tesseract_ocr(
    file_bytes: bytes,
    *,
    ext: str = ".pdf",
    max_pages: int = 4,
) -> Tuple[str, str]:
    """Linux/cross-platform OCR fallback using tesseract-ocr (+ pdftoppm for PDFs)."""
    if not file_bytes:
        return "", "empty_input"
    if not shutil.which("tesseract"):
        return "", "tesseract_unavailable"

    suffix = (ext if ext.startswith(".") else f".{ext}").lower()
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            in_file = tmp_path / f"ad{suffix}"
            in_file.write_bytes(file_bytes)

            image_paths: List[Path] = []
            if suffix == ".pdf":
                if not shutil.which("pdftoppm"):
                    return "", "pdftoppm_unavailable"
                prefix = tmp_path / "page"
                proc_pdf = subprocess.run(
                    ["pdftoppm", "-png", "-r", "200", "-f", "1", "-l", str(max_pages), str(in_file), str(prefix)],
                    capture_output=True,
                    timeout=45,
                    check=False,
                )
                if proc_pdf.returncode != 0:
                    logger.warning("pdftoppm exited with code %d", proc_pdf.returncode)
                    return "", "pdftoppm_error"
                image_paths = sorted(tmp_path.glob("page-*.png"))
            else:
                image_paths = [in_file]

            if not image_paths:
                return "", "tesseract_no_pages"

            page_texts: List[str] = []
            for img_path in image_paths[:max_pages]:
                proc_ocr = subprocess.run(
                    ["tesseract", str(img_path), "stdout", "--psm", "11"],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc_ocr.returncode == 0:
                    txt = proc_ocr.stdout.decode("utf-8", errors="replace").strip()
                    if txt:
                        page_texts.append(txt)

            joined = "\n".join(page_texts).strip()
            if len(re.findall(r"[A-Za-z]{2,}", joined)) >= 5:
                return joined, "tesseract_ocr"
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Tesseract OCR failed gracefully: %s", exc)
    return "", "tesseract_empty"


def run_macos_vision_ocr(
    file_bytes: bytes,
    *,
    ext: str = ".pdf",
    cache_dir: Optional[Path] = None,
    cache_json_path: Optional[Path] = None,
    max_pages: int = 4,
) -> Tuple[str, str]:
    """Run local OCR (macOS Vision on Darwin, Tesseract fallback on Linux), cached by SHA-256 hash.

    Returns (extracted_text, method) where method is 'vision_ocr_cache',
    'vision_ocr', 'tesseract_ocr', or an unavailability marker.
    """
    if not file_bytes:
        return "", "empty_input"

    digest = hashlib.sha256(file_bytes).hexdigest()[:24]

    # 1. Check unified data/ocr_cache.json
    json_cache = load_ocr_cache(cache_json_path)
    if digest in json_cache and json_cache[digest].get("text"):
        return json_cache[digest]["text"], "vision_ocr_cache"

    # 2. Check legacy per-file cache_dir/<digest>.txt (preserves backwards compatibility)
    cdir = cache_dir or (PROJECT_ROOT / "data" / "ocr_cache")
    cdir.mkdir(parents=True, exist_ok=True)
    cache_file = cdir / f"{digest}.txt"
    if cache_file.exists():
        cached = cache_file.read_text(encoding="utf-8", errors="replace").strip()
        if cached:
            json_cache[digest] = {"text": cached, "method": "vision_ocr_cache", "cached_at": utc_now_iso()}
            save_ocr_cache(json_cache, cache_json_path)
            return cached, "vision_ocr_cache"

    # 3. Prefer macOS Vision OCR on macOS
    if sys.platform == "darwin":
        bin_path = PROJECT_ROOT / "tools" / "vision_ocr"
        swift_src = PROJECT_ROOT / "tools" / "vision_ocr.swift"
        cmd_prefix: Optional[List[str]] = None
        if bin_path.exists():
            cmd_prefix = [str(bin_path)]
        elif swift_src.exists() and shutil.which("swift"):
            cmd_prefix = ["swift", str(swift_src)]
        if cmd_prefix:
            suffix = ext if ext.startswith(".") else f".{ext}"
            try:
                with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tf:
                    tf.write(file_bytes)
                    tf.flush()
                    proc = subprocess.run(
                        [*cmd_prefix, tf.name, str(max_pages)],
                        capture_output=True,
                        timeout=45,
                        check=False,
                    )
                    if proc.returncode == 0:
                        text = proc.stdout.decode("utf-8", errors="replace").strip()
                        if len(re.findall(r"[A-Za-z]{2,}", text)) >= 5:
                            cache_file.write_text(text, encoding="utf-8")
                            json_cache[digest] = {
                                "text": text,
                                "method": "vision_ocr",
                                "cached_at": utc_now_iso(),
                            }
                            save_ocr_cache(json_cache, cache_json_path)
                            return text, "vision_ocr"
                    else:
                        logger.warning("Vision OCR exited with code %d", proc.returncode)
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("Vision OCR failed gracefully: %s", exc)

    # 4. Cross-platform / Linux fallback: Tesseract OCR (+ pdftoppm for PDFs)
    tess_text, tess_method = run_tesseract_ocr(file_bytes, ext=ext, max_pages=max_pages)
    if tess_text:
        cache_file.write_text(tess_text, encoding="utf-8")
        json_cache[digest] = {"text": tess_text, "method": tess_method, "cached_at": utc_now_iso()}
        save_ocr_cache(json_cache, cache_json_path)
        return tess_text, tess_method

    return "", ("vision_unavailable" if sys.platform != "darwin" else "vision_empty")


def extract_pdf_text(
    pdf_bytes: bytes,
    *,
    use_vision_ocr: bool = False,
    cache_dir: Optional[Path] = None,
    max_pages: int = 4,
) -> Tuple[str, str]:
    """Extract text locally from PDF bytes using pypdf, pdftotext, stdlib, or macOS Vision OCR.

    Returns (extracted_text, method_used). Returns ("", "image_only_or_empty") if unreadable.
    """
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        return "", "invalid_pdf"

    # 1. Try pypdf if installed
    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        pages_text = [p.extract_text() or "" for p in reader.pages]
        joined = "\n".join(pages_text).strip()
        if len(re.findall(r"[A-Za-z]{2,}", joined)) >= 5:
            return joined, "pypdf"
    except ImportError:
        pass
    except Exception as exc:
        logger.warning("pypdf extraction failed: %s", exc)

    # 2. Try pdftotext CLI if installed
    if shutil.which("pdftotext"):
        try:
            proc = subprocess.run(
                ["pdftotext", "-", "-"],
                input=pdf_bytes,
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                decoded = proc.stdout.decode("utf-8", errors="replace").strip()
                if len(re.findall(r"[A-Za-z]{2,}", decoded)) >= 5:
                    return decoded, "pdftotext"
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("pdftotext extraction failed: %s", exc)

    # 3. Pure-Python stdlib fallback for uncompressed / FlateDecode text PDFs
    #    Skip stdlib on scanned PDFs that contain no /Font dictionary when Vision OCR is enabled
    if not (use_vision_ocr and b"/Font" not in pdf_bytes):
        stdlib_text = _extract_pdf_text_stdlib(pdf_bytes)
        if len(re.findall(r"[A-Za-z]{2,}", stdlib_text)) >= 5 and ("$" in stdlib_text or b"/Font" in pdf_bytes or not use_vision_ocr):
            return stdlib_text, "stdlib"

    # 4. Cached native macOS Vision OCR fallback for scanned/image-only PDFs
    if use_vision_ocr:
        ocr_text, ocr_method = run_macos_vision_ocr(
            pdf_bytes, ext=".pdf", cache_dir=cache_dir, max_pages=max_pages
        )
        if ocr_text:
            return ocr_text, ocr_method

    return "", "image_only_or_empty"


_NECOS_LINE_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9\s'&/.,-]{2,65}?)\s+"
    r"(?:(\d+)\s*(?:/|for)\s*\$(\d+(?:\.\d{2})?)|\$(\d+\.\d{2}))"
    r"(?:\s*/?\s*(lb\.?|ea\.?|oz\.?|pkg\.?|bag))?",
    re.IGNORECASE,
)


_OCR_PRICE_TOKEN_RE = re.compile(
    r"(?:(\d+)\s*(?:/|for)\s*\$(\d+(?:\.\d{2})?)|\$(\d+\.\d{2})|\$(\d{3})(?!\d)|\b(\d{2})\s*[¢c]\b)",
    re.IGNORECASE,
)


def _extract_ocr_prices(line: str) -> List[float]:
    """Extract prices including newspaper OCR superscript formats ($519 -> $5.19, 99¢ -> $0.99)."""
    prices: List[float] = []
    for m in _OCR_PRICE_TOKEN_RE.finditer(line):
        if m.group(1) and m.group(2):
            qty = max(1, int(m.group(1)))
            p = round(float(m.group(2)) / qty, 2)
        elif m.group(3):
            p = round(float(m.group(3)), 2)
        elif m.group(4):
            # Newspaper circular superscript cents: $519 -> $5.19, $269 -> $2.69
            p = round(int(m.group(4)) / 100.0, 2)
        elif m.group(5):
            p = round(int(m.group(5)) / 100.0, 2)
        else:
            continue
        if 0.25 <= p <= 80.0:
            prices.append(p)
    return prices


def parse_independent_ad_text(
    text: str,
    *,
    store: str,
    source_url: str,
    loss_leader_keywords: Optional[List[str]] = None,
    description_prefix: str = "Weekly ad PDF",
) -> List[FlyerItem]:
    """Parse extracted independent grocer PDF/OCR text into FlyerItems.

    Supports both inline 'Item $1.99/lb' lines and multi-line newspaper OCR
    where butcher/staple item names sit 1-2 lines above superscript prices ($519 -> $5.19).
    """
    items: List[FlyerItem] = []
    if not text or not text.strip():
        return items

    ll_kws = [k.lower() for k in (loss_leader_keywords or DEFAULT_LOSS_LEADER_KEYWORDS)]
    segments = [seg.strip() for seg in re.split(r"[\r\n|•]+", text) if seg.strip()]

    # Pass 1: Standard inline "Item Name $X.XX/lb" or "Item Name 2/$5.00"
    matched_line_indices = set()
    for idx, seg in enumerate(segments):
        for m in _NECOS_LINE_RE.finditer(seg):
            raw_name = re.sub(r"\s+", " ", m.group(1)).strip(" -:|.,")
            if len(raw_name) < 3:
                continue
            if m.group(2) and m.group(3):
                qty = max(1, int(m.group(2)))
                price = round(float(m.group(3)) / qty, 2)
            elif m.group(4):
                price = round(float(m.group(4)), 2)
            else:
                continue
            if price <= 0 or price > 250:
                continue

            matched_line_indices.add(idx)
            unit_tok = (m.group(5) or "").strip(".").lower()
            pack_hint = f"1 {unit_tok}" if unit_tok in ("lb", "oz", "ea") else None
            low_name = raw_name.lower()
            is_ll = any(kw in low_name for kw in ll_kws)

            items.append(
                FlyerItem(
                    store=store,
                    item_name=raw_name[:100],
                    price=price,
                    pack_size=pack_hint,
                    url=source_url,
                    is_front_page=is_ll,
                    is_loss_leader=is_ll,
                    zip_code="39560",
                    zips=["39560", "39503"],
                    description=description_prefix + (" (4-day sale)" if "4" in source_url.lower() else ""),
                )
            )

    # Pass 2: Multi-line OCR butcher/staple pairing (only on lines not already parsed in Pass 1)
    meat_unit_kws = ("steak", "roast", "pork", "chop", "chicken", "drumstick", "thigh", "beef", "ham", "shrimp", "ribs", "catfish", "sausage", "bacon")
    for idx, seg in enumerate(segments):
        if idx in matched_line_indices:
            continue
        low_seg = seg.lower()
        # Skip legal/address/header lines
        if any(skip in low_seg for skip in ("prices valid", "rain checks", "cards welcome", "quantity rights", "open ", "closed ")):
            continue
        matched_kw = next((kw for kw in sorted(ll_kws, key=len, reverse=True) if kw in low_seg), None)
        if not matched_kw:
            continue
        # Look for price on same line or next 2 lines (excluding lines already matched in Pass 1)
        found_prices = _extract_ocr_prices(seg)
        if not found_prices:
            for nxt_idx in range(idx + 1, min(len(segments), idx + 3)):
                if nxt_idx in matched_line_indices:
                    continue
                found_prices = _extract_ocr_prices(segments[nxt_idx])
                if found_prices:
                    break
        if not found_prices:
            continue
        # Clean item name (strip embedded price tokens)
        clean_name = _OCR_PRICE_TOKEN_RE.sub(" ", seg)
        clean_name = re.sub(r"[^A-Za-z0-9\s'&./-]", " ", clean_name)
        clean_name = clean_description(clean_name, store=store, max_len=85)
        if len(clean_name) < 3:
            clean_name = matched_kw.title()
        # Infer per-lb unit for butcher/meat cuts when no pack size appears
        pack_hint = "1 lb" if any(mk in clean_name.lower() for mk in meat_unit_kws) and not re.search(r"\b\d+\s*(?:lb|oz)\b", clean_name, re.I) else None
        items.append(
            FlyerItem(
                store=store,
                item_name=clean_name[:85],
                price=found_prices[0],
                pack_size=pack_hint,
                url=source_url,
                is_front_page=True,
                is_loss_leader=True,
                zip_code="39560",
                zips=["39560", "39503"],
                description=description_prefix + " (OCR)",
            )
        )

    return dedupe_regional_flyers(items)


def parse_necos_ad_text(
    text: str,
    *,
    source_url: str = "https://necosfamilymarket.com/",
    loss_leader_keywords: Optional[List[str]] = None,
) -> List[FlyerItem]:
    """Parse extracted Neco's Family Market PDF text into FlyerItems."""
    return parse_independent_ad_text(
        text,
        store="Neco's Family Market",
        source_url=source_url,
        loss_leader_keywords=loss_leader_keywords,
        description_prefix="Neco's weekly ad PDF",
    )


def parse_froogles_ad_text(
    text: str,
    *,
    source_url: str = "https://www.froogels.com/",
    loss_leader_keywords: Optional[List[str]] = None,
) -> List[FlyerItem]:
    """Parse extracted Froogle's weekly ad PDF or page text into FlyerItems."""
    return parse_independent_ad_text(
        text,
        store="Froogle's",
        source_url=source_url,
        loss_leader_keywords=loss_leader_keywords,
        description_prefix="Froogle's weekly ad",
    )


def collect_froogles_flyer(
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
) -> Tuple[List[FlyerItem], List[str]]:
    """Check Froogle's official website for linked weekly-ad PDF or page items.

    Fails gracefully if the page is JS-rendered, image-only, or unreachable.
    """
    cfg = config.get("collectors", {}).get("flyers", {}).get("froogles", {})
    if not cfg.get("enabled", True):
        return [], []

    base_url = str(cfg.get("url") or "https://www.froogels.com/")
    weekly_url = str(cfg.get("weekly_ad_url") or "")
    ll_kws = list(cfg.get("loss_leader_keywords") or DEFAULT_LOSS_LEADER_KEYWORDS)
    errors: List[str] = []

    fx_txt = load_fixture_file(fixtures_dir, "froogles_weekly_ad.txt")
    if fx_txt is not None:
        return parse_froogles_ad_text(fx_txt, source_url=base_url, loss_leader_keywords=ll_kws), errors

    cache_rel = config.get("collectors", {}).get("flyers", {}).get("ocr_cache_dir", "data/ocr_cache")
    cache_dir = Path(cache_rel) if Path(cache_rel).is_absolute() else PROJECT_ROOT / cache_rel
    max_pages = int(config.get("collectors", {}).get("flyers", {}).get("ocr_max_pages", 4))

    candidate_urls = [u for u in (weekly_url, base_url) if u]
    items: List[FlyerItem] = []
    pdf_urls: List[str] = []
    img_urls: List[str] = []

    for page_url in candidate_urls:
        res = fetch_with_retry(page_url, config, logger=logger)
        if not res.ok:
            errors.append(f"Froogle's({page_url}): {res.error}")
            continue
        pdf_urls.extend(u for u in find_necos_pdf_urls(res.text, base_url=page_url) if u not in pdf_urls)
        img_urls.extend(u for u in find_weekly_ad_image_urls(res.text, base_url=page_url) if u not in img_urls)
        page_text = strip_html(res.text)
        page_items = parse_froogles_ad_text(page_text, source_url=page_url, loss_leader_keywords=ll_kws)
        if page_items:
            items.extend(page_items)
            break

    for pdf_url in pdf_urls[:2]:
        res_pdf = fetch_with_retry(pdf_url, config, logger=logger)
        if not res_pdf.ok:
            errors.append(f"Froogle's PDF({pdf_url}): {res_pdf.error}")
            continue
        # 1. Prefer Gemini 2.5 Flash multimodal spatial page extraction (never flattens columns!)
        parsed, vis_method = extract_structured_ad_with_gemini_multimodal(
            res_pdf.content,
            ext=".pdf",
            store="Froogle's",
            source_url=pdf_url,
            config=config,
            loss_leader_keywords=ll_kws,
            max_pages=max_pages,
        )
        if parsed:
            logger.info("Extracted %d Froogle's items from %s via %s", len(parsed), pdf_url, vis_method)
            items.extend(parsed)
            continue

        # 2. Fallback: local OCR (Tesseract --psm 11 / macOS Vision) -> regex parser
        text, method = extract_pdf_text(
            res_pdf.content, use_vision_ocr=True, cache_dir=cache_dir, max_pages=max_pages
        )
        if not text:
            msg = f"Froogle's PDF ({Path(pdf_url).name}) unreadable ({method}); skipped gracefully"
            logger.warning(msg)
            errors.append(msg)
            continue
        parsed = parse_froogles_ad_text(text, source_url=pdf_url, loss_leader_keywords=ll_kws)
        logger.info("Extracted %d Froogle's items from %s via %s", len(parsed), pdf_url, method)
        items.extend(parsed)

    for img_url in img_urls[:2]:
        res_img = fetch_with_retry(img_url, config, logger=logger)
        if not res_img.ok:
            errors.append(f"Froogle's image({img_url}): {res_img.error}")
            continue
        ext = Path(img_url.split("?")[0]).suffix or ".jpg"
        parsed, vis_method = extract_structured_ad_with_gemini_multimodal(
            res_img.content,
            ext=ext,
            store="Froogle's",
            source_url=img_url,
            config=config,
            loss_leader_keywords=ll_kws,
            max_pages=1,
        )
        if parsed:
            logger.info("Extracted %d Froogle's items from image %s via %s", len(parsed), img_url, vis_method)
            items.extend(parsed)
            continue
        text, method = run_macos_vision_ocr(res_img.content, ext=ext, cache_dir=cache_dir)
        if text:
            parsed = parse_froogles_ad_text(text, source_url=img_url, loss_leader_keywords=ll_kws)
            logger.info("Extracted %d Froogle's items from image %s via %s", len(parsed), img_url, method)
            items.extend(parsed)

    if not items and not pdf_urls and not img_urls and not errors:
        logger.info("Froogle's website (%s) returned no server-rendered weekly ad PDF/images; skipped gracefully", base_url)

    return dedupe_regional_flyers(items), errors


def collect_necos_flyer(
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
) -> Tuple[List[FlyerItem], List[str]]:
    """Check necosfamilymarket.com for linked weekly-ad / 4-day sale PDFs and extract deals."""
    necos_cfg = config.get("collectors", {}).get("flyers", {}).get("necos", {})
    if not necos_cfg.get("enabled", True):
        return [], []

    necos_url = str(necos_cfg.get("url") or "https://necosfamilymarket.com/")
    ll_kws = list(necos_cfg.get("loss_leader_keywords") or DEFAULT_LOSS_LEADER_KEYWORDS)
    errors: List[str] = []

    # Optional text fixture for offline/demo runs
    fx_txt = load_fixture_file(fixtures_dir, "necos_weekly_ad.txt")
    if fx_txt is not None:
        return parse_necos_ad_text(fx_txt, source_url=necos_url, loss_leader_keywords=ll_kws), errors

    res_home = fetch_with_retry(necos_url, config, logger=logger)
    if not res_home.ok:
        errors.append(f"Neco's homepage: {res_home.error}")
        return [], errors

    pdf_urls = find_necos_pdf_urls(res_home.text, base_url=necos_url)
    if not pdf_urls:
        logger.info("No weekly-ad or 4-day sale PDF links found on %s", necos_url)
        return [], errors

    cache_rel = config.get("collectors", {}).get("flyers", {}).get("ocr_cache_dir", "data/ocr_cache")
    cache_dir = Path(cache_rel) if Path(cache_rel).is_absolute() else PROJECT_ROOT / cache_rel
    max_pages = int(config.get("collectors", {}).get("flyers", {}).get("ocr_max_pages", 4))

    items: List[FlyerItem] = []
    for pdf_url in pdf_urls[:2]:
        res_pdf = fetch_with_retry(pdf_url, config, logger=logger)
        if not res_pdf.ok:
            errors.append(f"Neco's PDF({pdf_url}): {res_pdf.error}")
            continue
        # 1. Prefer Gemini 2.5 Flash multimodal spatial page extraction (never flattens columns!)
        parsed, vis_method = extract_structured_ad_with_gemini_multimodal(
            res_pdf.content,
            ext=".pdf",
            store="Neco's Family Market",
            source_url=pdf_url,
            config=config,
            loss_leader_keywords=ll_kws,
            max_pages=max_pages,
        )
        if parsed:
            logger.info("Extracted %d Neco's items from %s via %s", len(parsed), pdf_url, vis_method)
            items.extend(parsed)
            continue

        # 2. Fallback: local OCR (Tesseract --psm 11 / macOS Vision) -> regex parser
        text, method = extract_pdf_text(
            res_pdf.content, use_vision_ocr=True, cache_dir=cache_dir, max_pages=max_pages
        )
        if not text:
            msg = f"Neco's PDF ({Path(pdf_url).name}) is image-only or unreadable ({method}); skipped gracefully"
            logger.warning(msg)
            errors.append(msg)
            continue
        parsed = parse_necos_ad_text(text, source_url=pdf_url, loss_leader_keywords=ll_kws)
        logger.info("Extracted %d Neco's items from %s via %s", len(parsed), pdf_url, method)
        items.extend(parsed)

    return dedupe_regional_flyers(items), errors


def parse_aldi_weekly_html(html_text: str, source_url: str = "", default_zip: str = "39560") -> List[FlyerItem]:
    """Fallback HTML parser for Aldi weekly specials page."""
    items: List[FlyerItem] = []
    card_re = re.compile(
        r'<(?:div|article)[^>]+class="[^"]*(?:product-tile|box--wrapper|weekly-ad-item)[^"]*"[^>]*>(.*?)</(?:div|article)>',
        re.IGNORECASE | re.DOTALL,
    )
    for m in card_re.finditer(html_text):
        text = strip_html(m.group(1))
        price_m = re.search(r"\$(\d+\.\d{2})", text)
        if not price_m:
            continue
        price = float(price_m.group(1))
        name = text[: price_m.start()].strip(" -|")
        if len(name) >= 3 and price > 0:
            items.append(
                FlyerItem(
                    store="Aldi",
                    item_name=name[:100],
                    price=round(price, 2),
                    url=source_url,
                    zip_code=default_zip,
                )
            )
    return items


def collect_flyers(
    db: DealsDB,
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Pull & deduplicate regional Gulf Coast grocery + retail weekly circulars."""
    flyer_cfg = config.get("collectors", {}).get("flyers", {})
    if not flyer_cfg.get("enabled", True):
        return {"collector": "flyers", "status": "disabled", "saved": 0, "store_counts": {}}

    rep_zips = [
        str(z)
        for z in (
            flyer_cfg.get("representative_zips")
            or config.get("location", {}).get("flyer_representative_zips")
            or DEFAULT_REPRESENTATIVE_ZIPS
        )
    ]
    home_zip = str(config.get("location", {}).get("home_zip", flyer_cfg.get("zip_code", "39560")))
    allowed_stores = {
        normalize_flyer_store(s) or s for s in flyer_cfg.get("stores", [])
    } or (GROCERY_FLYER_STORES | NON_GROCERY_FLYER_STORES)

    flipp_flyers_url = flyer_cfg.get("flipp_flyers_url", "https://backflipp.wishabi.com/flipp/flyers")
    flipp_items_tpl = flyer_cfg.get("flipp_flyer_items_url", "https://backflipp.wishabi.com/flipp/flyers/{flyer_id}")
    rouses_fallback_url = flyer_cfg.get(
        "rouses_gulfport_fallback_url",
        "https://orderonline.rouses.com/online/77gulfport/pages/weeklyad",
    )
    max_grocery = int(flyer_cfg.get("max_items_per_grocery_store", 25))
    max_retail = int(flyer_cfg.get("max_items_per_retail_store", 12))
    ll_kws = [
        k.lower()
        for k in (flyer_cfg.get("necos", {}).get("loss_leader_keywords") or DEFAULT_LOSS_LEADER_KEYWORDS)
    ]

    staples = db.get_staples()
    errors: List[str] = []
    raw_items: List[FlyerItem] = []

    fixture_text = load_fixture_file(fixtures_dir, "flyers_39560.json")
    if fixture_text is not None:
        raw_items.extend(parse_flipp_response(fixture_text, default_zip=home_zip))
    else:
        # Step 1: Discover active Flipp flyers across representative Gulf Coast ZIPs in parallel
        all_flyer_metas: List[Dict[str, Any]] = []
        hard_blocked = False
        zip_specs = [
            {"url": flipp_flyers_url, "params": {"locale": "en-us", "postal_code": z}}
            for z in rep_zips
        ]
        zip_results = fetch_urls_parallel(zip_specs, config, logger=logger)
        for z, res in zip(rep_zips, zip_results):
            if res.ok:
                try:
                    flist = res.text and json.loads(res.text).get("flyers", []) or []
                    for fm in flist:
                        fm["_zip"] = z
                    all_flyer_metas.extend(flist)
                except ValueError:
                    errors.append(f"Flipp flyers({z}): invalid JSON")
            else:
                errors.append(f"Flipp flyers({z}): {res.error}")
                if res.status_code in (401, 403) or (res.error and "ConnectionError" in res.error):
                    hard_blocked = True

        # Step 2: Deduplicate regional flyers by flyer_id BEFORE fetching items in parallel
        primary_flyers = select_primary_flyers_by_store(all_flyer_metas, allowed_stores=allowed_stores)
        item_specs = [
            {"url": flipp_items_tpl.format(flyer_id=fm["id"]), "params": {"locale": "en-us"}}
            for fm in primary_flyers
        ]
        item_results = fetch_urls_parallel(item_specs, config, logger=logger)
        for fm, res_it in zip(primary_flyers, item_results):
            fid = fm["id"]
            store = fm["_store"]
            f_zips = fm.get("_zips", [home_zip])
            if res_it.ok:
                parsed = parse_flipp_response(
                    res_it.text,
                    default_zip=f_zips[0],
                    store_override=store,
                    flyer_url="",
                )
                for p in parsed:
                    p.zips = sorted(set(f_zips))
                raw_items.extend(parsed)
            else:
                errors.append(f"Flipp flyer({store}:{fid}): {res_it.error}")

        # Step 3: Direct fallback for Rouses Gulfport #77 if Flipp returned 0 Rouses items
        has_rouses = any(it.store == "Rouses Markets" for it in raw_items)
        if not has_rouses and not hard_blocked and rouses_fallback_url:
            res_r = fetch_with_retry(rouses_fallback_url, config, logger=logger)
            if res_r.ok:
                r_items, flipp_mid = parse_rouses_gulfport_fallback_html(
                    res_r.text, source_url=rouses_fallback_url
                )
                raw_items.extend(r_items)
                if not r_items and flipp_mid:
                    res_rm = fetch_with_retry(
                        flipp_flyers_url,
                        config,
                        params={"locale": "en-us", "postal_code": "39503", "merchant_id": flipp_mid},
                        logger=logger,
                    )
                    if res_rm.ok:
                        try:
                            rm_flyers = json.loads(res_rm.text).get("flyers", [])
                            if rm_flyers:
                                fid = rm_flyers[0]["id"]
                                res_ri = fetch_with_retry(
                                    flipp_items_tpl.format(flyer_id=fid),
                                    config,
                                    params={"locale": "en-us"},
                                    logger=logger,
                                )
                                if res_ri.ok:
                                    raw_items.extend(
                                        parse_flipp_response(
                                            res_ri.text,
                                            default_zip="39503",
                                            store_override="Rouses Markets",
                                            flyer_url=rouses_fallback_url,
                                        )
                                    )
                        except ValueError:
                            pass
            else:
                errors.append(f"Rouses #77 fallback: {res_r.error}")

    # Step 4: Neco's Family Market & Froogle's direct weekly-ad PDF/page collectors
    necos_items, necos_errors = collect_necos_flyer(config, fixtures_dir=fixtures_dir)
    raw_items.extend(necos_items)
    errors.extend(necos_errors)

    froogles_items, froogles_errors = collect_froogles_flyer(config, fixtures_dir=fixtures_dir)
    raw_items.extend(froogles_items)
    errors.extend(froogles_errors)

    # Deduplicate identical regional chain flyers across the 5 representative ZIPs
    collected_items = dedupe_regional_flyers(raw_items)
    duplicates_collapsed = max(0, len(raw_items) - len(collected_items))

    # Group by store so we prioritize matched staples / loss-leaders / [TODAY ONLY] within lean DB caps
    by_store: Dict[str, List[FlyerItem]] = {}
    for it in collected_items:
        by_store.setdefault(it.store, []).append(it)

    now = utc_now_iso()
    saved = 0
    matched_count = 0
    loss_leaders = 0
    non_grocery_deals = 0
    store_counts: Dict[str, int] = {}

    for store, store_items in sorted(by_store.items()):
        is_grocery = store in GROCERY_FLYER_STORES
        store_counts[store] = len(store_items)

        # Prioritize matched staples, meat/pantry loss-leaders, [TODAY ONLY], and highest discounts
        def _priority_key(it: FlyerItem) -> Tuple[int, int, float, float]:
            m = match_existing_staple(it.item_name, staples) if is_grocery else None
            ll = any(kw in it.item_name.lower() for kw in ll_kws)
            return (
                0 if m else (1 if (it.is_today_only or ll) else 2),
                0 if it.is_front_page else 1,
                -(it.discount_pct or 0.0),
                it.price,
            )

        store_items.sort(key=_priority_key)
        cap = max_grocery if is_grocery else max_retail
        selected_items = store_items[:cap]

        for item in selected_items:
            matched = match_existing_staple(item.item_name, staples) if is_grocery else None
            is_meat_pantry_ll = any(kw in item.item_name.lower() for kw in ll_kws)
            if is_meat_pantry_ll:
                item.is_loss_leader = True

            preferred_unit = matched["unit"] if matched else None
            pack = parse_pack_size(item.item_name, explicit_size=item.pack_size)
            unit_price, norm_unit, eff_price = calculate_unit_price(
                item.price, pack, target_unit=preferred_unit, fee_pct=0.0
            )

            notes: List[str] = []
            if item.is_front_page:
                notes.append("front-page")
            if item.is_loss_leader:
                notes.append("loss-leader")
            if item.is_today_only:
                notes.append("TODAY-ONLY")
            if item.store == "Dollar General":
                notes.append("stacks-with-sat-$5-off-$25")

            is_auto = (
                item.store in ("AutoZone", "O'Reilly Auto Parts", "Advance Auto Parts")
                or "motor oil" in item.item_name.lower()
            )
            category = (
                matched["category"]
                if matched
                else ("auto" if is_auto else ("pantry" if is_grocery else "circular"))
            )

            # Grocery & auto flyer items go to price_history (for baseline/matcher/rebate math)
            if is_grocery or is_auto:
                inserted = db.record_price(
                    item_name=item.item_name,
                    store=item.store,
                    brand=detect_brand(item.item_name, item.store),
                    category=category,
                    raw_price=item.price,
                    effective_price=eff_price,
                    pack_size=pack.total_quantity,
                    pack_unit=pack.unit,
                    normalized_unit=norm_unit,
                    unit_price=unit_price,
                    fee_applied_pct=0.0,
                    observed_at=now,
                    source="flyer",
                    staple_id=matched["id"] if matched else None,
                    url=item.url,
                    metadata={
                        "zip": item.zip_code,
                        "zips": item.zips,
                        "valid_to": item.valid_to,
                        "regular_price": item.regular_price,
                        "is_front_page": item.is_front_page,
                        "is_loss_leader": item.is_loss_leader,
                        "is_today_only": item.is_today_only,
                        "notes": notes,
                    },
                )
                if inserted:
                    saved += 1

            if matched:
                matched_count += 1
                if item.is_loss_leader:
                    loss_leaders += 1

            # Non-grocery circulars, [TODAY ONLY], and grocery loss-leaders / per-lb specials go to deals_found
            is_indie_ll = item.store in ("Neco's Family Market", "Froogle's", "Save A Lot") and item.is_loss_leader
            is_grocery_highlight = is_grocery and (
                item.is_loss_leader
                or item.is_front_page
                or norm_unit == "lb"
                or "bogo" in item.description.lower()
                or " for $" in item.description.lower()
            )
            if not is_grocery or item.is_today_only or is_indie_ll or is_grocery_highlight:
                disc_pct = item.discount_pct
                if disc_pct is None and item.regular_price and item.regular_price > item.price:
                    disc_pct = round(((item.regular_price - item.price) / item.regular_price) * 100.0, 1)

                tags: List[str] = ["circular"]
                if item.is_today_only:
                    tags.append("TODAY-ONLY")
                if item.is_front_page:
                    tags.append("front-page")
                if item.is_loss_leader:
                    tags.append("loss-leader")
                if norm_unit == "lb":
                    tags.append("per-lb")
                if "bogo" in item.description.lower():
                    tags.append("bogo")
                if is_auto:
                    tags.append("auto")
                if disc_pct and disc_pct >= 25.0:
                    tags.append(f"{int(round(disc_pct))}%-off")

                title = (
                    f"[TODAY ONLY] {item.item_name}"
                    if item.is_today_only and not item.item_name.startswith("[TODAY ONLY]")
                    else item.item_name
                )
                score = int(disc_pct or 0) + (40 if item.is_today_only else 0) + (15 if item.is_front_page else 0)
                is_big = bool(
                    item.is_today_only
                    or (disc_pct is not None and disc_pct >= 30.0)
                    or item.is_front_page
                    or is_indie_ll
                )

                db.upsert_deal(
                    source="flyer",
                    store=item.store,
                    category=category,
                    title=title,
                    item_name=item.item_name,
                    price=item.price,
                    regular_price=item.regular_price,
                    discount_pct=disc_pct,
                    unit_price=unit_price if (is_grocery or is_auto or is_indie_ll) else None,
                    unit=norm_unit if (is_grocery or is_auto or is_indie_ll) else None,
                    expires_at=item.valid_to,
                    is_big_deal=is_big,
                    is_watchlist=is_auto or item.is_today_only or is_indie_ll,
                    score=score,
                    tags=tags,
                    url=item.url,
                    raw={
                        "zips": item.zips,
                        "description": item.description,
                        "today_only": item.is_today_only,
                        "department": item.department,
                    },
                )
                non_grocery_deals += 1
                if not is_grocery and not is_auto:
                    saved += 1

    # Record Dollar General's recurring Saturday $5 off $25 stackable coupon note
    if flyer_cfg.get("dollar_general_saturday_note", True):
        db.upsert_coupon(
            store="Dollar General",
            code="SAT-5-OFF-25",
            discount_summary="$5 off $25+ (Saturday digital)",
            min_spend=25.0,
            expires_at=next_saturday_iso(),
            source_url="https://www.dollargeneral.com/deals/coupons",
            fetched_at=now,
        )

    return {
        "collector": "flyers",
        "status": "ok" if saved > 0 or not errors else "degraded",
        "saved": saved,
        "matched_staples": matched_count,
        "loss_leaders": loss_leaders,
        "non_grocery_deals": non_grocery_deals,
        "duplicates_collapsed": duplicates_collapsed,
        "store_counts": store_counts,
        "errors": errors,
    }
