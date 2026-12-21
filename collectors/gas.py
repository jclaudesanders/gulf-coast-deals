"""Gas price collector for Long Beach / Gulfport, MS (39560).

Queries py-gasbuddy's price_lookup_service for Regular, Midgrade, Premium, and
Diesel station prices near 39560 (Long Beach & Gulfport) with station name,
address, cash/credit prices, and last_updated timestamp (filtering out prices
older than 3 days).

Graceful fallback chain if GasBuddy blocks/rate-limits the runner IP:
  1. Optional Apify `johnvc/fuelprices` hook (ONLY when APIFY_API_TOKEN is set)
  2. Previous day's cached gas entries from data/atl_cache.json
  3. AAA Biloxi-Gulfport-Pascagoula metro / MS state average
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from atl_cache import DEFAULT_ATL_CACHE_PATH, get_cached_gas_entries, load_atl_cache
from collectors.common import fetch_with_retry, load_fixture_file, strip_html
from db import DealsDB, PROJECT_ROOT, utc_now_iso

logger = logging.getLogger("gulf_coast_deals.collectors.gas")

PY_GASBUDDY_FUEL_MAP: Dict[str, str] = {
    "regular_gas": "regular",
    "regular": "regular",
    "midgrade_gas": "midgrade",
    "midgrade": "midgrade",
    "premium_gas": "premium",
    "premium": "premium",
    "diesel": "diesel",
}

ALL_FUEL_TYPES = ("regular", "midgrade", "premium", "diesel")

# Long Beach, MS (39560) home coordinates and 30-mile I-10 / US-90 corridor anchor ZIPs
LONG_BEACH_HOME_LAT = 30.3505
LONG_BEACH_HOME_LNG = -89.1528
APIFY_CORRIDOR_ZIPS: Tuple[str, ...] = ("39560", "39503", "39520", "39532", "39564", "39567")
APIFY_CORRIDOR_CITY_MAP: Dict[str, str] = {
    "39560": "Long Beach",
    "39503": "Gulfport",
    "39520": "Bay St. Louis",
    "39532": "Biloxi",
    "39564": "Ocean Springs",
    "39567": "Pascagoula",
}


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in statute miles between two WGS84 points."""
    r_miles = 3958.7613
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r_miles * math.asin(min(1.0, math.sqrt(a)))


@dataclass
class GasStationQuote:
    station: str
    address: str
    city: str
    fuel_type: str  # "regular", "midgrade", "premium", or "diesel"
    price: float
    zip_code: str = "39560"
    area_avg: Optional[float] = None
    url: str = ""
    net_price: Optional[float] = None
    reward_note: str = ""
    reward_savings: float = 0.0
    cash_price: Optional[float] = None
    credit_price: Optional[float] = None
    last_updated: Optional[str] = None
    is_cached_fallback: bool = False
    station_id: str = ""
    distance_miles: Optional[float] = None


def parse_gas_timestamp(ts: Optional[str]) -> Optional[datetime]:
    """Parse ISO-8601 or common GasBuddy/Apify timestamp strings into aware UTC datetime."""
    if not ts:
        return None
    raw = str(ts).strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw[:19], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def is_fresh_gas_price(
    last_updated: Optional[str],
    *,
    max_age_days: int = 3,
    as_of: Optional[datetime] = None,
) -> bool:
    """Return True if last_updated is within max_age_days (or missing timestamp)."""
    if not last_updated:
        return True
    dt = parse_gas_timestamp(last_updated)
    if dt is None:
        return True
    ref = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return (ref - dt) <= timedelta(days=max_age_days)


def compute_net_fuel_price(
    pump_price: float,
    station_name: str,
    station_rewards: List[Dict[str, Any]],
) -> tuple[float, float, str]:
    """Apply matching per-station reward (cents off/gal or % cash back).

    Returns (net_price, reward_savings, reward_note).
    """
    low_station = station_name.lower()
    best_net = pump_price
    best_savings = 0.0
    best_note = ""

    for rule in station_rewards or []:
        pattern = str(rule.get("match") or "").strip().lower()
        if not pattern or pattern not in low_station:
            continue
        cents_off = float(rule.get("cents_off_per_gal") or 0.0)
        pct_cb = float(rule.get("pct_cashback") or 0.0)
        savings = cents_off + (pump_price * pct_cb)
        net = max(0.0, pump_price - savings)
        if net < best_net:
            best_net = net
            best_savings = savings
            best_note = str(rule.get("note") or "").strip()

    return round(best_net, 3), round(best_savings, 3), best_note


def parse_aaa_state_averages(
    html_text: str,
    metro_name: str = "Biloxi-Gulfport-Pascagoula",
) -> Dict[str, float]:
    """Parse AAA MS Biloxi-Gulfport-Pascagoula metro (or state) fuel averages."""
    averages: Dict[str, float] = {}
    text = strip_html(html_text)

    search_slices: List[str] = []
    metro_idx = text.lower().find(metro_name.lower())
    if metro_idx != -1:
        search_slices.append(text[metro_idx : metro_idx + 800])
    search_slices.append(text)

    row_re = re.compile(
        r"Current\s+Avg\.?\s*\$(\d\.\d{2,4})\s+\$(\d\.\d{2,4})\s+\$(\d\.\d{2,4})\s+\$(\d\.\d{2,4})",
        re.IGNORECASE,
    )
    for snippet in search_slices:
        m = row_re.search(snippet)
        if m:
            averages["regular"] = round(float(m.group(1)), 3)
            averages["midgrade"] = round(float(m.group(2)), 3)
            averages["premium"] = round(float(m.group(3)), 3)
            averages["diesel"] = round(float(m.group(4)), 3)
            if metro_idx != -1 and snippet is search_slices[0]:
                averages["_metro"] = 1.0
            return averages

    m_reg = re.search(r"Regular[^$]{0,30}\$(\d\.\d{2,4})", text, re.IGNORECASE)
    m_mid = re.search(r"Mid-?Grade[^$]{0,30}\$(\d\.\d{2,4})", text, re.IGNORECASE)
    m_prem = re.search(r"Premium[^$]{0,30}\$(\d\.\d{2,4})", text, re.IGNORECASE)
    m_dsl = re.search(r"Diesel[^$]{0,30}\$(\d\.\d{2,4})", text, re.IGNORECASE)
    if m_reg:
        averages["regular"] = round(float(m_reg.group(1)), 3)
    if m_mid:
        averages["midgrade"] = round(float(m_mid.group(1)), 3)
    if m_prem:
        averages["premium"] = round(float(m_prem.group(1)), 3)
    if m_dsl:
        averages["diesel"] = round(float(m_dsl.group(1)), 3)
    return averages


def parse_py_gasbuddy_response(
    payload: Dict[str, Any],
    *,
    station_directory: Optional[Dict[str, Dict[str, str]]] = None,
    default_city: str = "Long Beach",
    default_zip: str = "39560",
    max_age_days: int = 3,
    as_of: Optional[datetime] = None,
) -> Tuple[List[GasStationQuote], Optional[float]]:
    """Parse py-gasbuddy price_lookup_service response into fresh GasStationQuotes.

    Extracts Regular, Midgrade, Premium, and Diesel prices with station name,
    address, cash/credit price, and last_updated timestamp. Drops prices older
    than `max_age_days` (default 3 days).
    """
    quotes: List[GasStationQuote] = []
    if not isinstance(payload, dict):
        return quotes, None

    trend_avg: Optional[float] = None
    trends = payload.get("trend") or []
    if isinstance(trends, list):
        for t in trends:
            if isinstance(t, dict) and t.get("average_price"):
                try:
                    trend_avg = round(float(t["average_price"]), 3)
                    break
                except (TypeError, ValueError):
                    pass

    directory = station_directory or {}
    raw_results = payload.get("results") or payload.get("stations") or []

    for st in raw_results:
        if not isinstance(st, dict):
            continue
        sid = str(st.get("station_id") or st.get("id") or "").strip()
        dir_info = directory.get(sid, {})

        station_name = str(st.get("name") or st.get("station") or dir_info.get("name") or "").strip()
        if not station_name:
            station_name = f"GasBuddy Station #{sid}" if sid else "Local Station"

        raw_addr = st.get("address")
        if isinstance(raw_addr, dict):
            address = str(raw_addr.get("line1") or "").strip()
            city = str(raw_addr.get("locality") or raw_addr.get("city") or default_city).strip()
            st_zip = str(raw_addr.get("postalCode") or default_zip).strip()
        else:
            address = str(raw_addr or dir_info.get("address") or "").strip()
            city = str(st.get("city") or dir_info.get("city") or default_city).strip()
            st_zip = str(st.get("zip") or st.get("postal_code") or dir_info.get("zip") or default_zip).strip()

        station_url = (
            f"https://www.gasbuddy.com/station/{sid}"
            if sid
            else f"https://www.gasbuddy.com/home?search={st_zip}"
        )

        for gb_key, fuel_type in PY_GASBUDDY_FUEL_MAP.items():
            node = st.get(gb_key)
            if not isinstance(node, dict):
                continue

            last_updated = node.get("last_updated") or node.get("postedTime")
            if not is_fresh_gas_price(last_updated, max_age_days=max_age_days, as_of=as_of):
                continue

            credit_raw = node.get("price") if node.get("price") is not None else node.get("credit_price")
            cash_raw = node.get("cash_price")
            credit_p: Optional[float] = None
            cash_p: Optional[float] = None
            try:
                if credit_raw is not None and float(credit_raw) > 0:
                    val = float(credit_raw)
                    if 1.0 <= val <= 9.99:
                        credit_p = round(val, 3)
            except (TypeError, ValueError):
                credit_p = None
            try:
                if cash_raw is not None and float(cash_raw) > 0:
                    val = float(cash_raw)
                    if 1.0 <= val <= 9.99:
                        cash_p = round(val, 3)
            except (TypeError, ValueError):
                cash_p = None

            # Primary display/comparison price prefers credit (standard pump price), falling back to cash
            primary_price = credit_p if credit_p is not None else cash_p
            if primary_price is None:
                continue

            quotes.append(
                GasStationQuote(
                    station=station_name,
                    address=address,
                    city=city.split(",")[0].strip() if "," in city else city,
                    fuel_type=fuel_type,
                    price=primary_price,
                    zip_code=st_zip,
                    area_avg=trend_avg if fuel_type == "regular" else None,
                    url=station_url,
                    cash_price=cash_p,
                    credit_price=credit_p,
                    last_updated=str(last_updated) if last_updated else None,
                )
            )

    return quotes, trend_avg


async def _fetch_py_gasbuddy_async(
    zip_code: str,
    *,
    limit: int = 15,
    timeout_seconds: int = 12,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Dict[str, str]]]:
    """Call py-gasbuddy's price_lookup_service (+ location_search for names/addresses)."""
    from py_gasbuddy import GasBuddy  # type: ignore

    gb = GasBuddy(timeout=timeout_seconds * 1000)
    z_int = int(re.sub(r"\D", "", str(zip_code)) or "39560")

    station_dir: Dict[str, Dict[str, str]] = {}
    # location_search returns station name & address.line1 keyed by id
    try:
        loc_resp = await asyncio.wait_for(gb.location_search(zipcode=z_int), timeout=timeout_seconds)
        loc_stations = (
            (loc_resp or {})
            .get("data", {})
            .get("locationBySearchTerm", {})
            .get("stations", {})
            .get("results", [])
        )
        for st in loc_stations or []:
            if not isinstance(st, dict):
                continue
            sid = str(st.get("id") or "").strip()
            if not sid:
                continue
            addr_obj = st.get("address") or {}
            station_dir[sid] = {
                "name": str(st.get("name") or "").strip(),
                "address": str(addr_obj.get("line1") or "").strip() if isinstance(addr_obj, dict) else "",
                "zip": str(zip_code),
            }
    except Exception as exc:
        logger.debug("py-gasbuddy location_search(%s) skipped: %s", zip_code, exc)

    prices_resp = await asyncio.wait_for(
        gb.price_lookup_service(zipcode=z_int, limit=limit),
        timeout=timeout_seconds,
    )
    return prices_resp, station_dir


def _format_py_gasbuddy_error(zip_code: str, exc: Exception) -> str:
    """Return a clean one-line diagnostic without dumping raw Cloudflare HTML pages."""
    raw = str(exc).strip() or repr(exc)
    low = raw.lower()
    exc_name = type(exc).__name__
    is_cf_block = (
        "just a moment" in low
        or "cloudflare" in low
        or "cf-mitigated" in low
        or "enable javascript and cookies" in low
        or "<!doctype html" in low
        or "<html" in low
        or ("403" in low and ("forbidden" in low or "challenge" in low or exc_name in ("APIError", "LibraryError")))
        or exc_name == "CSRFTokenMissing"
    )
    if is_cf_block:
        code = "403" if "403" in low or "just a moment" in low or "<!doctype html" in low or "<html" in low else exc_name
        return (
            f"py-gasbuddy({zip_code}) {code} Cloudflare block on runner IP "
            "(using AAA metro average fallback)"
        )
    # Strip any accidental HTML tags / multiline whitespace and cap length
    cleaned = re.sub(r"<[^>]+>", " ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 140:
        cleaned = cleaned[:137] + "..."
    return f"py-gasbuddy({zip_code}) failed [{exc_name}]: {cleaned}"


def fetch_py_gasbuddy_quotes(
    zip_codes: List[str],
    *,
    target_zip_map: Dict[str, str],
    limit: int = 15,
    max_age_days: int = 3,
    timeout_seconds: int = 12,
) -> Tuple[List[GasStationQuote], Optional[float], List[str]]:
    """Fetch live station quotes using py-gasbuddy, logging clean one-line diagnostics."""
    errors: List[str] = []
    quotes: List[GasStationQuote] = []
    trend_avg: Optional[float] = None

    # Suppress verbose HTML/challenge logging from py_gasbuddy internals
    logging.getLogger("py_gasbuddy").setLevel(logging.CRITICAL)

    try:
        from py_gasbuddy.exceptions import APIError, CSRFTokenMissing, LibraryError, MissingSearchData  # type: ignore
    except ImportError as exc:
        msg = f"py-gasbuddy unavailable (ImportError): {exc}"
        logger.warning(msg)
        print(f"  [gas:py-gasbuddy] {msg}")
        errors.append(msg)
        return quotes, trend_avg, errors

    for z in zip_codes:
        try:
            payload, station_dir = asyncio.run(
                _fetch_py_gasbuddy_async(z, limit=limit, timeout_seconds=timeout_seconds)
            )
            if payload:
                parsed, z_avg = parse_py_gasbuddy_response(
                    payload,
                    station_directory=station_dir,
                    default_city=target_zip_map.get(z, "Long Beach"),
                    default_zip=z,
                    max_age_days=max_age_days,
                )
                quotes.extend(parsed)
                if trend_avg is None and z_avg is not None:
                    trend_avg = z_avg
                print(
                    f"  [gas:py-gasbuddy] zip={z} ok: parsed={len(parsed)} fresh quotes "
                    f"(stations_dir={len(station_dir)}, trend_avg={z_avg})"
                )
            else:
                msg = f"py-gasbuddy({z}) returned empty payload"
                logger.warning(msg)
                print(f"  [gas:py-gasbuddy] {msg}")
                errors.append(msg)
        except (CSRFTokenMissing, APIError, LibraryError, MissingSearchData) as exc:
            msg = _format_py_gasbuddy_error(z, exc)
            logger.warning(msg)
            print(f"  [gas:py-gasbuddy] {msg}")
            errors.append(msg)
            break
        except (asyncio.TimeoutError, TimeoutError) as exc:
            msg = f"py-gasbuddy({z}) timeout after {timeout_seconds}s"
            logger.warning(msg)
            print(f"  [gas:py-gasbuddy] {msg}")
            errors.append(msg)
            break
        except Exception as exc:
            msg = _format_py_gasbuddy_error(z, exc)
            logger.warning(msg)
            print(f"  [gas:py-gasbuddy] {msg}")
            errors.append(msg)
            break

    return quotes, trend_avg, errors


def _resolve_apify_token(config: Dict[str, Any]) -> Optional[str]:
    """Read optional APIFY_API_TOKEN from env or .env (off by default when absent)."""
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


def _extract_station_coords(item: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    """Extract (lat, lng) floats if present on an Apify/GasBuddy station object."""
    lat_raw = item.get("latitude") if item.get("latitude") is not None else item.get("lat")
    lng_raw = item.get("longitude") if item.get("longitude") is not None else item.get("lng")
    if (lat_raw is None or lng_raw is None) and isinstance(item.get("location"), dict):
        loc = item["location"]
        lat_raw = loc.get("latitude") if loc.get("latitude") is not None else loc.get("lat")
        lng_raw = loc.get("longitude") if loc.get("longitude") is not None else loc.get("lng")
    try:
        if lat_raw is not None and lng_raw is not None:
            lat = float(lat_raw)
            lng = float(lng_raw)
            if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0 and (lat != 0.0 or lng != 0.0):
                return lat, lng
    except (TypeError, ValueError):
        pass
    return None, None


def fetch_apify_fuelprices_quotes(
    zip_code: str,
    config: Dict[str, Any],
    *,
    default_city: str = "Long Beach",
    max_age_days: int = 3,
    anchor_zips: Optional[List[str]] = None,
    radius_miles: Optional[float] = None,
    home_lat: float = LONG_BEACH_HOME_LAT,
    home_lng: float = LONG_BEACH_HOME_LNG,
) -> Tuple[List[GasStationQuote], Optional[str]]:
    """Optional hook for Apify `johnvc/fuelprices` actor covering the 30-mile Gulf Coast corridor.

    Uses `johnvc/fuelprices`'s native multi-location `searches` array so all corridor anchor ZIPs
    (39560, 39503, 39520, 39532, 39564, 39567) are fetched in a single run, deduplicates by
    station ID, and applies a Haversine distance filter (<= 30 mi from Long Beach) when
    coordinates are returned.
    """
    token = _resolve_apify_token(config)
    if not token:
        return [], None

    gas_cfg = config.get("collectors", {}).get("gas", {})
    loc_cfg = config.get("location", {})
    max_radius = float(
        radius_miles
        if radius_miles is not None
        else (gas_cfg.get("radius_miles") or loc_cfg.get("radius_miles") or 30.0)
    )
    raw_anchors = (
        anchor_zips
        if anchor_zips is not None
        else (gas_cfg.get("apify_anchor_zips") or list(APIFY_CORRIDOR_ZIPS))
    )
    ordered_zips: List[str] = []
    for z in [str(zip_code), *[str(a) for a in raw_anchors]]:
        z_clean = z.strip()
        if z_clean and z_clean not in ordered_zips:
            ordered_zips.append(z_clean)
    if not ordered_zips:
        ordered_zips = list(APIFY_CORRIDOR_ZIPS)

    actor_url = (
        "https://api.apify.com/v2/acts/johnvc~fuelprices/run-sync-get-dataset-items"
        f"?token={token}"
    )
    actor_input: Dict[str, Any] = {
        "search": ordered_zips[0],
        "fuel": 1,
        "maxAge": max(0, int(max_age_days)),
        "allFuelGrades": True,
    }
    if len(ordered_zips) > 1:
        actor_input["searches"] = ordered_zips[1:]

    try:
        resp = requests.post(
            actor_url,
            json=actor_input,
            timeout=90,
        )
        if not (200 <= resp.status_code < 300):
            detail = re.sub(r"\s+", " ", (resp.text or "")).strip()[:240]
            return [], f"Apify fuelprices HTTP {resp.status_code}: {detail}"
        items = resp.json()
        if not isinstance(items, list):
            return [], "Apify fuelprices returned non-list payload"
    except (requests.RequestException, ValueError) as exc:
        return [], f"Apify fuelprices error: {exc}"

    def _parse_valid_price(val: Any) -> Optional[float]:
        if val is None or val == "":
            return None
        try:
            f = float(str(val).replace("$", "").strip())
        except (TypeError, ValueError):
            return None
        return round(f, 3) if 1.0 <= f <= 9.99 else None

    target_zip_map = _resolve_target_zip_map(config)
    for k_z, k_c in APIFY_CORRIDOR_CITY_MAP.items():
        target_zip_map.setdefault(k_z, k_c)

    # Deduplicate by (station_id or station+address, fuel_type) keeping the cheapest price
    dedup_quotes: Dict[Tuple[str, str], GasStationQuote] = {}

    def _record_quote(q: GasStationQuote) -> None:
        st_key = f"id:{q.station_id}" if q.station_id else f"{q.station.lower()}|{(q.address or q.zip_code).lower()}"
        dk = (st_key, q.fuel_type)
        prev = dedup_quotes.get(dk)
        if prev is None or q.price < prev.price:
            dedup_quotes[dk] = q

    for item in items:
        if not isinstance(item, dict):
            continue
        lat, lng = _extract_station_coords(item)
        dist_mi: Optional[float] = None
        if lat is not None and lng is not None:
            dist_mi = round(haversine_miles(home_lat, home_lng, lat, lng), 1)
            if dist_mi > max_radius:
                continue

        station = str(item.get("name") or item.get("station") or "Local Station").strip()
        address = str(item.get("address_line1") or item.get("address") or "").strip()
        search_loc = str(item.get("search_location") or "").strip()
        st_zip = str(
            item.get("address_postalCode")
            or item.get("zipcode")
            or item.get("zip")
            or (search_loc if re.fullmatch(r"\d{5}", search_loc) else zip_code)
        ).strip()
        city = str(
            item.get("address_locality")
            or item.get("city")
            or target_zip_map.get(st_zip)
            or default_city
        ).strip()
        station_id = str(item.get("id") or "").strip()
        station_url = str(
            item.get("url")
            or (f"https://www.gasbuddy.com/station/{station_id}" if station_id else f"https://www.gasbuddy.com/home?search={st_zip}")
        )
        last_updated = (
            item.get("last_updated")
            or item.get("price_credit_postedTime")
            or item.get("price_cash_postedTime")
            or item.get("postedTime")
            or item.get("updatedAt")
        )

        # 1. Native `johnvc/fuelprices` flat schema (allFuelGrades=True + price_credit/price_cash)
        found_native = False
        for fuel_type in ALL_FUEL_TYPES:
            credit_raw = item.get(f"{fuel_type}_credit")
            cash_raw = item.get(f"{fuel_type}_cash")
            ts = item.get(f"{fuel_type}_credit_postedTime") or item.get(f"{fuel_type}_cash_postedTime")
            if fuel_type == "regular":
                if credit_raw is None:
                    credit_raw = item.get("price_credit")
                if cash_raw is None:
                    cash_raw = item.get("price_cash")
                if not ts:
                    ts = item.get("price_credit_postedTime") or item.get("price_cash_postedTime")
            ts = ts or last_updated
            credit_p = _parse_valid_price(credit_raw)
            cash_p = _parse_valid_price(cash_raw)
            primary_p = credit_p if credit_p is not None else cash_p
            if primary_p is None:
                continue
            found_native = True
            if not is_fresh_gas_price(ts, max_age_days=max_age_days):
                continue
            _record_quote(
                GasStationQuote(
                    station=station,
                    address=address,
                    city=city.split(",")[0].strip(),
                    fuel_type=fuel_type,
                    price=primary_p,
                    zip_code=st_zip,
                    url=station_url,
                    cash_price=cash_p,
                    credit_price=credit_p,
                    last_updated=str(ts) if ts else None,
                    station_id=station_id,
                    distance_miles=dist_mi,
                )
            )
        if found_native:
            continue

        # 2. Legacy nested schema fallback (e.g., {"regular_gas": {"price": ...}})
        if not is_fresh_gas_price(last_updated, max_age_days=max_age_days):
            continue
        for key, fuel_type in PY_GASBUDDY_FUEL_MAP.items():
            val = item.get(key)
            if isinstance(val, dict):
                p_raw = val.get("price") or val.get("credit_price") or val.get("cash_price")
                c_raw = val.get("cash_price")
                ts = val.get("last_updated") or last_updated
                if not is_fresh_gas_price(ts, max_age_days=max_age_days):
                    continue
            else:
                p_raw = val
                c_raw = None
                ts = last_updated
            price = _parse_valid_price(p_raw)
            if price is None:
                continue
            cash_p = _parse_valid_price(c_raw)
            _record_quote(
                GasStationQuote(
                    station=station,
                    address=address,
                    city=city.split(",")[0].strip(),
                    fuel_type=fuel_type,
                    price=price,
                    zip_code=st_zip,
                    url=station_url,
                    cash_price=cash_p,
                    credit_price=price,
                    last_updated=str(ts) if ts else None,
                    station_id=station_id,
                    distance_miles=dist_mi,
                )
            )

    quotes = sorted(dedup_quotes.values(), key=lambda q: (q.fuel_type, q.price, q.station.lower()))
    return quotes, None


def parse_gasbuddy_html(
    html_text: str,
    fuel_type: str,
    default_city: str = "Long Beach",
    default_zip: str = "39560",
    source_url: str = "",
) -> List[GasStationQuote]:
    """Parse GasBuddy station quotes from embedded JSON, data blocks, or station cards."""
    quotes: List[GasStationQuote] = []

    stripped = html_text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            payload = json.loads(stripped)
            stations = payload.get("stations", []) if isinstance(payload, dict) else payload
            area_avg = payload.get("area_avg") if isinstance(payload, dict) else None
            payload_zip = str(payload.get("zip", default_zip)) if isinstance(payload, dict) else default_zip
            for st in stations:
                if str(st.get("fuel_type", fuel_type)).lower() != fuel_type.lower():
                    continue
                price = float(st["price"])
                if 1.0 <= price <= 9.99:
                    raw_city = str(st.get("city", default_city)).strip()
                    clean_city = raw_city.split(",")[0].strip() if "," in raw_city else raw_city
                    st_zip = str(st.get("zip") or st.get("zip_code") or payload_zip).strip()
                    quotes.append(
                        GasStationQuote(
                            station=str(st.get("station", "Unknown Station")).strip(),
                            address=str(st.get("address", "")).strip(),
                            city=clean_city,
                            fuel_type=fuel_type,
                            price=round(price, 3),
                            zip_code=st_zip,
                            area_avg=round(float(st.get("area_avg", area_avg)), 3)
                            if (st.get("area_avg") or area_avg)
                            else None,
                            url=str(st.get("url", source_url)),
                            cash_price=float(st["cash_price"]) if st.get("cash_price") else None,
                            credit_price=float(st.get("credit_price", price)),
                            last_updated=st.get("last_updated"),
                        )
                    )
            return sorted(quotes, key=lambda q: q.price)
        except (ValueError, KeyError, TypeError):
            pass

    apollo_matches = re.finditer(
        r'"name"\s*:\s*"([^"]{2,60})"[^\}]{0,400}?"address"\s*:\s*\{[^\}]{0,200}?"line1"\s*:\s*"([^"]{0,80})"'
        r'[^\}]{0,600}?"price"\s*:\s*(\d\.\d{2,3})',
        html_text,
        re.DOTALL,
    )
    for m in apollo_matches:
        price = float(m.group(3))
        if 1.50 <= price <= 8.50:
            quotes.append(
                GasStationQuote(
                    station=m.group(1).strip(),
                    address=m.group(2).strip(),
                    city=default_city,
                    fuel_type=fuel_type,
                    price=round(price, 3),
                    zip_code=default_zip,
                    url=source_url,
                )
            )

    if not quotes:
        card_re = re.compile(
            r'<div[^>]+class="[^"]*(?:station|GenericStationListItem)[^"]*"[^>]*>(.*?)</div>\s*</div>',
            re.IGNORECASE | re.DOTALL,
        )
        for card in card_re.finditer(html_text):
            block = strip_html(card.group(1))
            price_m = re.search(r"\$(\d\.\d{2,3})", block)
            if not price_m:
                continue
            price = float(price_m.group(1))
            if not (1.50 <= price <= 8.50):
                continue
            name = block.split("$")[0].strip()[:50] or "Local Station"
            quotes.append(
                GasStationQuote(
                    station=name,
                    address="",
                    city=default_city,
                    fuel_type=fuel_type,
                    price=round(price, 3),
                    zip_code=default_zip,
                    url=source_url,
                )
            )

    seen = set()
    unique: List[GasStationQuote] = []
    for q in sorted(quotes, key=lambda item: item.price):
        key = (q.station.lower(), q.address.lower(), q.zip_code, q.price)
        if key not in seen:
            seen.add(key)
            unique.append(q)
    return unique


def _resolve_target_zip_map(config: Dict[str, Any]) -> Dict[str, str]:
    loc = config.get("location", {})
    raw = loc.get("target_zips", {})
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    return {"39560": "Long Beach"}


def _quotes_from_atl_cache(
    atl_cache: Dict[str, Dict[str, Any]],
    fuel_type: str,
    default_zip: str,
) -> List[GasStationQuote]:
    cached_entries = get_cached_gas_entries(atl_cache, fuel_type=fuel_type, max_age_days=7)
    quotes: List[GasStationQuote] = []
    for entry in cached_entries:
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        pump_p = float(meta.get("pump_price") or entry.get("last_price") or 0.0)
        if pump_p <= 0:
            continue
        quotes.append(
            GasStationQuote(
                station=str(entry.get("store") or "Cached Station"),
                address=str(meta.get("address") or ""),
                city=str(meta.get("city") or "Gulf Coast"),
                fuel_type=fuel_type,
                price=round(pump_p, 3),
                zip_code=str(meta.get("zip") or default_zip),
                area_avg=float(meta["area_avg"]) if meta.get("area_avg") else None,
                url=str(meta.get("url") or ""),
                cash_price=float(meta["cash_price"]) if meta.get("cash_price") else None,
                credit_price=float(meta["credit_price"]) if meta.get("credit_price") else None,
                last_updated=str(meta.get("last_updated") or entry.get("last_seen") or ""),
                is_cached_fallback=True,
            )
        )
    return quotes


def collect_gas_prices(
    db: DealsDB,
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
    *,
    atl_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    atl_cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Collect lowest Regular/Midgrade/Premium/Diesel prices near 39560 vs area average."""
    gas_cfg = config.get("collectors", {}).get("gas", {})
    if not gas_cfg.get("enabled", True):
        return {"collector": "gas", "status": "disabled", "saved": 0}

    home_zip = str(
        gas_cfg.get("home_zip")
        or config.get("location", {}).get("home_zip")
        or gas_cfg.get("zip_code", "39560")
    )
    target_zip_map = _resolve_target_zip_map(config)
    py_gb_zips = [str(z) for z in (gas_cfg.get("py_gasbuddy_zips") or [home_zip, "39503"])]
    max_age_days = int(gas_cfg.get("max_price_age_days", 3))
    urls = gas_cfg.get("urls", {})
    errors: List[str] = []

    prior_cache = (
        atl_cache
        if atl_cache is not None
        else load_atl_cache(atl_cache_path or DEFAULT_ATL_CACHE_PATH)
    )

    # 1. Fetch area/state average (AAA MS)
    aaa_averages: Dict[str, float] = {}
    aaa_fixture = load_fixture_file(fixtures_dir, "aaa_ms_gas.html")
    if aaa_fixture is not None:
        aaa_averages = parse_aaa_state_averages(aaa_fixture)
    elif urls.get("aaa_state"):
        res = fetch_with_retry(urls["aaa_state"], config, logger=logger)
        if res.ok:
            aaa_averages = parse_aaa_state_averages(res.text)
        else:
            errors.append(f"AAA MS: {res.error}")

    # 2. Collect station quotes (fixtures OR py-gasbuddy -> optional Apify -> atl_cache fallback)
    quotes_by_fuel: Dict[str, List[GasStationQuote]] = {ft: [] for ft in ALL_FUEL_TYPES}
    used_fixtures = False
    gb_trend_avg: Optional[float] = None

    if fixtures_dir is not None:
        gb_fx = load_fixture_file(fixtures_dir, "py_gasbuddy_39560.json")
        if gb_fx is not None:
            used_fixtures = True
            try:
                parsed_gb, gb_trend_avg = parse_py_gasbuddy_response(
                    json.loads(gb_fx),
                    default_city=target_zip_map.get(home_zip, "Long Beach"),
                    default_zip=home_zip,
                    max_age_days=max_age_days,
                )
                for q in parsed_gb:
                    quotes_by_fuel.setdefault(q.fuel_type, []).append(q)
            except ValueError:
                errors.append("Invalid py_gasbuddy_39560.json fixture")

        for fuel_type, url_key, fx_name in (
            ("regular", "gasbuddy_regular", "gas_39560_regular.json"),
            ("diesel", "gasbuddy_diesel", "gas_39560_diesel.json"),
        ):
            raw_fx = load_fixture_file(fixtures_dir, fx_name)
            if raw_fx is not None:
                used_fixtures = True
                url_tpl = str(urls.get(url_key, ""))
                quotes_by_fuel[fuel_type].extend(
                    parse_gasbuddy_html(
                        raw_fx,
                        fuel_type=fuel_type,
                        default_city=target_zip_map.get(home_zip, "Long Beach"),
                        default_zip=home_zip,
                        source_url=url_tpl.replace("{zip}", home_zip),
                    )
                )

    if not used_fixtures:
        # Primary live source: py-gasbuddy price_lookup_service (39560 Long Beach / 39503 Gulfport)
        gb_quotes, gb_trend_avg, gb_errors = fetch_py_gasbuddy_quotes(
            py_gb_zips,
            target_zip_map=target_zip_map,
            limit=int(gas_cfg.get("py_gasbuddy_limit", 15)),
            max_age_days=max_age_days,
        )
        errors.extend(gb_errors)
        for q in gb_quotes:
            quotes_by_fuel.setdefault(q.fuel_type, []).append(q)

        # Optional Apify `johnvc/fuelprices` fallback ONLY when APIFY_API_TOKEN is set
        if not any(quotes_by_fuel.values()):
            apify_quotes, apify_err = fetch_apify_fuelprices_quotes(
                home_zip,
                config,
                default_city=target_zip_map.get(home_zip, "Long Beach"),
                max_age_days=max_age_days,
            )
            if apify_err:
                print(f"  [gas:apify] corridor={home_zip} (30mi) failed: {apify_err}")
                errors.append(apify_err)
            elif apify_quotes:
                uniq_st = len({q.station_id or (q.station, q.address, q.zip_code) for q in apify_quotes})
                print(
                    f"  [gas:apify] corridor=30mi ok: parsed={len(apify_quotes)} fresh quotes "
                    f"across {uniq_st} unique stations"
                )
            elif _resolve_apify_token(config):
                print(f"  [gas:apify] corridor=30mi returned 0 fresh station quotes")
            for q in apify_quotes:
                quotes_by_fuel.setdefault(q.fuel_type, []).append(q)

    saved = 0
    now = utc_now_iso()
    summary: Dict[str, Any] = {}
    used_cache_fallback = False
    station_rewards = gas_cfg.get("station_rewards", [])

    for fuel_type in ALL_FUEL_TYPES:
        quotes = list(quotes_by_fuel.get(fuel_type, []))

        # Fallback 1: previous day's cached gas entries from data/atl_cache.json
        if not quotes and not used_fixtures:
            cached_q = _quotes_from_atl_cache(prior_cache, fuel_type, home_zip)
            if cached_q:
                quotes = cached_q
                used_cache_fallback = True
                logger.info("Using %d cached %s gas quote(s) from atl_cache.json", len(cached_q), fuel_type)

        # Fallback 2: AAA Biloxi-Gulfport-Pascagoula metro / MS state average
        if not quotes:
            if fuel_type in aaa_averages and (fuel_type in ("regular", "diesel") or not used_fixtures):
                aaa_price = float(aaa_averages[fuel_type])
                is_metro = bool(aaa_averages.get("_metro"))
                label = "AAA Gulfport-Biloxi Avg" if is_metro else "AAA MS State Avg"
                inserted = db.record_price(
                    item_name=f"{fuel_type.title()} Fuel - {label}",
                    store=label,
                    brand=fuel_type,
                    category="fuel",
                    raw_price=aaa_price,
                    effective_price=aaa_price,
                    pack_size=1.0,
                    pack_unit="gal",
                    normalized_unit="gal",
                    unit_price=aaa_price,
                    observed_at=now,
                    source="gas",
                    url=urls.get("aaa_state", "https://gasprices.aaa.com/?state=MS"),
                    metadata={
                        "home_zip": home_zip,
                        "zip": "39503",
                        "fuel_type": fuel_type,
                        "city": "Gulfport-Biloxi",
                        "pump_price": aaa_price,
                        "net_price": aaa_price,
                        "reward_savings": 0.0,
                        "reward_note": "AAA metro avg" if is_metro else "AAA state avg",
                        "area_avg": aaa_price,
                        "delta_vs_avg": 0.0,
                        "is_fallback_avg": True,
                    },
                )
                if inserted:
                    saved += 1
                summary[fuel_type] = {
                    "station": label,
                    "city": "Gulfport-Biloxi",
                    "zip": "39503",
                    "pump_price": aaa_price,
                    "price": aaa_price,
                    "reward_note": "AAA metro avg" if is_metro else "AAA state avg",
                    "area_avg": aaa_price,
                    "savings_per_gal": 0.0,
                }
            continue

        # Deduplicate stations (keep lowest price per station_id or station+address)
        dedup_map: Dict[tuple[str, str], GasStationQuote] = {}
        for q in quotes:
            if q.zip_code in target_zip_map and (not q.city or q.city.lower() == "unknown"):
                q.city = target_zip_map[q.zip_code]
            k = (
                ("id", q.station_id)
                if q.station_id
                else (q.station.lower(), (q.address or q.zip_code).lower())
            )
            if k not in dedup_map or q.price < dedup_map[k].price:
                dedup_map[k] = q
        quotes = list(dedup_map.values())

        area_avg = (
            next((q.area_avg for q in quotes if q.area_avg), None)
            or (gb_trend_avg if fuel_type == "regular" else None)
            or aaa_averages.get(fuel_type)
            or round(sum(q.price for q in quotes) / len(quotes), 3)
        )

        for q in quotes:
            net_p, r_sav, r_note = compute_net_fuel_price(q.price, q.station, station_rewards)
            q.net_price = net_p
            q.reward_savings = r_sav
            if q.is_cached_fallback:
                q.reward_note = f"{r_note} (cached)".strip() if r_note else "cached fallback"
            else:
                q.reward_note = r_note

        ranked_quotes = sorted(
            quotes,
            key=lambda item: (item.net_price if item.net_price is not None else item.price, item.price),
        )

        for q in ranked_quotes[:6]:
            net_p = q.net_price if q.net_price is not None else q.price
            diff = round(net_p - area_avg, 3)
            st_city = q.city or target_zip_map.get(q.zip_code, "Gulf Coast")
            inserted = db.record_price(
                item_name=f"{fuel_type.title()} Fuel - {q.station} ({st_city} {q.zip_code})",
                store=q.station,
                brand=fuel_type,
                category="fuel",
                raw_price=q.price,
                effective_price=net_p,
                pack_size=1.0,
                pack_unit="gal",
                normalized_unit="gal",
                unit_price=net_p,
                observed_at=now,
                source="gas",
                url=q.url or f"https://www.gasbuddy.com/home?search={q.zip_code}",
                metadata={
                    "home_zip": home_zip,
                    "zip": q.zip_code,
                    "fuel_type": fuel_type,
                    "station_id": q.station_id,
                    "address": q.address,
                    "city": st_city,
                    "distance_miles": q.distance_miles,
                    "pump_price": q.price,
                    "cash_price": q.cash_price,
                    "credit_price": q.credit_price,
                    "last_updated": q.last_updated,
                    "net_price": net_p,
                    "reward_savings": q.reward_savings,
                    "reward_note": q.reward_note,
                    "area_avg": area_avg,
                    "delta_vs_avg": diff,
                    "is_cached_fallback": q.is_cached_fallback,
                },
            )
            if inserted:
                saved += 1

        lowest = ranked_quotes[0]
        lowest_net = lowest.net_price if lowest.net_price is not None else lowest.price
        summary[fuel_type] = {
            "station": lowest.station,
            "address": lowest.address,
            "city": lowest.city,
            "zip": lowest.zip_code,
            "pump_price": lowest.price,
            "cash_price": lowest.cash_price,
            "credit_price": lowest.credit_price,
            "last_updated": lowest.last_updated,
            "price": lowest_net,
            "reward_note": lowest.reward_note,
            "area_avg": area_avg,
            "savings_per_gal": round(area_avg - lowest_net, 3),
        }

    return {
        "collector": "gas",
        "status": "ok" if saved > 0 or not errors else "degraded",
        "saved": saved,
        "used_cache_fallback": used_cache_fallback,
        "summary": summary,
        "errors": errors,
    }
