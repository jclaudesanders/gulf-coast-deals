"""Shared HTTP retry/backoff, logging, HTML helpers, and graceful error handling."""

from __future__ import annotations

import html
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from db import PROJECT_ROOT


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


def load_fixture_file(fixtures_dir: Optional[Path], filename: str) -> Optional[str]:
    if not fixtures_dir:
        return None
    target = fixtures_dir / filename
    if target.exists():
        return target.read_text(encoding="utf-8", errors="replace")
    return None
