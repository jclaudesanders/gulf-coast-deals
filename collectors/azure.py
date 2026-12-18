"""Azure Standard public catalog collector with configurable 8.5% drop-delivery fee.

Queries public Azure Standard catalog listings for matched staples (prioritizing
Azure Market bulk flours, rice, beans, oats, active dry yeast, spices, and pantry
goods), converts bulk pack sizes (5 lb, 25 lb, 50 lb, etc.) to $/lb or $/oz,
applies the configurable drop fee (default 8.5%), and records fee-adjusted unit
prices for direct comparison against Walmart / Sam's Club baselines.
"""

from __future__ import annotations

import csv
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from collectors.common import fetch_urls_parallel, fetch_with_retry, load_fixture_file, resolve_deal_url, strip_html
from db import DealsDB, PROJECT_ROOT, utc_now_iso
from importer import match_existing_staple
from units import calculate_unit_price, parse_pack_size

logger = logging.getLogger("gulf_coast_deals.collectors.azure")


@dataclass
class AzureProduct:
    title: str
    brand: str
    base_price: float
    pack_size: Optional[str] = None
    sku: Optional[str] = None
    url: str = ""


def parse_azure_catalog(raw_text: str, source_url: str = "") -> List[AzureProduct]:
    """Parse Azure Standard product listings from JSON, JSON-LD, or HTML product cards."""
    products: List[AzureProduct] = []
    stripped = raw_text.strip()

    # Strategy 1: Direct JSON payload (API or fixture snapshot)
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            payload = json.loads(stripped)
            items = payload.get("products", []) if isinstance(payload, dict) else payload
            for it in items:
                price = float(it.get("base_price") or it.get("price") or 0)
                title = str(it.get("title") or it.get("name") or "").strip()
                if title and price > 0:
                    products.append(
                        AzureProduct(
                            title=title,
                            brand=str(it.get("brand") or "Azure Market"),
                            base_price=round(price, 2),
                            pack_size=str(it.get("pack_size") or it.get("size") or "") or None,
                            sku=str(it.get("sku") or it.get("code") or "") or None,
                            url=resolve_deal_url("Azure Standard", title, it.get("url") or source_url),
                        )
                    )
            return products
        except (ValueError, TypeError):
            pass

    # Strategy 2: Schema.org JSON-LD product blocks inside HTML
    ld_blocks = re.findall(
        r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
        raw_text,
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
            name = str(obj.get("name", "")).strip()
            offers = obj.get("offers", {})
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            price_val = offers.get("price") if isinstance(offers, dict) else None
            if not name or price_val is None:
                continue
            try:
                price = float(price_val)
            except (TypeError, ValueError):
                continue
            brand_obj = obj.get("brand", "Azure Market")
            brand = brand_obj.get("name", "Azure Market") if isinstance(brand_obj, dict) else str(brand_obj)
            products.append(
                AzureProduct(
                    title=name,
                    brand=brand,
                    base_price=round(price, 2),
                    sku=str(obj.get("sku") or "") or None,
                    url=resolve_deal_url("Azure Standard", name, obj.get("url") or source_url),
                )
            )

    # Strategy 3: Generic HTML product card parsing
    if not products:
        card_re = re.compile(
            r'<(?:div|article|li)[^>]+class="[^"]*(?:product-card|product-item|ProductCard)[^"]*"[^>]*>(.*?)</(?:div|article|li)>',
            re.IGNORECASE | re.DOTALL,
        )
        for m in card_re.finditer(raw_text):
            block_html = m.group(1)
            text = strip_html(block_html)
            price_m = re.search(r"\$(\d+(?:\.\d{2})?)", text)
            if not price_m:
                continue
            price = float(price_m.group(1))
            if price <= 0:
                continue
            title = text[: price_m.start()].strip(" -|")[:140]
            if len(title) < 4:
                continue
            href_m = re.search(r'href="([^"]+)"', block_html)
            url = href_m.group(1) if href_m else source_url
            if url.startswith("/"):
                url = f"https://www.azurestandard.com{url}"
            brand = "Azure Market" if "azure market" in title.lower() else "Azure Standard"
            products.append(
                AzureProduct(
                    title=title,
                    brand=brand,
                    base_price=round(price, 2),
                    url=resolve_deal_url("Azure Standard", title, url),
                )
            )

    return products


def load_local_azure_csv(csv_path: Path) -> List[AzureProduct]:
    """Load local Azure Standard catalog CSV fallback (item,unit,price,notes)."""
    products: List[AzureProduct] = []
    if not csv_path.exists():
        return products
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            return products
        for row in reader:
            title = str(row.get("item") or row.get("title") or "").strip()
            price_raw = str(row.get("price") or "").replace("$", "").strip()
            if not title or not price_raw:
                continue
            try:
                price = float(price_raw)
            except ValueError:
                continue
            if price <= 0:
                continue
            unit = str(row.get("unit") or row.get("pack_size") or "").strip() or None
            notes = str(row.get("notes") or "").strip()
            brand = "Azure Market Organics" if "organic" in title.lower() else (
                "Azure Market" if "azure market" in title.lower() else "Azure Standard"
            )
            sku_m = re.match(r"^([A-Z]{2}\d{3,4})\b", notes)
            raw_url = str(row.get("url") or "").strip()
            resolved_url = resolve_deal_url("Azure Standard", title, raw_url)
            products.append(
                AzureProduct(
                    title=title,
                    brand=brand,
                    base_price=round(price, 2),
                    pack_size=unit,
                    sku=sku_m.group(1) if sku_m else None,
                    url=resolved_url,
                )
            )
    return products


def get_azure_drop_fee_pct(config: Dict[str, Any]) -> float:
    """Read configurable Azure drop-delivery fee (default 8.5% -> 0.085)."""
    fee = config.get("stores", {}).get("azure_drop_fee_pct")
    if fee is None:
        fee = config.get("collectors", {}).get("azure", {}).get("drop_fee_pct", 0.085)
    return float(fee)


def collect_azure_prices(
    db: DealsDB,
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Collect public Azure Standard bulk catalog prices and apply drop fee."""
    azure_cfg = config.get("collectors", {}).get("azure", {})
    if not azure_cfg.get("enabled", True):
        return {"collector": "azure", "status": "disabled", "saved": 0}

    drop_fee_pct = get_azure_drop_fee_pct(config)
    url_tpl = azure_cfg.get("search_url_template", "https://www.azurestandard.com/shop/search/{query}")
    staples = db.get_staples()
    errors: List[str] = []
    products: List[AzureProduct] = []

    fixture_text = load_fixture_file(fixtures_dir, "azure_catalog.json")
    used_csv_fallback = False
    if fixture_text is not None:
        products.extend(parse_azure_catalog(fixture_text, source_url=""))
    else:
        # Query only Azure-relevant seeded/configured staples in parallel
        query_staples = [s for s in staples if s.get("azure_query") or s.get("is_seeded")][:15] or staples[:10]
        queries = [staple.get("azure_query") or staple["canonical_name"] for staple in query_staples]
        specs = [{"url": url_tpl.format(query=quote_plus(q))} for q in queries]
        for query, spec, res in zip(queries, specs, fetch_urls_parallel(specs, config, logger=logger)):
            if res.ok:
                products.extend(parse_azure_catalog(res.text, source_url=spec["url"]))
            else:
                errors.append(f"Azure({query}): {res.error}")

        # Fallback to local data/azure_catalog.csv when site is client-rendered and yields 0 static products
        if not products:
            csv_rel = azure_cfg.get("local_catalog_csv", "data/azure_catalog.csv")
            csv_path = Path(csv_rel) if Path(csv_rel).is_absolute() else PROJECT_ROOT / csv_rel
            csv_products = load_local_azure_csv(csv_path)
            if csv_products:
                logger.info("Azure live HTML yielded 0 static products; loaded %d items from %s", len(csv_products), csv_path.name)
                products.extend(csv_products)
                used_csv_fallback = True

    now = utc_now_iso()
    saved = 0
    matched_count = 0

    for prod in products:
        matched = match_existing_staple(prod.title, staples)
        preferred_unit = matched["unit"] if matched else None
        pack = parse_pack_size(prod.title, explicit_size=prod.pack_size)
        unit_price_with_fee, norm_unit, eff_price = calculate_unit_price(
            prod.base_price,
            pack,
            target_unit=preferred_unit,
            fee_pct=drop_fee_pct,
        )
        base_unit_price, _, _ = calculate_unit_price(
            prod.base_price,
            pack,
            target_unit=preferred_unit,
            fee_pct=0.0,
        )

        inserted = db.record_price(
            item_name=prod.title,
            store="Azure Standard",
            brand=prod.brand,
            category=matched["category"] if matched else "pantry",
            raw_price=prod.base_price,
            effective_price=eff_price,
            pack_size=pack.total_quantity,
            pack_unit=pack.unit,
            normalized_unit=norm_unit,
            unit_price=unit_price_with_fee,
            fee_applied_pct=drop_fee_pct,
            observed_at=now,
            source="azure",
            staple_id=matched["id"] if matched else None,
            url=resolve_deal_url("Azure Standard", prod.title, prod.url),
            metadata={
                "sku": prod.sku,
                "base_unit_price": base_unit_price,
                "drop_fee_pct": drop_fee_pct,
                "pack_label": f"{pack.total_quantity:g} {pack.unit}",
            },
        )
        if inserted:
            saved += 1
        if matched:
            matched_count += 1

    return {
        "collector": "azure",
        "status": "ok" if saved > 0 or not errors else "degraded",
        "saved": saved,
        "matched_staples": matched_count,
        "drop_fee_pct": drop_fee_pct,
        "used_csv_fallback": used_csv_fallback,
        "errors": errors,
    }
