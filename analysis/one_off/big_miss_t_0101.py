"""v0.9 baseline: how often served t is badly wrong vs weather.gov. URMA truth, leads 2-47h, forecasts issued since each band's last serve change, same rows both sides."""
import json, re
from collections import defaultdict
import numpy as np
from analysis._cache import cached_path
from analysis import truth_compare as tc
from analysis.ship_rule import issued_after_change

U = tc._urma_t()
rx = re.compile(r'"field": ?"t"')

def run(since_change):
    rows = []
    with open(cached_path(tc.PAIR_LOG_URL)) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            lead = r.get("lead_h")
            if lead is None or not 2 <= lead < 48 or r.get("forecast_nws") is None or (r.get("valid_time") or "") < "2026-11-01":
                continue
            if since_change and not issued_after_change("t", lead, r.get("run_time")):
                continue
            u = U.get(tc._utc_hour(r.get("valid_time") or ""))
            s, o = tc._prod_error(r), r.get("observed")
            if u is not None and s is not None and o is not None:
                rows.append((r["valid_time"][:10], s + o - u, r["forecast_nws"] - u))
    days = defaultdict(list)
    for d, a, b in rows:
        days[d].append((abs(a), abs(b)))
    S = np.array([abs(x[1]) for x in rows]); N = np.array([abs(x[2]) for x in rows])
    print(f"\n{'since last serve change' if since_change else 'all since 11-01 (mixes older serves)'}: {len(rows)} rows, {len(days)} days")
    print(f"  {'':22}{'served':>8}{'weather.gov':>13}")
    print(f"  {'mean error F':22}{S.mean():8.2f}{N.mean():13.2f}")
    for k in (4, 6, 8):
        print(f"  {'hours off >= %dF' % k:22}{(S >= k).mean()*100:7.1f}%{(N >= k).mean()*100:12.1f}%")
    print(f"  {'95th percentile F':22}{np.percentile(S, 95):8.2f}{np.percentile(N, 95):13.2f}")
    dm = {d: np.mean(v, axis=0) for d, v in days.items()}
    worst = sorted(dm, key=lambda d: -dm[d][0])[:5]
    print("  worst served days:", ", ".join(f"{d} {dm[d][0]:.1f} (wx.gov {dm[d][1]:.1f})" for d in worst))
    print(f"  days served worse than weather.gov: {sum(v[0] > v[1] for v in dm.values())} of {len(dm)}")

run(True)
run(False)
