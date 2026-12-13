"""Multi-day (days 1-7 ahead) backtest of the 10-day card's numbers (12-13). Nothing about days 2+ had ever been scored.

What the card serves (forecast_text.py / forecast.js): today + tomorrow high/low = our corrected hourly; days 2-6 high/low =
weather.gov hourly temperature (max 06-18 ET = high, min 18-06 ET = low); days 7-9 = ECMWF daily; rain % days 2-6 = max of
the GFS-seamless hourly precipitation_probability over the 12 h period.

Sources (Open-Meteo previous-runs API, hourly *_previous_dayN = the value from the run ~N days before that hour):
ECMWF IFS 0.25, GFS seamless, NBM CONUS (the model weather.gov's 7-day starts from, used as the weather.gov proxy: weather.gov
itself is not archived), GEM seamless, ICON seamless.
Truth: URMA 2 m temperature at the Cove (hourly; high/low per the card's periods), MRMS radar for rain (period wet = any hour
>= 0.25 mm).

Scores per lead day N (1..7): MAE of high and low per source and for blends (mean of all; walk-forward trailing-14-day
bias-corrected mean; walk-forward best single source), ship_rule day-block gain vs NBM. Rain: Brier of the period max PoP.

    PYTHONPATH=. .venv/bin/python -m analysis.multiday_backtest [--refresh]
Cache: analysis/output/multiday_prev_runs.json (refresh pulls 2026-09-01..yesterday).
"""
import collections
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from analysis.ship_rule import day_block_gain, verdict
from analysis.truth_compare import _urma_t

ET = ZoneInfo("America/New_York")
LAT, LON = 42.5014, -70.8750
MODELS = ("ecmwf_ifs025", "gfs_seamless", "ncep_nbm_conus", "gem_seamless", "icon_seamless")
SHORT = {"ecmwf_ifs025": "ecmwf", "gfs_seamless": "gfs", "ncep_nbm_conus": "nbm", "gem_seamless": "gem", "icon_seamless": "icon"}
LEADS = range(1, 8)
CACHE = Path(__file__).resolve().parent / "output" / "multiday_prev_runs.json"
START = "2026-09-01"


def pull():
    end = (date.today() - timedelta(days=1)).isoformat()
    out = {}
    for m in MODELS:
        out[m] = {}
        for var in ("temperature_2m", "precipitation_probability"):
            hv = ",".join(f"{var}_previous_day{n}" for n in LEADS)
            url = (f"https://previous-runs-api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}&hourly={hv}"
                   f"&models={m}&temperature_unit=fahrenheit&timezone=GMT&start_date={START}&end_date={end}")
            r = subprocess.run(["curl", "-s", "--max-time", "120", "-A", "myweather-analysis/1.0", url], capture_output=True, text=True)
            d = json.loads(r.stdout)
            if "hourly" not in d:
                print(f"  {m} {var}: {d}"); continue
            out[m]["time"] = d["hourly"]["time"]
            for n in LEADS:
                out[m][f"{var}_{n}"] = d["hourly"].get(f"{var}_previous_day{n}")
            out[m]["cell"] = [d.get("latitude"), d.get("longitude")]
    CACHE.write_text(json.dumps(out))
    return out


def periods(times_utc, vals):
    """{(ET date, 'hi'|'lo'): value}: hi = max 06-17 ET on D, lo = min 18 ET D .. 05 ET D+1; needs >= 10 of 12 hours."""
    buckets = collections.defaultdict(list)
    for t, v in zip(times_utc, vals):
        if v is None:
            continue
        lt = datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).astimezone(ET)
        if 6 <= lt.hour < 18:
            buckets[(lt.date().isoformat(), "hi")].append(v)
        elif lt.hour >= 18:
            buckets[(lt.date().isoformat(), "lo")].append(v)
        else:
            buckets[((lt.date() - timedelta(days=1)).isoformat(), "lo")].append(v)
    return {k: (max(v) if k[1] == "hi" else min(v)) for k, v in buckets.items() if len(v) >= 10}


def pop_periods(times_utc, vals):
    """{(ET date, 'day'|'night'): max PoP}: day 06-17, night 18-05; needs >= 10 of 12 hours."""
    buckets = collections.defaultdict(list)
    for t, v in zip(times_utc, vals):
        if v is None:
            continue
        lt = datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).astimezone(ET)
        if 6 <= lt.hour < 18:
            buckets[(lt.date().isoformat(), "day")].append(v)
        else:
            d = lt.date() if lt.hour >= 18 else lt.date() - timedelta(days=1)
            buckets[(d.isoformat(), "night")].append(v)
    return {k: max(v) for k, v in buckets.items() if len(v) >= 10}


def radar_periods():
    raw = json.load(open(Path(__file__).resolve().parent / "output" / "mrms_cove_hourly.json"))
    times, vals = [], []
    for k, v in raw.items():
        if v and v[0] is not None:
            times.append(f"{k[:4]}-{k[4:6]}-{k[6:8]}T{k[8:10]}:00")
            vals.append(100.0 if v[0] >= 0.25 else 0.0)
    return pop_periods(times, vals)


def score_temps(src):
    U = _urma_t()
    ut = sorted(U)
    truth = periods([f"{h}:00" for h in ut], [U[h] for h in ut])
    res = {}
    for n in LEADS:
        fc = {}
        for m in MODELS:
            vals = src[m].get(f"temperature_2m_{n}")
            if vals and any(v is not None for v in vals):   # ICON has no day 7; requiring it dropped day 7 entirely
                fc[SHORT[m]] = periods(src[m]["time"], vals)
        keys = sorted(k for k in truth if all(k in f for f in fc.values()))
        rows = collections.defaultdict(list)   # kind -> (day, {src: err})
        for k in keys:
            rows[k[1]].append((k[0], {s: fc[s][k] - truth[k] for s in fc}))
        res[n] = rows
    return res


def run_temps(src):
    res = score_temps(src)
    print("\n### HIGH / LOW temperature vs URMA, MAE (F) by days ahead; baseline NBM (weather.gov proxy)")
    for kind in ("hi", "lo"):
        print(f"\n== {'HIGH' if kind == 'hi' else 'LOW'} ==")
        for n in LEADS:
            rows = res[n][kind]
            if not rows:
                continue
            srcs = list(rows[0][1])
            days = [d for d, _ in rows]
            E = np.array([[e[s] for s in srcs] for _, e in rows])
            mae = np.abs(E).mean(0)
            # blends: plain mean; walk-forward bias-corrected mean (trailing 14 d, 2 d gap)
            mean_e = E.mean(1)
            deb = np.full(len(rows), np.nan)
            for i, d in enumerate(days):
                d0 = datetime.strptime(d, "%Y-%m-%d")
                fit = [j for j, dd in enumerate(days) if d0 - timedelta(days=16) <= datetime.strptime(dd, "%Y-%m-%d") < d0 - timedelta(days=n + 1)]
                if len(fit) >= 7:
                    deb[i] = (E[i] - E[fit].mean(0)).mean()
            ok = ~np.isnan(deb)
            nb = srcs.index("nbm")
            line = "  ".join(f"{s} {v:.2f}" for s, v in zip(srcs, mae))
            print(f"  day {n}: n={len(rows)}  {line}  | mean {np.abs(mean_e).mean():.2f}  deb-mean {np.abs(deb[ok]).mean():.2f} (n={ok.sum()}) vs nbm same rows {np.abs(E[ok, nb]).mean():.2f}")
            for name, cand in (("mean", mean_e), ("deb-mean", deb)):
                pd = {}
                for i, d in enumerate(days):
                    if np.isnan(cand[i]):
                        continue
                    a = pd.setdefault(d, [0.0, 0.0, 0])
                    a[0] += abs(E[i, nb]); a[1] += abs(cand[i]); a[2] += 1
                print(f"      {name:<8} vs nbm: {verdict(day_block_gain({k: tuple(v) for k, v in pd.items()}))[:140]}")


def run_pop(src):
    R = radar_periods()
    print("\n### RAIN CHANCE per 12 h period vs radar (wet = any hour >= 0.25 mm), Brier by days ahead")
    for n in LEADS:
        fc = {SHORT[m]: pop_periods(src[m]["time"], src[m][f"precipitation_probability_{n}"]) for m in MODELS
              if src[m].get(f"precipitation_probability_{n}") and any(v is not None for v in src[m][f"precipitation_probability_{n}"])}
        keys = sorted(k for k in R if all(k in f for f in fc.values()))
        if not keys:
            continue
        y = np.array([R[k] / 100 for k in keys])
        line = "  ".join(f"{s} {np.mean((np.array([fc[s][k] for k in keys]) / 100 - y) ** 2):.3f}" for s in fc)
        mean = np.mean([[fc[s][k] for s in fc] for k in keys], 1) / 100
        print(f"  day {n}: n={len(keys)} periods, wet {int(y.sum())}  {line}  | mean {np.mean((mean - y) ** 2):.3f}")


def main():
    src = pull() if ("--refresh" in sys.argv or not CACHE.exists()) else json.loads(CACHE.read_text())
    print("cells:", {SHORT[m]: src[m].get("cell") for m in MODELS})
    run_temps(src)
    run_pop(src)


if __name__ == "__main__":
    main()


def nws_day1():
    """Day-1 check against REAL weather.gov: pair-log forecast_nws (t) at leads 18-47h, one value per valid hour (the lead
    closest to 30h), turned into the card's high/low periods; compared on the same periods with the 5-model debiased mean."""
    import re
    from analysis.urma_blend_wf import LOG
    best = {}
    rx = re.compile(r'"field": ?"t"')
    with open(LOG) as fh:
        for line in fh:
            if '"forecast_nws"' not in line or not rx.search(line):
                continue
            r = json.loads(line)
            L, v, vt = r.get("lead_h"), r.get("forecast_nws"), r.get("valid_time") or ""
            if v is None or L is None or not 18 <= L <= 47:
                continue
            if vt not in best or abs(L - 30) < abs(best[vt][0] - 30):
                best[vt] = (L, v)
    # valid_time is ET local -> UTC strings for periods()
    times = sorted(best)
    utc = [datetime.strptime(t[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=ET).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M") for t in times]
    return periods(utc, [best[t][1] for t in times])
