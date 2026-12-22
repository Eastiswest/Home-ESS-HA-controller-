"""The wording of the alerts pushed to a phone."""

from __future__ import annotations

from datetime import datetime

from custom_components.ess_controller.alerts import (
    booked_alert,
    filling_alert,
    held_doubt_alert,
    join_failed_alert,
    joined_alert,
    problem_alert,
    resolved_alert,
    window_short_alert,
)


class TestAFaultBecomesANotification:
    def test_the_title_and_the_first_paragraph(self):
        title, message = problem_alert(
            "soc_unreadable",
            "The battery charge cannot be read",
            "The sensor is unavailable, so nothing is applied.\n\nCheck the sensor.",
            {},
        )
        assert title == "Battery: The battery charge cannot be read"
        assert message == "The sensor is unavailable, so nothing is applied."

    def test_placeholders_are_filled_in(self):
        _, message = problem_alert(
            "battery_idle_in_self_use",
            "The battery is not discharging in self-use",
            "{detail}.\n\nThe controller has cycled the mode.",
            {"detail": "house importing 0.8 kW with the pack at 40%"},
        )
        assert message == "house importing 0.8 kW with the pack at 40%."

    def test_missing_wording_falls_back_to_the_key(self):
        title, message = problem_alert("writes_rejected", "", "", {})
        assert title == "Battery: writes rejected"
        assert message == "writes rejected"

    def test_a_placeholder_the_text_does_not_have_does_not_break_it(self):
        _, message = problem_alert("x", "X", "Needs {missing} here.", {})
        assert message == "Needs {missing} here."


class TestTheOtherAlerts:
    def test_resolved(self):
        assert resolved_alert("soc_unreadable", "The battery charge cannot be read") == (
            "Battery: resolved",
            "The battery charge cannot be read",
        )

    def test_a_window_that_ended_short_names_both_figures(self):
        title, message = window_short_alert(95.0, 71.4)
        assert title == "Battery: cheap window ended short"
        assert "71%" in message and "95%" in message


class TestJoiningAlerts:
    START, END = datetime(2026, 12, 25, 15, 0), datetime(2026, 12, 25, 16, 0)

    def test_a_power_down_joined(self):
        assert joined_alert(self.START, self.END) == (
            "Battery: joined a Power Down session",
            "Fri 25 Dec 15:00 to 16:00",
        )

    def test_a_free_hour_booked_says_what_it_cost_and_what_it_is_worth(self):
        title, message = booked_alert(self.START, self.END, 2, 165.9)
        assert title == "Battery: booked a free hour"
        assert (
            message
            == "Fri 25 Dec 15:00 to 16:00 for 2 tokens. Worth about 166p on the forecast."
        )
        assert "for 1 token." in booked_alert(self.START, self.END, 1, 50.0)[1]

    def test_a_refusal_carries_the_supplier_s_reason(self):
        title, message = join_failed_alert(
            "a free hour", self.START, self.END, "Event is full"
        )
        assert title == "Battery: could not join a free hour"
        assert message.endswith("Event is full")

    def test_a_day_filling_up_says_when_the_plan_will_get_to_it(self):
        title, message = filling_alert(self.START.date(), datetime(2026, 12, 24, 14, 0))
        assert title == "Battery: free hours are filling up"
        assert "Fri 25 Dec" in message and "until Thu 14:00" in message
        assert "yet" in filling_alert(self.START.date(), None)[1]

    def test_a_held_hour_in_doubt_says_why_and_how_to_cancel(self):
        title, message = held_doubt_alert(
            self.START, self.END, "the house is set to Away"
        )
        assert title == "Battery: a booked free hour may go unused"
        assert message.startswith("Fri 25 Dec 15:00 to 16:00: the house is set to Away.")
        assert "five minutes before" in message
