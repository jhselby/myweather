"""Where does our card noticeably disagree with what weather.gov is telling people right now? (2027-01-01, Joe's request.)

Looks FORWARD: our live card (forecast_text) vs the forecast weather.gov publishes for the Cove's grid cell, next 7 days.
Theirs is the published period forecast (high, low, rain chance), not the max/min of their hourly grid: on 01-01 the page said
41 for Saturday while the hourly max was 37. Gusts are the exception (peak of their hourly gusts; the page only mentions some);
ours are the served hourly gusts to 48 h, then the card's logged daytime gusts (no nights).
A gap is listed when it reaches CUTS. Same kind + same direction is one line. NEW = not flagged yesterday morning.

Every comparison is kept in runlog/disagreements.jsonl (one line per day, a rerun replaces it), so flagged gaps can be graded
once the day has happened: high = URMA max 07-19 ET, low = URMA min 18-08 ET, rain = radar day/night, gusts = URMA daytime on
days the Cove is open to the wind. One grade per date and kind, from the last morning that flagged it.

    python3 -m analysis.disagreements
"""
import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from analysis._output import out

LOG = Path(__file__).resolve().parent / "runlog" / "disagreements.jsonl"
LIVE_URL = "https://data.wymancove.com/weather_data.json"
CARD_LOG_URL = "https://data.wymancove.com/multiday_log.json"
PAGE_URL = "https://api.weather.gov/gridpoints/BOX/76,97/forecast"
CUTS = {"high": 4, "low": 4, "rain_day": 25, "rain_night": 25, "gust_day": 8, "gust_night": 8}
GUST_FLOOR = 20        # a gust gap matters only if somebody is forecasting at least this
MAX_LIVE_AGE_H = 2
MAX_PAGE_AGE_H = 24
LABEL = {"high": "High", "low": "Low", "rain_day": "Rain chance, day", "rain_night": "Rain chance, night",
         "gust_day": "Peak gust, day", "gust_night": "Peak gust, night"}
PLURAL = {"high": "Highs", "low": "Lows"}
UNIT = {"high": "°", "low": "°", "rain_day": "%", "rain_night": "%", "gust_day": " mph", "gust_night": " mph"}


def _half_days(times_et, vals):
    """{(date, 'day'|'night'): max} for 06-17 and 18-05 ET; needs >= 10 of the 12 hours."""
    b = defaultdict(list)
    for t, v in zip(times_et or [], vals or []):
        if v is None:
            continue
        d, h = t[:10], int(t[11:13])
        if 6 <= h < 18:
            b[(d, "day")].append(v)
        else:
            b[(d if h >= 18 else (date.fromisoformat(d) - timedelta(days=1)).isoformat(), "night")].append(v)
    return {k: max(v) for k, v in b.items() if len(v) >= 10}


def compare(live, page, card=None):
    """[{date, kind, ours, theirs}] for every period both forecasts cover. `card` = the newest multiday_log card: the daytime
    gusts served past 48 h. live["hourly_7day"] is the raw GFS the card replaces (01-01: 28 mph raw, 8 served): never use it."""
    from weather_collector.processors.multiday import _nws_periods
    ours, theirs = {}, {}
    for p in live.get("forecast_text") or []:
        if p.get("is_simple_daily") or not p.get("date"):
            continue
        day = bool(p.get("is_daytime"))
        ours[(p["date"], "high" if day else "low")] = p.get("temperature")
        ours[(p["date"], "rain_day" if day else "rain_night")] = p.get("precip_probability")
    for p in page["properties"]["periods"]:
        d, day = p["startTime"][:10], p["isDaytime"]
        if not day and int(p["startTime"][11:13]) < 6:      # issued after midnight: this is still last night
            continue
        theirs[(d, "high" if day else "low")] = p.get("temperature")
        theirs[(d, "rain_day" if day else "rain_night")] = (p.get("probabilityOfPrecipitation") or {}).get("value")
    ours.update({(d, "gust_day"): round(c["gust"]) for d, c in (card or {}).items() if c.get("gust") is not None})
    hrs = live.get("hourly") or {}
    for (d, half), v in _half_days(hrs.get("times"), hrs.get("wind_gusts")).items():
        ours[(d, f"gust_{half}")] = round(v)
    for (d, half), v in _nws_periods(live.get("nws_gridpoints"), "windGust", "pop").items():
        theirs[(d, f"gust_{half}")] = round(v * 0.621371)
    return [{"date": d, "kind": k, "ours": ours[(d, k)], "theirs": theirs[(d, k)]}
            for d, k in sorted(ours) if ours[(d, k)] is not None and theirs.get((d, k)) is not None]


def flagged(i):
    if i["kind"].startswith("gust") and max(i["ours"], i["theirs"]) < GUST_FLOOR:
        return False
    return abs(i["ours"] - i["theirs"]) >= CUTS[i["kind"]]


def _key(i):
    return i["date"], i["kind"], i["ours"] > i["theirs"]


def _day(d):
    x = date.fromisoformat(d)
    return f"{x:%a} {x.month}/{x.day}"


def lines(items, before):
    """One line per kind and direction; lines with something new first. `before` = yesterday morning's items."""
    old = {_key(i) for i in before or [] if flagged(i)}
    groups = defaultdict(list)
    for i in items:
        if flagged(i):
            groups[(i["kind"], i["ours"] > i["theirs"])].append(i)
    res = []
    for (kind, _), g in groups.items():
        new = before is not None and any(_key(i) not in old for i in g)
        u = UNIT[kind]
        name = PLURAL.get(kind, LABEL[kind]) if len(g) > 1 else LABEL[kind]
        gap = max(abs(i["ours"] - i["theirs"]) / CUTS[kind] for i in g)
        res.append((not new, -gap, f"{name}: " + "; ".join(
            f"{_day(i['date'])} ours {i['ours']:.0f}{u}, theirs {i['theirs']:.0f}{u}" for i in g) + ("  NEW" if new else "")))
    return [t for _, _, t in sorted(res)]


def truth():
    """{(date, kind): what happened}."""
    from analysis.multiday_score import _gust_truth, _radar
    from analysis.truth_compare import _urma_t
    from weather_collector.processors.multiday import ET
    b = defaultdict(list)
    for h, v in _urma_t().items():
        lt = datetime.strptime(h, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).astimezone(ET)
        d = lt.date()
        if 7 <= lt.hour <= 19:
            b[(d.isoformat(), "high")].append(v)
        if lt.hour >= 18:
            b[(d.isoformat(), "low")].append(v)
        elif lt.hour <= 8:
            b[((d - timedelta(days=1)).isoformat(), "low")].append(v)
    res = {k: (max if k[1] == "high" else min)(v) for k, v in b.items() if len(v) >= (12 if k[1] == "high" else 14)}
    res.update({(d, f"rain_{half}"): v for (d, half), v in _radar().items()})
    res.update({(d, "gust_day"): v for d, v in _gust_truth().items()})
    return res


def graded(history, T, today):
    """Flagged gaps whose day is over: [{date, kind, ours, theirs, actual, closer}], one per date and kind."""
    last = {}
    for rec in sorted(history, key=lambda r: r["day"]):
        for i in rec["items"]:
            if flagged(i) and i["date"] < today and (i["date"], i["kind"]) in T:
                last[(i["date"], i["kind"])] = i
    res = []
    for k, i in sorted(last.items()):
        a, b = abs(i["ours"] - T[k]), abs(i["theirs"] - T[k])
        res.append({**i, "actual": round(T[k], 1), "closer": "tie" if abs(a - b) < 0.05 else "ours" if a < b else "theirs"})
    return res


def graded_lines(g, today):
    recent = {(date.fromisoformat(today) - timedelta(days=n)).isoformat() for n in (1, 2)}
    res = []
    for i in g:
        if i["date"] not in recent:
            continue
        u = UNIT[i["kind"]]
        was = ("wet" if i["actual"] else "dry") if i["kind"].startswith("rain") else f"{i['actual']:.0f}{u}"
        who = {"ours": "we were closer", "theirs": "weather.gov was closer", "tie": "a tie"}[i["closer"]]
        res.append(f"{LABEL[i['kind']]} {_day(i['date'])}: ours {i['ours']:.0f}{u}, theirs {i['theirs']:.0f}{u}, it was {was}: {who}")
    return res


def _age_h(iso):
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds() / 3600


def main():
    import requests
    from weather_collector.fetchers.nws import HEADERS
    from weather_collector.processors.multiday import ET
    docs = []
    for url in (LIVE_URL, PAGE_URL, CARD_LOG_URL):
        r = requests.get(url, headers=HEADERS, timeout=60)
        r.raise_for_status()
        docs.append(r.json())
    live, page, card_log = docs
    card = card_log["entries"][-1]
    if _age_h(live["generated_at"]) > MAX_LIVE_AGE_H:
        raise SystemExit(f"our live file is old: {live['generated_at']}")
    if _age_h(page["properties"]["updateTime"]) > MAX_PAGE_AGE_H:
        raise SystemExit(f"weather.gov's forecast is old: {page['properties']['updateTime']}")
    now = datetime.now(ET)
    if (now.replace(tzinfo=None) - datetime.fromisoformat(card["run"])).total_seconds() / 3600 > MAX_LIVE_AGE_H:
        raise SystemExit(f"our card log is old: {card['run']}")
    today = now.date()
    items = compare(live, page, card["card"])
    if not any(i["kind"] == "high" for i in items) or not any(i["kind"] == "low" for i in items):
        raise SystemExit(f"nothing to compare ({len(items)} items): has one of the two formats changed?")
    history = [json.loads(x) for x in LOG.read_text().splitlines() if x.strip()] if LOG.exists() else []
    history = [r for r in history if r["day"] != today.isoformat()]
    before = next((r["items"] for r in history if r["day"] == (today - timedelta(days=1)).isoformat()), None)
    history.append({"day": today.isoformat(), "items": items})
    LOG.write_text("".join(json.dumps(r) + "\n" for r in history))
    doc = {"generated": datetime.now(ET).isoformat(timespec="minutes"), "compared": len(items), "lines": lines(items, before)}
    try:
        g = graded(history, truth(), today.isoformat())
        doc["settled"] = graded_lines(g, today.isoformat())
        doc["tally"] = {k: sum(i["closer"] == k for i in g) for k in ("ours", "theirs", "tie")}
    except Exception as e:  # noqa: BLE001  the forward check still stands; the page says grading failed
        doc["grade_error"] = f"{type(e).__name__}: {e}"
    with open(out("disagreements.json"), "w") as f:
        json.dump(doc, f, indent=1, ensure_ascii=False)
    print("\n".join(doc["lines"] or ["no noticeable disagreement with weather.gov"]))
    print("settled:", doc.get("settled"), doc.get("tally"), doc.get("grade_error", ""))


if __name__ == "__main__":
    main()
