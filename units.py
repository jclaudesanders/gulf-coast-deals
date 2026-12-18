"""Pack-size extraction, unit normalization, and unit-price math."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Tuple

# Conversion factors to base units:
# - Mass base: oz (1 lb = 16 oz, 1 kg = 35.27396195 oz, 1 g = 0.03527396195 oz)
# - Volume base: fl_oz (1 gal = 128 fl oz, 1 qt = 32 fl oz, 1 pt = 16 fl oz, 1 L = 33.8140227 fl oz)
# - Count base: ea

MASS_TO_OZ = {
    "oz": 1.0,
    "ounce": 1.0,
    "ounces": 1.0,
    "lb": 16.0,
    "lbs": 16.0,
    "pound": 16.0,
    "pounds": 16.0,
    "#": 16.0,
    "g": 0.03527396195,
    "gm": 0.03527396195,
    "gram": 0.03527396195,
    "grams": 0.03527396195,
    "kg": 35.27396195,
    "kgs": 35.27396195,
    "kilogram": 35.27396195,
    "kilograms": 35.27396195,
}

VOLUME_TO_FL_OZ = {
    "fl oz": 1.0,
    "fl. oz": 1.0,
    "fl. oz.": 1.0,
    "floz": 1.0,
    "fluid oz": 1.0,
    "pt": 16.0,
    "pint": 16.0,
    "pints": 16.0,
    "qt": 32.0,
    "qts": 32.0,
    "quart": 32.0,
    "quarts": 32.0,
    "gal": 128.0,
    "gals": 128.0,
    "gallon": 128.0,
    "gallons": 128.0,
    "ml": 0.0338140227,
    "l": 33.8140227,
    "liter": 33.8140227,
    "liters": 33.8140227,
    "litre": 33.8140227,
    "litres": 33.8140227,
}

COUNT_UNITS = {
    "ea",
    "each",
    "ct",
    "count",
    "pk",
    "pack",
    "packs",
    "pc",
    "pcs",
    "piece",
    "pieces",
    "bag",
    "bags",
    "jar",
    "jars",
    "can",
    "cans",
    "box",
    "boxes",
    "bottle",
    "bottles",
    "pair",
    "roll",
    "rolls",
}

UNIT_CANONICAL_MAP = {
    "oz": "oz",
    "ounce": "oz",
    "ounces": "oz",
    "lb": "lb",
    "lbs": "lb",
    "pound": "lb",
    "pounds": "lb",
    "#": "lb",
    "g": "g",
    "gm": "g",
    "gram": "g",
    "grams": "g",
    "kg": "kg",
    "kgs": "kg",
    "kilogram": "kg",
    "kilograms": "kg",
    "fl oz": "fl_oz",
    "fl. oz": "fl_oz",
    "fl. oz.": "fl_oz",
    "floz": "fl_oz",
    "fluid oz": "fl_oz",
    "pt": "pt",
    "pint": "pt",
    "pints": "pt",
    "qt": "qt",
    "qts": "qt",
    "quart": "qt",
    "quarts": "qt",
    "gal": "gal",
    "gals": "gal",
    "gallon": "gal",
    "gallons": "gal",
    "ml": "ml",
    "l": "l",
    "liter": "l",
    "liters": "l",
    "litre": "l",
    "litres": "l",
    "ea": "ea",
    "each": "ea",
    "ct": "ea",
    "count": "ea",
    "pk": "ea",
    "pack": "ea",
    "packs": "ea",
    "pc": "ea",
    "pcs": "ea",
    "piece": "ea",
    "pieces": "ea",
    "pair": "ea",
    "roll": "ea",
    "rolls": "ea",
    "bag": "ea",
    "bags": "ea",
    "jar": "ea",
    "jars": "ea",
    "can": "ea",
    "cans": "ea",
    "box": "ea",
    "boxes": "ea",
    "bottle": "ea",
    "bottles": "ea",
}


@dataclass(frozen=True)
class PackSpec:
    quantity: float
    unit: str  # canonical raw unit: lb, oz, g, kg, gal, qt, pt, fl_oz, l, ml, ea
    pack_count: int = 1

    @property
    def total_quantity(self) -> float:
        return self.quantity * self.pack_count


_UNIT_PATTERN = (
    r"(?:fl\.?\s*oz\.?|fluid\s+oz|lbs?|pounds?|ounces?|oz|kilograms?|kgs?|grams?|gm|g|"
    r"gallons?|gals?|quarts?|qts?|pints?|pt|liters?|litres?|ml|l|"
    r"counts?|ct|each|ea|packs?|pk|pieces?|pcs?|pairs?|rolls?)"
)

# Multi-pack patterns:
#   "2 x 5 lb", "6-pack 16 oz", "12/16 oz", "2 pk x 1 lb", "3 (16 oz)"
_MULTIPACK_RE = re.compile(
    rf"(?<!\w)(\d+)\s*(?:pk|pack|ct|count|bags?|jars?|bottles?|cans?|boxes?)?\s*"
    rf"(?:x|×|/|of|\s+of|\s*\()\s*"
    rf"(\d+(?:\.\d+)?)\s*({_UNIT_PATTERN})(?![a-z])",
    re.IGNORECASE,
)

# Reverse multi-pack pattern (common in Sam's Club exports):
#   "15 oz., 8 ct.", "14.5 oz., 4 pk.", "22 oz., 2 pk.", "1 oz, 28 ct."
_REVERSE_MULTIPACK_RE = re.compile(
    r"(?<!\w)(\d+(?:\.\d+)?)\s*"
    r"(fl\.?\s*oz\.?|fluid\s+oz|lbs?|pounds?|ounces?|oz|kilograms?|kgs?|grams?|gm|g|"
    r"gallons?|gals?|quarts?|qts?|pints?|pt|liters?|litres?|ml|l)\.?\s*"
    r"[,/(]\s*(\d+)\s*(?:pk|pack|packs|ct|count|cans?|bottles?|bags?|jars?|boxes?|rolls?)\.?(?![a-z])",
    re.IGNORECASE,
)

# Standard single size pattern: "25 lb", "14.1oz", "5 qt", "50-lb", "16 oz."
_SINGLE_SIZE_RE = re.compile(
    rf"(?<!\w)(\d+(?:\.\d+)?)\s*[-]?\s*({_UNIT_PATTERN})\.?(?![a-z])",
    re.IGNORECASE,
)


def canonicalize_unit(raw_unit: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw_unit.strip().lower()).rstrip(".")
    if cleaned in UNIT_CANONICAL_MAP:
        return UNIT_CANONICAL_MAP[cleaned]
    if cleaned.replace(" ", "") == "floz":
        return "fl_oz"
    return "ea"


def unit_dimension(unit: str) -> str:
    u = canonicalize_unit(unit)
    if u in ("oz", "lb", "g", "kg"):
        return "mass"
    if u in ("fl_oz", "pt", "qt", "gal", "ml", "l"):
        return "volume"
    return "count"


def convert_quantity(qty: float, from_unit: str, to_unit: str) -> Optional[float]:
    """Convert a quantity between compatible units. Returns None if dimensions mismatch."""
    src = canonicalize_unit(from_unit)
    dst = canonicalize_unit(to_unit)
    if src == dst:
        return qty

    src_dim = unit_dimension(src)
    dst_dim = unit_dimension(dst)
    if src_dim != dst_dim:
        return None

    if src_dim == "mass":
        in_oz = qty * MASS_TO_OZ[src]
        return in_oz / MASS_TO_OZ[dst]
    if src_dim == "volume":
        src_key = "fl oz" if src == "fl_oz" else src
        dst_key = "fl oz" if dst == "fl_oz" else dst
        in_fl_oz = qty * VOLUME_TO_FL_OZ[src_key]
        return in_fl_oz / VOLUME_TO_FL_OZ[dst_key]
    return qty


# Approximate pack-weight overrides for Sam's Club / local items lacking printed
# weights in CSV descriptions (e.g., "priced per pound" meat, deli & produce).
# Matched case-insensitively (longest alias wins) only when no explicit mass or
# volume appears in the item description. Tweak any value here as needed.
WEIGHT_OVERRIDES: dict[str, Tuple[float, str]] = {
    "organic grass fed ground beef": (3.0, "lb"),
    "90 10 ground beef roll": (6.0, "lb"),
    "prime rib ground beef patties": (3.0, "lb"),
    "rotisserie chicken salad": (2.0, "lb"),
    "seasoned rotisserie chicken": (3.0, "lb"),
    "chicken pot pie": (5.0, "lb"),
    "rotisserie chicken enchiladas": (3.0, "lb"),
    "organic boneless skinless chicken thighs": (4.5, "lb"),
    "organic boneless and skinless chicken breasts": (3.8, "lb"),
    "italian herb grilled chicken breasts": (1.75, "lb"),
    "georges farmers market boneless and skinless chicken breasts": (5.8, "lb"),
    "georges farmers market boneless and skinless chicken thighs": (5.0, "lb"),
    "georges farmers market whole frying chicken twin pack": (10.0, "lb"),
    "cobb salad with grilled chicken": (2.0, "lb"),
    "usda choice angus beef boneless ribeye steak": (2.85, "lb"),
    "usda choice angus beef boneless chuck roast": (3.5, "lb"),
    "grass fed beef top sirloin steak": (1.75, "lb"),
    "bone in pork boston butt": (8.5, "lb"),
    "shrimp tray with cocktail sauce": (1.5, "lb"),
    "fresh fruit tray": (3.5, "lb"),
    "avocados": (2.5, "lb"),
}


def lookup_weight_override(text: str) -> Optional[PackSpec]:
    """Return a PackSpec from WEIGHT_OVERRIDES when text matches a known alias."""
    if not text:
        return None
    norm = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    for alias in sorted(WEIGHT_OVERRIDES.keys(), key=len, reverse=True):
        alias_norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", alias.lower())).strip()
        if alias_norm and re.search(rf"(?<!\w){re.escape(alias_norm)}(?!\w)", norm):
            qty, unit = WEIGHT_OVERRIDES[alias]
            return PackSpec(quantity=float(qty), unit=canonicalize_unit(unit), pack_count=1)
    return None


def parse_pack_size(text: str, explicit_size: Optional[str] = None) -> PackSpec:
    """Extract pack count, size, and unit from an explicit size field or item description."""
    candidates = []
    if explicit_size and explicit_size.strip():
        candidates.append(explicit_size.strip())
    if text:
        candidates.append(text)

    fallback_count_spec: Optional[PackSpec] = None

    for candidate in candidates:
        # Remove motor-oil viscosity tokens like 5W-30 or 0W-20 so they never confuse parsers
        cleaned = re.sub(r"\b\d+w-\d+\b", " ", candidate, flags=re.IGNORECASE)
        # Remove voltage/tool specs like 20V and nutrition callouts like "11g of Protein" / "13g of Protein"
        cleaned = re.sub(r"\b\d+v\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"\b\d+(?:\.\d+)?\s*(?:g|mg)\s+(?:of\s+)?(?:protein|fat|sugar|sugars|carbs?|fiber|sodium|calories)\b",
            " ",
            cleaned,
            flags=re.IGNORECASE,
        )

        m_multi = _MULTIPACK_RE.search(cleaned)
        if m_multi:
            pack_cnt = int(m_multi.group(1))
            qty = float(m_multi.group(2))
            unit = canonicalize_unit(m_multi.group(3))
            if qty > 0 and pack_cnt > 0:
                return PackSpec(quantity=qty, unit=unit, pack_count=pack_cnt)

        m_rev = _REVERSE_MULTIPACK_RE.search(cleaned)
        if m_rev:
            qty = float(m_rev.group(1))
            unit = canonicalize_unit(m_rev.group(2))
            pack_cnt = int(m_rev.group(3))
            if qty > 0 and pack_cnt > 0:
                return PackSpec(quantity=qty, unit=unit, pack_count=pack_cnt)

        # Prefer mass/volume matches over count matches if both appear (e.g., "2 ct 5 lb")
        matches = list(_SINGLE_SIZE_RE.finditer(cleaned))
        if matches:
            mass_vol = [
                m for m in matches
                if unit_dimension(canonicalize_unit(m.group(2))) in ("mass", "volume")
            ]
            if mass_vol:
                chosen = mass_vol[-1]
                qty = float(chosen.group(1))
                unit = canonicalize_unit(chosen.group(2))
                if qty > 0:
                    return PackSpec(quantity=qty, unit=unit, pack_count=1)
            elif fallback_count_spec is None:
                chosen = matches[-1]
                qty = float(chosen.group(1))
                unit = canonicalize_unit(chosen.group(2))
                if qty > 0:
                    fallback_count_spec = PackSpec(quantity=qty, unit=unit, pack_count=1)

    # If no explicit mass/volume size was found, check WEIGHT_OVERRIDES before falling back to /ea
    override = lookup_weight_override(text)
    if override is not None:
        return override

    if fallback_count_spec is not None:
        return fallback_count_spec

    return PackSpec(quantity=1.0, unit="ea", pack_count=1)


def default_normalized_unit(pack: PackSpec, preferred_unit: Optional[str] = None) -> str:
    """Choose the best normalized unit ($/lb, $/oz, $/qt, $/gal, $/ea) for a PackSpec."""
    dim = unit_dimension(pack.unit)
    if preferred_unit:
        pref = canonicalize_unit(preferred_unit)
        if unit_dimension(pref) == dim:
            return pref

    if dim == "mass":
        total_oz = convert_quantity(pack.total_quantity, pack.unit, "oz") or 0.0
        return "lb" if total_oz >= 16.0 else "oz"
    if dim == "volume":
        total_fl_oz = convert_quantity(pack.total_quantity, pack.unit, "fl_oz") or 0.0
        if total_fl_oz >= 128.0:
            return "gal"
        if total_fl_oz >= 32.0:
            return "qt"
        return "fl_oz"
    return "ea"


def calculate_unit_price(
    price: float,
    pack: PackSpec,
    target_unit: Optional[str] = None,
    fee_pct: float = 0.0,
) -> Tuple[float, str, float]:
    """Return (unit_price, normalized_unit, effective_total_price).

    Applies percentage fee (e.g., 0.085 for Azure Standard 8.5% drop fee) to price
    before dividing by the converted total pack quantity.
    """
    if price < 0:
        raise ValueError(f"Price cannot be negative: {price}")

    effective_total = round(price * (1.0 + fee_pct), 6)
    norm_unit = default_normalized_unit(pack, preferred_unit=target_unit)
    converted_qty = convert_quantity(pack.total_quantity, pack.unit, norm_unit)
    if not converted_qty or converted_qty <= 0:
        converted_qty = 1.0
        norm_unit = "ea"

    unit_price = effective_total / converted_qty
    return round(unit_price, 4), norm_unit, round(effective_total, 2)


# Multi-buy ("2/$5", "3 for $10.00"), BOGO, and per-lb/oz flyer price expressions
_MULTI_BUY_RE = re.compile(
    r"(?<!\w)(\d{1,2})\s*(?:/|for)\s*\$?\s*(\d+(?:\.\d{1,2})?)(?!\d)",
    re.IGNORECASE,
)
_PRE_MULTI_RE = re.compile(r"^(\d{1,2})\s*(?:/|for)\b", re.IGNORECASE)
_BOGO_FREE_RE = re.compile(
    r"\b(?:bogo(?:\s+free)?|b1g1(?:\s+free)?|buy\s*(?:1|one)\s*,?\s*get\s*(?:1|one)\s*free)\b",
    re.IGNORECASE,
)
_BOGO_HALF_RE = re.compile(
    r"\b(?:buy\s*(?:1|one)\s*,?\s*get\s*(?:1|one)\s*(?:50%|half)\s*off|bogo\s*50%\s*off)\b",
    re.IGNORECASE,
)
_PER_UNIT_PRICE_RE = re.compile(
    r"\$(\d+(?:\.\d{2})?)\s*(?:/|per\s+)?(lbs?\.?|pounds?|oz\.?|ea\.?|each)\b",
    re.IGNORECASE,
)
_BARE_DOLLAR_RE = re.compile(r"\$(\d+(?:\.\d{2})?)")


def parse_flyer_price_expression(
    text: str,
    *,
    base_price: Optional[float] = None,
    pre_price_text: str = "",
    post_price_text: str = "",
    sale_story: str = "",
) -> Tuple[Optional[float], Optional[str], Optional[str]]:
    """Normalize multi-buy (2/$5, 3 for $10), BOGO (50% effective), and $X.XX/lb flyer strings.

    Returns (effective_unit_price, pack_size_hint, promo_note).
    """
    combined = " ".join(
        p.strip() for p in (pre_price_text, text, post_price_text, sale_story) if p and str(p).strip()
    )

    # Normalize explicit post_price_text unit hint (e.g. "/lb", "lb.", "per lb")
    post_clean = (post_price_text or "").strip().lower().lstrip("/").rstrip(".")
    size_hint: Optional[str] = None
    if post_clean in ("lb", "lbs", "pound", "pounds", "per lb", "per pound"):
        size_hint = "1 lb"
    elif post_clean in ("oz", "ounce", "ounces", "per oz"):
        size_hint = "1 oz"
    elif post_clean in ("ea", "each", "per ea"):
        size_hint = "1 ea"
    elif post_price_text and post_price_text.strip():
        size_hint = post_price_text.strip()

    promo_note: Optional[str] = None
    price: Optional[float] = round(float(base_price), 4) if (base_price is not None and base_price > 0) else None

    # 1. Split multi-buy fields from Flipp (pre_price_text="2/" or "3 for", base_price=5.00)
    m_pre = _PRE_MULTI_RE.match((pre_price_text or "").strip())
    if m_pre and price is not None:
        qty = int(m_pre.group(1))
        if qty >= 2:
            total = price
            price = round(total / qty, 2)
            promo_note = f"{qty} for ${total:g} (${price:.2f} ea)"

    # 2. Inline multi-buy text ("2/$5", "3 for $10") when base_price wasn't already split
    if promo_note is None:
        m_multi = _MULTI_BUY_RE.search(combined)
        if m_multi:
            qty = int(m_multi.group(1))
            total = float(m_multi.group(2))
            if qty >= 2 and total > 0:
                price = round(total / qty, 2)
                promo_note = f"{qty} for ${total:g} (${price:.2f} ea)"

    # 3. Inline "$X.XX/lb" or "$X.XX per lb"
    m_per = _PER_UNIT_PRICE_RE.search(combined)
    if m_per:
        per_p = float(m_per.group(1))
        u_tok = canonicalize_unit(m_per.group(2).rstrip("."))
        if price is None and per_p > 0:
            price = round(per_p, 2)
        if size_hint is None and u_tok in ("lb", "oz", "ea"):
            size_hint = f"1 {u_tok}"

    # 4. Fallback plain "$X.XX" in combined text if numeric field was blank/noisy
    if price is None:
        m_bare = _BARE_DOLLAR_RE.search(combined)
        if m_bare:
            val = float(m_bare.group(1))
            if val > 0:
                price = round(val, 2)

    # 5. BOGO adjustments (Buy 1 Get 1 50% Off = 0.75x; BOGO / Buy 1 Get 1 Free = 0.50x)
    if price is not None and price > 0:
        if _BOGO_HALF_RE.search(combined):
            price = round(price * 0.75, 2)
            promo_note = "BOGO 50% off (25% eff)"
        elif _BOGO_FREE_RE.search(combined):
            price = round(price * 0.5, 2)
            promo_note = "BOGO Free (50% eff)"

    return (round(price, 2) if price is not None and price > 0 else None), size_hint, promo_note
