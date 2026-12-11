"""wind_gain: per-station gain fit leave-one-day-out against URMA; corrected ws beats the published octant-max median."""
from datetime import datetime, timezone

from analysis.mesonet_validation import wind_gain


def _h(day, hr):
    return datetime(2026, 12, day, hr, tzinfo=timezone.utc).timestamp()


def test_gain_removes_constant_underread():
    stations = {f"s{i}": i for i in range(8)}   # one station per octant
    octs = {s: i for s, i in stations.items()}
    ref, wsh = {}, {}
    for day in (1, 2, 3, 4):
        for hr in range(0, 24):
            u = 10.0 + (hr % 5)
            h = _h(day, hr)
            ref[h] = u
            wsh[h] = {s: 0.4 * u for s in stations}   # every anemometer reads 40% of open air
    out = wind_gain(wsh, ref, octs)
    assert out["published"]["bias"] < -5
    assert abs(out["gain_median"]["bias"]) < 0.05
    assert out["gain_median"]["mae"] < out["published"]["mae"] / 10


def test_too_little_history_returns_none_or_skips():
    ref = {_h(1, 0): 10.0}
    wsh = {_h(1, 0): {"a": 4.0}}
    assert wind_gain(wsh, ref, {"a": 0}) is None


def test_wind_direction_offset_removes_mounting_rotation():
    from analysis.mesonet_validation import wind_direction
    offsets = {"a": 0, "b": 90, "c": -60, "d": 150}   # station mounting rotations
    ref_dir, ref_ws, wdh = {}, {}, {}
    for day in (1, 2, 3, 4):
        for hr in range(24):
            h = _h(day, hr); true = (hr * 15) % 360
            ref_dir[h], ref_ws[h] = true, 12.0
            wdh[h] = {s: (6.0, (true + o) % 360) for s, o in offsets.items()}
    out = wind_direction(wdh, ref_dir, ref_ws)
    assert out["vector_mean"]["mae_deg"] > 20
    assert out["offset_vector_mean"]["mae_deg"] < 1.5
