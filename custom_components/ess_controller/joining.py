"""Deciding which supplier sessions to join, and which free hours to book.

Two schemes, two very different decisions.

**Power Down** (Saving Sessions) is opt-in and costs nothing to join, so every
session on offer is joined: the reward is for using less than a baseline, and
a house already running on its battery through the evening peak earns it by
carrying on as normal.

**Happy hours** are bought. A token buys one particular free hour, the hours
on offer are not worth the same, and which is best depends on where the pack
will be when it starts -- which is exactly what the plan knows and a "cheapest
slot" rule does not. So each affordable hour is scored by running the
optimiser with that hour free and taking the saving, and the best saving per
token is booked. The second hour of a day is scored with the first already
free, so it is only booked for what it adds.

Home Assistant-free: the caller reads the entities and makes the service
calls; everything here is arithmetic on plain values.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from .adjustments import (
    BOOKABLE_ATTRIBUTE,
    EVENT_END_KEYS,
    EVENT_START_KEYS,
    _parse_dt,
    _pick,
)
from .const import TERMINAL_MODE_FIXED
from .models import BatterySpec, GridSpec, HorizonSlot
from .optimiser.dp import OptimiserSettings, _terminal_rate, optimise

# The least a booked hour must save per token spent, in minor units. Tokens
# expire, so the bar is low; it exists to keep one for a day that needs it
# rather than spend it on an hour a full pack cannot use.
MIN_VALUE_PER_TOKEN = 10.0

# While a later day is on offer and cannot be scored yet, an hour must save
# this share of what a full hour of charging is worth at the tariff's spread.
# Below it the hour is only displacing cheap-rate energy, and the tokens may
# do better on the day still to come: a mild Saturday took them at 57p an
# hour when the Sunday after would have saved three times that.
DEAR_HOUR_SHARE = 0.5

# Hours whose saving per token is within this share of the best are treated
# as equal, and the latest in the day taken, on the soonest day. Differences
# that small are the forecast and the optimiser's level grid, not the hours;
# and an afternoon hour is worth its score whatever the morning did, where a
# morning one counts on the night before having stopped short for it.
TIE_SHARE = 0.15
TIE_FLOOR = 1.0

# A booking needs this long before the hour starts to be sure of landing.
BOOKING_LEAD = timedelta(minutes=10)

# How far past a day's last hour on offer the horizon must reach before the
# day is scored: a quarter of the horizon, and no more than this. An
# afternoon hour earns its keep in the evening after it; with the horizon
# ending at the hour itself that charge was worth only the night rate, and
# the morning hours won.
VIEW_BEYOND = timedelta(hours=10)
VIEW_BEYOND_SHARE = 0.25

AVAILABILITY_FULL = "FULL"
AVAILABILITY_LOW = "LOW"


@dataclass(frozen=True, slots=True)
class Offer:
    """A session on offer and not yet taken up."""

    code: str
    start: datetime
    end: datetime
    token_cost: int | None = None
    """Tokens the supplier takes for it. None when it names no price: a Power
    Down session, or a free hour whose cost could not be read -- and an hour
    whose cost is not known is never booked."""
    availability: str = ""
    entity_id: str = ""
    """The entity the join action has to be aimed at."""


@dataclass(frozen=True, slots=True)
class Booking:
    """A free hour chosen, with why."""

    offer: Offer
    value: float | None
    """What it saves on the forecast, in minor units; None when booked unseen."""
    reason: str = ""


def _token_cost(value: Any) -> int | None:
    """A whole, positive number of tokens, or None for anything else."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 1 or number != int(number):
        return None
    return int(number)


def parse_offers(attributes: Any, entity_id: str = "") -> list[Offer]:
    """The sessions an entity lists as available, soonest first.

    Anything without a code cannot be joined and is left out, as is anything
    whose times do not parse.
    """
    raw = attributes.get(BOOKABLE_ATTRIBUTE) if hasattr(attributes, "get") else None
    if not isinstance(raw, list):
        return []
    offers: list[Offer] = []
    for entry in raw:
        if not hasattr(entry, "get"):
            continue
        code = entry.get("code")
        start = _parse_dt(_pick(entry, EVENT_START_KEYS))
        end = _parse_dt(_pick(entry, EVENT_END_KEYS))
        if not code or start is None or end is None or end <= start:
            continue
        offers.append(
            Offer(
                code=str(code),
                start=start,
                end=end,
                token_cost=_token_cost(entry.get("token_cost")),
                availability=str(entry.get("availability") or "").upper(),
                entity_id=entity_id,
            )
        )
    return sorted(offers, key=lambda offer: offer.start)


def joinable(offers: list[Offer], now: datetime) -> list[Offer]:
    """Offers still worth a join call: not full, and not already under way."""
    return [
        offer
        for offer in offers
        if offer.availability != AVAILABILITY_FULL and offer.start - now >= BOOKING_LEAD
    ]


def with_free_window(
    slots: list[HorizonSlot], start: datetime, end: datetime
) -> list[HorizonSlot]:
    """``slots`` with import free in every slot that lies inside the window."""
    return [
        replace(slot, import_price=0.0)
        if slot.start >= start and slot.end <= end
        else slot
        for slot in slots
    ]


def _inside(slots: list[HorizonSlot], offer: Offer) -> bool:
    """Whether the horizon covers the whole of an offer, so it can be scored."""
    return bool(slots) and offer.start >= slots[0].start and offer.end <= slots[-1].end


def _in_view(slots: list[HorizonSlot], offers: list[Offer]) -> set[Any]:
    """The days whose every hour on offer, and the evening after, the horizon covers."""
    if not slots:
        return set()
    beyond = min(VIEW_BEYOND, (slots[-1].end - slots[0].start) * VIEW_BEYOND_SHARE)
    last: dict[Any, datetime] = {}
    for offer in offers:
        day = offer.start.date()
        last[day] = max(last.get(day, offer.end), offer.end)
    return {day for day, end in last.items() if end + beyond <= slots[-1].end}


def choose_happy_hours(
    slots: list[HorizonSlot],
    start_soc: float,
    battery: BatterySpec,
    grid: GridSpec,
    settings: OptimiserSettings,
    offers: list[Offer],
    tokens: int,
    now: datetime,
    held: list[tuple[datetime, datetime]] | None = None,
    skip: frozenset[str] = frozenset(),
    min_value_per_token: float = MIN_VALUE_PER_TOKEN,
    cost_of: Callable[[list[HorizonSlot]], float] | None = None,
) -> list[Booking]:
    """The free hours to book now, best first.

    ``offers`` is everything on offer, full hours included; ``held`` the free
    hours already booked, which are scored as free and never bought twice;
    ``skip`` the codes tried too recently to try again.

    Greedy on saving per token: the best hour is taken, the rest are scored
    again with it free, and so on until the tokens run out or nothing left
    clears the bar. A day is only scored once the horizon reaches well past
    its last hour on offer. The horizon rolls forward, so a day's hours come
    into view earliest first, and scored as they appeared the tokens went on
    08:00 and 09:00 a day and a half ahead, before 15:00 could be seen.

    Nothing is ever booked unscored. A day that is filling up before it can
    be seen is a thing to tell the user, not a reason to spend their tokens
    on a guess: see :func:`filling_days`.
    """
    if cost_of is None:
        # Every candidate credited for what it ends holding at one rate, the
        # base plan's. Left to each plan, two free slots in the horizon's
        # tail lowered the rate for that candidate alone and the difference
        # landed in its value.
        fixed = replace(
            settings,
            terminal_mode=TERMINAL_MODE_FIXED,
            terminal_rate=_terminal_rate(slots, settings) if slots else 0.0,
        )

        def cost_of(candidate: list[HorizonSlot]) -> float:
            return optimise(candidate, start_soc, battery, grid, fixed).net_cost

    held = list(held or [])
    in_view = _in_view(slots, offers)
    candidates = [
        offer
        for offer in joinable(offers, now)
        if offer.token_cost is not None and offer.code not in skip
    ]
    scorable = [
        offer
        for offer in candidates
        if offer.start.date() in in_view and _inside(slots, offer)
    ]
    if not scorable:
        return []

    # Whether the tokens have somewhere better they might go.
    more_to_come = any(offer.start.date() not in in_view for offer in candidates)
    prices = [slot.import_price for slot in slots]
    spread = max(prices) - min(prices)

    def bar(offer: Offer) -> float:
        if not more_to_come:
            return min_value_per_token
        hours = (offer.end - offer.start).total_seconds() / 3600.0
        full_hour = min(battery.max_charge_kw, grid.import_limit_kw) * hours * spread
        return max(min_value_per_token, DEAR_HOUR_SHARE * full_hour / offer.token_cost)

    chosen: list[Booking] = []
    remaining = tokens
    working = list(slots)
    for start, end in held:
        working = with_free_window(working, start, end)
    base = cost_of(working)
    while scorable:
        scored: list[tuple[float, float, Offer]] = []
        for offer in scorable:
            if offer.token_cost > remaining:
                continue
            value = base - cost_of(with_free_window(working, offer.start, offer.end))
            rate = value / offer.token_cost
            if rate >= bar(offer):
                scored.append((rate, value, offer))
        if not scored:
            break
        top = max(rate for rate, _, _ in scored)
        level = top - max(TIE_FLOOR, TIE_SHARE * abs(top))
        _, value, offer = max(
            (entry for entry in scored if entry[0] >= level),
            key=lambda entry: (entry[2].start.time(), -entry[2].start.toordinal()),
        )
        chosen.append(Booking(offer, value, "best saving per token on the forecast"))
        remaining -= offer.token_cost
        working = with_free_window(working, offer.start, offer.end)
        base -= value
        scorable = [other for other in scorable if other.code != offer.code]
    return chosen


def filling_days(
    slots: list[HorizonSlot],
    offers: list[Offer],
    now: datetime,
    held: list[tuple[datetime, datetime]] | None = None,
) -> list[tuple[Any, datetime | None]]:
    """Days running out of free hours before the plan can score them.

    Each with the time it will come into view, when that can be told. A day
    counts once half of its hours on offer are full or running short and
    none of it is held. Worth a message, so the user can book by hand if
    they would rather not wait: late afternoon is the hour least likely to
    be wrong in winter.
    """
    held_days = {start.date() for start, _ in held or []}
    in_view = _in_view(slots, offers)
    by_day: dict[Any, list[Offer]] = {}
    for offer in offers:
        by_day.setdefault(offer.start.date(), []).append(offer)
    found: list[tuple[Any, datetime | None]] = []
    for day in sorted(by_day):
        listed = by_day[day]
        if day in in_view or day in held_days or not joinable(listed, now):
            continue
        short = sum(
            1
            for offer in listed
            if offer.availability in (AVAILABILITY_LOW, AVAILABILITY_FULL)
        )
        if short * 2 < len(listed):
            continue
        seen_at: datetime | None = None
        if slots:
            length = slots[-1].end - slots[0].start
            beyond = min(VIEW_BEYOND, length * VIEW_BEYOND_SHARE)
            seen_at = max(offer.end for offer in listed) + beyond - length
        found.append((day, seen_at))
    return found


def at_ordinary_price(
    slots: list[HorizonSlot],
    start: datetime,
    end: datetime,
    price_without: Callable[[datetime], float | None],
) -> list[HorizonSlot] | None:
    """``slots`` with a free hour put back to what it would otherwise cost.

    None when the horizon does not cover the hour or its ordinary price is
    not known.
    """
    priced: list[HorizonSlot] = []
    found = False
    for slot in slots:
        if slot.start >= start and slot.end <= end:
            price = price_without(slot.start)
            if price is None:
                return None
            priced.append(replace(slot, import_price=price))
            found = True
        else:
            priced.append(slot)
    return priced if found else None


def held_hour_value(
    slots: list[HorizonSlot],
    start_soc: float,
    battery: BatterySpec,
    grid: GridSpec,
    settings: OptimiserSettings,
    start: datetime,
    end: datetime,
    price_without: Callable[[datetime], float | None],
) -> float | None:
    """What a free hour already held is saving, in minor units.

    The plan's cost with the hour at its ordinary price, less its cost with
    the hour free; scored like an hour on offer, so the two figures mean the
    same thing. Every other hour is taken as ``slots`` has it, so of two
    held hours each is valued given the other: to find the one that is
    surplus, value them in turn with :func:`at_ordinary_price` between.
    None when the horizon does not cover the hour or its ordinary price is
    not known.
    """
    priced = at_ordinary_price(slots, start, end, price_without)
    if priced is None:
        return None
    fixed = replace(
        settings,
        terminal_mode=TERMINAL_MODE_FIXED,
        terminal_rate=_terminal_rate(priced, settings),
    )
    free = with_free_window(slots, start, end)
    return (
        optimise(priced, start_soc, battery, grid, fixed).net_cost
        - optimise(free, start_soc, battery, grid, fixed).net_cost
    )


def aware(value: Any) -> datetime | None:
    """A moment from an entity attribute; None unless it carries a timezone."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


# ---------------------------------------------------------------------------
# The wheel of fortune and the weekly scratchcard
# ---------------------------------------------------------------------------

OCTOPLUS_MARK = "_octoplus_"
SCRATCH_NEW = "new"
SCRATCH_LAST = "last"
# A card still waiting this close to its end is mentioned once more.
SCRATCH_LAST_CALL = timedelta(hours=4)
# Nothing that can wait is sent to a phone, or done and then reported to
# one, outside these local hours.
SOCIABLE_HOURS = (8, 22)


def sociable(local_now: datetime) -> bool:
    """Whether ``local_now`` is a fit time for a message that can wait."""
    return SOCIABLE_HOURS[0] <= local_now.hour < SOCIABLE_HOURS[1]


def account_stems(entity_ids: list[str]) -> list[str]:
    """The Octopus account behind each entity, as the start of its entity ids.

    ``event.octopus_energy_a_1234_octoplus_power_up_events`` gives
    ``octopus_energy_a_1234``; the account's other entities are found from it.
    """
    stems: list[str] = []
    for entity_id in entity_ids:
        _, _, name = str(entity_id).partition(".")
        stem, mark, _ = name.partition(OCTOPLUS_MARK)
        if mark and stem and stem not in stems:
            stems.append(stem)
    return stems


def spins_left(value: Any) -> int:
    """Spins a wheel sensor reports; none when it reports nothing readable."""
    try:
        return max(int(float(value)), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def spin_outcome(result: Any, entity_id: str) -> tuple[bool, int | None]:
    """Whether a spin's answer shows it reached the wheel, and what it won.

    Answers are keyed by entity; an empty one reached no entity at all.
    """
    if not isinstance(result, dict) or not result:
        return False, None
    answer = result.get(entity_id)
    if answer is None:
        answer = next(iter(result.values()))
    prize = answer.get("prize_value") if isinstance(answer, dict) else None
    try:
        return True, int(float(prize))
    except (TypeError, ValueError, OverflowError):
        return True, None


def scratchcard_stage(now: datetime, ends: datetime, told: str | None) -> str | None:
    """Which reminder a waiting scratchcard is due, if any.

    Once when it appears and once near its end; a card first seen near its
    end gets the one message, not both.
    """
    if ends <= now:
        return None
    if ends - now <= SCRATCH_LAST_CALL:
        return None if told == SCRATCH_LAST else SCRATCH_LAST
    return None if told else SCRATCH_NEW
