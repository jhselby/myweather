"""Daily fit of per-model multi-day temperature bias (v0.7.203): for each model x days-ahead (1-7) x high/low, the mean error
vs URMA over the last WINDOW days (today-30 .. today-1) at every days-ahead. Until v0.7.245 the window was today+n-16 .. today-1, only
9 days at day 7; 30 days beats it by +8..+9% at days 2-6 on the backtest and the live log agrees (ledger card_own_weight_12_28).

Highs = max 06-17 ET, lows = min 18 ET .. 05 ET next day (the 10-day card's periods). Forecasts: Open-Meteo previous-runs API,
temperature_2m_previous_dayN. Writes weather_collector/data/multiday_bias_curated.json (the refitter publishes it to
runtime_tables/); weather_collector/processors/multiday.py subtracts the biases and averages the models.

    PYTHONPATH=. .venv/bin/python -m analysis.multiday_bias_fit
"""
import json
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from weather_collector.processors.multiday import LAT, LEADS, LON, MODELS, periods, validate_table  # noqa: E402

OUT_PATH = ROOT / "weather_collector" / "data" / "multiday_bias_curated.json"
WINDOW = 30
PULL_DAYS = WINDOW + 2
MIN_PERIODS = 5


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "myweather-refitter/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())


def pull(start, end):
    out = {}
    hv = ",".join(f"temperature_2m_previous_day{n}" for n in LEADS)
    for m in MODELS:
        d = _get(f"https://previous-runs-api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}&hourly={hv}"
                 f"&models={m}&temperature_unit=fahrenheit&timezone=GMT&start_date={start}&end_date={end}")
        h = d.get("hourly") or {}
        out[m] = {n: periods(h.get("time") or [], h.get(f"temperature_2m_previous_day{n}") or []) for n in LEADS}
    return out


def build(fc, truth, today):
    """fc {model: {n: {(date, kind): F}}}, truth {(date, kind): F}. Returns the table (without fitted_at)."""
    bias, n_rows = {}, 0
    for m, by_n in fc.items():
        for n, per in by_n.items():
            lo_d, hi_d = (today - timedelta(days=WINDOW)).isoformat(), (today - timedelta(days=1)).isoformat()
            for kind in ("hi", "lo"):
                errs = [v - truth[k] for k, v in per.items() if k[1] == kind and k in truth and lo_d <= k[0] <= hi_d]
                if len(errs) >= MIN_PERIODS:
                    bias.setdefault(m, {}).setdefault(str(n), {})[kind] = round(sum(errs) / len(errs), 2)
                    bias[m][str(n)][f"n_{kind}"] = len(errs)
                    n_rows += len(errs)
    return {"bias": bias, "n_rows_kept": n_rows}


def fit():
    from analysis import urma_blend_table_fit as u
    today = datetime.now(timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo("America/New_York")).date()
    if u._cloud():   # the 25-day store is shorter than WINDOW
        from weather_collector.gcs_io import load_json
        U = {k: u._idw_f(nb) for k, nb in (load_json(u.GCS_STORE_T_LONG) or {}).items()}
    else:
        U = u.load_truth()   # {UTC 'YYYY-MM-DDTHH': F}
    ut = sorted(U)
    truth = periods([f"{h}:00" for h in ut], [U[h] for h in ut])
    fc = pull((today - timedelta(days=PULL_DAYS)).isoformat(), (today - timedelta(days=1)).isoformat())
    out = build(fc, truth, today)
    out["fitted_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    out["notes"] = ("Per-model mean error vs URMA by days ahead (1-7) and high/low; the collector serves the mean of the debiased "
                    "models for the card's days 2-5 highs and 2-4 lows (v0.7.203, kill switch serve_multiday).")
    reason = validate_table(out)
    if reason:
        print(f"  multiday_bias_fit: table invalid ({reason}); not written")
        return out
    with open(OUT_PATH, "w") as f:
        json.dump(out, f, indent=2)
    for m, by_n in out["bias"].items():
        print(f"  {m:16} " + "  ".join(f"d{n} {v.get('hi', '-')}/{v.get('lo', '-')}" for n, v in sorted(by_n.items())))
    print(f"  {out['n_rows_kept']} rows, wrote {OUT_PATH}")
    return out


if __name__ == "__main__":
    fit()
