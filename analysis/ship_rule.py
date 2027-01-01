"""Pre-registered ship rule: day-block bootstrap + frozen holdout + test ledger.

Why (network-dev second opinion, 11-02): the pair log holds ~30 independent days. Rows
within a day and across leads are strongly dependent, so a row-level MAE gain or a
"9/17 days" win count can come from noise. Hundreds of analysis scripts each with their
own bar is a forking-paths setting. This module fixes the bar once.

The rule
--------
1. Unit of resampling = the valid day. Candidate and baseline are scored on IDENTICAL rows.
2. Gain = 1 - sum|cand error| / sum|base error|, pooled over the resampled days.
3. SHIP only if the lower end of the 95% day-block bootstrap interval (2000 draws) is > 0
   on the HOLDOUT days, with halves of the holdout both positive once >= 8 holdout days.
4. HOLDOUT = valid days >= HOLDOUT_START (frozen 2026-11-03). Nobody tunes on holdout days:
   weights, tables and thresholds are fit on days < the scored day (walk-forward) and the
   headline number is the score on holdout days only. Days before HOLDOUT_START are for
   exploration and carry no ship weight. Moving HOLDOUT_START forward is allowed (more
   days become exploration); moving it back is not.
5. Every test goes in the ledger (`record`) whether it ships or not, so the number of
   looks is visible next to the number of ships.
6. TIER 2 (12-13, Joe: "are our rules too stringent?"; one user, every serve has a kill switch, the Losing list
   grades it daily). A change with a kill switch may ship at TIER2: gain >= TIER2_MIN_GAIN, the lower end of the
   80% interval > 0, >= MIN_PASS_DAYS days, halves not both negative. It must be reverted if the Losing list
   (analysis/losing_list.py) shows the band losing on >= 5 days after the change. Serving the NORMAL SOURCE itself
   (weather.gov, raw NBM) needs only gain >= 0 on >= MIN_PASS_DAYS days. The 95% PASS stays the bar for changes
   without a kill switch.

Use:
    from analysis.ship_rule import day_block_gain, verdict, record
    g = day_block_gain(per_day)      # per_day: {day: (sum_abs_base, sum_abs_cand, n)}
    print(verdict(g))
    record("name", "t 12-23h", g)
"""
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOLDOUT_START = "2026-11-03"
# Walk-forward fits must end FIT_GAP_DAYS valid days before the scored day: a 47 h forecast for day D was
# issued on D-2, before day D-1 truth existed (URMA also lags ~6 h). Fitting through D-1 leaked ~6-10% (11-29).
FIT_GAP_DAYS = 2

# Serve changes since HOLDOUT_START: (field, bands, collector deploy time ET, release). A comparison against
# "served" must only score days after the serve last changed, or it grades a candidate against a config that
# is gone (11-28 ws, 11-29 t/dp). Add a row with every release that changes what a field serves.
SERVE_CHANGES = (
    ("pp", ("12-23",), "2026-12-19T17:30", "v0.7.220 pp 12-19h = mean(served, ECMWF-precip logistic, weather.gov)"),
    ("wd", ("0-5", "6-11", "12-23", "24-47"), "2026-12-18T08:42", "v0.7.218 wd = circular mean(weather.gov, raw NBM, ECMWF); first serving tick 13:47Z"),
    ("cc", ("24-47",), "2026-12-17T10:27", "v0.7.217 cc = mean(raw NBM, weather.gov) at 24-47h; first serving tick 15:27Z"),
    ("t", ("6-11", "12-23", "24-47"), "2026-12-20T17:21", "v0.7.222 t residual GBM on t_urmab (serve_t_gbm)"),
    ("t", ("0-5",), "2026-12-16T07:47", "v0.7.215 t 2-5h back to L2-anchored (serve_t_short off)"),
    ("t", ("0-5",), "2026-12-14T07:36", "v0.7.208 t_urmab at 2-5h"),
    ("t", ("6-11", "12-23", "24-47"), "2026-11-19T08:10", "v0.7.114 t_urmab served"),
    ("dp", ("6-11", "12-23", "24-47"), "2026-11-19T08:10", "v0.7.114 dp = Magnus(t_urmab, h)"),
    ("wg", ("0-5", "6-11", "12-23", "24-47"), "2026-11-23T08:39", "v0.7.141 wg raw NBM"),
    ("ch", ("6-11", "12-23"), "2026-11-24T11:38", "v0.7.154 ch raw HRRR 6-23h"),
    ("cc", ("6-11", "12-23"), "2026-11-24T11:38", "v0.7.154 cc follows ch"),
    ("ws", ("6-11", "12-23"), "2026-11-27T08:58", "v0.7.169 ws raw NBM 6-23h"),
    ("ch", ("0-5",), "2026-11-27T20:08", "v0.7.171 ch raw HRRR 0-5h"),
    ("cc", ("0-5",), "2026-11-27T20:08", "v0.7.171 cc follows ch"),
    ("dp", ("6-11", "12-23"), "2026-11-29T16:49", "v0.7.175 dp_urmab served 6-23h"),
    ("ws", ("0-5",), "2026-11-30T12:00", "v0.7.177 ws_urmab served 0-5h"),
    ("dp", ("24-47",), "2026-12-02T09:07", "v0.7.178 dp_urmab served 24-47h"),
    ("ws", ("6-11",), "2026-12-03T09:57", "v0.7.179 ws_urmab served 6-11h"),
    ("ws", ("12-23",), "2026-12-03T13:47", "v0.7.180 ws_urmab served 12-23h"),
    ("ws", ("24-47",), "2026-12-03T17:57", "v0.7.181 ws_urmab served 24-47h"),
    ("dp", ("0-5",), "2026-12-04T12:00", "v0.7.182 dp_urmab served 0-5h"),
    ("pp", ("24-47",), "2026-12-04T14:30", "v0.7.183 pp = mean(served, weather.gov) at 24-47h"),
    ("ch", ("24-47",), "2026-12-04T18:30", "v0.7.184 ch raw HRRR 24-47h"),
    ("t", ("0-5",), "2026-12-06T08:34", "v0.7.186 t 2-5h stronger L2 (serve_t_l2amp, K=2.0); deployed 13:34Z"),
    ("pp", ("0-5", "6-11", "12-23"), "2026-12-08T08:37", "v0.7.187 pp Platt recalibration on radar truth (0-23h)"),
    ("wd", ("0-5", "6-11", "12-23", "24-47"), "2026-12-11T08:17", "v0.7.192 wd = circular mean(weather.gov, raw NBM) at 2-47h (URMA direction truth)"),
    ("h", ("6-11", "12-23", "24-47"), "2026-12-12T09:07", "v0.7.197 h = mean(served, weather.gov) at 6-47h (Mesonet truth); deployed 13:56Z"),
    ("wg", ("0-5", "6-11", "12-23", "24-47"), "2026-12-13T08:17", "v0.7.198 wg = raw NBM at 0-47h floored at ws (terminal blend bypassed; URMA gust truth)"),
    ("pa", ("0-5", "6-11", "12-23", "24-47"), "2026-12-13T08:27", "v0.7.199 pa (rain amount) = raw NBM 0-5h, mean(raw NBM, weather.gov) 6-47h (MRMS truth)"),
    ("pp", ("24-47",), "2026-12-13T08:37", "v0.7.200 pp 24-47h = mean(HRRR, weather.gov, raw NBM) (radar Brier, walk-forward)"),
    ("h", ("0-5",), "2026-12-13T09:57", "v0.7.201 h 2-5h = mean(served, weather.gov) (Mesonet; ship_rule tier 2)"),
    ("wd", ("0-5",), "2026-12-13T10:07", "v0.7.202 wd 0-1h = circular mean(weather.gov, raw NBM) (URMA direction)"),
    ("pp", ("12-23", "24-47"), "2026-12-13T14:47", "v0.7.206 pp 20-27h ramp between the 12-23h Platt and the 24-47h mean"),
    ("h", ("0-5",), "2026-12-24T15:45", "v0.7.233 h 2-5h mix reverted (serve_h_short off)"),
    ("h", ("6-11", "12-23", "24-47"), "2026-12-26T08:37", "v0.7.238 h residual model on hmix (serve_h_gbm)"),
    ("sr", ("24-47",), "2026-12-27T09:57", "v0.7.240 sr residual model on the tblend, daylight (serve_sr_gbm)"),
    ("sr", ("24-47",), "2026-12-27T11:27", "v0.7.241 sr residual also on sun-up hours the tblend serves as 0"),
    ("sr", ("0-5", "6-11", "12-23"), "2026-12-29T09:25", "v0.7.251 sr residual model also at 2-23h (serve_sr_gbm_short)"),
    ("t", ("0-5",), "2026-12-28T07:41", "v0.7.242 t residual model on l2amp at 2-5h (serve_t_gbm_short)"),
    ("wg", ("0-5", "6-11", "12-23", "24-47"), "2026-12-28T08:23", "v0.7.243 wg residual model on raw NBM at 2-47h, open directions (serve_wg_gbm)"),
    ("t", ("0-5",), "2026-12-28T09:02", "v0.7.244 t 2-5h moved 30% toward debiased mean(GEM, ECMWF) (serve_t_nudge)"),
    ("t", ("0-5",), "2026-12-28T12:24", "v0.7.246 t residual model at 1h (serve_t_gbm_1h)"),
    ("h", ("0-5",), "2026-12-28T12:24", "v0.7.246 h residual model at 2-5h (serve_h_gbm_short)"),
    ("dp", ("0-5", "6-11", "12-23", "24-47"), "2027-01-01T10:46", "v0.7.255 dp = mean(served, weather.gov) on light-wind hours (ws < 5 mph), 2-47h (serve_dp_still)"),
    # 12-28 v0.7.247: dp capped at t (under 1% of hours; a physical limit, so no row: a row would restart dp grading in every band).
    # 12-13 v0.7.203: the 10-day card days 2-5 highs / 2-4 lows (not an hourly field; graded from GCS multiday_log.json).
)
_BAND_HI = {"0-5": 6, "6-11": 12, "12-23": 24, "24-47": 48}


def issued_after_change(field, lead_h, run_time):
    """True when a forecast issued at `run_time` (ET 'YYYY-MM-DDTHH:MM') for lead `lead_h` post-dates the field's last serve change in that lead band."""
    band = next((b for b, hi in _BAND_HI.items() if lead_h < hi), None)
    last = max((ts for f, bands, ts, _ in SERVE_CHANGES if f == field and band in bands), default="")
    return (run_time or "") >= last


def last_change_day(field):
    """First valid day on which every 2-47h forecast of `field` was issued after its last serve change."""
    return max(holdout_start(field, b) for b in _BAND_HI)


def holdout_start(field, band, vs_served=True):
    """First valid day to score: HOLDOUT_START, or for a vs-served comparison the first day whose every
    forecast in `band` was issued after the field's last serve change (change + band's max lead, next midnight)."""
    start = HOLDOUT_START
    if not vs_served:
        return start
    for f, bands, ts, _ in SERVE_CHANGES:
        if f == field and band in bands:
            t = datetime.strptime(ts, "%Y-%m-%dT%H:%M") + timedelta(hours=_BAND_HI[band])
            day = (t + timedelta(days=1)).strftime("%Y-%m-%d") if (t.hour, t.minute) != (0, 0) else t.strftime("%Y-%m-%d")
            start = max(start, day)
    return start
DRAWS = 2000
MIN_PASS_DAYS = 7   # fewest scored days a PASS needs
LEDGER = Path(__file__).resolve().parent / "runlog" / "ship_tests.jsonl"


def is_holdout(day):
    return day >= HOLDOUT_START


def day_block_gain(per_day, holdout_only=True, draws=DRAWS, seed=11):
    """per_day: {day: (sum_abs_base, sum_abs_cand, n_rows)}. Returns dict with the pooled
    gain, the 95% day-block interval, days, wins and the two halves."""
    days = sorted(d for d in per_day if (is_holdout(d) or not holdout_only))
    if not days:
        return {"days": 0, "gain": None, "lo": None, "hi": None, "wins": 0,
                "halves": (None, None), "n": 0, "holdout_only": holdout_only}

    def gain(ds):
        b = sum(per_day[d][0] for d in ds)
        c = sum(per_day[d][1] for d in ds)
        return 100.0 * (1.0 - c / b) if b else 0.0

    rng = random.Random(seed)
    gs = sorted(gain([rng.choice(days) for _ in days]) for _ in range(draws))
    h = len(days) // 2
    return {
        "days": len(days),
        "n": sum(per_day[d][2] for d in days),
        "gain": round(gain(days), 2),
        "lo": round(gs[int(0.025 * draws)], 2),
        "hi": round(gs[int(0.975 * draws) - 1], 2),
        "lo80": round(gs[int(0.10 * draws)], 2),
        "wins": sum(1 for d in days if per_day[d][1] < per_day[d][0]),
        "halves": (round(gain(days[:h]), 2), round(gain(days[h:]), 2)) if h else (None, None),
        "holdout_only": holdout_only,
    }


def verdict(g):
    if g["days"] == 0:
        return "NO HOLDOUT DAYS YET"
    ok = g["lo"] is not None and g["lo"] > 0
    if g["days"] >= 8:
        ok = ok and all(x is not None and x > 0 for x in g["halves"])
    scope = "holdout" if g["holdout_only"] else "ALL DAYS (exploratory, not a ship test)"
    flag = "PASS" if (ok and g["holdout_only"]) else ("lo>0 (exploratory)" if ok else "FAIL")
    if flag == "PASS" and g["days"] < MIN_PASS_DAYS:   # a 1-2 day bootstrap "passed" ws 12-23h on 11-29
        flag = f"THIN (<{MIN_PASS_DAYS} days)"
    elif flag == "FAIL" and g["holdout_only"] and tier2(g):
        flag = "TIER2 (ship with kill switch + auto-revert)"
    return (f"{flag}: gain {g['gain']:+.1f}% [{g['lo']:+.1f}, {g['hi']:+.1f}] "
            f"{g['wins']}/{g['days']} days, halves {g['halves']}, n={g['n']:,} ({scope})")


TIER2_MIN_GAIN = 5.0


def tier2(g):
    """Rule 6: ship-eligible with a kill switch and auto-revert (80% interval, >= 5% gain, >= MIN_PASS_DAYS d)."""
    h = g.get("halves") or (None, None)
    return (g.get("days", 0) >= MIN_PASS_DAYS and (g.get("gain") or 0) >= TIER2_MIN_GAIN
            and (g.get("lo80") is not None and g["lo80"] > 0)
            and not (h[0] is not None and h[1] is not None and h[0] < 0 and h[1] < 0))


def record(name, cell, g, shipped=False, note=""):
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "test": name,
           "cell": cell, "gain": g.get("gain"), "lo": g.get("lo"), "hi": g.get("hi"),
           "days": g.get("days"), "holdout_only": g.get("holdout_only"), "lo80": g.get("lo80"),
           "shipped": shipped, "note": note}
    with open(LEDGER, "a") as f:
        f.write(json.dumps(row) + "\n")
