"""v0.7.247. 12-28 northeast storm: the headline said "gusts up to 35 mph" (the current gust) with 56 forecast at 4 PM, the card
said "Calm at the cove despite northeast gusts to 56 mph" under a High Wind Warning, and "NWS High Wind Warning in effect" was
rejected all evening because of the word "high"."""
import os
from datetime import datetime, timedelta

import pytz

os.environ.setdefault("GEMINI_API_KEY", "test")

from weather_collector.fetchers import briefing_ai as b  # noqa: E402
from weather_collector.processors import forecast_text as ft  # noqa: E402
from weather_collector.processors.decay_apply import recompute_derived_moisture_arrays  # noqa: E402
from weather_collector.processors.wind_risk import impact_label, wind_warning_between  # noqa: E402

ET = pytz.timezone("America/New_York")
NOON = ET.localize(datetime(2026, 12, 28, 12, 10))
EVE = ET.localize(datetime(2026, 12, 28, 20, 8))
WARN = [{"event": "High Wind Warning", "onset": "2026-12-28T10:00:00-05:00", "ends": "2026-12-28T22:00:00-05:00"}]
GUSTS = [42.3, 44.5, 48.5, 52.8, 56.1, 55.3, 51.9, 49.2, 43.8, 36.2, 28.4, 24.6] + [15.0] * 24
TIMES = [(datetime(2026, 12, 28, 12) + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(36)]


def wd(alerts=WARN, gusts=GUSTS):
    return {"current": {"weather_description": "Light Rain"}, "alerts": alerts, "pirate_weather": {},
            "hourly": {"times": TIMES, "wind_gusts": gusts, "cloud_cover": [99] * 36, "precipitation": [0.03]}}


def ok(headline, now, data=None, sub=""):
    return b._validate_headline({"headline": headline, "subheadline": sub}, "rain", data or wd(), now=now)[0]


def test_period_peak():
    assert b._period_peak_gust(wd()["hourly"], NOON) == (56.1, "this afternoon", "4 PM")
    assert b._period_peak_gust(wd()["hourly"], EVE) == (43.8, "tonight", "8 PM")
    assert b._period_peak_gust({}, NOON) is None


def test_headline_must_use_the_peak():
    assert not ok("Rainy, windy 47°F with NNE gusts up to 35 mph", NOON)
    assert ok("Rainy, windy 47°F with NNE gusts up to 56 mph", NOON)
    assert ok("Rain, gusts now 35 mph and building", NOON)


def test_storm_is_never_calm():
    assert not ok("Rainy with a calm breeze at 47°F", NOON)
    assert not ok("Rain and light winds", EVE, wd(gusts=[12.0] * 36))          # warning alone is enough
    assert ok("Rain and light winds", EVE, wd(alerts=[], gusts=[12.0] * 36))


def test_high_wind_warning_headline_allowed_at_night():
    assert ok("NWS High Wind Warning in effect", EVE)
    assert not ok("Rainy with a high near 50", EVE)


def test_labels():
    assert impact_label(3, 56) == "Partly sheltered" and impact_label(3, 39) == "Calm"
    assert impact_label(3, 20, warned=True) == "Partly sheltered" and impact_label(25, 56) == "Windy"


def test_warning_overlap():
    h = timedelta(hours=1)
    assert wind_warning_between(WARN, NOON, NOON) and not wind_warning_between(WARN, EVE + 3 * h, EVE + 9 * h)
    assert not wind_warning_between([dict(WARN[0], event="Wind Advisory")], NOON, NOON)


def _tomorrow(gust, alerts=None):
    now = datetime.now(ET)
    d0 = now.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    n = 96
    hrs = {"times": [(d0 + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(n)]}
    for k, v in {"temperature": 47.0, "corrected_temperature": 47.0, "wind_speed": 25.0, "wind_gusts": gust, "wind_direction": 70,
                 "cloud_cover": 99, "weather_code": 3, "precipitation_probability": 0, "precipitation": 0.0,
                 "apparent_temperature": 40.0, "corrected_apparent_temperature": 40.0}.items():
        hrs[k] = [v] * n
    day = (now + timedelta(days=1)).date()
    out = ft.generate_forecast_text({"hrrr": hrs, "gfs": hrs}, {"time": []}, alerts=alerts)
    return next(p for p in out if p["date"] == day.isoformat() and p["is_daytime"]), day


def test_card_text():
    p, day = _tomorrow(56.0)
    assert "gusts to 56 mph, partly sheltered at the cove." in p["text"] and "Calm" not in p["text"]
    assert p["wind_worry_label"] == "Partly sheltered"
    p, _ = _tomorrow(30.0)
    assert "Calm at the cove despite" in p["text"]
    noon = ET.localize(datetime.combine(day, datetime.min.time()).replace(hour=12)).isoformat()
    p, _ = _tomorrow(30.0, [{"event": "High Wind Warning", "onset": noon, "ends": noon}])
    assert "partly sheltered" in p["text"] and "Calm" not in p["text"]


def test_served_dew_point_capped_at_temperature():
    d = {"hourly": {"corrected_temperature": [47.1, 48.0, None], "corrected_dew_point": [47.2, 45.0, 40.0]}}
    recompute_derived_moisture_arrays(d)
    assert d["hourly"]["corrected_dew_point"] == [47.1, 45.0, 40.0]
