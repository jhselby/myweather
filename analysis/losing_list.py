"""Losing list (12-13, Joe: "we never actually do anything after the digest"): every field x lead band, served vs the
NORMAL SOURCE a person would read, on the field's independent truth, scored only on valid days after that band's last
serve change (ship_rule.holdout_start). Sorted worst first. The top LOSING line is the day's work.

Normal source (CLAUDE.md s00): weather.gov for t/dp/ws/wd/pp/h, raw NBM for wg/cc/sr/pa (pa = hourly rain amount).
Truth: t/dp/ws/wg/cc URMA (ws/wg open directions only), wd URMA direction (URMA wind >= 8 mph), h Mesonet
(observed_stations), pp MRMS radar (Brier), pa MRMS radar (inches), sr logged observed.
Rows count only if the forecast was ISSUED after that band's last serve change (ship_rule.issued_after_change), so the list
grades what is served now. Bands with < MIN_DAYS of such days (pp: < MIN_WET_HOURS radar-wet hours) are tagged THIN (state shown, not trusted).

    PYTHONPATH=. .venv/bin/python -m analysis.losing_list [--json]
"""
import collections
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from analysis._truth import wind_open
from analysis.ship_rule import day_block_gain, issued_after_change
from analysis.truth_compare import WD_OPEN_MPH, _cdiff, _mrms, _urma, _urma_dir, _urma_t, _utc_hour

LOG = Path.home() / ".cache" / "myweather" / "forecast_error_log.jsonl"
OUT = Path(__file__).resolve().parent / "output" / "losing_list.json"
BANDS = [("0-1", 0, 2), ("2-5", 2, 6), ("6-11", 6, 12), ("12-23", 12, 24), ("24-47", 24, 48)]
BASE = {"t": "nws", "dp": "nws", "ws": "nws", "wd": "nws", "pp": "nws", "h": "nws",
        "wg": "raw_nbm", "cc": "raw_nbm", "sr": "raw_nbm", "pa": "raw_nbm"}
BASE_NAME = {"nws": "weather.gov", "raw_nbm": "raw NBM"}
TRUTH_NAME = {"t": "URMA", "dp": "URMA", "ws": "URMA open", "wg": "URMA open", "cc": "URMA", "wd": "URMA dir",
              "h": "Mesonet", "pp": "radar, Brier", "sr": "observed", "pa": "radar in"}
MIN_DAYS, WINDOW_DAYS = 5, 14   # 12-13: 30 d kept mid-Nov cc behaviour (served != NBM) on the list after it ended
MIN_WET_HOURS = 20   # pp: radar-wet hours needed before a Brier comparison means anything


def _truths():
    return {"t": _urma_t(), "dp": _urma("DPT", "urma_truth_dpt.json"), "ws": _urma("WIND", "urma_truth_wind.json"),
            "wg": _urma("GUST", "urma_truth_gust.json"), "cc": _urma("TCDC", "urma_truth_tcdc.json"),
            "wd": _urma_dir(), "pp": _mrms(), "pa": _mrms_in()}


def _mrms_in():
    """{UTC hour: MRMS 1 h QPE at the Cove in inches} (pa truth; the logged gauge over-called before v0.7.124)."""
    p = Path(__file__).resolve().parent / "output" / "mrms_cove_hourly.json"
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return {f"{k[:4]}-{k[4:6]}-{k[6:8]}T{k[8:10]}": v[0] / 25.4 for k, v in raw.items() if v and v[0] is not None}


def collect(log=LOG):
    """{(field, band): {day: [sum_err_served, sum_err_base, n]}} on each field's truth."""
    tr = _truths()
    uw = _urma("WIND", "urma_truth_wind.json")
    acc = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0.0, 0, 0]))   # served, base, n, wet hours (pp)
    rx = re.compile(r'"field": ?"(' + "|".join(BASE) + ')"')
    today = datetime.now().strftime("%Y-%m-%d")
    with open(log) as fh:
        for line in fh:
            m = rx.search(line)
            if not m:
                continue
            r = json.loads(line)
            f, lead, vt = r.get("field"), r.get("lead_h"), r.get("valid_time") or ""
            if f not in BASE or lead is None or len(vt) < 13 or vt[:10] >= today:
                continue
            b = next((n for n, lo, hi in BANDS if lo <= lead < hi), None)
            if b is None or (f == "h" and lead < 2) or not issued_after_change(f, lead, r.get("run_time")):
                continue
            ap = r.get("applied_layer")
            sv = r.get(f"forecast_{ap}") if ap else None
            if sv is None:
                sv = r.get("forecast")
            bs = r.get(f"forecast_{BASE[f]}")
            if sv is None or bs is None:
                continue
            hr = _utc_hour(vt)
            if f in ("t", "dp", "cc"):
                y = tr[f].get(hr)
            elif f in ("ws", "wg"):
                y = tr[f].get(hr) if wind_open(r) else None
            elif f == "wd":
                w = uw.get(hr)
                y = tr["wd"].get(hr) if w is not None and w >= WD_OPEN_MPH else None
            elif f in ("pp", "pa"):
                y = tr[f].get(hr)
            elif f == "h":
                y = r.get("observed_stations")
            else:
                y = r.get("observed")
            if y is None:
                continue
            if f == "wd":
                es, eb = _cdiff(sv, y), _cdiff(bs, y)
            elif f == "pp":
                es, eb = ((sv - y) / 100) ** 2, ((bs - y) / 100) ** 2
            else:
                es, eb = abs(sv - y), abs(bs - y)
            a = acc[(f, b)][vt[:10]]
            a[0] += es; a[1] += eb; a[2] += 1; a[3] += (f == "pp" and y >= 50)
    return acc


def rank(acc):
    rows = []
    for (f, b), per in acc.items():
        days = sorted(per)
        if not days:
            continue
        cut = (datetime.strptime(days[-1], "%Y-%m-%d") - timedelta(days=WINDOW_DAYS - 1)).strftime("%Y-%m-%d")
        since = [d for d in days if d >= cut]
        mixed = len(since) < MIN_DAYS or (f == "pp" and sum(per[d][3] for d in since) < MIN_WET_HOURS)   # dry days score ~0 for any forecast
        # day_block_gain wants (base, cand): base = normal source, cand = served -> gain > 0 = served better
        g = day_block_gain({d: (per[d][1], per[d][0], per[d][2]) for d in since}, holdout_only=False)
        if g["days"] == 0:
            continue
        n = g["n"]
        srv = sum(per[d][0] for d in since) / n
        bas = sum(per[d][1] for d in since) / n
        state = ("LOSING" if g["hi"] < 0 else "losing?" if g["gain"] < 0 else
                 "level" if g["lo"] <= 0 else "winning")
        rows.append({"field": f, "band": b, "state": state, "gain": g["gain"], "lo": g["lo"], "hi": g["hi"],
                     "days": g["days"], "wins": g["wins"], "served": round(srv, 4), "base": round(bas, 4),
                     "base_name": BASE_NAME[BASE[f]], "truth": TRUTH_NAME[f], "mixed": mixed, "from": since[0]})
    rows.sort(key=lambda r: (r["mixed"], r["gain"]))   # THIN bands last
    return rows


def _card_rows():
    """10-day card rows (analysis/multiday_score.py, v0.7.203): days 1-9 ahead vs weather.gov. Empty until the log has days."""
    try:
        from analysis.multiday_score import rows as card_rows
        out = []
        for r in card_rows():
            r["state"] = ("LOSING" if r["hi"] < 0 else "losing?" if r["gain"] < 0 else "level" if r["lo"] <= 0 else "winning")
            out.append(r)
        return out
    except Exception as e:  # noqa: BLE001
        print(f"  (card rows unavailable: {e})")
        return []


def lines(rows):
    out = []
    for r in rows:
        tag = " THIN" if r["mixed"] else ""
        out.append(f"{r['state']:<8} {r['field']:>2} {r['band']:>5}  {r['gain']:+6.1f}% [{r['lo']:+.1f}, {r['hi']:+.1f}]"
                   f"  served {r['served']:.3g} vs {r['base_name']} {r['base']:.3g}  ({r['truth']}; {r['wins']}/{r['days']} d from {r['from']}{tag})")
    return out


def main():
    rows = rank(collect()) + _card_rows()
    rows.sort(key=lambda r: (r["mixed"], r["gain"]))
    OUT.write_text(json.dumps({"generated": datetime.now().strftime("%Y-%m-%dT%H:%M"), "rows": rows}, indent=1))
    print("LOSING LIST: served vs the normal source per field x band, since the band's last serve change; worst first")
    for ln in lines(rows):
        print("  " + ln)


if __name__ == "__main__":
    main()
