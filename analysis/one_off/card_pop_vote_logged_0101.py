"""Mix = mean(card, 4-model wet vote) on REAL logged 07-09 ET cards, d2-6, vs the card and vs real weather.gov (radar Brier).
Archived 'N days ahead' runs can be up to ~11 h newer than the morning card, which favours the mix. shift=1 uses votes from
runs a full day OLDER (stale by 13-24 h), which handicaps it. The truth lies between."""
import json
from datetime import date
import numpy as np
from analysis import multiday_backtest as mb, multiday_score as ms
from analysis._cache import cached_path
from analysis.ship_rule import day_block_gain, verdict
P = json.load(open("analysis/output/multiday_prev_precip.json"))
V = {}
for n in mb.LEADS:
    for m in P:
        for k, v in mb.pop_periods(P[m]["time"], [None if x is None else float(x >= .25) for x in P[m][f"precipitation_previous_day{n}"]]).items():
            V.setdefault((n,) + k, []).append(v)
R, seen, rows = ms._radar(), set(), []
for e in json.load(open(cached_path(ms.URL)))["entries"]:
    run = e["run"]
    if not "07" <= run[11:13] <= "09" or run[:10] in seen:
        continue
    seen.add(run[:10])
    for d, c in e["card"].items():
        n = (date.fromisoformat(d) - date.fromisoformat(run[:10])).days
        w = (e.get("nws") or {}).get(d) or {}
        for pk, k in (("pop_day", "day"), ("pop_night", "night")):
            y, a, b = R.get((d, k)), V.get((n, d, k)), V.get((n + 1, d, k))
            if 2 <= n <= 6 and None not in (y, c.get(pk), w.get(k), a, b):
                rows.append((d, c[pk] / 100, w[k] / 100, np.mean(a), np.mean(b), y / 100))
print(len(rows), "periods; wet days", len({r[0] for r in rows if r[5]}))
for shift, vc in ((0, 3), (1, 4)):
    for nm, col in (("card", 1), ("weather.gov", 2)):
        per = {}
        for r in rows:
            s = per.get(r[0], (0, 0, 0)); f = (r[1] + r[vc]) / 2
            per[r[0]] = (s[0] + (r[col] - r[5]) ** 2, s[1] + (f - r[5]) ** 2, s[2] + 1)
        print(f"votes {'as archived' if not shift else 'one day older'}: mix vs {nm}: {verdict(day_block_gain(per))}")
