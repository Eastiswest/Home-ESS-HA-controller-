"""Cost-minimising battery dispatch by dynamic programming.

Why dynamic programming rather than linear programming: DP needs no external
solver (nothing to install, nothing to break on a Raspberry Pi), it handles the
awkward parts of a real tariff exactly -- negative Agile prices, export caps,
curtailment, round-trip losses, a wear allowance -- and it is trivially
deterministic. The cost of that is discretising the battery into levels, which
for a domestic pack is a rounding error next to forecast uncertainty.

The key structural insight that makes it fast in pure Python: the cost of a slot
depends only on *how much the battery charged or discharged*, never on the
absolute state of charge it started from. So for each slot we price every
possible energy delta once, then the DP sweep over levels is pure addition.
With a 36-hour horizon and 60 levels that is well under 100k operations.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime

from ..const import (
    TERMINAL_MODE_FIXED,
    TERMINAL_MODE_HORIZON_MEAN,
    TERMINAL_MODE_HORIZON_MEDIAN,
    TERMINAL_MODE_REPLACEMENT,
    TERMINAL_MODE_ZERO,
)
from ..models import (
    BatterySpec,
    GridSpec,
    HorizonSlot,
    Plan,
    PlanSlot,
    SlotAction,
)

_LOGGER = logging.getLogger(__name__)

EPS = 1e-6
INF = math.inf

# Below this the usable window is too small to dispatch meaningfully, and the
# level discretisation would produce nonsense. Treat it as a misconfiguration.
MIN_USABLE_KWH = 0.05

# The smallest purchase worth putting the inverter into Manual mode for, unless
# the settings say otherwise. Below this a forced charge costs a mode change and
# six register writes to acquire a few pence of electricity. At 0.15 a real plan
# wrapped four 0.16 kWh trickles around one 2.9 kWh charge to save 0.3p in
# total; the energy is simply planned into the neighbouring slot instead.
MIN_GRID_CHARGE_KWH = 0.5

# The smallest solar surplus worth refining the whole level grid to be able to
# store. Thirty watt-hours is barely a penny even at the top of the tariff, and
# chasing it would multiply the sweep's cost for less than the rounding on the
# price it saves.
MIN_USEFUL_SURPLUS_KWH = 0.03

# The most a self-use discharge may overshoot the house by as level rounding: one
# level of the grid, capped so a coarse grid cannot invent a whole level of
# phantom discharge. Beyond the cap the sliver is bought instead.
MAX_DISCHARGE_SLACK_KWH = 0.05

# Below this share of the pack, the SoC limits have made the battery a spectator and
# the plan is worth almost nothing -- but it is still a *valid* plan, so nothing used
# to say so. A real install ran with Minimum charge at 90% against a maximum of 95%,
# leaving 1.1 kWh of a 22 kWh pack: the evening ran off the grid at 45p with the SoC
# line pinned flat, and the plan reported "Saves 1p vs self-use" with a straight face.
# The setting was the cause and the plan was the only place anyone was looking.
CRAMPED_WINDOW_SHARE = 0.15

# How far ahead the solar headroom reserve looks for sun that has not arrived.
#
# Long enough to cover the rest of a day's generation from any morning slot,
# short enough that tomorrow's sun cannot justify holding charge back today --
# by tomorrow the plan will have been rebuilt a hundred times.
SOLAR_RESERVE_LOOKAHEAD_HOURS = 12.0

# Prices within this of the horizon's lowest count as the same cheap window,
# and a horizon whose prices all sit within it has no window at all.
FILL_WINDOW_PRICE_EPS = 0.01

# The most of the usable window the reserve may withhold from grid charging.
#
# The reserve is sized from measured forecast error, and on a small pack a bad
# forecast week could otherwise hold most of the battery hostage to sun that
# might arrive: a 10 kWh pack behind a 5 kW array with a 0.25 kWh/slot measured
# miss would reserve over half its capacity. Above this share, being wrong about
# the sun costs less than being forbidden to buy -- the trade the reserve exists
# to make has inverted, so it is capped rather than trusted.
SOLAR_RESERVE_MAX_SHARE = 0.4

# A planning cushion is insurance against the forecast running heavy, and it
# is priced as insurance rather than enforced as a floor. Every kWh the plan
# discharges *into* the cushion costs this share of the slot's import price on
# top of the energy: cheap enough that a dear evening is still served from the
# cushion when the house needs it, dear enough that the next cheap slot buys it
# back. Charged on the discharge, once per kWh, and never on merely being
# below the line: priced per half-hour it paid to hold off until the end of
# the evening, and the plan issued holds at 30p to do so. Enforced as a hard
# floor it showed the house buying at 30p while the battery sat on ten points
# it was "protecting", which is the hoarding the cushion exists to prevent.
CUSHION_SHORTFALL_SHARE = 0.10

# Released ahead of free electricity: the one time a carried cushion costs real
# money is when the pack could have been paid to fill and the cushion was
# occupying the room, so for the half-day leading into such a window there is
# no cushion at all.
CUSHION_RELEASE_HOURS = 12.0
CUSHION_RELEASE_PRICE = 0.0


@dataclass(slots=True)
class OptimiserSettings:
    """Knobs that shape the optimisation but are not physical limits."""

    soc_levels: int = 60
    terminal_mode: str = TERMINAL_MODE_REPLACEMENT
    terminal_rate: float = 0.0
    """Price in minor units per kWh used when ``terminal_mode`` is fixed."""
    terminal_weight: float = 1.0
    """Scales the value placed on energy left at the end of the horizon."""

    refill_price: float | None = None
    """What a kWh will cost to put back after the horizon, in minor units.

    Read from a price outlook or the tariff's recent history by the caller.
    Used by ``replacement_cost`` in place of the horizon's own cheap end, which
    assumes tomorrow's refill is as cheap as the cheapest slot it can see --
    the one assumption a volatile tariff breaks. ``None`` keeps the tail rule.
    """

    stock_days: float = 2.0
    """Days of forecast shortfall worth crediting at the horizon end.

    Stock carried out of the horizon is spent over the following days, and a
    dear spell runs for more than one of them; two days of shortfall is the
    whole usable pack in winter and next to nothing in summer.
    """

    hold_min_benefit: float = 0.5
    """The least a hold must save over its slot, in minor units, to be issued.

    A hold is a decision to buy the house's load rather than spend charge worth
    more later. Right to the penny, it is wrong to the register: every hold is
    two writes in and two out, and on some inverters the floor write is what
    latches the battery. Below this saving the slot is planned as self-use.
    """

    min_grid_charge_kwh: float = MIN_GRID_CHARGE_KWH
    """The smallest grid purchase a slot may be planned to make on its own."""

    floor_cushion_kwh: float = 0.0
    """Charge the plan aims to keep above the floor, in kWh.

    Priced, not enforced: see ``CUSHION_SHORTFALL_SHARE``. The inverter is still
    allowed down to its reserve in self-use, so when the forecast runs heavy
    the house draws on the cushion rather than the grid. Zero plans to the bare
    minimum, which is the default.
    """

    fill_price: float | None = None
    """Fill the pack whenever the import price is at or below this, whatever
    the forecast. None leaves it off, which is the default.

    On a scheduled tariff the cheap window comes round every day at the same
    price, so a kWh bought and not used is simply one fewer to buy tomorrow;
    a kWh not bought and needed is bought at the day rate. Set to the
    schedule's cheapest rate, the plan aims for the ceiling through every
    window at that rate or below, less the room the forecast sun needs
    afterwards. Off, the plan buys what the forecast says it needs, which is
    right wherever tomorrow's price is unknown.
    """

    solar_headroom_error_kwh: float = 0.0
    """Measured solar forecast error per slot, in kWh.

    Sets how much room to keep free for the sun to beat its own forecast before
    filling the pack from the grid. Zero disables the reserve entirely, which is
    the default: without a measurement there is nothing to size it from, and
    guessing would hold charge back for no reason.
    """

    def clamped_levels(self) -> int:
        # Below ~20 levels the plan gets visibly blocky; above ~150 the runtime
        # stops being worth the extra precision.
        return int(min(max(self.soc_levels, 20), 150))


@dataclass(slots=True)
class _Flow:
    """Energy flows and cost resulting from one candidate battery delta."""

    charge_ac_kwh: float
    discharge_ac_kwh: float
    grid_import_kwh: float
    grid_export_kwh: float
    curtailed_kwh: float
    cost: float
    action: SlotAction


def _price_delta(
    slot: HorizonSlot,
    delta_kwh: float,
    battery: BatterySpec,
    grid: GridSpec,
    slack_kwh: float = 0.0,
    min_grid_charge_kwh: float = MIN_GRID_CHARGE_KWH,
) -> _Flow | None:
    """Price a single candidate battery energy change for one slot.

    ``delta_kwh`` is measured at the cells: positive charges, negative
    discharges. Returns ``None`` when the delta violates a hard limit.

    ``slack_kwh`` lets a discharge overshoot the house by up to one grid level
    without counting as export. The inverter lands on the load exactly; the
    level grid cannot, and forcing every self-use slot to round down bought a
    sliver at the half-hour's price every time, biasing plans towards holds.
    """
    hours = slot.duration_hours
    if hours <= 0:
        return None

    if delta_kwh > EPS:
        # Losses mean the AC side must supply more than the cells receive.
        charge_ac = delta_kwh / battery.charge_efficiency
        discharge_ac = 0.0
        if charge_ac > battery.max_charge_kw * hours + EPS:
            return None
    elif delta_kwh < -EPS:
        # ...and the AC side receives less than the cells give up.
        discharge_ac = -delta_kwh * battery.discharge_efficiency
        charge_ac = 0.0
        if discharge_ac > battery.max_discharge_kw * hours + EPS:
            return None
    else:
        charge_ac = 0.0
        discharge_ac = 0.0

    pv = slot.pv_kwh
    load = slot.load_kwh
    surplus = pv - load if pv > load else 0.0
    deficit = load - pv if load > pv else 0.0

    if charge_ac > EPS and not grid.allow_grid_charge and charge_ac > surplus + EPS:
        return None

    # A charge that needs a *sliver* from the grid is not worth having.
    #
    # Any grid contribution at all, however small, makes the slot a forced charge:
    # the inverter goes into Manual mode for the full half-hour to acquire it. A real
    # plan bought 0.05 kWh at 36.6p -- under two pence -- and paid for it with a mode
    # change, at a price near the top of the day, while the array was still producing.
    # Rejecting those transitions leaves the optimiser to pick either a purely solar
    # charge or a purchase big enough to justify the trouble; ``delta = 0`` is always
    # available, so nothing can deadlock.
    from_grid = charge_ac - surplus
    if charge_ac > EPS and EPS < from_grid < min_grid_charge_kwh:
        return None

    if (
        discharge_ac > EPS
        and not grid.allow_battery_export
        and discharge_ac > deficit + slack_kwh + EPS
    ):
        # The battery may cover the house but must not push into the grid.
        return None

    net = load + charge_ac - discharge_ac - pv

    if charge_ac > EPS and net > grid.import_limit_kw * hours + EPS:
        # Only reject when *we* caused the overshoot; a house load that exceeds
        # the connection limit on its own is not something we can plan away.
        return None

    grid_import = net if net > 0.0 else 0.0
    raw_export = -net if net < 0.0 else 0.0
    # Rounding slack is neither exported nor curtailed: the inverter discharges
    # a few watt-hours less. Wear is charged on the whole delta, so the sweep
    # rounds this way only when a sliver of import would cost more.
    if slack_kwh > 0.0 and discharge_ac > EPS and raw_export > 0.0:
        raw_export -= min(raw_export, discharge_ac, slack_kwh)

    # Grid outflow is capped by the connection limit whether or not it earns
    # anything, and only *generation* can be curtailed: turning the array down is
    # possible, but battery discharge has to go somewhere. So the surplus a slot
    # cannot deliver must be absorbable by backing off PV, or the transition is
    # simply not achievable.
    # Refusing to export means the energy does not leave, not that it leaves for
    # nothing. Treating the permission as a price of zero was the wrong reading of
    # it: the plan happily pushed surplus and battery charge to the grid while the
    # switch said Export: off, and the only visible consequence was that it earned
    # nothing. With no capacity to export into, surplus has to be curtailed at the
    # array instead -- and a battery discharge bigger than the array could absorb
    # becomes infeasible, which is the physically honest answer.
    export_capacity = max(grid.export_limit_kw * hours, 0.0) if grid.allow_export else 0.0
    export_price = slot.export_price if grid.allow_export else 0.0

    if raw_export <= 0.0:
        grid_export = 0.0
        curtailed = 0.0
    else:
        if export_price < 0.0:
            # Being charged to export: shed as much as the array allows and only
            # deliver what cannot be shed.
            curtailed = min(raw_export, pv)
            grid_export = raw_export - curtailed
        else:
            # Earning, or earning nothing. Either way the energy leaves, up to
            # the connection limit; the remainder has to come off the array.
            grid_export = min(raw_export, export_capacity)
            curtailed = raw_export - grid_export
        if grid_export > export_capacity + EPS:
            return None
        if curtailed > pv + EPS:
            # More surplus than the array could account for, which means the
            # battery is being asked to discharge past the export limit.
            return None

    # A negative export price makes this a cost rather than revenue, which the
    # sign handles on its own.
    cost = grid_import * slot.import_price - grid_export * export_price
    # Giving generation away earns nothing and costs nothing, so on an
    # import-only site the objective was exactly indifferent between storing free
    # solar and losing it -- and an indifferent optimiser picks whichever branch
    # it happens to reach first. Both routes out count: curtailed at the array,
    # and exported at a price of zero, which is what an import-only tariff makes
    # of every surplus kWh. Weakly preferring to keep the energy costs nothing
    # real; the figure is far too small to outvote a genuine price or wear
    # difference, and only decides ties. A *negative* export price is already a
    # cost in its own right and needs no nudge.
    spilled = curtailed + (grid_export if export_price <= 0.0 else 0.0)
    cost += spilled * SPILL_TIE_BREAK
    # Wear allowance, charged on the way out. A full round trip of X kWh still
    # costs X * cycle_cost_per_kwh -- how users think about "cost per kWh
    # cycled" -- and it is how the performance report already books realised
    # wear, but *when* it is charged decides real behaviour at the margins.
    #
    # Charging half on entry priced the wrong counterfactual. The allowance
    # exists to price incremental cycling, and on a site whose load outruns its
    # array the energy taken in a paid session is not incremental: the house
    # consumes it within days, and the space it fills would have been charged
    # anyway, later, from something dearer. Entry-side wear made a -0.35p slot
    # stop at 89.5% because the payment covered only 64% of a half-wear the
    # pack was going to incur whichever source eventually filled it.
    #
    # Charged on discharge, the accounting follows the value: energy pays for
    # its cycling when it is spent, a paid fill is never refused for wear it
    # has not caused yet, and dump-to-reimport arbitrage still prices the full
    # round trip -- the dump pays it -- so a deep negative price must still
    # clear the whole allowance before deliberate churn is worth it.
    if delta_kwh < 0.0:
        cost += -delta_kwh * battery.cycle_cost_per_kwh

    if charge_ac > EPS:
        action = (
            SlotAction.CHARGE_SOLAR_ONLY
            if charge_ac <= surplus + EPS
            else SlotAction.CHARGE
        )
    elif discharge_ac > EPS:
        # Anything beyond the household's own shortfall needs a *forced*
        # discharge, whether or not the surplus earns anything. Requiring
        # grid_export here was a real bug: ahead of a negative-price window the
        # plan legitimately dumps charge to make headroom, and with no export
        # tariff that energy earns nothing -- so the slot was labelled self-use,
        # the inverter was left in self-use mode, and it discharged only enough
        # to cover the house. The headroom never materialised and the plan
        # silently failed to do the one thing it had decided to do.
        action = (
            SlotAction.DISCHARGE
            if discharge_ac > deficit + slack_kwh + EPS
            else SlotAction.SELF_USE
        )
    else:
        action = SlotAction.IDLE

    return _Flow(
        charge_ac_kwh=charge_ac,
        discharge_ac_kwh=discharge_ac,
        grid_import_kwh=grid_import,
        grid_export_kwh=grid_export,
        curtailed_kwh=curtailed,
        cost=cost,
        action=action,
    )


# A ceiling on the refined level count, so a tiny household load cannot turn the
# sweep into something that takes minutes.
#
# It was 240, chosen as "finer than any half-hour decision needs". That was wrong,
# and a real horizon showed how: a 22 kWh pack wanted 305 levels to be able to
# store its smallest afternoon surplus, got 240, and so could not represent a
# 57 Wh top-up. Three consecutive sunny half-hours were therefore unstorable, and
# rather than sit at 94.5% into a 68.7p evening the plan bought 0.27 kWh from the
# grid at 21.3p and spilled 0.30 kWh of free sun. Lifting the ceiling turned all
# five of those slots into solar charges and took 6p off a two-day horizon -- small
# money, but it happens every sunny day, and "why is it buying when the sun is
# out" is not a question a correct plan should provoke.
#
# 400 was still too coarse, and the same install showed it again in a way that is
# harder to dismiss. At 400 levels a step is 41 Wh, worth about a penny, and the
# *ordering* of purchases is decided by differences smaller than that: the plan
# bought 1.18 kWh in half-hours dearer than 22p while leaving room unused in
# half-hours at 20.9p and 21.3p an hour later. Buying dear while cheap sits idle
# is not a rounding artefact, it is the wrong answer, and it survives to the
# dashboard as "grid charge at 23.9p" with a full morning of cheaper slots below
# it. Re-run on that horizon: 400 levels cost 225.4p and bought 1.18 kWh dear;
# 1200 cost 214.3p and bought none. The remaining gain past 1200 is 1.8p for four
# times the work, so this is where it stops.
MAX_REFINED_LEVELS = 1200

# ...and a ceiling on the sweep's total work, because the level count alone does
# not bound it. Every level is priced against every transition reachable within a
# slot, and how many that is *also* scales with the resolution -- so the cost is
# quadratic, not linear. A small pack behind a large inverter can cross most of
# its own window in one half-hour, and there the two multiply: the same levels that
# are cheap on a 22 kWh pack are far dearer on a 5 kWh one, because each level is
# priced against nearly the whole window rather than a slice of it. So the budget,
# not the level ceiling, is what actually governs; the ceiling only stops a tiny
# household load asking for a resolution nobody needs.
#
# Sixty million transitions is what the ceiling above costs on a 22 kWh pack over
# a two-day horizon: measured at 1.9 seconds. The sweep runs in an executor on a
# five-minute cadence, so seconds are affordable and minutes are not -- a slow
# host can take several times that and still be nowhere near the next cycle. A
# 5 kWh pack behind the same inverter is held to about 600 levels by this budget,
# which is a finer grid in kWh than the 22 kWh pack gets.
MAX_SWEEP_TRANSITIONS = 60_000_000


def _refined_levels(
    slots: list[HorizonSlot], battery: BatterySpec, configured: int, finest: float
) -> int:
    """The finest grid that fits both the movement wanted and the work budget."""
    usable = battery.usable_kwh
    levels = min(math.ceil(usable / finest), MAX_REFINED_LEVELS)
    if levels <= configured or not slots:
        return configured
    hours = min(slot.duration_hours for slot in slots)
    if hours <= 0:
        return configured
    # The furthest the battery can move in one slot, at the cells, which is what
    # sets how many transitions each level has to be priced against.
    reach = max(
        battery.max_charge_kw * hours * battery.charge_efficiency,
        battery.max_discharge_kw * hours / battery.discharge_efficiency,
    )
    while levels > configured:
        span = min(int(reach / (usable / levels)), levels) * 2 + 1
        if len(slots) * (levels + 1) * span <= MAX_SWEEP_TRANSITIONS:
            break
        levels -= max(levels // 20, 1)
    return max(levels, configured)


# Charged per kWh of generation the plan expects to give away for nothing --
# curtailed at the array, or exported at a price of zero -- purely to break ties
# in favour of keeping it. A hundredth of a penny is far below any real price or
# wear difference, so it can never outvote the economics.
SPILL_TIE_BREAK = 0.01


# Where on the horizon's price distribution stored energy is valued.
#
# ``replacement_cost`` uses the cheap end, because what a leftover kWh is worth is
# what it costs to put back. A low percentile rather than the bare minimum so a
# single free or negative half-hour cannot collapse the valuation to nothing.
TERMINAL_REPLACEMENT_FRACTION = 0.10

# ...and measured over the *tail* of the horizon, not all of it. The refill would
# happen after the horizon ends, so the prices that matter are the ones nearest
# that point. Reading the cheap end of the whole horizon is circular: on a day
# with a negative-price window it values stored energy at the very bargain it is
# currently exploiting, concludes energy is worthless, and declines to be paid to
# fill the battery. At least this many slots, so a short horizon still averages
# over something.
TERMINAL_TAIL_MIN_SLOTS = 6

# Half-hours in a day, for the windows that look "one day back from the end".
SLOTS_PER_DAY = 48
TERMINAL_MEDIAN_FRACTION = 0.5


def percentile(values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile, so a short horizon still gives an answer."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = min(max(fraction, 0.0), 1.0) * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _smallest_useful_move(
    slots: list[HorizonSlot], battery: BatterySpec, grid: GridSpec
) -> float | None:
    """The finest cell-side movement the plan needs to be able to represent.

    Two things cap a move at a size the level grid may be too coarse to express,
    and a capped move that cannot be expressed is simply never made.

    *Discharge* is capped by the household's own demand wherever the site may not
    push the battery into the grid: the energy would have nowhere else to go, so
    a level step larger than a half-hour's deficit makes every discharge
    transition infeasible and freezes the battery.

    *Charging* is capped by the solar surplus. This used to be free of any such
    cap -- a charge slightly larger than the surplus could always be topped up
    from the grid -- but ``MIN_GRID_CHARGE_KWH`` withdrew that escape. A charge
    needing only a sliver from the grid is now rejected outright, so a surplus
    smaller than one level can be stored neither on its own nor with a top-up,
    and is spilled instead. A real plan showed two consecutive half-hours with
    0.06 and 0.07 kWh of surplus against a 0.069 kWh step: both were given away
    because the only representable alternative was a 0.15 kWh purchase at 45p.

    Returns ``None`` when nothing constrains it, meaning the configured
    resolution stands.
    """
    limits: list[float] = []

    # Both permissions bind here, and checking only one of them left the bug
    # half-fixed. ``allow_battery_export`` is the direct statement that the
    # battery may not push to the grid; ``allow_export`` withdraws the export
    # capacity entirely, which caps battery discharge at the household demand just
    # as hard. A site with export refused but battery-export nominally allowed --
    # the ordinary import-only configuration -- kept the coarse grid and stayed
    # frozen, so the plan bought the house's power through the evening peak while
    # sitting on a charged battery.
    if not (grid.allow_battery_export and grid.allow_export):
        deficits = [
            (slot.load_kwh - slot.pv_kwh) / battery.discharge_efficiency
            for slot in slots
            if slot.load_kwh - slot.pv_kwh > EPS
        ]
        if deficits:
            limits.append(min(deficits))

    # Measured at the cells, because that is what a level step measures: the
    # surplus is what the AC side can offer, and only part of it arrives.
    #
    # Surpluses too small to be worth a penny are ignored rather than allowed to
    # drive the resolution: they would pin the grid to its ceiling on every sunny
    # horizon and buy nothing for it.
    surpluses = [
        (slot.pv_kwh - slot.load_kwh) * battery.charge_efficiency
        for slot in slots
        if slot.pv_kwh - slot.load_kwh > MIN_USEFUL_SURPLUS_KWH
    ]
    if surpluses:
        limits.append(min(surpluses))

    return min(limits) if limits else None


def _hold_value(
    values: list[float],
    level: int,
    levels: int,
    step: float,
    battery: BatterySpec,
    span: int,
    risk_at_cells: float = 0.0,
) -> float | None:
    """What the next kWh out of the battery is worth, in price units.

    The slope of the cost-to-go is the shadow price of stored energy at the
    cells: how much cheaper the rest of the horizon becomes for having more
    charge. Delivering a kWh of it to the house costs more than a kWh of that,
    because the discharge loses efficiency on the way out and wears the pack, and
    both belong in the comparison -- the sweep charges them on every real
    discharge, so leaving them out would answer a different question from the one
    the optimiser asked itself.

    Measured over ``span`` levels *below* the planned charge rather than across a
    single one. The question being asked is what an unforecast load would cost,
    and an oven is not a marginal quantity: a true marginal value can be near
    zero at the top of a pack that free sun is about to refill, while a kilowatt
    hour out of it is worth a great deal more. Reading the slope across the
    energy the battery could actually deliver in one half-hour is the honest
    scale for the decision, and errs towards protecting the charge, because the
    cost-to-go flattens as the pack fills.

    The result is directly comparable with an import price: above it, the charge
    is worth more later than the grid costs now and should be protected; at or
    below it, the battery is the cheaper source and should be left available.

    ``risk_at_cells`` is what the sweep charged, per kWh, for discharging this
    charge over and above the energy: the cushion's insurance price. The slope
    does not contain it, because the slope is read off the branch that kept
    the charge, so a hold the sweep chose for the cushion would otherwise be
    valued at exactly the import price and never issued.

    ``None`` when no slope can be read -- an unreachable level, or a grid with no
    room on either side.
    """
    if step <= 0 or levels <= 0:
        return None
    low = max(level - max(span, 1), 0)
    high = level
    if low == high:
        # Sitting on the floor: nothing below to read, so take the step above.
        high = min(level + 1, levels)
        if low == high:
            return None
    below, above = values[low], values[high]
    if below == INF or above == INF:
        return None
    at_cells = (below - above) / ((high - low) * step)
    # Full wear, matching what the sweep charges an actual discharge now that
    # the allowance is booked entirely on the way out.
    return (
        at_cells + risk_at_cells + battery.cycle_cost_per_kwh
    ) / battery.discharge_efficiency


def hold_is_worthwhile(
    import_price: float,
    hold_value: float | None,
    deficit_kwh: float,
    min_benefit: float,
) -> bool:
    """Whether protecting the charge through this slot is worth a hold.

    Two tests, both applied at the plan and again at the write. The charge must
    be worth more later than the grid costs now, or the battery is the cheaper
    source and stays available. And where the house has a forecast shortfall,
    the saving over the slot -- that shortfall at the margin -- must reach
    ``min_benefit``, or the hold costs more in register writes and latch risk
    than it earns. A slot the sun already covers buys nothing under a hold, so
    the hold is free protection against a load nobody forecast and only the
    margin decides it. An unknown hold value keeps the plan's own decision.
    """
    if hold_value is None:
        return True
    margin = hold_value - import_price
    if margin <= 0.0:
        return False
    if deficit_kwh <= 0.0:
        return True
    return margin * deficit_kwh >= min_benefit


def _terminal_rate(slots: list[HorizonSlot], settings: OptimiserSettings) -> float:
    """Value per kWh assigned to energy still in the battery at horizon end.

    Without this the optimiser would empty the battery into the final slot,
    because energy has no value once the horizon stops.

    Valuing it at the horizon *mean* was a real and expensive mistake. On a peaky
    tariff the mean is dragged above almost every price on the horizon by a
    handful of evening half-hours: an Agile day averaging 25p is 16-21p for most
    of its length, so stored energy got booked at more than nearly every slot cost
    and buying looked profitable almost everywhere. The optimiser filled the pack
    and sat on it, and because an import-only site can empty a battery no faster
    than the house consumes, it bought far more than it could ever spend -- the
    house ran off the grid at 30p to protect a hoard bought at 21p. The profit was
    in the terminal credit, which is imaginary: the horizon rolls forward and that
    energy is never actually cashed in.

    The median was a large improvement and still not right. What a leftover kWh is
    worth is not what a typical half-hour costs -- it is what it costs to *put
    back*, which is the cheap end of the horizon. Replayed against a real
    twenty-four hour horizon from a working install, the median valuation bought
    7.7 kWh and spent 149p; valuing the remainder at the cheap end bought 1.4 kWh
    and spent 39p, ending the day at much the same charge. The 110p difference was
    energy bought at a premium to sit in the pack.

    ``replacement_cost`` therefore takes a low percentile of the *tail* of the
    horizon: the cheap end, but not the bare minimum, so a single free half-hour
    cannot collapse the valuation to nothing -- and the tail rather than the whole
    horizon, because the refill happens after the horizon ends and reading the
    cheap end of the whole thing is circular. Measured over everything, a day with
    a negative-price window values stored energy at the very bargain it is
    exploiting, decides energy is worthless, and declines to be paid to fill the
    battery. ``horizon_median`` and ``horizon_mean`` remain selectable.

    Clamped at zero. On a heavily negative day the horizon rate can itself go
    negative, which would make stored energy a *liability* and drive the plan to
    empty the pack at the horizon end for no reason. Energy in a battery is never
    worth less than nothing: you are never obliged to pay to keep it.
    """
    if settings.terminal_mode == TERMINAL_MODE_ZERO:
        return 0.0
    if settings.terminal_mode == TERMINAL_MODE_FIXED:
        return max(settings.terminal_rate, 0.0)
    if (
        settings.terminal_mode == TERMINAL_MODE_REPLACEMENT
        and settings.refill_price is not None
    ):
        # The refill will happen after the horizon; an outlook of those days
        # says what it will cost better than the cheap end of this one does.
        return max(settings.refill_price, 0.0)
    if not slots:
        return 0.0
    prices = [s.import_price for s in slots]
    if settings.terminal_mode == TERMINAL_MODE_HORIZON_MEAN:
        return max(sum(prices) / len(prices), 0.0)
    if settings.terminal_mode == TERMINAL_MODE_HORIZON_MEDIAN:
        return max(percentile(prices, TERMINAL_MEDIAN_FRACTION), 0.0)
    tail = prices[-max(len(prices) // 2, TERMINAL_TAIL_MIN_SLOTS) :]
    return max(percentile(tail, TERMINAL_REPLACEMENT_FRACTION), 0.0)


def _terminal_energy_cap(slots: list[HorizonSlot], days: float = 1.0) -> float:
    """How much of the battery's charge is worth crediting at the horizon end.

    The price of leftover energy was never the real problem; the *quantity* was.
    Whatever rate is chosen, crediting the whole pack assumes every kWh in it will
    eventually be needed -- and on a site whose array nearly covers its load, it
    will not. Tomorrow's sun displaces it. A real horizon from a working install
    showed the plan buying 7.7 kWh for 149p against 8p for doing nothing, because
    energy it would never use was booked at a typical half-hourly price.

    So the credit is capped at the shortfall the site is actually forecast to have:
    load it cannot meet from the array over the last day of the horizon. In winter,
    with no solar, that is the whole pack and the valuation is unchanged. In summer
    it is close to nothing, and the plan stops buying what the sun will give it.

    Measured over the last ``days`` of the horizon rather than the whole of it
    because that is the part that speaks to what happens after it ends.

    Reads the slots as given. Any allowance for the forecast being wrong is applied
    once, where the horizon is built, so that the energy balance and this cap cannot
    disagree about how heavy the evening is.
    """
    if not slots:
        return 0.0
    span = max(round(max(days, 0.0) * SLOTS_PER_DAY), 1)
    window = slots[-min(len(slots), span) :]
    return max(sum(s.load_kwh - s.pv_kwh for s in window), 0.0)


def _cushion_levels(
    slots: list[HorizonSlot],
    settings: OptimiserSettings,
    grid: GridSpec,
    levels: int,
    step: float,
) -> list[int]:
    """The level the cushion reaches up to, per slot.

    The cushion level everywhere, except in the slots leading into a window
    priced at or below ``CUSHION_RELEASE_PRICE``: there it is nothing, so the
    house drains the cushion through the evening and the pack arrives at the
    paid-to-fill window with the room to use it. No release on a site that may
    not charge from the grid: the room would be made and nothing could fill it.
    """
    cushion = max(settings.floor_cushion_kwh, 0.0)
    if cushion <= 0.0 or step <= 0.0 or not slots:
        return [0] * len(slots)
    level = min(math.ceil(cushion / step - EPS), levels)
    if not grid.allow_grid_charge:
        return [level] * len(slots)
    floors: list[int] = []
    for index, first in enumerate(slots):
        released = False
        for slot in slots[index:]:
            ahead = (slot.start - first.start).total_seconds() / 3600.0
            if ahead >= CUSHION_RELEASE_HOURS:
                break
            if slot.import_price <= CUSHION_RELEASE_PRICE:
                released = True
                break
        floors.append(0 if released else level)
    return floors


def _solar_headroom_levels(
    slots: list[HorizonSlot],
    battery: BatterySpec,
    settings: OptimiserSettings,
    levels: int,
    step: float,
) -> list[int]:
    """The highest level each slot may fill to *from the grid*, per slot.

    Solar is never capped by this: the whole purpose is to keep room free for
    the array, so blocking the array would be self-defeating. Only purchases are
    held below the ceiling, and only while there is still sun ahead of them.

    Why it exists. The plan sizes the morning's purchase so that the forecast
    afternoon surplus exactly tops the pack to its limit -- correct arithmetic on
    a forecast, and a coin flip in practice. On a real install two consecutive
    afternoons produced 0.78 kWh and 2.31 kWh of spare sun against forecasts of
    1.66 and 1.37: the right place to stop buying was 91% one day and 84% the
    next, and the plan chose 91% on the day that wanted 84%. The morning's
    generation had already run 32% ahead of forecast by nine o'clock.

    The error is asymmetric, which is what makes reserving worthwhile. Buying too
    much costs the electricity *and* spills the generation it displaced. Buying
    too little costs the difference between this half-hour's price and the price
    of topping up later in the day -- two or three pence a kWh, not forty.

    A negative price inverts that asymmetry, so no ceiling applies there. Being
    paid to fill beats leaving room for sun that spills at nothing, and a real
    plan showed the failure plainly: five slots bought at up to -1.6p at the full
    rate, then the last negative slot throttled to a trickle to keep 1.8 kWh of
    paid-for room empty for the afternoon array.

    The reserve is the peak the battery would climb to on forecast sun alone,
    plus the measured forecast error over the daylight still to come. Both terms
    are measurements rather than guesses, and both fall to nothing as the light
    goes, so the ceiling lifts by itself in the evening.
    """
    error = max(settings.solar_headroom_error_kwh, 0.0)
    if error <= 0.0 or not slots:
        return [levels] * len(slots)

    ceilings: list[int] = []
    for index, first in enumerate(slots):
        if first.import_price < 0.0:
            ceilings.append(levels)
            continue
        run = 0.0
        peak = 0.0
        daylight = 0
        for slot in slots[index:]:
            ahead = (slot.start - first.start).total_seconds() / 3600.0
            if ahead >= SOLAR_RESERVE_LOOKAHEAD_HOURS:
                break
            run += slot.pv_kwh - slot.load_kwh
            peak = max(peak, run)
            if slot.pv_kwh > 0.0:
                daylight += 1
        reserve = min(
            peak + error * daylight,
            battery.usable_kwh * SOLAR_RESERVE_MAX_SHARE,
        )
        if reserve <= 0.0:
            ceilings.append(levels)
            continue
        ceilings.append(max(levels - int(reserve / step), 0))
    return ceilings


def _fill_targets(
    slots: list[HorizonSlot],
    battery: BatterySpec,
    grid: GridSpec,
    settings: OptimiserSettings,
    levels: int,
    step: float,
) -> list[int]:
    """The level each cheap slot is filling towards, or -1 outside a window.

    A cheap slot is one at or below the fill price; a free half-hour from a
    grid session is cheap too, and fills. Each carries the ceiling less the
    peak the forecast sun would lift the pack to from here on, counted to the
    end of the horizon and not merely to the next window: a window can top
    the pack up, it cannot take anything out, so sun on the far side of one
    still needs its room kept. Only the surplus counts, so a morning that
    drains the pack before the sun arrives frees that much room by itself,
    and sun arriving inside a window is room the slots before it leave. Load
    in a cheap slot is no drain, since the grid carries it there. A later slot
    that is cheaper still -- a free hour after a night at the low rate -- is
    counted like sun, for what it can charge: filled to the top at the night
    rate, the pack had room for only what the morning used, and the rest of
    the free hour was turned away. With grid charging refused there is
    nothing to fill with, and a horizon that is cheap throughout has no
    window.
    """
    none = [-1] * len(slots)
    if settings.fill_price is None or not slots or not grid.allow_grid_charge:
        return none
    cheap = [
        slot.import_price <= settings.fill_price + FILL_WINDOW_PRICE_EPS for slot in slots
    ]
    if all(cheap) or not any(cheap):
        return none
    targets = list(none)
    for index, is_cheap in enumerate(cheap):
        if not is_cheap:
            continue
        run = 0.0
        peak = 0.0
        own_price = slots[index].import_price
        same_run = True
        for later, slot in enumerate(slots[index + 1 :], index + 1):
            net = slot.pv_kwh - slot.load_kwh
            same_run = same_run and cheap[later]
            # Not in this slot's own run: there the sweep already leaves the
            # charging to the last slots, and counted here as well the room
            # was left twice.
            if not same_run and slot.import_price < own_price - FILL_WINDOW_PRICE_EPS:
                # What the charger and the connection can put in, sun included.
                hours = slot.duration_hours
                net = min(
                    battery.max_charge_kw * hours, grid.import_limit_kw * hours + net
                )
            if cheap[later]:
                net = max(net, 0.0)
            # Stored sun pays its way in; a drain pays its way out, and no
            # faster than the inverter can deliver it -- the rest of a heavy
            # morning is bought, and frees no room.
            if net > 0.0:
                run += net * battery.charge_efficiency
            else:
                drain = min(-net, battery.max_discharge_kw * slot.duration_hours)
                run -= drain / battery.discharge_efficiency
            peak = max(peak, run)
        target = levels - math.ceil(peak / step - EPS)
        # Room for the whole pack is no window at all: the sun fills it, and
        # free charge serves the house in the window as well as anywhere.
        targets[index] = target if target > 0 else -1
    return targets


def _terminal_terms(
    slots: list[HorizonSlot], battery: BatterySpec, settings: OptimiserSettings
) -> tuple[float, float]:
    """``(value per kWh, credit cap)`` for this horizon's terminal valuation."""
    rate = _terminal_rate(slots, settings) * settings.terminal_weight
    # Only the energy that survives the inverter on the way out has value, and
    # it pays its wear on the way out too: the sweep books the allowance on
    # every discharge, so a kWh credited without it was worth more left in the
    # pack than spent, and at a 10p allowance a 4p spread bought 7 kWh to sit
    # there. Clamped at zero: a pack is never a liability.
    value = rate * battery.discharge_efficiency - battery.cycle_cost_per_kwh
    return max(value, 0.0), _terminal_energy_cap(slots, settings.stock_days)


def terminal_value(
    slots: list[HorizonSlot],
    battery: BatterySpec,
    settings: OptimiserSettings,
    soc: float,
) -> float:
    """What the charge left at ``soc`` is worth once the horizon ends.

    Public because it is the other half of :attr:`Plan.net_cost`. Comparing two
    plans on realised cost alone ranks them by how empty they arrive, so both
    sides have to be credited for what they are still holding -- and credited the
    same way, or the comparison measures the valuation rather than the plans.
    ``optimise`` does that below for its own self-use check; anything else
    comparing plans needs the identical sum, and needs it from here rather than
    from a second copy that can drift out of step with this one.
    """
    value_per_kwh, cap = _terminal_terms(slots, battery, settings)
    return min(battery.soc_to_energy(soc), cap) * value_per_kwh


def optimise(
    slots: list[HorizonSlot],
    start_soc: float,
    battery: BatterySpec,
    grid: GridSpec,
    settings: OptimiserSettings | None = None,
    created: datetime | None = None,
) -> Plan:
    """Return the least-cost dispatch plan across ``slots``."""
    settings = settings or OptimiserSettings()
    created = created or (slots[0].start if slots else datetime.now())

    plan = Plan(created=created)
    if not slots:
        plan.reason = "No tariff data available for the horizon"
        plan.infeasible = True
        return plan

    usable = battery.usable_kwh
    if usable < MIN_USABLE_KWH:
        plan.reason = f"Usable capacity is only {usable:.3f} kWh; check the SoC limits"
        plan.infeasible = True
        return plan

    levels = settings.clamped_levels()
    step = usable / levels
    # The level grid has to be fine enough to express the single most important
    # move on an import-only site: covering the house from the battery. It was
    # not, and the consequence was severe.
    #
    # A site that may not export can only discharge as much as the house is
    # using, so a transition whose discharge exceeds that half-hour's demand is
    # rejected as infeasible -- the energy would have nowhere to go. With sixty
    # levels over an 18 kWh window each step is ~0.3 kWh, and a house drawing
    # 0.5 kW uses 0.25 kWh in a half-hour. Every discharge transition was
    # therefore illegal and the battery was frozen: the plan sat on a full pack
    # and bought the load at the evening peak, because *buying* was the only move
    # the grid could represent. Refining the grid to the smallest useful movement
    # fixes it without making the sweep expensive.
    finest = _smallest_useful_move(slots, battery, grid)
    if finest is not None and step > finest:
        levels = _refined_levels(slots, battery, levels, finest)
        step = usable / levels
    n = len(slots)

    start_energy = battery.soc_to_energy(start_soc)
    # Floored, not rounded. Rounding to the nearest level can start the plan up
    # to half a level *above* where the battery actually is, so the plan spends
    # energy it does not have and quietly undershoots its floor. Optimism about
    # the starting charge is the one direction this must not err in.
    start_level = math.floor(start_energy / step)
    start_level = min(max(start_level, 0), levels)
    # The level grid cannot land exactly on the measured charge, and the baselines
    # have to be judged from the same starting energy as the plan or the reported
    # saving carries a quantisation artefact rather than a decision: at a flat
    # price the plan looked *worse* than plain self-consumption purely because the
    # baseline was handed the fraction of a kWh the grid had rounded away.
    quantised_start_soc = battery.energy_to_soc(start_level * step)

    # --- terminal valuation ------------------------------------------------
    value_per_kwh, credit_cap = _terminal_terms(slots, battery, settings)
    future = [-min(j * step, credit_cap) * value_per_kwh for j in range(levels + 1)]

    # --- backward sweep ----------------------------------------------------
    choices: list[list[int]] = [[-1] * (levels + 1) for _ in range(n)]
    # The cost-to-go from the start of each slot, kept rather than discarded.
    #
    # Its slope is the shadow price of stored energy -- what the next kWh in the
    # pack is worth over the rest of the horizon -- and that is the number the
    # control side needs to answer a question the plan alone cannot: if a load
    # nobody forecast turns up, is it cheaper to serve it from the battery or to
    # buy it? ``values[i]`` is the cost-to-go entering slot ``i``, so
    # ``values[i + 1]`` is what the charge is worth once slot ``i`` has ended.
    values: list[list[float]] = [[] for _ in range(n)] + [future]

    headroom = _solar_headroom_levels(slots, battery, settings, levels, step)
    floors = _cushion_levels(slots, settings, grid, levels, step)
    targets = _fill_targets(slots, battery, grid, settings, levels, step)
    # Window charging left undone is priced per level at the spread -- what
    # the missing kWh costs bought later at the dearest half-hour, less what
    # it would have cost here -- but only once the rest of the window could
    # no longer make it up. So the fill runs as late as the window allows and
    # finishes as the cheap rate ends, with nothing to hold afterwards and no
    # half-hour of self-use between the fill and the morning; a window too
    # short for its charger fills from its first slot instead. It is the
    # charging *this slot could have done* that is priced, never the shortfall
    # itself: a shortfall can be shrunk by buying dear before the window or by
    # holding the pack shut through a dear evening, and priced that way the
    # sweep did both. Charging that no move in the slot can express -- the
    # import limit, the minimum purchase, the solar reserve -- is not undone
    # and costs nothing, for the same reason.
    prices = [slot.import_price for slot in slots]
    short_price = max(max(prices) - min(prices), 0.0) * step
    # Levels the later slots of the current window could still charge, kept
    # as the sweep walks backwards through it.
    window_ahead = 0
    slack = min(step * battery.discharge_efficiency, MAX_DISCHARGE_SLACK_KWH)

    for i in range(n - 1, -1, -1):
        slot = slots[i]
        hours = slot.duration_hours

        max_up = int((battery.max_charge_kw * hours * battery.charge_efficiency) / step)
        max_down = int(
            (battery.max_discharge_kw * hours / battery.discharge_efficiency) / step
        )
        max_up = min(max_up, levels)
        max_down = min(max_down, levels)

        # Price every reachable delta once for this slot. The third term records
        # whether the charge needed the grid, because the solar headroom reserve
        # constrains purchases and must leave the array alone.
        surplus = max(slot.pv_kwh - slot.load_kwh, 0.0)
        priced: list[tuple[int, float, bool]] = []
        for offset in range(-max_down, max_up + 1):
            flow = _price_delta(
                slot, offset * step, battery, grid, slack, settings.min_grid_charge_kwh
            )
            if flow is not None:
                bought = flow.charge_ac_kwh - surplus > EPS
                priced.append((offset, flow.cost, bought))
        ceiling = headroom[i]
        floor = floors[i]
        target = min(targets[i], ceiling) if targets[i] >= 0 else -1
        charges = sorted(offset for offset, _, _ in priced if offset > 0)
        if target < 0:
            window_ahead = 0
        # What a level discharged into the cushion costs here, on top of the
        # energy. Sized by this slot's price, so a shortfall is dear where
        # electricity is.
        into_cushion = CUSHION_SHORTFALL_SHARE * max(slot.import_price, 0.0) * step

        current = [INF] * (levels + 1)
        slot_choices = choices[i]
        for j in range(levels + 1):
            best = INF
            best_k = -1
            for offset, cost, bought in priced:
                k = j + offset
                if k < 0 or k > levels:
                    continue
                if bought and k > ceiling:
                    # Room kept free for sun that has not arrived. Never blocks
                    # holding or discharging, and never blocks the array, so a
                    # pack already above the ceiling simply stops buying rather
                    # than being made to empty itself.
                    continue
                candidate = cost + future[k]
                if k < floor and k < j:
                    candidate += (min(j, floor) - k) * into_cushion
                # Late in the window, a level not charged -- or discharged --
                # is one the slots left cannot put back. The reach is the
                # smallest purchase that makes the target, so a pack one
                # minimum purchase short buys it and ends a little over
                # rather than sitting idle for the last half-hour.
                if target >= 0 and target - k > window_ahead:
                    reach = j
                    for up in charges:
                        reach = j + up
                        if reach >= target:
                            break
                    if k < reach:
                        candidate += (reach - k) * short_price
                # Strictly ``<``, which breaks exact ties towards the more
                # discharged state. That is deliberate. At a flat price the
                # terminal value of holding a kWh exactly equals the import it
                # would avoid, so the two are a true tie -- and ``total_cost``
                # excludes terminal value, so preferring to hold would report a
                # cost worse than plain self-consumption while quietly banking
                # energy. Any real preference for holding charge belongs in the
                # wear allowance or the reserve, where the user can see it.
                if candidate < best:
                    best = candidate
                    best_k = k
            current[j] = best
            slot_choices[j] = best_k

        if target >= 0:
            window_ahead += charges[-1] if charges else 0
        values[i] = current
        future = current

    if future[start_level] == INF or choices[0][start_level] < 0:
        # Should be unreachable: holding the battery is always priced, so at
        # minimum the idle transition survives. Fall back rather than crash.
        _LOGGER.warning("Optimiser found no feasible plan; falling back to self-use")
        fallback = simulate_self_use(slots, start_soc, battery, grid, created)
        fallback.reason = "No feasible plan found; using self-consumption"
        fallback.infeasible = True
        return fallback

    # --- forward reconstruction -------------------------------------------
    level = start_level
    total_cost = 0.0
    for i, slot in enumerate(slots):
        next_level = choices[i][level]
        if next_level < 0:
            next_level = level
        delta = (next_level - level) * step
        flow = _price_delta(
            slot, delta, battery, grid, slack, settings.min_grid_charge_kwh
        )
        if flow is None:  # pragma: no cover - defensive
            flow = _price_delta(slot, 0.0, battery, grid, slack)
            next_level = level
            delta = 0.0
        assert flow is not None
        soc_start = battery.energy_to_soc(level * step)
        soc_end = battery.energy_to_soc(next_level * step)
        # The most an unforecast load could take out of the battery within this
        # half-hour, which is the largest deviation this slot's decision could
        # possibly absorb. Beyond it the plan re-runs and decides again.
        span = int(
            battery.max_discharge_kw
            * slot.duration_hours
            / battery.discharge_efficiency
            / step
        )
        risk = 0.0
        if floors[i] > 0 and next_level <= floors[i]:
            risk = CUSHION_SHORTFALL_SHARE * max(slot.import_price, 0.0)
        hold_value = _hold_value(
            values[i + 1], next_level, levels, step, battery, span, risk
        )
        # A hold that is protecting nothing should not be expressed as a hold.
        #
        # The plan is a forecast, and the forecast is wrong all day: an oven, a
        # dishwasher, a car. Where the sun already covers the house, "idle" and
        # "self use" are the same plan -- nothing moves either way -- so the
        # optimiser has no reason to prefer one, and the label it happened to
        # emit decided real behaviour. Expressed as a hold, the inverter's
        # reserve is raised to the current charge and *any* load the forecast
        # missed is bought at whatever the half-hour costs, which on a sunny
        # 45.4p slot is the worst possible answer to switching the oven on.
        #
        # So the shadow price decides it, and nothing else does. Above this
        # slot's price the charge really is worth more later and the hold stands;
        # at or below it the battery is the cheaper source and stays available.
        #
        # This was once restricted to slots with no shortfall, on the reasoning
        # that a hold which makes the house buy *forecast* load is a decision the
        # optimiser took deliberately, and that by its own optimality such slots
        # would price out above the line anyway. Both halves were wrong, and a
        # real plan showed how: a half-hour at 49.2p with a three-hundredth of a
        # kilowatt-hour of shortfall -- far below one level of the grid, so
        # holding was not chosen over discharging, it was the only move that
        # could be represented at all. The slot was published as a hold, the
        # reserve went up to 93%, and a full battery sat behind an oven buying at
        # 49.2p. The optimiser's own valuation of that charge was 23.9p.
        #
        # A shortfall the plan cannot cover is not a decision to refuse. Where
        # the sweep would have discharged if the grid could express it, the
        # shadow price says so, and that is the whole of the test.
        action = flow.action
        if action is SlotAction.IDLE and not hold_is_worthwhile(
            slot.import_price,
            hold_value,
            slot.load_kwh - slot.pv_kwh,
            settings.hold_min_benefit,
        ):
            action = SlotAction.SELF_USE
        plan.slots.append(
            PlanSlot(
                start=slot.start,
                end=slot.end,
                action=action,
                import_price=slot.import_price,
                export_price=slot.export_price,
                pv_kwh=slot.pv_kwh,
                load_kwh=slot.load_kwh,
                battery_delta_kwh=delta,
                charge_ac_kwh=flow.charge_ac_kwh,
                discharge_ac_kwh=flow.discharge_ac_kwh,
                grid_import_kwh=flow.grid_import_kwh,
                grid_export_kwh=flow.grid_export_kwh,
                curtailed_kwh=flow.curtailed_kwh,
                soc_start=soc_start,
                soc_end=soc_end,
                cost=flow.cost,
                price_is_forecast=slot.price_is_forecast,
                hold_value=hold_value,
            )
        )
        total_cost += flow.cost
        level = next_level

    plan.total_cost = total_cost
    plan.terminal_value = min(level * step, credit_cap) * value_per_kwh

    # Both counterfactuals are credited for the charge they end holding, exactly
    # as the plan is. Carrying only their gross totals is what made the plan card
    # report a loss on a horizon the optimiser had already judged a win: the plan
    # banks cheap energy and is charged for it, the baselines arrive empty, and
    # the difference read as the plan being worse rather than fuller.
    idle = simulate_idle(slots, quantised_start_soc, battery, grid, created)
    plan.baseline_cost = idle.total_cost
    plan.baseline_terminal_value = (
        terminal_value(slots, battery, settings, idle.slots[-1].soc_end)
        if idle.slots
        else 0.0
    )
    self_use = simulate_self_use(slots, quantised_start_soc, battery, grid, created)

    # Never hand back a plan that is worse than leaving the inverter alone.
    #
    # The optimiser is only optimal with respect to its own model, and when the
    # model has been wrong the result has been expensive: a real twenty-four hour
    # horizon produced a plan costing 203p against 8p for plain self-consumption,
    # because energy banked past the horizon was credited at more than it could
    # ever be worth. Both sides are scored the same way here -- realised cost
    # minus what is left in the battery, valued identically -- so a plan only
    # survives if it genuinely beats doing nothing clever.
    #
    # Judged against self-use on the sweep's own level grid, so the baseline
    # pays the same rounding as the plan. Against the continuous simulation a
    # few pence of rounding outweighed a real win and the guard vetoed plans
    # that filled the pack at a negative price.
    gridded = simulate_self_use(
        slots, quantised_start_soc, battery, grid, created, step=step
    )
    for baseline in (self_use, gridded):
        baseline.terminal_value = (
            terminal_value(slots, battery, settings, baseline.slots[-1].soc_end)
            if baseline.slots
            else 0.0
        )
    # Reported against the gridded baseline too, so "saves Xp vs self-use" is
    # the decision's own margin rather than the rounding the sweep cannot avoid.
    plan.self_use_cost = gridded.total_cost
    plan.self_use_terminal_value = gridded.terminal_value
    # A cheap-window fill is insurance against the forecast, and on the
    # forecast it never pays: a sunny, quiet day values the spare charge at
    # nothing, and judged on that the guard handed back plain self-use, which
    # buys nothing in the window at all. So the plan is allowed to lose what
    # the fill itself can cost -- everything bought in the window, the charge
    # and the load the pack would otherwise have carried, at the window price
    # plus wear -- and not a penny more, so a plan that went wrong elsewhere
    # is still caught.
    allowance = 0.0
    if settings.fill_price is not None:
        bought = sum(
            slot.grid_import_kwh
            for slot, target in zip(plan.slots, targets, strict=True)
            if target >= 0
        )
        allowance = bought * (max(settings.fill_price, 0.0) + battery.cycle_cost_per_kwh)
    if gridded.net_cost < plan.net_cost - allowance - EPS:
        self_use.baseline_cost = plan.baseline_cost
        self_use.baseline_terminal_value = plan.baseline_terminal_value
        self_use.self_use_cost = plan.self_use_cost
        self_use.self_use_terminal_value = plan.self_use_terminal_value
        self_use.reason = (
            "Self-consumption is cheaper than anything worth scheduling here"
        )
        return self_use

    plan.reason = _describe(
        plan, battery, _fill_note(plan, targets, headroom, battery, step)
    )
    return plan


def _fill_note(
    plan: Plan,
    targets: list[int],
    headroom: list[int],
    battery: BatterySpec,
    step: float,
) -> str:
    """Where the plan is filling the first cheap window to, for the reason."""
    ends = [
        i
        for i, target in enumerate(targets)
        if target >= 0 and (i + 1 == len(targets) or targets[i + 1] < 0)
    ]
    if not ends or len(plan.slots) <= ends[0]:
        return ""
    first = ends[0]
    aim = battery.energy_to_soc(min(targets[first], headroom[first]) * step)
    reached = plan.slots[first].soc_end
    note = f"fill the cheap window to {reached:.0f}%"
    if reached + 0.5 < aim:
        return f"{note}, short of the {aim:.0f}% it was aiming for"
    if reached < battery.max_soc - 1.0:
        return f"{note}, leaving room for the sun"
    return note


def _simulate(
    slots: list[HorizonSlot],
    start_soc: float,
    battery: BatterySpec,
    grid: GridSpec,
    created: datetime | None,
    policy,
    step: float = 0.0,
) -> Plan:
    """Run a fixed policy over the horizon, for comparison against the plan.

    With ``step`` the battery moves on the sweep's level grid under the sweep's
    own rounding rules, so the baseline pays the rounding the plan pays.
    Without it the policy runs continuously, which is what the inverter does.
    """
    created = created or (slots[0].start if slots else datetime.now())
    plan = Plan(created=created)
    energy = battery.soc_to_energy(start_soc)
    usable = battery.usable_kwh
    total = 0.0

    for slot in slots:
        delta = policy(slot, energy, usable, battery, grid)
        slack = 0.0
        if step > 0.0:
            slack = min(step * battery.discharge_efficiency, MAX_DISCHARGE_SLACK_KWH)
            if delta < 0.0:
                # A discharge may overshoot the house by the slack; a charge
                # that overshoots the surplus would need a sliver from the grid.
                delta = -math.floor(-delta / step + 0.5) * step
            else:
                delta = math.floor(delta / step + 1e-9) * step
        flow = _price_delta(slot, delta, battery, grid, slack)
        if flow is None and step > 0.0 and delta < 0.0:
            # Rounding up tripped a limit; the level below is always the sweep's
            # own fallback, and leaving the house on the grid would not be.
            delta = -math.floor(-delta / step + 1e-9) * step
            flow = _price_delta(slot, delta, battery, grid, slack)
        if flow is None:
            delta = 0.0
            flow = _price_delta(slot, 0.0, battery, grid, slack)
        if flow is None:  # pragma: no cover - defensive
            continue
        soc_start = battery.energy_to_soc(energy)
        energy = min(max(energy + delta, 0.0), usable)
        plan.slots.append(
            PlanSlot(
                start=slot.start,
                end=slot.end,
                action=flow.action,
                import_price=slot.import_price,
                export_price=slot.export_price,
                pv_kwh=slot.pv_kwh,
                load_kwh=slot.load_kwh,
                battery_delta_kwh=delta,
                charge_ac_kwh=flow.charge_ac_kwh,
                discharge_ac_kwh=flow.discharge_ac_kwh,
                grid_import_kwh=flow.grid_import_kwh,
                grid_export_kwh=flow.grid_export_kwh,
                curtailed_kwh=flow.curtailed_kwh,
                soc_start=soc_start,
                soc_end=battery.energy_to_soc(energy),
                cost=flow.cost,
                price_is_forecast=slot.price_is_forecast,
            )
        )
        total += flow.cost

    plan.total_cost = total
    plan.baseline_cost = total
    plan.self_use_cost = total
    return plan


def simulate_idle(
    slots: list[HorizonSlot],
    start_soc: float,
    battery: BatterySpec,
    grid: GridSpec,
    created: datetime | None = None,
) -> Plan:
    """The do-nothing counterfactual: battery held, grid covers everything."""
    return _simulate(slots, start_soc, battery, grid, created, lambda *_: 0.0)


def _self_use_policy(
    slot: HorizonSlot,
    energy: float,
    usable: float,
    battery: BatterySpec,
    grid: GridSpec,
) -> float:
    """Classic self-consumption: soak up surplus PV, cover any deficit."""
    hours = slot.duration_hours
    if slot.pv_kwh > slot.load_kwh:
        surplus = slot.pv_kwh - slot.load_kwh
        room = usable - energy
        gain = min(
            surplus * battery.charge_efficiency,
            battery.max_charge_kw * hours * battery.charge_efficiency,
            room,
        )
        return max(gain, 0.0)
    deficit = slot.load_kwh - slot.pv_kwh
    drain = min(
        deficit / battery.discharge_efficiency,
        battery.max_discharge_kw * hours / battery.discharge_efficiency,
        energy,
    )
    return -max(drain, 0.0)


def simulate_self_use(
    slots: list[HorizonSlot],
    start_soc: float,
    battery: BatterySpec,
    grid: GridSpec,
    created: datetime | None = None,
    step: float = 0.0,
) -> Plan:
    """Plain self-consumption, the behaviour of an unmanaged hybrid inverter.

    Never emits a hold, and the difference is not cosmetic. This simulation is
    handed back as the plan whenever the sweep cannot beat it, and the control
    path reads a slot's action literally: ``idle`` raises the inverter's reserve
    to the current charge and shuts the battery for the half-hour. So on a plan
    that means "leave the inverter doing self-use", every slot the policy
    happened not to move became an enforced hold.

    A full pack under a sunny sky is exactly that case, and it is the one a real
    install hit: the battery at 95% with nowhere to put the surplus, four
    consecutive half-hours labelled ``idle``, printed as "Hold (sun covers the
    house)" at 38.2p and 45.4p, and the battery shut behind them. Any load the
    forecast missed would have been bought at those prices while a full battery
    watched -- on a plan whose entire premise was that nothing clever was worth
    doing.

    The shadow-price release cannot save it either: that reads a value function
    this simulation does not have, so ``hold_value`` is ``None`` on every slot
    and the release never fires. Not moving is not the same as refusing to move,
    and only the sweep is ever entitled to refuse.
    """
    plan = _simulate(slots, start_soc, battery, grid, created, _self_use_policy, step)
    for slot in plan.slots:
        if slot.action is SlotAction.IDLE:
            slot.action = SlotAction.SELF_USE
    return plan


def _describe(plan: Plan, battery: BatterySpec, fill: str = "") -> str:
    """A short human-readable summary of what the plan does and why.

    This is what makes the optimiser auditable: the sensor carries a sentence
    a user can sanity-check against the tariff without reading the whole plan.
    """
    charge_slots = [s for s in plan.slots if s.action is SlotAction.CHARGE]
    discharge_slots = [s for s in plan.slots if s.action is SlotAction.DISCHARGE]
    parts: list[str] = []
    if fill:
        parts.append(fill)

    # Said first, because nothing else in the sentence matters if this is true.
    #
    # Deliberately does not guess *why* the window is narrow. The floor handed to the
    # optimiser is not necessarily the user's minimum-charge setting -- an outage hold
    # can raise it, and on a real install one did, to 90% against a maximum of 95%.
    # Blaming the setting sent the reader to a number that was correctly at 20 and
    # away from the storm that was actually holding the pack shut. Whoever raised the
    # floor says so themselves.
    if battery.usable_kwh < battery.capacity_kwh * CRAMPED_WINDOW_SHARE:
        parts.append(
            f"Only {battery.usable_kwh:.1f} kWh of the {battery.capacity_kwh:.0f} kWh "
            f"pack is usable between {battery.min_soc:.0f}% and "
            f"{battery.max_soc:.0f}%, so there is very little to schedule"
        )

    if charge_slots:
        energy = sum(s.charge_ac_kwh for s in charge_slots)
        avg = sum(s.import_price * s.charge_ac_kwh for s in charge_slots) / max(
            energy, EPS
        )
        parts.append(
            f"grid-charge {energy:.1f} kWh over {len(charge_slots)} slots "
            f"at avg {avg:.1f}p"
        )
    if discharge_slots:
        energy = sum(s.grid_export_kwh for s in discharge_slots)
        if energy > EPS:
            avg = sum(s.export_price * s.grid_export_kwh for s in discharge_slots) / max(
                energy, EPS
            )
            parts.append(f"export {energy:.1f} kWh at avg {avg:.1f}p")
        else:
            parts.append(f"discharge across {len(discharge_slots)} slots")

    solar_charge = sum(
        s.charge_ac_kwh for s in plan.slots if s.action is SlotAction.CHARGE_SOLAR_ONLY
    )
    if solar_charge > 0.1:
        parts.append(f"store {solar_charge:.1f} kWh of surplus PV")

    curtailed = sum(s.curtailed_kwh for s in plan.slots)
    if curtailed > 0.1:
        parts.append(f"spill {curtailed:.1f} kWh")

    if not parts:
        spread = battery.spread_needed_to_cycle()
        parts.append(
            f"hold battery: no price spread beats the {spread:.1f}p/kWh round-trip cost"
        )

    saving = plan.saving_vs_self_use
    summary = "; ".join(parts)
    if saving < -0.5:
        # Only a cheap-window fill is kept at a loss on the forecast: the
        # spare charge is bought against the forecast being wrong.
        return (
            f"{summary}. Costs {-saving:.0f}p more than self-use on the forecast, "
            "carrying charge for the day ahead."
        )
    if abs(saving) < 0.5:
        saving = 0.0  # never "-0p"
    return f"{summary}. Saves {saving:.0f}p vs self-use over the horizon."
