"""The one-page daily report, analysis/output/TODAY.txt (2027-01-01). Read this; DIGEST.txt is the full file behind it.

Every script still runs. Only four things reach this page:
  0. DISAGREE where our card and weather.gov's published forecast differ enough to notice (analysis/disagreements.py)
  1. LOSING   field x lead bands where what we serve trails the normal source (analysis/losing_list.py)
  2. BROKEN   failed scripts, missing inputs, stale models, served values that got much worse
  3. CHANGES  is each recent serve change beating what it replaced, and is its revert rule due (analysis/change_reads.py)
An alarm is listed only if it touches a number the app shows. Verdicts about layers nobody sees stay in DIGEST.txt.
A check that cannot run says so here: silence must mean healthy, not missing.

    python3 -m analysis.runlog.daily_page
"""
import json
import re
from datetime import date, datetime

from analysis.runlog import build_executive_summary as es

OUTPUT = es.HERE.parent / "output"
NAMES = {"t": "temperature", "dp": "dew point", "h": "humidity", "ws": "wind speed", "wg": "gusts", "wd": "wind direction",
         "pp": "rain chance", "pa": "rain amount", "sr": "sunlight", "cc": "cloud cover", "card_hi": "card high",
         "card_lo": "card low", "card_pop": "card rain chance", "card_gust": "card gusts"}
CC_MIN_HOURS = 25   # one run has 24 cc hours at 0-23h; a single odd run is not an alarm


def _load(name, today):
    """(doc, problem line or None) for a JSON written by this morning's run."""
    try:
        doc = json.loads((OUTPUT / name).read_text())
    except (OSError, ValueError) as e:
        return {}, f"{name} could not be read ({type(e).__name__})"
    built = (doc.get("generated") or doc.get("built") or "")[:10]
    return doc, None if built == today else f"{name} is old (built {built or 'unknown'}), so its section below is too"


def _where(r):
    band = r["band"]
    return f"{NAMES.get(r['field'], r['field'])}, " + (f"day {band[1:]}" if band.startswith("d") else f"{band} h")


def disagree_lines(doc):
    """`doc` empty = the check did not run, which must not read as agreement."""
    if "lines" not in doc:
        return ["  unknown: the comparison did not run"]
    res = [f"  {x}" for x in doc["lines"]] or ["  nothing big enough to notice"]
    if doc.get("settled"):
        res += ["  How the last ones turned out:", *(f"    {x}" for x in doc["settled"])]
    t = doc.get("tally") or {}
    if sum(t.values()):
        res.append(f"  So far: we were closer {t['ours']} times, weather.gov {t['theirs']}" + (f", {t['tie']} ties." if t["tie"] else "."))
    if doc.get("grade_error"):
        res.append(f"  Past ones could not be graded ({doc['grade_error']})")
    return res


def losing_lines(doc, closed):
    rows = doc.get("rows") or []
    solid = [r for r in rows if not r["mixed"]]
    behind = [r for r in solid if r["state"] in ("LOSING", "losing?")]
    out = []
    for r in behind:
        sure = "clearly behind" if r["state"] == "LOSING" else "behind, could be noise"
        done = closed.get((r["field"], r["band"]))
        out.append(f"  {_where(r):28} {-r['gain']:.0f}% worse than {r['base_name']}  ({sure}; ahead {r['wins']} of {r['days']} days)"
                   + (f"  tested {done}" if done else ""))
    if not behind:
        out.append("  none")
    n = {s: sum(r["state"] == s for r in solid) for s in ("winning", "level")}
    out.append(f"  Elsewhere: {n['winning']} clearly ahead, {n['level']} too close to call, {len(rows) - len(solid)} too new to grade.")
    return out


def change_lines(doc):
    order = {"REVERT": 0, "DUE": 1, "behind": 2, "waiting": 3, "ahead": 4, "KEEP": 5}
    truth = {"urma": "NOAA", "stations": "stations", "observed": "logged obs"}
    out = []
    for r in sorted(doc.get("rows") or [], key=lambda r: (order[r["state"]], r["due"])):
        sc = [f"{truth[k]} {v['gain']:+.0f}% ({v['days']} d)" for k, v in r["scores"].items() if v]
        mark = "🔴 " if r["state"] in ("REVERT", "DUE") else "   "
        tail = f"  switch {r['switch']}" if r["state"] == "REVERT" else ""
        out.append(f"{mark}{r['what']:40} {r['text']:22} {', '.join(sc):40} read {r['due'][5:]}{tail}".rstrip())
    return out or ["  none"]


def watch_lines(html, today):
    """Dated watches in model.html that are due and have no row in change_reads (matched by kill switch)."""
    from analysis.change_reads import CHANGES
    switches = {c[-1] for c in CHANGES}
    out = []
    for name, due, note in re.findall(r'^\s*\{ name: "(.*?)", closeDate: "([\d-]+)", note: "(.*?)" \}', html, re.M):
        if due <= today and not any(re.search(rf"\b{s}\b", note) for s in switches):
            out.append(f"🔴 due {due[5:]}: {name}")
    return out


def _shown(line):
    """regression_sentry lines worth a place here: a fire on a field the app shows."""
    m = re.search(r"(\w+)(?: \([^)]*\))?: (SUSTAINED|FRESH) FIRE", line)
    return bool(m and m.group(1) in NAMES)


def broken_lines():
    out = []
    try:
        rows = [x.split("\t") for x in es.STATUS_TSV.read_text().splitlines() if x.strip()]
        out += [f"script failed: {r[0]} (see {es.LOG_DIR.relative_to(es.HERE.parents[1])}/{r[0]}.log)" for r in rows if not r[1].startswith("OK")]
    except OSError:
        out.append("no run status file: did the scripts run?")

    def check(fn, keep=lambda s: True):
        try:
            got = fn()
        except Exception as e:  # noqa: BLE001  a broken check must show, not take the page down
            out.append(f"check could not run: {fn.__name__} ({type(e).__name__}: {e})")
            return
        if got is None and fn is es.regression_sentry:
            out.append("check could not run: regression_sentry (mae_over_time.json missing or unreadable)")
        for s in ([got] if isinstance(got, str) else got or []):
            if keep(s):
                out.append(s.strip())

    check(es.tempest_health_summary)
    check(es.serve_fallback_summary, lambda s: "fell back" not in s)   # one tick at the top of the hour is normal
    check(es.refit_staleness_summary)
    check(es.serve_switch_drift_summary)
    check(es.cc_short_layer_summary, lambda s: "could not read" in s or sum(map(int, re.findall(r" (\d+) h\b", s))) >= CC_MIN_HOURS)
    check(es.regression_sentry, _shown)
    return out


def page(today=None):
    today = today or date.today().isoformat()
    losing, p1 = _load("losing_list.json", today)
    changes, p2 = _load("change_reads.json", today)
    dis, p3 = _load("disagreements.json", today)
    if p3:
        dis = {}
    try:
        ledger = [json.loads(x) for x in (es.HERE / "ship_tests.jsonl").read_text().splitlines() if x.strip()]
        closed = es.losing_ledger_closed(ledger, datetime.fromisoformat(today))
    except (OSError, ValueError):
        closed = {}
    broken = [f"{p}" for p in (p1, p2, p3) if p] + broken_lines()
    try:
        html = (es.HERE.parents[1] / "model.html").read_text()
        due = watch_lines(html, today)
    except OSError as e:
        due = [f"🔴 could not read the watch list ({type(e).__name__})"]
    late = [x.strip() for x in es.roadmap_lines(date.fromisoformat(today)) if "BEHIND" in x or "unreadable" in x]
    out = [f"MYWEATHER TODAY  {today}", "", "WHERE WE DISAGREE WITH WEATHER.GOV (next 7 days)", *disagree_lines(dis),
           "", "WHERE WE TRAIL THE NORMAL SOURCE", *(losing_lines(losing, closed) if losing else ["  unknown"]),
           "", "BROKEN", *([f"🔴 {b}" for b in broken] or ["  nothing"]),
           "", "ARE RECENT CHANGES BEATING WHAT THEY REPLACED?", *(change_lines(changes) if changes else ["  unknown"])]
    if due:
        out += ["", "OTHER CHECKS DUE", *due]
    if late:
        out += ["", "ROADMAP", *late]
    return "\n".join(out + ["", "Everything else: analysis/output/DIGEST.txt"])


def main():
    text = page()
    (OUTPUT / "TODAY.txt").write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
