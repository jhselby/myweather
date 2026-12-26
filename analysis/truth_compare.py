#!/usr/bin/env python3
"""Dual-truth scoring (v0.7.91): the same served forecast graded on both truths.

Why: the scored `observed` for t/h/dp/ws/wg is the station reading shrunk toward
the model (model_t + K * weighted bias), so it flatters layers that stay close to
the model, and L2 is graded on the stations that feed it (at lead 0-1h the
correction and the truth are the same reading). `observed_stations` (K=1, stations
only, logged since 2026-11-02 18:07) is the model-free column. This script scores
the SAME rows on both and shows the gap, per field, so the contamination is
visible every day instead of guessed at.

For a pair row, error = forecast - observed, so a layer residual re-expressed on
the station truth is:   e_stations = e + (observed - observed_stations).

Per field (t, h, dp, ws, wg; all NBM-scope, so the public baseline is raw NBM):
  - Total Lift on each truth = (public_MAE - served_MAE) / public_MAE * 100
    served = error_{applied_layer} (what the collector actually shipped),
    public = error_raw_nbm. Rows with both residuals present only.
  - split by lead: 0-1h (nowcast: station-truth overlaps L2's own input) vs 2h+.
  - L2 gain on each truth = (MAE_l1 - MAE_l2) / MAE_l1 * 100, same lead split.
    L2 is graded at 2-5h (`lead_2_5h`, v0.7.94): it decays to ~0 by 6-8h, so the
    2-47h pool hides it (t 0.8% pooled vs ~15% at 2-3h on 11-02..11-08).
  - per-day station-truth lift so a thin window is visible.
  - t only (v0.7.99): a third truth, URMA (NOAA's hourly analysis, independent of
    our stations and of L2), from the refitter's GCS store urma_truth_t.json (TMP
    only; h/dp need DPT in that store first). URMA publishes ~8h late, so the
    newest hours have no URMA row.
  - cc (v0.7.102): URMA TCDC is the only cloud truth that sees above the airport
    ceilometers (the scored cc `observed` is HRRR shrunk toward KBOS/KBVY METAR, 15 MAE
    off URMA). Block `cc_urma`: served vs raw NBM on URMA TCDC per lead band and per day,
    from the refitter's urma_truth_tcdc.json.
  - NWS (11-15): the NWS gridpoint forecast (`forecast_nws`, what weather.gov shows) is a second
    public baseline. Raw NBM at the Cove's grid cell runs ~3F cold at night vs URMA while the NWS
    forecast does not, so "vs NBM" can overstate what a person would gain. Same truths, rows that
    carry forecast_nws only: t/dp/ws inside the field buckets (nws_* keys); wd and pp, which have
    no station truth, in block `nws_shrunk` on the logged observed.

Runtime:
    python3 -m analysis.truth_compare
"""
import json
import math
import os
import re
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from analysis._cache import cached_path
from analysis._output import out as _out
from analysis._truth import WIND_RULE, wind_open
from analysis.ship_rule import MIN_PASS_DAYS, day_block_gain, issued_after_change

PAIR_LOG_URL = "https://data.wymancove.com/forecast_error_log.jsonl"
OUT_JSON = _out("truth_compare.json")
FIELDS = ["t", "h", "dp", "ws", "wg"]
NOWCAST_MAX_LEAD = 1  # leads 0..1 overlap L2's own station input
L2_GRADE_MAX_LEAD = 5  # L2 is graded on leads 2..5


def _prod_error(row):
    applied = row.get("applied_layer")
    if applied:
        v = row.get(f"error_{applied}")
        if v is not None:
            return v
    return row.get("error")


def _new():
    return {"n": 0, "pub_o": 0.0, "pub_s": 0.0, "srv_o": 0.0, "srv_s": 0.0,
            "l1_o": 0.0, "l1_s": 0.0, "l2_o": 0.0, "l2_s": 0.0, "n_l2": 0,
            "n_u": 0, "pub_u": 0.0, "srv_u": 0.0,
            "n_w": 0, "nws_s": 0.0, "srvw_s": 0.0, "n_wu": 0, "nws_u": 0.0, "srvw_u": 0.0}


CC_BANDS = (("0-5", 0, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48))


def _urma(var="TMP", store="urma_truth_t.json"):
    """{UTC 'YYYY-MM-DDTHH': value}: inverse-distance mean of the 4 URMA cells around the Cove.
    TMP in F; TCDC in % as published."""
    conv = ((lambda k: (k - 273.15) * 9 / 5 + 32) if var in ("TMP", "DPT")
            else (lambda ms: ms * 2.23694) if var in ("WIND", "GUST") else (lambda v: v))

    def idw(nb):
        w = [1 / max(x[2], 0.1) ** 2 for x in nb]
        return conv(sum(wi * x[3] for wi, x in zip(w, nb)) / sum(w))
    try:
        if os.environ.get("MYWEATHER_CACHE_MODE") == "gcs":
            from weather_collector.gcs_io import load_json
            return {k: idw(nb) for k, nb in (load_json(store) or {}).items()}
        out = {}
        local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output", "urma_truth", "urma_cell.jsonl")
        if os.path.exists(local):
            for line in open(local):
                r = json.loads(line)
                if r.get("var") == var:
                    out[r["valid"][:13]] = idw(r["nb"])
        return out
    except Exception as e:  # noqa: BLE001
        print(f"  ⚠ URMA {var} truth unavailable ({type(e).__name__}: {e})")
        return {}


# 11-21: per-field daily sums for the debug page's Stack health chart. Each field is graded on its
# best truth against the bar a person reads (Joe 11-15): weather.gov for t/dp/ws/wd/pp, raw NBM for
# wg/cc/h. URMA rows do not need observed_stations, so this series starts before 11-02.
DAILY_SPEC = {
    "t": ("weather.gov", "URMA"), "dp": ("weather.gov", "URMA"), "ws": ("weather.gov", "URMA"),
    "wd": ("weather.gov", "URMA direction"), "pp": ("weather.gov", "MRMS radar"),
    "wg": ("raw NBM", "URMA"), "cc": ("raw NBM", "URMA"), "h": ("raw NBM", "stations"),
}
# 11-22 (plan Step 3.1/3.2): h is the only field graded on the Mesonet (stations), and at 2-5h the
# forecast's L2 reads the same stations, so h is graded on leads 6-47h only. A rule change rebuilds that
# field's stored history from the live log (h station truth starts 11-02, inside the live log).
DAILY_MIN_LEAD = {"h": 6}
WD_OPEN_MPH = 8.0   # direction is only defined for real wind: URMA 10 m wind >= 8 mph (the logged observed direction sat 34 deg from URMA in open air, 12-11)
DAILY_RULES = {"h": "stations, leads 6-47h", "ws": WIND_RULE, "wg": WIND_RULE, "wd": "URMA 10 m direction, hours with URMA wind >= 8 mph"}
DAILY_FIRST_DAY = "2026-08-25"   # backstamped log + URMA DPT/WIND/TCDC/GUST start here
DAILY_HISTORY = "truth_compare_daily_history.json"   # finished days, kept forever (the live log and
                                                    # the cloud URMA stores only reach back ~25 days)
DAILY_FINAL_LAG = 3      # a valid day is final once its 47 h leads and URMA (~8 h late) are in
DAILY_FINAL_SPAN = 4     # cloud run adds days from today-6 .. today-3 that history lacks
_FIELD_RX = re.compile(r'"field": ?"(\w+)"')   # live log writes '"field": "t"', backstamped '"field":"t"'


def _daily_new():
    return {"n": 0, "srv": 0.0, "bar": 0.0}


def _daily_add(daily, f, row, srv_abs, bar_abs):
    lead, day = row.get("lead_h"), (row.get("valid_time") or "")[:10]
    if lead is None or not DAILY_MIN_LEAD.get(f, 2) <= lead < 48 or day < DAILY_FIRST_DAY:
        return
    b = daily[f][day]
    b["n"] += 1; b["srv"] += srv_abs; b["bar"] += bar_abs


def _daily_urma(daily, urma_by_field, r):
    """t/dp/ws vs weather.gov, wg vs raw NBM, all on URMA."""
    f = r.get("field")
    tu = (urma_by_field.get(f) or {}).get(_utc_hour(r.get("valid_time") or ""))
    srv, obs = _prod_error(r), r.get("observed")
    if tu is None or srv is None or obs is None or not wind_open(r):
        return
    if f == "wg":
        pub = r.get("error_raw_nbm")
        if pub is not None:
            _daily_add(daily, f, r, abs(srv + obs - tu), abs(pub + obs - tu))
    elif r.get("forecast_nws") is not None:
        _daily_add(daily, f, r, abs(srv + obs - tu), abs(r["forecast_nws"] - tu))


def _urma_t():
    return _urma("TMP", "urma_truth_t.json")


def _cc_summ(b):
    if not b["n"]:
        return None
    return {"n": b["n"], "public_mae_urma": round(b["pub"] / b["n"], 3),
            "served_mae_urma": round(b["srv"] / b["n"], 3),
            "served_bias_urma": round(b["bias"] / b["n"], 3),
            "observed_mae_urma": round(b["obs"] / b["n"], 3),
            "total_lift_urma_pct": _lift(b["pub"], b["srv"])}


def _urma_dir(store="urma_truth_wdir.json"):
    """{UTC 'YYYY-MM-DDTHH': degrees}: inverse-distance circular mean of the 4 URMA cells' 10 m wind direction (v0.7.193)."""
    def idw(nb):
        w = [(1 / max(x[2], 0.1) ** 2, x[3]) for x in nb if x[3] is not None]
        return math.degrees(math.atan2(sum(a * math.sin(math.radians(b)) for a, b in w),
                                       sum(a * math.cos(math.radians(b)) for a, b in w))) % 360
    try:
        if os.environ.get("MYWEATHER_CACHE_MODE") == "gcs":
            from weather_collector.gcs_io import load_json
            return {k: idw(nb) for k, nb in (load_json(store) or {}).items()}
        out = {}
        local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output", "urma_truth", "urma_cell.jsonl")
        if os.path.exists(local):
            for line in open(local):
                r = json.loads(line)
                if r.get("var") == "WDIR":
                    out[r["valid"][:13]] = idw(r["nb"])
        return out
    except Exception as e:  # noqa: BLE001
        print(f"  ⚠ URMA WDIR truth unavailable ({type(e).__name__}: {e})")
        return {}


def _cdiff(a, b):
    return abs((a - b + 180) % 360 - 180)


def _mrms():
    """{'YYYY-MM-DDTHH' UTC hour-end: 0/100 wet outcome}: MRMS 1h QPE at the Cove >= 0.25 mm (analysis/mrms_truth_backfill.py).
    v0.7.187: one truth for the whole history. The logged gauge 'observed' used an older instantaneous-rate rule before v0.7.124 (11-20) that over-called wet hours (gauge-only wet 11% of Sep hours, 5% Oct); since 11-21 gauge and radar agree to ~1-2%."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "output", "mrms_cove_hourly.json")) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {f"{k[:4]}-{k[4:6]}-{k[6:8]}T{k[8:10]}": (100.0 if v[0] >= 0.25 else 0.0) for k, v in raw.items() if v and v[0] is not None}


def _utc_hour(valid_time):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    try:
        d = datetime.strptime(valid_time[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=ZoneInfo("America/New_York"))
    except ValueError:
        return None
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")


def _lift(pub, srv):
    return None if not pub else round((pub - srv) / pub * 100, 2)


def _summ(b):
    n = b["n"]
    if not n:
        return None
    return {
        "n": n,
        "public_mae_shrunk": round(b["pub_o"] / n, 4), "public_mae_stations": round(b["pub_s"] / n, 4),
        "served_mae_shrunk": round(b["srv_o"] / n, 4), "served_mae_stations": round(b["srv_s"] / n, 4),
        "total_lift_shrunk_pct": _lift(b["pub_o"], b["srv_o"]),
        "total_lift_stations_pct": _lift(b["pub_s"], b["srv_s"]),
        "l2_gain_shrunk_pct": _lift(b["l1_o"], b["l2_o"]) if b["n_l2"] else None,
        "l2_gain_stations_pct": _lift(b["l1_s"], b["l2_s"]) if b["n_l2"] else None,
        "n_l2": b["n_l2"],
        "n_urma": b["n_u"],
        "public_mae_urma": round(b["pub_u"] / b["n_u"], 4) if b["n_u"] else None,
        "served_mae_urma": round(b["srv_u"] / b["n_u"], 4) if b["n_u"] else None,
        "total_lift_urma_pct": _lift(b["pub_u"], b["srv_u"]) if b["n_u"] else None,
        "n_nws": b["n_w"],
        "nws_mae_stations": round(b["nws_s"] / b["n_w"], 4) if b["n_w"] else None,
        "served_mae_stations_nwsrows": round(b["srvw_s"] / b["n_w"], 4) if b["n_w"] else None,
        "lift_vs_nws_stations_pct": _lift(b["nws_s"], b["srvw_s"]) if b["n_w"] else None,
        "n_nws_urma": b["n_wu"],
        "nws_mae_urma": round(b["nws_u"] / b["n_wu"], 4) if b["n_wu"] else None,
        "served_mae_urma_nwsrows": round(b["srvw_u"] / b["n_wu"], 4) if b["n_wu"] else None,
        "lift_vs_nws_urma_pct": _lift(b["nws_u"], b["srvw_u"]) if b["n_wu"] else None,
    }


def build(path=None):
    path = path or cached_path(PAIR_LOG_URL, max_age_hours=0.5)
    split = {f: {"nowcast_0_1h": _new(), "lead_2h_plus": _new(), "lead_2_5h": _new(), "lead_6h_plus": _new()} for f in FIELDS}
    per_day = {f: defaultdict(_new) for f in FIELDS}
    first = last = None
    urma = _urma_t()
    # 11-20: dp/ws/wg graded on URMA too (Joe ok'd URMA as the wind truth; our anemometers are sheltered).
    urma_by_field = {"t": urma, "dp": _urma("DPT", "urma_truth_dpt.json"),
                     "ws": _urma("WIND", "urma_truth_wind.json"), "wg": _urma("GUST", "urma_truth_gust.json")}
    urma_cc = _urma("TCDC", "urma_truth_tcdc.json")
    urma_wdir = _urma_dir()
    cc_new = lambda: {"n": 0, "pub": 0.0, "srv": 0.0, "bias": 0.0, "obs": 0.0}  # noqa: E731
    cc_band = {b[0]: cc_new() for b in CC_BANDS}
    cc_day = defaultdict(cc_new)
    gate1 = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0]))
    nws_sh = {f: {"n": 0, "nws": 0.0, "srv": 0.0} for f in ("wd", "pp")}
    daily = {f: defaultdict(_daily_new) for f in DAILY_SPEC}
    pp_brier = defaultdict(lambda: {"n": 0, "srv": 0.0, "bar": 0.0})   # 11-23: squared error per valid day
    mrms = _mrms()   # v0.7.187: pp outcome = radar wet/dry, not the dew-prone gauge
    with open(path) as fin:
        for line in fin:
            m = _FIELD_RX.search(line)
            fld = m.group(1) if m else None
            if fld in ("wd", "pp") and '"forecast_nws"' in line:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                f, nw, obs, lead, srv = r.get("field"), r.get("forecast_nws"), r.get("observed"), r.get("lead_h"), _prod_error(r)
                if f == "wd":   # v0.7.193: direction graded on URMA, open-air hours only; weather.gov is the bar
                    hr = _utc_hour(r.get("valid_time") or "")
                    fc, ud, uw = r.get("forecast"), urma_wdir.get(hr), urma_by_field["ws"].get(hr)
                    if None in (nw, fc, lead, ud, uw) or uw < WD_OPEN_MPH or not 2 <= lead < 48:
                        continue
                    es, en = _cdiff(fc, ud), _cdiff(nw, ud)
                    _daily_add(daily, "wd", r, es, en)   # the daily history keeps every day (the old serve lost: that is what happened)
                    if issued_after_change("wd", lead, r.get("run_time")):   # the scorecard number scores what is served now
                        b = nws_sh["wd"]; b["n"] += 1; b["nws"] += en; b["srv"] += es
                    continue
                if f == "pp" and None not in (obs, srv) and mrms:
                    y = mrms.get(_utc_hour(r.get("valid_time") or ""))
                    if y is None:
                        continue
                    srv, obs = srv + obs - y, y   # forecast stays; outcome becomes radar
                if f in nws_sh and None not in (nw, obs, lead, srv) and 2 <= lead < 48:
                    en = nw - obs
                    if f == "wd":
                        en, srv = ((en + 180) % 360) - 180, ((srv + 180) % 360) - 180
                    b = nws_sh[f]; b["n"] += 1; b["nws"] += abs(en); b["srv"] += abs(srv)
                    _daily_add(daily, f, r, abs(srv), abs(en))
                    if f == "pp":   # Brier: mean of ((forecast - outcome) / 100)^2, same rows as the MAE above
                        pb = pp_brier[(r.get("valid_time") or "")[:10]]
                        pb["n"] += 1; pb["srv"] += (srv / 100) ** 2; pb["bar"] += (en / 100) ** 2
                continue
            if urma_cc and fld == "cc":
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                tc = urma_cc.get(_utc_hour(r.get("valid_time") or ""))
                srv, pub, obs, lead = _prod_error(r), r.get("error_raw_nbm"), r.get("observed"), r.get("lead_h")
                if tc is None or srv is None or pub is None or obs is None or lead is None:
                    continue
                _daily_add(daily, "cc", r, abs(srv + obs - tc), abs(pub + obs - tc))
                band = next((n for n, lo, hi in CC_BANDS if lo <= lead < hi), None)
                if band is None:
                    continue
                for b in (cc_band[band], cc_day[(r.get("valid_time") or "")[:10]] if lead >= 6 else None):
                    if b is None:
                        continue
                    b["n"] += 1   # error vs URMA = error + (observed - urma)
                    b["pub"] += abs(pub + obs - tc); b["srv"] += abs(srv + obs - tc)
                    b["bias"] += srv + obs - tc; b["obs"] += abs(obs - tc)
                continue
            if '"observed_stations"' not in line:
                if fld in ("t", "dp", "ws", "wg"):
                    try:
                        _daily_urma(daily, urma_by_field, json.loads(line))
                    except json.JSONDecodeError:
                        pass
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            f = r.get("field")
            if f not in FIELDS:
                continue
            if f != "h":
                _daily_urma(daily, urma_by_field, r)
            obs, obs_s = r.get("observed"), r.get("observed_stations")
            if obs is None or obs_s is None:
                continue
            srv, pub = _prod_error(r), r.get("error_raw_nbm")
            if srv is None or pub is None:
                continue
            lead = r.get("lead_h")
            if lead is None:
                continue
            shift = obs - obs_s
            if f in ("t", "h", "dp"):
                _gate1_add(gate1, f, r, srv, (urma_by_field.get(f) or {}).get(_utc_hour(r.get("valid_time") or "")))
            if f == "h":
                _daily_add(daily, "h", r, abs(srv + shift), abs(pub + shift))
            nw = r.get("forecast_nws")
            tu = (urma_by_field.get(f) or {}).get(_utc_hour(r.get("valid_time") or "")) if wind_open(r) else None
            day = (r.get("valid_time") or "")[:10]
            first = day if first is None or day < first else first
            last = day if last is None or day > last else last
            for b in (split[f]["nowcast_0_1h" if lead <= NOWCAST_MAX_LEAD else "lead_2h_plus"],
                      per_day[f][day] if lead > NOWCAST_MAX_LEAD else None,
                      split[f]["lead_2_5h"] if NOWCAST_MAX_LEAD < lead <= L2_GRADE_MAX_LEAD else None,
                      split[f]["lead_6h_plus"] if lead > L2_GRADE_MAX_LEAD else None):
                if b is None:
                    continue
                b["n"] += 1
                b["pub_o"] += abs(pub); b["pub_s"] += abs(pub + shift)
                b["srv_o"] += abs(srv); b["srv_s"] += abs(srv + shift)
                if tu is not None:   # error vs URMA = error + (observed - urma)
                    b["n_u"] += 1
                    b["pub_u"] += abs(pub + obs - tu); b["srv_u"] += abs(srv + obs - tu)
                if nw is not None:   # NWS gridpoint forecast, same truths
                    b["n_w"] += 1
                    b["nws_s"] += abs(nw - obs_s); b["srvw_s"] += abs(srv + shift)
                    if tu is not None:
                        b["n_wu"] += 1
                        b["nws_u"] += abs(nw - tu); b["srvw_u"] += abs(srv + obs - tu)
                e1, e2 = r.get("error_l1"), r.get("error_l2")
                if e1 is not None and e2 is not None:
                    b["n_l2"] += 1
                    b["l1_o"] += abs(e1); b["l1_s"] += abs(e1 + shift)
                    b["l2_o"] += abs(e2); b["l2_s"] += abs(e2 + shift)
    fields = {}
    for f in FIELDS:
        two = _summ(split[f]["lead_2h_plus"])
        fields[f] = {
            "nowcast_0_1h": _summ(split[f]["nowcast_0_1h"]),
            "lead_2h_plus": two,
            "lead_2_5h": _summ(split[f]["lead_2_5h"]),
            "lead_6h_plus": _summ(split[f]["lead_6h_plus"]),
            "gap_pts_2h_plus": (None if not two or two["total_lift_shrunk_pct"] is None
                                or two["total_lift_stations_pct"] is None
                                else round(two["total_lift_shrunk_pct"] - two["total_lift_stations_pct"], 2)),
            "per_day_2h_plus": {d: _summ(b) for d, b in sorted(per_day[f].items())},
        }
    return {
        "generated_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "first_day": first, "last_day": last,
        "definition": ("Total Lift = (public_MAE - served_MAE)/public_MAE; served = error_{applied_layer}, "
                       "public = error_raw_nbm; same rows on both truths; station truth = "
                       "observed_stations (model-free). gap = shrunk lift - station lift (the flattery). "
                       "t/dp/ws/wg also on URMA (*_urma keys; TMP/DPT/WIND/GUST), independent of stations and L2."),
        "urma_hours": len(urma),
        "urma_hours_by_field": {f: len(u) for f, u in urma_by_field.items()},
        "fields": fields,
        "gate1": _gate1_table(gate1),
        "cc_urma": {
            "urma_hours": len(urma_cc),
            "definition": ("cc on URMA TCDC (satellite + surface analysis): served = error_{applied_layer}, "
                           "public = raw NBM; observed_mae_urma = how far the scored cc observed sits from URMA. "
                           "per_day is leads 6-47h."),
            "bands": {n: _cc_summ(b) for n, b in cc_band.items()},
            "per_day_6_47h": {d: _cc_summ(b) for d, b in sorted(cc_day.items())},
        },
        "daily": {
            "definition": ("Per valid day (ET), leads 2-47h (h: 6-47h, stations feed L2 below 6h): sums of |served error| (srv) and |bar error| (bar) "
                           "on each field's truth; served = error_{applied_layer}. Lift = (bar - srv) / bar. "
                           "Pool sums across days for a multi-day lift."),
            "fields": {f: {"bar": DAILY_SPEC[f][0], "truth": DAILY_SPEC[f][1], "rule": DAILY_RULES.get(f),
                           "days": {d: {"n": b["n"], "srv": round(b["srv"], 2), "bar": round(b["bar"], 2)}
                                    for d, b in sorted(daily[f].items()) if b["n"]}}
                       for f in DAILY_SPEC},
        },
        "pp_brier": {
            "definition": ("Rain chance as a probability score: Brier = mean of ((forecast % - outcome) / 100)^2 per valid day (ET), "
                           "leads 2-47h, rows where weather.gov's forecast is stored; srv = served, bar = weather.gov. "
                           "Lift = (bar - srv) / bar on pooled sums. Same rows as the MAE in nws_shrunk.pp."),
            "days": {d: {"n": b["n"], "srv": round(b["srv"], 4), "bar": round(b["bar"], 4)}
                     for d, b in sorted(pp_brier.items()) if b["n"]},
        },
        "nws_shrunk": {f: ({"n": b["n"], "nws_mae": round(b["nws"] / b["n"], 3), "served_mae": round(b["srv"] / b["n"], 3),
                            "lift_vs_nws_pct": _lift(b["nws"], b["srv"])} if b["n"] else None)
                       for f, b in nws_sh.items()},
    }


# Roadmap gate 1: t/h against weather.gov on station truth too. h starts at 6h and t 2-5h is flagged,
# because L2 reads the same stations below that.
GATE1_BANDS = (("2-5", 2, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48))


def _gate1_add(acc, field, row, served_vs_obs, urma):
    obs, obs_s, nws, lead = row.get("observed"), row.get("observed_stations"), row.get("forecast_nws"), row.get("lead_h")
    band = next((n for n, lo, hi in GATE1_BANDS if lead is not None and lo <= lead < hi), None)
    if band is None or nws is None or (field == "h" and band == "2-5") or not issued_after_change(field, lead, row.get("run_time")):
        return
    fc = obs + served_vs_obs
    truths = [("stations", obs_s)] + ([("urma", urma)] if urma is not None else [])
    for name, truth in truths:
        d = acc[(field, band, name)][(row.get("valid_time") or "")[:10]]
        d[0] += abs(nws - truth)
        d[1] += abs(fc - truth)
        d[2] += 1


def _gate1_table(acc):
    out = {}
    for (field, band, truth), days in sorted(acc.items()):
        g = day_block_gain({d: tuple(v) for d, v in days.items()})
        n = sum(v[2] for v in days.values())
        g.update(nws_mae=round(sum(v[0] for v in days.values()) / n, 3),
                 served_mae=round(sum(v[1] for v in days.values()) / n, 3),
                 thin=len(days) < MIN_PASS_DAYS)
        out.setdefault(field, {}).setdefault(band, {})[truth] = g
    return out


def _today_et():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).date()


def _history_io():
    """(load, save) for the daily history: GCS in the cloud, analysis/output locally."""
    if os.environ.get("MYWEATHER_CACHE_MODE") == "gcs":
        from weather_collector.gcs_io import load_json, upload_json
        return (lambda: load_json(DAILY_HISTORY) or {},
                lambda h: upload_json(h, DAILY_HISTORY, DAILY_HISTORY))
    local = _out(DAILY_HISTORY)
    return (lambda: json.load(open(local)) if os.path.exists(local) else {},
            lambda h: json.dump(h, open(local, "w"), indent=1))


def merge_daily_history(payload, seed=False):
    """Add newly final days from this run to the stored history, then serve history + live days.
    seed=True (a run over the backstamped log) takes every final day; a normal run takes only
    today-6..today-3, so a short live log can never write a partial early day."""
    from datetime import timedelta
    load, save = _history_io()
    hist = load() if not seed else {}
    hf = hist.setdefault("fields", {})
    rules = hist.setdefault("rules", {})
    last = (_today_et() - timedelta(days=DAILY_FINAL_LAG)).isoformat()
    first = DAILY_FIRST_DAY if seed else (_today_et() - timedelta(days=DAILY_FINAL_LAG + DAILY_FINAL_SPAN - 1)).isoformat()
    added = 0
    for f, v in payload["daily"]["fields"].items():
        f_first = first
        if rules.get(f) != DAILY_RULES.get(f):   # rule changed: rebuild this field from what the log has
            hf[f], f_first = {}, DAILY_FIRST_DAY
            if DAILY_RULES.get(f):
                rules[f] = DAILY_RULES[f]
            else:
                rules.pop(f, None)
            added += 1   # forces a save even if no day is final yet
        hd = hf.setdefault(f, {})
        for d, b in v["days"].items():
            if f_first <= d <= last and d not in hd:
                hd[d] = b
                added += 1
        v["days"] = {**v["days"], **hd}   # history wins: fixed once final
        v["days"] = dict(sorted(v["days"].items()))
    if added:
        hist["updated_at"] = payload["generated_at"]
        save(hist)
    payload["daily"]["history_days_added"] = added
    return added


def main():
    seed = "--seed-history" in sys.argv
    if seed:
        from analysis._cache import PAIR_LOG_BACKSTAMP_URL
        payload = build(cached_path(PAIR_LOG_BACKSTAMP_URL, max_age_hours=24))
        print(f"seeded daily history: {merge_daily_history(payload, seed=True)} field-days (not published; "
              f"upload {DAILY_HISTORY} to the bucket by hand)")
        return
    payload = build()
    merge_daily_history(payload)
    with open(OUT_JSON, "w") as fout:
        json.dump(payload, fout, indent=2)
    print(f"wrote {OUT_JSON} (days {payload['first_day']}..{payload['last_day']})")
    if os.environ.get("MYWEATHER_CACHE_MODE") != "gcs":
        # 11-20: the local digest run overwrote the publisher's hourly copy with local truth.
        print("  · local run: not published (the publisher owns gs://myweather-data/truth_compare.json)")
    else:
        try:
            from weather_collector.gcs_io import upload_json
            upload_json(payload, "truth_compare.json", "truth_compare.json")
            print("  ✓ Published to gs://myweather-data/truth_compare.json")
        except Exception as e:
            print(f"  ⚠ GCS upload skipped ({type(e).__name__}: {e}) — local file still written")
    for f, v in payload["fields"].items():
        two, now, l2w = v["lead_2h_plus"], v["nowcast_0_1h"], v["lead_2_5h"]
        if not two:
            continue
        print(f"{f:2} 2h+  n={two['n']:5}  lift shrunk {two['total_lift_shrunk_pct']:>6}%  stations {two['total_lift_stations_pct']:>6}%  "
              f"gap {v['gap_pts_2h_plus']:>6} pts | L2 gain 2-5h shrunk {l2w['l2_gain_shrunk_pct'] if l2w else None}% stations {l2w['l2_gain_stations_pct'] if l2w else None}%"
              + (f" || 0-1h L2 gain shrunk {now['l2_gain_shrunk_pct']}% stations {now['l2_gain_stations_pct']}%" if now else ""))
    for band, b in payload["cc_urma"]["bands"].items():
        if b:
            print(f"cc {band:5} on URMA  n={b['n']:5}  served {b['served_mae_urma']:6} (bias {b['served_bias_urma']:+.1f})  "
                  f"raw NBM {b['public_mae_urma']:6}  lift {b['total_lift_urma_pct']:>6}%  | observed off URMA {b['observed_mae_urma']}")


if __name__ == "__main__":
    main()
