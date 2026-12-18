"""Gas price collector for Long Beach / Gulfport, MS (39560).

Fetches public regular and diesel station prices near 39560 and compares the
lowest local stations against the local area / Mississippi state average.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from collectors.common import fetch_with_retry, load_fixture_file, strip_html
from db import DealsDB, utc_now_iso

logger = logging.getLogger("gulf_coast_deals.collectors.gas")


@dataclass
class GasStationQuote:
    station: str
    address: str
    city: str
    fuel_type: str  # "regular" or "diesel"
    price: float
    zip_code: str = "39560"
    area_avg: Optional[float] = None
    url: str = ""
    net_price: Optional[float] = None
    reward_note: str = ""
    reward_savings: float = 0.0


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
    """Parse AAA MS Biloxi-Gulfport-Pascagoula metro (or state) regular & diesel averages."""
    averages: Dict[str, float] = {}
    text = strip_html(html_text)

    # 1. Prefer Biloxi-Gulfport-Pascagoula metro section if present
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
            averages["diesel"] = round(float(m.group(4)), 3)
            if metro_idx != -1 and snippet is search_slices[0]:
                averages["_metro"] = 1.0
            return averages

    # Fallback labeled regexes
    m_reg = re.search(r"Regular[^$]{0,30}\$(\d\.\d{2,4})", text, re.IGNORECASE)
    m_dsl = re.search(r"Diesel[^$]{0,30}\$(\d\.\d{2,4})", text, re.IGNORECASE)
    if m_reg:
        averages["regular"] = round(float(m_reg.group(1)), 3)
    if m_dsl:
        averages["diesel"] = round(float(m_dsl.group(1)), 3)
    return averages


def parse_gasbuddy_html(
    html_text: str,
    fuel_type: str,
    default_city: str = "Long Beach",
    default_zip: str = "39560",
    source_url: str = "",
) -> List[GasStationQuote]:
    """Parse GasBuddy station quotes from embedded JSON, data blocks, or station cards."""
    quotes: List[GasStationQuote] = []

    # Strategy 1: JSON payload (e.g., __NEXT_DATA__ or fixture JSON)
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
                        )
                    )
            return sorted(quotes, key=lambda q: q.price)
        except (ValueError, KeyError, TypeError):
            pass

    # Strategy 2: Embedded GasBuddy Apollo/JSON objects inside HTML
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

    # Strategy 3: Generic station-card HTML blocks (data-station / station-card classes)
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

    # Deduplicate by (station, address, zip_code, price)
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


def collect_gas_prices(
    db: DealsDB,
    config: Dict[str, Any],
    fixtures_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Collect lowest regular & diesel prices near 39560 vs local area average."""
    gas_cfg = config.get("collectors", {}).get("gas", {})
    if not gas_cfg.get("enabled", True):
        return {"collector": "gas", "status": "disabled", "saved": 0}

    home_zip = str(
        gas_cfg.get("home_zip")
        or config.get("location", {}).get("home_zip")
        or gas_cfg.get("zip_code", "39560")
    )
    target_zip_map = _resolve_target_zip_map(config)
    poll_zips = [str(z) for z in (gas_cfg.get("poll_zips") or [home_zip])]
    urls = gas_cfg.get("urls", {})
    errors: List[str] = []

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

    saved = 0
    now = utc_now_iso()
    summary: Dict[str, Any] = {}

    for fuel_type, url_key, fx_name in (
        ("regular", "gasbuddy_regular", "gas_39560_regular.json"),
        ("diesel", "gasbuddy_diesel", "gas_39560_diesel.json"),
    ):
        url_tpl = str(urls.get(url_key, ""))
        quotes: List[GasStationQuote] = []

        raw_fixture = load_fixture_file(fixtures_dir, fx_name)
        if raw_fixture is not None:
            quotes.extend(
                parse_gasbuddy_html(
                    raw_fixture,
                    fuel_type=fuel_type,
                    default_city=target_zip_map.get(home_zip, "Long Beach"),
                    default_zip=home_zip,
                    source_url=url_tpl.replace("{zip}", home_zip),
                )
            )
        elif url_tpl:
            for z in poll_zips:
                z_url = url_tpl.replace("{zip}", z) if "{zip}" in url_tpl else url_tpl
                res = fetch_with_retry(z_url, config, logger=logger)
                if res.ok:
                    quotes.extend(
                        parse_gasbuddy_html(
                            res.text,
                            fuel_type=fuel_type,
                            default_city=target_zip_map.get(z, "Long Beach"),
                            default_zip=z,
                            source_url=z_url,
                        )
                    )
                else:
                    errors.append(f"GasBuddy {fuel_type}({z}): {res.error}")
                    if res.status_code in (401, 403) or (res.error and "ConnectionError" in res.error):
                        break

        if not quotes:
            # Fallback to AAA Biloxi-Gulfport-Pascagoula metro (or MS state) average so [GAS] is never empty live
            if fuel_type in aaa_averages:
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
            else:
                logger.info("No %s gas quotes parsed across Gulf Coast ZIPs", fuel_type)
            continue

        # Deduplicate stations across polled Gulf Coast ZIPs (keep lowest price per station+address)
        dedup_map: Dict[tuple[str, str], GasStationQuote] = {}
        for q in quotes:
            if q.zip_code in target_zip_map and (not q.city or q.city.lower() == "unknown"):
                q.city = target_zip_map[q.zip_code]
            k = (q.station.lower(), (q.address or q.zip_code).lower())
            if k not in dedup_map or q.price < dedup_map[k].price:
                dedup_map[k] = q
        quotes = list(dedup_map.values())

        # Area average: prefer station-provided area_avg, then AAA average, then sample mean
        area_avg = (
            next((q.area_avg for q in quotes if q.area_avg), None)
            or aaa_averages.get(fuel_type)
            or round(sum(q.price for q in quotes) / len(quotes), 3)
        )

        station_rewards = gas_cfg.get("station_rewards", [])
        for q in quotes:
            net_p, r_sav, r_note = compute_net_fuel_price(q.price, q.station, station_rewards)
            q.net_price = net_p
            q.reward_savings = r_sav
            q.reward_note = r_note

        # Rank stations by NET $/gal after rewards
        ranked_quotes = sorted(quotes, key=lambda item: (item.net_price if item.net_price is not None else item.price, item.price))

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
                url=q.url or url_tpl.replace("{zip}", q.zip_code),
                metadata={
                    "home_zip": home_zip,
                    "zip": q.zip_code,
                    "fuel_type": fuel_type,
                    "address": q.address,
                    "city": st_city,
                    "pump_price": q.price,
                    "net_price": net_p,
                    "reward_savings": q.reward_savings,
                    "reward_note": q.reward_note,
                    "area_avg": area_avg,
                    "delta_vs_avg": diff,
                },
            )
            if inserted:
                saved += 1

        lowest = ranked_quotes[0]
        lowest_net = lowest.net_price if lowest.net_price is not None else lowest.price
        summary[fuel_type] = {
            "station": lowest.station,
            "city": lowest.city,
            "zip": lowest.zip_code,
            "pump_price": lowest.price,
            "price": lowest_net,
            "reward_note": lowest.reward_note,
            "area_avg": area_avg,
            "savings_per_gal": round(area_avg - lowest_net, 3),
        }

    return {
        "collector": "gas",
        "status": "ok" if saved > 0 or not errors else "degraded",
        "saved": saved,
        "summary": summary,
        "errors": errors,
    }
