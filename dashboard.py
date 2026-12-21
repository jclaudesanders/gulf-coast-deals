"""Self-contained, mobile-friendly PWA HTML dashboard generator for Gulf Coast Deals.

Writes inline CSS + minimal vanilla JS (zero external dependencies) to:
  1. ~/Library/Mobile Documents/com~apple~CloudDocs/GulfCoastDeals/index.html
  2. ~/gulf_coast_deals/data/index.html (local fallback copy)
  3. manifest.json alongside public index.html for iOS/Android Add to Home Screen
"""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from classifier import ALLOWED_CATEGORY_SET, heuristic_classify_item, load_category_cache, make_category_key
from collectors.azure import get_azure_drop_fee_pct
from collectors.common import (
    CST_TZ,
    build_store_search_url,
    clean_description,
    is_aggregator_url,
    is_date_expired_cst,
    is_expired_text_or_url,
    is_flipp_or_wishabi_url,
    is_generic_azure_homepage,
    is_meat_deal,
    resolve_deal_url,
    url_matches_store_domain,
)
from db import DealsDB, PROJECT_ROOT

logger = logging.getLogger("gulf_coast_deals.dashboard")

DEFAULT_ICLOUD_DIR = (
    Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "GulfCoastDeals"
)
DEFAULT_ICLOUD_DASHBOARD = DEFAULT_ICLOUD_DIR / "index.html"
DEFAULT_ICLOUD_PRIVATE = DEFAULT_ICLOUD_DIR / "private.html"
DEFAULT_LOCAL_DASHBOARD = PROJECT_ROOT / "data" / "index.html"
DEFAULT_LOCAL_PRIVATE = PROJECT_ROOT / "data" / "private.html"

_FLIPP_API_FLYER_RE = re.compile(
    r"^https?://backflipp\.wishabi\.com/flipp/flyers/(\d+)",
    re.IGNORECASE,
)
_HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+", re.IGNORECASE)

_MEAT_RE = re.compile(
    r"\b(?:beef|ground beef|steak|ribeye|sirloin|roast|chuck roast|pork|pork chop|boston butt|"
    r"ribs|bacon|sausage|ham|chicken|breast|thigh|drumstick|wing|rotisserie|turkey|shrimp|catfish|salmon|fish|meat)\b",
    re.IGNORECASE,
)
_TOOLS_RE = re.compile(
    r"\b(?:tool|drill|driver|wrench|socket|ratchet|floor jack|jack stand|saw|grinder|compressor|"
    r"toolbox|multimeter|impact|battery kit|dewalt|milwaukee|makita|craftsman|bauer|hercules|icon|daytona|quinn|pittsburgh)\b",
    re.IGNORECASE,
)
_AUTO_RE = re.compile(
    r"\b(?:motor oil|synthetic oil|5w-30|0w-20|5w-20|10w-30|oil filter|coolant|antifreeze|wiper|car battery|agm battery|"
    r"mobil 1|pennzoil|valvoline|brake pad|spark plug|auto-rebate-stack)\b",
    re.IGNORECASE,
)

# Clean inline SVG icon for PWA manifest & Apple touch icon
_PWA_SVG_ICON = (
    "data:image/svg+xml,"
    "%3Csvg%20xmlns%3D%27http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%27%20viewBox%3D%270%200%20512%20512%27%3E"
    "%3Crect%20width%3D%27512%27%20height%3D%27512%27%20rx%3D%27112%27%20fill%3D%27%230f172a%27%2F%3E"
    "%3Ccircle%20cx%3D%27256%27%20cy%3D%27256%27%20r%3D%27172%27%20fill%3D%27%2338bdf8%27%20opacity%3D%270.18%27%2F%3E"
    "%3Ctext%20x%3D%27256%27%20y%3D%27316%27%20font-family%3D%27system-ui%2Csans-serif%27%20font-size%3D%27210%27"
    "%20font-weight%3D%27800%27%20fill%3D%27%2338bdf8%27%20text-anchor%3D%27middle%27%3EGC%3C%2Ftext%3E"
    "%3C%2Fsvg%3E"
)


SW_CACHE_VERSION = "gcd-pwa-v1"


def build_service_worker_js(cache_version: str = SW_CACHE_VERSION) -> str:
    """Build a compact network-first Service Worker for offline in-store PWA access."""
    return f"""// Gulf Coast Deals Offline Service Worker ({cache_version})
const CACHE_NAME = {json.dumps(cache_version)};
const CORE_ASSETS = ["./", "./index.html", "./manifest.json", "./summary.json"];

self.addEventListener("install", (event) => {{
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(CORE_ASSETS).catch(() => {{}}))
      .then(() => self.skipWaiting())
  );
}});

self.addEventListener("activate", (event) => {{
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
}});

async function notifyOfflineCache() {{
  try {{
    const allClients = await self.clients.matchAll({{ type: "window", includeUncontrolled: true }});
    for (const c of allClients) {{
      c.postMessage({{ type: "GCD_OFFLINE_CACHE", cache: CACHE_NAME }});
    }}
  }} catch (e) {{}}
}}

self.addEventListener("fetch", (event) => {{
  const req = event.request;
  if (!req || req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  const isCore =
    req.mode === "navigate" ||
    url.pathname.endsWith("/") ||
    /\\/(index\\.html|summary\\.json|manifest\\.json|icon[^/]*\\.(?:png|svg|ico))$/i.test(url.pathname);
  if (!isCore) return;

  event.respondWith(
    fetch(req)
      .then((networkResp) => {{
        if (networkResp && networkResp.ok) {{
          const copy = networkResp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {{}});
        }}
        return networkResp;
      }})
      .catch(async () => {{
        const cache = await caches.open(CACHE_NAME);
        const cached = (await cache.match(req)) || (req.mode === "navigate" ? await cache.match("./index.html") : null);
        if (cached) {{
          notifyOfflineCache();
          const headers = new Headers(cached.headers);
          headers.set("X-GCD-Offline-Cache", "1");
          return new Response(cached.body, {{
            status: cached.status,
            statusText: cached.statusText,
            headers,
          }});
        }}
        return new Response("Offline — no cached copy available yet.", {{ status: 503, headers: {{ "Content-Type": "text/plain" }} }});
      }})
  );
}});
"""


def _parse_date_only(raw_val: Optional[str]) -> Optional[date]:
    if not raw_val:
        return None
    s = str(raw_val).strip()
    if not s:
        return None
    # Fast ISO prefix YYYY-MM-DD
    iso_m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if iso_m:
        try:
            return date(int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3)))
        except ValueError:
            return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s[:20], fmt).date()
        except ValueError:
            continue
    return None


def format_expiry_badge(
    expires_at: Optional[str],
    *,
    today_cst: Optional[date] = None,
) -> Tuple[str, str]:
    """Return (label, css_class) for deals ending within 6 days (CST), else ('', '')."""
    exp_date = _parse_date_only(expires_at)
    if exp_date is None:
        return "", ""
    ref = today_cst or datetime.now(CST_TZ).date()
    delta = (exp_date - ref).days
    if delta < 0 or delta > 6:
        return "", ""
    if delta == 0:
        return "Ends Today", "badge-exp-urgent"
    if delta == 1:
        return "Ends Tomorrow", "badge-exp-soon"
    return f"Ends {exp_date.strftime('%a')}", "badge-exp-week"


def build_rollover_banners_html(
    config: Dict[str, Any],
    *,
    today_cst: Optional[date] = None,
) -> str:
    """Build compact Friday/Saturday DG $5/$25 reminder & Azure <=3d cutoff countdown banners."""
    ref = today_cst or datetime.now(CST_TZ).date()
    banners: List[str] = []

    # Dollar General Saturday $5 off $25 reminder on Fridays (4) & Saturdays (5)
    if ref.weekday() == 4:
        banners.append(
            '<div class="rollover-banner banner-dg">'
            '<strong>🟡 Dollar General $5 off $25 Tomorrow (Sat):</strong> '
            'Clip the digital coupon in the DG app to stack with weekly pantry &amp; auto deals.'
            '</div>'
        )
    elif ref.weekday() == 5:
        banners.append(
            '<div class="rollover-banner banner-dg">'
            '<strong>🟡 Today Only (Sat): Dollar General $5 off $25</strong> '
            'digital coupon is active — stack with weekly ad loss-leaders!'
            '</div>'
        )

    # Azure Standard drop-cutoff countdown whenever within 3 days
    cutoff_raw = str(config.get("stores", {}).get("azure_drop_cutoff_date") or "").strip()
    cutoff_d = _parse_date_only(cutoff_raw)
    if cutoff_d is not None:
        delta = (cutoff_d - ref).days
        if 0 <= delta <= 3:
            if delta == 0:
                msg = f"<strong>🌾 Azure Standard Drop Cutoff is TODAY ({_esc(cutoff_raw)}):</strong> Finalize your bulk basket before cutoff!"
            elif delta == 1:
                msg = f"<strong>🌾 Azure Standard Drop Cutoff is TOMORROW ({_esc(cutoff_raw)}):</strong> Review Azure vs. Local winners today."
            else:
                msg = f"<strong>🌾 Azure Standard Drop Cutoff in {delta} days ({_esc(cutoff_raw)}):</strong> Check bulk savings before cutoff."
            banners.append(f'<div class="rollover-banner banner-azure">{msg}</div>')

    if not banners:
        return ""
    return '<div class="rollover-banners">' + "".join(banners) + "</div>"


def build_public_summary_json(
    db: DealsDB,
    config: Dict[str, Any],
) -> Dict[str, Any]:
    """Build a compact (~2 KB) public summary JSON for Siri Shortcuts & iOS widgets.

    Strictly public data only: net regular/diesel gas, top 3 deals with clean
    titles & direct retailer URLs, Azure drop cutoff, and total deal count.
    """
    loc = config.get("location", {})
    home_zip = str(loc.get("home_zip") or "39560")
    cutoff_date = str(config.get("stores", {}).get("azure_drop_cutoff_date") or "")
    updated_cst = datetime.now(CST_TZ).strftime("%Y-%m-%d %I:%M %p %Z")

    # Best net regular & diesel gas
    gas_rows = db.conn.execute(
        """
        SELECT store, brand, raw_price, unit_price, metadata_json
        FROM price_history
        WHERE source = 'gas'
        ORDER BY observed_at DESC, unit_price ASC
        """
    ).fetchall()
    gas_summary: Dict[str, Dict[str, Any]] = {}
    for r in gas_rows:
        ft = str(r["brand"] or "regular").lower()
        if ft not in ("regular", "diesel"):
            continue
        if ft not in gas_summary or float(r["unit_price"]) < gas_summary[ft]["net_price"]:
            meta = json.loads(r["metadata_json"] or "{}")
            gas_summary[ft] = {
                "net_price": round(float(r["unit_price"]), 3),
                "pump_price": round(float(meta.get("pump_price", r["raw_price"])), 3),
                "station": str(r["store"]),
                "city": str(meta.get("city") or ""),
                "zip": str(meta.get("zip") or home_zip),
                "reward_note": str(meta.get("reward_note") or ""),
            }

    # Active non-expired public deals
    raw_deals = db.conn.execute(
        """
        SELECT store, title, price, discount_pct, expires_at, url
        FROM deals_found
        WHERE tags_json NOT LIKE '%suppressed-fake-discount%'
        ORDER BY COALESCE(discount_pct, 0) DESC, score DESC, found_at DESC
        LIMIT 400
        """
    ).fetchall()
    valid_deals: List[Dict[str, Any]] = []
    seen_keys = set()
    for r in raw_deals:
        if is_expired_url(r["url"]) or is_date_expired_cst(r["expires_at"]) or is_expired_text_or_url(r["title"], r["url"]):
            continue
        store = str(r["store"] or "")
        clean_t = clean_description(str(r["title"] or ""), store=store, max_len=95)
        clean_t = re.sub(
            r"\s+\$\d+(?:\.\d{2})?/[a-z_]+\s+vs\s+\$\d+(?:\.\d{2})?/[a-z_]+\s+.*baseline\s*$",
            "",
            clean_t,
            flags=re.IGNORECASE,
        ).strip() or clean_t
        dkey = (store.lower(), " ".join(clean_t.lower().split()))
        if dkey in seen_keys:
            continue
        seen_keys.add(dkey)
        valid_deals.append(
            {
                "title": clean_t,
                "store": store,
                "price": round(float(r["price"]), 2) if r["price"] is not None else None,
                "discount_pct": round(float(r["discount_pct"]), 1) if r["discount_pct"] is not None else None,
                "url": resolve_deal_url(store, clean_t, r["url"]),
            }
        )

    return {
        "updated_at_cst": updated_cst,
        "gas": gas_summary,
        "top_deals": valid_deals[:3],
        "azure_cutoff": cutoff_date,
        "total_deals": len(valid_deals),
    }


def build_pwa_manifest() -> Dict[str, Any]:
    """Return a clean Web App Manifest dict for GitHub Pages PWA installation."""
    return {
        "name": "Gulf Coast Deals",
        "short_name": "Gulf Coast Deals",
        "description": "MS Gulf Coast local grocery flyers, net gas prices, coupons, and clearance alerts.",
        "start_url": "./index.html",
        "scope": "./",
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
        "orientation": "portrait-primary",
        "icons": [
            {
                "src": _PWA_SVG_ICON,
                "sizes": "192x192 512x512",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
    }


def is_expired_url(raw_url: Any) -> bool:
    """Return True if a URL path clearly points to an expired promo (e.g. /expired/)."""
    if not raw_url:
        return False
    return "/expired/" in str(raw_url).lower()


def sanitize_url(raw_url: Any, *, store: Optional[str] = None) -> str:
    """Return a clean official retailer http(s) URL or '' if invalid/aggregator/off-domain/expired.

    - Extracts URLs from dicts, JSON strings, or backslash-escaped strings.
    - Rejects deal aggregators/forums (slickdeals.net, flipp.com, wishabi.com, dealnews.com, etc.).
    - When `store` is supplied, enforces STORE_DOMAINS[store] allowlist strictly.
    - Rejects /expired/, bare Azure homepage, and non-http(s) schemes (javascript:, data:, file:).
    """
    if raw_url is None:
        return ""

    candidate: Any = raw_url
    if isinstance(candidate, dict):
        candidate = candidate.get("url") or candidate.get("href") or candidate.get("link") or ""

    text = str(candidate).strip()
    if not text:
        return ""

    if text[0] in ("{", "[", '"'):
        try:
            decoded = json.loads(text)
            if isinstance(decoded, dict):
                text = str(decoded.get("url") or decoded.get("href") or decoded.get("link") or "").strip()
            elif isinstance(decoded, list) and decoded:
                text = str(decoded[0]).strip()
            elif isinstance(decoded, str):
                text = decoded.strip()
        except ValueError:
            pass

    text = text.replace(r"\/", "/").strip().strip('"').strip("'")

    if not text.lower().startswith(("http://", "https://")):
        m_http = _HTTP_URL_RE.search(text)
        if not m_http:
            return ""
        text = m_http.group(0).rstrip(".,);]}")

    if (
        is_expired_url(text)
        or is_flipp_or_wishabi_url(text)
        or is_aggregator_url(text)
        or is_generic_azure_homepage(text)
    ):
        return ""

    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    if not parsed.netloc or "." not in parsed.netloc or any(ch.isspace() for ch in text):
        return ""
    if store and not url_matches_store_domain(text, store):
        return ""
    return text


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def classify_deal_quick_categories(
    store: str,
    category: str,
    title: str,
    tags: List[str],
    *,
    llm_category: Optional[str] = None,
) -> List[str]:
    """Return quick-filter category slugs across all semantic categories plus penny/today overlays.

    Prefers the dynamic LLM/cached category (`llm_category`) when available,
    falling back seamlessly to `heuristic_classify_item()`.
    """
    cats: List[str] = []
    tags_low = {str(t).lower() for t in tags}
    combined = f"{store} {category} {title} {' '.join(tags)}"

    resolved_llm = str(llm_category or "").strip().lower()
    if resolved_llm in ALLOWED_CATEGORY_SET:
        primary = resolved_llm
    else:
        primary = heuristic_classify_item(store, title, existing_category=category, tags=tags)

    if primary in (
        "meat",
        "pantry",
        "dairy_produce",
        "household",
        "tools",
        "auto",
        "grill_outdoor",
        "gas",
    ):
        cats.append(primary)

    if (
        any(
            t in tags_low
            for t in (
                "hd-penny-out(.01)",
                "hd-final-markdown(.03)",
                "hd-final-markdown(.04)",
                "hd-mid-clearance(.06)",
                "penny",
                "high-signal-clearance",
            )
        )
        or re.search(r"\bpenny\b|\.\s*0[1346]\b", combined, re.IGNORECASE)
    ):
        cats.append("penny")
    if "today-only" in tags_low or "[today only]" in title.lower():
        cats.append("today")
    return cats


def render_dashboard_html(
    db: DealsDB,
    config: Dict[str, Any],
    flyers_footer: str = "",
    *,
    public: bool = False,
    today_cst: Optional[date] = None,
) -> str:
    """Render a self-contained mobile PWA HTML dashboard from deals.db.

    When `public=True`, omits personal receipt history, purchase counts, and
    the Staple Baselines section so it is safe to publish on GitHub Pages.
    """
    loc = config.get("location", {})
    home_zip = loc.get("home_zip", "39560")
    loc_name = loc.get("name", "MS Gulf Coast (25-30 mi radius)")
    drop_fee_pct = get_azure_drop_fee_pct(config) * 100.0
    cutoff_date = str(config.get("stores", {}).get("azure_drop_cutoff_date") or "")
    win = db.get_tracking_window_info(config)
    generated_at = datetime.now().astimezone().strftime("%b %d, %Y %I:%M %p %Z")

    # 1. Gas (Net) — Regular, Midgrade, Premium, Diesel
    gas_rows = db.conn.execute(
        """
        SELECT store, brand, raw_price, unit_price, metadata_json
        FROM price_history
        WHERE source = 'gas'
        ORDER BY observed_at DESC, unit_price ASC
        """
    ).fetchall()
    best_gas: Dict[str, Dict[str, Any]] = {}
    for r in gas_rows:
        ft = str(r["brand"] or "regular").lower()
        if ft not in best_gas or float(r["unit_price"]) < best_gas[ft]["net"]:
            meta = json.loads(r["metadata_json"] or "{}")
            best_gas[ft] = {
                "fuel": ft.title(),
                "store": str(r["store"]),
                "net": float(r["unit_price"]),
                "pump": float(meta.get("pump_price", r["raw_price"])),
                "cash": float(meta["cash_price"]) if meta.get("cash_price") else None,
                "credit": float(meta["credit_price"]) if meta.get("credit_price") else None,
                "address": str(meta.get("address") or ""),
                "avg": float(meta.get("area_avg") or 0.0),
                "city": str(meta.get("city") or ""),
                "zip": str(meta.get("zip") or home_zip),
                "distance_miles": float(meta["distance_miles"]) if meta.get("distance_miles") is not None else None,
                "note": str(meta.get("reward_note") or ""),
                "last_updated": str(meta.get("last_updated") or "")[:16],
            }

    # 2. Azure vs. Local
    azure_rows = db.conn.execute(
        """
        SELECT s.canonical_name, cm.local_store, cm.local_unit_price,
               cm.compare_item, cm.compare_effective_price, cm.compare_unit_price,
               cm.unit, cm.savings_pct, cm.winner
        FROM comparable_matches cm
        JOIN staples s ON s.id = cm.staple_id
        WHERE cm.compare_store = 'Azure Standard'
        ORDER BY cm.savings_pct DESC
        """
    ).fetchall()

    # 3. All Active Coupons (excluding /expired/ URLs)
    raw_coupon_rows = db.conn.execute(
        """
        SELECT store, code, discount_summary, min_spend, expires_at, source_url
        FROM coupons
        WHERE expires_at IS NULL OR TRIM(expires_at) = '' OR substr(expires_at, 1, 10) >= date('now')
        ORDER BY
            CASE WHEN expires_at IS NULL OR TRIM(expires_at) = '' THEN 1 ELSE 0 END ASC,
            substr(expires_at, 1, 10) ASC,
            store ASC
        """
    ).fetchall()
    coupon_rows = [r for r in raw_coupon_rows if not is_expired_url(r["source_url"])]

    # 4. All Deals (excluding suppressed fake discounts & /expired/ URLs)
    raw_deal_rows = db.conn.execute(
        """
        SELECT id, source, store, category, title, price, regular_price,
               discount_pct, unit_price, unit, coupon_code, expires_at,
               is_itc, is_big_deal, is_watchlist, score, tags_json, url, found_at, raw_json
        FROM deals_found
        WHERE tags_json NOT LIKE '%suppressed-fake-discount%'
        ORDER BY COALESCE(discount_pct, 0) DESC, score DESC, found_at DESC
        LIMIT 400
        """
    ).fetchall()
    deal_rows: List[Any] = []
    seen_deal_keys = set()
    for r in raw_deal_rows:
        if today_cst is not None:
            exp_d = _parse_date_only(r["expires_at"])
            is_exp = exp_d is not None and exp_d < today_cst
        else:
            is_exp = is_date_expired_cst(r["expires_at"])
        if is_expired_url(r["url"]) or is_exp or is_expired_text_or_url(r["title"], r["url"]):
            continue
        clean_t = clean_description(str(r["title"] or ""), store=str(r["store"] or ""))
        dkey = (str(r["store"]).strip().lower(), " ".join(clean_t.lower().split()))
        if dkey in seen_deal_keys:
            continue
        seen_deal_keys.add(dkey)
        deal_rows.append(r)

    # 5. Staple Baselines (strictly private — omitted from public GitHub Pages HTML)
    staple_rows = (
        []
        if public
        else db.conn.execute(
            """
            SELECT canonical_name, category, unit, baseline_unit_price,
                   target_price, purchase_count, last_purchased
            FROM staples
            WHERE baseline_unit_price IS NOT NULL
            ORDER BY purchase_count DESC, canonical_name ASC
            """
        ).fetchall()
    )

    # Collect unique stores for filter chips
    store_counts: Dict[str, int] = {}
    for r in deal_rows:
        st = str(r["store"])
        store_counts[st] = store_counts.get(st, 0) + 1
    for r in coupon_rows:
        st = str(r["store"])
        store_counts[st] = store_counts.get(st, 0) + 1
    top_stores = [st for st, _ in sorted(store_counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    # Build Gas cards (Regular, Midgrade, Premium, Diesel)
    gas_cards_html: List[str] = []
    for ft in ("regular", "midgrade", "premium", "diesel"):
        g = best_gas.get(ft)
        if not g:
            continue
        city_zip = f"{g['city']} {g['zip']}".strip()
        dist_s = f"{g['distance_miles']:.1f} mi" if g.get("distance_miles") is not None else ""
        pay_parts: List[str] = []
        if g["cash"] is not None:
            pay_parts.append(f"Cash ${g['cash']:.2f}")
        if g["credit"] is not None and g["credit"] != g["cash"]:
            pay_parts.append(f"Credit ${g['credit']:.2f}")
        sub_parts = [
            p
            for p in (
                g["address"],
                dist_s,
                " / ".join(pay_parts),
                f"Pump ${g['pump']:.2f}" if g["pump"] > g["net"] else "",
                g["note"],
                f"Avg ${g['avg']:.2f}" if g["avg"] else "",
                f"Upd {g['last_updated'].replace('T', ' ')}" if g["last_updated"] else "",
            )
            if p
        ]
        city_pill = f' <span class="gas-loc">{_esc(city_zip)}</span>' if city_zip else ""
        gas_cards_html.append(
            f'<div class="gas-card">'
            f'<div class="gas-label">{_esc(g["fuel"])}</div>'
            f'<div class="gas-price">${g["net"]:.2f}<span class="unit">/gal</span></div>'
            f'<div class="gas-store">{_esc(g["store"])}{city_pill}</div>'
            f'<div class="muted">{_esc(" · ".join(sub_parts))}</div>'
            f'</div>'
        )
    if not gas_cards_html:
        gas_cards_html.append('<div class="empty">No gas quotes recorded yet.</div>')

    # Build Azure cards
    azure_items_html: List[str] = []
    for r in azure_rows:
        u = str(r["unit"])
        spct = float(r["savings_pct"])
        is_az = r["winner"] == "Azure Standard"
        badge_cls = "badge-win" if is_az else "badge-local"
        sign = "-" if spct >= 0 else "+"
        az_url = resolve_deal_url("Azure Standard", str(r["compare_item"]))
        az_item_link = (
            f'<a class="deal-link" href="{html.escape(az_url, quote=True)}" target="_blank" rel="noopener noreferrer">{_esc(r["compare_item"])}</a>'
            if az_url
            else _esc(r["compare_item"])
        )
        azure_items_html.append(
            f'<div class="card azure-card filterable" data-store="Azure Standard" data-cats="" '
            f'data-title="{_esc(r["compare_item"])}" data-unit-price="{float(r["compare_unit_price"]):.4f}" '
            f'data-unit="{_esc(u)}" data-url="{html.escape(az_url, quote=True)}" '
            f'data-text="{_esc((r["canonical_name"] + " " + r["compare_item"] + " " + r["local_store"]).lower())}">'
            f'<div class="row-top"><span class="item-title">{_esc(r["canonical_name"].title())}</span>'
            f'<span class="badge {badge_cls}">{sign}{abs(spct):.0f}% → {_esc("AZURE" if is_az else r["local_store"].upper())}</span></div>'
            f'<div class="muted">{az_item_link} · Eff ${float(r["compare_effective_price"]):.2f}</div>'
            f'<div class="price-line"><strong>Azure ${float(r["compare_unit_price"]):.2f}/{_esc(u)}</strong> vs {_esc(r["local_store"])} ${float(r["local_unit_price"]):.2f}/{_esc(u)}</div>'
            f'</div>'
        )
    if not azure_items_html:
        azure_items_html.append('<div class="empty">Import receipts and run pipeline to compare Azure (+8.5% fee) vs. local baselines.</div>')

    # Build Coupon cards
    coupon_items_html: List[str] = []
    for r in coupon_rows:
        store = str(r["store"])
        code = str(r["code"])
        min_s = f" · Min ${float(r['min_spend']):.0f}" if r["min_spend"] else ""
        exp_s = f" · Exp {r['expires_at']}" if r["expires_at"] else ""
        coupon_cats = classify_deal_quick_categories(store, "coupon", str(r["discount_summary"]), [])
        coupon_items_html.append(
            f'<div class="card filterable" data-store="{_esc(store)}" data-cats="{_esc(",".join(coupon_cats))}" '
            f'data-text="{_esc((store + " " + code + " " + str(r["discount_summary"])).lower())}">'
            f'<div class="row-top"><span class="store-pill">{_esc(store)}</span>'
            f'<button type="button" class="copy-btn" data-code="{_esc(code)}" onclick="copyCode(this)">{_esc(code)} ⧉</button></div>'
            f'<div class="item-title">{_esc(r["discount_summary"])}</div>'
            f'<div class="muted">Tap code to copy{_esc(min_s)}{_esc(exp_s)}</div>'
            f'</div>'
        )
    if not coupon_items_html:
        coupon_items_html.append('<div class="empty">No active coupons right now.</div>')

    # Build Deal cards
    category_cache = load_category_cache()
    deal_items_html: List[str] = []
    for r in deal_rows:
        store = str(r["store"])
        raw_title = str(r["title"])
        category = str(r["category"] or "")
        price = float(r["price"]) if r["price"] is not None else -1.0
        disc = float(r["discount_pct"]) if r["discount_pct"] is not None else 0.0
        score = int(r["score"] or 0)
        unit_price = float(r["unit_price"]) if r["unit_price"] is not None else None
        unit_name = str(r["unit"] or "").strip()
        tags = json.loads(r["tags_json"] or "[]")
        raw_meta = json.loads(r["raw_json"] or "{}")
        raw_url_str = str(r["url"] or "").strip()
        clean_url = sanitize_url(raw_url_str, store=store)

        cached_cat_entry = category_cache.get(make_category_key(store, raw_title))
        llm_cat = raw_meta.get("llm_category") or (cached_cat_entry["category"] if cached_cat_entry else None)
        quick_cats = classify_deal_quick_categories(store, category, raw_title, tags, llm_category=llm_cat)

        display_title = clean_description(raw_title, store=store)
        if public:
            # Strip personal receipt baseline comparisons from public card titles
            display_title = re.sub(
                r"\s+\$\d+(?:\.\d{2})?/[a-z_]+\s+vs\s+\$\d+(?:\.\d{2})?/[a-z_]+\s+.*baseline\s*$",
                "",
                display_title,
                flags=re.IGNORECASE,
            ).strip() or display_title

        # Never link to Flipp/Wishabi snippets; resolve direct store search URL unless raw_url is unsafe (e.g. javascript:)
        is_unsafe_scheme = bool(re.match(r"^(?:javascript|data|vbscript|file):", raw_url_str, re.IGNORECASE))
        if not clean_url and not is_unsafe_scheme:
            clean_url = build_store_search_url(store, display_title)

        price_disp = f"${price:.2f}" if price >= 0 else "Promo"
        unit_disp = (
            f' <span class="unit-pill">${unit_price:.2f}/{_esc(unit_name)}</span>'
            if (unit_price is not None and unit_name)
            else ""
        )
        reg_disp = (
            f'<span class="strike">${float(r["regular_price"]):.2f}</span>'
            if r["regular_price"] and price >= 0 and float(r["regular_price"]) > price
            else ""
        )
        disc_badge = (
            f'<span class="badge badge-hot">-{disc:.0f}%</span>'
            if disc >= 50
            else (f'<span class="badge badge-disc">-{disc:.0f}%</span>' if disc > 0 else "")
        )
        tags_low = {str(t).lower() for t in tags}
        today_badge = (
            '<span class="badge badge-hot">TODAY ONLY</span>'
            if ("today-only" in tags_low or "[today only]" in raw_title.lower())
            else ""
        )
        exp_source = r["expires_at"] or raw_meta.get("valid_to")
        exp_label, exp_cls = format_expiry_badge(exp_source, today_cst=today_cst)
        if today_badge and exp_label == "Ends Today":
            exp_label = ""
        exp_badge = f'<span class="badge {exp_cls}">{_esc(exp_label)}</span>' if exp_label else ""
        atl_badge = (
            '<span class="badge badge-atl">ATL</span>'
            if ("atl" in tags_low or "[atl]" in raw_title.lower())
            else ""
        )
        drop_tags = [str(t) for t in tags if str(t).startswith("Dropped $")]
        drop_badge = (
            f'<span class="badge badge-drop">↓ {_esc(drop_tags[0])}</span>'
            if drop_tags
            else ""
        )
        display_tags = [
            t for t in tags
            if not str(t).startswith("Dropped $") and str(t).lower() not in ("atl", "today-only")
        ][:4]
        tag_pills = "".join(f'<span class="tag">{_esc(t)}</span>' for t in display_tags)
        link_html = (
            f'<a class="deal-link" href="{html.escape(clean_url, quote=True)}" target="_blank" rel="noopener noreferrer">{_esc(display_title)}</a>'
            if clean_url
            else _esc(display_title)
        )
        code_btn = (
            f'<button type="button" class="copy-btn sm" data-code="{_esc(r["coupon_code"])}" onclick="copyCode(this)">{_esc(r["coupon_code"])} ⧉</button>'
            if r["coupon_code"]
            else ""
        )
        per_lb_sort = unit_price if (unit_price is not None and unit_name == "lb") else 999999.0
        card_id = f"{store.lower()}|{display_title.lower()[:80]}"
        up_attr = f"{unit_price:.4f}" if unit_price is not None else ""
        deal_items_html.append(
            f'<div class="card deal-card filterable" data-id="{_esc(card_id)}" data-store="{_esc(store)}" '
            f'data-title="{_esc(display_title)}" data-url="{html.escape(clean_url, quote=True)}" '
            f'data-cats="{_esc(",".join(quick_cats))}" '
            f'data-disc="{disc:.2f}" data-price="{price if price >= 0 else 999999:.2f}" '
            f'data-unit-price="{up_attr}" data-unit="{_esc(unit_name)}" '
            f'data-perlb="{per_lb_sort:.4f}" data-score="{score}" '
            f'data-text="{_esc((store + " " + display_title + " " + " ".join(tags) + " " + category).lower())}">'
            f'<div class="row-top"><span class="store-pill">{_esc(store)}</span>'
            f'<div class="badge-row">{today_badge} {exp_badge} {atl_badge} {drop_badge} {disc_badge} {code_btn}</div></div>'
            f'<div class="item-title">{link_html}</div>'
            f'<div class="price-line"><strong>{price_disp}</strong>{unit_disp} {reg_disp}</div>'
            f'<div class="card-foot"><div class="tags">{tag_pills}</div>'
            f'<div class="card-actions">'
            f'<button type="button" class="act-btn trip-toggle" onclick="toggleTripItem(this)">+ List</button>'
            f'<button type="button" class="act-btn" onclick="shareDeal(this)">Share ↗</button>'
            f'</div></div>'
            f'</div>'
        )
    if not deal_items_html:
        deal_items_html.append('<div class="empty">No deals tracked yet.</div>')

    staple_rows_html: List[str] = []
    for r in staple_rows:
        u = str(r["unit"])
        staple_rows_html.append(
            f'<tr class="filterable staple-row" data-store="ALL" data-cats="" '
            f'data-staple="{_esc(str(r["canonical_name"]).lower())}" '
            f'data-unit-price="{float(r["baseline_unit_price"]):.4f}" data-unit="{_esc(u)}" '
            f'data-text="{_esc((str(r["canonical_name"]) + " " + str(r["category"])).lower())}">'
            f'<td>{_esc(str(r["canonical_name"]).title())}</td>'
            f'<td class="num">${float(r["baseline_unit_price"]):.2f}/{_esc(u)}</td>'
            f'<td class="num">{int(r["purchase_count"])}</td>'
            f'<td class="muted">{_esc(r["last_purchased"] or "")}</td>'
            f'</tr>'
        )

    chips_html = ['<button type="button" class="chip active" data-chip="ALL" onclick="selectStore(this)">All Stores</button>']
    for st in top_stores:
        chips_html.append(
            f'<button type="button" class="chip" data-chip="{_esc(st)}" onclick="selectStore(this)">{_esc(st)} ({store_counts[st]})</button>'
        )

    cutoff_note = f" · Drop Cutoff {cutoff_date}" if cutoff_date else ""
    rollover_banners_html = build_rollover_banners_html(config, today_cst=today_cst)
    header_sub = (
        f"{_esc(loc_name)} · Updated {_esc(generated_at)}"
        if public
        else f"{_esc(loc_name)} · {_esc(win['label'])} · Private View · Updated {_esc(generated_at)}"
    )
    search_placeholder = (
        "Search deals, stores, coupons..."
        if public
        else "Search deals, coupons, staples..."
    )
    staples_section_html = (
        ""
        if public
        else (
            f'  <details>\n'
            f'    <summary><span class="sum-title">📊 Staple Baselines ({len(staple_rows)})</span></summary>\n'
            f'    <div class="sec-body">\n'
            f'      <table id="staplesTable">\n'
            f'        <thead><tr><th>Staple</th><th class="num">Baseline</th><th class="num">Buys</th><th>Last</th></tr></thead>\n'
            f'        <tbody>{"".join(staple_rows_html)}</tbody>\n'
            f'      </table>\n'
            f'    </div>\n'
            f'  </details>\n'
        )
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f172a">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Gulf Coast Deals">
<link rel="manifest" href="manifest.json">
<link rel="icon" type="image/svg+xml" href="{_PWA_SVG_ICON}">
<link rel="apple-touch-icon" href="{_PWA_SVG_ICON}">
<title>Gulf Coast Deals</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --card-alt: #162033; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8; --win: #22c55e;
    --hot: #f97316; --warn: #eab308; --chip: #1e293b;
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --bg: #f8fafc; --card: #ffffff; --card-alt: #f1f5f9; --border: #e2e8f0;
      --text: #0f172a; --muted: #64748b; --accent: #0284c7; --win: #16a34a;
      --hot: #ea580c; --warn: #ca8a04; --chip: #e2e8f0;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 12px 12px 64px; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.4; max-width: 820px; margin-inline: auto;
  }}
  header {{ margin-bottom: 10px; display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; }}
  h1 {{ margin: 0 0 4px; font-size: 1.35rem; letter-spacing: -0.02em; }}
  .sub {{ font-size: 0.82rem; color: var(--muted); }}
  .trip-open-btn {{
    padding: 7px 11px; border-radius: 10px; border: 1px solid var(--accent);
    background: var(--card); color: var(--accent); font-weight: 700; font-size: 0.82rem;
    white-space: nowrap; cursor: pointer; flex-shrink: 0;
  }}
  .controls {{
    position: sticky; top: 0; z-index: 20; background: var(--bg);
    padding: 8px 0 10px; border-bottom: 1px solid var(--border); margin-bottom: 12px;
  }}
  .search-row {{ display: flex; gap: 6px; margin-bottom: 8px; width: 100%; }}
  #searchInput {{
    flex: 1; min-width: 0; padding: 9px 10px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--card); color: var(--text); font-size: 0.94rem; box-sizing: border-box;
  }}
  .scan-btn {{
    padding: 0 10px; border-radius: 10px; border: 1px solid var(--accent);
    background: rgba(56, 189, 248, 0.14); color: var(--accent); font-weight: 700;
    font-size: 0.82rem; white-space: nowrap; cursor: pointer; flex-shrink: 0;
  }}
  .instore-box {{
    margin-bottom: 8px; background: var(--card-alt); border: 1px solid var(--border); border-radius: 10px;
  }}
  .instore-box summary {{ padding: 8px 11px; font-size: 0.86rem; font-weight: 700; }}
  .calc-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 6px; padding: 0 10px 8px; }}
  .calc-grid input {{
    width: 100%; min-width: 0; padding: 8px 10px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--card); color: var(--text); font-size: 0.9rem; box-sizing: border-box;
  }}
  .calc-full {{ grid-column: 1 / -1; }}
  .calc-out {{ padding: 0 10px 10px; font-size: 0.82rem; }}
  .calc-metric {{ font-size: 1rem; font-weight: 800; color: var(--win); margin-bottom: 4px; }}
  .upc-links {{ display: flex; flex-wrap: wrap; gap: 5px; margin-top: 6px; }}
  .upc-link {{
    display: inline-block; padding: 4px 8px; border-radius: 7px; font-size: 0.76rem; font-weight: 600;
    background: var(--card); border: 1px solid var(--border); color: var(--accent); text-decoration: none;
  }}
  .card-foot {{ display: flex; justify-content: space-between; align-items: flex-end; gap: 8px; margin-top: 6px; flex-wrap: wrap; }}
  .card-actions {{ display: flex; gap: 6px; margin-left: auto; }}
  .act-btn {{
    padding: 4px 9px; border-radius: 7px; border: 1px solid var(--border); background: var(--card-alt);
    color: var(--text); font-size: 0.75rem; font-weight: 600; cursor: pointer; white-space: nowrap;
  }}
  .act-btn.in-trip {{ background: var(--win); color: #fff; border-color: var(--win); }}
  .modal-backdrop {{
    position: fixed; inset: 0; background: rgba(2, 6, 23, 0.78); z-index: 90;
    display: flex; align-items: flex-end; justify-content: center; padding: 12px;
  }}
  .modal-sheet {{
    width: 100%; max-width: 540px; max-height: 85vh; overflow-y: auto;
    background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 14px;
  }}
  .modal-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
  .modal-head h2 {{ margin: 0; font-size: 1.05rem; }}
  .modal-close {{
    border: 1px solid var(--border); background: var(--card-alt); color: var(--text);
    border-radius: 8px; padding: 4px 10px; font-size: 0.9rem; font-weight: 700; cursor: pointer;
  }}
  .scan-viewport {{
    position: relative; width: 100%; aspect-ratio: 4 / 3; background: #000;
    border-radius: 12px; overflow: hidden; margin-bottom: 8px;
  }}
  #scanVideo {{ width: 100%; height: 100%; object-fit: cover; display: block; }}
  .scan-reticle {{
    position: absolute; inset: 22% 14%; border: 2px solid var(--accent); border-radius: 10px;
    box-shadow: 0 0 0 9999px rgba(0, 0, 0, 0.38); pointer-events: none;
  }}
  .trip-store-hdr {{
    font-size: 0.8rem; font-weight: 800; text-transform: uppercase; color: var(--accent);
    margin: 10px 0 5px; border-bottom: 1px solid var(--border); padding-bottom: 3px;
  }}
  .trip-item {{
    display: flex; align-items: center; gap: 8px; padding: 6px 0; border-bottom: 1px solid var(--border); font-size: 0.88rem;
  }}
  .trip-item.done .trip-name {{ text-decoration: line-through; color: var(--muted); }}
  .trip-name {{ flex: 1; min-width: 0; }}
  .trip-price {{ font-weight: 700; white-space: nowrap; }}
  .trip-foot {{
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--border); flex-wrap: wrap;
  }}
  #watchInput {{
    display: block; width: 100%; max-width: 100%; min-width: 0; padding: 9px 12px;
    border-radius: 10px; border: 1px solid var(--border); background: var(--card);
    color: var(--text); font-size: 0.95rem; box-sizing: border-box;
  }}
  .sort-btn, .watch-btn {{
    padding: 0 12px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--card); color: var(--accent); font-weight: 600; font-size: 0.82rem; white-space: nowrap; cursor: pointer;
    box-sizing: border-box;
  }}
  .watch-btn {{
    width: 100%; min-width: 0; padding: 8px 10px; min-height: 36px;
    overflow: hidden; text-overflow: ellipsis; text-align: center;
  }}
  .watch-btn.active {{ background: var(--warn); color: #0f172a; border-color: var(--warn); }}
  .watchlist-bar {{
    width: 100%; max-width: 100%; overflow: hidden; box-sizing: border-box;
    background: var(--card-alt); border: 1px solid var(--border); border-radius: 10px;
    padding: 8px 10px; margin-bottom: 8px;
  }}
  .watch-stack {{ display: flex; flex-direction: column; gap: 6px; width: 100%; }}
  .watch-actions {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; width: 100%; }}
  .watch-chips {{ display: flex; flex-wrap: wrap; gap: 5px; margin-top: 6px; }}
  .watch-chip {{
    display: inline-flex; align-items: center; gap: 5px; font-size: 0.76rem; font-weight: 600;
    background: rgba(234, 179, 8, 0.16); color: var(--warn); border: 1px solid var(--warn);
    border-radius: 999px; padding: 2px 9px;
  }}
  .watch-chip button {{
    border: none; background: transparent; color: inherit; font-weight: 700; cursor: pointer; padding: 0; font-size: 0.85rem;
  }}
  .chips {{ display: flex; flex-wrap: nowrap; gap: 6px; overflow-x: auto; padding-bottom: 4px; -webkit-overflow-scrolling: touch; margin-bottom: 4px; }}
  .chip {{
    border: 1px solid var(--border); background: var(--chip); color: var(--text);
    padding: 6px 11px; border-radius: 999px; font-size: 0.8rem; white-space: nowrap; flex-shrink: 0; cursor: pointer;
  }}
  .chip.active {{ background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 600; }}
  .chip.cat-active {{ background: var(--hot); color: #fff; border-color: var(--hot); font-weight: 600; }}
  details {{
    background: var(--card-alt); border: 1px solid var(--border); border-radius: 12px;
    margin-bottom: 12px; overflow: hidden;
  }}
  summary {{
    padding: 12px 14px; font-weight: 700; font-size: 0.98rem; cursor: pointer;
    list-style: none; display: flex; justify-content: space-between; align-items: center; gap: 8px;
  }}
  .sum-title {{ display: inline-flex; align-items: center; gap: 6px; min-width: 0; }}
  .count-pill {{
    display: inline-block; font-size: 0.78rem; font-weight: 700; padding: 1px 8px;
    border-radius: 999px; background: var(--card); border: 1px solid var(--border); color: var(--accent);
  }}
  summary::-webkit-details-marker {{ display: none; }}
  summary::after {{ content: "▾"; color: var(--muted); font-size: 0.9rem; }}
  details:not([open]) summary::after {{ content: "▸"; }}
  .sec-body {{ padding: 0 10px 10px; }}
  .gas-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 8px; }}
  .gas-card, .card {{
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; margin-bottom: 8px;
  }}
  .card.watch-hit {{ border-color: var(--warn); box-shadow: 0 0 0 1px rgba(234, 179, 8, 0.35); }}
  .gas-card {{ margin-bottom: 0; }}
  .gas-label {{ font-size: 0.78rem; text-transform: uppercase; color: var(--muted); font-weight: 700; }}
  .gas-price {{ font-size: 1.45rem; font-weight: 800; color: var(--win); }}
  .gas-price .unit {{ font-size: 0.8rem; color: var(--muted); font-weight: 500; }}
  .gas-store {{ font-weight: 600; font-size: 0.9rem; display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }}
  .gas-loc {{
    font-size: 0.72rem; font-weight: 600; color: var(--accent); background: rgba(56, 189, 248, 0.12);
    border: 1px solid rgba(56, 189, 248, 0.3); padding: 1px 6px; border-radius: 6px;
  }}
  .row-top {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 4px; flex-wrap: wrap; }}
  .badge-row {{ display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }}
  .store-pill {{
    font-size: 0.75rem; font-weight: 700; background: var(--card-alt); border: 1px solid var(--border);
    padding: 2px 8px; border-radius: 6px;
  }}
  .unit-pill {{
    font-size: 0.76rem; font-weight: 700; color: var(--accent); background: rgba(56, 189, 248, 0.12);
    border: 1px solid rgba(56, 189, 248, 0.35); padding: 1px 6px; border-radius: 6px; margin-left: 5px;
  }}
  .item-title {{ font-weight: 600; font-size: 0.94rem; margin-bottom: 4px; }}
  .deal-link {{ color: var(--text); text-decoration: none; }}
  .deal-link:hover {{ color: var(--accent); text-decoration: underline; }}
  .price-line {{ font-size: 0.95rem; margin-bottom: 4px; }}
  .strike {{ text-decoration: line-through; color: var(--muted); font-size: 0.85rem; margin-left: 6px; }}
  .muted {{ color: var(--muted); font-size: 0.8rem; }}
  .badge {{ font-size: 0.74rem; font-weight: 700; padding: 2px 7px; border-radius: 6px; color: #fff; }}
  .badge-win {{ background: var(--win); }}
  .badge-atl {{ background: #7c3aed; }}
  .badge-drop {{ background: #15803d; }}
  .badge-local {{ background: #64748b; }}
  .badge-hot {{ background: var(--hot); }}
  .badge-disc {{ background: var(--accent); }}
  .badge-exp-urgent {{ background: #dc2626; }}
  .badge-exp-soon {{ background: #d97706; }}
  .badge-exp-week {{ background: #475569; }}
  .offline-pill {{
    display: inline-block; margin-left: 6px; padding: 1px 7px; border-radius: 999px;
    font-size: 0.72rem; font-weight: 700; vertical-align: middle;
    background: rgba(234, 179, 8, 0.18); color: var(--warn); border: 1px solid var(--warn);
  }}
  .rollover-banners {{ display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }}
  .rollover-banner {{
    font-size: 0.82rem; padding: 8px 11px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--card); line-height: 1.35;
  }}
  .banner-dg {{ border-color: rgba(234, 179, 8, 0.55); background: rgba(234, 179, 8, 0.10); }}
  .banner-azure {{ border-color: rgba(34, 197, 94, 0.55); background: rgba(34, 197, 94, 0.10); }}
  .tags {{ display: flex; flex-wrap: wrap; gap: 4px; }}
  .tag {{ font-size: 0.72rem; color: var(--muted); background: var(--card-alt); padding: 2px 6px; border-radius: 5px; border: 1px solid var(--border); }}
  .copy-btn {{
    background: var(--accent); color: #fff; border: none; border-radius: 7px;
    padding: 5px 10px; font-family: ui-monospace, SFMono-Regular, monospace; font-weight: 700; font-size: 0.82rem; cursor: pointer;
  }}
  .copy-btn.sm {{ padding: 2px 7px; font-size: 0.74rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; background: var(--card); border-radius: 8px; overflow: hidden; }}
  th, td {{ padding: 7px 8px; border-bottom: 1px solid var(--border); text-align: left; }}
  th {{ font-size: 0.75rem; text-transform: uppercase; color: var(--muted); }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .flyers-bar {{ font-size: 0.78rem; color: var(--muted); background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 9px 12px; margin-top: 8px; }}
  .empty {{ padding: 10px; color: var(--muted); font-size: 0.86rem; }}
  .hidden {{ display: none !important; }}
  #toast {{
    position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%);
    background: #0f172a; color: #fff; padding: 8px 16px; border-radius: 999px;
    font-size: 0.85rem; font-weight: 600; opacity: 0; pointer-events: none; transition: opacity 0.2s;
    border: 1px solid var(--accent); z-index: 100;
  }}
  #toast.show {{ opacity: 1; }}
</style>
</head>
<body>
  <header>
    <div>
      <h1>Gulf Coast Deals</h1>
      <div class="sub">{header_sub} <span id="offlineBadge" class="offline-pill hidden" title="Showing cached deals saved on this device">📡 Offline copy</span></div>
    </div>
    <button type="button" class="trip-open-btn" onclick="openTripModal()">🛒 Trip (<span id="tripCount">0</span>)</button>
  </header>
  {rollover_banners_html}

  <div class="controls">
    <div class="search-row">
      <input id="searchInput" type="search" placeholder="{search_placeholder}" oninput="applyFilters()">
      <button id="scanBtn" type="button" class="scan-btn" onclick="openScanner()">📷 Scan</button>
      <button id="sortBtn" type="button" class="sort-btn" onclick="toggleSort()">Sort: % Off ↓</button>
    </div>

    <details id="inStoreCheck" class="instore-box">
      <summary><span class="sum-title">🧮 In-Store Check (Unit Price &amp; UPC Compare)</span></summary>
      <div class="calc-grid">
        <input id="calcItem" class="calc-full" type="text" placeholder="Item name or scanned UPC (e.g. Bread Flour)" oninput="runUnitPriceCheck()">
        <input id="calcPrice" type="number" step="0.01" min="0" inputmode="decimal" placeholder="Shelf price ($)" oninput="runUnitPriceCheck()">
        <input id="calcSize" type="text" placeholder="Pack size (e.g. 25 lb, 16 oz, 5 qt)" oninput="runUnitPriceCheck()">
      </div>
      <div id="calcResult" class="calc-out muted">Scan a barcode or enter shelf price + pack size to compare $/lb, $/oz, or $/qt against loaded deals.</div>
    </details>

    <div class="watchlist-bar">
      <div class="watch-stack">
        <input id="watchInput" type="text" placeholder="My Watchlist (saved on this device)" onkeydown="if(event.key==='Enter'){{event.preventDefault();addWatchTerm();}}">
        <div class="watch-actions">
          <button type="button" class="watch-btn" onclick="addWatchTerm()">+ Add</button>
          <button id="watchOnlyBtn" type="button" class="watch-btn" onclick="toggleWatchOnly()">★ Watchlist (<span id="watchHitCount">0</span>)</button>
        </div>
      </div>
      <div class="watch-chips" id="watchChips"></div>
    </div>

    <div class="chips" id="catChips">
      <button type="button" class="chip cat-active" data-cat="ALL" onclick="selectCategory(this)">All Categories</button>
      <button type="button" class="chip" data-cat="meat" onclick="selectCategory(this)">🥩 Meat</button>
      <button type="button" class="chip" data-cat="pantry" onclick="selectCategory(this)">🛒 Pantry</button>
      <button type="button" class="chip" data-cat="dairy_produce" onclick="selectCategory(this)">🥛 Dairy &amp; Produce</button>
      <button type="button" class="chip" data-cat="household" onclick="selectCategory(this)">🧹 Household</button>
      <button type="button" class="chip" data-cat="tools" onclick="selectCategory(this)">🔧 Tools</button>
      <button type="button" class="chip" data-cat="auto" onclick="selectCategory(this)">🚗 Auto</button>
      <button type="button" class="chip" data-cat="grill_outdoor" onclick="selectCategory(this)">🔥 Grill &amp; Outdoor</button>
      <button type="button" class="chip" data-cat="gas" onclick="selectCategory(this)">⛽ Gas</button>
      <button type="button" class="chip" data-cat="penny" onclick="selectCategory(this)">🏷️ Penny/.03</button>
      <button type="button" class="chip" data-cat="today" onclick="selectCategory(this)">🔥 Today Only</button>
    </div>

    <div class="chips" id="storeChips">{"".join(chips_html)}</div>
  </div>

  <details open>
    <summary><span class="sum-title">⛽ Gas (Net After Rewards)</span></summary>
    <div class="sec-body"><div class="gas-grid">{"".join(gas_cards_html)}</div></div>
  </details>

  <details open>
    <summary><span class="sum-title">🌾 Azure (+{drop_fee_pct:.1f}% Fee) vs. Local{_esc(cutoff_note)}</span></summary>
    <div class="sec-body">{"".join(azure_items_html)}</div>
  </details>

  <details open>
    <summary><span class="sum-title">🎟️ All Coupons <span class="count-pill">{len(coupon_rows)}</span> — Tap to Copy</span></summary>
    <div class="sec-body">{"".join(coupon_items_html)}</div>
  </details>

  <details open>
    <summary><span class="sum-title">🔥 All Deals <span class="count-pill" id="dealCount">{len(deal_rows)}</span></span></summary>
    <div class="sec-body" id="dealsContainer">{"".join(deal_items_html)}</div>
  </details>

{staples_section_html}
  <div class="flyers-bar">{_esc(flyers_footer)}</div>
  <div id="toast">Copied!</div>

  <!-- Barcode Scanner Modal -->
  <div id="scannerModal" class="modal-backdrop hidden" onclick="if(event.target===this)closeScanner()">
    <div class="modal-sheet">
      <div class="modal-head">
        <h2>📷 Scan Product Barcode</h2>
        <button type="button" class="modal-close" onclick="closeScanner()">× Close</button>
      </div>
      <div class="scan-viewport">
        <video id="scanVideo" playsinline autoplay muted></video>
        <div class="scan-reticle"></div>
      </div>
      <div id="scanStatus" class="muted" style="margin-bottom:8px;">Point rear camera at a UPC barcode...</div>
      <div class="watch-row" style="display:flex;gap:6px;">
        <input id="manualUpcInput" type="text" inputmode="numeric" placeholder="Or type/paste UPC manually..." style="flex:1;min-width:0;padding:8px 10px;border-radius:8px;border:1px solid var(--border);background:var(--card-alt);color:var(--text);">
        <button type="button" class="sort-btn" style="padding:8px 12px;" onclick="handleDecodedUpc(document.getElementById('manualUpcInput').value)">Lookup</button>
      </div>
    </div>
  </div>

  <!-- Private Shopping Trip List Modal -->
  <div id="tripModal" class="modal-backdrop hidden" onclick="if(event.target===this)closeTripModal()">
    <div class="modal-sheet">
      <div class="modal-head">
        <h2>🛒 My Shopping Trip</h2>
        <button type="button" class="modal-close" onclick="closeTripModal()">× Close</button>
      </div>
      <div id="tripListBody"></div>
      <div class="trip-foot">
        <div id="tripSubtotal" style="font-weight:700;font-size:0.92rem;">Est. Subtotal: $0.00</div>
        <div style="display:flex;gap:6px;">
          <button type="button" class="act-btn" onclick="clearCheckedTripItems()">Clear Checked</button>
          <button type="button" class="act-btn" onclick="clearAllTripItems()">Clear All</button>
        </div>
      </div>
    </div>
  </div>

<script>
  const WATCH_KEY = "gcd_private_watchlist_v1";
  const TRIP_KEY = "gcd_trip_list_v1";
  let activeStore = "ALL";
  let activeCat = "ALL";
  let watchOnly = false;
  let sortMode = "disc"; // "disc" (% off desc) | "price" (price asc) | "perlb" ($/lb asc)
  let watchTerms = loadWatchTerms();
  let tripItems = loadTripItems();
  let scanStream = null;
  let scanRafId = null;
  let zxingControls = null;
  let lastScannedUpc = "";

  function loadWatchTerms() {{
    try {{
      const raw = window.localStorage.getItem(WATCH_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed.filter(x => typeof x === "string" && x.trim()) : [];
    }} catch (e) {{
      return [];
    }}
  }}

  function saveWatchTerms() {{
    try {{
      window.localStorage.setItem(WATCH_KEY, JSON.stringify(watchTerms));
    }} catch (e) {{}}
  }}

  function renderWatchChips() {{
    const wrap = document.getElementById("watchChips");
    if (!wrap) return;
    wrap.innerHTML = "";
    watchTerms.forEach((term, idx) => {{
      const span = document.createElement("span");
      span.className = "watch-chip";
      span.textContent = "★ " + term + " ";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = "×";
      btn.setAttribute("aria-label", "Remove " + term);
      btn.onclick = () => {{
        watchTerms.splice(idx, 1);
        saveWatchTerms();
        renderWatchChips();
        applyFilters();
      }};
      span.appendChild(btn);
      wrap.appendChild(span);
    }});
  }}

  function addWatchTerm() {{
    const inp = document.getElementById("watchInput");
    const raw = (inp.value || "").trim();
    if (!raw) return;
    raw.split(",").map(s => s.trim().toLowerCase()).filter(Boolean).forEach(term => {{
      if (!watchTerms.includes(term)) watchTerms.push(term);
    }});
    inp.value = "";
    saveWatchTerms();
    renderWatchChips();
    applyFilters();
  }}

  function toggleWatchOnly() {{
    watchOnly = !watchOnly;
    const btn = document.getElementById("watchOnlyBtn");
    if (btn) btn.classList.toggle("active", watchOnly);
    applyFilters();
  }}

  function selectCategory(btn) {{
    activeCat = btn.getAttribute("data-cat") || "ALL";
    document.querySelectorAll("#catChips .chip").forEach(c => c.classList.toggle("cat-active", c === btn));
    applyFilters();
  }}

  function selectStore(btn) {{
    activeStore = btn.getAttribute("data-chip") || "ALL";
    document.querySelectorAll("#storeChips .chip").forEach(c => c.classList.toggle("active", c === btn));
    applyFilters();
  }}

  function applyFilters() {{
    const q = (document.getElementById("searchInput").value || "").trim().toLowerCase();
    let visibleDeals = 0;
    let watchHits = 0;
    document.querySelectorAll(".filterable").forEach(el => {{
      const st = el.getAttribute("data-store") || "ALL";
      const cats = (el.getAttribute("data-cats") || "").split(",").filter(Boolean);
      const txt = el.getAttribute("data-text") || "";
      const isWatchHit = watchTerms.length > 0 && watchTerms.some(t => txt.includes(t));
      el.classList.toggle("watch-hit", isWatchHit);
      if (isWatchHit && el.classList.contains("deal-card")) watchHits++;

      const storeOk = (activeStore === "ALL") || (st === "ALL") || (st === activeStore);
      const catOk = (activeCat === "ALL") || cats.includes(activeCat);
      const qOk = !q || txt.includes(q);
      const watchOk = !watchOnly || isWatchHit;
      const show = storeOk && catOk && qOk && watchOk;
      el.classList.toggle("hidden", !show);
      if (show && el.classList.contains("deal-card")) visibleDeals++;
    }});
    const cntEl = document.getElementById("dealCount");
    if (cntEl) cntEl.textContent = String(visibleDeals);
    const wEl = document.getElementById("watchHitCount");
    if (wEl) wEl.textContent = String(watchHits);
  }}

  function toggleSort() {{
    sortMode = (sortMode === "disc") ? "price" : ((sortMode === "price") ? "perlb" : "disc");
    const labels = {{ disc: "Sort: % Off ↓", price: "Sort: Price ↑", perlb: "Sort: $/lb ↑" }};
    document.getElementById("sortBtn").textContent = labels[sortMode];
    const container = document.getElementById("dealsContainer");
    const cards = Array.from(container.querySelectorAll(".deal-card"));
    cards.sort((a, b) => {{
      if (sortMode === "price") {{
        return parseFloat(a.dataset.price) - parseFloat(b.dataset.price);
      }}
      if (sortMode === "perlb") {{
        const diff = parseFloat(a.dataset.perlb) - parseFloat(b.dataset.perlb);
        return diff !== 0 ? diff : (parseFloat(a.dataset.price) - parseFloat(b.dataset.price));
      }}
      const dDiff = parseFloat(b.dataset.disc) - parseFloat(a.dataset.disc);
      return dDiff !== 0 ? dDiff : (parseFloat(b.dataset.score) - parseFloat(a.dataset.score));
    }});
    cards.forEach(c => container.appendChild(c));
  }}

  function showToast(msg) {{
    const t = document.getElementById("toast");
    t.textContent = msg;
    t.classList.add("show");
    setTimeout(() => t.classList.remove("show"), 1600);
  }}

  function copyCode(btn) {{
    const code = btn.getAttribute("data-code") || "";
    if (!code) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(code).then(() => showToast("Copied: " + code)).catch(() => fallbackCopy(code));
    }} else {{
      fallbackCopy(code);
    }}
  }}

  function fallbackCopy(code) {{
    const ta = document.createElement("textarea");
    ta.value = code;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {{ document.execCommand("copy"); showToast("Copied: " + code); }} catch (e) {{ showToast(code); }}
    document.body.removeChild(ta);
  }}

  // ---------------- Private Shopping Trip List (localStorage) ----------------
  function loadTripItems() {{
    try {{
      const raw = window.localStorage.getItem(TRIP_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    }} catch (e) {{
      return [];
    }}
  }}

  function saveTripItems() {{
    try {{
      window.localStorage.setItem(TRIP_KEY, JSON.stringify(tripItems));
    }} catch (e) {{}}
    syncTripButtons();
  }}

  function syncTripButtons() {{
    const ids = new Set(tripItems.map(x => x.id));
    document.querySelectorAll(".deal-card").forEach(card => {{
      const btn = card.querySelector(".trip-toggle");
      if (!btn) return;
      const inList = ids.has(card.dataset.id);
      btn.classList.toggle("in-trip", inList);
      btn.textContent = inList ? "✓ In List" : "+ List";
    }});
    const cntEl = document.getElementById("tripCount");
    if (cntEl) cntEl.textContent = String(tripItems.filter(x => !x.checked).length);
  }}

  function toggleTripItem(btn) {{
    const card = btn.closest(".deal-card");
    if (!card) return;
    const id = card.dataset.id || "";
    const idx = tripItems.findIndex(x => x.id === id);
    if (idx >= 0) {{
      tripItems.splice(idx, 1);
      showToast("Removed from Trip List");
    }} else {{
      const rawP = parseFloat(card.dataset.price);
      tripItems.push({{
        id: id,
        store: card.dataset.store || "Store",
        title: card.dataset.title || "Item",
        price: (isFinite(rawP) && rawP < 99999) ? rawP : 0,
        url: card.dataset.url || "",
        checked: false
      }});
      showToast("Added to Trip List");
    }}
    saveTripItems();
  }}

  function openTripModal() {{
    renderTripModal();
    document.getElementById("tripModal").classList.remove("hidden");
  }}

  function closeTripModal() {{
    document.getElementById("tripModal").classList.add("hidden");
  }}

  function renderTripModal() {{
    const body = document.getElementById("tripListBody");
    const subEl = document.getElementById("tripSubtotal");
    if (!body) return;
    if (!tripItems.length) {{
      body.innerHTML = '<div class="empty">Your Trip List is empty. Tap <strong>+ List</strong> on any deal card to add items (saved privately on this device).</div>';
      if (subEl) subEl.textContent = "Est. Subtotal: $0.00";
      return;
    }}
    const grouped = {{}};
    tripItems.forEach((it, idx) => {{
      const st = it.store || "Other";
      if (!grouped[st]) grouped[st] = [];
      grouped[st].push({{ item: it, idx: idx }});
    }});
    body.innerHTML = "";
    let totalAll = 0;
    let totalRem = 0;
    Object.keys(grouped).sort().forEach(store => {{
      const hdr = document.createElement("div");
      hdr.className = "trip-store-hdr";
      hdr.textContent = store + " (" + grouped[store].length + ")";
      body.appendChild(hdr);
      grouped[store].forEach(entry => {{
        const it = entry.item;
        const p = Number(it.price) || 0;
        totalAll += p;
        if (!it.checked) totalRem += p;
        const row = document.createElement("div");
        row.className = "trip-item" + (it.checked ? " done" : "");
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = !!it.checked;
        cb.onchange = () => {{
          tripItems[entry.idx].checked = cb.checked;
          saveTripItems();
          renderTripModal();
        }};
        const nm = document.createElement("div");
        nm.className = "trip-name";
        nm.textContent = it.title;
        const pr = document.createElement("div");
        pr.className = "trip-price";
        pr.textContent = p > 0 ? ("$" + p.toFixed(2)) : "Promo";
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "act-btn";
        rm.textContent = "×";
        rm.onclick = () => {{
          tripItems.splice(entry.idx, 1);
          saveTripItems();
          renderTripModal();
        }};
        row.appendChild(cb);
        row.appendChild(nm);
        row.appendChild(pr);
        row.appendChild(rm);
        body.appendChild(row);
      }});
    }});
    if (subEl) {{
      subEl.textContent = "Remaining: $" + totalRem.toFixed(2) + " (Total: $" + totalAll.toFixed(2) + ")";
    }}
  }}

  function clearCheckedTripItems() {{
    tripItems = tripItems.filter(x => !x.checked);
    saveTripItems();
    renderTripModal();
  }}

  function clearAllTripItems() {{
    tripItems = [];
    saveTripItems();
    renderTripModal();
  }}

  // ---------------- Native iOS / Web Share Button ----------------
  function shareDeal(btn) {{
    const card = btn.closest(".deal-card");
    if (!card) return;
    const store = card.dataset.store || "";
    const title = card.dataset.title || "Gulf Coast Deal";
    const rawP = parseFloat(card.dataset.price);
    const pStr = (isFinite(rawP) && rawP < 99999) ? (" — $" + rawP.toFixed(2)) : "";
    const url = card.dataset.url || window.location.href;
    const shareText = "[" + store + "] " + title + pStr;
    if (navigator.share) {{
      navigator.share({{ title: shareText, text: shareText, url: url }}).catch(() => {{}});
    }} else {{
      const full = shareText + " " + url;
      if (navigator.clipboard && navigator.clipboard.writeText) {{
        navigator.clipboard.writeText(full).then(() => showToast("Deal copied to share!")).catch(() => fallbackCopy(full));
      }} else {{
        fallbackCopy(full);
      }}
    }}
  }}

  // ---------------- In-Store Unit-Price Calculator + Live Comparison ----------------
  function parseSizeSpecJs(raw) {{
    const s = (raw || "").trim().toLowerCase();
    const m = s.match(/(\d+(?:\.\d+)?)\s*(fl\.?\s*oz|lbs?|pounds?|oz|ounces?|kg|g|grams?|gal|gallons?|qts?|quarts?|pts?|pints?|ml|l|liters?|ea|each|ct|pk|pack)?/);
    if (!m) return null;
    const qty = parseFloat(m[1]);
    if (!isFinite(qty) || qty <= 0) return null;
    const u = (m[2] || "ea").replace(/\./g, "").replace(/\s+/g, " ").trim();
    if (["lb", "lbs", "pound", "pounds"].includes(u)) return {{ dim: "mass", lb: qty, oz: qty * 16 }};
    if (["oz", "ounce", "ounces"].includes(u)) return {{ dim: "mass", lb: qty / 16, oz: qty }};
    if (["kg"].includes(u)) return {{ dim: "mass", lb: qty * 2.20462, oz: qty * 35.274 }};
    if (["g", "gram", "grams"].includes(u)) return {{ dim: "mass", lb: qty / 453.592, oz: qty / 28.3495 }};
    if (["qt", "qts", "quart", "quarts"].includes(u)) return {{ dim: "vol", qt: qty, fl_oz: qty * 32 }};
    if (["gal", "gallon", "gallons"].includes(u)) return {{ dim: "vol", qt: qty * 4, fl_oz: qty * 128 }};
    if (["pt", "pts", "pint", "pints"].includes(u)) return {{ dim: "vol", qt: qty * 0.5, fl_oz: qty * 16 }};
    if (["fl oz"].includes(u)) return {{ dim: "vol", qt: qty / 32, fl_oz: qty }};
    if (["l", "liter", "liters"].includes(u)) return {{ dim: "vol", qt: qty * 1.05669, fl_oz: qty * 33.814 }};
    if (["ml"].includes(u)) return {{ dim: "vol", qt: qty / 946.353, fl_oz: qty / 29.5735 }};
    return {{ dim: "ea", ea: qty }};
  }}

  function buildUpcLookupLinks(query) {{
    const q = (query || "").trim();
    if (!q) return "";
    const enc = encodeURIComponent(q);
    const encPlus = enc.replace(/%20/g, "+");
    const stores = [
      ["Walmart", "https://www.walmart.com/search?q=" + encPlus],
      ["Home Depot", "https://www.homedepot.com/s/" + enc],
      ["Lowe's", "https://www.lowes.com/search?searchTerm=" + encPlus],
      ["Ace Hardware", "https://www.acehardware.com/search?query=" + encPlus],
      ["Target", "https://www.target.com/s?searchTerm=" + encPlus]
    ];
    return '<div class="upc-links">' + stores.map(s =>
      '<a class="upc-link" href="' + s[1] + '" target="_blank" rel="noopener noreferrer">Check ' + s[0] + ' ↗</a>'
    ).join("") + '</div>';
  }}

  function runUnitPriceCheck() {{
    const out = document.getElementById("calcResult");
    if (!out) return;
    const item = (document.getElementById("calcItem").value || "").trim();
    const price = parseFloat(document.getElementById("calcPrice").value);
    const sizeStr = (document.getElementById("calcSize").value || "").trim();
    const lookupQ = lastScannedUpc || item;
    const linksHtml = buildUpcLookupLinks(lookupQ);

    if (!isFinite(price) || price <= 0) {{
      out.innerHTML = (item ? ('<div class="muted">Enter shelf price for <strong>' + item.replace(/</g, "&lt;") + '</strong> to compare unit price.</div>') : '<div class="muted">Scan a barcode or enter shelf price + pack size to compare.</div>') + linksHtml;
      return;
    }}
    const spec = parseSizeSpecJs(sizeStr || item);
    let metric = "";
    let normUnit = "ea";
    let normVal = price;
    if (spec && spec.dim === "mass") {{
      const perLb = price / spec.lb;
      const perOz = price / spec.oz;
      normUnit = spec.oz >= 16 ? "lb" : "oz";
      normVal = normUnit === "lb" ? perLb : perOz;
      metric = "$" + perLb.toFixed(2) + "/lb ($" + perOz.toFixed(3) + "/oz)";
    }} else if (spec && spec.dim === "vol") {{
      const perQt = price / spec.qt;
      normUnit = "qt";
      normVal = perQt;
      metric = "$" + perQt.toFixed(2) + "/qt ($" + (price / spec.fl_oz).toFixed(3) + "/fl oz)";
    }} else {{
      const cnt = spec ? spec.ea : 1;
      normVal = price / cnt;
      metric = "$" + normVal.toFixed(2) + "/ea";
    }}

    // Compare against matching loaded deals & Azure cards (+ local baselines on private.html)
    const tokens = item.toLowerCase().split(/\s+/).filter(w => w.length >= 3);
    const comps = [];
    if (tokens.length) {{
      document.querySelectorAll(".deal-card, .azure-card").forEach(el => {{
        const txt = (el.dataset.text || "").toLowerCase();
        if (!tokens.some(t => txt.includes(t))) return;
        const up = parseFloat(el.dataset.unitPrice);
        const u = (el.dataset.unit || "").toLowerCase();
        if (isFinite(up) && up > 0 && u === normUnit) {{
          comps.push({{ label: (el.dataset.store || "") + ": " + (el.dataset.title || ""), val: up, u: u }});
        }}
      }});
      document.querySelectorAll("#staplesTable tr.staple-row").forEach(tr => {{
        const stName = (tr.dataset.staple || "").toLowerCase();
        if (!tokens.some(t => stName.includes(t))) return;
        const up = parseFloat(tr.dataset.unitPrice);
        const u = (tr.dataset.unit || "").toLowerCase();
        if (isFinite(up) && up > 0 && u === normUnit) {{
          comps.push({{ label: "My Baseline (" + stName + ")", val: up, u: u }});
        }}
      }});
    }}
    comps.sort((a, b) => a.val - b.val);
    let compHtml = "";
    if (comps.length) {{
      const best = comps[0];
      const verdict = normVal < best.val
        ? ('<span style="color:var(--win);font-weight:700;">BUY HERE — beats ' + best.label.replace(/</g, "&lt;") + ' ($' + best.val.toFixed(2) + '/' + best.u + ')</span>')
        : ('<span style="color:var(--hot);font-weight:700;">CHEAPER AVAILABLE — ' + best.label.replace(/</g, "&lt;") + ' is $' + best.val.toFixed(2) + '/' + best.u + '</span>');
      compHtml = '<div style="margin-bottom:4px;">' + verdict + '</div>';
    }}
    out.innerHTML = '<div class="calc-metric">' + metric + '</div>' + compHtml + linksHtml;
  }}

  // ---------------- In-Page Camera Barcode Scanner (Lazy @zxing/browser fallback) ----------------
  function stopCameraTracks() {{
    if (scanRafId) {{ cancelAnimationFrame(scanRafId); scanRafId = null; }}
    if (zxingControls && typeof zxingControls.stop === "function") {{
      try {{ zxingControls.stop(); }} catch (e) {{}}
      zxingControls = null;
    }}
    if (scanStream) {{
      scanStream.getTracks().forEach(t => {{ try {{ t.stop(); }} catch (e) {{}} }});
      scanStream = null;
    }}
    const vid = document.getElementById("scanVideo");
    if (vid) vid.srcObject = null;
  }}

  function closeScanner() {{
    stopCameraTracks();
    const modal = document.getElementById("scannerModal");
    if (modal) modal.classList.add("hidden");
  }}

  function loadZxingScript() {{
    return new Promise((resolve, reject) => {{
      if (window.ZXingBrowser) return resolve(window.ZXingBrowser);
      const s = document.createElement("script");
      s.src = "https://cdn.jsdelivr.net/npm/@zxing/browser@0.1.5/umd/zxing-browser.min.js";
      s.async = true;
      s.onload = () => window.ZXingBrowser ? resolve(window.ZXingBrowser) : reject(new Error("ZXing unavailable"));
      s.onerror = () => reject(new Error("Failed to load barcode decoder"));
      document.head.appendChild(s);
    }});
  }}

  async function openScanner() {{
    const modal = document.getElementById("scannerModal");
    const status = document.getElementById("scanStatus");
    const vid = document.getElementById("scanVideo");
    modal.classList.remove("hidden");
    status.textContent = "Starting rear camera...";

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {{
      status.textContent = "Camera API unavailable in this browser. Type a UPC below.";
      return;
    }}

    try {{
      scanStream = await navigator.mediaDevices.getUserMedia({{
        video: {{ facingMode: {{ ideal: "environment" }} }},
        audio: false
      }});
      vid.srcObject = scanStream;
      await vid.play();
    }} catch (err) {{
      status.textContent = "Camera permission denied or unavailable (" + err.message + "). Enter UPC below.";
      return;
    }}

    if ("BarcodeDetector" in window) {{
      try {{
        const detector = new window.BarcodeDetector({{ formats: ["upc_a", "upc_e", "ean_13", "ean_8", "code_128"] }});
        status.textContent = "Scanning with native camera detector...";
        const tick = async () => {{
          if (!scanStream) return;
          try {{
            const codes = await detector.detect(vid);
            if (codes && codes.length && codes[0].rawValue) {{
              handleDecodedUpc(codes[0].rawValue);
              return;
            }}
          }} catch (e) {{}}
          scanRafId = requestAnimationFrame(tick);
        }};
        scanRafId = requestAnimationFrame(tick);
        return;
      }} catch (e) {{}}
    }}

    // iOS Safari fallback: lazy-load @zxing/browser on tap
    status.textContent = "Loading iOS barcode decoder...";
    try {{
      const ZX = await loadZxingScript();
      const reader = new ZX.BrowserMultiFormatReader();
      status.textContent = "Point camera steadily at barcode...";
      zxingControls = await reader.decodeFromStream(scanStream, vid, (result) => {{
        if (result && result.getText) {{
          handleDecodedUpc(result.getText());
        }}
      }});
    }} catch (err) {{
      status.textContent = "Barcode decoder offline (" + err.message + "). Enter UPC manually below.";
    }}
  }}

  async function handleDecodedUpc(rawCode) {{
    const upc = String(rawCode || "").replace(/\D/g, "");
    if (upc.length < 6) {{
      showToast("Enter a valid UPC barcode");
      return;
    }}
    lastScannedUpc = upc;
    closeScanner();
    showToast("Scanned UPC: " + upc);

    let productName = upc;
    let packSize = "";
    try {{
      const resp = await fetch("https://world.openfoodfacts.org/api/v2/product/" + encodeURIComponent(upc) + ".json");
      if (resp.ok) {{
        const data = await resp.json();
        if (data && data.status === 1 && data.product) {{
          const p = data.product;
          const parts = [p.brands ? String(p.brands).split(",")[0].trim() : "", p.product_name || ""].filter(Boolean);
          if (parts.length) productName = parts.join(" ");
          if (p.quantity) packSize = String(p.quantity).trim();
        }}
      }}
    }} catch (e) {{}}

    const searchEl = document.getElementById("searchInput");
    if (searchEl) {{
      searchEl.value = productName;
      applyFilters();
    }}
    const calcBox = document.getElementById("inStoreCheck");
    if (calcBox) calcBox.open = true;
    const itemEl = document.getElementById("calcItem");
    const sizeEl = document.getElementById("calcSize");
    const priceEl = document.getElementById("calcPrice");
    if (itemEl) itemEl.value = productName;
    if (sizeEl && packSize) sizeEl.value = packSize;
    runUnitPriceCheck();
    if (priceEl) priceEl.focus();
  }}

  function setOfflineMode(isOffline) {{
    const el = document.getElementById("offlineBadge");
    if (el) el.classList.toggle("hidden", !isOffline);
  }}
  window.addEventListener("offline", () => setOfflineMode(true));
  window.addEventListener("online", () => setOfflineMode(false));
  setOfflineMode(typeof navigator !== "undefined" && navigator.onLine === false);

  if ("serviceWorker" in navigator && /^https?:$/.test(window.location.protocol)) {{
    navigator.serviceWorker.register("./sw.js", {{ updateViaCache: "none" }}).then((reg) => {{
      if (reg && reg.update) reg.update().catch(() => {{}});
    }}).catch(() => {{}});
    navigator.serviceWorker.addEventListener("message", (ev) => {{
      if (ev && ev.data && ev.data.type === "GCD_OFFLINE_CACHE") {{
        setOfflineMode(true);
      }}
    }});
  }}

  renderWatchChips();
  syncTripButtons();
  applyFilters();
</script>
</body>
</html>
"""


def write_dashboard_files(
    db: DealsDB,
    config: Dict[str, Any],
    *,
    flyers_footer: str = "",
    icloud_path: Optional[Path] = None,
    local_path: Optional[Path] = None,
    icloud_private_path: Optional[Path] = None,
    local_private_path: Optional[Path] = None,
    public_only: bool = False,
    public_out_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Generate public index.html + manifest.json + summary.json + sw.js and (unless public_only=True) personal private.html."""
    public_html = render_dashboard_html(db, config, flyers_footer=flyers_footer, public=True)
    manifest_json = json.dumps(build_pwa_manifest(), indent=2) + "\n"
    summary_json = json.dumps(build_public_summary_json(db, config), indent=2) + "\n"
    sw_js = build_service_worker_js()
    written: List[str] = []
    errors: List[str] = []

    if public_only:
        target = public_out_path or local_path or DEFAULT_LOCAL_DASHBOARD
        manifest_target = target.parent / "manifest.json"
        summary_target = target.parent / "summary.json"
        sw_target = target.parent / "sw.js"
        for path, content in (
            (target, public_html),
            (manifest_target, manifest_json),
            (summary_target, summary_json),
            (sw_target, sw_js),
        ):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                written.append(str(path))
            except OSError as exc:
                logger.warning("Could not write public dashboard asset to %s: %s", path, exc)
                errors.append(f"{path}: {exc}")
        return {
            "written": written,
            "errors": errors,
            "bytes": len(public_html.encode("utf-8")),
            "private_bytes": 0,
            "public_path": str(target),
            "manifest_path": str(manifest_target),
            "summary_path": str(summary_target),
            "sw_path": str(sw_target),
        }

    private_html = render_dashboard_html(db, config, flyers_footer=flyers_footer, public=False)
    target_local_pub = public_out_path or local_path or DEFAULT_LOCAL_DASHBOARD
    target_icloud_pub = icloud_path if icloud_path is not None else DEFAULT_ICLOUD_DASHBOARD
    target_local_priv = local_private_path or (
        local_path.parent / "private.html" if local_path is not None else DEFAULT_LOCAL_PRIVATE
    )
    target_icloud_priv = icloud_private_path or (
        icloud_path.parent / "private.html" if icloud_path is not None else DEFAULT_ICLOUD_PRIVATE
    )
    target_local_manifest = target_local_pub.parent / "manifest.json"
    target_local_summary = target_local_pub.parent / "summary.json"
    target_local_sw = target_local_pub.parent / "sw.js"

    for path, content in (
        (target_icloud_pub, public_html),
        (target_local_pub, public_html),
        (target_local_manifest, manifest_json),
        (target_local_summary, summary_json),
        (target_local_sw, sw_js),
        (target_icloud_priv, private_html),
        (target_local_priv, private_html),
    ):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            written.append(str(path))
        except OSError as exc:
            logger.warning("Could not write dashboard to %s: %s", path, exc)
            errors.append(f"{path}: {exc}")

    return {
        "written": written,
        "errors": errors,
        "bytes": len(public_html.encode("utf-8")),
        "private_bytes": len(private_html.encode("utf-8")),
        "public_path": str(target_local_pub),
        "manifest_path": str(target_local_manifest),
        "summary_path": str(target_local_summary),
        "sw_path": str(target_local_sw),
    }
