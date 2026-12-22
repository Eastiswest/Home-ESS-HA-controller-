"""Wording for the alerts pushed to a phone.

The Repairs panel already says what is wrong, in full, for whoever opens it.
Nobody opens it at five in the morning. These are the same faults cut down to
a notification: a title that says what, and the first paragraph of the
Repairs text for why. Home Assistant-free so the wording can be tested flat.
"""

from __future__ import annotations

import contextlib

PREFIX = "Battery"


def problem_alert(
    key: str, title: str, description: str, placeholders: dict[str, str]
) -> tuple[str, str]:
    """Title and message for a fault, from its Repairs text."""
    heading = (title or key.replace("_", " ")).strip()
    body = (description or "").split("\n\n", 1)[0]
    with contextlib.suppress(KeyError, IndexError, ValueError):
        body = body.format(**placeholders)
    return f"{PREFIX}: {heading}", body.strip() or heading


def resolved_alert(key: str, title: str) -> tuple[str, str]:
    """Title and message for a fault that has cleared."""
    heading = (title or key.replace("_", " ")).strip()
    return f"{PREFIX}: resolved", heading


def window_short_alert(aim_soc: float, reached_soc: float) -> tuple[str, str]:
    """A cheap window that ended well under what the plan meant it to reach."""
    return (
        f"{PREFIX}: cheap window ended short",
        f"The pack was at {reached_soc:.0f}% when the cheap rate ended; the plan "
        f"aimed for {aim_soc:.0f}%. The inverter may not have charged as asked.",
    )


def _when(start, end) -> str:
    return f"{start:%a %d %b %H:%M} to {end:%H:%M}"


def joined_alert(start, end) -> tuple[str, str]:
    """A Power Down session joined on the user's behalf."""
    return f"{PREFIX}: joined a Power Down session", _when(start, end)


def booked_alert(start, end, tokens: int, value: float) -> tuple[str, str]:
    """A happy hour booked with the user's tokens."""
    spent = f"{tokens} token" + ("" if tokens == 1 else "s")
    return (
        f"{PREFIX}: booked a free hour",
        f"{_when(start, end)} for {spent}. Worth about {value:.0f}p on the forecast.",
    )


def filling_alert(day, seen_at) -> tuple[str, str]:
    """A day's free hours running out before the plan can choose among them."""
    when = f" until {seen_at:%a %H:%M}" if seen_at is not None else " yet"
    return (
        f"{PREFIX}: free hours are filling up",
        f"{day:%a %d %b} is running short of free hours, and the plan cannot score "
        f"that day{when}. Book one by hand if you would rather not wait; late "
        "afternoon is usually the best.",
    )


def join_failed_alert(what: str, start, end, error: str) -> tuple[str, str]:
    """A join or booking the supplier refused."""
    return f"{PREFIX}: could not join {what}", f"{_when(start, end)}: {error}"


def held_doubt_alert(start, end, reason: str) -> tuple[str, str]:
    """A free hour already held that no longer looks like it will be used."""
    return (
        f"{PREFIX}: a booked free hour may go unused",
        f"{_when(start, end)}: {reason}. If it was booked with tokens, you can "
        "cancel it on the Octopus site until five minutes before it starts.",
    )


def wheel_alert(fuel: str, prizes: list[int | None]) -> tuple[str, str]:
    """Wheel of Fortune spins made on the user's behalf.

    Octopus does not say what a prize value is counted in, so neither does
    this.
    """
    spins = f"{len(prizes)} spin" + ("" if len(prizes) == 1 else "s")
    won = [str(prize) for prize in prizes if prize]
    outcome = f"Prize values: {', '.join(won)}." if won else "No prize value reported."
    return (
        f"{PREFIX}: spun the Wheel of Fortune",
        f"{fuel.capitalize()} wheel, {spins}. {outcome}",
    )


def wheel_failed_alert(fuel: str, error: str) -> tuple[str, str]:
    return (
        f"{PREFIX}: could not spin the Wheel of Fortune",
        f"{fuel.capitalize()} wheel: {error}",
    )


def _deadline(ends, now) -> str:
    if (ends.hour, ends.minute) == (0, 0) and (ends - now).total_seconds() <= 86400:
        return "midnight tonight"
    return f"{ends:%a %d %b %H:%M}"


def scratchcard_alert(ends, now, last_call: bool) -> tuple[str, str]:
    """The weekly scratchcard waiting to be played; it cannot be played from here."""
    if last_call:
        return (
            f"{PREFIX}: scratchcard still waiting",
            f"If you have not scratched it yet, it goes at {_deadline(ends, now)}.",
        )
    return (
        f"{PREFIX}: this week's scratchcard is ready",
        f"Scratch it in the Octopus app before {_deadline(ends, now)}.",
    )
