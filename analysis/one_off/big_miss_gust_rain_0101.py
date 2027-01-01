"""v0.9 baseline: big misses for wind gust (URMA, open directions, vs raw NBM) and rain chance (MRMS radar, vs weather.gov).
Leads 2-47h, forecasts issued since each band's last serve change, same rows both sides."""
import json, re
import numpy as np
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import issued_after_change

G = tc._urma("GUST", "urma_truth_gust.json")
M = tc._mrms()
rx = re.compile(r'"field": ?"(wg|pp)"')
wg, pp = [], []
with open(cached_path(tc.PAIR_LOG_URL)) as fh:
    for line in fh:
        if not rx.search(line):
            continue
        r = json.loads(line)
        f, lead, vt = r.get("field"), r.get("lead_h"), r.get("valid_time") or ""
        if f not in ("wg", "pp") or lead is None or not 2 <= lead < 48 or vt < "2026-11-01":
            continue
        if not issued_after_change(f, lead, r.get("run_time")):
            continue
        s, o, h = tc._prod_error(r), r.get("observed"), tc._utc_hour(vt)
        if s is None or o is None:
            continue
        if f == "wg":
            u, b = G.get(h), r.get("error_raw_nbm")
            if u is not None and b is not None and tc.wind_open(r):
                wg.append((vt[:10], s + o, b + o, u))
        elif h in M and r.get("forecast_nws") is not None:
            pp.append((vt[:10], s + o, r["forecast_nws"], M[h]))

def table(title, rows, a="served", b="base"):
    print(f"\n{title}\n  {'':44}{a:>9}{b:>13}")
    for name, x, y, fmt in rows:
        print(f"  {name:44}{fmt.format(x):>9}{fmt.format(y):>13}")

d = [x[0] for x in wg]; S = np.array([x[1] - x[3] for x in wg]); B = np.array([x[2] - x[3] for x in wg]); U = np.array([x[3] for x in wg])
print(f"GUST: {len(wg)} rows, {len(set(d))} days {min(d)}..{max(d)}")
rows = [("mean error mph", np.abs(S).mean(), np.abs(B).mean(), "{:.2f}")]
rows += [(f"off by >= {k} mph %", (np.abs(S) >= k).mean() * 100, (np.abs(B) >= k).mean() * 100, "{:.1f}") for k in (8, 12)]
for thr in (25, 35):
    m = U >= thr
    nd = len({x for x, z in zip(d, m) if z})
    if m.sum():
        rows += [(f"actual gust >= {thr} ({m.sum()} rows, {nd} d): bias", S[m].mean(), B[m].mean(), "{:+.1f}"),
                 (f"actual gust >= {thr}: under by >= 8 mph %", (S[m] <= -8).mean() * 100, (B[m] <= -8).mean() * 100, "{:.1f}")]
table("wind gust", rows, b="raw NBM")

d = [x[0] for x in pp]; S = np.array([x[1] for x in pp]); B = np.array([x[2] for x in pp]); O = np.array([x[3] for x in pp]) > 50
wd = len({x for x, z in zip(d, O) if z})
print(f"\nRAIN CHANCE: {len(pp)} rows, {len(set(d))} days {min(d)}..{max(d)}; wet rows {O.sum()} on {wd} days")
table("rain chance", [
    ("wet hours we called <= 20% (surprise rain) %", (S[O] <= 20).mean() * 100, (B[O] <= 20).mean() * 100, "{:.1f}"),
    ("wet hours called >= 50% %", (S[O] >= 50).mean() * 100, (B[O] >= 50).mean() * 100, "{:.1f}"),
    ("dry hours called >= 50% (false alarm) %", (S[~O] >= 50).mean() * 100, (B[~O] >= 50).mean() * 100, "{:.1f}"),
    ("dry hours called <= 20% %", (S[~O] <= 20).mean() * 100, (B[~O] <= 20).mean() * 100, "{:.1f}"),
], b="weather.gov")
