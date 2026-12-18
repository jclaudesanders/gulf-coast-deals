"""Shared HTTP retry/backoff, logging, HTML helpers, and graceful error handling."""

from __future__ import annotations

import html
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import quote, quote_plus, urlparse
from zoneinfo import ZoneInfo

import requests

from db import PROJECT_ROOT

CST_TZ = ZoneInfo("America/Chicago")

_DOMAIN_LOCKS_GUARD = threading.Lock()
_DOMAIN_LOCKS: Dict[str, threading.Lock] = {}
_DOMAIN_LAST_HIT: Dict[str, float] = {}


def _throttle_domain(url: str, min_interval: float) -> None:
    """Enforce a polite per-domain minimum delay across concurrent worker threads."""
    if min_interval <= 0:
        return
    host = (urlparse(url).netloc or "").lower()
    if not host:
        return
    with _DOMAIN_LOCKS_GUARD:
        lock = _DOMAIN_LOCKS.get(host)
        if lock is None:
            lock = threading.Lock()
            _DOMAIN_LOCKS[host] = lock
    with lock:
        now = time.monotonic()
        last = _DOMAIN_LAST_HIT.get(host, 0.0)
        wait = min_interval - (now - last)
        if wait > 0:
            time.sleep(wait)
        _DOMAIN_LAST_HIT[host] = time.monotonic()


def fetch_urls_parallel(
    specs: Sequence[Dict[str, Any]],
    config: Dict[str, Any],
    *,
    max_workers: Optional[int] = None,
    per_domain_delay: Optional[float] = None,
    logger: Optional[logging.Logger] = None,
) -> List[FetchResult]:
    """Fetch multiple URLs concurrently using ThreadPoolExecutor with polite per-domain throttling.

    Each spec dict supports: {"url": str, "params": dict|None, "headers": dict|None}.
    Returns FetchResult list aligned 1:1 with `specs`.
    """
    if not specs:
        return []
    http_cfg = config.get("http", {})
    workers = int(max_workers or http_cfg.get("max_workers", 5))
    workers = max(1, min(workers, 6, len(specs)))
    delay = (
        float(per_domain_delay)
        if per_domain_delay is not None
        else float(http_cfg.get("per_domain_delay_seconds", 0.25))
    )

    if workers == 1 or len(specs) == 1:
        out: List[FetchResult] = []
        for spec in specs:
            url = str(spec["url"])
            _throttle_domain(url, delay)
            out.append(
                fetch_with_retry(
                    url,
                    config,
                    params=spec.get("params"),
                    headers=spec.get("headers"),
                    logger=logger,
                )
            )
        return out

    results: List[Optional[FetchResult]] = [None] * len(specs)

    def _worker(idx: int, spec: Dict[str, Any]) -> tuple[int, FetchResult]:
        url = str(spec["url"])
        _throttle_domain(url, delay)
        res = fetch_with_retry(
            url,
            config,
            params=spec.get("params"),
            headers=spec.get("headers"),
            logger=logger,
        )
        return idx, res

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_worker, i, s) for i, s in enumerate(specs)]
        for fut in as_completed(futures):
            idx, res = fut.result()
            results[idx] = res

    return [
        r if r is not None else FetchResult(ok=False, url=str(specs[i]["url"]), error="worker failed")
        for i, r in enumerate(results)
    ]


@dataclass
class FetchResult:
    ok: bool
    url: str
    status_code: Optional[int] = None
    text: str = ""
    content: bytes = b""
    error: Optional[str] = None


def setup_logging(config: Dict[str, Any]) -> logging.Logger:
    log_cfg = config.get("logging", {})
    log_rel = log_cfg.get("path", "logs/pipeline.log")
    log_path = Path(log_rel) if Path(log_rel).is_absolute() else PROJECT_ROOT / log_rel
    log_path.parent.mkdir(parents=True, exist_ok=True)

    level_name = str(log_cfg.get("level", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)

    root_logger = logging.getLogger("gulf_coast_deals")
    root_logger.setLevel(level)
    if not root_logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        root_logger.addHandler(fh)
    return root_logger


def fetch_with_retry(
    url: str,
    config: Dict[str, Any],
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    session: Optional[requests.Session] = None,
    logger: Optional[logging.Logger] = None,
) -> FetchResult:
    """GET a public URL with exponential backoff; never raises on network/HTTP failures."""
    log = logger or logging.getLogger("gulf_coast_deals.http")
    http_cfg = config.get("http", {})
    timeout = float(http_cfg.get("timeout_seconds", 12))
    max_retries = int(http_cfg.get("max_retries", 3))
    backoff_base = float(http_cfg.get("backoff_base_seconds", 1.5))
    user_agent = http_cfg.get(
        "user_agent",
        "Mozilla/5.0 (compatible; GulfCoastDeals/1.0)",
    )

    req_headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        req_headers.update(headers)

    client = session or requests.Session()
    last_error = None
    last_status = None

    for attempt in range(max_retries):
        try:
            resp = client.get(url, params=params, headers=req_headers, timeout=timeout)
            last_status = resp.status_code
            if 200 <= resp.status_code < 300:
                return FetchResult(
                    ok=True,
                    url=resp.url,
                    status_code=resp.status_code,
                    text=resp.text,
                    content=resp.content,
                )

            # Do not hammer 401/403/404 blocks — fail gracefully right away
            if resp.status_code in (401, 403, 404):
                last_error = f"HTTP {resp.status_code} (source blocked or unavailable)"
                log.warning("Fetch skipped for %s: %s", url, last_error)
                return FetchResult(ok=False, url=url, status_code=resp.status_code, error=last_error)

            # Retry 429 and 5xx with exponential backoff
            last_error = f"HTTP {resp.status_code}"
            log.warning("Attempt %d/%d failed for %s: %s", attempt + 1, max_retries, url, last_error)
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            log.warning("Attempt %d/%d error for %s: %s", attempt + 1, max_retries, url, last_error)

        if attempt + 1 < max_retries:
            sleep_sec = backoff_base * (2 ** attempt)
            time.sleep(min(sleep_sec, 10.0))

    log.error("All %d attempts failed for %s (%s)", max_retries, url, last_error)
    return FetchResult(ok=False, url=url, status_code=last_status, error=last_error)


def strip_html(raw: str) -> str:
    text = re.sub(r"<script[^>]*>.*?</script>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


_PRESERVE_UPPER = {
    "LED", "HDX", "DEWALT", "RYOBI", "CRAFTSMAN", "SAE", "USB", "HDMI", "HE", "HP",
    "V20", "20V", "18V", "12V", "4V", "M18", "M12", "AA", "AAA", "PLA", "2K", "2K+",
    "PEAK", "YETI", "NEBO", "DSG", "BIC", "OFF!", "USA", "USDA", "DIY", "BBQ", "AGM",
    "MAX", "PRO", "II", "III", "IV", "XL", "XXL", "LG", "TV", "SSD", "NVME", "WIFI",
    "LEGO", "NERF", "ACE", "ITC", "OEM", "DEF", "SUV", "RV", "AT", "RTX", "DPI",
}

_STORE_CLEAN_ALIASES: Dict[str, tuple[str, ...]] = {
    "home depot": ("the home depot", "home depot", "hd"),
    "lowe's": ("lowe's", "lowes"),
    "best buy": ("best buy", "bestbuy"),
    "autozone": ("autozone", "auto zone"),
    "o'reilly auto parts": ("o'reilly auto parts", "oreilly auto parts", "o'reilly", "oreilly"),
    "advance auto parts": ("advance auto parts", "advance auto"),
    "dick's sporting goods": ("dick's sporting goods", "dicks sporting goods", "dick's"),
    "office depot / officemax": ("office depot / officemax", "office depot", "officemax", "office max"),
    "sam's club": ("sam's club", "sams club"),
    "ace hardware": ("ace hardware", "ace"),
    "dollar general": ("dollar general", "dg"),
    "harbor freight": ("harbor freight", "hf"),
    "tractor supply": ("tractor supply co", "tractor supply", "tsc"),
    "rouses markets": ("rouses markets", "rouses"),
    "greer's cashsaver": ("greer's cashsaver", "greers cashsaver", "greer's"),
    "ollie's bargain outlet": ("ollie's bargain outlet", "ollies bargain outlet", "ollie's"),
    "neco's family market": ("neco's family market", "necos family market", "neco's"),
    "azure standard": ("azure standard",),
    "walmart": ("walmart",),
    "target": ("target",),
    "michaels": ("michaels",),
    "academy sports": ("academy sports + outdoors", "academy sports", "academy"),
    "jcpenney": ("jcpenney", "jc penney", "jcp"),
    "belk": ("belk",),
    "winn-dixie": ("winn-dixie", "winn dixie"),
    "aldi": ("aldi",),
    "save a lot": ("save a lot", "save-a-lot"),
}

_LEADING_NOISE_PATTERNS = (
    # Bracketed / parenthesized tags like [ATL], [TODAY ONLY], (YMMV)
    re.compile(r"^(?:\[(?:atl|today\s+only|ymmv|clearance|hot|deal|ad|flyer|sale)\]\s*)+", re.IGNORECASE),
    re.compile(r"^(?:\((?:ymmv|b&m|in-?store|clearance|online|local)\)\s*)+", re.IGNORECASE),
    # Leading YMMV / B&M / clearance / flyer labels
    re.compile(
        r"^(?:ymmv|b&m|weekly\s+ad|red\s+hot\s+buys?|daily\s+deals?|deal\s+of\s+the\s+day|"
        r"special\s+buy\s+of\s+the\s+day|in-?store\s+clearance|hidden\s+clearance|clearance(?:\s+deal)?)"
        r"\s*(?:[:\-–—|/]+\s*|\s+)",
        re.IGNORECASE,
    ),
    # Leading catalog/list bullets like "A. ", "B) ", "1. ", "• ", "* "
    re.compile(r"^(?:[A-Z]\.\s+|[A-Z]\)\s+|\d{1,2}\)\s+|[•▪◆*#\-–—:|/]+\s+)"),
    # Leading price-colon prefix like "$71.96: "
    re.compile(r"^\$\d+(?:\.\d{2})?\s*[:\-–—]\s+"),
    # Raw flyer filler lead-ins ("Select Jif peanut butter" -> "Jif peanut butter")
    re.compile(r"^(?:select|assorted|save\s+on|shop)\s+", re.IGNORECASE),
)

_SKU_MODEL_INLINE_RE = re.compile(
    r"\s*(?:[,(\-–—|]\s*)?\b(?:model|sku|item|part)\s*(?:#|no\.?|num\.?)?\s*[:#]?\s*[A-Z0-9][A-Z0-9\-]{3,16}\b\)?",
    re.IGNORECASE,
)
_TRAILING_SKU_CODE_RE = re.compile(
    r"(?:,\s*(?:[A-Z]{1,4}\d[A-Z0-9]{4,12}|\d{5,9})|\s+-\s+\d{5,8})\s*$"
)
_TRAILING_SHIPPING_RE = re.compile(
    r"\s*\+\s*(?:free\s+(?:shipping|store\s+pickup|pickup|delivery|s/h)(?:\s+(?:w/|with|on|at)\b[^|]*)?|"
    r"f/s\b[^|]*)(?=$|\s*[@|])",
    re.IGNORECASE,
)
_TRAILING_NOISE_RE = re.compile(
    r"(?:\s*,\s*priced\s+per\s+pound|\s+\bon\s+clearance\b.*$|\s+\b(?:ymmv|b&m)\b\.?$)",
    re.IGNORECASE,
)


def _smart_title_word(word: str) -> str:
    bare = word.strip("()\"',.-/")
    if not bare:
        return word
    if bare.upper() in _PRESERVE_UPPER or re.search(r"\d", bare):
        return word
    if len(bare) <= 2 and bare.lower() in ("of", "in", "on", "to", "or", "at", "by", "w/", "a", "an", "x"):
        return word.lower()
    if "'" in word:
        parts = word.split("'")
        return parts[0].capitalize() + "'" + parts[1].lower()
    if "-" in word:
        return "-".join(p.capitalize() if p.upper() not in _PRESERVE_UPPER else p.upper() for p in word.split("-"))
    return word.capitalize()


def clean_description(
    text: str,
    store: Optional[str] = None,
    *,
    max_len: int = 115,
) -> str:
    """Normalize a product title/description into a crisp, readable display string.

    Strips:
      - HTML entities, trademark symbols (®, ™, ©), stray OCR symbols & broken dashes
      - Leading badge/YMMV/clearance/catalog-bullet/price-colon/flyer filler prefixes
      - Redundant store names (leading or trailing) and (Store / Brand) echoes
      - Model/SKU tokens (Model #..., SKU ..., trailing 5-9 digit catalog codes)
      - Boilerplate shipping suffixes and ALL-CAPS shouting
    """
    if not text:
        return ""

    orig = html.unescape(str(text)).strip()
    s = orig
    # Remove trademark noise and control/OCR garbage characters
    s = re.sub(r"[®™©\u200b\ufeff]", "", s)
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = re.sub(r"[~^_`|•▪◆]{1,}", " ", s)
    s = re.sub(r"\s+", " ", s).strip()

    # Build store alias regexes if store is known
    store_aliases: tuple[str, ...] = ()
    if store and store.strip():
        st_low = store.strip().lower()
        store_aliases = _STORE_CLEAN_ALIASES.get(st_low, (st_low,))

    # Iteratively strip leading noise, YMMV, catalog bullets, and repeated store prefixes
    for _ in range(5):
        before = s
        for pat in _LEADING_NOISE_PATTERNS:
            s = pat.sub("", s).strip()
        if store_aliases:
            for alias in sorted(store_aliases, key=len, reverse=True):
                esc = re.escape(alias).replace(r"\'", r"'?")
                # Only strip store name when followed by punctuation, "clearance", "deal", or "daily"
                # (preserves product names like "Ace Mini Tote Bag" or "Lowe's Essentials Batteries")
                s = re.sub(
                    rf"^(?:{esc})\s*(?:[:\-–—|]+\s+|(?:clearance|b&m|ymmv|deals?|daily\s+deals?)\s+)",
                    "",
                    s,
                    flags=re.IGNORECASE,
                ).strip()
        s = s.lstrip(" -–—:|.,•*").strip()
        if s == before:
            break

    # Remove redundant "(Store / Brand)" parenthetical from matcher titles
    if store_aliases:
        for alias in sorted(store_aliases, key=len, reverse=True):
            esc = re.escape(alias).replace(r"\'", r"'?")
            s = re.sub(rf"\(\s*{esc}\s*/[^)]{{1,45}}\)", "", s, flags=re.IGNORECASE)
            # Remove trailing "@ Store", "at Store", "Store Clearance", "Store B&M", "Store YMMV"
            s = re.sub(
                rf"\s*(?:@|at|from)\s+{esc}\b(?:\s+(?:clearance|ymmv|b&m))?\.?\s*$",
                "",
                s,
                flags=re.IGNORECASE,
            )
            s = re.sub(
                rf"\s+{esc}\s+(?:clearance|b&m|ymmv)(?:\s+\$\d+(?:\.\d{{2}})?)?(?:\s+ymmv)?\s*$",
                "",
                s,
                flags=re.IGNORECASE,
            )
            if alias == "hd":
                s = re.sub(r"\s+HD\s*$", "", s)

    # Remove inline Model # / SKU # tokens and trailing catalog/SKU numbers
    s = _SKU_MODEL_INLINE_RE.sub("", s)
    s = _TRAILING_SHIPPING_RE.sub("", s)
    s = _TRAILING_NOISE_RE.sub("", s)
    s = _TRAILING_SKU_CODE_RE.sub("", s)

    # Second pass for any trailing store tag exposed after stripping shipping/YMMV
    if store_aliases:
        for alias in sorted(store_aliases, key=len, reverse=True):
            esc = re.escape(alias).replace(r"\'", r"'?")
            s = re.sub(rf"\s*(?:@|at)\s+{esc}\b\.?\s*$", "", s, flags=re.IGNORECASE)
            s = re.sub(rf"\s+{esc}\s*$", "", s, flags=re.IGNORECASE)

    # Clean broken OCR dashes & punctuation spacing
    s = re.sub(r"([A-Za-z0-9])-\s+", r"\1 ", s)
    s = re.sub(r"\s+([,.;:])", r"\1", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" -–—:|.,•*")

    # Normalize ALL-CAPS shouting (e.g., Ollie's "ADULT SUEDE FUR-LINED COZY CLOGS")
    letters = [ch for ch in s if ch.isalpha()]
    if len(letters) >= 12 and (sum(1 for ch in letters if ch.isupper()) / len(letters)) >= 0.78:
        s = " ".join(_smart_title_word(w) for w in s.split())

    # Safety fallback if aggressive cleaning emptied the string
    if len(s) < 3:
        s = re.sub(r"[®™©]", "", orig)
        s = re.sub(r"\s+", " ", s).strip()

    if max_len and len(s) > max_len:
        cut = s[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-–—/")
        s = (cut if len(cut) >= 15 else s[: max_len - 1].rstrip()) + "…"

    return s


# ---------------- Direct Store URL Resolution & Expiration Helpers ----------------

STORE_DOMAINS: Dict[str, tuple[str, ...]] = {
    "tractor supply": ("tractorsupply.com",),
    "home depot": ("homedepot.com",),
    "lowe's": ("lowes.com",),
    "walmart": ("walmart.com",),
    "sam's club": ("samsclub.com",),
    "harbor freight": ("harborfreight.com",),
    "ace hardware": ("acehardware.com",),
    "rouses markets": ("rouses.com",),
    "dollar general": ("dollargeneral.com",),
    "aldi": ("aldi.us",),
    "winn-dixie": ("winndixie.com",),
    "target": ("target.com",),
    "best buy": ("bestbuy.com",),
    "academy sports": ("academy.com",),
    "michaels": ("michaels.com",),
    "autozone": ("autozone.com",),
    "o'reilly auto parts": ("oreillyauto.com",),
    "advance auto parts": ("advanceautoparts.com",),
    "jcpenney": ("jcpenney.com",),
    "belk": ("belk.com",),
    "dick's sporting goods": ("dickssportinggoods.com",),
    "office depot / officemax": ("officedepot.com", "officemax.com"),
    "save a lot": ("savealot.com",),
    "greer's cashsaver": ("greers.com",),
    "ollie's bargain outlet": ("ollies.us", "ollies.com"),
    "neco's family market": ("necosfamilymarket.com",),
    "froogle's": ("froogels.com",),
    "azure standard": ("azurestandard.com",),
    # Official restaurant sites for high-signal restaurant deals
    "chick-fil-a": ("chick-fil-a.com",),
    "popeyes": ("popeyes.com",),
    "raising cane's": ("raisingcanes.com",),
    "wendy's": ("wendys.com",),
    "mcdonald's": ("mcdonalds.com",),
    "burger king": ("bk.com",),
    "taco bell": ("tacobell.com",),
    "sonic": ("sonicdrivein.com",),
    "chipotle": ("chipotle.com",),
    "domino's": ("dominos.com",),
    "pizza hut": ("pizzahut.com",),
    "papa johns": ("papajohns.com",),
    "little caesars": ("littlecaesars.com",),
    "starbucks": ("starbucks.com",),
    "dunkin'": ("dunkindonuts.com",),
    "panera": ("panerabread.com",),
    "subway": ("subway.com",),
    "jersey mike's": ("jerseymikes.com",),
    "firehouse subs": ("firehousesubs.com",),
    "jimmy john's": ("jimmyjohns.com",),
    "chili's": ("chilis.com",),
    "applebee's": ("applebees.com",),
    "outback steakhouse": ("outback.com",),
    "texas roadhouse": ("texasroadhouse.com",),
    "olive garden": ("olivegarden.com",),
    "wingstop": ("wingstop.com",),
    "buffalo wild wings": ("buffalowildwings.com",),
    "zaxby's": ("zaxbys.com",),
    "panda express": ("pandaexpress.com",),
    "krispy kreme": ("krispykreme.com",),
    "dairy queen": ("dairyqueen.com",),
    "arby's": ("arbys.com",),
    "whataburger": ("whataburger.com",),
    "kfc": ("kfc.com",),
    "ihop": ("ihop.com",),
}

AGGREGATOR_BLOCKLIST: tuple[str, ...] = (
    "slickdeals.net",
    "slickdeals.com",
    "flipp.com",
    "wishabi.com",
    "dealnews.com",
    "hip2save.com",
    "krazycouponlady.com",
    "thekrazycouponlady.com",
    "bradsdeals.com",
    "hfqpdb.com",
    "retailmenot.com",
    "couponfollow.com",
    "offers.com",
    "groupon.com",
)

STORE_SEARCH_URLS: Dict[str, str] = {
    "tractor supply": "https://www.tractorsupply.com/tsc/search/{query_plus}",
    "home depot": "https://www.homedepot.com/s/{query_path}",
    "lowe's": "https://www.lowes.com/search?searchTerm={query_plus}",
    "walmart": "https://www.walmart.com/search?q={query_plus}",
    "sam's club": "https://www.samsclub.com/s/{query_path}",
    "harbor freight": "https://www.harborfreight.com/search?q={query_plus}",
    "ace hardware": "https://www.acehardware.com/search?query={query_plus}",
    "rouses markets": "https://www.rouses.com/search/?q={query_plus}",
    "dollar general": "https://www.dollargeneral.com/product-search.html?q={query_plus}",
    "aldi": "https://www.aldi.us/results?q={query_plus}",
    "winn-dixie": "https://www.winndixie.com/search?q={query_plus}",
    "target": "https://www.target.com/s?searchTerm={query_plus}",
    "best buy": "https://www.bestbuy.com/site/searchpage.jsp?st={query_plus}",
    "academy sports": "https://www.academy.com/search?searchTerm={query_plus}",
    "michaels": "https://www.michaels.com/search?q={query_plus}",
    "autozone": "https://www.autozone.com/searchresult?searchText={query_plus}",
    "o'reilly auto parts": "https://www.oreillyauto.com/search?q={query_plus}",
    "advance auto parts": "https://shop.advanceautoparts.com/web/PartSearchCmd?searchTerm={query_plus}",
    "jcpenney": "https://www.jcpenney.com/s?searchTerm={query_plus}",
    "belk": "https://www.belk.com/search/?q={query_plus}",
    "dick's sporting goods": "https://www.dickssportinggoods.com/search/SearchDisplay?searchTerm={query_plus}",
    "office depot / officemax": "https://www.officedepot.com/catalog/search.do?Ntt={query_plus}",
    "save a lot": "https://savealot.com/grocery-stores/search/?q={query_plus}",
    "greer's cashsaver": "https://www.greers.com/weekly-ad",
    "ollie's bargain outlet": "https://www.ollies.us/currentflyer/",
    "neco's family market": "https://necosfamilymarket.com/",
    "froogle's": "https://www.froogels.com/",
    "azure standard": "https://www.azurestandard.com/shop/search/{query_plus}",
    "chick-fil-a": "https://www.chick-fil-a.com/",
    "popeyes": "https://www.popeyes.com/offers",
    "raising cane's": "https://www.raisingcanes.com/",
    "wendy's": "https://www.wendys.com/",
    "mcdonald's": "https://www.mcdonalds.com/us/en-us/deals.html",
    "burger king": "https://www.bk.com/offers",
    "taco bell": "https://www.tacobell.com/",
    "sonic": "https://www.sonicdrivein.com/deals",
    "chipotle": "https://www.chipotle.com/",
    "domino's": "https://www.dominos.com/en/pages/order/coupon",
    "pizza hut": "https://www.pizzahut.com/deals",
    "papa johns": "https://www.papajohns.com/order/specials",
    "little caesars": "https://littlecaesars.com/en-us/deals/",
    "starbucks": "https://www.starbucks.com/",
    "dunkin'": "https://www.dunkindonuts.com/",
    "panera": "https://www.panerabread.com/",
    "subway": "https://www.subway.com/",
    "jersey mike's": "https://www.jerseymikes.com/",
    "firehouse subs": "https://www.firehousesubs.com/",
    "jimmy john's": "https://www.jimmyjohns.com/",
    "chili's": "https://www.chilis.com/",
    "applebee's": "https://www.applebees.com/en/specials",
    "outback steakhouse": "https://www.outback.com/offers",
    "texas roadhouse": "https://www.texasroadhouse.com/",
    "olive garden": "https://www.olivegarden.com/",
    "wingstop": "https://www.wingstop.com/",
    "buffalo wild wings": "https://www.buffalowildwings.com/promos/",
    "zaxby's": "https://www.zaxbys.com/",
    "panda express": "https://www.pandaexpress.com/",
    "krispy kreme": "https://www.krispykreme.com/offers",
    "dairy queen": "https://www.dairyqueen.com/en-us/deals/",
    "arby's": "https://www.arbys.com/deals/",
    "whataburger": "https://whataburger.com/",
    "kfc": "https://www.kfc.com/",
    "ihop": "https://www.ihop.com/",
}

_EXPIRED_TEXT_RE = re.compile(
    r"(?:/expired/|\bexpired\b|\bno\s+longer\s+available\b|\b(?:deal|offer|sale|promo|flyer|ad)\s+ended\b|\bended\b)",
    re.IGNORECASE,
)


def is_flipp_or_wishabi_url(url: Any) -> bool:
    """Return True if a URL points to flipp.com or wishabi.com."""
    if not url:
        return False
    low = str(url).strip().lower()
    if "flipp.com" in low or "wishabi.com" in low:
        return True
    host = (urlparse(low).netloc or "").lower()
    return host.endswith("flipp.com") or host.endswith("wishabi.com")


def is_generic_azure_homepage(url: Any) -> bool:
    """Return True if a URL is the bare Azure Standard homepage or generic /shop landing page."""
    if not url:
        return False
    parsed = urlparse(str(url).strip().lower())
    if not parsed.netloc.endswith("azurestandard.com"):
        return False
    path = parsed.path.rstrip("/")
    return path in ("", "/shop") and not parsed.query


def is_expired_text_or_url(text: Any = "", url: Any = "") -> bool:
    """Return True if item text or URL indicates an expired/ended/unavailable offer."""
    combined = f"{text or ''} {url or ''}".strip()
    if not combined:
        return False
    return bool(_EXPIRED_TEXT_RE.search(combined))


def parse_cst_date(raw: Any) -> Optional[date]:
    """Parse an ISO timestamp or date string into a local America/Chicago date."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # ISO timestamp with optional timezone offset
    if "T" in s or " " in s:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is not None:
                return dt.astimezone(CST_TZ).date()
            return dt.date()
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def is_date_expired_cst(raw_date: Any, *, as_of_cst: Optional[datetime] = None) -> bool:
    """Return True if raw_date is strictly before today's date in America/Chicago (CST/CDT)."""
    parsed = parse_cst_date(raw_date)
    if parsed is None:
        return False
    now_cst = (as_of_cst.astimezone(CST_TZ) if (as_of_cst and as_of_cst.tzinfo) else (as_of_cst or datetime.now(CST_TZ)))
    return parsed < now_cst.date()


def build_store_search_url(store: str, item_name: str) -> str:
    """Build a direct search URL on the retailer's own website for a cleaned product name."""
    if not store:
        return ""
    tpl = STORE_SEARCH_URLS.get(store.strip().lower())
    if not tpl:
        return ""
    if "{query_plus}" not in tpl and "{query_path}" not in tpl:
        return tpl

    cleaned = clean_description(item_name or "", store=store, max_len=72)
    # Strip trailing prices/ellipses so store search queries return exact product hits
    cleaned = re.sub(r"\s*\$\d+(?:\.\d{2})?(?:/[a-z]+)?\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.rstrip(" ….,;:-/")
    if not cleaned:
        cleaned = store.strip()

    return tpl.format(
        query_plus=quote_plus(cleaned),
        query_path=quote(cleaned, safe=""),
    )


def _host_matches_domain(host: str, domain: str) -> bool:
    h = host.strip().lower().rstrip(".")
    d = domain.strip().lower().rstrip(".")
    return h == d or h.endswith("." + d)


def is_aggregator_url(url: Any) -> bool:
    """Return True if a URL belongs to a deal aggregator, forum, or coupon site."""
    if not url:
        return False
    low = str(url).strip().lower()
    host = (urlparse(low).hostname or "").lower()
    if host:
        return any(_host_matches_domain(host, dom) for dom in AGGREGATOR_BLOCKLIST)
    return any(dom in low for dom in AGGREGATOR_BLOCKLIST)


def url_matches_store_domain(url: Any, store: Optional[str]) -> bool:
    """Return True ONLY if url's hostname belongs to the official retailer domain for `store`.

    Always rejects deal aggregators (slickdeals.net, flipp.com, wishabi.com,
    dealnews.com, hip2save.com, krazycouponlady.com, bradsdeals.com, etc.).
    """
    if not url:
        return False
    parsed = urlparse(str(url).strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host or "." not in host:
        return False
    if any(_host_matches_domain(host, dom) for dom in AGGREGATOR_BLOCKLIST):
        return False
    if not store or not store.strip():
        return True
    allowed = STORE_DOMAINS.get(store.strip().lower())
    if not allowed:
        return True
    return any(_host_matches_domain(host, dom) for dom in allowed)


def _extract_clean_http_url(raw: Any, *, store: Optional[str] = None) -> str:
    if not raw:
        return ""
    text = str(raw).strip().replace(r"\/", "/").strip('"').strip("'")
    if not text.lower().startswith(("http://", "https://")):
        return ""
    if (
        is_expired_text_or_url(url=text)
        or is_flipp_or_wishabi_url(text)
        or is_aggregator_url(text)
        or is_generic_azure_homepage(text)
    ):
        return ""
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
        return ""
    if any(ch.isspace() for ch in text):
        return ""
    if store and not url_matches_store_domain(text, store):
        return ""
    return text


def resolve_deal_url(
    store: str,
    item_name: str,
    raw_url: Any = None,
    *,
    extra_candidates: Optional[Sequence[Any]] = None,
) -> str:
    """Resolve an official retailer URL enforced by STORE_DOMAINS (never aggregators/forums).

    1. Keep a scraped/feed URL ONLY if its hostname matches STORE_DOMAINS[store]
       (and is not an aggregator, expired link, or bare Azure homepage).
    2. Otherwise build a clean direct retailer search URL via build_store_search_url().
    """
    candidates: List[Any] = list(extra_candidates or [])
    if raw_url is not None:
        candidates.append(raw_url)
    for cand in candidates:
        clean = _extract_clean_http_url(cand, store=store)
        if clean:
            return clean
    return build_store_search_url(store, item_name)


# ---------------- Strict Grocery / Meat Category Classification ----------------

GROCERY_FOOD_STORES = {
    "rouses markets",
    "winn-dixie",
    "aldi",
    "neco's family market",
    "froogle's",
    "save a lot",
    "greer's cashsaver",
}

NON_FOOD_STORES = {
    "ace hardware",
    "harbor freight",
    "home depot",
    "lowe's",
    "autozone",
    "o'reilly auto parts",
    "advance auto parts",
    "jcpenney",
    "belk",
    "academy sports",
    "dick's sporting goods",
    "best buy",
    "office depot / officemax",
    "michaels",
    "tractor supply",
    "ollie's bargain outlet",
}

_MEAT_CUT_RE = re.compile(
    r"\b(?:ground\s+beef|beef|steak|steaks|ribeye|sirloin|brisket|chuck\s+roast|rump\s+roast|pot\s+roast|roast|"
    r"pork\s+chops?|pork\s+loin|pork\s+shoulder|boston\s+butt|pork|baby\s+back\s+ribs|spare\s+ribs|ribs|"
    r"bacon|sausage|smokies|ham|chicken\s+breasts?|chicken\s+thighs?|chicken\s+wings?|chicken\s+drumsticks?|"
    r"rotisserie\s+chicken|whole\s+chicken|chicken|turkey|shrimp|catfish|salmon|tilapia|cod|crab|lobster|"
    r"crawfish|fillet|filet|seafood|deli\s+meat|meatballs?|patties)\b",
    re.IGNORECASE,
)

_NON_MEAT_EXCLUSION_RE = re.compile(
    r"\b(?:shoe|shoes|slipper|slippers|boot|boots|clog|clogs|shirt|t-shirt|tee|hoodie|sweater|sweatshirt|"
    r"sock|socks|hat|cap|pajama|pajamas|legging|leggings|pants|jeans|apron|tote|bag|toy|toys|plush|figurine|"
    r"doll|dog|dogs|puppy|cat|cats|kitten|pet|pets|kibble|jerky\s+treat|dog\s+treat|cat\s+treat|chew|"
    r"sign|mug|cup|tumbler|pillow|blanket|rug|towel|ornament|candle|scented|soap|lotion|balm|"
    r"grill|griddle|smoker|pellet|rub|seasoning|spice|sauce|marinade|glaze|broth|bouillon|soup|"
    r"coffee|espresso|k-cup|pods|tea|cocoa|chocolate|peanuts?|almonds?|cashews?|"
    r"noodle|ramen|pasta|flavor|flavored|chips|crackers|gravy|feeder|coop|fencing|bird\s+food|wrap\s+pinwheel|pinwheel)\b",
    re.IGNORECASE,
)

_MEAT_FOOD_SIGNAL_RE = re.compile(
    r"\b(?:lbs?|pounds?|oz|pkg|pack|boneless|skinless|steak|steaks|roast|ground|fillet|filet|chops?|"
    r"ribs|loin|butt|breasts?|thighs?|drumsticks?|wings?|fresh|frozen|uncured|smoked|rotisserie|usda|"
    r"choice|angus|grass[\s-]fed|wild[\s-]caught|raw|shrimp|catfish|salmon|bacon|sausage|smokies|ham|deli|patties)\b",
    re.IGNORECASE,
)


def is_meat_deal(
    store: str,
    category: str,
    title: str,
    tags: Optional[Sequence[str]] = None,
) -> bool:
    """Strictly classify real grocery/butcher meat deals and reject apparel/pet/seasoning false positives."""
    store_low = str(store or "").strip().lower()
    cat_low = str(category or "").strip().lower()
    title_str = str(title or "").strip()
    tags_low = {str(t).lower() for t in (tags or ())}

    # 1. Exclude non-food stores unless explicitly categorized as food/grocery/meat/butcher/deli
    explicit_food_cat = cat_low in ("grocery", "meat", "butcher", "deli", "food")
    if store_low in NON_FOOD_STORES and not explicit_food_cat:
        return False

    # 2. Exclude non-meat / apparel / pet / seasoning / broth / novelty titles
    if _NON_MEAT_EXCLUSION_RE.search(title_str):
        return False

    # 3. Require word-boundary meat cut / protein match in title (or explicit meat/butcher category)
    has_meat_word = bool(_MEAT_CUT_RE.search(title_str))
    if not has_meat_word and cat_low not in ("meat", "butcher"):
        return False

    # 4. Dedicated grocery stores or explicit meat/butcher/deli category pass directly
    if store_low in GROCERY_FOOD_STORES or cat_low in ("grocery", "meat", "butcher", "deli"):
        return True

    # 5. Ambiguous stores (Walmart, Target, Sam's Club, Dollar General, etc.) require food/weight signals
    has_food_signal = (
        bool(_MEAT_FOOD_SIGNAL_RE.search(title_str))
        or bool(tags_low & {"per-lb", "loss-leader", "front-page", "meat", "butcher"})
        or "/lb" in title_str.lower()
    )
    return has_food_signal


def load_fixture_file(fixtures_dir: Optional[Path], filename: str) -> Optional[str]:
    if not fixtures_dir:
        return None
    target = fixtures_dir / filename
    if target.exists():
        return target.read_text(encoding="utf-8", errors="replace")
    return None
