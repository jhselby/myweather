"""v0.7.203 multi-day card highs/lows (processors/multiday.py) and its use in forecast_text."""
from datetime import date

from weather_collector.processors import multiday as M


def _utc_hours(day, h0, h1, val):
    # ET = UTC-5 in December
    return [f"{day}T{h:02d}:00" for h in range(h0 + 5, h1 + 5)], [val] * (h1 - h0)


def test_periods_high_and_low():
    t1, v1 = _utc_hours("2026-12-15", 6, 18, 50.0)
    t2, v2 = [f"2026-12-15T{h:02d}:00" for h in range(23, 24)] + [f"2026-12-16T{h:02d}:00" for h in range(0, 11)], [30.0] * 12
    p = M.periods(t1 + t2, v1 + v2)
    assert p[("2026-12-15", "hi")] == 50.0 and p[("2026-12-15", "lo")] == 30.0


def test_candidate_debiases_and_needs_three_models():
    today = date(2026, 12, 13)
    fc = {m: {("2026-12-15", "hi"): 50.0, ("2026-12-15", "lo"): 30.0} for m in M.MODELS[:3]}
    table = {"bias": {m: {"2": {"hi": -2.0, "lo": 1.0}} for m in M.MODELS[:3]}}
    c = M.candidate(fc, table, today)
    assert c["2026-12-15"]["hi"] == 52.0 and c["2026-12-15"]["lo"] == 29.0 and c["2026-12-15"]["ahead"] == 2
    fc2 = {m: fc[m] for m in M.MODELS[:2]}
    assert M.candidate(fc2, table, today) == {}


def test_validate_table():
    good = {"bias": {m: {"2": {"hi": -2.0, "lo": 1.0}} for m in M.MODELS}}
    assert M.validate_table(good) is None
    assert M.validate_table({"bias": {M.MODELS[0]: {}}}) is not None
    bad = {"bias": {m: {"2": {"hi": -40.0}} for m in M.MODELS}}
    assert M.validate_table(bad) is not None


def test_forecast_text_uses_multiday_serve():
    import pytz
    from weather_collector.processors.forecast_text import _generate_period_forecast
    eastern = pytz.timezone("America/New_York")
    times = [f"2026-12-15T{h:02d}:00" for h in range(24)]
    hourly = {"times": times, "temperature": [40.0] * 24, "apparent_temperature": [38.0] * 24, "wind_speed": [5.0] * 24,
              "wind_gusts": [8.0] * 24, "wind_direction": [180] * 24, "precipitation_probability": [0] * 24,
              "weather_code": [0] * 24, "cloud_cover": [0] * 24}
    derived = {"multiday_serve": {"2026-12-15": {"hi": 47.3}}}
    f = _generate_period_forecast(hourly, hourly, date(2026, 12, 15), True, "Tuesday", eastern, derived=derived, current_day_offset=2)
    assert f["temperature"] == 47 or f["temperature"] == 47.3
    f2 = _generate_period_forecast(hourly, hourly, date(2026, 12, 15), True, "Tuesday", eastern, derived={}, current_day_offset=2)
    assert f2["temperature"] == 40
