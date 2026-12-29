"""
Hotel agent nodes:
  - hotel_agent           — raw hotel search
  - auto_book_hotel_agent — searches multiple matching hotels and lets user pick
"""

import json
import logging
import re

from langchain_core.messages import AIMessage, HumanMessage

from backend.agents.state import TravelState
from backend.agents.nodes.utils import extract_text
from backend.tools.hotel_tool import (
    extract_price_range_inr,
    is_budget_request,
    is_luxury_request,
    parse_price_number,
    search_hotels_structured,
)

log = logging.getLogger(__name__)

_HOTEL_SYSTEM = """You are the Hotel Booking Agent.
Find accommodations for the user's trip to {destination}.
Trip dates: {start_date} to {end_date}
Budget limit: {budget} (Aim for {budget_limit} INR or lower if specified)

The user's Travel Twin Profile (learned from past bookings) is:
{travel_twin}

Instructions:
1. Use the 'search_hotels' tool to fetch hotel results from Booking.com.
2. Incorporate the user's Travel Twin preferences (e.g. hotel_preference_stars) when selecting.
3. Return a maximum of 6 hotels sorted to balance budget and star preference.
4. Your output MUST be ONLY valid JSON matching this schema (no markdown wrappers):
[
  {"hotel_name": "...", "rating": 4.5, "price_per_night": 5000, "total_price": 10000,
   "booking_url": "...", "image_url": "..."}
]
"""

_CHEAPER_PATTERNS = re.compile(
    r"\b(cheaper|lower\s+price|less\s+expensive|more\s+affordable|budget\s+option|budget\s+hotel|low\s+price|lowest\s+price|pocket\s+friendly)\b",
    re.IGNORECASE,
)
_COSTLIER_PATTERNS = re.compile(
    r"\b(costlier|costly|more\s+expensive|expensive|higher\s+price|higher|pricier|priciest|upscale|upgrade|luxury|premium|better\s+hotel|nicer\s+hotel|5\s*star|4\s*star|top\s+rated)\b",
    re.IGNORECASE,
)
_CLEAR_BUDGET_PATTERNS = re.compile(
    r"\b(any\s+price|no\s+budget|no\s+limit|all\s+hotels|remove\s+budget|reset\s+budget)\b",
    re.IGNORECASE,
)


def _get_latest_user_message(state: TravelState) -> str:
    """Return the latest user message text from state."""
    user_query = (state.get("user_query") or "").strip()
    if user_query:
        return user_query
    for msg in reversed(state.get("messages", [])):
        if isinstance(msg, HumanMessage):
            return extract_text(msg.content).strip()
    return ""


def _previous_hotel_price_bounds(state: TravelState) -> tuple[int | None, int | None]:
    """Return (min_price, max_price) among previously shown hotels, or (None, None)."""
    raw = state.get("hotel_results", "") or "[]"
    try:
        prev_hotels = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None, None
    if not isinstance(prev_hotels, list):
        return None, None

    prices: list[float] = []
    for h in prev_hotels:
        if isinstance(h, dict):
            p = parse_price_number(h.get("price", h.get("price_per_night")))
            if p is not None:
                prices.append(p)
    if not prices:
        return None, None
    return int(round(min(prices))), int(round(max(prices)))


def _format_budget_label(min_price: int | None, max_price: int | None) -> str:
    """Format a canonical budget filter label for state storage."""
    if min_price is not None and max_price is not None:
        return f"between {min_price} and {max_price}"
    if min_price is not None:
        return f"above {min_price}"
    if max_price is not None:
        return f"below {max_price}"
    return ""


def _format_filter_note(
    min_price: int | None,
    max_price: int | None,
    cheaper_than_prev: bool,
    prev_min: int | None,
    costlier_than_prev: bool,
    prev_max: int | None,
) -> str:
    """Build a human-readable description of the active price filter."""
    if cheaper_than_prev and prev_min is not None:
        return f" cheaper than ₹{prev_min:,.0f}/night"
    if costlier_than_prev and prev_max is not None:
        return f" costlier than ₹{prev_max:,.0f}/night"
    if min_price is not None and max_price is not None:
        return f" between ₹{min_price:,.0f} and ₹{max_price:,.0f}/night"
    if min_price is not None:
        return f" at or above ₹{min_price:,.0f}/night"
    if max_price is not None:
        return f" at or below ₹{max_price:,.0f}/night"
    return ""


def hotel_agent(state: TravelState) -> dict:
    """Search hotels at the destination."""
    destination = state.get("destination", "")
    checkin = state.get("start_date", "")
    checkout = state.get("end_date", "")
    budget = state.get("budget", "")
    latest_msg = _get_latest_user_message(state)

    msg_min, msg_max = extract_price_range_inr(latest_msg)
    stored_min, stored_max = extract_price_range_inr(budget)
    has_msg_range = msg_min is not None or msg_max is not None
    eff_min = msg_min if has_msg_range else stored_min
    eff_max = msg_max if has_msg_range else stored_max

    if is_budget_request(latest_msg) or (not has_msg_range and is_budget_request(budget)):
        sort_mode = "price_asc"
    elif is_luxury_request(latest_msg) or (eff_min is not None and eff_max is None):
        sort_mode = "price_desc"
    else:
        sort_mode = "rating_desc"

    log.info(
        "Searching hotels in %s (%s to %s) min=%s max=%s sort=%s",
        destination, checkin, checkout, eff_min, eff_max, sort_mode,
    )
    hotels = search_hotels_structured(
        destination,
        checkin,
        checkout,
        budget=_format_budget_label(eff_min, eff_max) or latest_msg or budget,
        min_price=eff_min,
        max_price=eff_max,
        sort_mode=sort_mode,
        max_results=6,
    )

    if not hotels and (eff_min is not None or eff_max is not None):
        note = _format_filter_note(eff_min, eff_max, False, None, False, None)
        return {
            "hotel_results": "[]",
            "messages": [
                AIMessage(content=(
                    f"No hotels found in **{destination}**{note} "
                    f"for {checkin or 'your dates'} to {checkout or 'your checkout date'}. "
                    "Try adjusting your price range or checking different dates."
                ))
            ],
            "llm_calls": state.get("llm_calls", 0) + 1,
        }

    return {
        "hotel_results": json.dumps(hotels),
        "messages": [
            AIMessage(content=f"Found {len(hotels)} hotel(s) in {destination}.")
        ],
        "llm_calls": state.get("llm_calls", 0) + 1,
    }


def auto_book_hotel_agent(state: TravelState) -> dict:
    """Search hotels with strict min/max/range price filtering and show multiple options."""
    destination = state.get("destination", "")
    checkin = state.get("start_date", "")
    checkout = state.get("end_date", "")
    stored_budget = (state.get("budget") or "").strip()
    latest_msg = _get_latest_user_message(state)

    wants_cheaper = bool(_CHEAPER_PATTERNS.search(latest_msg))
    wants_costlier = bool(_COSTLIER_PATTERNS.search(latest_msg))
    clears_budget = bool(_CLEAR_BUDGET_PATTERNS.search(latest_msg))

    msg_min, msg_max = extract_price_range_inr(latest_msg)
    has_msg_range = msg_min is not None or msg_max is not None
    stored_min, stored_max = extract_price_range_inr(stored_budget)
    prev_min_price, prev_max_price = _previous_hotel_price_bounds(state)

    updated_budget = stored_budget
    effective_min_price: int | None = None
    effective_max_price: int | None = None
    cheaper_than_prev = False
    costlier_than_prev = False

    if clears_budget:
        updated_budget = ""
        sort_mode = "rating_desc"
    elif has_msg_range:
        effective_min_price = msg_min
        effective_max_price = msg_max
        updated_budget = _format_budget_label(msg_min, msg_max)
        if wants_cheaper:
            sort_mode = "price_asc"
        elif wants_costlier or (msg_min is not None and msg_max is None):
            sort_mode = "price_desc"
        else:
            # Show best-rated options inside the user's budget/range instead of lowest-rated dumps
            sort_mode = "rating_desc"
    elif wants_costlier:
        if prev_max_price is not None:
            effective_min_price = prev_max_price + 1
            costlier_than_prev = True
            updated_budget = f"above {effective_min_price}"
        else:
            effective_min_price = stored_min
            updated_budget = updated_budget or "luxury"
        sort_mode = "price_desc"
    elif wants_cheaper:
        if prev_min_price is not None and prev_min_price > 1:
            effective_max_price = prev_min_price - 1
            cheaper_than_prev = True
            updated_budget = f"below {effective_max_price}"
        else:
            effective_max_price = stored_max
            updated_budget = updated_budget or "budget hotel"
        sort_mode = "price_asc"
    else:
        effective_min_price = stored_min
        effective_max_price = stored_max
        if is_budget_request(latest_msg) or is_budget_request(stored_budget):
            sort_mode = "price_asc"
        elif is_luxury_request(stored_budget) or (stored_min is not None and stored_max is None):
            sort_mode = "price_desc"
        else:
            sort_mode = "rating_desc"

    log.info(
        "Hotel search in %s (%s to %s) latest='%s' min=%s max=%s sort=%s",
        destination, checkin, checkout, latest_msg[:60], effective_min_price, effective_max_price, sort_mode,
    )
    hotels = search_hotels_structured(
        destination,
        checkin,
        checkout,
        budget=updated_budget or latest_msg,
        min_price=effective_min_price,
        max_price=effective_max_price,
        sort_mode=sort_mode,
        max_results=6,
    )

    filter_note = _format_filter_note(
        effective_min_price,
        effective_max_price,
        cheaper_than_prev,
        prev_min_price,
        costlier_than_prev,
        prev_max_price,
    )

    if not hotels:
        date_text = f" from **{checkin}** to **{checkout}**" if checkin and checkout else ""
        if filter_note:
            no_match_msg = (
                f"No hotels found in **{destination}**{date_text}{filter_note}.\n\n"
                "Try adjusting your price range (for example, *below 7000* or *above 3000*), "
                "changing your travel dates, or reply **skip hotel** to generate your itinerary."
            )
        else:
            no_match_msg = (
                f"No hotels found in **{destination}**{date_text} matching your request.\n\n"
                "Try different travel dates or reply **skip hotel** to generate your itinerary instead."
            )

        return {
            "hotel_results": "[]",
            "budget": updated_budget,
            "messages": [AIMessage(content=no_match_msg)],
            "phase": "ask_hotel",
            "needs_input": "yes",
            "llm_calls": state.get("llm_calls", 0) + 1,
        }

    prices = [
        p for p in (parse_price_number(h.get("price", h.get("price_per_night"))) for h in hotels)
        if p is not None
    ]
    if prices:
        price_summary = (
            f"₹{min(prices):,.0f}/night"
            if min(prices) == max(prices)
            else f"₹{min(prices):,.0f} – ₹{max(prices):,.0f}/night"
        )
    else:
        price_summary = "varied rates"

    msg_lines = [
        f"I found **{len(hotels)} hotel option(s)** in **{destination}**{filter_note} "
        f"({checkin} to {checkout}, {price_summary}):\n"
    ]
    for idx, h in enumerate(hotels, 1):
        name = h.get("name", h.get("hotel_name", "Hotel"))
        rating = h.get("rating", "N/A")
        p_num = parse_price_number(h.get("price", h.get("price_per_night")))
        p_str = f"₹{p_num:,.0f}/night" if p_num is not None else str(h.get("price", "N/A"))
        msg_lines.append(f"{idx}. **{name}** — Rating: {rating} | Price: {p_str}")

    msg_lines.append(
        "\nClick **Book Now** on any card below to complete your booking, "
        "ask for cheaper, costlier, or a specific price range (e.g. *above 5k*, *between 3000 and 7000*), "
        "or let me know if you'd like me to **generate your day-by-day itinerary** now."
    )

    return {
        "hotel_results": json.dumps(hotels),
        "budget": updated_budget,
        "messages": [AIMessage(content="\n".join(msg_lines))],
        "phase": "ask_hotel",
        "needs_input": "yes",
        "llm_calls": state.get("llm_calls", 0) + 1,
    }
