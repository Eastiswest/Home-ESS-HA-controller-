"""Which sessions to join, and which free hours to spend tokens on."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from custom_components.ess_controller.joining import (
    Offer,
    choose_happy_hours,
    filling_days,
    held_hour_value,
    joinable,
    parse_offers,
    with_free_window,
)
from custom_components.ess_controller.models import BatterySpec, GridSpec, HorizonSlot
from custom_components.ess_controller.optimiser.dp import OptimiserSettings

START = datetime(2026, 12, 24, 20, 0)
NIGHT, DAY = 9.5, 33.56


def slots(load: float = 0.65, count: int = 96) -> list[HorizonSlot]:
    """From 20:00: 00:30-05:30 at 9.5p, 33.56p otherwise, a flat house."""
    out = []
    for index in range(count):
        start = START + timedelta(minutes=30 * index)
        minute = start.hour * 60 + start.minute
        out.append(
            HorizonSlot(
                start=start,
                end=start + timedelta(minutes=30),
                import_price=NIGHT if 30 <= minute < 330 else DAY,
                export_price=0.0,
                pv_kwh=0.0,
                load_kwh=load,
            )
        )
    return out


def battery() -> BatterySpec:
    return BatterySpec(
        capacity_kwh=22.0,
        min_soc=20.0,
        max_soc=95.0,
        max_charge_kw=6.0,
        max_discharge_kw=6.0,
        charge_efficiency=0.95,
        discharge_efficiency=0.95,
        cycle_cost_per_kwh=1.5,
    )


def grid() -> GridSpec:
    return GridSpec(
        import_limit_kw=15.0,
        export_limit_kw=0.0,
        allow_export=False,
        allow_grid_charge=True,
        allow_battery_export=False,
    )


def christmas(availability: str = "AVAILABLE", cost: int = 2) -> list[Offer]:
    """The eight hours on offer on the 25th, 08:00 to 16:00."""
    return [
        Offer(
            code=f"EVENT_{hour}",
            start=datetime(2026, 12, 25, hour),
            end=datetime(2026, 12, 25, hour + 1),
            token_cost=cost,
            availability=availability,
            entity_id="event.octopus_energy_a_test_octoplus_power_up_events",
        )
        for hour in range(8, 16)
    ]


def choose(offers, tokens, load=0.65, **kwargs):
    return choose_happy_hours(
        slots(load),
        20.0,
        battery(),
        grid(),
        OptimiserSettings(fill_price=NIGHT, refill_price=NIGHT),
        offers,
        tokens,
        START,
        **kwargs,
    )


class TestReadingWhatIsOnOffer:
    ATTRIBUTES = {
        "available_events": [
            {
                "id": "9646",
                "code": "EVENT_176_251226",
                "start": "2026-12-25T08:00:00+00:00",
                "end": "2026-12-25T09:00:00+00:00",
                "duration_in_minutes": 60,
                "availability": "AVAILABLE",
                "token_cost": 2,
            },
            {
                "id": "9653",
                "code": "EVENT_183_251226",
                "start": "2026-12-25T15:00:00+00:00",
                "end": "2026-12-25T16:00:00+00:00",
                "availability": "low",
                "token_cost": 3,
            },
            {"id": "1", "start": "2026-12-25T10:00:00+00:00", "end": "bad"},
            {
                "code": "",
                "start": "2026-12-25T11:00:00+00:00",
                "end": "2026-12-25T12:00:00+00:00",
            },
        ],
        "events": [
            {
                "id": "24",
                "code": "24",
                "start": "2025-10-25T12:00:00+01:00",
                "end": "2025-10-25T15:00:00+01:00",
            }
        ],
    }

    def test_the_octopus_entity_s_own_shape(self):
        offers = parse_offers(self.ATTRIBUTES, "event.power_up")
        assert [(o.code, o.token_cost, o.availability) for o in offers] == [
            ("EVENT_176_251226", 2, "AVAILABLE"),
            ("EVENT_183_251226", 3, "LOW"),
        ]
        assert offers[0].start.hour == 8 and offers[0].end.hour == 9
        assert offers[0].entity_id == "event.power_up"

    def test_a_power_down_offer_costs_no_tokens(self):
        offers = parse_offers(
            {
                "available_events": [
                    {
                        "id": "9600",
                        "code": "EVENT_PD",
                        "start": "2026-12-28T17:00:00+00:00",
                        "end": "2026-12-28T18:00:00+00:00",
                        "octopoints_per_kwh": 63,
                    }
                ]
            }
        )
        assert offers[0].token_cost is None

    @pytest.mark.parametrize(
        ("raw", "cost"),
        [
            (2, 2),
            ("3", 3),
            (2.0, 2),
            ("2.0", 2),
            (None, None),
            ("", None),
            (0, None),
            (-2, None),
            (1.5, None),
            (True, None),
            ("two", None),
        ],
    )
    def test_only_a_whole_positive_number_is_a_price(self, raw, cost):
        """A cost that cannot be read is unknown, not nothing. Read as nothing,
        a renamed attribute would have had every hour on offer booked."""
        entry = {
            "code": "X",
            "start": "2026-12-25T08:00:00+00:00",
            "end": "2026-12-25T09:00:00+00:00",
            "token_cost": raw,
        }
        assert parse_offers({"available_events": [entry]})[0].token_cost == cost

    def test_a_renamed_cost_is_not_a_free_hour(self):
        entry = {
            "code": "X",
            "start": "2026-12-25T08:00:00+00:00",
            "end": "2026-12-25T09:00:00+00:00",
            "tokenCost": 2,
        }
        assert parse_offers({"available_events": [entry]})[0].token_cost is None

    def test_nothing_on_offer_is_nothing(self):
        assert parse_offers({"available_events": None}) == []
        assert parse_offers({}) == []
        assert parse_offers(None) == []

    def test_full_and_started_offers_are_not_worth_a_call(self):
        offers = christmas()
        full = [Offer("FULL", offers[0].start, offers[0].end, 2, "FULL")]
        assert joinable(full, START) == []
        assert joinable(offers, datetime(2026, 12, 25, 8, 50)) == offers[1:]
        # Inside ten minutes of the hour is too late to be sure of landing.
        assert offers[1] not in joinable(offers, datetime(2026, 12, 25, 8, 50, 1))


class TestChoosingTheFreeHours:
    """A token buys one hour, and the hours are not worth the same."""

    def test_a_heating_day_books_the_late_afternoon(self):
        """The house empties the pack by early evening. An hour at 15:00 puts
        6 kWh back just before it would have run out; one at 08:00 tops up a
        pack that has barely been touched."""
        chosen = choose(christmas(), tokens=2)
        assert len(chosen) == 1
        assert chosen[0].offer.start.hour == 15
        # About 6 kWh that would otherwise have been bought at the day rate.
        assert chosen[0].value > 120.0

    def test_a_second_hour_is_booked_for_what_it_adds(self):
        chosen = choose(christmas(), tokens=4)
        assert len(chosen) == 2
        assert chosen[0].offer.start.hour == 15
        assert chosen[1].offer.start.hour != 15
        # Scored with the first already free: worth less than it was alone.
        assert chosen[1].value < chosen[0].value

    def test_tokens_that_do_not_cover_an_hour_book_nothing(self):
        assert choose(christmas(), tokens=1) == []
        assert choose(christmas(cost=3), tokens=2) == []

    def test_an_hour_not_worth_its_tokens_is_left(self):
        assert choose(christmas(), tokens=4, min_value_per_token=500.0) == []

    def test_a_full_hour_is_passed_over_for_the_next_best(self):
        offers = christmas()
        offers[-1] = Offer("FULL", offers[-1].start, offers[-1].end, 2, "FULL")
        chosen = choose(offers, tokens=2)
        assert len(chosen) == 1
        assert chosen[0].offer.start.hour == 14

    def test_the_greedy_step_rescoring_is_marginal(self):
        """With a made-up cost: each free slot saves 10, but only the first
        two count. A third hour adds nothing and must not be booked."""

        def cost_of(candidate):
            free = sum(1 for s in candidate if s.import_price == 0.0)
            return 100.0 - 10.0 * min(free, 4)

        chosen = choose(christmas(), tokens=6, cost_of=cost_of, min_value_per_token=5.0)
        assert len(chosen) == 2
        assert [round(b.value) for b in chosen] == [20, 20]

    def test_an_hour_with_no_known_price_is_never_booked(self):
        offers = [Offer(o.code, o.start, o.end, None, "AVAILABLE") for o in christmas()]
        assert choose(offers, tokens=8) == []

    def test_an_hour_already_held_is_scored_as_free_and_not_bought_again(self):
        """With 15:00 held the next hour is worth only what it adds."""
        alone = choose(christmas(), tokens=2)
        held = [(datetime(2026, 12, 25, 15), datetime(2026, 12, 25, 16))]
        offers = [o for o in christmas() if o.start.hour != 15]
        after = choose(offers, tokens=2, held=held)
        assert len(after) == 1
        assert after[0].value < alone[0].value * 0.6

    def test_a_code_tried_recently_is_left_alone(self):
        chosen = choose(christmas(), tokens=2, skip=frozenset({"EVENT_15"}))
        assert len(chosen) == 1 and chosen[0].offer.code != "EVENT_15"

    def test_a_day_is_not_scored_until_all_of_it_is_in_view(self):
        """The horizon rolls forward, so a day's hours come into view earliest
        first. Scored as they appeared, the tokens went on 08:00 and 09:00 a
        day and a half ahead, before 15:00 could be seen."""
        boxing_day = [
            Offer(
                o.code,
                o.start + timedelta(days=1),
                o.end + timedelta(days=1),
                2,
                "AVAILABLE",
            )
            for o in christmas()
        ]

        def at(count):
            return choose_happy_hours(
                slots(count=count),
                20.0,
                battery(),
                grid(),
                OptimiserSettings(fill_price=NIGHT, refill_price=NIGHT),
                boxing_day,
                4,
                START,
            )

        # 20:00 on the 24th plus 37.5 h ends at 09:30 on the 26th: one hour in view.
        assert at(75) == []
        # Plus 44 h ends at 16:00, with the last hour: its evening is not in
        # view yet, and without that the hour is worth only the night rate.
        assert at(88) == []
        # Plus 54 h ends at 02:00 on the 27th: the day and the evening after it.
        chosen = at(108)
        assert chosen and chosen[0].offer.start.hour == 15

    def test_a_day_the_plan_cannot_see_waits(self):
        """Nothing is booked blind while there is no sign of running out."""
        assert choose(self._next_week(), tokens=4) == []

    @staticmethod
    def _next_week(**availability):
        """The same eight hours a week on, beyond any horizon."""
        return [
            Offer(
                o.code,
                o.start + timedelta(days=7),
                o.end + timedelta(days=7),
                2,
                availability.get(f"h{o.start.hour}", "AVAILABLE"),
            )
            for o in christmas()
        ]

    def test_nothing_is_ever_booked_unscored(self):
        """However fast a day beyond the horizon is filling. Booked on that
        signal alone, one hour marked as running short five days out took
        tokens with no idea what the hour was worth."""
        assert choose(self._next_week(h15="LOW"), tokens=6) == []
        assert choose(self._next_week(h15="FULL", h14="LOW", h13="LOW"), tokens=6) == []

    def test_a_day_filling_before_it_can_be_scored_is_reported(self):
        quiet = self._next_week(h15="LOW")
        assert filling_days(slots(), quiet, START) == []
        busy = self._next_week(h15="FULL", h14="FULL", h13="LOW", h12="LOW")
        found = filling_days(slots(), busy, START)
        assert [day for day, _ in found] == [datetime(2027, 1, 1).date()]
        # In view once the horizon reaches ten hours past 16:00: 48 h before
        # 02:00 on the 2nd.
        assert found[0][1] == datetime(2026, 12, 31, 2, 0)

    def test_a_day_with_an_hour_held_or_already_in_view_is_not_reported(self):
        busy = self._next_week(h15="FULL", h14="FULL", h13="LOW", h12="LOW")
        held = [(busy[0].start, busy[0].end)]
        assert filling_days(slots(), busy, START, held) == []
        today = [
            Offer(o.code, o.start, o.end, 2, "LOW" if o.start.hour > 11 else "FULL")
            for o in christmas()
        ]
        assert filling_days(slots(), today, START) == []

    def test_hours_worth_the_same_go_to_the_latest(self):
        """On a mild day every hour displaces the same night-rate energy; the
        pennies between them are the optimiser's level grid."""
        chosen = choose(christmas(), tokens=2, load=0.2)
        assert len(chosen) == 1
        assert chosen[0].offer.start.hour == 15

    def test_equal_hours_on_two_days_go_to_the_sooner_day_s_afternoon(self):
        """With a made-up cost every hour saves the same. Later in the day is
        the safer hour; the sooner day is the one that cannot be lost."""
        saturday = christmas()
        sunday = [
            Offer(
                f"S{o.code}",
                o.start + timedelta(days=1),
                o.end + timedelta(days=1),
                2,
                "AVAILABLE",
            )
            for o in saturday
        ]

        def cost_of(candidate):
            return 100.0 - 10.0 * min(
                sum(1 for s in candidate if s.import_price == 0.0), 2
            )

        chosen = choose_happy_hours(
            slots(count=144),
            20.0,
            battery(),
            grid(),
            OptimiserSettings(fill_price=NIGHT, refill_price=NIGHT),
            saturday + sunday,
            2,
            START,
            cost_of=cost_of,
        )
        assert [b.offer.code for b in chosen] == ["EVENT_15"]

    def test_a_mild_day_does_not_take_the_tokens_while_another_is_still_to_come(self):
        """Saturday's hours only displace night-rate energy. With Sunday on
        offer and not yet in view, the tokens wait for a day that may need
        them; with nothing else listed, they are spent."""
        saturday = christmas()
        sunday = [
            Offer(
                f"S{o.code}",
                o.start + timedelta(days=1),
                o.end + timedelta(days=1),
                2,
                "AVAILABLE",
            )
            for o in saturday
        ]
        assert choose(saturday + sunday, tokens=4, load=0.2) == []
        assert len(choose(saturday, tokens=4, load=0.2)) >= 1
        # A heating day is worth it whatever else is coming.
        heating = choose(saturday + sunday, tokens=4)
        assert heating and heating[0].offer.start.hour == 15

    def test_a_free_window_frees_only_the_slots_inside_it(self):
        day = slots()
        freed = with_free_window(
            day, datetime(2026, 12, 25, 15), datetime(2026, 12, 25, 16)
        )
        zero = [s.start for s in freed if s.import_price == 0.0]
        assert zero == [datetime(2026, 12, 25, 15, 0), datetime(2026, 12, 25, 15, 30)]
        assert day[38].import_price == pytest.approx(DAY), (
            "the caller's slots are untouched"
        )


class TestWhatAHeldHourIsWorth:
    """Asked again as the day approaches, so the user can be told in time."""

    @staticmethod
    def _value(load=0.65, pv=None, hour=15):
        day = slots(load)
        for index, kwh in (pv or {}).items():
            day[index].pv_kwh = kwh
        start = datetime(2026, 12, 25, hour)
        end = start + timedelta(hours=1)
        return held_hour_value(
            with_free_window(day, start, end),
            20.0,
            battery(),
            grid(),
            OptimiserSettings(fill_price=NIGHT, refill_price=NIGHT),
            start,
            end,
            lambda _moment: DAY,
        )

    def test_a_heating_day_s_afternoon_hour_is_worth_keeping(self):
        assert self._value() > 100.0

    def test_an_hour_the_sun_has_already_filled_the_pack_for_is_worth_nothing(self):
        sunny = dict.fromkeys(
            range(26, 40), 2.5
        )  # 09:00 to 16:00, far more than the house
        assert self._value(load=0.1, pv=sunny) < 10.0

    def test_an_hour_the_plan_cannot_see_has_no_value_to_report(self):
        day = slots()
        start = datetime(2027, 1, 5, 15)
        assert (
            held_hour_value(
                day,
                20.0,
                battery(),
                grid(),
                OptimiserSettings(fill_price=NIGHT, refill_price=NIGHT),
                start,
                start + timedelta(hours=1),
                lambda _moment: DAY,
            )
            is None
        )

    def test_an_hour_with_no_ordinary_price_has_no_value_to_report(self):
        day = slots()
        start = datetime(2026, 12, 25, 15)
        assert (
            held_hour_value(
                day,
                20.0,
                battery(),
                grid(),
                OptimiserSettings(fill_price=NIGHT, refill_price=NIGHT),
                start,
                start + timedelta(hours=1),
                lambda _moment: None,
            )
            is None
        )


class TestTheWheelAndTheScratchcard:
    def test_the_account_is_read_from_the_session_entities(self):
        from custom_components.ess_controller.joining import account_stems

        assert account_stems(
            [
                "event.octopus_energy_a_1234_octoplus_power_down_events",
                "event.octopus_energy_a_1234_octoplus_power_up_events",
                "binary_sensor.octopus_energy_a_9_octoplus_saving_sessions",
                "calendar.somebody_elses_sessions",
                "nonsense",
            ]
        ) == ["octopus_energy_a_1234", "octopus_energy_a_9"]

    @pytest.mark.parametrize(
        ("state", "spins"),
        [
            ("3", 3),
            ("2.0", 2),
            ("0", 0),
            ("-1", 0),
            ("unavailable", 0),
            (None, 0),
            ("nan", 0),
        ],
    )
    def test_spins_are_counted_only_from_a_readable_number(self, state, spins):
        from custom_components.ess_controller.joining import spins_left

        assert spins_left(state) == spins

    def test_an_answer_that_reached_no_wheel_is_not_a_spin(self):
        from custom_components.ess_controller.joining import spin_outcome

        wheel = "sensor.wheel"
        assert spin_outcome({wheel: {"prize_value": 20}}, wheel) == (True, 20)
        assert spin_outcome({wheel: {"prize_value": None}}, wheel) == (True, None)
        assert spin_outcome({wheel: {}}, wheel) == (True, None)
        assert spin_outcome({"sensor.other_name": {"prize_value": 5}}, wheel) == (True, 5)
        assert spin_outcome({}, wheel) == (False, None)
        assert spin_outcome(None, wheel) == (False, None)

    def test_a_card_is_mentioned_when_it_appears_and_once_more_near_its_end(self):
        from custom_components.ess_controller.joining import (
            SCRATCH_LAST,
            SCRATCH_NEW,
            scratchcard_stage,
        )

        ends = datetime(2026, 12, 29, 0, 0)
        morning = datetime(2026, 12, 28, 8, 0)
        evening = datetime(2026, 12, 28, 20, 0)
        assert scratchcard_stage(morning, ends, None) == SCRATCH_NEW
        assert scratchcard_stage(morning, ends, SCRATCH_NEW) is None
        assert (
            scratchcard_stage(evening - timedelta(minutes=1), ends, SCRATCH_NEW) is None
        )
        assert scratchcard_stage(evening, ends, SCRATCH_NEW) == SCRATCH_LAST
        assert scratchcard_stage(evening, ends, SCRATCH_LAST) is None
        # First seen in the evening: the one message, not both.
        assert scratchcard_stage(evening, ends, None) == SCRATCH_LAST
        assert scratchcard_stage(ends, ends, None) is None

    def test_a_moment_without_a_timezone_is_not_trusted(self):
        from datetime import UTC

        from custom_components.ess_controller.joining import aware

        assert aware("2026-12-29T00:00:00+00:00") == datetime(2026, 12, 29, tzinfo=UTC)
        assert aware(datetime(2026, 12, 29, tzinfo=UTC)) == datetime(
            2026, 12, 29, tzinfo=UTC
        )
        assert aware("2026-12-29T00:00:00") is None
        assert aware("soon") is None
        assert aware(None) is None

    def test_messages_that_can_wait_keep_to_the_day(self):
        from custom_components.ess_controller.joining import sociable

        day = datetime(2026, 12, 28)
        assert [hour for hour in range(24) if sociable(day.replace(hour=hour))] == list(
            range(8, 22)
        )


class TestTwoHeldHoursOnOneDay:
    """Each valued with the other still free, two hours the pack has room
    for one of both looked worthless, and both were questioned."""

    @staticmethod
    def _day():
        # From nine on the day, the night's cheap window behind it.
        day = [s for s in slots(0.2) if s.start >= datetime(2026, 12, 25, 9)]
        first = (datetime(2026, 12, 25, 14), datetime(2026, 12, 25, 15))
        second = (datetime(2026, 12, 25, 15), datetime(2026, 12, 25, 16))
        held = with_free_window(with_free_window(day, *first), *second)
        return held, first, second

    @staticmethod
    def _value(day, hour):
        return held_hour_value(
            day,
            80.0,
            battery(),
            grid(),
            OptimiserSettings(fill_price=NIGHT, refill_price=NIGHT),
            *hour,
            lambda _moment: DAY,
        )

    def test_only_one_of_the_pair_is_surplus(self):
        from custom_components.ess_controller.joining import at_ordinary_price

        held, first, second = self._day()
        each = (self._value(held, first), self._value(held, second))
        assert max(each) < 16.0, each
        without_first = at_ordinary_price(held, *first, lambda _moment: DAY)
        assert self._value(without_first, second) > 40.0

    def test_an_hour_put_back_costs_what_it_would_have(self):
        from custom_components.ess_controller.joining import at_ordinary_price

        held, first, _second = self._day()
        back = at_ordinary_price(held, *first, lambda _moment: DAY)
        assert [s.import_price for s in back if first[0] <= s.start < first[1]] == [
            DAY,
            DAY,
        ]
        assert sum(1 for s in back if s.import_price == 0.0) == 2
        assert at_ordinary_price(held, *first, lambda _moment: None) is None
        gone = (datetime(2027, 1, 5, 14), datetime(2027, 1, 5, 15))
        assert at_ordinary_price(held, *gone, lambda _moment: DAY) is None
