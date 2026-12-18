"""Shared HTTP retry/backoff, logging, HTML helpers, and graceful error handling."""

from __future__ import annotations

import html
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

import requests

from db import PROJECT_ROOT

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


def load_fixture_file(fixtures_dir: Optional[Path], filename: str) -> Optional[str]:
    if not fixtures_dir:
        return None
    target = fixtures_dir / filename
    if target.exists():
        return target.read_text(encoding="utf-8", errors="replace")
    return None
