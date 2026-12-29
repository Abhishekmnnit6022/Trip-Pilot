"""
Hotel search using RapidAPI (Booking.com) with Tavily fallback.
Returns structured data for the frontend to render as cards.
"""

import json
import logging
import math
import re
import requests
from langchain_core.messages import HumanMessage, SystemMessage
from backend.config import RAPIDAPI_KEY
from backend.tools.tavily_tool import search_hotels as tavily_hotel_search
from backend.tools.booking_links import get_booking_hotel_url, get_makemytrip_hotel_url
from backend.llm_factory import get_llm

log = logging.getLogger(__name__)

_llm = get_llm()

RAPIDAPI_HOST = "booking-com15.p.rapidapi.com"
DESTINATION_URL = f"https://{RAPIDAPI_HOST}/api/v1/hotels/searchDestination"
SEARCH_URL = f"https://{RAPIDAPI_HOST}/api/v1/hotels/searchHotels"

_BUDGET_KEYWORDS = (
    "cheap", "cheaper", "cheapest", "budget friendly", "budget hotel",
    "budget option", "low price", "lower", "lowest", "economy",
    "affordable", "inexpensive", "save", "pocket",
)

_LUXURY_KEYWORDS = (
    "costlier", "costly", "more expensive", "expensive", "pricier", "priciest",
    "higher price", "higher", "luxury", "premium", "upscale", "upgrade",
    "5 star", "4 star", "five star", "four star", "nicer",
)


def parse_price_number(value) -> float | None:
    """Parse a hotel price value into a positive finite float, or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) and num > 0 else None

    text = str(value).strip().lower()
    if not text or text in ("n/a", "na", "none", "null", "unknown"):
        return None

    text = text.replace(",", "").replace("₹", "").replace("rs.", "").replace("rs", "").replace("inr", "")
    text = text.split("/")[0].strip()

    k_match = re.search(r"(\d+(?:\.\d+)?)\s*k\b", text)
    if k_match:
        return float(k_match.group(1)) * 1000.0

    num_match = re.search(r"\d+(?:\.\d+)?", text)
    if not num_match:
        return None
    num = float(num_match.group(0))
    return num if math.isfinite(num) and num > 0 else None


def is_budget_request(text: str) -> bool:
    """Return True if text explicitly asks for cheap/low-price hotel options."""
    if not text:
        return False
    low = text.lower()
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in _BUDGET_KEYWORDS)


def is_luxury_request(text: str) -> bool:
    """Return True if text explicitly asks for costlier/higher/luxury hotel options."""
    if not text:
        return False
    low = text.lower()
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in _LUXURY_KEYWORDS)


def extract_price_range_inr(text: str) -> tuple[int | None, int | None]:
    """
    Extract (min_price_inr, max_price_inr) from user/budget text.
    Supports:
      - Ranges: "between 3000 and 7000", "3k to 7k", "4000 - 8000"
      - Minimums: "above 5k", "over 4000", "more than 5000", "at least 3k", "5000+", "5k or more"
      - Maximums: "below 5000 or les", "under ₹4,500", "less than 4k", "<= 3500", "5000 or less"
      - Bare budget caps: "budget ₹10,000", "10k", "5000"
    """
    if not text:
        return None, None
    low = text.lower().replace(",", "").replace("₹", " rs ").replace("inr", " rs ").strip()

    def _to_int(num_str: str, has_k: bool) -> int | None:
        try:
            val = float(num_str) * (1000.0 if has_k else 1.0)
            return int(round(val)) if val >= 100 else None
        except ValueError:
            return None

    # 1. Explicit range: "between 3k and 7k", "3000 to 7000", "3k - 7k", "from 4000 to 8000"
    range_pattern = (
        r"(?:between|from)?\s*(?:rs\.?\s*)?(\d+(?:\.\d+)?)\s*(k\b)?\s*"
        r"(?:and|to|-|–|—)\s*(?:rs\.?\s*)?(\d+(?:\.\d+)?)\s*(k\b)?"
    )
    m = re.search(range_pattern, low)
    if m:
        raw_ctx = m.group(0)
        # Skip ISO date ranges like "2027-01-20 to 2027-01-22" or bare small numbers
        is_date_chunk = bool(re.search(r"\b20\d{2}\s*-\s*\d{2}\b", low)) and (
            m.group(1).startswith("20") or m.group(3).startswith("20")
        )
        # Avoid matching plain day counts ("3 to 5 days")
        has_k_or_large = bool(m.group(2) or m.group(4))
        v1 = _to_int(m.group(1), bool(m.group(2)))
        v2 = _to_int(m.group(3), bool(m.group(4)))
        if (
            not is_date_chunk
            and v1 is not None
            and v2 is not None
            and (has_k_or_large or (v1 >= 500 and v2 >= 500))
            and not re.search(r"\b(days?|nights?)\b", raw_ctx)
        ):
            return (min(v1, v2), max(v1, v2))

    min_price: int | None = None
    max_price: int | None = None

    # 2. Explicit MINIMUM price: "above 5k", "over 4000", "more than 5000", "at least 3k", "5k+"
    min_pre_pattern = (
        r"(?:above|over|more\s+than|greater\s+than|higher\s+than|at\s+least|"
        r"min(?:imum)?|starting\s+(?:from|at)|>=|>)\s*(?:rs\.?\s*)?(\d+(?:\.\d+)?)\s*(k\b)?"
    )
    m = re.search(min_pre_pattern, low)
    if m:
        min_price = _to_int(m.group(1), bool(m.group(2)))

    if min_price is None:
        min_post_pattern = (
            r"(?:rs\.?\s*)?(\d+(?:\.\d+)?)\s*(k\b)?\s*"
            r"(?:\+|or\s+more|or\s+higher|or\s+above|and\s+above|and\s+up|min(?:imum)?\b)"
        )
        m = re.search(min_post_pattern, low)
        if m:
            min_price = _to_int(m.group(1), bool(m.group(2)))

    # 3. Explicit MAXIMUM price: "below 5000", "under 4.5k", "<= 3000", "5000 or less"
    max_pre_pattern = (
        r"(?:below|under|less\s+than|lower\s+than|at\s+most|not\s+more\s+than|"
        r"max(?:imum)?|up\s*to|upto|within|<=|<|budget\s+(?:is|of)?)\s*"
        r"(?:rs\.?\s*)?(\d+(?:\.\d+)?)\s*(k\b)?"
    )
    m = re.search(max_pre_pattern, low)
    if m:
        max_price = _to_int(m.group(1), bool(m.group(2)))

    if max_price is None:
        max_post_pattern = (
            r"(?:rs\.?\s*)?(\d+(?:\.\d+)?)\s*(k\b)?\s*"
            r"(?:rs\.?\s*)?(?:or\s+les+s?|or\s+lower|or\s+below|or\s+under|max(?:imum)?|limit|cap|only)\b"
        )
        m = re.search(max_post_pattern, low)
        if m:
            max_price = _to_int(m.group(1), bool(m.group(2)))

    # If either an explicit min or max was found, DO NOT fall back to bare amount parsing
    # (prevents "above 5k" from mistakenly becoming max_price=5000!)
    if min_price is not None or max_price is not None:
        return min_price, max_price

    # 4. Bare budget / currency fallback -> treated as a maximum cap
    curr_pattern = r"\brs\.?\s*(\d+(?:\.\d+)?)\s*(k\b)?"
    m = re.search(curr_pattern, low)
    if m:
        val = _to_int(m.group(1), bool(m.group(2)))
        if val is not None:
            return None, val

    k_only = re.search(r"\b(\d+(?:\.\d+)?)\s*k\b", low)
    if k_only:
        val = _to_int(k_only.group(1), True)
        if val is not None:
            return None, val

    bare = re.fullmatch(r"(\d+(?:\.\d+)?)", low)
    if bare:
        val = float(bare.group(1))
        if val >= 500:
            return None, int(round(val))

    return None, None


def extract_min_price_inr(text: str) -> int | None:
    """Extract explicit minimum nightly hotel price in INR from text."""
    return extract_price_range_inr(text)[0]


def extract_max_price_inr(text: str) -> int | None:
    """Extract explicit maximum nightly hotel price in INR from text."""
    return extract_price_range_inr(text)[1]


def _parse_rating(raw_rating) -> float:
    """Safely parse a hotel rating to float (0.0 if missing/invalid)."""
    if raw_rating is None or isinstance(raw_rating, bool):
        return 0.0
    try:
        val = float(raw_rating)
        return val if math.isfinite(val) else 0.0
    except (ValueError, TypeError):
        return 0.0


def _dedupe_and_filter_hotels(
    hotels: list[dict],
    max_price: int | None = None,
    min_price: int | None = None,
    sort_by_price: bool = False,
    sort_mode: str = "",
    max_results: int = 6,
) -> list[dict]:
    """
    Normalize prices, deduplicate by name, strictly apply min_price / max_price filters,
    sort by sort_mode ('price_asc' | 'price_desc' | 'rating_desc'), and limit to max_results.
    """
    effective_sort = sort_mode or ("price_asc" if sort_by_price else "rating_desc")
    seen_names: set[str] = set()
    cleaned: list[dict] = []

    for h in hotels:
        if not isinstance(h, dict):
            continue
        name = str(h.get("name", "") or h.get("hotel_name", "")).strip()
        if not name:
            continue
        key = re.sub(r"\s+", " ", name.casefold())
        if key in seen_names:
            continue

        raw_price = h.get("price", h.get("price_per_night", "N/A"))
        price_num = parse_price_number(raw_price)

        # STRICT price filters: never return hotels outside requested bounds or without a valid price
        if min_price is not None and (price_num is None or price_num < min_price):
            continue
        if max_price is not None and (price_num is None or price_num > max_price):
            continue

        normalized = dict(h)
        normalized["name"] = name
        if price_num is not None:
            normalized["price"] = int(round(price_num))
        normalized["_sort_price"] = price_num
        normalized["_sort_rating"] = _parse_rating(h.get("rating"))

        seen_names.add(key)
        cleaned.append(normalized)

    if effective_sort == "price_asc":
        cleaned.sort(key=lambda x: (x["_sort_price"] if x["_sort_price"] is not None else float("inf"), -x["_sort_rating"]))
    elif effective_sort == "price_desc":
        cleaned.sort(key=lambda x: (-(x["_sort_price"] if x["_sort_price"] is not None else -1.0), -x["_sort_rating"]))
    else:
        cleaned.sort(key=lambda x: (-x["_sort_rating"], x["_sort_price"] if x["_sort_price"] is not None else float("inf")))

    for h in cleaned:
        h.pop("_sort_price", None)
        h.pop("_sort_rating", None)

    return cleaned[:max_results]


def _rapidapi_headers() -> dict[str, str]:
    """Return the authentication headers shared by Booking.com API requests."""
    return {
        "x-rapidapi-host": RAPIDAPI_HOST,
        "x-rapidapi-key": RAPIDAPI_KEY,
    }


def _resolve_destination(destination: str) -> tuple[str, str] | None:
    """Resolve a user-entered place name to Booking.com's destination ID and type."""
    try:
        resp = requests.get(
            DESTINATION_URL,
            headers=_rapidapi_headers(),
            params={"query": destination},
            timeout=15,
        )
        resp.raise_for_status()
        results = resp.json().get("data", [])
    except Exception as exc:
        log.error("RapidAPI destination lookup failed for %s: %s", destination, exc)
        return None

    if not isinstance(results, list):
        return None

    normalized = destination.casefold().strip()
    preferred_results = [item for item in results if item.get("search_type", "").casefold() in ["city", "region", "district"]]
    exact_match = next(
        (
            item
            for item in preferred_results
            if item.get("name", "").casefold() == normalized
            or item.get("city_name", "").casefold() == normalized
        ),
        None,
    )
    match = exact_match or (preferred_results[0] if preferred_results else results[0])
    dest_id = match.get("dest_id")
    search_type = match.get("search_type")
    if not dest_id or not search_type:
        return None

    return str(dest_id), str(search_type).lower()


def _search_rapidapi(
    destination: str,
    checkin: str,
    checkout: str,
    budget: str = "",
    max_price: int | None = None,
    min_price: int | None = None,
    sort_by_price: bool = False,
    sort_mode: str = "",
    max_results: int = 6,
) -> list[dict]:
    """Search hotels via RapidAPI Booking.com endpoint."""
    if not RAPIDAPI_KEY:
        log.warning("RapidAPI key not configured, skipping hotel API search")
        return []

    resolved_destination = _resolve_destination(destination)
    if not resolved_destination:
        log.warning("RapidAPI could not resolve hotel destination: %s", destination)
        return []

    dest_id, search_type = resolved_destination
    log.info("RapidAPI resolved %s to %s (%s)", destination, dest_id, search_type)

    effective_sort = sort_mode or (
        "price_asc"
        if sort_by_price or is_budget_request(budget)
        else (
            "price_desc"
            if is_luxury_request(budget) or (min_price is not None and max_price is None)
            else "rating_desc"
        )
    )

    params = {
        "dest_id": dest_id,
        "search_type": search_type,
        "arrival_date": checkin,
        "departure_date": checkout,
        "adults": "2",
        "room_qty": "1",
        "page_number": "1",
        "units": "metric",
        "temperature_unit": "c",
        "languagecode": "en-us",
        "currency_code": "INR",
    }

    if effective_sort == "price_asc":
        params["order_by"] = "price"
    elif effective_sort == "price_desc":
        params["order_by"] = "class_descending"
    else:
        params["order_by"] = "review_score"

    if min_price is not None:
        params["price_min"] = str(min_price)
    if max_price is not None:
        params["price_max"] = str(max_price)

    booking_url = get_booking_hotel_url(destination, checkin, checkout)
    mmt_url = get_makemytrip_hotel_url(destination, checkin, checkout)

    hotels: list[dict] = []
    # Fetch page 1 (and page 2 if we need more matches for strict min/max filtering)
    pages_to_fetch = (1, 2) if (min_price is not None or effective_sort == "price_desc") else (1,)
    for page in pages_to_fetch:
        page_params = {**params, "page_number": str(page)}
        try:
            resp = requests.get(SEARCH_URL, headers=_rapidapi_headers(), params=page_params, timeout=15)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            log.error("RapidAPI hotel search failed (page %d): %s", page, exc)
            break

        items = data.get("data", {}).get("hotels", []) if isinstance(data.get("data"), dict) else []
        if not items:
            break

        for hotel in items:
            prop = hotel.get("property", {})
            raw_price = prop.get("priceBreakdown", {}).get("grossPrice", {}).get("value", "N/A")
            raw_rating = prop.get("reviewScore", 0)

            hotels.append(
                {
                    "name": prop.get("name", "Unknown Hotel"),
                    "rating": raw_rating if raw_rating else "N/A",
                    "rating_word": prop.get("reviewScoreWord", ""),
                    "price": raw_price,
                    "currency": prop.get("priceBreakdown", {}).get("grossPrice", {}).get("currency", "INR"),
                    "photo_url": prop.get("photoUrls", [""])[0] if prop.get("photoUrls") else "",
                    "checkin": checkin,
                    "checkout": checkout,
                    "booking_url": booking_url,
                    "mmt_url": mmt_url,
                }
            )

        filtered_so_far = _dedupe_and_filter_hotels(
            hotels,
            max_price=max_price,
            min_price=min_price,
            sort_mode=effective_sort,
            max_results=max_results,
        )
        if len(filtered_so_far) >= max_results:
            return filtered_so_far

    return _dedupe_and_filter_hotels(
        hotels,
        max_price=max_price,
        min_price=min_price,
        sort_mode=effective_sort,
        max_results=max_results,
    )


_PARSE_PROMPT = """\
You are a data extraction assistant. Given raw web search results about hotels,
extract a JSON object containing an array of hotel objects under the key "hotels".

Extract ALL distinct real hotels mentioned in the search results (aim for 5 to 8 hotels when available).
Each hotel object MUST have these keys:
  - name: string (The exact name of the hotel — skip generic listicle titles like "10 Best Hotels")
  - rating: string or number (e.g. 4.5 or 8.2 out of 10, use "N/A" if unknown)
  - rating_word: string (e.g. "Excellent", "Very Good", "Good", use "N/A" if unknown)
  - price: integer or null (IMPORTANT: plain integer nightly price in INR with no '₹', commas, or '/night'. Only include a price if it is stated or clearly indicated in the results; use null if no price is mentioned. Do NOT invent fake prices.)
  - amenities: string (e.g. "WiFi, Pool", max 3 words. Use "N/A" if unknown)

If a minimum or maximum price constraint is specified, ONLY include hotels whose nightly price satisfies that constraint.
Return ONLY a valid JSON object like {"hotels": [...]}. No markdown, no explanation.
If you cannot find any matching hotels, return {"hotels": []}
"""


def _search_tavily_fallback(
    destination: str,
    checkin: str,
    checkout: str,
    budget: str = "",
    max_price: int | None = None,
    min_price: int | None = None,
    sort_by_price: bool = False,
    sort_mode: str = "",
    max_results: int = 6,
) -> list[dict]:
    """Fallback: search hotels via Tavily + LLM parsing."""
    raw = tavily_hotel_search(
        destination, checkin, checkout, budget,
        max_price=max_price, min_price=min_price,
    )
    if not raw or raw == "No results found.":
        return []

    budget_instruction = f"The user's budget note is: '{budget}'." if budget else "No strict budget note."
    constraints: list[str] = []
    if min_price is not None:
        constraints.append(f"nightly price >= {min_price} INR")
    if max_price is not None:
        constraints.append(f"nightly price <= {max_price} INR")
    cap_instruction = (
        f"STRICT REQUIREMENT: Only include hotels with {' AND '.join(constraints)}. "
        f"Exclude any hotel outside this range or with an unknown price."
        if constraints
        else "Include a diverse set of up to 8 distinct real hotels."
    )

    try:
        response = _llm.invoke(
            [
                SystemMessage(content=_PARSE_PROMPT),
                HumanMessage(
                    content=(
                        f"Extract distinct real hotels in {destination} from these search results.\n"
                        f"{budget_instruction}\n"
                        f"{cap_instruction}\n\n{raw}"
                    )
                ),
            ]
        )
        content_val = response.content
        if isinstance(content_val, list):
            content_val = " ".join(item.get("text", "") for item in content_val if isinstance(item, dict) and "text" in item)
        content = str(content_val).strip()
        if content.startswith("```json"):
            content = content[7:]
        elif content.startswith("```"):
            content = content[3:]
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

        parsed = json.loads(content)
        hotels = parsed.get("hotels", []) if isinstance(parsed, dict) else parsed
        if not isinstance(hotels, list):
            hotels = []
    except (json.JSONDecodeError, Exception) as exc:
        log.error("Failed to parse hotel results: %s", exc)
        hotels = []

    booking_url = get_booking_hotel_url(destination, checkin, checkout)
    mmt_url = get_makemytrip_hotel_url(destination, checkin, checkout)
    for h in hotels:
        if isinstance(h, dict):
            h.setdefault("photo_url", "")
            h.setdefault("checkin", checkin)
            h.setdefault("checkout", checkout)
            h["booking_url"] = booking_url
            h["mmt_url"] = mmt_url

    effective_sort = sort_mode or (
        "price_asc"
        if sort_by_price or is_budget_request(budget)
        else (
            "price_desc"
            if is_luxury_request(budget) or (min_price is not None and max_price is None)
            else "rating_desc"
        )
    )
    return _dedupe_and_filter_hotels(
        hotels,
        max_price=max_price,
        min_price=min_price,
        sort_mode=effective_sort,
        max_results=max_results,
    )


def search_hotels_structured(
    destination: str,
    checkin: str = "",
    checkout: str = "",
    budget: str = "",
    max_price: int | None = None,
    min_price: int | None = None,
    sort_by_price: bool = False,
    sort_mode: str = "",
    max_results: int = 6,
) -> list[dict]:
    """
    Search hotels — tries RapidAPI first, falls back to Tavily.
    Applies strict min/max price filtering when provided or implied by budget.
    Returns up to max_results hotel dicts, or [] if none match.
    """
    parsed_min, parsed_max = extract_price_range_inr(budget)
    effective_min = min_price if min_price is not None else parsed_min
    effective_max = max_price if max_price is not None else parsed_max
    effective_sort = sort_mode or (
        "price_asc"
        if sort_by_price or is_budget_request(budget)
        else (
            "price_desc"
            if is_luxury_request(budget) or (effective_min is not None and effective_max is None)
            else "rating_desc"
        )
    )

    hotels = _search_rapidapi(
        destination,
        checkin,
        checkout,
        budget,
        max_price=effective_max,
        min_price=effective_min,
        sort_mode=effective_sort,
        max_results=max_results,
    )
    if not hotels:
        log.info(
            "RapidAPI returned no matching hotels (min=%s, max=%s, sort=%s), falling back to Tavily",
            effective_min, effective_max, effective_sort,
        )
        hotels = _search_tavily_fallback(
            destination,
            checkin,
            checkout,
            budget,
            max_price=effective_max,
            min_price=effective_min,
            sort_mode=effective_sort,
            max_results=max_results,
        )
    return hotels


def format_hotels_text(hotels: list[dict]) -> str:
    """Convert structured hotel data to readable text for the LLM."""
    if not hotels:
        return "No hotel data available."

    lines: list[str] = []
    for i, h in enumerate(hotels, 1):
        price_str = h.get("price", "N/A")
        if isinstance(price_str, (int, float)):
            price_str = f"₹{price_str:,.0f}"
        lines.append(
            f"{i}. {h.get('name', 'Unknown')}\n"
            f"   Rating: {h.get('rating', 'N/A')} {h.get('rating_word', '')}\n"
            f"   Price: {price_str}\n"
            f"   Amenities: {h.get('amenities', 'N/A')}"
        )
    return "\n\n".join(lines)
