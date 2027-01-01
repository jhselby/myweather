"""Grade the 10-day card (v0.7.203 log, GCS multiday_log.json) against weather.gov by days ahead.

For each logged run, each card date D at n = D - run date days ahead: the card's high/low, weather.gov's (hourly max 06-17 /
min 18-05), and the five-model candidate, all against URMA (truth_compare._urma_t; same periods). Uses the 07-09 ET run of each
day (one forecast per issue day). Rain: card day/night PoP vs weather.gov PoP vs radar (Brier).
rows() feeds analysis/losing_list.py (fields card_hi / card_lo / card_pop, bands d1..d9; baseline weather.gov).

    PYTHONPATH=. .venv/bin/python -m analysis.multiday_score
"""
import collections
import json
from datetime import date

from analysis._cache import cached_path
from analysis.ship_rule import day_block_gain, verdict
from analysis.truth_compare import _urma, _urma_dir, _urma_t
from weather_collector.processors.multiday import periods

URL = "https://data.wymancove.com/multiday_log.json"
# v0.7.224 (12-21 PM): card highs d2-5 / lows d2-4 = mean(five-model, weather.gov). Grade those cells only on runs issued from
# the first 07-09 ET run after the deploy, so the Losing list scores what is served now.
NWS_MEAN_FROM = "2026-12-22"
NWS_MEAN_CELLS = {("hi", n) for n in (2, 3, 4, 5)} | {("lo", n) for n in (2, 3, 4)}
# v0.7.230: cells added 12-24 late morning, after that day's 07-09 ET run.
NWS_MEAN_FROM_D56 = "2026-12-25"
# v0.7.245 (12-28 mid-morning): new weather.gov weights on days 2-6; graded from the next 07-09 ET run.
OWN_WEIGHT_FROM = "2026-12-29"
# v0.7.248: days 0-1 highs are the 06-17 max (was the calendar day); graded from the first 07-09 ET run after the deploy.
DAY_HIGH_FROM = "2026-12-30"
# v0.7.256: rain chance days 2-6 mixes in the model vote; graded from the first 07-09 ET run after the deploy. Set to that day.
POP_VOTE_FROM = "2027-01-02"
NWS_MEAN_CELLS_D56 = {("hi", 6), ("lo", 5), ("lo", 6)}


def _truth():
    U = _urma_t()
    ut = sorted(U)
    return periods([f"{h}:00" for h in ut], [U[h] for h in ut])


def _radar():
    from analysis.multiday_backtest import radar_periods
    return radar_periods()


def _gust_truth():
    """{ET date: URMA daytime (06-17) peak gust mph}, only days whose daytime wind is mostly from a direction the Cove is open to
    (analysis/_truth.wind_open: URMA overstates the Cove's wind from NE through S)."""
    from datetime import datetime, timezone
    from analysis._truth import SHELTERED_FROM, SHELTERED_TO
    from weather_collector.processors.multiday import ET, day_gusts
    G, D = _urma("GUST", "urma_truth_gust.json"), _urma_dir()
    times, vals, sheltered = [], [], collections.defaultdict(list)
    for h in sorted(G):
        lt = datetime.strptime(h, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).astimezone(ET)
        times.append(lt.strftime("%Y-%m-%dT%H:%M")); vals.append(G[h])
        if 6 <= lt.hour <= 17 and h in D:
            sheltered[lt.date().isoformat()].append(SHELTERED_FROM <= D[h] % 360 < SHELTERED_TO)
    return {d: v for d, v in day_gusts(times, vals).items() if sheltered[d] and sum(sheltered[d]) * 2 < len(sheltered[d])}


def per_day():
    """{(kind, n): {valid day: (sum base err, sum card err, n)}} with kind hi/lo/gust (MAE) or pop (Brier); base = weather.gov."""
    doc = json.load(open(cached_path(URL, max_age_hours=6)))
    T, R, G = _truth(), _radar(), _gust_truth()
    out = collections.defaultdict(dict)
    seen = set()
    for e in doc.get("entries", []):
        run = e.get("run", "")
        if not ("07" <= run[11:13] <= "09") or run[:10] in seen:
            continue
        seen.add(run[:10])
        r0 = date.fromisoformat(run[:10])
        for d, c in (e.get("card") or {}).items():
            n = (date.fromisoformat(d) - r0).days
            w = (e.get("nws") or {}).get(d) or {}
            for kind in ("hi", "lo"):
                y = T.get((d, kind))
                if y is None or c.get(kind) is None or w.get(kind) is None:
                    continue
                if kind == "hi" and n <= 1 and run[:10] < DAY_HIGH_FROM:
                    continue
                if 2 <= n <= 6 and run[:10] < OWN_WEIGHT_FROM:
                    continue
                if (kind, n) in NWS_MEAN_CELLS and run[:10] < NWS_MEAN_FROM:
                    continue
                if (kind, n) in NWS_MEAN_CELLS_D56 and run[:10] < NWS_MEAN_FROM_D56:
                    continue
                out[(kind, n)][d] = (abs(w[kind] - y), abs(c[kind] - y), 1)
            if G.get(d) is not None and c.get("gust") is not None and w.get("gust") is not None:
                out[("gust", n)][d] = (abs(w["gust"] - G[d]), abs(c["gust"] - G[d]), 1)
            for pk, wk, rk in (("pop_day", "day", "day"), ("pop_night", "night", "night")):
                y = R.get((d, rk))
                if y is None or c.get(pk) is None or w.get(wk) is None or (2 <= n <= 6 and run[:10] < POP_VOTE_FROM):
                    continue
                a = out[("pop", n)].setdefault(d, [0.0, 0.0, 0])
                a[0] += ((w[wk] - y) / 100) ** 2; a[1] += ((c[pk] - y) / 100) ** 2; a[2] += 1
    return {k: {d: tuple(v) for d, v in pd.items()} for k, pd in out.items()}


def rows():
    """Losing-list rows: gain of the card over weather.gov per (kind, days ahead)."""
    from analysis.ship_rule import last_change_day
    res = []
    for (kind, n), pd in sorted(per_day().items(), key=lambda kv: (kv[0][0], kv[0][1])):
        # 12-19: days 0-1 of hi/lo read the served hourly t, so grade them only after t's last serve change. 12-14..12-16 ran the
        # t_urmab 2-5h serve (reverted v0.7.215); card_hi d0 read -65% [-241,-22] on those days alone and +/-0 after.
        if kind in ("hi", "lo") and n <= 1:
            d0 = last_change_day("t")
            pd = {d: v for d, v in pd.items() if d >= d0}
        g = day_block_gain(pd, holdout_only=False)
        if not g["days"]:
            continue
        nn = sum(v[2] for v in pd.values())
        res.append({"field": f"card_{kind}", "band": f"d{n}", "gain": g["gain"], "lo": g["lo"], "hi": g["hi"],
                    "days": g["days"], "wins": g["wins"], "served": round(sum(v[1] for v in pd.values()) / nn, 4),
                    "base": round(sum(v[0] for v in pd.values()) / nn, 4), "base_name": "weather.gov",
                    "truth": {"pop": "radar, Brier", "gust": "URMA open days"}.get(kind, "URMA"), "mixed": g["days"] < 5, "from": min(pd)})
    return res


def main():
    for r in rows():
        print(f"{r['field']:>8} {r['band']:>3}: card {r['served']:.3g} vs weather.gov {r['base']:.3g}  "
              f"gain {r['gain']:+.1f}% [{r['lo']:+.1f}, {r['hi']:+.1f}] {r['wins']}/{r['days']} d{'  THIN' if r['mixed'] else ''}")


if __name__ == "__main__":
    main()
