"""Card rain chance d1-7: does agreement between models on RAIN AMOUNT add to the card's single-model PoP? Radar truth, Brier.

vote = share of ECMWF, GFS, GEM, ICON whose run N days ahead has any hour >= 0.25 mm in the 12 h period (the truth's own rule).
Candidates, fixed before scoring: half = mean(card, vote), nothing fitted (PRIMARY, d2-7 pooled); fit = walk-forward ridge
logistic on logit(card) + vote, trained on d2-7 periods whose day ended before the forecast was issued. Gain by day block."""
import json, subprocess, sys
from datetime import date, timedelta
from pathlib import Path
import numpy as np
from analysis import multiday_backtest as mb
from analysis.ship_rule import day_block_gain, record

CACHE = Path("analysis/output/multiday_prev_precip.json")
VOTERS = ("ecmwf_ifs025", "gfs_seamless", "gem_seamless", "icon_seamless")
end = date.today() - timedelta(days=1)
if not CACHE.exists() or "--refresh" in sys.argv:
    got = {}
    for m in VOTERS:
        hv = ",".join(f"precipitation_previous_day{n}" for n in mb.LEADS)
        url = (f"https://previous-runs-api.open-meteo.com/v1/forecast?latitude={mb.LAT}&longitude={mb.LON}&hourly={hv}"
               f"&models={m}&timezone=GMT&start_date={mb.START}&end_date={end}")
        r = subprocess.run(["curl", "-s", "--max-time", "120", "-A", "myweather-analysis/1.0", url], capture_output=True, text=True)
        d = json.loads(r.stdout)
        if "hourly" not in d:
            sys.exit(f"{m}: {d}")
        got[m] = d["hourly"]
    CACHE.write_text(json.dumps(got))
P = json.loads(CACHE.read_text())
src = json.loads(mb.CACHE.read_text())
truth = mb.radar_periods()
rows = []   # n, day, kind, card, vote, y, voters
for n in mb.LEADS:
    card = mb.pop_periods(src["gfs_seamless"]["time"], src["gfs_seamless"][f"precipitation_probability_{n}"])
    wet = {m: mb.pop_periods(P[m]["time"], [None if v is None else float(v >= 0.25) for v in P[m][f"precipitation_previous_day{n}"]]) for m in VOTERS}
    for k, c in card.items():
        v = [w[k] for w in wet.values() if k in w]
        if k in truth and len(v) >= 3:
            rows.append((n, k[0], k[1], c / 100, float(np.mean(v)), truth[k] / 100, len(v)))
rows.sort(key=lambda r: (r[1], r[0]))
print(f"{len(rows)} periods, {rows[0][1]}..{rows[-1][1]}; voters " + str({n: sorted({r[6] for r in rows if r[0] == n}) for n in mb.LEADS}))
logit = lambda p: np.log(np.clip(p, .02, .98) / (1 - np.clip(p, .02, .98)))
X = np.array([[1, logit(r[3]), r[4]] for r in rows]); y = np.array([r[5] for r in rows])
ends = np.array([date.fromisoformat(r[1]).toordinal() + 1 for r in rows]); ns = np.array([r[0] for r in rows])


def fitlog(A, b, lam=1.0):
    w = np.array([0., 1., 0.]); prior = w.copy()   # shrink toward the card unchanged
    for _ in range(30):
        p = 1 / (1 + np.exp(-A @ w)); W = p * (1 - p)
        w -= np.linalg.solve(A.T @ (A * W[:, None]) + lam * np.eye(3), A.T @ (p - b) + lam * (w - prior))
    return w


fit, memo = np.full(len(rows), np.nan), {}
for i, r in enumerate(rows):
    issued = date.fromisoformat(r[1]).toordinal() - r[0]
    if issued not in memo:
        tr = (ends < issued) & (ns >= 2)
        memo[issued] = fitlog(X[tr], y[tr]) if tr.sum() >= 150 else None
    if memo[issued] is not None:
        fit[i] = 1 / (1 + np.exp(-X[i] @ memo[issued]))
print("last fitted weights [const, card, vote]:", next(np.round(v, 2) for k, v in sorted(memo.items(), reverse=True) if v is not None))
for label, leads in [(f"d{n}", (n,)) for n in mb.LEADS] + [("d2-7", (2, 3, 4, 5, 6, 7))]:
    for name in ("vote", "half", "fit"):
        for hold in ((True, False) if label == "d2-7" else (True,)):
            per, wetd = {}, set(); a0 = a1 = 0
            for i, r in enumerate(rows):
                f = {"vote": r[4], "half": (r[3] + r[4]) / 2, "fit": fit[i]}[name]
                if r[0] not in leads or np.isnan(f) or (hold and r[1] < "2026-11-03"):
                    continue
                s = per.get(r[1], (0, 0, 0)); b, c = (r[3] - r[5]) ** 2, (f - r[5]) ** 2
                per[r[1]] = (s[0] + b, s[1] + c, s[2] + 1)
                if r[5]: wetd.add(r[1])
            g = day_block_gain(per, holdout_only=hold); n_ = g["n"]
            print(f"{label:5} {name:5} {'holdout' if hold else 'all    '} days {g['days']:3} wet {len(wetd):2}  Brier {sum(v[0] for v in per.values())/n_:.3f} -> {sum(v[1] for v in per.values())/n_:.3f}"
                  f"  gain {g['gain']:+.1f} [{g['lo']:+.1f}, {g['hi']:+.1f}] halves {g['halves']}")
            if "--record" in sys.argv and hold and name != "vote" and label in ("d3", "d6", "d2-7"):
                record("card_pop_model_vote_01_01", f"card pop {label}: {name} (card + 4-model wet vote) vs card, radar Brier", g, note="analysis/one_off/card_pop_model_vote_0101.py")
