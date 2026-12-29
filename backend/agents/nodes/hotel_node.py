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
    extract_max_price_inr,
    is_budget_request,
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
_CLEAR_BUDGET_PATTERNS = re.compile(
    r"\b(any\s+price|no\s+budget|no\s+limit|all\s+hotels|remove\s+budget|luxury|expensive|premium)\b",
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


def _previous_min_hotel_price(state: TravelState) -> int | None:
    """Return the lowest numeric nightly price among previously shown hotels, if any."""
    raw = state.get("hotel_results", "") or "[]"
    try:
        prev_hotels = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(prev_hotels, list):
        return None

    prices: list[float] = []
    for h in prev_hotels:
        if isinstance(h, dict):
            p = parse_price_number(h.get("price", h.get("price_per_night")))
            if p is not None:
                prices.append(p)
    return int(round(min(prices))) if prices else None


def hotel_agent(state: TravelState) -> dict:
    """Search hotels at the destination."""
    destination = state.get("destination", "")
    checkin = state.get("start_date", "")
    checkout = state.get("end_date", "")
    budget = state.get("budget", "")
    latest_msg = _get_latest_user_message(state)

    explicit_cap = extract_max_price_inr(latest_msg) or extract_max_price_inr(budget)
    sort_by_price = is_budget_request(latest_msg) or is_budget_request(budget) or explicit_cap is not None

    log.info(
        "Searching hotels in %s (%s to %s) budget=%s max_price=%s",
        destination, checkin, checkout, budget, explicit_cap,
    )
    hotels = search_hotels_structured(
        destination,
        checkin,
        checkout,
        budget=latest_msg if explicit_cap and not extract_max_price_inr(budget) else budget,
        max_price=explicit_cap,
        sort_by_price=sort_by_price,
        max_results=6,
    )

    if not hotels and explicit_cap is not None:
        return {
            "hotel_results": "[]",
            "messages": [
                AIMessage(content=(
                    f"No hotels found in **{destination}** under **₹{explicit_cap:,.0f}/night** "
                    f"for {checkin or 'your dates'} to {checkout or 'your checkout date'}. "
                    "Try raising your budget or checking different dates."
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
    """Search hotels with strict budget/price filtering and show multiple options."""
    destination = state.get("destination", "")
    checkin = state.get("start_date", "")
    checkout = state.get("end_date", "")
    stored_budget = (state.get("budget") or "").strip()
    latest_msg = _get_latest_user_message(state)

    wants_cheaper = bool(_CHEAPER_PATTERNS.search(latest_msg))
    clears_budget = bool(_CLEAR_BUDGET_PATTERNS.search(latest_msg))

    msg_price_cap = extract_max_price_inr(latest_msg)
    stored_price_cap = extract_max_price_inr(stored_budget)

    prev_min_price = _previous_min_hotel_price(state)
    updated_budget = stored_budget
    effective_max_price: int | None = None
    cheaper_than_prev = False

    if clears_budget:
        effective_max_price = None
        updated_budget = ""
    elif msg_price_cap is not None:
        effective_max_price = msg_price_cap
        updated_budget = f"below {msg_price_cap}"
    elif wants_cheaper:
        if prev_min_price is not None and prev_min_price > 1:
            effective_max_price = prev_min_price - 1
            cheaper_than_prev = True
            updated_budget = f"below {effective_max_price}"
        else:
            effective_max_price = stored_price_cap
            if not updated_budget:
                updated_budget = "budget"
    else:
        effective_max_price = stored_price_cap

    sort_by_price = (
        wants_cheaper
        or effective_max_price is not None
        or is_budget_request(latest_msg)
        or (not clears_budget and is_budget_request(stored_budget))
    )

    log.info(
        "Hotel search in %s (%s to %s) latest='%s' max_price=%s sort_by_price=%s",
        destination, checkin, checkout, latest_msg[:60], effective_max_price, sort_by_price,
    )
    hotels = search_hotels_structured(
        destination,
        checkin,
        checkout,
        budget=updated_budget or latest_msg,
        max_price=effective_max_price,
        sort_by_price=sort_by_price,
        max_results=6,
    )

    if not hotels:
        date_text = f" from **{checkin}** to **{checkout}**" if checkin and checkout else ""
        if cheaper_than_prev and prev_min_price is not None:
            no_match_msg = (
                f"No hotels found in **{destination}**{date_text} cheaper than "
                f"**₹{prev_min_price:,.0f}/night**.\n\n"
                "Please try a higher price range, adjust your travel dates, "
                "or reply **skip hotel** if you want me to generate your itinerary instead."
            )
        elif effective_max_price is not None:
            no_match_msg = (
                f"No hotels found in **{destination}**{date_text} at or below "
                f"**₹{effective_max_price:,.0f}/night**.\n\n"
                "Try increasing your budget (for example, *below 7000*), adjusting your travel dates, "
                "or reply **skip hotel** to move on to your itinerary."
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

    filter_note = ""
    if cheaper_than_prev and prev_min_price is not None:
        filter_note = f" cheaper than ₹{prev_min_price:,.0f}/night"
    elif effective_max_price is not None:
        filter_note = f" at or below ₹{effective_max_price:,.0f}/night"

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
        "ask for a different price range (e.g. *below 3000*), "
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
