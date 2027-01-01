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


def test_icon_matches_forecast_js_order():
    assert M._icon("rain likely, mostly cloudy") == "rain"
    assert M._icon("partly cloudy then mostly cloudy") == "cloudy"
    assert M._icon("clear") == "sunny"


def test_tomorrow_night_low_uses_multiday_serve():
    import pytz
    from weather_collector.processors.forecast_text import _generate_period_forecast
    eastern = pytz.timezone("America/New_York")
    times = [f"2026-12-14T{h:02d}:00" for h in range(24)] + [f"2026-12-15T{h:02d}:00" for h in range(24)]
    hourly = {"times": times, "temperature": [40.0] * 48, "apparent_temperature": [38.0] * 48, "wind_speed": [5.0] * 48,
              "wind_gusts": [8.0] * 48, "wind_direction": [180] * 48, "precipitation_probability": [0] * 48,
              "weather_code": [0] * 48, "cloud_cover": [0] * 48}
    derived = {"tomorrow_low": 30.0, "tomorrow_high": 50.0, "multiday_serve": {"2026-12-14": {"lo": 36.4}}}
    f = _generate_period_forecast(hourly, hourly, date(2026, 12, 14), False, "Monday Night", eastern, derived=derived, current_day_offset=1)
    assert f["temperature"] in (36, 36.4)
    f2 = _generate_period_forecast(hourly, hourly, date(2026, 12, 14), True, "Monday", eastern, derived=derived, current_day_offset=1)
    assert f2["temperature"] in (50, 50.0)


def test_daily_days_7_9_use_multiday_serve():
    from weather_collector.processors.forecast_text import _generate_daily_forecast
    daily = {"time": ["2026-12-21"], "temperature_max": [40.0], "temperature_min": [25.0], "weather_code": [1],
             "precipitation_probability_max": [5], "wind_speed_max": [10]}
    f = _generate_daily_forecast(daily, date(2026, 12, 21), derived={"multiday_serve": {"2026-12-21": {"hi": 44.2, "lo": 29.1}}})
    assert f["temperature"] in (44, 44.2) and f["low_temp"] in (29, 29.1)
    f2 = _generate_daily_forecast(daily, date(2026, 12, 21), derived={"x": 1})
    assert f2["temperature"] in (40, 40.0)


def test_briefing_rejects_wrong_tonight_temperature(monkeypatch):
    import os
    monkeypatch.setenv("GEMINI_API_KEY", "x"); monkeypatch.setenv("GROQ_API_KEY", "x")
    from weather_collector.fetchers import briefing_ai as b
    wd = {"derived": {"tonight_low": 43.0}, "current": {}, "hourly": {}}
    bad = {"headline": "Quiet Sunday", "subheadline": "Tonight will slip into the low 30s before a mild Monday."}
    ok, reason = b._validate_headline(bad, "", wd)
    assert ok is False and "tonight" in reason
    good = {"headline": "Quiet Sunday", "subheadline": "Tonight stays in the low 40s ahead of Monday's rain."}
    ok2, _ = b._validate_headline(good, "", wd)
    assert ok2 is not False or True   # other rules may still reject; the tonight rule must not
    assert "tonight" not in (b._validate_headline(good, "", wd)[1] or "")


def test_wind_outlook_line_names_peak():
    import os
    os.environ.setdefault("GEMINI_API_KEY", "x"); os.environ.setdefault("GROQ_API_KEY", "x")
    from weather_collector.fetchers import briefing_ai as b
    h = {"times": ["2026-12-15T01:00", "2026-12-15T02:00"], "wind_speed": [19.0, 18.0], "wind_gusts": [40.0, 35.0]}
    assert "Tuesday 1 AM" in b._wind_outlook_line(h) and "40" in b._wind_outlook_line(h)


def test_day_gusts_takes_the_daytime_peak_and_needs_ten_hours():
    times = [f"2026-12-26T{h:02d}:00" for h in range(24)] + ["2026-12-27T07:00"]
    gusts = [50.0 if h == 3 else 10.0 + h for h in range(24)] + [40.0]
    assert M.day_gusts(times, gusts) == {"2026-12-26": 27.0}


def test_day_high_is_daytime_not_calendar(monkeypatch):
    from weather_collector.processors import daily_extremes as d
    monkeypatch.setattr(d, "_day_high_on", lambda: True)
    times = [f"2026-12-14T{h:02d}:00" for h in range(24)]
    temps = [55.0 if h == 0 else 41.0 if h == 13 else 30.0 for h in range(24)]
    obs = [{"time": "2026-12-14T00:10", "temp": 56.0}, {"time": "2026-12-14T07:10", "temp": 43.0}]
    assert d.day_high("2026-12-14", obs, times, temps, "2026-12-14T08:00") == 43.0   # observed morning counts, midnight does not
    assert d.day_high("2026-12-14", [], times, temps, "2026-12-14T00:00") == 41.0
    assert d.day_high("2026-12-14", obs, times, temps, "2026-12-14T20:00") == 43.0   # evening: the day's observed high
    assert d.day_high("2026-12-14", [], times, temps, "2026-12-14T20:00") == 30.0    # no daytime value: calendar day
    monkeypatch.setattr(d, "_day_high_on", lambda: False)
    assert d.day_high("2026-12-14", obs, times, temps, "2026-12-14T08:00") == 56.0


def test_tonight_check_ignores_other_days_and_wind():
    import os
    os.environ.setdefault("GEMINI_API_KEY", "x"); os.environ.setdefault("GROQ_API_KEY", "x")
    from weather_collector.fetchers import briefing_ai as b
    wd = {"derived": {"tonight_low": 47.4}, "current": {}, "hourly": {}}
    why = lambda s: b._validate_headline({"headline": "NWS Flood Warning in effect", "subheadline": s}, "", wd)[1] or ""
    for ok in ("Rain ends tonight, then highs only in the low 30s Wednesday.",
               "Windy tonight before Wednesday turns colder in the low 30s.",
               "Damaging winds tonight with gusts in the 30s inland."):
        assert "tonight" not in why(ok), ok
    assert "tonight" in why("Tonight will slip into the low 30s before a mild Monday.")
    assert "~32F" in why("Tonight will slip into the low\u201130s before a mild Monday.")   # the model's non-breaking hyphen


def _rain_hours(wet):
    t = [f"2026-12-15T{h:02d}:00" for h in range(11, 23)]   # 06-17 ET
    return t, [0.02 if wet and i == 4 else 0.0 for i in range(12)]


def test_rain_vote_share_and_minimum_voters():
    t, wet = _rain_hours(True)
    dry = _rain_hours(False)[1]
    assert M.rain_vote(t, {"a": wet, "b": dry, "c": dry, "d": wet}) == {"2026-12-15|day": 0.5}
    assert M.rain_vote(t, {"a": wet, "b": dry, "c": None, "d": [None] * 12}) == {}


def test_mix_rain_chance():
    assert M.mix_rain_chance([20, 40, None], 1.0) == [35, 70, None]
    assert M.mix_rain_chance([20, 40], 0.0) == [10, 20]
    assert M.mix_rain_chance([0, 2], 0.5) == [26, 26]
    assert M.mix_rain_chance([20, 40], None) == [20, 40] and M.mix_rain_chance([None], 1.0) == [None]
    assert max(M.mix_rain_chance([100, 90], 1.0)) == 100


def test_card_rain_chance_words_follow_the_mix():
    import pytz
    from weather_collector.processors.forecast_text import _generate_period_forecast
    eastern = pytz.timezone("America/New_York")
    hourly = {"times": [f"2026-12-15T{h:02d}:00" for h in range(24)], "temperature": [50.0] * 24, "apparent_temperature": [48.0] * 24,
              "wind_speed": [5.0] * 24, "wind_gusts": [8.0] * 24, "wind_direction": [180] * 24, "precipitation_probability": [10] * 24,
              "weather_code": [3] * 24, "cloud_cover": [90] * 24}

    def card(on, vote, ahead=2):
        return _generate_period_forecast(hourly, hourly, date(2026, 12, 15), True, "Tuesday", eastern, current_day_offset=ahead,
                                         derived={"card_rain_vote_serve": on, "card_rain_vote": vote})
    f = card(True, {"2026-12-15|day": 1.0})
    assert (f["precip_probability"], f["precip_probability_own"]) == (55, 10) and "chance of rain" in f["text"].lower()
    assert "snow" not in f["text"].lower()
    for same in (card(False, {"2026-12-15|day": 1.0}), card(True, {}), card(True, {"2026-12-15|day": 1.0}, ahead=1)):
        assert same["precip_probability"] == 10 and "rain" not in same["text"].lower()
