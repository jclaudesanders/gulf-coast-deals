"""Slickdeals & public clearance/deal RSS collector across 11 target stores.

Scoped strictly to:
  Lowe's, Home Depot, Best Buy, Academy Sports, Michaels, Harbor Freight,
  Walmart, Sam's Club, AutoZone, O'Reilly Auto Parts, Advance Auto Parts.
Explicitly excludes HomeGoods and T.J. Maxx.

Runs two complementary filters:
  1. Wide-net 'big deal' mode (>= 50% off, clearance, penny, YMMV, oil,
     promo code, price mistake, or high community score).
  2. Priority watchlist (staples + auto-maintenance watchlist + custom items).
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from collectors.common import fetch_urls_parallel, fetch_with_retry, load_fixture_file, strip_html
from collectors.flyers import is_today_only_sale
from db import DealsDB

logger = logging.getLogger("gulf_coast_deals.collectors.rss_deals")

# Canonical store match patterns for the 16 allowed Gulf Coast retail/auto stores
STORE_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("Lowe's", re.compile(r"\blowe'?s\b", re.IGNORECASE)),
    ("Home Depot", re.compile(r"\b(?:the\s+)?home\s*depot\b", re.IGNORECASE)),
    ("Best Buy", re.compile(r"\bbest\s*buy\b", re.IGNORECASE)),
    ("Academy Sports", re.compile(r"\bacademy(?:\s+sports(?:\s*\+\s*outdoors)?)?\b", re.IGNORECASE)),
    ("Michaels", re.compile(r"\bmichaels\b", re.IGNORECASE)),
    ("Harbor Freight", re.compile(r"\bharbor\s*freight\b", re.IGNORECASE)),
    ("Walmart", re.compile(r"\bwalmart\b", re.IGNORECASE)),
    ("Sam's Club", re.compile(r"\bsam'?s\s*club\b", re.IGNORECASE)),
    ("AutoZone", re.compile(r"\bauto\s*zone\b", re.IGNORECASE)),
    ("O'Reilly Auto Parts", re.compile(r"\bo'?reilly(?:\s+auto(?:\s+parts)?)?\b", re.IGNORECASE)),
    ("Advance Auto Parts", re.compile(r"\badvance\s+auto(?:\s+parts)?\b", re.IGNORECASE)),
    ("Target", re.compile(r"\btarget(?:\s+circle)?\b", re.IGNORECASE)),
    ("JCPenney", re.compile(r"\bj\.?c\.?\s*penney\b|\bjcp\b", re.IGNORECASE)),
    ("Belk", re.compile(r"\bbelk\b", re.IGNORECASE)),
    ("Dick's Sporting Goods", re.compile(r"\bdick'?s(?:\s+sporting\s+goods)?\b", re.IGNORECASE)),
    ("Office Depot / OfficeMax", re.compile(r"\boffice\s*depot\b|\boffice\s*max\b", re.IGNORECASE)),
    ("Ace Hardware", re.compile(r"\bace\s+hardware\b", re.IGNORECASE)),
]

_ACE_TOOL_COMBO_RE = re.compile(
    r"\b(?:tool\s+combo|combo\s+kit|battery\s+combo|free\s+(?:battery|tool)|craftsman|milwaukee|dewalt|makita|ego\s+power)\b",
    re.IGNORECASE,
)
_ACE_GRILL_BBQ_RE = re.compile(
    r"\b(?:grill|grills|bbq|barbecue|smoker|pellet|weber|traeger|blackstone|big\s+green\s+egg|charcoal|griddle)\b",
    re.IGNORECASE,
)

# Known restaurant & fast-food brands for high-signal restaurant deal filtering
RESTAURANT_BRAND_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("Chick-fil-A", re.compile(r"\bchick[\s-]*fil[\s-]*a\b", re.IGNORECASE)),
    ("Popeyes", re.compile(r"\bpopeyes\b", re.IGNORECASE)),
    ("Raising Cane's", re.compile(r"\braising\s+cane'?s\b", re.IGNORECASE)),
    ("Wendy's", re.compile(r"\bwendy'?s\b", re.IGNORECASE)),
    ("McDonald's", re.compile(r"\bmcdonald'?s\b", re.IGNORECASE)),
    ("Burger King", re.compile(r"\bburger\s+king\b", re.IGNORECASE)),
    ("Taco Bell", re.compile(r"\btaco\s+bell\b", re.IGNORECASE)),
    ("Sonic", re.compile(r"\bsonic(?:\s+drive[\s-]*in)?\b", re.IGNORECASE)),
    ("Chipotle", re.compile(r"\bchipotle\b", re.IGNORECASE)),
    ("Domino's", re.compile(r"\bdomino'?s\b", re.IGNORECASE)),
    ("Pizza Hut", re.compile(r"\bpizza\s+hut\b", re.IGNORECASE)),
    ("Papa Johns", re.compile(r"\bpapa\s+john'?s\b", re.IGNORECASE)),
    ("Little Caesars", re.compile(r"\blittle\s+caesars\b", re.IGNORECASE)),
    ("Starbucks", re.compile(r"\bstarbucks\b", re.IGNORECASE)),
    ("Dunkin'", re.compile(r"\bdunkin'?\b", re.IGNORECASE)),
    ("Panera", re.compile(r"\bpanera(?:\s+bread)?\b", re.IGNORECASE)),
    ("Subway", re.compile(r"\bsubway\b", re.IGNORECASE)),
    ("Jersey Mike's", re.compile(r"\bjersey\s+mike'?s\b", re.IGNORECASE)),
    ("Firehouse Subs", re.compile(r"\bfirehouse\s+subs\b", re.IGNORECASE)),
    ("Jimmy John's", re.compile(r"\bjimmy\s+john'?s\b", re.IGNORECASE)),
    ("Chili's", re.compile(r"\bchili'?s\b", re.IGNORECASE)),
    ("Applebee's", re.compile(r"\bapplebee'?s\b", re.IGNORECASE)),
    ("Outback Steakhouse", re.compile(r"\boutback(?:\s+steakhouse)?\b", re.IGNORECASE)),
    ("Texas Roadhouse", re.compile(r"\btexas\s+roadhouse\b", re.IGNORECASE)),
    ("Olive Garden", re.compile(r"\bolive\s+garden\b", re.IGNORECASE)),
    ("Wingstop", re.compile(r"\bwingstop\b", re.IGNORECASE)),
    ("Buffalo Wild Wings", re.compile(r"\bbuffalo\s+wild\s+wings\b|\bbww\b", re.IGNORECASE)),
    ("Zaxby's", re.compile(r"\bzaxby'?s\b", re.IGNORECASE)),
    ("Panda Express", re.compile(r"\bpanda\s+express\b", re.IGNORECASE)),
    ("Krispy Kreme", re.compile(r"\bkrispy\s+kreme\b", re.IGNORECASE)),
    ("Dairy Queen", re.compile(r"\bdairy\s+queen\b", re.IGNORECASE)),
    ("Arby's", re.compile(r"\barby'?s\b", re.IGNORECASE)),
    ("Whataburger", re.compile(r"\bwhataburger\b", re.IGNORECASE)),
    ("KFC", re.compile(r"\bkfc\b", re.IGNORECASE)),
    ("IHOP", re.compile(r"\bihop\b", re.IGNORECASE)),
]

_RESTAURANT_GENERIC_RE = re.compile(r"\b(?:restaurant|fast\s*food|diner|steakhouse|pizzeria)\b", re.IGNORECASE)
_VALUE_MENU_NOISE_RE = re.compile(
    r"\b(?:value\s+menu|value\s+meal|dollar\s+menu|everyday\s+menu|regular\s+price|menu\s+hack)\b",
    re.IGNORECASE,
)

# Hard-coded + configurable exclusions (NEVER include HomeGoods or T.J. Maxx)
DEFAULT_EXCLUDED_PATTERNS = [
    re.compile(r"\bhome\s*goods\b", re.IGNORECASE),
    re.compile(r"\bt\.?\s*j\.?\s*maxx\b", re.IGNORECASE),
]

_PRICE_RE = re.compile(r"\$(\d+(?:,\d{3})*(?:\.\d{2})?)")
_PCT_OFF_RE = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*%\s*(?:off|discount|savings)", re.IGNORECASE)
_SCORE_RE = re.compile(
    r"(?:score|votes|thumbs|rating)\s*[:=]?\s*\+?(-?\d+)|\+(\d{2,4})\s*(?:thumbs|votes|score)",
    re.IGNORECASE,
)

# High-signal Lowe's / Walmart clearance phrases
_HIGH_SIGNAL_CLEARANCE_RE = re.compile(
    r"\b(?:yellow\s+tag|manager\s+markdown|hidden\s+clearance|brickseek|rollback\s+clearance|"
    r"final\s+clearance|endcap\s+clearance|penny\s+(?:item|out|clearance|deal)|price\s+mistake)\b",
    re.IGNORECASE,
)


# Default MS Gulf Coast cities (25-30 mi radius from Long Beach 39560)
DEFAULT_LOCAL_CITIES = [
    "Long Beach",
    "Gulfport",
    "Pass Christian",
    "Bay St. Louis",
    "Waveland",
    "Diamondhead",
    "Kiln",
    "Biloxi",
    "D'Iberville",
    "Ocean Springs",
    "Saucier",
    "Gulf Coast",
]


def extract_local_cities_and_zips(config: Optional[Dict[str, Any]] = None) -> Tuple[List[str], List[str]]:
    if not config:
        return list(DEFAULT_LOCAL_CITIES), []
    target_zips = config.get("location", {}).get("target_zips", {})
    if isinstance(target_zips, dict) and target_zips:
        cities = sorted({str(c).strip() for c in target_zips.values() if c} | {"Gulf Coast"})
        zips = sorted(str(z).strip() for z in target_zips.keys() if z)
        return cities, zips
    return list(DEFAULT_LOCAL_CITIES), []


def detect_local_city_mention(
    text: str,
    local_cities: Optional[List[str]] = None,
    local_zips: Optional[List[str]] = None,
) -> Optional[str]:
    """Return the matched local Gulf Coast city or ZIP mentioned in text, if any."""
    cities = local_cities if local_cities is not None else DEFAULT_LOCAL_CITIES
    for city in cities:
        if not city:
            continue
        # Handle apostrophe/spacing variants like D'Iberville / DIberville / Bay St Louis
        esc = re.escape(city).replace(r"\.", r"\.?").replace(r"\'", r"'?")
        if re.search(rf"(?<!\w){esc}(?!\w)", text, re.IGNORECASE):
            return city
    for z in local_zips or []:
        if z and re.search(rf"(?<!\d){re.escape(z)}(?!\d)", text):
            return z
    return None


def score_clearance_signals(
    store: str,
    title: str,
    description: str,
    price: Optional[float],
    discount_pct: Optional[float],
    *,
    local_cities: Optional[List[str]] = None,
    local_zips: Optional[List[str]] = None,
) -> Tuple[List[str], int, bool]:
    """Score Home Depot markdown ladder (.06/.03/.04/.01/penny), Lowe's/Walmart clearance, and local city mentions.

    Returns (extra_tags, score_boost, is_high_signal_clearance).
    """
    combined = f"{title} {description}"
    tags: List[str] = []
    boost = 0
    high_signal = False

    # 1. Home Depot markdown ladder:
    #    .06 = mid-clearance, .03/.04 = final markdown, .01 or 'penny' = penny-out alert
    if store == "Home Depot":
        candidate_prices: List[float] = []
        if price is not None:
            candidate_prices.append(price)
        for p_str in _PRICE_RE.findall(combined):
            if "." in p_str:
                try:
                    candidate_prices.append(float(p_str.replace(",", "")))
                except ValueError:
                    pass
        cents_set = {round((p % 1.0) * 100) for p in candidate_prices if p > 0}
        has_penny_word = bool(re.search(r"\bpenny\b", combined, re.IGNORECASE))
        if 1 in cents_set or has_penny_word:
            tags.append("hd-penny-out(.01)")
            boost += 75
            high_signal = True
        elif 3 in cents_set:
            tags.append("hd-final-markdown(.03)")
            boost += 45
            high_signal = True
        elif 4 in cents_set:
            tags.append("hd-final-markdown(.04)")
            boost += 45
            high_signal = True
        elif 6 in cents_set:
            tags.append("hd-mid-clearance(.06)")
            boost += 25
            high_signal = True

    # 2. High-signal Lowe's / Walmart (and general) clearance keywords
    if _HIGH_SIGNAL_CLEARANCE_RE.search(combined):
        tags.append("high-signal-clearance")
        boost += 35
        high_signal = True
    elif store in ("Lowe's", "Walmart") and re.search(r"\bclearance\b", combined, re.IGNORECASE):
        if discount_pct is not None and discount_pct >= 60.0:
            tags.append("high-signal-clearance")
            boost += 35
            high_signal = True

    # 3. Deep 60%-90% off drops bubble to the top
    if discount_pct is not None and discount_pct >= 60.0:
        tags.append("deep-60%+")
        boost += int(min(60, discount_pct - 30))
        high_signal = True

    # 4. Local MS Gulf Coast city / ZIP mention boost
    local_hit = detect_local_city_mention(combined, local_cities=local_cities, local_zips=local_zips)
    if local_hit:
        tags.append("local-gulf-coast")
        boost += 40
        high_signal = True

    return sorted(set(tags)), boost, high_signal


@dataclass
class RSSDealItem:
    title: str
    link: str
    description: str
    pub_date: str = ""
    store: Optional[str] = None
    price: Optional[float] = None
    regular_price: Optional[float] = None
    discount_pct: Optional[float] = None
    score: int = 0
    is_big_deal: bool = False
    is_watchlist: bool = False
    tags: List[str] = field(default_factory=list)


def is_excluded_store(text: str, extra_excluded: Optional[List[str]] = None) -> bool:
    for pat in DEFAULT_EXCLUDED_PATTERNS:
        if pat.search(text):
            return True
    for name in extra_excluded or []:
        if name and re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE):
            return True
    return False


def detect_allowed_store(text: str, allowed_stores: Optional[List[str]] = None) -> Optional[str]:
    allowed_set = {s.lower() for s in allowed_stores} if allowed_stores else None
    for canonical, pat in STORE_PATTERNS:
        if allowed_set is not None and canonical.lower() not in allowed_set:
            continue
        if pat.search(text):
            return canonical
    return None


def parse_rss_xml(xml_text: str) -> List[Dict[str, str]]:
    """Parse RSS 2.0 or Atom XML using Python stdlib ElementTree."""
    items: List[Dict[str, str]] = []
    if not xml_text or not xml_text.strip():
        return items
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError as exc:
        logger.warning("RSS XML parse error: %s", exc)
        return items

    # RSS 2.0 <item>
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = strip_html(item.findtext("description") or "")
        pub_date = (item.findtext("pubDate") or "").strip()
        # Optional Slickdeals/custom score tag
        score_el = None
        for child in item:
            tag_low = child.tag.lower().split("}")[-1]
            if tag_low in ("score", "votes", "thumbs"):
                score_el = (child.text or "").strip()
        if title:
            items.append(
                {
                    "title": title,
                    "link": link,
                    "description": desc,
                    "pub_date": pub_date,
                    "score_raw": score_el or "",
                }
            )

    # Atom <entry> fallback
    if not items:
        for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry"):
            title = (entry.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
            link_el = entry.find("{http://www.w3.org/2005/Atom}link")
            link = link_el.attrib.get("href", "") if link_el is not None else ""
            desc = strip_html(entry.findtext("{http://www.w3.org/2005/Atom}summary") or "")
            pub_date = (entry.findtext("{http://www.w3.org/2005/Atom}updated") or "").strip()
            if title:
                items.append(
                    {
                        "title": title,
                        "link": link,
                        "description": desc,
                        "pub_date": pub_date,
                        "score_raw": "",
                    }
                )
    return items


def evaluate_rss_entry(
    entry: Dict[str, str],
    config: Dict[str, Any],
    watchlist_terms: List[str],
) -> Optional[RSSDealItem]:
    """Filter an RSS entry against the 11 stores, exclusions, big-deal mode, and watchlist."""
    rss_cfg = config.get("collectors", {}).get("rss_deals", {})
    allowed_stores = rss_cfg.get("allowed_stores")
    excluded_stores = rss_cfg.get("excluded_stores", [])
    big_cfg = rss_cfg.get("big_deal_mode", {})

    title = entry["title"]
    desc = entry.get("description", "")
    combined = f"{title} {desc}"

    # 1. Hard exclusion check (HomeGoods, T.J. Maxx, etc.)
    if is_excluded_store(combined, extra_excluded=excluded_stores):
        return None

    # 2. Must match one of the 11 allowed stores
    store = detect_allowed_store(combined, allowed_stores=allowed_stores)
    if not store:
        return None

    # 3. Extract prices, discount %, and community score
    prices = [float(p.replace(",", "")) for p in _PRICE_RE.findall(title)]
    if not prices:
        prices = [float(p.replace(",", "")) for p in _PRICE_RE.findall(desc[:250])]

    price = None
    reg_price = None
    if prices:
        price = min(prices)
        if len(prices) >= 2 and max(prices) > price:
            reg_price = max(prices)

    disc_pct = None
    pct_m = _PCT_OFF_RE.search(combined)
    if pct_m:
        disc_pct = float(pct_m.group(1))
    elif price is not None and reg_price and reg_price > price:
        disc_pct = round(((reg_price - price) / reg_price) * 100.0, 1)

    score = 0
    if entry.get("score_raw"):
        try:
            score = int(float(entry["score_raw"]))
        except ValueError:
            score = 0
    if score == 0:
        sm = _SCORE_RE.search(combined)
        if sm:
            score = int(sm.group(1) or sm.group(2) or 0)

    # 4. Wide-net "big deal" mode
    min_disc = float(big_cfg.get("min_discount_pct", 50.0))
    min_score = int(big_cfg.get("min_community_score", 25))
    big_keywords = [k.lower() for k in big_cfg.get("keywords", ["clearance", "penny", "ymmv", "oil", "promo code"])]

    tags: List[str] = []
    is_big_deal = False

    if disc_pct is not None and disc_pct >= min_disc:
        is_big_deal = True
        tags.append(f"{int(round(disc_pct))}%-off")

    if score >= min_score:
        is_big_deal = True
        tags.append(f"score+{score}")

    for kw in big_keywords:
        if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", combined, re.IGNORECASE):
            is_big_deal = True
            tags.append(kw.lower())

    # 4b. Markdown-code ladder (.06/.03/.04/.01/penny) & local Gulf Coast city boost
    local_cities, local_zips = extract_local_cities_and_zips(config)
    clr_tags, clr_boost, is_high_signal = score_clearance_signals(
        store,
        title,
        desc,
        price,
        disc_pct,
        local_cities=local_cities,
        local_zips=local_zips,
    )
    if clr_tags:
        tags.extend(clr_tags)
        score += clr_boost
    if is_high_signal:
        is_big_deal = True

    # 4c. 1-Day-Only Sales badge (Lowe's Daily Deals, Home Depot SBOTD, Best Buy Deal of the Day)
    display_title = title
    if is_today_only_sale(store, title, desc):
        tags.append("TODAY-ONLY")
        score += 30
        is_big_deal = True
        if not display_title.startswith("[TODAY ONLY]"):
            display_title = f"[TODAY ONLY] {display_title}"

    # 4d. Ace Hardware specialty triggers (tool combos and grill/BBQ deals)
    if store == "Ace Hardware":
        if _ACE_TOOL_COMBO_RE.search(combined):
            tags.append("tool-combo")
            is_big_deal = True
            score += 15
        if _ACE_GRILL_BBQ_RE.search(combined):
            tags.append("grill-bbq")
            is_big_deal = True
            score += 15

    # 5. Priority watchlist mode (auto-maintenance + staples + custom keywords)
    is_watchlist = False
    for term in watchlist_terms:
        if term and re.search(rf"(?<!\w){re.escape(term)}(?!\w)", combined, re.IGNORECASE):
            is_watchlist = True
            tags.append("watchlist")
            break

    if not is_big_deal and not is_watchlist:
        return None

    return RSSDealItem(
        title=display_title[:180],
        link=entry.get("link", ""),
        description=desc[:400],
        pub_date=entry.get("pub_date", ""),
        store=store,
        price=round(price, 2) if price is not None else None,
        regular_price=round(reg_price, 2) if reg_price is not None else None,
        discount_pct=round(disc_pct, 1) if disc_pct is not None else None,
        score=score,
        is_big_deal=is_big_deal,
        is_watchlist=is_watchlist,
        tags=sorted(set(tags)),
    )


def detect_restaurant_brand(text: str) -> Optional[str]:
    for name, pat in RESTAURANT_BRAND_PATTERNS:
        if pat.search(text):
            return name
    if _RESTAURANT_GENERIC_RE.search(text):
        return "Restaurant"
    return None


def evaluate_restaurant_entry(
    entry: Dict[str, str],
    config: Dict[str, Any],
) -> Optional[RSSDealItem]:
    """Strict high-signal filter for restaurant/fast-food RSS deals.

    Only matches BOGO, B1G1, free, promo code, or gift card / bonus card offers
    with a high community score; ignores general value-menu chatter.
    """
    rest_cfg = config.get("collectors", {}).get("rss_deals", {}).get("restaurant_deals", {})
    if not rest_cfg.get("enabled", True):
        return None

    title = entry.get("title", "")
    desc = entry.get("description", "")
    combined = f"{title} {desc}"

    brand = detect_restaurant_brand(combined)
    if not brand:
        return None

    # Extract community score (required to be high)
    min_score = int(rest_cfg.get("min_community_score", 30))
    score = 0
    if entry.get("score_raw"):
        try:
            score = int(float(entry["score_raw"]))
        except ValueError:
            score = 0
    if score == 0:
        sm = _SCORE_RE.search(combined)
        if sm:
            score = int(sm.group(1) or sm.group(2) or 0)
    if score < min_score:
        return None

    # Require at least one strict high-signal offer keyword (never general value-menu chatter)
    req_kws = [
        k.lower()
        for k in rest_cfg.get(
            "required_keywords",
            ["bogo", "b1g1", "buy one get one", "free", "promo code", "gift card", "bonus card"],
        )
    ]
    matched_tags: List[str] = []
    for kw in req_kws:
        if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", combined, re.IGNORECASE):
            matched_tags.append(kw)
    if not matched_tags:
        return None

    # Reject value-menu chatter unless explicitly BOGO / free / gift card / bonus card
    strong_override = any(t in ("bogo", "b1g1", "buy one get one", "free", "gift card", "bonus card") for t in matched_tags)
    if _VALUE_MENU_NOISE_RE.search(combined) and not strong_override:
        return None

    prices = [float(p.replace(",", "")) for p in _PRICE_RE.findall(title)]
    price = min(prices) if prices else None
    reg_price = max(prices) if len(prices) >= 2 and max(prices) > (price or 0) else None
    disc_pct = None
    pct_m = _PCT_OFF_RE.search(combined)
    if pct_m:
        disc_pct = float(pct_m.group(1))
    elif price is not None and reg_price and reg_price > price:
        disc_pct = round(((reg_price - price) / reg_price) * 100.0, 1)

    tags = sorted(set(["restaurant-steal", f"score+{score}", *matched_tags]))
    return RSSDealItem(
        title=title[:180],
        link=entry.get("link", ""),
        description=desc[:400],
        pub_date=entry.get("pub_date", ""),
        store=brand,
        price=round(price, 2) if price is not None else None,
        regular_price=round(reg_price, 2) if reg_price is not None else None,
        discount_pct=round(disc_pct, 1) if disc_pct is not None else None,
        score=score,
        is_big_deal=True,
        is_watchlist=False,
        tags=tags,
    )


def build_watchlist_terms(db: DealsDB, config: Dict[str, Any]) -> List[str]:
    terms: List[str] = []
    rss_cfg = config.get("collectors", {}).get("rss_deals", {})
    terms.extend(str(t).strip().lower() for t in rss_cfg.get("priority_watchlist", []))
    for auto in config.get("auto_watchlist", []):
        terms.append(str(auto.get("name", "")).strip().lower())
        terms.extend(str(k).strip().lower() for k in auto.get("keywords", []))
    for st in db.get_staples():
        terms.append(st["canonical_name"].lower())
    return sorted({t for t in terms if len(t) >= 3})


def collect_rss_deals(
    db: DealsDB,
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Poll Slickdeals and public clearance/deal RSS feeds across the 11 stores."""
    rss_cfg = config.get("collectors", {}).get("rss_deals", {})
    if not rss_cfg.get("enabled", True):
        return {"collector": "rss_deals", "status": "disabled", "saved": 0}

    watchlist_terms = build_watchlist_terms(db, config)
    feeds = rss_cfg.get("feeds", [])
    errors: List[str] = []
    raw_entries: List[Dict[str, str]] = []

    fixture_xml = load_fixture_file(fixtures_dir, "slickdeals_rss.xml")
    if fixture_xml is not None:
        raw_entries.extend(parse_rss_xml(fixture_xml))
    else:
        valid_feeds = [f for f in feeds if f.get("url")]
        specs = [{"url": f["url"]} for f in valid_feeds]
        for feed, res in zip(valid_feeds, fetch_urls_parallel(specs, config, logger=logger)):
            name = feed.get("name", feed["url"])
            if res.ok:
                raw_entries.extend(parse_rss_xml(res.text))
            else:
                errors.append(f"RSS({name}): {res.error}")

    saved = 0
    big_deals = 0
    watchlist_hits = 0
    restaurant_hits = 0

    for entry in raw_entries:
        evaluated = evaluate_rss_entry(entry, config, watchlist_terms)
        if not evaluated:
            continue

        category = "auto" if evaluated.store in ("AutoZone", "O'Reilly Auto Parts", "Advance Auto Parts") or "oil" in evaluated.tags else "deal"
        db.upsert_deal(
            source="rss_deals",
            store=evaluated.store or "Unknown",
            category=category,
            title=evaluated.title,
            item_name=evaluated.title,
            price=evaluated.price,
            regular_price=evaluated.regular_price,
            discount_pct=evaluated.discount_pct,
            is_big_deal=evaluated.is_big_deal,
            is_watchlist=evaluated.is_watchlist,
            score=evaluated.score,
            tags=evaluated.tags,
            url=evaluated.link,
            raw={"pub_date": evaluated.pub_date, "description": evaluated.description},
        )
        saved += 1
        if evaluated.is_big_deal:
            big_deals += 1
        if evaluated.is_watchlist:
            watchlist_hits += 1

    # High-signal restaurant / fast-food RSS feeds (strict BOGO / free / promo code / gift card + high score)
    rest_cfg = rss_cfg.get("restaurant_deals", {})
    if rest_cfg.get("enabled", True):
        rest_entries: List[Dict[str, str]] = []
        fx_rest = load_fixture_file(fixtures_dir, "restaurants_rss.xml")
        if fx_rest is not None:
            rest_entries.extend(parse_rss_xml(fx_rest))
        elif fixtures_dir is None:
            rfeeds = [rf for rf in rest_cfg.get("feeds", []) if rf.get("url")]
            rspecs = [{"url": rf["url"]} for rf in rfeeds]
            for rfeed, res in zip(rfeeds, fetch_urls_parallel(rspecs, config, logger=logger)):
                rname = rfeed.get("name", rfeed["url"])
                if res.ok:
                    rest_entries.extend(parse_rss_xml(res.text))
                else:
                    errors.append(f"RSS({rname}): {res.error}")
            # Also scan general feed entries for high-signal restaurant steals
            rest_entries.extend(raw_entries)

        for entry in rest_entries:
            reval = evaluate_restaurant_entry(entry, config)
            if not reval:
                continue
            db.upsert_deal(
                source="rss_deals",
                store=reval.store or "Restaurant",
                category="restaurant",
                title=reval.title,
                item_name=reval.title,
                price=reval.price,
                regular_price=reval.regular_price,
                discount_pct=reval.discount_pct,
                is_big_deal=True,
                is_watchlist=False,
                score=reval.score,
                tags=reval.tags,
                url=reval.link,
                raw={"pub_date": reval.pub_date, "description": reval.description},
            )
            saved += 1
            restaurant_hits += 1

    return {
        "collector": "rss_deals",
        "status": "ok" if saved > 0 or not errors else "degraded",
        "saved": saved,
        "big_deals": big_deals,
        "watchlist_hits": watchlist_hits,
        "restaurant_hits": restaurant_hits,
        "errors": errors,
    }
