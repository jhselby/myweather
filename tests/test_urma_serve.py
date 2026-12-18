"""Serve switch for t_urmab (v0.7.114): replaces t, keeps t_pre_urmab, fails closed, kill switch works."""
from weather_collector.processors import urma_blend_shadow as u
from weather_collector import runtime_tables


def _entry():
    return {"t": 50.0, "t_selector_source": "tblend", "t_applied": "tblend", "t_urmab": 48.2}


def test_apply_serves_and_keeps_old(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    e = _entry()
    assert u.apply(e) is True
    assert e["t"] == 48.2 and e["t_pre_urmab"] == 50.0
    assert e["t_applied"] == "urmab" and e["t_selector_source"] == "urmab"


def test_kill_switch_off(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": False})
    e = _entry()
    assert u.apply(e) is False and e["t"] == 50.0 and "t_pre_urmab" not in e


def test_fails_closed_on_read_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply(_entry()) is False


def test_no_t_urmab_no_change(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    e = {"t": 50.0}
    assert u.apply(e) is False and e == {"t": 50.0}


def test_bundled_switch_valid():
    import json
    assert u._valid_serve(json.load(open(u.SERVE_PATH))) is None


def _doc(ws=True):
    from datetime import datetime, timezone
    cell = {"w": [0.2, 0.5, 0.3], "bias": [0.0, 0.0, 0.0]}
    d = {"fitted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M"),
         "fields": {"t": {"bands": {"6-11": {"w": [0, 1, 0], "bias": [0, 1.0, 0]}}}}}
    if ws:
        d["fields"]["ws"] = {"bands": {"6-11": cell}}
    return d


def test_ws_shadow_stamped_never_served(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: _doc())
    e = {"t_l1": 50, "t_raw_nbm": 51, "t_ecmwf": 49, "ws": 9.0, "ws_l1": 10.0, "ws_raw_nbm": 8.0, "ws_ecmwf": 6.0}
    u.stamp(e, 8)
    assert e["t_urmab"] == 50.0
    assert e["ws_urmab"] == round(0.2 * 10 + 0.5 * 8 + 0.3 * 6, 1)
    assert e["ws"] == 9.0


def test_ws_missing_table_or_input(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: _doc(ws=False))
    e = {"t_l1": 50, "t_raw_nbm": 51, "t_ecmwf": 49, "ws_l1": 10.0, "ws_raw_nbm": 8.0, "ws_ecmwf": 6.0}
    u.stamp(e, 8)
    assert "t_urmab" in e and "ws_urmab" not in e
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: _doc())
    e = {"ws_l1": 10.0, "ws_raw_nbm": 8.0}
    u.stamp(e, 8)
    assert "ws_urmab" not in e


def test_validate_ws_band():
    d = _doc()
    assert u.validate_table(d) is None
    d["fields"]["ws"]["bands"]["6-11"]["w"] = [0.5, 0.5, 0.5]
    assert "ws band" in u.validate_table(d)


def test_wg_shadow_two_way_no_ecmwf(monkeypatch):
    d = _doc()
    d["fields"]["wg"] = {"bands": {"0-5": {"w": [0.5, 0.5, 0.0], "bias": [2.0, -1.0, 0.0]}}}
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: d)
    e = {"wg": 9.0, "wg_l1": 14.0, "wg_raw_nbm": 10.0, "t_l1": 50, "t_raw_nbm": 51, "t_ecmwf": 49}
    u.stamp(e, 2)
    assert e["wg_urmab"] == round(0.5 * 12 + 0.5 * 11, 1)
    assert "t_urmab" not in e and e["wg"] == 9.0


# ---- v0.7.140: dew point served independently (6-23h), humidity untouched ----
def _dp_entry():
    return {"dp": 50.0, "dp_urmab": 51.5, "dp_selector_source": "tblend", "dp_applied": "tblend"}


def test_dp_switch_off(monkeypatch):
    import json
    assert json.load(open(u.SERVE_PATH))["serve_dp"] is True   # v0.7.175: served at 6-23h
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_dp": False})
    e = _dp_entry()
    assert u.apply_dp(e, 10) is False and e["dp"] == 50.0 and "dp_urmab_independent" not in e


def test_dp_serves_only_6_to_23h(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_dp": True})
    for lead, ok in ((3, False), (6, True), (11, True), (12, True), (23, True), (24, False), (40, False)):
        e = _dp_entry()
        assert u.apply_dp(e, lead) is ok, lead
        assert (e["dp"] == 51.5) is ok
    e = _dp_entry(); u.apply_dp(e, 8)
    assert e["dp_pre_dpurmab"] == 50.0 and e["dp_applied"] == "urmab" and e["dp_urmab_independent"] is True


def test_dp_keeps_earlier_pre_urmab(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_dp": True})
    e = _dp_entry(); e["dp_pre_urmab"] = 49.0
    u.apply_dp(e, 8)
    assert e["dp_pre_urmab"] == 49.0 and e["dp_pre_dpurmab"] == 50.0


def test_dp_fails_closed(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_dp(_dp_entry(), 8) is False


def test_recompute_skips_humidity_on_independent_hours():
    from weather_collector.processors.decay_apply import recompute_derived_moisture_arrays
    wd = {"hourly": {"corrected_temperature": [60.0, 60.0], "corrected_dew_point": [50.0, 50.0],
                     "corrected_humidity": [11.1, 22.2], "wind_speed": [3, 3], "direct_radiation": [0, 0],
                     "dp_independent": [True, False]}}
    recompute_derived_moisture_arrays(wd)
    assert wd["hourly"]["corrected_humidity"][0] == 11.1          # kept (independent dp)
    assert wd["hourly"]["corrected_humidity"][1] != 22.2          # rebuilt from (t, dp) as before


def _off_doc(off):
    return {"fitted_at": "2999-01-01T00:00", "fields": {"t": {"bands": {"6-11": {"w": [1, 0, 0], "bias": [0, 0, 0]}}},
                                                        "t_off": {"by_hour": off}}}


def test_stnoff_stamped_from_hour_offset(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: _off_doc({"22": 1.5}))
    e = {"v": "2026-11-24T22:00", "t": 40.0, "t_l1": 40.0, "t_raw_nbm": 40.0, "t_ecmwf": 40.0}
    u.stamp(e, 8)
    assert e["t_urmab"] == 40.0 and e["t_stnoff"] == 41.5


def test_stnoff_absent_without_offset_for_hour(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: _off_doc({"22": 1.5}))
    e = {"v": "2026-11-24T13:00", "t": 40.0, "t_l1": 40.0, "t_raw_nbm": 40.0, "t_ecmwf": 40.0}
    u.stamp(e, 8)
    assert "t_urmab" in e and "t_stnoff" not in e


def test_validate_rejects_absurd_offset():
    assert u.validate_table(_off_doc({"22": 9.0})) is not None
    assert u.validate_table(_off_doc({"22": 1.0})) is None


def _ch_entry():
    return {"ch": 61.0, "ch_l1": 12.0, "ch_applied": "l3", "ch_selector_source": "nbm"}


def test_ch_serves_hrrr_at_0_to_47h(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ch": True})
    for lead, ok in ((0, True), (3, True), (6, True), (23, True), (24, True), (47, True)):
        e = _ch_entry()
        assert u.apply_ch(e, lead) is ok, lead
        assert (e["ch"] == 12.0) is ok
    e = _ch_entry(); u.apply_ch(e, 8)
    assert e["ch_pre_hrrr"] == 61.0 and e["ch_applied"] == "hrrr_sat"


def test_ch_pre_hrrr_is_the_shown_layer_on_hrrr_routed_hours(monkeypatch):
    # entry["ch"] is the legacy L2 key on HRRR-routed hours; the app showed the applied layer (11-28 04:00: 64 vs 0).
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ch": True})
    e = {"ch": 64.0, "ch_l1": 64.0, "ch_l2": 64.0, "ch_chp": 0.0, "ch_applied": "chp", "ch_selector_source": "hrrr"}
    assert u.apply_ch(e, 8) is True
    assert e["ch_pre_hrrr"] == 0.0 and e["ch"] == 64.0


def test_applied_error_reads_error_l1_for_unstamped_hrrr_sat_rows():
    from analysis._prod import applied_error, prod_error
    old = {"applied_layer": "hrrr_sat", "error": -6.0, "error_l1": 30.0, "error_l4": 2.0}
    assert applied_error(old) == 30.0 and prod_error(old) == 30.0
    new = dict(old, error_hrrr_sat=31.0)
    assert applied_error(new) == 31.0
    assert applied_error({"applied_layer": "l4", "error_l4": 2.0}) == 2.0
    assert applied_error({"error": 1.0}) is None


def test_ch_off_without_key_or_on_error(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_ch(_ch_entry(), 8) is False
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_ch(_ch_entry(), 8) is False


def _ws_entry():
    return {"ws": 9.0, "ws_raw_nbm": 14.0, "ws_applied": "tblend", "ws_selector_source": "tblend"}


def test_ws_serves_raw_nbm_at_6_to_23h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws": True})
    for lead, ok in ((3, False), (5, False), (6, True), (23, True), (24, False), (40, False)):
        e = _ws_entry()
        assert u.apply_ws(e, lead) is ok, lead
        assert (e["ws"] == 14.0) is ok
    e = _ws_entry(); u.apply_ws(e, 8)
    assert e["ws_pre_urmab"] == 9.0 and e["ws_applied"] == "raw_nbm" and e["ws_selector_source"] == "nbm"
    assert e["ws_preempted_source_shadow"] == "tblend"


def test_ws_off_without_key_on_error_or_missing_nbm(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_ws(_ws_entry(), 8) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws": True})
    e = _ws_entry(); del e["ws_raw_nbm"]
    assert u.apply_ws(e, 8) is False and e["ws"] == 9.0
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_ws(_ws_entry(), 8) is False


def test_bundled_serve_doc_valid_and_ws_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert u._valid_serve(doc) is None and doc["serve_ws"] is True


def test_dp_long_on_in_bundle():
    import json
    assert json.load(open(u.SERVE_PATH)).get("serve_dp_long") is True


def test_dp_long_switch_serves_only_24_to_47h(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_dp": False, "serve_dp_long": True})
    for lead, ok in ((3, False), (10, False), (23, False), (24, True), (47, True)):
        e = _dp_entry()
        assert u.apply_dp(e, lead) is ok, lead
        assert (e.get("dp_urmab_independent") is True) is ok


def test_dp_both_switches(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_dp": True, "serve_dp_long": True})
    for lead, ok in ((5, False), (6, True), (23, True), (24, True), (47, True)):
        assert u.apply_dp(_dp_entry(), lead) is ok, lead


def test_dp_long_must_be_bool():
    assert u._valid_serve({"serve": True, "serve_dp_long": "yes"}) == "serve_dp_long must be a bool"


def test_ws_short_serves_ws_urmab_at_0_to_5h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws_short": True})
    for lead, ok in ((0, True), (5, True), (6, False), (23, False), (40, False)):
        e = {**_ws_entry(), "ws_urmab": 11.0}
        assert u.apply_ws_short(e, lead) is ok, lead
        assert (e["ws"] == 11.0) is ok
    e = {**_ws_entry(), "ws_urmab": 11.0}; u.apply_ws_short(e, 2)
    assert e["ws_pre_urmab"] == 9.0 and e["ws_applied"] == "urmab" and e["ws_selector_source"] == "urmab"
    assert e["ws_preempted_source_shadow"] == "tblend"


def test_ws_short_off_without_key_on_error_or_missing_shadow(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_ws_short({**_ws_entry(), "ws_urmab": 11.0}, 2) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws_short": True})
    e = _ws_entry()
    assert u.apply_ws_short(e, 2) is False and e["ws"] == 9.0
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_ws_short({**_ws_entry(), "ws_urmab": 11.0}, 2) is False


def test_bundled_serve_doc_ws_short_on():
    import json
    assert json.load(open(u.SERVE_PATH)).get("serve_ws_short") is True


def test_ws_mid_serves_ws_urmab_at_6_to_11h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws_mid": True})
    for lead, ok in ((0, False), (5, False), (6, True), (11, True), (12, False), (40, False)):
        e = {**_ws_entry(), "ws_urmab": 11.0}
        assert u.apply_ws_mid(e, lead) is ok, lead
        assert (e["ws"] == 11.0) is ok
    e = {**_ws_entry(), "ws_urmab": 11.0}; u.apply_ws_mid(e, 8)
    assert e["ws_pre_urmab"] == 9.0 and e["ws_applied"] == "urmab" and e["ws_selector_source"] == "urmab"


def test_ws_mid_off_without_key_on_error_or_missing_shadow(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_ws_mid({**_ws_entry(), "ws_urmab": 11.0}, 8) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws_mid": True})
    e = _ws_entry()
    assert u.apply_ws_mid(e, 8) is False and e["ws"] == 9.0
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_ws_mid({**_ws_entry(), "ws_urmab": 11.0}, 8) is False


def test_bundled_serve_doc_ws_mid_on():
    import json
    assert json.load(open(u.SERVE_PATH)).get("serve_ws_mid") is True


def test_ws_12_serves_ws_urmab_at_12_to_23h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws_12": True})
    for lead, ok in ((0, False), (11, False), (12, True), (23, True), (24, False), (40, False)):
        e = {**_ws_entry(), "ws_urmab": 11.0}
        assert u.apply_ws_12(e, lead) is ok, lead
        assert (e["ws"] == 11.0) is ok
    e = {**_ws_entry(), "ws_urmab": 11.0}; u.apply_ws_12(e, 15)
    assert e["ws_pre_urmab"] == 9.0 and e["ws_applied"] == "urmab"


def test_ws_12_off_without_key_on_error_or_missing_shadow(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_ws_12({**_ws_entry(), "ws_urmab": 11.0}, 15) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws_12": True})
    e = _ws_entry()
    assert u.apply_ws_12(e, 15) is False and e["ws"] == 9.0
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_ws_12({**_ws_entry(), "ws_urmab": 11.0}, 15) is False


def test_bundled_serve_doc_ws_12_on():
    import json
    assert json.load(open(u.SERVE_PATH)).get("serve_ws_12") is True


def test_ws_long_serves_ws_urmab_at_24_to_47h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws_long": True})
    for lead, ok in ((0, False), (12, False), (23, False), (24, True), (47, True)):
        e = {**_ws_entry(), "ws_urmab": 11.0}
        assert u.apply_ws_long(e, lead) is ok, lead
        assert (e["ws"] == 11.0) is ok
    e = {**_ws_entry(), "ws_urmab": 11.0}; u.apply_ws_long(e, 30)
    assert e["ws_pre_urmab"] == 9.0 and e["ws_applied"] == "urmab"


def test_ws_long_off_without_key_on_error_or_missing_shadow(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_ws_long({**_ws_entry(), "ws_urmab": 11.0}, 30) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_ws_long": True})
    e = _ws_entry()
    assert u.apply_ws_long(e, 30) is False and e["ws"] == 9.0
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_ws_long({**_ws_entry(), "ws_urmab": 11.0}, 30) is False


def test_bundled_serve_doc_ws_long_on():
    import json
    assert json.load(open(u.SERVE_PATH)).get("serve_ws_long") is True


def test_dp_short_serves_dp_urmab_at_0_to_5h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_dp_short": True})
    for lead, ok in ((0, True), (5, True), (6, False), (23, False), (30, False)):
        e = _dp_entry()
        assert u.apply_dp(e, lead) is ok, lead
        assert (e.get("dp_urmab_independent") is True) is ok


def test_dp_short_off_without_key(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_dp": True, "serve_dp_long": True})
    assert u.apply_dp(_dp_entry(), 2) is False


def test_bundled_serve_doc_dp_short_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert doc.get("serve_dp_short") is True and u._valid_serve(doc) is None


def _pp_entry(pp=40, nws=20):
    return {"pp": pp, "pp_nws": nws, "pp_applied": "l1"}


def test_pp_long_mixes_served_and_weather_gov_at_24_to_47h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_pp_long": True})
    for lead, ok in ((0, False), (12, False), (23, False), (24, True), (47, True)):
        e = _pp_entry()
        assert u.apply_pp_long(e, lead) is ok, lead
        assert (e["pp"] == 30) is ok
    e = _pp_entry(41, 20); u.apply_pp_long(e, 30)
    assert e["pp_pre_urmab"] == 41 and e["pp_ppmix"] == e["pp"] == 30 and e["pp_applied"] == "ppmix" and e["pp_selector_source"] == "urmab"


def test_pp_long_off_without_key_missing_nws_or_error(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_pp_long(_pp_entry(), 30) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_pp_long": True})
    e = _pp_entry(); e["pp_nws"] = None
    assert u.apply_pp_long(e, 30) is False and e["pp"] == 40
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_pp_long(_pp_entry(), 30) is False


def test_bundled_serve_doc_pp_long_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert doc.get("serve_pp_long") is True and u._valid_serve(doc) is None


def _t_entry():
    return {"t": 50.0, "t_l1": 48.0, "t_l2": 49.0, "t_applied": "tblend"}


def test_t_l2amp_doubles_l2_delta_at_2_to_5h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_t_l2amp": True})
    for lead, ok in ((0, False), (1, False), (2, True), (5, True), (6, False), (30, False)):
        e = _t_entry()
        assert u.apply_t_l2amp(e, lead) is ok, lead
        assert (e["t"] == 51.0) is ok
    e = _t_entry(); u.apply_t_l2amp(e, 3)
    assert e["t_pre_l2amp"] == 50.0 and e["t_l2amp"] == 51.0 and e["t_applied"] == "l2amp" and e["t_selector_source"] == "urmab"


def test_t_l2amp_off_without_key_missing_layers_or_error(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_t_l2amp(_t_entry(), 3) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_t_l2amp": True})
    e = _t_entry(); e["t_l2"] = None
    assert u.apply_t_l2amp(e, 3) is False and e["t"] == 50.0
    def boom(*a, **k):
        raise RuntimeError("gcs down")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_t_l2amp(_t_entry(), 3) is False


def test_bundled_serve_doc_t_l2amp_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert doc.get("serve_t_l2amp") is True and u._valid_serve(doc) is None


_PP_CAL_DOC = {"serve": True, "serve_pp_cal": True, "pp_cal": {"0-5": [1.45, 0.97], "6-11": [1.36, 0.74], "12-23": [1.37, 0.53]}}


def test_pp_cal_recalibrates_0_to_23h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: _PP_CAL_DOC)
    for lead, ok in ((0, True), (5, True), (6, True), (23, True), (24, False), (47, False)):
        e = _pp_entry(14)
        assert u.apply_pp_cal(e, lead) is ok, lead
        assert (e["pp"] != 14) is ok
    e = _pp_entry(14); u.apply_pp_cal(e, 2)
    assert e["pp_pre_ppcal"] == 14 and e["pp_ppcal"] == e["pp"] == 16 and e["pp_applied"] == "ppcal" and e["pp_selector_source"] == "urmab"
    e = _pp_entry(50); u.apply_pp_cal(e, 2); assert e["pp"] == 73
    e = _pp_entry(0); u.apply_pp_cal(e, 2); assert e["pp"] == 0
    e = _pp_entry(100); u.apply_pp_cal(e, 2); assert e["pp"] == 100


def test_pp_cal_off_without_key_table_or_error(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "pp_cal": _PP_CAL_DOC["pp_cal"]})
    assert u.apply_pp_cal(_pp_entry(14), 2) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_pp_cal": True})
    assert u.apply_pp_cal(_pp_entry(14), 2) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: _PP_CAL_DOC)
    assert u.apply_pp_cal({"pp": None}, 2) is False
    def boom(*a, **k): raise RuntimeError("x")
    monkeypatch.setattr(runtime_tables, "get", boom)
    assert u.apply_pp_cal(_pp_entry(14), 2) is False


def test_pp_cal_table_validation_and_bundled_doc():
    assert u._valid_serve({"serve": True, "pp_cal": {"0-5": [1.4, 0.9]}}) is None
    assert u._valid_serve({"serve": True, "pp_cal": {"0-5": [1.4]}}) is not None
    assert u._valid_serve({"serve": True, "serve_pp_cal": "yes"}) is not None
    import json, pathlib
    doc = json.loads((pathlib.Path(__file__).resolve().parents[1] / "weather_collector/data/urma_blend_serve.json").read_text())
    assert doc.get("serve_pp_cal") is True and u._valid_serve(doc) is None


def test_fetch_ensemble_pp_share_of_wet_members(monkeypatch):
    from weather_collector.fetchers import open_meteo as om

    class R:
        def raise_for_status(self): pass
        def json(self):
            return {"hourly": {"time": ["2026-12-08T10:00", "2026-12-08T11:00"],
                               "precipitation_ecmwf_ifs025_ensemble": [0.5, 0.5],   # the mean column is ignored
                               "precipitation_member01_ecmwf_ifs025_ensemble": [0.02, 0.0],
                               "precipitation_member02_ecmwf_ifs025_ensemble": [0.0, 0.0],
                               "precipitation_member01_ncep_gefs025": [0.01, None],
                               "precipitation_member02_ncep_gefs025": [0.009, 0.0]}}
    monkeypatch.setattr(om.requests, "get", lambda *a, **k: R())
    o = om.fetch_ensemble_pp()
    assert o["2026-12-08T10"] == {"ens_e": 50.0, "ens_g": 50.0, "ens": 50.0}
    assert o["2026-12-08T11"]["ens_e"] == 0.0 and o["2026-12-08T11"]["ens_g"] == 0.0


def test_fetch_ensemble_pp_fails_to_none(monkeypatch):
    from weather_collector.fetchers import open_meteo as om
    def boom(*a, **k): raise RuntimeError("down")
    monkeypatch.setattr(om.requests, "get", boom)
    assert om.fetch_ensemble_pp() is None


def test_fetch_gem_t_keys_by_local_hour_and_fails_to_none(monkeypatch):
    from weather_collector.fetchers import open_meteo as om
    monkeypatch.setattr(om, "_om_get", lambda p, l: ({"hourly": {"time": ["2026-12-08T13:00", "2026-12-08T14:00"], "temperature_2m": [46.1, None]}}, {}))
    assert om.fetch_gem_t() == {"2026-12-08T13": 46.1}
    monkeypatch.setattr(om, "_om_get", lambda p, l: (None, {}))
    assert om.fetch_gem_t() is None


def _wd_entry(wd=200, nws=10, nbm=350):
    return {"wd": wd, "wd_nws": nws, "wd_raw_nbm": nbm, "wd_applied": "l3_nbm"}


def test_wd_serves_circular_mean_of_weather_gov_and_raw_nbm_from_2h(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wd": True})
    for lead, ok in ((0, False), (1, False), (2, True), (24, True), (47, True), (48, False)):
        e = _wd_entry()
        assert u.apply_wd(e, lead) is ok, lead
    e = _wd_entry(); u.apply_wd(e, 5)
    assert e["wd"] == e["wd_wdmix"] == 0 and e["wd_pre_urmab"] == 200   # 10 and 350 straddle north: mean 0, not 180
    assert e["wd_applied"] == "wdmix" and e["wd_selector_source"] == "urmab"


def test_wd_single_source_off_switch_and_opposed(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wd": True})
    e = _wd_entry(nbm=None); u.apply_wd(e, 10)
    assert e["wd"] == 10
    e = _wd_entry(nws=None, nbm=None)
    assert u.apply_wd(e, 10) is False and e["wd"] == 200
    assert u.apply_wd(_wd_entry(nws=0, nbm=180), 10) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_wd(_wd_entry(), 10) is False


def test_bundled_serve_doc_wd_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert doc.get("serve_wd") is True and u._valid_serve(doc) is None


def _h_entry(h=80, nws=70, ind=True):
    return {"h": h, "h_nws": nws, "h_applied": "tblend", "dp_urmab_independent": ind}


def test_h_serves_mean_with_weather_gov_from_6h(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_h": True})
    for lead, ok in ((2, False), (5, False), (6, True), (24, True), (47, True), (48, False)):
        assert u.apply_h(_h_entry(), lead) is ok, lead
    e = _h_entry(h=81); u.apply_h(e, 10)
    assert e["h"] == e["h_hmix"] == 76 and e["h_pre_hmix"] == 81   # 75.5 rounds half-to-even -> 76
    assert e["h_applied"] == "hmix" and e["h_selector_source"] == "urmab"


def test_h_needs_independent_dp_weather_gov_and_switch(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_h": True})
    e = _h_entry(ind=False)
    assert u.apply_h(e, 10) is False and e["h"] == 80
    assert u.apply_h(_h_entry(nws=None), 10) is False
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_h(_h_entry(), 10) is False


def test_bundled_serve_doc_h_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert doc.get("serve_h") is True and u._valid_serve(doc) is None


def _wg_entry(wg=20.0, nb=24.0, ws=10.0):
    return {"wg": wg, "wg_raw_nbm": nb, "ws": ws, "wg_applied": "tblend", "wg_selector_source": "tblend"}


def test_wg_serves_raw_nbm_at_all_leads(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wg": True})
    for lead, ok in ((0, True), (1, True), (5, True), (24, True), (47, True), (48, False)):
        assert u.apply_wg(_wg_entry(), lead) is ok, lead
    e = _wg_entry(); u.apply_wg(e, 3)
    assert e["wg"] == e["wg_wgnbm"] == 24.0 and e["wg_pre_wgnbm"] == 20.0
    assert e["wg_applied"] == "wgnbm" and e["wg_selector_source"] == "nbm"


def test_wg_floored_at_wind_speed(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wg": True})
    e = _wg_entry(nb=8.0, ws=11.3); u.apply_wg(e, 10)
    assert e["wg"] == 11.3


def test_wg_needs_nbm_and_switch(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wg": True})
    e = _wg_entry(nb=None)
    assert u.apply_wg(e, 10) is False and e["wg"] == 20.0
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_wg(_wg_entry(), 10) is False


def test_bundled_serve_doc_wg_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert doc.get("serve_wg") is True and u._valid_serve(doc) is None


def _pa_entry(pa=0.10, nb=0.04, nws=0.06):
    return {"pa": pa, "pa_raw_nbm": nb, "pa_nws": nws, "pa_applied": "l1", "pa_selector_source": "hrrr"}


def test_pa_nbm_short_mean_long(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_pa": True})
    e = _pa_entry(); assert u.apply_pa(e, 3) is True
    assert e["pa"] == e["pa_pamix"] == 0.04 and e["pa_pre_pamix"] == 0.10 and e["pa_selector_source"] == "urmab"
    e = _pa_entry(); u.apply_pa(e, 6)
    assert e["pa"] == 0.05 and e["pa_applied"] == "pamix"
    e = _pa_entry(nws=None); u.apply_pa(e, 30)
    assert e["pa"] == 0.04
    assert u.apply_pa(_pa_entry(), 48) is False


def test_pa_needs_nbm_and_switch(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_pa": True})
    e = _pa_entry(nb=None)
    assert u.apply_pa(e, 10) is False and e["pa"] == 0.10
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    assert u.apply_pa(_pa_entry(), 10) is False


def _cc_entry(cc=40, nb=40, nws=70):
    return {"cc": cc, "cc_raw_nbm": nb, "cc_nws": nws, "cc_applied": "nbm", "cc_selector_source": "nbm"}


def test_cc_long_mean_only_24_47(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_cc_long": True})
    e = _cc_entry(); assert u.apply_cc_long(e, 24) is True
    assert e["cc"] == e["cc_ccmix"] == 55 and e["cc_pre_ccmix"] == 40 and e["cc_applied"] == "ccmix" and e["cc_selector_source"] == "urmab"
    assert u.apply_cc_long(_cc_entry(), 23) is False and u.apply_cc_long(_cc_entry(), 48) is False
    e = _cc_entry(nws=None); assert u.apply_cc_long(e, 30) is False and e["cc"] == 40
    e = _cc_entry(nb=100, nws=100); u.apply_cc_long(e, 30); assert e["cc"] == 100


def test_cc_long_needs_switch(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True})
    e = _cc_entry(); assert u.apply_cc_long(e, 30) is False and e["cc"] == 40


def test_bundled_serve_doc_cc_long_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert doc.get("serve_cc_long") is True and u._valid_serve(doc) is None


def test_bundled_serve_doc_pa_on():
    import json
    doc = json.load(open(u.SERVE_PATH))
    assert doc.get("serve_pa") is True and u._valid_serve(doc) is None


def test_pp_long_three_way_mean_with_nbm(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_pp_long": True, "serve_pp_long_nbm": True})
    e = {"pp": 30, "pp_nws": 60, "pp_raw_nbm": 90}
    assert u.apply_pp_long(e, 30) is True and e["pp"] == 60 and e["pp_pre_urmab"] == 30
    e = {"pp": 30, "pp_nws": 60}
    u.apply_pp_long(e, 30); assert e["pp"] == 45
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_pp_long": True})
    e = {"pp": 30, "pp_nws": 60, "pp_raw_nbm": 90}
    u.apply_pp_long(e, 30); assert e["pp"] == 45


def test_pp_long_skips_nbm_outlier(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_pp_long": True, "serve_pp_long_nbm": True})
    e = {"pp": 98, "pp_nws": 100, "pp_raw_nbm": 0}
    u.apply_pp_long(e, 36); assert e["pp"] == 99


def test_h_short_needs_its_own_switch(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_h": True, "serve_h_short": True})
    for lead, ok in ((1, False), (2, True), (5, True), (6, True)):
        assert u.apply_h(_h_entry(), lead) is ok, lead
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_h_short": True})
    assert u.apply_h(_h_entry(), 3) is True and u.apply_h(_h_entry(), 10) is False


def test_wd_short_needs_its_own_switch(monkeypatch):
    e = lambda: {"wd": 200, "wd_nws": 300, "wd_raw_nbm": 320}
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wd": True})
    assert u.apply_wd(e(), 0) is False and u.apply_wd(e(), 2) is True
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wd": True, "serve_wd_short": True})
    x = e(); assert u.apply_wd(x, 0) is True and x["wd"] == 310 and x["wd_pre_urmab"] == 200


def test_pp_seam_ramps_between_methods(monkeypatch):
    doc = {"serve": True, "serve_pp_cal": True, "serve_pp_seam": True, "pp_cal": {"12-23": [1.0, 0.0]}}
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: doc)
    e = {"pp": 40, "pp_pre_ppcal": 40, "pp_nws": 10, "pp_raw_nbm": 40}
    assert u.apply_pp_seam(e, 20) is True and e["pp"] == 40          # w = 0: Platt(a=1, b=0) = identity
    e = {"pp": 30, "pp_pre_urmab": 40, "pp_nws": 10, "pp_raw_nbm": 40}
    u.apply_pp_seam(e, 24); assert e["pp"] == 35                      # w = 0.5: (40 + 30) / 2
    assert u.apply_pp_seam({"pp": 30, "pp_nws": 10}, 28) is False
    assert u.apply_pp_seam({"pp": 30, "pp_nws": 10}, 19) is False


# ---- v0.7.208: t_urmab served at 2-5h only (0-1h keeps the nowcast-anchored value) ----
def test_t_short_serves_2_to_5h_only(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_t_short": True})
    for lead, fires in ((0, False), (1, False), (2, True), (5, True), (6, True)):
        e = _entry()
        assert u.apply(e, lead) is fires, lead
        assert (e["t"] == 48.2) is fires


def test_t_short_kill_switch(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_t_short": False})
    e = _entry()
    assert u.apply(e, 3) is False and e["t"] == 50.0
    assert u.apply(_entry(), 8) is True


def test_l2amp_does_not_stack_on_urmab(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_t_short": True, "serve_t_l2amp": True})
    e = _entry(); e.update({"t_l1": 50.0, "t_l2": 51.0})
    assert u.apply(e, 3) is True
    assert u.apply_t_l2amp(e, 3) is False and e["t"] == 48.2 and e["t_applied"] == "urmab"
    e2 = {"t": 50.0, "t_l1": 50.0, "t_l2": 51.0}
    assert u.apply_t_l2amp(e2, 3) is True


def _wd3_entry(nws=350, nb=10, ec=None):
    e = {"wd": 200, "wd_nws": nws, "wd_raw_nbm": nb, "wd_applied": "l3_nbm"}
    if ec is not None:
        e["wd_ecmwf"] = ec
    return e


def test_wd_ecmwf_joins_the_circular_mean(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wd": True, "serve_wd_short": True, "serve_wd_ecmwf": True})
    e = _wd3_entry(ec=90); assert u.apply_wd(e, 10) is True
    assert e["wd"] == 27 and e["wd_applied"] == "wdmix" and e["wd_pre_urmab"] == 200      # mean of 350, 10, 90 = 26.9 deg
    e = _wd3_entry(); assert u.apply_wd(e, 10) is True and e["wd"] == 0                    # no ECMWF hour: the 2-source mean


def test_wd_ecmwf_needs_its_switch(monkeypatch):
    monkeypatch.setattr(runtime_tables, "get", lambda *a, **k: {"serve": True, "serve_wd": True, "serve_wd_ecmwf": False})
    e = _wd3_entry(ec=90); u.apply_wd(e, 10); assert e["wd"] == 0


def test_bundled_serve_doc_wd_ecmwf_on():
    import json
    from pathlib import Path
    doc = json.loads((Path(__file__).resolve().parents[1] / "weather_collector/data/urma_blend_serve.json").read_text())
    assert doc.get("serve_wd_ecmwf") is True and u._valid_serve(doc) is None
