"""Is each recent serve change beating what it replaced, live? (2027-01-01; was one_off/early_reads_1231.py.)

One pass over the pair log: new value vs the value it replaced, same rows, only forecasts issued from the day after the
change went live. `due` and `rule` are the pre-registered read date and revert rule (OPEN_WATCHES in model.html); this
script applies them, it does not change them. Before the due date a row is only "ahead so far" or "behind so far".
Add a row with every release that swaps a served value; remove it when its watch is closed.

Rules: both = revert unless ahead on every truth listed · first = revert unless ahead on the first truth ·
       lose5 = revert if worse overall on the first truth AND it lost >= 5 days · worse = revert if worse on the first truth.

    python3 -m analysis.change_reads
"""
import json
import re
from collections import defaultdict
from datetime import date, datetime

from analysis._cache import cached_path
from analysis._output import out
from analysis._truth import wind_open
from analysis.ship_rule import day_block_gain
from analysis.truth_compare import PAIR_LOG_URL, _urma, _urma_t, _utc_hour

OUT = "change_reads.json"
S, U, O = "stations", "urma", "observed"
# what, field, leads, new, old, issued from, truths, rule, min days, due, kill switch
CHANGES = [
    ("Temperature model, 6-47h", "t", (6, 47), "tgbm", "urmab", "2026-12-21", (U, S), "both", 1, "2027-01-04", "serve_t_gbm"),
    ("Temperature model, 2-5h", "t", (2, 5), "tgbm", "l2amp", "2026-12-29", (U, S), "both", 1, "2027-01-04", "serve_t_gbm_short"),
    ("Gust model, 2-47h", "wg", (2, 47), "ggbm", "wgnbm", "2026-12-29", (U, S), "first", 1, "2027-01-04", "serve_wg_gbm"),
    ("Temperature nudge to GEM + ECMWF, 2-5h", "t", (2, 5), "tnud", "tgbm", "2026-12-29", (U, S), "both", 1, "2027-01-05", "serve_t_nudge"),
    ("Temperature model, 1h", "t", (1, 1), "tgbm", "tblend", "2026-12-29", (U, S), "both", 1, "2027-01-05", "serve_t_gbm_1h"),
    ("Humidity model, 2-5h", "h", (2, 5), "hgbm", "tblend", "2026-12-29", (S, O), "both", 1, "2027-01-05", "serve_h_gbm_short"),
    ("Humidity model, 6-47h", "h", (6, 47), "hgbm", "hmix", "2026-12-27", (S, O), "lose5", 1, "2027-01-09", "serve_h_gbm"),
    ("Sunlight model, 24-47h", "sr", (24, 47), "sgbm", "tblend", "2026-12-28", (O,), "lose5", 1, "2027-01-10", "serve_sr_gbm"),
    ("Sunlight model, 2-23h", "sr", (2, 23), "sgbm", "tblend", "2026-12-30", (O,), "worse", 1, "2027-01-12", "serve_sr_gbm_short"),
    ("Dew point in light wind, 2-47h", "dp", (2, 47), "dpstill", "urmab", "2027-01-02", (U, S), "both", 7, "2027-01-15", "serve_dp_still"),
]


def decide(rule, scores, min_days, due, today):
    """(state, text) from {truth: {gain, days, lost}} in rule order. Nothing is a verdict before `due`."""
    got = list(scores.values())
    if not got or any(s is None for s in got):
        return ("DUE", "due, but a truth has no scored days") if today >= due else ("waiting", "no scored days yet")
    first, days = got[0], min(s["days"] for s in got)
    ahead = (all(s["gain"] > 0 for s in got) if rule == "both" else first["gain"] > 0)
    if today < due:
        return ("ahead", "ahead so far") if ahead else ("behind", "behind so far")
    if days < min_days:
        return "DUE", f"due, but only {days} of {min_days} days scored"
    if rule in ("both", "first"):
        revert = not ahead
    elif rule == "lose5":
        revert = first["gain"] < 0 and first["lost"] >= 5
    elif rule == "worse":
        revert = first["gain"] < 0
    else:
        raise ValueError(f"unknown rule {rule}")
    return ("REVERT", "rule says REVERT") if revert else ("KEEP", "rule says keep")


def collect(path):
    urma = {"t": _urma_t(), "dp": _urma("DPT", "urma_truth_dpt.json"), "wg": _urma("GUST", "urma_truth_gust.json")}
    by_field = defaultdict(list)
    for i, c in enumerate(CHANGES):
        by_field[c[1]].append((i, c))
    first_run = min(c[5] for c in CHANGES)
    rx = re.compile(r'"field": ?"(' + "|".join(by_field) + ')"')
    acc = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, 0]))   # (change, truth) -> day -> old err, new err, n
    with open(path) as fh:
        for line in fh:
            if not rx.search(line):
                continue
            r = json.loads(line)
            run, lead = r.get("run_time") or "", r.get("lead_h")
            if run < first_run or lead is None:
                continue
            for i, (_, f, (lo, hi), new, old, since, truths, *_rest) in by_field.get(r.get("field"), ()):
                if run < since or not lo <= lead <= hi:
                    continue
                x, y = r.get(f"forecast_{new}"), r.get(f"forecast_{old}")
                if x is None or y is None or (f == "sr" and not (r.get("observed") or x or y)):   # night
                    continue
                if new == "dpstill" and r.get("applied_layer") != "dpstill":
                    continue
                for tr in truths:
                    if tr == U:
                        z = urma[f].get(_utc_hour(r["valid_time"])) if wind_open(r) else None
                    else:
                        z = r.get("observed_stations" if tr == S else "observed")
                    if z is None:
                        continue
                    a = acc[(i, tr)][r["valid_time"][:10]]
                    a[0] += abs(y - z); a[1] += abs(x - z); a[2] += 1
    return acc


def score(per):
    if not per:
        return None
    o, n, k = (sum(v[j] for v in per.values()) for j in range(3))
    if not o:
        return None
    g = day_block_gain({d: tuple(v) for d, v in per.items()}, holdout_only=False)
    return {"gain": round(100 * (1 - n / o), 1), "lo": g["lo"], "hi": g["hi"], "days": len(per), "rows": k,
            "lost": sum(v[1] > v[0] for v in per.values()), "old_mae": round(o / k, 2), "new_mae": round(n / k, 2)}


def build(path, today=None):
    today = today or date.today().isoformat()
    acc = collect(path)
    rows = []
    for i, (what, f, _, new, old, since, truths, rule, min_days, due, switch) in enumerate(CHANGES):
        scores = {tr: score(acc.get((i, tr))) for tr in truths}
        state, text = decide(rule, scores, min_days, due, today)
        rows.append({"what": what, "field": f, "new": new, "old": old, "since": since, "rule": rule, "due": due,
                     "switch": switch, "state": state, "text": text, "scores": scores})
    return {"built": datetime.now().strftime("%Y-%m-%dT%H:%M"), "rows": rows}


def main():
    doc = build(cached_path(PAIR_LOG_URL))
    with open(out(OUT), "w") as fh:
        json.dump(doc, fh, indent=1)
    for r in doc["rows"]:
        print(f"{r['what']:40} read {r['due']}  {r['text']}")
        for tr, s in r["scores"].items():
            if s:
                print(f"    {tr:9} error {s['old_mae']} -> {s['new_mae']}  {s['gain']:+.1f}% [{s['lo']:+.1f}, {s['hi']:+.1f}]"
                      f"  lost {s['lost']}/{s['days']} d  n={s['rows']}")


if __name__ == "__main__":
    main()
