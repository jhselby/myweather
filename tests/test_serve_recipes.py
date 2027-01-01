"""Golden test of the served path (weather_collector/processors/serve.py, docs/SERVED_PATH.md).

Every hour 0-47 gets every input the recipes read; the real switch doc (bundled) and a fresh URMA table are used, and the
whole RECIPES sequence runs. The final value and applied tag per field x lead must match the map.
"""
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pytest

from weather_collector import runtime_tables
from weather_collector.processors import serve
from weather_collector.processors import urma_blend_shadow as u

BUNDLED = json.loads(u.SERVE_PATH.read_text())
W = [0.5, 0.3, 0.2]          # HRRR, NBM, ECMWF
BIAS = [1.0, -1.0, 0.0]
URMA = {"fitted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M"),
        "fields": {f: {"bands": {b: {"w": W, "bias": BIAS} for b in ("0-5", "6-11", "12-23", "24-47")}}
                   for f in ("t", "ws", "wg", "dp")}}


# the 12-15 fixture tick predates v0.7.217 (cc mean), so it is checked with that switch off
PRE_CC = dict(BUNDLED, serve_cc_long=False, serve_t_gbm=False, serve_t_gbm_short=False, serve_h_gbm=False, serve_sr_gbm=False, serve_sr_gbm_short=False, serve_wg_gbm=False, serve_t_nudge=False, serve_t_gbm_1h=False, serve_h_gbm_short=False)   # tick fixtures from before v0.7.222 (t residual)


from weather_collector.processors import t_resid_gbm as _tg
TGBM = dict(json.loads(_tg.TABLE_PATH.read_text()), fit_through=datetime.now(timezone.utc).strftime("%Y-%m-%d"))   # fresh, as refit daily
NUDGE = {"bias": {"gem": -1.0, "ecmwf": 1.0}, "fit_through": TGBM["fit_through"]}
HGBM = dict(TGBM)   # same tree format; the humidity test only needs a valid, fresh table


@pytest.fixture
def docs(monkeypatch):
    def get(name, *a, **k):
        return URMA if name == u.TABLE_NAME else NUDGE if name == "t_nudge.json" else TGBM if name == _tg.TABLE else HGBM if name in ("t_near_resid_gbm.json", "h_near_resid_gbm.json", "h_resid_gbm.json", "sr_resid_gbm.json", "wg_resid_gbm.json") else BUNDLED
    monkeypatch.setattr(runtime_tables, "get", get)


def _entry(lead):
    e = {"v": f"2026-12-15T{lead % 24:02d}:00"}
    for f, (hr, nb, ec) in {"t": (50.0, 48.0, 46.0), "ws": (10.0, 12.0, 8.0), "wg": (18.0, 22.0, 15.0),
                            "dp": (40.0, 41.0, 39.0)}.items():
        e.update({f: hr + 0.5, f"{f}_l1": hr, f"{f}_raw_nbm": nb, f"{f}_ecmwf": ec, f"{f}_selector_source": "tblend"})
    e.update({"t_l2": 50.8, "t_applied": "tblend", "h_applied": "tblend", "h": 80, "h_nws": 70, "h_tblend_scope_shadow": "field",
              "ch": 30, "ch_l1": 90, "ch_applied": "l6", "ch_l6": 30, "ch_selector_source": "hrrr",
              "wd": 200, "wd_nws": 350, "wd_raw_nbm": 10,
              "pp": 20, "pp_nws": 60, "pp_raw_nbm": 40, "pa": 0.10, "pa_raw_nbm": 0.20, "pa_nws": 0.30,
              "cc": 40, "cc_raw_nbm": 40, "cc_nws": 70})
    return e


def _urmab(f, floor=None):
    v = sum(w * (x - b) for w, x, b in zip(W, {"t": (50, 48, 46), "ws": (10, 12, 8), "wg": (18, 22, 15),
                                               "dp": (40, 41, 39)}[f], BIAS))
    return round(v if floor is None else max(floor, v), 1)


def _platt(p, band):
    a, b = BUNDLED["pp_cal"][band]
    z = a * math.log(p / (1 - p)) + b
    return 100.0 / (1.0 + math.exp(-z))


def test_bundled_switches_all_on():
    off = {k for k, v in BUNDLED.items() if k.startswith("serve") and v is not True}
    assert off <= {"serve_t_short", "serve_h_short", "serve_wind_cal_speed"}, "map assumes every switch on except serve_t_short (off since v0.7.215) and serve_h_short (off since v0.7.233); serve_wind_cal_speed is observed wind, not a forecast field (off since v0.7.219)"


@pytest.mark.parametrize("lead", range(48))
def test_every_hour_matches_the_map(docs, lead):
    e = _entry(lead)
    fired = serve.apply(e, lead)
    assert not [n for n in fired if n.startswith("!")]

    # t: 0-1h keeps the cascade/field blend; 2-5h L2-anchored (serve_t_short off, v0.7.215); 6-47h t_urmab
    if lead == 0:
        assert (e["t"], e["t_applied"]) == (50.5, "tblend")
    elif lead == 1:   # tblend, then the near-term residual (v0.7.246)
        assert (e["t_applied"], e["t_pre_tgbm"]) == ("tgbm", 50.5)
    elif lead < 6 and not BUNDLED.get("serve_t_short"):
        assert (e["t_applied"], e["t_pre_tgbm"]) == ("tnud", 51.3)   # l2amp, the residual (v0.7.242), then the nudge (v0.7.244)
        assert abs(e["t_tgbm"] - e["t_pre_tgbm"]) <= 6.0 and e["t_pre_tnud"] == e["t_tgbm"]
        assert e["t"] == round(e["t_tgbm"] + 0.3 * (45.0 - e["t_tgbm"]), 1)   # ECMWF only: 46 - 1
    else:   # 6-47h: t_urmab, then the v0.7.222 residual on top (kept as t_pre_tgbm, clamped to +-6 F)
        assert (e["t_applied"], e["t_pre_tgbm"]) == ("tgbm", _urmab("t"))
        assert 0 < abs(e["t"] - e["t_pre_tgbm"]) <= 6.0 and e["t_tgbm"] == e["t"]
    assert (e["dp"], e["dp_applied"]) == (_urmab("dp"), "urmab")
    # h: mean(served, weather.gov) from 2h on dp-independent hours
    if lead < 2:
        assert (e["h"], e["h_applied"]) == (80, "tblend")
    elif lead < 6:   # near-term residual (v0.7.246)
        assert (e["h_applied"], e["h_pre_hgbm"]) == ("hgbm", 80)
    else:   # mean, then the v0.7.238 residual on top
        assert (e["h_applied"], e["h_pre_hgbm"]) == ("hgbm", 75) and abs(e["h"] - 75) <= 15
    assert (e["ws"], e["ws_applied"]) == (_urmab("ws", 0.0), "urmab")
    if lead < 2:   # _entry wind is from 0 deg (open)
        assert (e["wg"], e["wg_applied"]) == (max(22.0, e["ws"]), "wgnbm")
    else:   # raw NBM, then the v0.7.243 residual on top
        assert (e["wg_applied"], e["wg_pre_ggbm"]) == ("ggbm", max(22.0, e["ws"])) and e["wg"] >= e["ws"]
    assert (e["wd"], e["wd_applied"]) == (0, "wdmix")          # circular mean of 350 and 10
    assert (e["ch"], e["ch_applied"]) == (90, "hrrr_sat")
    assert (e["pa"], e["pa_applied"]) == ((0.2, "pamix") if lead < 6 else (0.25, "pamix"))

    # cc: mean(raw NBM, weather.gov) at 24-47h only
    assert (e["cc"], e.get("cc_applied")) == ((40, None) if lead < 24 else (55, "ccmix"))

    mean3 = (20 + 60 + 40) / 3
    if lead < 20:
        band = "0-5" if lead < 6 else "6-11" if lead < 12 else "12-23"
        assert (e["pp"], e["pp_applied"]) == (int(round(_platt(0.20, band))), "ppcal")
    elif lead < 28:
        w = (lead - 20) / 8
        assert (e["pp"], e["pp_applied"]) == (int(round((1 - w) * _platt(0.20, "12-23") + w * mean3)), "ppseam")
    else:
        assert (e["pp"], e["pp_applied"]) == (int(round(mean3)), "ppmix")


def test_no_fallbacks_when_every_input_present(docs):
    hours = []
    for lead in range(48):
        e = _entry(lead)
        serve.apply(e, lead)
        hours.append(e)
    assert serve.fallbacks(hours, BUNDLED) == {}


def test_missing_nbm_rain_amount_counts_only_inside_its_horizon(docs):
    hours = []
    for lead in range(48):
        e = _entry(lead)
        if lead in (10, 46):
            e["pa_raw_nbm"] = None
        serve.apply(e, lead)
        hours.append(e)
    assert serve.fallbacks(hours, BUNDLED) == {"pa": 1}   # lead 10 counts, lead 46 is past NBM's hourly amounts


def test_stale_urma_table_shows_as_fallback(monkeypatch):
    stale = dict(URMA, fitted_at="2020-01-01T00:00")
    monkeypatch.setattr(runtime_tables, "get", lambda name, *a, **k: stale if name == u.TABLE_NAME else BUNDLED)
    hours = []
    for lead in range(48):
        e = _entry(lead)
        serve.apply(e, lead)
        hours.append(e)
    fb = serve.fallbacks(hours, BUNDLED)
    assert fb["t"] == 46 and fb["dp"] == 47 and fb["ws"] == 47   # lead 47 not counted; t 1-47h expects tgbm (no residual table in this stub)
    assert hours[3]["t_applied"] == "l2amp"                      # 2-5h falls back to the amplified L2
    assert hours[8]["ws_applied"] == "raw_nbm"                   # 6-23h falls back to raw NBM
    assert "h" in fb                                             # h mean needs the independent dp


def test_one_failing_step_does_not_skip_the_rest(docs, monkeypatch):
    def boom(entry, lead_h):
        raise RuntimeError("x")
    monkeypatch.setattr(serve, "RECIPES", tuple((n, boom if n == "ch_hrrr" else f) for n, f in serve.RECIPES))
    e = _entry(10)
    fired = serve.apply(e, 10)
    assert "!ch_hrrr" in fired and e["wd_applied"] == "wdmix" and e["pp_applied"] == "ppcal"


def test_live_tick_2026_12_15_was_on_recipe():
    snap = json.loads((Path(__file__).parent / "fixtures" / "served_tags_2026-12-15T10-17.json").read_text())
    assert serve.fallbacks(snap["hours"], PRE_CC) == {}


def test_gust_floored_at_final_wind_speed(docs):
    e = _entry(30)
    e["wg_raw_nbm"] = 5.0                                        # below every wind speed the recipes could serve
    serve.apply(e, 30)
    assert e["ws_applied"] == "urmab" and e["wg_pre_ggbm"] == e["ws"] == _urmab("ws", 0.0) and e["wg"] >= e["ws"]   # floored, then the residual


def test_fallback_tally_per_day_and_pruned():
    doc = {}
    serve.update_log(doc, "2026-12-15", {})
    serve.update_log(doc, "2026-12-15", {"t": 46, "ws": 48})
    serve.update_log(doc, "2026-12-15", {"t": 2})
    assert doc["days"]["2026-12-15"] == {"ticks": 3, "fallback_ticks": 2, "by_field": {"t": 48, "ws": 48},
                                         "max_streak": {"t": 2, "ws": 1}}
    for k in range(1, 20):
        serve.update_log(doc, f"2027-01-{k:02d}", {})
    assert len(doc["days"]) == serve.LOG_KEEP_DAYS and "2026-12-15" not in doc["days"]


def test_fallback_streak_resets_and_flags_digest():
    from datetime import date
    from analysis.runlog.build_executive_summary import serve_fallback_summary as s
    doc = {}
    serve.update_log(doc, "2026-12-16", {"t": 3})
    serve.update_log(doc, "2026-12-16", {})
    serve.update_log(doc, "2026-12-16", {"t": 3})
    assert doc["days"]["2026-12-16"]["max_streak"] == {"t": 1} and doc["streak"] == {"t": 1}
    assert "FALLBACK for more than one tick" not in s(doc, date(2026, 12, 16))
    serve.update_log(doc, "2026-12-16", {"t": 3})
    line = s(doc, date(2026, 12, 16))
    assert "FALLBACK for more than one tick" in line and "t 2 ticks" in line


def test_refit_staleness_line():
    from datetime import datetime, timezone
    from analysis.runlog.build_executive_summary import refit_staleness_summary as r
    now = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    ok = {"last_run_at": "2026-12-22T09:30Z", "last_run_ok": True, "tables": {
        "a.json": {"fitted_at": "2026-12-22T09:30", "reason": None},
        "sr.json": {"skipped": True, "reason": "seasonal"}}}
    assert r(ok, now) is None
    old = dict(ok, tables={"a.json": {"fitted_at": "2026-12-20T09:30", "reason": None}})
    assert "a.json fitted 50 h ago" in r(old, now)
    assert "refitter last ran 59 h ago" in r(dict(ok, last_run_at="2026-12-20T01:00Z"), now)
    assert "failures" in r(dict(ok, last_run_ok=False), now)


def test_digest_fallback_line():
    from datetime import date
    from analysis.runlog.build_executive_summary import serve_fallback_summary as s
    today = date(2026, 12, 16)
    clean = {"days": {"2026-12-15": {"ticks": 144, "fallback_ticks": 0, "by_field": {}}}}
    assert s(clean, today) is None
    bad = {"days": {"2026-12-16": {"ticks": 50, "fallback_ticks": 3, "by_field": {"t": 138, "ws": 144}}}}
    line = s(bad, today)
    assert "12-16: 3/50 ticks (ws 144 h, t 138 h)" in line
    assert "not updated since 2026-12-10" in s({"days": {"2026-12-10": {"ticks": 1, "fallback_ticks": 0}}}, today)


def test_digest_cc_short_layer_line(tmp_path):
    from datetime import date
    from analysis.runlog.build_executive_summary import cc_short_layer_summary as s
    rows = [{"field": "cc", "run_time": "2026-12-07T05:08", "lead_h": 3, "applied_layer": "l1"},
            {"field": "cc", "run_time": "2026-12-07T05:08", "lead_h": 4, "applied_layer": "l2_nbm"},
            {"field": "cc", "run_time": "2026-12-07T05:08", "lead_h": 30, "applied_layer": "l1"},   # 24-47h is not this check
            {"field": "t", "run_time": "2026-12-07T05:08", "lead_h": 3, "applied_layer": "l1"}]
    log = tmp_path / "log.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert "12-07: l1 1 h" in s(log, date(2026, 12, 7))
    assert s(log, date(2026, 12, 12)) is None                    # outside the 3-day window


def test_digest_switch_drift_line():
    from analysis.runlog.build_executive_summary import serve_switch_drift_summary as s
    assert s(dict(BUNDLED), BUNDLED) is None
    live = dict(BUNDLED, serve_wg=False)
    assert "serve_wg" in s(live, BUNDLED)


def test_push_script_refuses_invalid_doc():
    assert u._valid_serve({"serve": True, "serve_wg": "yes"}) == "serve_wg must be a bool"


def test_lead_47_not_counted():
    snap = json.loads((Path(__file__).parent / "fixtures" / "served_tags_2026-12-15T10-17.json").read_text())["hours"]
    snap = [dict(h) for h in snap]
    snap[47]["pa_applied"] = "l1"
    assert serve.fallbacks(snap, PRE_CC) == {}
    snap[46]["pa_applied"], snap[46]["pa_raw_nbm"] = "l1", 0.0   # NBM had the value, so missing the recipe counts
    assert serve.fallbacks(snap, PRE_CC) == {"pa": 1}


def test_pp_ecmwf_mean_at_12_19_only(monkeypatch):
    import math
    from weather_collector.processors import urma_blend_shadow as u
    tbl = {"12-23": [1.0, 0.5, -0.2]}
    monkeypatch.setattr(u.runtime_tables if hasattr(u, "runtime_tables") else __import__("weather_collector.runtime_tables", fromlist=["x"]),
                        "get", lambda *a, **k: {"serve": True, "serve_pp_ecmwf": True, "pp_ecmwf": tbl})
    e = {"pp": 30, "pp_l1": 40, "pp_nws": 60, "pa_ecmwf": 0.05}
    assert u.apply_pp_ecmwf(e, 15) is True
    z = 1.0 * math.log(0.4 / 0.6) + 0.5 * math.log1p(5.0) - 0.2
    lr = 100 / (1 + math.exp(-z))
    assert e["pp"] == int(round((30 + lr + 60) / 3)) and e["pp_applied"] == "ppecmwf" and e["pp_pre_ppecmwf"] == 30
    for lead in (11, 20, 30):
        f = {"pp": 30, "pp_l1": 40, "pp_nws": 60, "pa_ecmwf": 0.05}
        assert u.apply_pp_ecmwf(f, lead) is False and f["pp"] == 30
    g = {"pp": 30, "pp_l1": 40, "pp_nws": 60}
    assert u.apply_pp_ecmwf(g, 15) is False and g["pp"] == 30   # no ECMWF hour: unchanged


def test_pp_ecmwf_off_when_switch_off(monkeypatch):
    from weather_collector.processors import urma_blend_shadow as u
    import weather_collector.runtime_tables as rt
    monkeypatch.setattr(rt, "get", lambda *a, **k: {"serve": True, "serve_pp_ecmwf": False, "pp_ecmwf": {"12-23": [1, 0, 0]}})
    e = {"pp": 30, "pp_l1": 40, "pp_nws": 60, "pa_ecmwf": 0.05}
    assert u.apply_pp_ecmwf(e, 15) is False and e["pp"] == 30


def test_t_gbm_off_leaves_t_urmab(docs, monkeypatch):
    monkeypatch.setitem(BUNDLED, "serve_t_gbm", False)
    e = _entry(12)
    serve.apply(e, 12)
    assert (e["t"], e["t_applied"]) == (_urmab("t"), "urmab") and "t_tgbm" not in e


def test_t_gbm_short_off_leaves_l2amp(docs, monkeypatch):
    monkeypatch.setitem(BUNDLED, "serve_t_gbm_short", False)
    e = _entry(3)
    serve.apply(e, 3)
    assert (e["t"], e["t_applied"]) == (51.3, "l2amp") and "t_tgbm" not in e


def test_t_gbm_pure_python_matches_sklearn_free_table():
    """The exported trees reproduce their own recorded base+leaf walk: a NaN feature row and a normal row both give finite output."""
    from weather_collector.processors import t_resid_gbm as g
    doc = json.loads(g.TABLE_PATH.read_text())
    assert g.validate_table(doc) is None
    assert len(doc["features"]) == 18 and doc["shrink"] == 0.5
    nan = float("nan")
    for x in ([40.0] + [nan] * 17, [40.0, 38.0, 41.0, 39.0, -2.0, 1.0, -1.0, 12, 14, 8.0, 0.5, 0.8, 30.0, 200.0, -1.0, 0.0, 0, 1]):
        assert abs(g.predict(doc, x)) < 20


def test_t_gbm_stale_table_stops_serving():
    """MAX_AGE_DAYS is enforced: a table fit more than 45 d ago (or with no fit_through) does not serve."""
    from datetime import date, timedelta
    from weather_collector.processors import t_resid_gbm as g
    today = date(2027, 3, 1)
    assert g._stale({"fit_through": str(today - timedelta(days=g.MAX_AGE_DAYS))}, today) is False
    assert g._stale({"fit_through": str(today - timedelta(days=g.MAX_AGE_DAYS + 1))}, today) is True
    assert g._stale({}, today) is True and g._stale({"fit_through": "bad"}, today) is True


def test_t_gbm_stale_table_leaves_t_urmab(docs, monkeypatch):
    from weather_collector.processors import t_resid_gbm as g
    monkeypatch.setattr(g, "_stale", lambda doc, today=None: True)
    e = _entry(12)
    serve.apply(e, 12)
    assert (e["t"], e["t_applied"]) == (_urmab("t"), "urmab") and "t_tgbm" not in e


def test_h_gbm_off_leaves_hmix(docs, monkeypatch):
    monkeypatch.setitem(BUNDLED, "serve_h_gbm", False)
    e = _entry(12)
    serve.apply(e, 12)
    assert (e["h"], e["h_applied"]) == (75, "hmix") and "h_hgbm" not in e


def test_card_own_weight_cuts_weather_gov_share(monkeypatch):
    """v0.7.245: weather.gov keeps 1/4 of the high and none of the low on days 2-6."""
    from datetime import date
    from weather_collector.processors import multiday as M
    monkeypatch.setattr(M, "_serve_flag", lambda key: True)
    serve = {"2026-12-23": {"hi": 40.0, "lo": 30.0}, "2026-12-28": {"hi": 60.0, "lo": 50.0}}
    M.mean_with_nws(serve, {(d, k): v + 4 for d, e in serve.items() for k, v in e.items()}, date(2026, 12, 21))
    assert serve == {"2026-12-23": {"hi": 41.0, "lo": 30.0}, "2026-12-28": {"hi": 60.0, "lo": 50.0}}


def test_card_mean_with_nws_only_served_cells(monkeypatch):
    """v0.7.230, serve_card_own_weight off: card highs and lows d2-6 average with weather.gov; d1 lows (tomorrow night blend) and d7+ (NBM) untouched."""
    from datetime import date
    from weather_collector.processors import multiday as M
    from weather_collector.processors.multiday import mean_with_nws
    monkeypatch.setattr(M, "_serve_flag", lambda key: False)
    today = date(2026, 12, 21)
    serve = {"2026-12-22": {"lo": 30.0}, "2026-12-23": {"hi": 40.0, "lo": 30.0}, "2026-12-26": {"hi": 50.0, "lo": 40.0},
             "2026-12-28": {"hi": 60.0, "lo": 50.0}}
    nws = {(d, k): v + 4 for d, e in serve.items() for k, v in e.items()}
    mean_with_nws(serve, nws, today)
    assert serve["2026-12-22"] == {"lo": 30.0}                     # d1: tomorrow night's own blend
    assert serve["2026-12-23"] == {"hi": 42.0, "lo": 32.0}         # d2 hi + lo
    assert serve["2026-12-26"] == {"hi": 52.0, "lo": 42.0}         # d5: hi + lo
    assert serve["2026-12-28"] == {"hi": 60.0, "lo": 50.0}         # d7: NBM, untouched


def test_card_mean_with_nws_missing_nws_keeps_candidate():
    from datetime import date
    from weather_collector.processors.multiday import mean_with_nws
    serve = {"2026-12-23": {"hi": 40.0}}
    mean_with_nws(serve, {}, date(2026, 12, 21))
    assert serve == {"2026-12-23": {"hi": 40.0}}


def _sr_entry(lead, sr=200):
    return dict(_entry(lead), sr=sr, sr_l1=180, sr_raw_nbm=220, sr_applied="tblend", sr_selector_source="tblend")


def test_sr_gbm_serves_daylight_only(docs):
    """v0.7.240: residual on the sr tblend; hours 0-1 and night are untouched; writeback source stays tblend."""
    from weather_collector.processors import sr_resid_gbm as m
    e = _sr_entry(36)
    assert "sr_gbm" in serve.apply(e, 36)
    assert (e["sr_applied"], e["sr_pre_sgbm"], e["sr_selector_source"]) == ("sgbm", 200, "tblend")
    assert e["sr"] == e["sr_sgbm"] >= 0 and abs(e["sr"] - 200) <= m.MAX_ADJ
    for lead, sr in ((1, 200), (24, 0)):      # nearer than 2 h; midnight
        e = _sr_entry(lead, sr)
        serve.apply(e, lead)
        assert (e["sr"], e["sr_applied"]) == (sr, "tblend") and "sr_sgbm" not in e
    night, day = _sr_entry(24, 0), _sr_entry(36)
    on = {"serve": True, "serve_sr_gbm": True}
    assert "sr" not in serve.fallbacks([{}] * 36 + [night], on)      # night is not a fallback
    assert serve.fallbacks([{}] * 36 + [day], on)["sr"] == 1          # daylight hour still on the tblend is


def test_sr_gbm_reaches_overcast_daylight_zeros(docs):
    """v0.7.241: a noon hour the blend serves as 0 is still corrected, never below 0; daylight follows the sun."""
    from weather_collector.processors import sr_resid_gbm as m
    e = _sr_entry(36, 0)      # 12:00
    serve.apply(e, 36)
    assert (e["sr_applied"], e["sr_pre_sgbm"]) == ("sgbm", 0) and e["sr"] >= 0
    assert [m.daylight(f"2026-12-15T{h:02d}:00", 0) for h in (6, 8, 15, 17)] == [False, True, True, False]
    assert m.daylight("2026-06-20T05:00", 0) is False and m.daylight("2026-06-20T06:00", 0) is True


def test_sr_gbm_short_has_its_own_switch(docs, monkeypatch):
    """v0.7.251: 2-23 h follows serve_sr_gbm_short, 24-47 h follows serve_sr_gbm."""
    e = _sr_entry(12); serve.apply(e, 12)
    assert e["sr_applied"] == "sgbm"
    monkeypatch.setitem(BUNDLED, "serve_sr_gbm_short", False)
    off, far = _sr_entry(12), _sr_entry(36)
    serve.apply(off, 12); serve.apply(far, 36)
    assert (off["sr_applied"], far["sr_applied"]) == ("tblend", "sgbm")


def test_sr_gbm_does_not_move_t_and_h(docs, monkeypatch):
    """t and h residual models read the unadjusted sr."""
    a = _sr_entry(36); serve.apply(a, 36)
    monkeypatch.setitem(BUNDLED, "serve_sr_gbm", False)
    b = _sr_entry(36); serve.apply(b, 36)
    assert (a["t"], a["h"]) == (b["t"], b["h"]) and b["sr"] == 200 and b["sr_applied"] == "tblend"


def test_sr_gbm_bundled_table_valid():
    from weather_collector.processors import sr_resid_gbm as m, t_resid_gbm as g
    assert g.validate_table(json.loads(m.TABLE_PATH.read_text())) is None


def test_pair_log_state_keeps_unadjusted_sr():
    """state_fc.solar_wm2 (a t/h residual feature) is the value from before the sr residual."""
    import inspect
    from weather_collector.processors import forecast_error_log as f
    assert 'state_fc["solar_wm2"] = target_hour["sr_pre_sgbm"]' in inspect.getsource(f)


def test_wg_gbm_skips_sheltered_wind_and_off_switch(docs, monkeypatch):
    from analysis import _truth
    from weather_collector.processors import wg_resid_gbm as m
    assert (m.SHELTERED_FROM, m.SHELTERED_TO) == (_truth.SHELTERED_FROM, _truth.SHELTERED_TO)
    e = {"v": "2026-12-15T12:00", "wg": 20.0, "wg_applied": "wgnbm", "wd": 90, "ws": 8.0}
    assert m.apply(e, 12) is False and e["wg"] == 20.0
    monkeypatch.setitem(BUNDLED, "serve_wg_gbm", False)
    assert m.apply(dict(e, wd=300), 12) is False


def test_t_nudge_sources_floor_and_switch(docs, monkeypatch):
    from weather_collector.processors import t_nudge as m
    base = {"t": 50.0, "t_applied": "tgbm", "t_gem": 43.0, "t_ecmwf": 47.0}
    e = dict(base)
    assert m.apply(e, 3) and e["t"] == 48.5 and (e["t_applied"], e["t_pre_tnud"]) == ("tnud", 50.0)   # mean(44, 46) = 45
    e = dict(base, dp=49.5)
    assert m.apply(e, 3) and e["t"] == 49.5                       # never below dew point
    assert not m.apply(dict(base), 6) and not m.apply(dict(base, t_applied="l2amp"), 3)
    assert not m.apply({"t": 50.0, "t_applied": "tgbm"}, 3)       # no source
    monkeypatch.setitem(BUNDLED, "serve_t_nudge", False)
    assert not m.apply(dict(base), 3)


def test_t_nudge_bundled_table_valid():
    from weather_collector.processors import t_nudge as m
    assert m.validate_table(json.loads(m.TABLE_PATH.read_text())) is None
    assert m.validate_table({"bias": {"gem": 40}, "fit_through": "2026-12-27"}) is not None


def test_near_term_residuals_t_1h_and_h_2_5h(docs, monkeypatch):
    """v0.7.246: t at 1 h and h at 2-5 h get their own residual on the field tblend; 0 h is untouched; each has a switch."""
    def e0(lead):
        return dict(_entry(lead), t_applied="tblend", h_applied="tblend")
    e = e0(1); serve.apply(e, 1)
    assert (e["t_applied"], e["t_pre_tgbm"], e["t_selector_source"], e["h_applied"]) == ("tgbm", 50.5, "tblend", "tblend")
    e = e0(0); serve.apply(e, 0)
    assert (e["t"], e["t_applied"], e["h_applied"]) == (50.5, "tblend", "tblend")
    e = e0(4); serve.apply(e, 4)
    assert (e["h_applied"], e["h_pre_hgbm"]) == ("hgbm", 80) and 0 <= e["h"] <= 100
    monkeypatch.setitem(BUNDLED, "serve_t_gbm_1h", False)
    monkeypatch.setitem(BUNDLED, "serve_h_gbm_short", False)
    e = e0(1); serve.apply(e, 1)
    assert (e["t"], e["t_applied"]) == (50.5, "tblend")
    e = e0(4); serve.apply(e, 4)
    assert (e["h"], e["h_applied"]) == (80, "tblend")


def test_near_term_bundled_tables_valid():
    from weather_collector.processors import t_resid_gbm as g
    for n in ("t_near_resid_gbm.json", "h_near_resid_gbm.json"):
        assert g.validate_table(json.loads(g.TABLE_PATH.with_name(n).read_text())) is None


def test_dew_point_capped_at_final_temperature():
    e = {"t": 47.1, "dp": 47.2}
    assert serve._dp_cap(e, 2) and (e["dp"], e["dp_pre_cap"]) == (47.1, 47.2)
    assert not serve._dp_cap({"t": 47.1, "dp": 47.1}, 2) and not serve._dp_cap({"t": None, "dp": 40}, 2)
    assert serve.RECIPES[-1][0] == "dp_cap"


@pytest.mark.parametrize("lead,ws,fires", [(1, 3.0, False), (2, 3.0, True), (30, 4.9, True), (30, 5.0, False), (47, 0.0, True)])
def test_dp_light_wind_mean(docs, lead, ws, fires):
    e = {"dp": 40.0, "dp_nws": 36.0, "ws": ws, "dp_urmab_independent": True, "dp_applied": "urmab"}
    assert u.apply_dp_still(e, lead) is fires
    assert (e["dp"], e["dp_applied"]) == ((38.0, "dpstill") if fires else (40.0, "urmab"))


def test_dp_light_wind_mean_leaves_dependent_dp_and_missing_nws(docs):
    for e in ({"dp": 40.0, "dp_nws": 36.0, "ws": 2.0}, {"dp": 40.0, "ws": 2.0, "dp_urmab_independent": True}):
        assert not u.apply_dp_still(e, 10)
        assert e["dp"] == 40.0
