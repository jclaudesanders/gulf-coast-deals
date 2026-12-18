#!/usr/bin/env python3
"""Weekly headless Playwright refresher for data/azure_catalog.csv.

Visits Azure Standard's public storefront in headless Chromium for each watched
bulk staple in data/azure_catalog.csv (preferring SKU search like FL081 / GR052),
extracts live price and in-stock status, and updates the CSV in place ONLY when
prices or availability actually change (preserving existing rows on any timeout
or layout failure).
"""

from __future__ import annotations

import argparse
import csv
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CSV = PROJECT_ROOT / "data" / "azure_catalog.csv"

logger = logging.getLogger("gulf_coast_deals.azure_refresh")

_SKU_RE = re.compile(r"\b([A-Z]{2}\d{3,4})\b")
_PRICE_RE = re.compile(r"\$(\d+(?:\.\d{2}))")


def extract_sku_from_row(row: Dict[str, str]) -> Optional[str]:
    notes = str(row.get("notes") or "")
    m = _SKU_RE.search(notes)
    if m:
        return m.group(1)
    m2 = _SKU_RE.search(str(row.get("item") or ""))
    return m2.group(1) if m2 else None


def parse_azure_rendered_text(
    page_text: str,
    *,
    expected_unit: str = "",
    sku: Optional[str] = None,
) -> Tuple[Optional[float], str]:
    """Extract (live_price, stock_status) from rendered Azure Standard page text."""
    if not page_text or not page_text.strip():
        return None, "unknown"

    low = page_text.lower()
    if any(cue in low for cue in ("out of stock", "temporarily unavailable", "currently unavailable", "sold out")):
        stock_status = "out_of_stock"
    elif any(cue in low for cue in ("add to cart", "in stock", "add to order")):
        stock_status = "in_stock"
    else:
        stock_status = "unknown"

    # Prefer price appearing near SKU or expected pack size (e.g., "25 lb")
    search_windows: List[str] = []
    if sku:
        idx = low.find(sku.lower())
        if idx != -1:
            search_windows.append(page_text[max(0, idx - 200) : idx + 600])
    if expected_unit:
        u_clean = expected_unit.strip().lower()
        idx = low.find(u_clean)
        if idx != -1:
            search_windows.append(page_text[max(0, idx - 150) : idx + 450])
    search_windows.append(page_text[:4000])

    for snippet in search_windows:
        prices = [float(p) for p in _PRICE_RE.findall(snippet) if 1.0 <= float(p) <= 250.0]
        if prices:
            # Filter out obvious unit-price "$0.71/lb" already excluded by >= 1.0, pick first listed pack price
            return round(prices[0], 2), stock_status

    return None, stock_status


def refresh_azure_csv(
    csv_path: Path = DEFAULT_CSV,
    *,
    timeout_ms: int = 25000,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Refresh prices & in-stock flags for watched rows in data/azure_catalog.csv."""
    if not csv_path.exists():
        return {"status": "missing", "updated": 0, "checked": 0, "errors": [f"Missing {csv_path}"]}

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        rows = [dict(r) for r in reader]

    if not rows:
        return {"status": "empty", "updated": 0, "checked": 0, "errors": []}

    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except ImportError as exc:
        return {
            "status": "playwright_unavailable",
            "updated": 0,
            "checked": 0,
            "errors": [f"Playwright not installed: {exc}"],
        }

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    checked = 0
    updated = 0
    errors: List[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 900},
        )
        page = context.new_page()

        for row in rows:
            item = str(row.get("item") or "").strip()
            unit = str(row.get("unit") or "").strip()
            if not item:
                continue
            sku = extract_sku_from_row(row)
            query = sku or item
            url = f"https://www.azurestandard.com/shop/search/{quote_plus(query)}"
            checked += 1
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_selector("text=$", timeout=8000)
                except Exception:
                    page.wait_for_timeout(2500)

                body_text = page.inner_text("body")
                new_price, stock_status = parse_azure_rendered_text(
                    body_text, expected_unit=unit, sku=sku
                )
                # Preserve exact product URL from rendered search results when available
                product_href = ""
                try:
                    link_el = page.query_selector('a[href*="/shop/product/"]')
                    if link_el:
                        href = (link_el.get_attribute("href") or "").strip()
                        if href.startswith("/"):
                            product_href = f"https://www.azurestandard.com{href}"
                        elif href.startswith(("http://", "https://")):
                            product_href = href
                except Exception:
                    product_href = ""

                old_price = str(row.get("price") or "").strip()
                old_stock = str(row.get("in_stock") or "").strip()
                old_url = str(row.get("url") or "").strip()

                changed = False
                if new_price is not None:
                    formatted = f"{new_price:.2f}"
                    if formatted != old_price:
                        row["price"] = formatted
                        changed = True
                if stock_status != "unknown" and stock_status != old_stock:
                    row["in_stock"] = stock_status
                    changed = True
                if product_href and product_href != old_url:
                    row["url"] = product_href
                    changed = True
                elif not old_url:
                    row["url"] = url
                    changed = True

                if changed:
                    row["last_checked"] = today
                    updated += 1
                    logger.info("Updated %s (%s): price=%s stock=%s", item, sku or "query", row["price"], row.get("in_stock", ""))
            except Exception as exc:
                msg = f"Azure Playwright({query}): {type(exc).__name__}: {exc}"
                logger.warning(msg)
                errors.append(msg)

        browser.close()

    if updated > 0 and not dry_run:
        fieldnames = ["item", "unit", "price", "notes", "url", "in_stock", "last_checked"]
        with open(csv_path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {
                        "item": row.get("item", ""),
                        "unit": row.get("unit", ""),
                        "price": row.get("price", ""),
                        "notes": row.get("notes", ""),
                        "url": row.get("url", ""),
                        "in_stock": row.get("in_stock", "unknown"),
                        "last_checked": row.get("last_checked", ""),
                    }
                )

    return {"status": "ok", "checked": checked, "updated": updated, "errors": errors}


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(description="Refresh Azure Standard catalog CSV via headless Playwright")
    parser.add_argument("--csv", type=str, default=str(DEFAULT_CSV), help="Path to data/azure_catalog.csv")
    parser.add_argument("--dry-run", action="store_true", help="Check prices without modifying CSV")
    args = parser.parse_args(argv)

    res = refresh_azure_csv(Path(args.csv), dry_run=args.dry_run)
    print(
        f"[azure-refresh] status={res['status']} checked={res['checked']} "
        f"updated={res['updated']} errors={len(res['errors'])}"
    )
    for err in res["errors"][:5]:
        print(f"  warning: {err}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
