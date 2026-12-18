"""Local-first Walmart & Sam's Club CSV/text receipt importer.

Reads manually exported CSV or text receipts from data/receipts/ (never performs
automated logins), extracts item names, pack sizes, and purchase dates, computes
normalized unit prices ($/lb, $/oz, $/qt, $/ea), records price_history, and
auto-populates the staples table for items purchased 2+ times.
"""

from __future__ import annotations

import csv
import hashlib
import logging
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from db import DealsDB, PROJECT_ROOT, load_config, resolve_db_path, utc_now_iso
from units import calculate_unit_price, canonicalize_unit, lookup_weight_override, parse_pack_size

logger = logging.getLogger("gulf_coast_deals.importer")

# Store-brand prefixes to strip when canonicalizing an item name
BRAND_PREFIXES = [
    "great value",
    "gv",
    "member's mark",
    "members mark",
    "mm",
    "simply nature",
    "millville",
    "baker's corner",
    "bakers corner",
    "dakota's pride",
    "dakotas pride",
    "stonemill",
    "earthly grains",
    "azure market organics",
    "azure market",
    "azure standard",
    "supertech",
    "equate",
    "fleischmann's",
    "fleischmann",
    "king arthur",
    "gold medal",
    "quaker",
    "mccormick",
    "mobil 1",
    "pennzoil",
    "valvoline",
    "wix",
    "fram",
    "prestone",
    "bosch",
]


@dataclass
class ReceiptLine:
    store: str
    purchase_date: str  # YYYY-MM-DD
    raw_item: str
    price: float
    quantity: int = 1
    explicit_size: Optional[str] = None
    explicit_unit_price: Optional[Tuple[float, str]] = None
    brand: Optional[str] = None
    category: Optional[str] = None
    source_file: str = ""
    line_num: int = 0


_EXPLICIT_UNIT_PRICE_RE = re.compile(
    r"(?:\$(\d+(?:\.\d{1,4})?)|(\d+(?:\.\d{1,2})?)\s*[¢c])\s*/\s*(fl\.?\s*oz|lb|lbs|oz|ea|each|ct|qt|gal)\b",
    re.IGNORECASE,
)


def parse_explicit_unit_price(raw: str) -> Optional[Tuple[float, str]]:
    """Parse Walmart 'Price per Unit' strings like '$14.94/lb', '49.5¢/oz', '16.6¢/fl oz'."""
    if not raw or not raw.strip():
        return None
    m = _EXPLICIT_UNIT_PRICE_RE.search(raw.strip())
    if not m:
        return None
    if m.group(1):
        val = float(m.group(1))
    elif m.group(2):
        val = float(m.group(2)) / 100.0
    else:
        return None
    unit = canonicalize_unit(m.group(3))
    if val <= 0:
        return None
    return round(val, 4), unit


def normalize_store_name(raw_store: str, filename: str = "") -> str:
    combined = f"{raw_store} {filename}".lower()
    if "sam" in combined:
        return "Sam's Club"
    if "walmart" in combined or "wm" in combined:
        return "Walmart"
    if "aldi" in combined:
        return "Aldi"
    if "azure" in combined:
        return "Azure Standard"
    return raw_store.strip() or "Walmart"


def detect_brand(item_name: str, store: str) -> Optional[str]:
    low = item_name.lower()
    if re.search(r"\b(gv|great value)\b", low):
        return "Great Value"
    if re.search(r"\b(mm|member'?s mark)\b", low):
        return "Member's Mark"
    if "azure market" in low:
        return "Azure Market"
    if "supertech" in low:
        return "SuperTech"
    if "simply nature" in low:
        return "Simply Nature"
    if "millville" in low:
        return "Millville"
    if "baker's corner" in low or "bakers corner" in low:
        return "Baker's Corner"
    if "stonemill" in low:
        return "Stonemill"
    if "dakota's pride" in low or "dakotas pride" in low:
        return "Dakota's Pride"
    if "fleischmann" in low:
        return "Fleischmann's"
    if "mobil 1" in low:
        return "Mobil 1"
    if store == "Walmart" and low.startswith("gv "):
        return "Great Value"
    if store == "Sam's Club" and low.startswith("mm "):
        return "Member's Mark"
    return None


def parse_date_string(raw: str) -> str:
    raw = raw.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d", "%b %d, %Y", "%m-%d-%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    # Try regex extraction from noisy text
    m = re.search(r"(\d{4}-\d{2}-\d{2})", raw)
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})", raw)
    if m2:
        return parse_date_string(m2.group(1))
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def canonicalize_item_name(raw_item: str) -> str:
    """Strip brand prefixes, pack sizes, and noise to derive a stable staple name."""
    s = raw_item.lower().strip()
    # Remove UPC / SKU numbers (6+ digits)
    s = re.sub(r"\b\d{6,}\b", " ", s)
    # Remove pack sizes like "2 x 5 lb", "25 lb", "14.1oz", "5 qt"
    s = re.sub(
        r"\b\d+\s*(?:pk|pack|ct)?\s*(?:x|×|/)\s*\d+(?:\.\d+)?\s*"
        r"(?:fl\.?\s*oz|lbs?|oz|g|kg|qt|gal|ct|ea|pk|pack)\b",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"\b\d+(?:\.\d+)?\s*[-]?\s*"
        r"(?:fl\.?\s*oz|lbs?|pounds?|oz|ounces?|grams?|gm|g|kg|qts?|quarts?|gals?|gallons?|ct|count|ea|pk|pack)\b\.?",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    # Remove known brand prefixes
    for bp in sorted(BRAND_PREFIXES, key=len, reverse=True):
        s = re.sub(rf"\b{re.escape(bp)}\b", " ", s)
    # Clean punctuation & extra spaces
    s = re.sub(r"[^a-z0-9\s-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or raw_item.lower().strip()


def match_existing_staple(
    raw_item: str,
    staples: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Match a receipt item name against configured/existing staples by keyword specificity."""
    norm = f" {raw_item.lower()} {canonicalize_item_name(raw_item)} "
    best_match = None
    best_score = 0

    for staple in staples:
        canonical = staple["canonical_name"].lower()
        keywords = staple.get("keywords") or [canonical]
        for kw in [canonical, *keywords]:
            kw_low = kw.strip().lower()
            if not kw_low:
                continue
            if re.search(rf"(?<!\w){re.escape(kw_low)}(?!\w)", norm):
                score = len(kw_low) + (10 if kw_low == canonical else 0)
                if score > best_score:
                    best_score = score
                    best_match = staple
    return best_match


def infer_category(item_name: str, config: Dict[str, Any]) -> str:
    low = item_name.lower()
    for auto_item in config.get("auto_watchlist", []):
        for kw in auto_item.get("keywords", []):
            if kw.lower() in low:
                return "auto"
    if any(w in low for w in ("flour", "yeast", "sugar", "baking")):
        return "baking"
    if any(w in low for w in ("pepper", "garlic", "cumin", "cinnamon", "paprika", "spice", "oregano", "salt")):
        return "spices"
    return "pantry"


def _parse_tabular_rows(
    rows: List[Dict[str, Any]],
    fieldnames: List[str],
    filename: str,
) -> List[ReceiptLine]:
    lines: List[ReceiptLine] = []
    field_map = {f.strip().lower(): f for f in fieldnames if f}

    def pick(row: Dict[str, Any], *candidates: str) -> str:
        for c in candidates:
            col = field_map.get(c)
            if col and row.get(col) is not None and str(row[col]).strip() != "":
                return str(row[col]).strip()
        return ""

    # Skip order-level summary CSVs (e.g., Sam's Club Order History reports without line items)
    if "order history" in filename.lower() and "product description" not in field_map and "product name" not in field_map:
        return lines

    for idx, row in enumerate(rows, start=2):
        order_status = pick(row, "product order type", "status", "order status").lower()
        if any(bad in order_status for bad in ("cancel", "return", "refund")):
            continue

        raw_item = pick(row, "product description", "product name", "item_name", "item", "description", "product", "name")
        price_each_str = pick(
            row,
            "total unit price paid (before-tax)",
            "price each",
            "unit price",
            "unit_cost",
            "item_price",
        )
        price_str = pick(
            row,
            "price paid (before-tax)",
            "line item total",
            "price",
            "total",
            "amount",
            "line_total",
            "unit_total",
            "extended_price",
        )
        if not raw_item or (not price_each_str and not price_str):
            continue

        qty_str = pick(row, "product quantity", "qty", "quantity", "count")
        try:
            qty = max(1, int(float(qty_str))) if qty_str else 1
        except ValueError:
            qty = 1

        chosen_price_str = price_each_str or price_str
        cleaned_price = re.sub(r"[^0-9.-]", "", chosen_price_str)
        if not cleaned_price:
            continue
        try:
            price = float(cleaned_price)
        except ValueError:
            continue
        if price <= 0:
            continue

        # When only extended Price/Total was provided and Qty > 1, divide by Qty for per-item price
        if not price_each_str and qty > 1 and (
            "total" in " ".join(field_map.keys()) or "price each" in field_map or "order number" in field_map or "order id" in field_map
        ):
            unit_total_price = price / qty
        else:
            unit_total_price = price

        raw_date = pick(row, "purchase_date", "order date", "date", "order_date", "transaction_date")
        raw_store = pick(row, "store", "retailer", "merchant")
        if not raw_store:
            prod_url = pick(row, "product url", "product image").lower()
            if "samsclub" in prod_url or "sams" in filename.lower():
                raw_store = "Sam's Club"
            elif "walmart item id" in field_map or "walmart" in prod_url:
                raw_store = "Walmart"
        explicit_size = pick(row, "pack_size", "size", "weight", "unit_size")
        explicit_up_raw = pick(row, "price per unit", "unit_price_display")
        explicit_up = parse_explicit_unit_price(explicit_up_raw)
        brand = pick(row, "brand")
        raw_category = pick(row, "category")

        store = normalize_store_name(raw_store, filename)
        pdate = parse_date_string(raw_date) if raw_date else datetime.now(timezone.utc).strftime("%Y-%m-%d")

        for q_idx in range(qty):
            lines.append(
                ReceiptLine(
                    store=store,
                    purchase_date=pdate,
                    raw_item=raw_item,
                    price=round(unit_total_price, 2),
                    quantity=1,
                    explicit_size=explicit_size or None,
                    explicit_unit_price=explicit_up,
                    brand=brand or detect_brand(raw_item, store),
                    category=raw_category or None,
                    source_file=filename,
                    line_num=idx * 100 + q_idx,
                )
            )
    return lines


def parse_csv_receipt(path: Path) -> List[ReceiptLine]:
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            return []
        return _parse_tabular_rows(list(reader), list(reader.fieldnames), path.name)


def parse_xlsx_receipt(path: Path) -> List[ReceiptLine]:
    """Parse Walmart/Sam's .xlsx order exports natively using stdlib zipfile + XML (preferring 'Items' sheet)."""
    ns_main = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    ns_rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    try:
        with zipfile.ZipFile(path, "r") as zf:
            # Shared strings table
            shared_strings: List[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in ss_root.findall("m:si", ns_main):
                    parts = [t.text or "" for t in si.findall(".//m:t", ns_main)]
                    shared_strings.append("".join(parts))

            # Map sheet names -> target xml paths
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rid_to_target = {
                el.attrib.get("Id", ""): el.attrib.get("Target", "").lstrip("/")
                for el in rels_root
            }
            sheets: List[Tuple[str, str]] = []
            for sh in wb_root.findall(".//m:sheet", ns_main):
                name = sh.attrib.get("name", "")
                rid = sh.attrib.get(ns_rel, "")
                tgt = rid_to_target.get(rid, "")
                if tgt and not tgt.startswith("xl/"):
                    tgt = f"xl/{tgt}"
                if tgt in zf.namelist():
                    sheets.append((name, tgt))

            if not sheets:
                return []
            # Prefer "Items" sheet when present (standard Walmart Order History export)
            chosen_target = next((t for n, t in sheets if n.strip().lower() == "items"), sheets[0][1])
            sh_root = ET.fromstring(zf.read(chosen_target))

            def _col_index(cell_ref: str) -> int:
                letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
                idx = 0
                for ch in letters:
                    idx = idx * 26 + (ord(ch) - ord("A") + 1)
                return max(0, idx - 1)

            table: List[List[str]] = []
            for row_el in sh_root.findall(".//m:sheetData/m:row", ns_main):
                row_vals: Dict[int, str] = {}
                max_c = 0
                for c_el in row_el.findall("m:c", ns_main):
                    ci = _col_index(c_el.attrib.get("r", "A1"))
                    max_c = max(max_c, ci)
                    ctype = c_el.attrib.get("t", "")
                    val = ""
                    if ctype == "s":
                        v_el = c_el.find("m:v", ns_main)
                        if v_el is not None and v_el.text and v_el.text.isdigit():
                            si_idx = int(v_el.text)
                            if 0 <= si_idx < len(shared_strings):
                                val = shared_strings[si_idx]
                    elif ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c_el.findall(".//m:t", ns_main))
                    else:
                        v_el = c_el.find("m:v", ns_main)
                        if v_el is not None and v_el.text is not None:
                            val = v_el.text
                    row_vals[ci] = val.strip()
                if any(row_vals.values()):
                    table.append([row_vals.get(i, "") for i in range(max_c + 1)])

            if len(table) < 2:
                return []
            headers = table[0]
            dict_rows = [
                {headers[i]: (r[i] if i < len(r) else "") for i in range(len(headers)) if headers[i]}
                for r in table[1:]
            ]
            return _parse_tabular_rows(dict_rows, headers, path.name)
    except Exception as exc:
        logger.warning("Failed to parse XLSX receipt %s: %s", path.name, exc)
        return []


# Plain-text Walmart / Sam's Club receipt line pattern:
# e.g. "GV LONG GRAIN RICE 20LB    007874212345 F    11.48 N"
# or   "MM ROLLED OATS 10 LB                         9.98"
_TXT_ITEM_RE = re.compile(
    r"^(?P<item>[A-Za-z][A-Za-z0-9\s'&/.,#-]{2,}?)\s+"
    r"(?:(?P<upc>\d{6,14})\s+)?"
    r"(?:[A-Z]\s+)?"
    r"\$?(?P<price>\d+\.\d{2})\s*(?:[A-Z])?$"
)

_SKIP_TXT_KEYWORDS = (
    "subtotal",
    "sub total",
    "tax",
    "total",
    "visa",
    "mastercard",
    "debit",
    "change due",
    "savings",
    "instant savings",
    "items sold",
    "balance",
    "cash",
)


def parse_text_receipt(path: Path) -> List[ReceiptLine]:
    content = path.read_text(encoding="utf-8", errors="replace")
    raw_lines = content.splitlines()

    store = normalize_store_name("", path.name)
    purchase_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Detect store and date from header lines
    for line in raw_lines[:15]:
        low = line.lower()
        if "sam's club" in low or "sams club" in low:
            store = "Sam's Club"
        elif "walmart" in low:
            store = "Walmart"
        elif "aldi" in low:
            store = "Aldi"
        date_m = re.search(r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})", line)
        if date_m:
            purchase_date = parse_date_string(date_m.group(1))

    items: List[ReceiptLine] = []
    for idx, raw_line in enumerate(raw_lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        low = line.lower()
        if any(skip in low for skip in _SKIP_TXT_KEYWORDS):
            continue
        m = _TXT_ITEM_RE.match(line)
        if not m:
            continue
        item_name = re.sub(r"\s+", " ", m.group("item")).strip(" -")
        price = float(m.group("price"))
        if price <= 0 or len(item_name) < 3:
            continue
        items.append(
            ReceiptLine(
                store=store,
                purchase_date=purchase_date,
                raw_item=item_name,
                price=price,
                brand=detect_brand(item_name, store),
                source_file=path.name,
                line_num=idx,
            )
        )
    return items


def import_receipts(
    db: DealsDB,
    config: Dict[str, Any],
    receipts_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Ingest all CSV and TXT receipts in data/receipts/ and auto-populate staples."""
    db.seed_from_config(config)

    rdir = Path(receipts_dir) if receipts_dir else PROJECT_ROOT / config.get("importer", {}).get("receipts_dir", "data/receipts")
    min_purchases = int(config.get("importer", {}).get("min_purchases_for_staple", 2))
    window_days = int(config.get("importer", {}).get("baseline_window_days", 30))

    if not rdir.exists():
        logger.warning("Receipts directory does not exist: %s", rdir)
        return {"files_processed": 0, "lines_parsed": 0, "rows_inserted": 0, "staples_updated": 0}

    files = sorted(
        p for p in rdir.iterdir()
        if p.is_file() and p.suffix.lower() in (".csv", ".txt", ".xlsx")
    )

    all_lines: List[ReceiptLine] = []
    for fpath in files:
        ext = fpath.suffix.lower()
        if ext == ".csv":
            parsed = parse_csv_receipt(fpath)
        elif ext == ".xlsx":
            parsed = parse_xlsx_receipt(fpath)
        else:
            parsed = parse_text_receipt(fpath)
        logger.info("Parsed %d receipt lines from %s", len(parsed), fpath.name)
        all_lines.extend(parsed)

    seeded_staples = db.get_staples()
    rows_inserted = 0

    # Track observations grouped by canonical item key to auto-populate staples bought 2+ times
    grouped_obs: Dict[str, List[Tuple[ReceiptLine, float, str, Optional[int], str]]] = defaultdict(list)

    for rline in all_lines:
        matched = match_existing_staple(rline.raw_item, seeded_staples)
        preferred_unit = matched["unit"] if matched else None
        pack = parse_pack_size(rline.raw_item, explicit_size=rline.explicit_size)
        unit_price, norm_unit, eff_price = calculate_unit_price(
            rline.price, pack, target_unit=preferred_unit, fee_pct=0.0
        )
        # Prefer Walmart's exact Price per Unit for variable-weight meat/produce or missing sizes
        if rline.explicit_unit_price and not matched:
            exp_up, exp_u = rline.explicit_unit_price
            if exp_up > 0 and (exp_u != "ea" or norm_unit == "ea"):
                unit_price, norm_unit = exp_up, exp_u

        canonical_key = matched["canonical_name"] if matched else canonicalize_item_name(rline.raw_item)
        category = (
            matched["category"]
            if matched
            else (rline.category.lower() if rline.category else infer_category(rline.raw_item, config))
        )
        staple_id = matched["id"] if matched else None

        grouped_obs[canonical_key].append((rline, unit_price, norm_unit, staple_id, category))

        entry_hash = hashlib.sha256(
            f"receipt|{rline.source_file}|{rline.line_num}|{rline.purchase_date}|{rline.raw_item.lower()}|{rline.price:.2f}".encode("utf-8")
        ).hexdigest()[:24]

        inserted = db.record_price(
            item_name=rline.raw_item,
            store=rline.store,
            brand=rline.brand,
            category=category,
            raw_price=rline.price,
            effective_price=eff_price,
            pack_size=pack.total_quantity,
            pack_unit=pack.unit,
            normalized_unit=norm_unit,
            unit_price=unit_price,
            fee_applied_pct=0.0,
            observed_at=f"{rline.purchase_date}T12:00:00+00:00",
            source="receipt",
            staple_id=staple_id,
            metadata={"source_file": rline.source_file, "canonical_key": canonical_key},
            entry_hash=entry_hash,
        )
        if inserted:
            rows_inserted += 1

    # Auto-populate staples bought >= min_purchases times and update rolling baseline unit price
    staples_updated = 0
    cutoff_date = (datetime.now(timezone.utc) - timedelta(days=window_days)).strftime("%Y-%m-%d")

    for canonical_key, obs_list in grouped_obs.items():
        purchase_count = len(obs_list)
        existing_id = obs_list[0][3]
        if purchase_count < min_purchases and existing_id is None:
            continue

        # Prefer 30-day rolling window, then last 180 days, then 3 most recent purchases
        # so multi-year history (2022-2026) doesn't skew current 2026 baselines
        cutoff_180 = (datetime.now(timezone.utc) - timedelta(days=180)).strftime("%Y-%m-%d")
        recent_prices = [up for (rl, up, _, _, _) in obs_list if rl.purchase_date >= cutoff_date]
        if recent_prices:
            baseline_prices = recent_prices
        else:
            semi_recent = [up for (rl, up, _, _, _) in obs_list if rl.purchase_date >= cutoff_180]
            if semi_recent:
                baseline_prices = semi_recent
            else:
                sorted_obs = sorted(obs_list, key=lambda t: t[0].purchase_date, reverse=True)
                baseline_prices = [up for (_, up, _, _, _) in sorted_obs[:3]]
        rolling_baseline = round(sum(baseline_prices) / len(baseline_prices), 4)
        last_date = max(rl.purchase_date for (rl, _, _, _, _) in obs_list)
        # Use unit/category from most recent observation
        latest_obs = max(obs_list, key=lambda t: t[0].purchase_date)
        norm_unit = latest_obs[2]
        category = latest_obs[4]

        staple_id = db.upsert_staple(
            canonical_name=canonical_key,
            category=category,
            unit=norm_unit,
            baseline_unit_price=rolling_baseline,
            purchase_count=purchase_count,
            last_purchased=last_date,
        )

        # Backfill staple_id on any newly auto-populated price_history rows
        if existing_id is None:
            db.conn.execute(
                """
                UPDATE price_history
                SET staple_id = ?
                WHERE staple_id IS NULL
                  AND source = 'receipt'
                  AND json_extract(metadata_json, '$.canonical_key') = ?
                """,
                (staple_id, canonical_key),
            )
            db.conn.commit()
        staples_updated += 1

    return {
        "files_processed": len(files),
        "lines_parsed": len(all_lines),
        "rows_inserted": rows_inserted,
        "staples_updated": staples_updated,
    }


def renormalize_db_units(
    db: DealsDB,
    config: Dict[str, Any],
) -> Dict[str, int]:
    """Re-normalize existing /ea rows in price_history & staples using WEIGHT_OVERRIDES in-place.

    Never wipes deals.db; only updates rows whose item_name matches WEIGHT_OVERRIDES
    and refreshes affected staples' unit & rolling baseline_unit_price.
    """
    window_days = int(config.get("importer", {}).get("baseline_window_days", 30))
    cutoff_30 = (datetime.now(timezone.utc) - timedelta(days=window_days)).strftime("%Y-%m-%d")
    cutoff_180 = (datetime.now(timezone.utc) - timedelta(days=180)).strftime("%Y-%m-%d")

    ph_rows = db.conn.execute(
        """
        SELECT id, staple_id, item_name, raw_price, fee_applied_pct, normalized_unit
        FROM price_history
        WHERE normalized_unit = 'ea'
        """
    ).fetchall()

    ph_updated = 0
    touched_staple_ids: set[int] = set()

    for r in ph_rows:
        override = lookup_weight_override(str(r["item_name"]))
        if override is None:
            continue
        fee = float(r["fee_applied_pct"] or 0.0)
        unit_price, norm_unit, eff_price = calculate_unit_price(
            float(r["raw_price"]), override, fee_pct=fee
        )
        db.conn.execute(
            """
            UPDATE price_history
            SET pack_size = ?, pack_unit = ?, normalized_unit = ?,
                unit_price = ?, effective_price = ?
            WHERE id = ?
            """,
            (override.total_quantity, override.unit, norm_unit, unit_price, eff_price, int(r["id"])),
        )
        ph_updated += 1
        if r["staple_id"] is not None:
            touched_staple_ids.add(int(r["staple_id"]))

    # Also check any /ea staple whose canonical_name matches WEIGHT_OVERRIDES
    for srow in db.conn.execute("SELECT id, canonical_name FROM staples WHERE unit = 'ea'").fetchall():
        if lookup_weight_override(str(srow["canonical_name"])) is not None:
            touched_staple_ids.add(int(srow["id"]))

    staples_updated = 0
    now = utc_now_iso()
    for sid in sorted(touched_staple_ids):
        obs = db.conn.execute(
            """
            SELECT unit_price, normalized_unit, substr(observed_at, 1, 10) AS obs_date
            FROM price_history
            WHERE staple_id = ? AND source = 'receipt'
            ORDER BY observed_at DESC
            """,
            (sid,),
        ).fetchall()
        if not obs:
            continue
        norm_unit = str(obs[0]["normalized_unit"])
        recent_30 = [float(o["unit_price"]) for o in obs if str(o["obs_date"]) >= cutoff_30]
        if recent_30:
            prices = recent_30
        else:
            recent_180 = [float(o["unit_price"]) for o in obs if str(o["obs_date"]) >= cutoff_180]
            prices = recent_180 if recent_180 else [float(o["unit_price"]) for o in obs[:3]]
        baseline = round(sum(prices) / len(prices), 4)
        db.conn.execute(
            """
            UPDATE staples
            SET unit = ?, baseline_unit_price = ?, updated_at = ?
            WHERE id = ?
            """,
            (norm_unit, baseline, now, sid),
        )
        staples_updated += 1

    db.conn.commit()
    return {
        "price_history_updated": ph_updated,
        "staples_updated": staples_updated,
    }


def main() -> None:
    config = load_config()
    db_path = resolve_db_path(config)
    with DealsDB(db_path) as db:
        stats = import_receipts(db, config)
    print(
        f"Imported {stats['lines_parsed']} receipt lines from {stats['files_processed']} files "
        f"({stats['rows_inserted']} new price records, {stats['staples_updated']} staples updated)."
    )


if __name__ == "__main__":
    main()
