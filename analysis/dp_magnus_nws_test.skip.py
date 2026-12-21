"""dp test (12-21): Magnus(served t, served h) vs served dp (dp_urmab) vs weather.gov dp, on URMA DPT, 2-47 h, same hours.
One pass over the pair log: collect served t/h/dp and weather.gov dp per (run, valid_time)."""
import json
import math
import re
from collections import defaultdict

from analysis.ship_rule import day_block_gain
from analysis.truth_compare import _urma, _utc_hour
from analysis.urma_blend_wf import LOG

SINCE = "2026-11-20"
rx = re.compile(r'"field": ?"(t|h|dp)"')
cell = defaultdict(dict)   # (issue, valid) -> {t, h, dp, dp_nws, lead}
with open(LOG) as fh:
    for line in fh:
        m = rx.search(line)
        if not m:
            continue
        r = json.loads(line)
        vt, lead, ap = r.get("valid_time") or "", r.get("lead_h"), r.get("applied_layer")
        if vt[:10] < SINCE or lead is None or not (2 <= lead <= 47):
            continue
        f = m.group(1)
        sv = r.get(f"forecast_{ap}") if ap else None
        sv = r.get("forecast") if sv is None else sv
        k = (r.get("run_time") or "", vt)
        c = cell[k]
        c[f] = sv
        c["lead"] = lead
        if f == "dp":
            c["dp_nws"] = r.get("forecast_nws")


def magnus(t_f, rh):
    t = (t_f - 32) * 5 / 9
    a, b = 17.625, 243.04
    g = math.log(max(rh, 1) / 100) + a * t / (b + t)
    return (b * g / (a - g)) * 9 / 5 + 32


tr = _urma("DPT", "urma_truth_dpt.json")
BANDS = [("2-5", 2, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
per = {b: {"mag": {}, "nws": {}, "mean": {}, "n": 0, "s": [0.0, 0.0, 0.0]} for b, _, _ in BANDS}
missing_key = sum(1 for k in cell if not k[0])
for (iss, vt), c in cell.items():
    if not all(c.get(x) is not None for x in ("t", "h", "dp")):
        continue
    y = tr.get(_utc_hour(vt))
    if y is None:
        continue
    b = next(n for n, lo, hi in BANDS if lo <= c["lead"] < hi)
    d = vt[:10]
    es, em = abs(c["dp"] - y), abs(magnus(c["t"], c["h"]) - y)
    P = per[b]
    for key, alt in (("mag", em),):
        a = P[key].setdefault(d, [0.0, 0.0, 0]); a[0] += es; a[1] += alt; a[2] += 1
    if c.get("dp_nws") is not None:
        en = abs(c["dp_nws"] - y)
        a = P["nws"].setdefault(d, [0.0, 0.0, 0]); a[0] += es; a[1] += en; a[2] += 1
        a = P["mean"].setdefault(d, [0.0, 0.0, 0]); a[0] += es; a[1] += abs((c["dp"] + c["dp_nws"]) / 2 - y); a[2] += 1
    P["n"] += 1; P["s"][0] += es; P["s"][1] += em
print(f"pair-log keys without an issue stamp: {missing_key}")
for b, _, _ in BANDS:
    P = per[b]
    if not P["n"]:
        print(b, "no rows"); continue
    gm = day_block_gain({d: tuple(v) for d, v in P["mag"].items()}, holdout_only=False)
    gn = day_block_gain({d: tuple(v) for d, v in P["nws"].items()}, holdout_only=False)
    print(f"dp {b:5} n={P['n']}: served MAE {P['s'][0]/P['n']:.2f}, Magnus(served t,h) {P['s'][1]/P['n']:.2f} | "
          f"Magnus vs served {gm['gain']:+.1f}% [{gm['lo']:+.1f},{gm['hi']:+.1f}] {gm['wins']}/{gm['days']} d | "
          f"weather.gov vs served {gn['gain']:+.1f}% [{gn['lo']:+.1f},{gn['hi']:+.1f}]")
    gx = day_block_gain({d: tuple(v) for d, v in P["mean"].items()}, holdout_only=False)
    from analysis.ship_rule import holdout_start
    hs = holdout_start("dp", "0-5" if b == "2-5" else b)
    gh = day_block_gain({d: tuple(v) for d, v in P["mean"].items() if d >= hs}, holdout_only=False)
    print(f"      mean(served, weather.gov) vs served: all {gx['gain']:+.1f}% [{gx['lo']:+.1f},{gx['hi']:+.1f}] {gx['wins']}/{gx['days']} d halves {gx['halves']} | since change ({hs}) {gh['gain']}% [{gh['lo']},{gh['hi']}] {gh['days']} d")
