"""v0.7.195 calibrated Mesonet wind: per-station gain and turn, live behind serve_wind_cal, legacy kept, airport floor wins."""
from datetime import datetime, timezone

from weather_collector import runtime_tables
from weather_collector.processors import wind_blend, wind_cal

DOC = {"fitted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M"),   # always fresh: the table goes stale after 4 days
        "n_rows_kept": 9000, "stations": {
    str(i): {"speed_gain": 0.5, "gust_gain": 0.5, "dir_offset": off, "dir_ok": True}
    for i, off in enumerate((0, 90, -60, 150, 30, -30))}}


def _tempest(ws=5.0, wg=8.0, true_dir=100.0):
    return {"stations": [{"station_id": i, "valid": True, "age_minutes": 1, "wind_avg_mph": ws, "wind_gust_mph": wg,
                          "wind_direction": (true_dir + e["dir_offset"]) % 360}
                         for i, e in ((int(k), v) for k, v in DOC["stations"].items())]}


def test_validate():
    assert wind_cal.validate_table(DOC) is None
    bad = {"stations": {str(i): {"speed_gain": 5.0} for i in range(6)}}
    assert "out of range" in wind_cal.validate_table(bad)
    assert "fewer" in wind_cal.validate_table({"stations": {"1": {"speed_gain": 0.5}}})


def test_calibrate_scales_and_unrotates():
    c = wind_cal.calibrate(_tempest(), DOC)
    assert c["speed"] == 10.0 and c["gust"] == 16.0 and c["n"] == 6
    assert abs(((c["direction"] - 100 + 180) % 360) - 180) < 0.5
    assert wind_cal.calibrate({"stations": _tempest()["stations"][:3]}, DOC) is None   # too few stations


def _cur():
    return {"wind_speed": 4.0, "wind_gusts": 6.0, "wind_direction": 300.0}


def test_apply_serves_calibrated_and_keeps_legacy(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda name, *a, **k: DOC if "wind_cal" in name else {"serve": True, "serve_wind_cal": True})
    cur = _cur()
    wind_blend._apply_wind_cal(cur, _tempest(), {}, None)
    assert cur["wind_speed"] == 10.0 and cur["wind_speed_legacy"] == 4.0 and cur["wind_direction_legacy"] == 300.0
    assert abs(cur["wind_direction"] - 100) < 0.5 and cur["wind_aggregation"].startswith("station_gain")


def test_apply_shadow_only_when_switch_off(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda name, *a, **k: DOC if "wind_cal" in name else {"serve": True})
    cur = _cur()
    wind_blend._apply_wind_cal(cur, _tempest(), {}, None)
    assert cur["wind_speed"] == 4.0 and cur["wind_speed_cal"] == 10.0


def test_airport_floor_wins(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda name, *a, **k: DOC if "wind_cal" in name else {"serve": True, "serve_wind_cal": True})
    cur = _cur()
    wind_blend._apply_wind_cal(cur, _tempest(), {"wind_speed_kt": 20}, {"wind_speed_kt": 22})   # airports ~24 mph > 1.4 x 10
    assert cur["wind_speed"] == 4.0 and cur["wind_cal_deferred"] == "airport floor"


def test_no_table_changes_nothing(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: None)
    cur = _cur()
    wind_blend._apply_wind_cal(cur, _tempest(), {}, None)
    assert cur == _cur()


def test_speed_switch_off_keeps_legacy_speed_serves_gust_and_dir(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda name, *a, **k: DOC if "wind_cal" in name else {"serve": True, "serve_wind_cal": True, "serve_wind_cal_speed": False})
    cur = _cur()
    wind_blend._apply_wind_cal(cur, _tempest(), {}, None)
    assert cur["wind_speed"] == 4.0 and cur["wind_gusts"] >= 4.0 and abs(cur["wind_direction"] - 100) < 0.5
    assert cur["wind_aggregation"].startswith("station_gain gust+dir")
