"""Card rain chance: mean(card, weather.gov) vs the card and vs weather.gov, radar Brier, logged 07-09 ET card runs. Fixed half weight, nothing fitted."""
import json
from datetime import date
from analysis._cache import cached_path
from analysis import multiday_score as ms
from analysis.ship_rule import day_block_gain

doc = json.load(open(cached_path(ms.URL, max_age_hours=6)))
R = ms._radar()
rows, seen = [], set()
for e in doc.get("entries", []):
    run = e.get("run", "")
    if not ("07" <= run[11:13] <= "09") or run[:10] in seen:
        continue
    seen.add(run[:10])
    for d, c in (e.get("card") or {}).items():
        n = (date.fromisoformat(d) - date.fromisoformat(run[:10])).days
        w = (e.get("nws") or {}).get(d) or {}
        for pk, k in (("pop_day", "day"), ("pop_night", "night")):
            y = R.get((d, k))
            if None not in (y, c.get(pk), w.get(k)):
                rows.append((n, d, c[pk] / 100, w[k] / 100, y / 100))
print(f"run days {len(seen)}; valid {min(r[1] for r in rows)}..{max(r[1] for r in rows)}")
for label, leads in [(f"d{n}", (n,)) for n in range(1, 8)] + [("d2-7", tuple(range(2, 8)))]:
    sub = [r for r in rows if r[0] in leads]
    wet = len({r[1] for r in sub if r[4] > 0})
    out = []
    for name, col in (("vs card", 2), ("vs weather.gov", 3)):
        per = {}
        for n, d, c, w, y in sub:
            s = per.get(d, (0, 0, 0))
            per[d] = (s[0] + ((c if col == 2 else w) - y) ** 2, s[1] + ((c + w) / 2 - y) ** 2, s[2] + 1)
        g = day_block_gain(per, holdout_only=False)
        out.append(f"{name} {g['gain']:+6.1f} [{g['lo']:+.1f}, {g['hi']:+.1f}]")
    print(f"{label:5} days {len({r[1] for r in sub}):3} wet {wet:2}  " + " | ".join(out))
