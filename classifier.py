"""Dynamic, cached LLM product classifier using Gemini Flash with heuristic fallback.

Caches public classifications in data/category_cache.json keyed by
`store|clean_description` (auto-pruned at 60 days, zero personal data) so each
unique product is classified once.

On each run, collects only uncached items and sends them in a single batched
JSON call to Gemini (`gemini-flash-latest` with automatic fallback/model
discovery on HTTP 404 via GEMINI_API_KEY env var / GitHub Secret), returning
a strict JSON map of `id -> category` from:
  meat, pantry, dairy_produce, household, tools, auto, grill_outdoor, gas, other

If GEMINI_API_KEY is unset or the API fails, degrades cleanly to the existing
heuristic classifier in collectors/common.py so the pipeline never breaks.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

from collectors.common import clean_description, is_meat_deal
from db import DealsDB, PROJECT_ROOT, utc_now_iso

logger = logging.getLogger("gulf_coast_deals.classifier")

DEFAULT_CATEGORY_CACHE_PATH = PROJECT_ROOT / "data" / "category_cache.json"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODELS: Tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-flash-latest",
)
GEMINI_ENDPOINT_TEMPLATE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"

_RESOLVED_GEMINI_MODEL: Optional[str] = None

ALLOWED_CATEGORIES = (
    "meat",
    "pantry",
    "dairy_produce",
    "household",
    "tools",
    "auto",
    "grill_outdoor",
    "gas",
    "other",
)
ALLOWED_CATEGORY_SET = set(ALLOWED_CATEGORIES)

_TOOLS_RE = re.compile(
    r"\b(?:tool|tools|drill|driver|wrench|socket|ratchet|floor\s+jack|jack\s+stand|saw|grinder|compressor|"
    r"toolbox|tool\s+box|multimeter|impact|bit\s+set|tape\s+measure|hammer|plier|clamp|screwdriver|"
    r"dewalt|milwaukee|makita|craftsman|bauer|hercules|icon|daytona|quinn|pittsburgh|kobalt|husky|ryobi|stanley|stihl)\b",
    re.IGNORECASE,
)
_AUTO_RE = re.compile(
    r"\b(?:motor\s+oil|synthetic\s+oil|5w-30|0w-20|5w-20|10w-30|oil\s+filter|air\s+filter|coolant|antifreeze|"
    r"wiper|car\s+battery|agm\s+battery|mobil\s*1|pennzoil|valvoline|brake\s+pad|spark\s+plug|peak\b|final\s+charge|"
    r"fuel\s+system\s+cleaner|jump\s+starter|tire\s+inflator|auto-rebate-stack)\b",
    re.IGNORECASE,
)
_GRILL_OUTDOOR_RE = re.compile(
    r"\b(?:weber|traeger|blackstone|big\s+green\s+egg|gozney|ooni|solo\s+stove|grill|griddle|smoker|"
    r"pellet|charcoal|propane|patio|mower|blower|trimmer|chainsaw|hose|sprinkler|peat\s+moss|mulch|fertilizer|fence\s+post)\b",
    re.IGNORECASE,
)
_DAIRY_PRODUCE_RE = re.compile(
    r"\b(?:milk|butter|cheese|yogurt|eggs?|cream|avocados?|apples?|bananas?|oranges?|tomatoes?|potatoes?|"
    r"onions?|carrots?|lettuce|spinach|strawberries|blueberries|grapes|berries|produce|fruit|salad|vegetables?)\b",
    re.IGNORECASE,
)
_PANTRY_RE = re.compile(
    r"\b(?:rice|beans?|flour|oats?|yeast|pasta|noodles?|coffee|espresso|k-cup|tea|cocoa|peanuts?|almonds?|"
    r"cashews?|peanut\s+butter|cereal|bread|sugar|salt|pepper|garlic|spice|seasoning|broth|soup|sauce|"
    r"marshmallows?|cookies?|popcorn|chips|crackers|soda|coca-cola|pepsi|water|juice|pickles?|snacks?|candy|baking)\b",
    re.IGNORECASE,
)
_HOUSEHOLD_RE = re.compile(
    r"\b(?:detergent|laundry|paper\s+towels?|toilet\s+paper|tissue|kleenex|cleaning|cleaner|bleach|soap|"
    r"dish|trash\s+bag|storage\s+(?:bin|tote)|microfiber|mop|vacuum|light\s+bulb|batteries|extension\s+cord|"
    r"surge\s+protector|faucet|paint|primer|insect\s+repellent|heater)\b",
    re.IGNORECASE,
)
_GAS_RE = re.compile(r"\b(?:regular\s+fuel|diesel\s+fuel|unleaded|midgrade|premium\s+fuel|/gal)\b", re.IGNORECASE)


def make_category_key(store: str, title: str) -> str:
    """Build deterministic lowercase `store|clean_description` cache key."""
    s = re.sub(r"\s+", " ", str(store or "").strip().lower())
    cleaned = clean_description(str(title or ""), store=store, max_len=140).lower()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return f"{s}|{cleaned}"


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def prune_category_cache(
    cache: Dict[str, Dict[str, Any]],
    *,
    max_age_days: int = 60,
    as_of: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """Remove entries older than max_age_days (default 60) or with invalid categories."""
    ref = as_of or datetime.now(timezone.utc)
    cutoff = ref - timedelta(days=max_age_days)
    cleaned: Dict[str, Dict[str, Any]] = {}
    for key, entry in cache.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        cat = str(entry.get("category") or "").strip().lower()
        if cat not in ALLOWED_CATEGORY_SET:
            continue
        dt = _parse_iso(entry.get("classified_at"))
        if dt is not None and dt < cutoff:
            continue
        cleaned[key] = {
            "category": cat,
            "method": str(entry.get("method") or "gemini"),
            "classified_at": str(entry.get("classified_at") or ref.isoformat()),
        }
    return cleaned


def load_category_cache(
    path: Optional[Path] = None,
    *,
    max_age_days: int = 60,
    as_of: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """Load and prune data/category_cache.json (returns {} if missing or invalid)."""
    target = path or DEFAULT_CATEGORY_CACHE_PATH
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read category cache %s: %s", target, exc)
        return {}
    return prune_category_cache(raw, max_age_days=max_age_days, as_of=as_of)


def save_category_cache(
    cache: Dict[str, Dict[str, Any]],
    path: Optional[Path] = None,
    *,
    max_age_days: int = 60,
    as_of: Optional[datetime] = None,
) -> Dict[str, Dict[str, Any]]:
    """Prune and write data/category_cache.json deterministically."""
    target = path or DEFAULT_CATEGORY_CACHE_PATH
    cleaned = prune_category_cache(cache, max_age_days=max_age_days, as_of=as_of)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(cleaned, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return cleaned


def resolve_gemini_api_key(config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Read GEMINI_API_KEY from process env or .env (returns None if unset)."""
    tok = os.environ.get("GEMINI_API_KEY", "").strip()
    if tok:
        return tok
    env_rel = (config or {}).get("notifier", {}).get("env_file", ".env")
    env_path = Path(env_rel) if Path(env_rel).is_absolute() else PROJECT_ROOT / env_rel
    if env_path.exists():
        for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "GEMINI_API_KEY":
                val = v.strip().strip('"').strip("'")
                if val:
                    return val
    return None


def heuristic_classify_item(
    store: str,
    title: str,
    *,
    existing_category: str = "",
    tags: Optional[Sequence[str]] = None,
    department: str = "",
) -> str:
    """Fallback heuristic classifier mapping an item into one of ALLOWED_CATEGORIES."""
    store_low = str(store or "").strip().lower()
    cat_low = str(existing_category or "").strip().lower()
    dept_low = str(department or "").strip().lower()
    combined = f"{title} {department} {' '.join(tags or ())}"

    if cat_low in ("fuel", "gas") or _GAS_RE.search(combined):
        return "gas"
    if is_meat_deal(store, existing_category or dept_low, title, tags):
        return "meat"
    if (
        cat_low == "auto"
        or store_low in ("autozone", "o'reilly auto parts", "advance auto parts")
        or _AUTO_RE.search(combined)
    ):
        return "auto"
    if cat_low == "tools" or store_low == "harbor freight" or _TOOLS_RE.search(combined):
        return "tools"
    if cat_low in ("outdoor", "grill_outdoor") or _GRILL_OUTDOOR_RE.search(combined):
        return "grill_outdoor"
    if _DAIRY_PRODUCE_RE.search(title) and store_low not in ("michaels", "belk", "jcpenney", "best buy", "office depot / officemax"):
        return "dairy_produce"
    if cat_low in ("pantry", "baking", "spices") or _PANTRY_RE.search(title):
        if store_low not in ("michaels", "belk", "jcpenney", "best buy", "harbor freight"):
            return "pantry"
    if _HOUSEHOLD_RE.search(title):
        return "household"
    return "other"


def _build_gemini_prompt(items: List[Dict[str, Any]]) -> str:
    """Build a compact, strict JSON-output prompt for batched product classification."""
    allowed_csv = ", ".join(ALLOWED_CATEGORIES)
    payload_json = json.dumps(items, ensure_ascii=False)
    return (
        "You are a retail product categorizer for a local Gulf Coast shopping deals dashboard.\n"
        f"Classify each item into EXACTLY ONE category from this allowed list: {allowed_csv}.\n"
        "Judge true product context using store, title, price/unit, and department:\n"
        '- "Medium Roast Coffee" -> "pantry"\n'
        '- "Honey Roasted Peanuts" -> "pantry"\n'
        '- "Shoe with chicken on it" or "Chicken Family Slipper" or "Chicken Dog Toy" -> "other"\n'
        '- "Beef Chuck Roast $4.99/lb" or "Boneless Skinless Chicken Breast" or "Gulf Shrimp" -> "meat"\n'
        '- "Fresh Avocados", "Butter", "Eggs", "Milk", "Carrots" -> "dairy_produce"\n'
        '- "Laundry Detergent", "Paper Towels", "Storage Tote", "Light Bulbs" -> "household"\n'
        '- "DeWalt Drill", "Socket Set", "Tape Measure", "Floor Jack" -> "tools"\n'
        '- "Mobil 1 5W-30", "PEAK Antifreeze", "Oil Filter", "Wiper Blades" -> "auto"\n'
        '- "Blackstone Griddle", "Weber Grill", "Fence Post", "Charcoal" -> "grill_outdoor"\n'
        '- Gasoline / diesel station fuel -> "gas"\n'
        '- Clothing, shoes, toys, cosmetics, electronics, holiday decor, gift cards -> "other"\n\n'
        'Return ONLY a valid JSON object mapping each item "id" string to its category string, '
        'e.g. {"0": "meat", "1": "pantry"}.\n\n'
        f"Items:\n{payload_json}"
    )


def _extract_json_object(raw_text: str) -> Dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    # Strip optional markdown code fences
    fence_m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence_m:
        text = fence_m.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        brace_m = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if brace_m:
            try:
                parsed = json.loads(brace_m.group(0))
                return parsed if isinstance(parsed, dict) else {}
            except ValueError:
                pass
    return {}


def resolve_gemini_model(config: Optional[Dict[str, Any]] = None) -> str:
    """Resolve preferred Gemini Flash model (env override -> config -> DEFAULT_GEMINI_MODEL)."""
    env_model = os.environ.get("GEMINI_MODEL", "").strip()
    if env_model:
        return env_model
    cfg_model = str((config or {}).get("classifier", {}).get("model") or "").strip()
    if cfg_model and cfg_model != "gemini-2.5-flash":
        return cfg_model
    return DEFAULT_GEMINI_MODEL


def discover_active_flash_models(api_key: str, *, timeout_seconds: int = 10) -> List[str]:
    """Query Gemini v1beta/models to find active generateContent Flash models for this API key."""
    if not api_key:
        return []
    try:
        resp = requests.get(
            GEMINI_MODELS_URL,
            headers={"x-goog-api-key": api_key},
            timeout=timeout_seconds,
        )
        if not (200 <= resp.status_code < 300):
            return []
        payload = resp.json()
    except (requests.RequestException, ValueError):
        return []

    excluded = ("tts", "audio", "image", "live", "robotics", "embedding", "customtools", "thinking", "exp")
    candidates: List[str] = []
    for m in payload.get("models") or []:
        if not isinstance(m, dict):
            continue
        methods = m.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        short = str(m.get("name") or "").strip()
        if short.startswith("models/"):
            short = short[len("models/"):]
        low = short.lower()
        if "flash" not in low or any(bad in low for bad in excluded):
            continue
        candidates.append(short)

    def _rank(name: str) -> Tuple[int, int, str]:
        low = name.lower()
        # Prefer fast, low-congestion Flash-Lite & 3.5 Flash models over congested latest/3.8
        explicit_order = {
            "gemini-3.5-flash-lite": 0,
            "gemini-3.1-flash-lite": 1,
            "gemini-3.5-flash": 2,
            "gemini-3.6-flash": 3,
            "gemini-3.7-flash": 4,
            "gemini-3.8-flash": 5,
            "gemini-flash-latest": 99,
        }
        if low in explicit_order:
            return (0, explicit_order[low], low)
        ver_m = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
        ver_num = int(float(ver_m.group(1)) * 10) if ver_m else 0
        is_lite = 0 if "lite" in low else 1
        is_preview = 1 if "preview" in low else 0
        # Prefer flash-lite first, then higher stable versions
        return (1 + is_lite, -(ver_num * 10 - is_preview), low)

    return sorted(set(candidates), key=_rank)


def post_gemini_generate_content(
    api_key: str,
    body: Dict[str, Any],
    *,
    model: Optional[str] = None,
    timeout_seconds: int = 30,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], str]:
    """POST to Gemini generateContent with automatic HTTP 404 model fallback & discovery."""
    global _RESOLVED_GEMINI_MODEL
    requested = (model or DEFAULT_GEMINI_MODEL).strip()
    if requested == "gemini-2.5-flash":
        requested = DEFAULT_GEMINI_MODEL

    queue: List[str] = []
    if _RESOLVED_GEMINI_MODEL and (model is None or requested == DEFAULT_GEMINI_MODEL):
        queue.append(_RESOLVED_GEMINI_MODEL)
    for cand in (requested, *GEMINI_FALLBACK_MODELS):
        if cand and cand not in queue:
            queue.append(cand)

    tried: set[str] = set()
    discovered = False
    last_err: Optional[str] = None
    last_model = requested

    idx = 0
    while idx < len(queue):
        cand_model = queue[idx]
        idx += 1
        if cand_model in tried:
            continue
        tried.add(cand_model)
        last_model = cand_model
        url = GEMINI_ENDPOINT_TEMPLATE.format(model=cand_model)
        try:
            resp = requests.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                json=body,
                timeout=timeout_seconds,
            )
            if 200 <= resp.status_code < 300:
                if _RESOLVED_GEMINI_MODEL != cand_model:
                    print(f"  [gemini] active model={cand_model} ok")
                _RESOLVED_GEMINI_MODEL = cand_model
                return resp.json(), None, cand_model
            err_snippet = re.sub(r"\s+", " ", (resp.text or "")).strip()[:180]
            last_err = f"Gemini HTTP {resp.status_code} ({cand_model}): {err_snippet}"
            if resp.status_code in (400, 404, 429, 503):
                logger.warning("%s; trying next Flash model", last_err)
                print(f"  [gemini] {last_err} -> trying fallback")
                if not discovered:
                    discovered = True
                    live_models = discover_active_flash_models(api_key)
                    if live_models:
                        print(f"  [gemini] v1beta/models active Flash list: {', '.join(live_models[:8])}")
                        # Insert newly discovered models immediately ahead of remaining hardcoded guesses
                        insert_list = [m for m in live_models if m not in tried]
                        remaining = [m for m in queue[idx:] if m not in insert_list]
                        queue = queue[:idx] + insert_list + remaining
                continue
            print(f"  [gemini] {last_err}")
            return None, last_err, cand_model
        except requests.Timeout as exc:
            last_err = f"Gemini timeout after {timeout_seconds}s ({cand_model}): {exc}"
            logger.warning("%s; trying next Flash model", last_err)
            print(f"  [gemini] {last_err} -> trying fallback")
            if not discovered:
                discovered = True
                live_models = discover_active_flash_models(api_key)
                if live_models:
                    print(f"  [gemini] v1beta/models active Flash list: {', '.join(live_models[:8])}")
                    insert_list = [m for m in live_models if m not in tried]
                    remaining = [m for m in queue[idx:] if m not in insert_list]
                    queue = queue[:idx] + insert_list + remaining
            continue
        except (requests.RequestException, ValueError) as exc:
            last_err = f"Gemini request error ({cand_model}): {exc}"
            print(f"  [gemini] {last_err}")
            return None, last_err, cand_model

    print(f"  [gemini] all candidate models failed; last error: {last_err}")
    return None, last_err or "Gemini failed on all candidate Flash models", last_model


def call_gemini_batch_classifier(
    items: List[Dict[str, Any]],
    api_key: str,
    *,
    model: str = DEFAULT_GEMINI_MODEL,
    timeout_seconds: int = 60,
    chunk_size: int = 80,
) -> Tuple[Dict[str, str], Optional[str]]:
    """Send uncached items in batched JSON request(s) to Gemini and return {id: category}."""
    if not items:
        return {}, None

    validated: Dict[str, str] = {}
    last_err: Optional[str] = None
    step = max(1, int(chunk_size))

    for start in range(0, len(items), step):
        chunk = items[start : start + step]
        prompt = _build_gemini_prompt(chunk)
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.0,
                "maxOutputTokens": 8192,
            },
        }
        payload, err, used_model = post_gemini_generate_content(
            api_key,
            body,
            model=model,
            timeout_seconds=timeout_seconds,
        )
        if err or not isinstance(payload, dict):
            last_err = err or "Gemini returned empty payload"
            if not validated:
                return {}, last_err
            continue

        try:
            candidates = payload.get("candidates") or []
            parts = (candidates[0].get("content") or {}).get("parts") or []
            raw_text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
        except (IndexError, AttributeError, TypeError) as exc:
            last_err = f"Gemini malformed response ({used_model}): {exc}"
            continue

        raw_map = _extract_json_object(raw_text)
        if not raw_map:
            last_err = f"Gemini returned empty or non-JSON classification map ({used_model})"
            continue

        for k, v in raw_map.items():
            cat = str(v or "").strip().lower()
            if cat in ALLOWED_CATEGORY_SET:
                validated[str(k)] = cat

    if not validated and last_err:
        return {}, last_err
    return validated, None


def classify_items_batch(
    items: List[Dict[str, Any]],
    config: Optional[Dict[str, Any]] = None,
    *,
    cache_path: Optional[Path] = None,
    max_age_days: int = 60,
    as_of: Optional[datetime] = None,
) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """Classify a list of items using cache + single batched Gemini call + heuristic fallback.

    Each item dict supports:
      {"id": str, "store": str, "title": str, "price": str, "department": str, "existing_category": str, "tags": list}
    Returns (id_to_category, stats_dict).
    """
    ref = as_of or datetime.now(timezone.utc)
    now_iso = ref.isoformat()
    cache = load_category_cache(cache_path, max_age_days=max_age_days, as_of=ref)
    api_key = resolve_gemini_api_key(config)
    model = resolve_gemini_model(config)

    results: Dict[str, str] = {}
    uncached_by_key: Dict[str, Dict[str, Any]] = {}
    key_to_ids: Dict[str, List[str]] = {}
    cache_hits = 0

    for idx, item in enumerate(items):
        item_id = str(item.get("id", idx))
        store = str(item.get("store") or "")
        title = str(item.get("title") or "")
        key = make_category_key(store, title)
        cached_entry = cache.get(key)

        # Reuse cached Gemini classification immediately; reuse heuristic cache when no API key is configured
        if cached_entry and (cached_entry.get("method") == "gemini" or not api_key):
            results[item_id] = cached_entry["category"]
            cache_hits += 1
            continue

        key_to_ids.setdefault(key, []).append(item_id)
        if key not in uncached_by_key:
            uncached_by_key[key] = {
                "key": key,
                "store": store,
                "title": clean_description(title, store=store, max_len=120),
                "raw_title": title,
                "price": str(item.get("price") or ""),
                "department": str(item.get("department") or ""),
                "existing_category": str(item.get("existing_category") or ""),
                "tags": list(item.get("tags") or []),
            }

    llm_classified = 0
    heuristic_classified = 0
    llm_error: Optional[str] = None
    cache_dirty = False

    if uncached_by_key:
        ordered_keys = list(uncached_by_key.keys())
        llm_map: Dict[str, str] = {}

        if api_key:
            batch_payload = [
                {
                    "id": str(i),
                    "store": uncached_by_key[k]["store"],
                    "title": uncached_by_key[k]["title"],
                    "price": uncached_by_key[k]["price"],
                    "department": uncached_by_key[k]["department"],
                }
                for i, k in enumerate(ordered_keys)
            ]
            llm_map, llm_error = call_gemini_batch_classifier(batch_payload, api_key, model=model)
            if llm_error:
                logger.warning("Gemini batch classifier failed (falling back to heuristics): %s", llm_error)

        for i, key in enumerate(ordered_keys):
            meta = uncached_by_key[key]
            llm_cat = llm_map.get(str(i))
            if llm_cat in ALLOWED_CATEGORY_SET:
                cat = llm_cat
                method = "gemini"
                llm_classified += 1
                cache[key] = {"category": cat, "method": method, "classified_at": now_iso}
                cache_dirty = True
            else:
                cat = heuristic_classify_item(
                    meta["store"],
                    meta["raw_title"],
                    existing_category=meta["existing_category"],
                    tags=meta["tags"],
                    department=meta["department"],
                )
                heuristic_classified += 1
                # Persist heuristic result only if no Gemini key was configured (so future Gemini runs still upgrade it)
                if key not in cache:
                    cache[key] = {"category": cat, "method": "heuristic", "classified_at": now_iso}
                    cache_dirty = True

            for item_id in key_to_ids.get(key, []):
                results[item_id] = cat

    if cache_dirty or (cache_path or DEFAULT_CATEGORY_CACHE_PATH).exists():
        save_category_cache(cache, cache_path, max_age_days=max_age_days, as_of=ref)

    return results, {
        "total": len(items),
        "cache_hits": cache_hits,
        "llm_classified": llm_classified,
        "heuristic_classified": heuristic_classified,
        "used_gemini": bool(api_key and llm_classified > 0),
        "error": llm_error,
    }


def classify_deals_in_db(
    db: DealsDB,
    config: Dict[str, Any],
    *,
    cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run batched LLM/cached classification across active deals_found rows before rendering HTML."""
    rows = db.conn.execute(
        """
        SELECT id, store, category, title, price, unit_price, unit, tags_json, raw_json
        FROM deals_found
        WHERE tags_json NOT LIKE '%suppressed-fake-discount%'
        """
    ).fetchall()
    if not rows:
        return {"total": 0, "cache_hits": 0, "llm_classified": 0, "heuristic_classified": 0, "used_gemini": False}

    items: List[Dict[str, Any]] = []
    row_by_id: Dict[str, Any] = {}
    for r in rows:
        rid = str(r["id"])
        row_by_id[rid] = r
        raw = json.loads(r["raw_json"] or "{}")
        tags = json.loads(r["tags_json"] or "[]")
        if r["unit_price"] is not None and r["unit"]:
            price_s = f"${float(r['unit_price']):.2f}/{r['unit']}"
        elif r["price"] is not None:
            price_s = f"${float(r['price']):.2f}"
        else:
            price_s = ""
        dept = str(
            raw.get("department")
            or raw.get("category_names")
            or (r["category"] if r["category"] not in ("deal", "circular") else "")
            or ""
        )
        items.append(
            {
                "id": rid,
                "store": str(r["store"] or ""),
                "title": str(r["title"] or ""),
                "price": price_s,
                "department": dept,
                "existing_category": str(r["category"] or ""),
                "tags": tags,
            }
        )

    max_age_days = int(config.get("classifier", {}).get("cache_max_age_days", 60))
    cat_map, stats = classify_items_batch(items, config, cache_path=cache_path, max_age_days=max_age_days)

    updated = 0
    for rid, new_cat in cat_map.items():
        r = row_by_id[rid]
        raw = json.loads(r["raw_json"] or "{}")
        old_cat = str(r["category"] or "")
        # Preserve 'restaurant' category so [RESTAURANT STEALS] report section stays intact
        db_cat = "restaurant" if old_cat == "restaurant" else new_cat
        if raw.get("llm_category") != new_cat or old_cat != db_cat:
            raw["llm_category"] = new_cat
            db.conn.execute(
                "UPDATE deals_found SET category = ?, raw_json = ? WHERE id = ?",
                (db_cat, json.dumps(raw), int(rid)),
            )
            updated += 1

    if updated:
        db.conn.commit()
    stats["db_updated"] = updated
    return stats
