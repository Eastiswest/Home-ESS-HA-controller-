"""A weather forecast carried past its end, for scoring days the plan does not reach."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.ess_controller.forecast.weather import WeatherPoint, WeatherSeries

START = datetime(2026, 12, 22, 0, tzinfo=UTC)


def series() -> WeatherSeries:
    """Two days, hourly: mild and bright by day, cold and overcast by night."""
    return WeatherSeries(
        WeatherPoint(
            time=START + timedelta(hours=hour),
            temperature=10.0 if 9 <= hour % 24 < 17 else 2.0,
            cloud_coverage=20.0 if 9 <= hour % 24 < 17 else 90.0,
        )
        for hour in range(48)
    )


class TestAForecastCarriedPastItsEnd:
    """Held at its final point for days, a forecast that ended on a cold
    night hour made the whole of next week a cold night."""

    def test_the_last_day_repeats_rather_than_its_last_hour(self):
        forecast = series()
        until = START + timedelta(days=7)
        longer = forecast.carried_on(until)
        noon = START + timedelta(days=5, hours=12)
        night = START + timedelta(days=5, hours=2)
        assert forecast.temperature_at(noon) == 2.0  # the final point, held
        assert longer.temperature_at(noon) == 10.0
        assert longer.temperature_at(night) == 2.0
        assert longer.cloud_at(noon) == 20.0
        assert longer.end >= until
        inside = START + timedelta(hours=30)
        assert longer.temperature_at(inside) == forecast.temperature_at(inside)

    def test_a_forecast_already_long_enough_or_empty_is_left_alone(self):
        forecast = series()
        assert forecast.carried_on(START + timedelta(hours=40)) is forecast
        empty = WeatherSeries()
        assert empty.carried_on(START) is empty
