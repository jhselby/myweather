"""Multi-day highs/lows for the 10-day card (v0.7.203) + a daily log of the card.

Days 2-6 of the card showed weather.gov's hourly temperature (max 06-17 ET = high, min 18-05 ET = low; forecast_text.py).
analysis/multiday_backtest.py (Sep-Dec, URMA truth, walk-forward trailing-bias): the mean of five debiased models (ECMWF IFS,
GFS, NBM, GEM, ICON via Open-Meteo) beats raw NBM on highs at days 1-5 (+16..23%) and lows at days 1-4 (+24..42%), and at
day 1, where real weather.gov is in the pair log, beats weather.gov by +32.6% (highs) and +55.3% (lows). Days 6+ show no gain.
So the card serves the debiased mean for highs on days 2-5 and lows on days 2-4 (today and tomorrow keep our corrected hourly).
Biases: runtime table multiday_bias_curated.json (analysis/multiday_bias_fit.py, cloud refitter daily).
Kill switch: {"serve_multiday": false} in urma_blend_serve.json. v0.7.224: those cells are averaged with weather.gov
(mean_with_nws, kill switch serve_card_nws_mean). v0.7.245: weather.gov weight cut to 1/4 for highs and 0 for lows (NWS_WEIGHT,
switch serve_card_own_weight), bias window 30 days for every lead.

The card is logged hourly to GCS multiday_log.json (served, weather.gov, candidate, each model) so days 2-9 can be graded
against real weather.gov, which is not archived anywhere else.
"""
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
LAT, LON = 42.5014, -70.8750
MODELS = ("ecmwf_ifs025", "gfs_seamless", "ncep_nbm_conus", "gem_seamless", "icon_seamless")
LEADS = range(1, 8)
# v0.7.230 (12-24): days 5-6 added. 0.5 five-model + 0.5 NBM (weather.gov proxy) vs NBM on URMA, 50 holdout days: lows d5 +14.2%
# [+4.2, +23.0], lows d6 +10.1 [-0.4, +19.1], highs d6 +5.3 [-1.7, +12.2] (tier 2). Revert read ~01-07 on the live card log.
SERVE_HI_DAYS = (2, 3, 4, 5, 6)
SERVE_LO_DAYS = (2, 3, 4, 5, 6)
SERVE_NBM_DAYS = (7, 8, 9)   # v0.7.204: raw NBM high/low (the card used raw ECMWF daily here)
# v0.7.245 (12-28): weather.gov's share of days 2-6. Lows: five-model alone vs the half-and-half mean +30.5% [+10.8,+42.9] 10/12 d on the live
# log (weather.gov lows MAE 4.3 F vs 1.8), +12.1% [+4.2,+19.1] on 52 backtest days. Highs: 1/4 share +9.1% [-2.9,+18.7] live, +7.9% [+4.9,+11.1]
# on 53 backtest days (NBM standing in for weather.gov). Ledger card_own_weight_12_28.
NWS_WEIGHT = {"hi": 0.25, "lo": 0.0}
MIN_MODELS = 3
# v0.7.256 (01-01): card rain chance days 2-6 = mean(GFS-seamless PoP, share of these four models with rain in the period). NBM is left
# out: it already is the PoP. Radar Brier vs the card, nothing fitted: d2-7 +6.3% [-0.4, +13.7] on 59 holdout days (23 wet), +7.9%
# [+3.1, +12.9] on all 121 (ship_rule tier 2, ledger card_pop_model_vote_01_01). Against weather.gov: not shown yet (16 logged days).
RAIN_VOTERS = ("ecmwf_ifs025", "gfs_seamless", "gem_seamless", "icon_seamless")
RAIN_VOTE_DAYS = (2, 3, 4, 5, 6)
WET_IN = 0.25 / 25.4   # the radar truth's own wet hour
TABLE = "multiday_bias_curated.json"
TABLE_PATH = Path(__file__).resolve().parent.parent / "data" / TABLE
LOG_PATH = "multiday_log.json"
LOG_KEEP_DAYS = 400


def periods(times_utc, vals):
    """{(ET date, 'hi'|'lo'): F}: hi = max 06-17 ET on D, lo = min 18 ET D .. 05 ET D+1; needs >= 10 of the 12 hours."""
    buckets = defaultdict(list)
    for t, v in zip(times_utc, vals):
        if v is None:
            continue
        lt = datetime.strptime(t[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).astimezone(ET)
        if 6 <= lt.hour < 18:
            buckets[(lt.date().isoformat(), "hi")].append(float(v))
        elif lt.hour >= 18:
            buckets[(lt.date().isoformat(), "lo")].append(float(v))
        else:
            buckets[((lt.date() - timedelta(days=1)).isoformat(), "lo")].append(float(v))
    return {k: (max(v) if k[1] == "hi" else min(v)) for k, v in buckets.items() if len(v) >= 10}


def validate_table(doc):
    try:
        bias = doc["bias"]
    except (KeyError, TypeError):
        return "missing bias"
    if not isinstance(bias, dict) or len(bias) < MIN_MODELS:
        return f"fewer than {MIN_MODELS} models"
    for m, by_n in bias.items():
        for n, e in (by_n or {}).items():
            for kind in ("hi", "lo"):
                v = (e or {}).get(kind)
                if v is not None and not (isinstance(v, (int, float)) and -15 <= v <= 15):
                    return f"{m} d{n} {kind}: bias out of range"
    return None


def fetch_models():
    """{model: {(date, kind): F}} from one Open-Meteo multi-model call (hourly 2 m temperature, 9 days). None on failure."""
    from ..fetchers.open_meteo import _om_get
    from ..config import OM_UNITS
    params = {"latitude": LAT, "longitude": LON, "hourly": "temperature_2m,wind_gusts_10m,precipitation", "models": ",".join(MODELS),
              "forecast_days": 11, "past_days": 0, **OM_UNITS, "timezone": "GMT"}
    global _RAIN_VOTE
    _RAIN_VOTE = {}   # never reuse an earlier run's vote after a failed fetch
    data, _meta = _om_get(params, "multi-model 9-day t")
    h = (data or {}).get("hourly") or {}
    times = h.get("time") or []
    out = {}
    for m in MODELS:
        vals = h.get(f"temperature_2m_{m}")
        if vals:
            out[m] = periods(times, vals)
    # v0.7.207: NBM hourly gusts (UTC hour -> mph) for the card's days 2-6 wind labels (see finalize).
    g = h.get("wind_gusts_10m_ncep_nbm_conus") or []
    global _NBM_GUSTS
    _NBM_GUSTS = {t[:13]: float(v) for t, v in zip(times, g) if v is not None}
    _RAIN_VOTE = rain_vote(times, {k: h.get(f"precipitation_{k}") for k in RAIN_VOTERS})
    return out or None


_NBM_GUSTS = {}
_RAIN_VOTE = {}


def rain_vote(times_utc, precip_in):
    """{'YYYY-MM-DD|day' or '|night': share of RAIN_VOTERS with any hour >= WET_IN inch in the 12 h period}; day 06-17 ET, night
    18-05. A model counts only with >= 10 of the 12 hours; fewer than MIN_MODELS voters = no entry (the card keeps its own PoP)."""
    votes = defaultdict(list)
    for vals in precip_in.values():
        buckets = defaultdict(list)
        for t, v in zip(times_utc, vals or []):
            if v is None:
                continue
            lt = datetime.strptime(t[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).astimezone(ET)
            d = lt.date() - timedelta(days=1) if lt.hour < 6 else lt.date()
            buckets[f"{d.isoformat()}|{'day' if 6 <= lt.hour < 18 else 'night'}"].append(v >= WET_IN)
        for k, b in buckets.items():
            if len(b) >= 10:
                votes[k].append(any(b))
    return {k: round(sum(v) / len(v), 3) for k, v in votes.items() if len(v) >= MIN_MODELS}


def _table():
    try:
        from .. import runtime_tables
        return runtime_tables.get(TABLE, TABLE_PATH, validate_table)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  multiday: bias table unreadable ({e})")
        return None


def candidate(fc, table, today):
    """{date: {'hi': F, 'lo': F, 'n_hi': k, 'n_lo': k, 'ahead': n}} = mean of debiased models, days 1-7 ahead."""
    bias = (table or {}).get("bias") or {}
    out = {}
    for n in LEADS:
        d = (today + timedelta(days=n)).isoformat()
        for kind in ("hi", "lo"):
            vals = []
            for m, per in fc.items():
                b = ((bias.get(m) or {}).get(str(n)) or {}).get(kind)
                v = per.get((d, kind))
                if v is not None and b is not None:
                    vals.append(v - b)
            if len(vals) >= MIN_MODELS:
                e = out.setdefault(d, {"ahead": n})
                e[kind] = round(sum(vals) / len(vals), 1)
                e[f"n_{kind}"] = len(vals)
    return out


def _serve_flag(key):
    try:
        from .. import runtime_tables
        from .urma_blend_shadow import SERVE_PATH, SERVE_TABLE, _valid_serve
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception:  # noqa: BLE001
        return False
    return bool(doc and doc.get(key) is True)


def serving():
    try:
        from .. import runtime_tables
        from .urma_blend_shadow import SERVE_PATH, SERVE_TABLE, _valid_serve
        doc = runtime_tables.get(SERVE_TABLE, SERVE_PATH, _valid_serve)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  multiday: serve switch unreadable ({e}); not serving")
        return False
    return bool(doc and doc.get("serve_multiday") is True)


def overnight_lows(weather_data, now=None):
    """{'tonight_low': F, 'tomorrow_night_low': F} from corrected hourly temps (18 ET .. 05 ET next day) plus, for tonight,
    observed temps since 18 ET. v0.7.205: the card and the briefing used the calendar-day minimum as "Tonight", which is
    usually this morning's low (12-13: showed 30 for a night forecast at 43, weather.gov 44)."""
    now = now or datetime.now(ET)
    hrs = weather_data.get("hourly") or {}
    out = {}
    for key, d0 in (("tonight_low", now.date()), ("tomorrow_night_low", now.date() + timedelta(days=1))):
        lo_t = f"{d0.isoformat()}T18:00"
        hi_t = f"{(d0 + timedelta(days=1)).isoformat()}T06:00"
        vals = [v for t, v in zip(hrs.get("times") or [], hrs.get("corrected_temperature") or [])
                if v is not None and lo_t <= t[:16] < hi_t]
        if key == "tonight_low":
            vals += [e["temp"] for e in ((weather_data.get("obs_temp_log") or {}).get("entries") or [])
                     if e.get("temp") is not None and lo_t <= (e.get("time") or "")[:16] < hi_t]
        if vals:
            out[key] = round(min(vals), 1)
    return out


def stamp(weather_data):
    """Compute the candidate, store it in derived['multiday'] (all days, for the log) and derived['multiday_serve']
    (the days/kinds the card uses when serving). Best effort: any failure leaves the card on weather.gov."""
    try:
        today = datetime.now(ET).date()
        fc = fetch_models()
        if not fc:
            return
        cand = candidate(fc, _table(), today)
        derived = weather_data.setdefault("derived", {})
        derived["multiday"] = cand
        derived["card_rain_vote"] = dict(_RAIN_VOTE)
        derived["card_rain_vote_serve"] = bool(_RAIN_VOTE) and _serve_flag("serve_card_pop_vote")
        derived["multiday_models"] = {m: {f"{d}|{k}": round(v, 1) for (d, k), v in per.items()} for m, per in fc.items()}
        if serving():
            serve = {}

            for d, e in cand.items():
                s = {}
                if e["ahead"] in SERVE_HI_DAYS and "hi" in e:
                    s["hi"] = e["hi"]
                if e["ahead"] in SERVE_LO_DAYS and "lo" in e:
                    s["lo"] = e["lo"]
                if s:
                    serve[d] = s
            nbm = fc.get("ncep_nbm_conus") or {}
            for n in SERVE_NBM_DAYS:
                d = (today + timedelta(days=n)).isoformat()
                s_ = {k: round(nbm[(d, k)], 1) for k in ("hi", "lo") if (d, k) in nbm}
                if s_:
                    serve[d] = s_
            derived["multiday_serve"] = serve
        else:
            derived.pop("multiday_serve", None)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  multiday stamp failed ({e})")


def mean_with_nws(serve, nws_t, today):
    """v0.7.224 (days 5-6 lows, day 6 highs added v0.7.230): card highs / lows days 2-6 = mean(five-model debiased, weather.gov), in place. Live card log 12-13..12-20
    (URMA, all runs, 3-6 valid days): highs d2-5 mean vs five-model +26.2% [-7.6, +50.3] (d2 +38.1% [+16.7, +57.1]), vs weather.gov
    +12.0%; lows d2-4 mean vs weather.gov +46.0% [+42.2, +58.4], vs five-model +11.7%. The five-model serve was shipped on a
    backtest against NBM (weather.gov is not archived). Kill switch serve_card_nws_mean; the log keeps both inputs."""
    from datetime import date
    weight = NWS_WEIGHT if _serve_flag("serve_card_own_weight") else {"hi": 0.5, "lo": 0.5}
    for d, s in serve.items():
        try:
            ahead = (date.fromisoformat(d) - today).days
        except ValueError:
            continue
        for k, days in (("hi", SERVE_HI_DAYS), ("lo", SERVE_LO_DAYS)):
            if ahead in days and s.get(k) is not None and nws_t.get((d, k)) is not None:
                s[k] = round((1 - weight[k]) * s[k] + weight[k] * nws_t[(d, k)], 1)


def finalize(weather_data, hourly_7day, nws_gridpoints):
    """v0.7.205: run AFTER the forecast snapshot write-back (collector.main), so the card's today/tomorrow numbers come from
    the FINAL served hourly temperatures. Before, compute_daily_extremes and the card ran inside build_weather_data, before
    the t_urmab write-back, so since v0.7.114 the card's today/tomorrow highs and lows used the replaced (t_pre_urmab) hourly.
    Recomputes derived today/tomorrow high/low, the overnight lows, tomorrow night's blended low, regenerates the card and
    logs it."""
    from .daily_extremes import day_high
    from .forecast_text import generate_forecast_text
    derived = weather_data.setdefault("derived", {})
    now = datetime.now(ET)
    hrs = weather_data.get("hourly") or {}
    times, temps = hrs.get("times") or [], hrs.get("corrected_temperature") or []
    today, tom = now.strftime("%Y-%m-%d"), (now + timedelta(days=1)).strftime("%Y-%m-%d")
    cur_h = now.strftime("%Y-%m-%dT%H:00")
    entries = (weather_data.get("obs_temp_log") or {}).get("entries") or []
    obs_today = [e["temp"] for e in entries
                 if e.get("temp") is not None and (e.get("time") or "").startswith(today)]
    fc_today = [v for t, v in zip(times, temps) if v is not None and t.startswith(today) and t[:16] >= cur_h]
    fc_tom = [v for t, v in zip(times, temps) if v is not None and t.startswith(tom)]
    if obs_today + fc_today:
        derived["today_high"] = day_high(today, entries, times, temps, cur_h)
        derived["today_low"] = round(min(obs_today + fc_today), 1)
    if fc_tom:
        derived["tomorrow_high"] = day_high(tom, [], times, temps, cur_h)
        derived["tomorrow_low"] = round(min(fc_tom), 1)
    derived.update(overnight_lows(weather_data, now))
    # v0.7.204: tomorrow night's low = mean(our overnight low, five-model debiased low); +18.2% [+5.9, +29.9] vs our own
    # overnight low on URMA since 11-20 (16/22 d, halves +7.3/+26.9).
    cand = derived.get("multiday") or {}
    serve = derived.get("multiday_serve")
    if serve is not None and derived.get("tomorrow_night_low") is not None and "lo" in cand.get(tom, {}):
        serve[tom] = {"lo": round((derived["tomorrow_night_low"] + cand[tom]["lo"]) / 2, 1)}
    if serve and nws_gridpoints and _serve_flag("serve_card_nws_mean"):
        mean_with_nws(serve, _nws_periods(nws_gridpoints, "temperature", "temp"), now.date())
    # v0.7.207: the card's days 2-6 wind labels read the GFS-seamless hourly gusts, which run 2-4 mph high on the daytime peak
    # (URMA, Sep-Dec: NBM beats GFS +27.6% d2, +9.2 d3, +18.5 d4, +18.9 d5, +33.6 d6; NBM is the normal source for gusts).
    # Replace those gusts with NBM's (hours past the 48 h corrected forecast only). Kill switch serve_card_nbm_gust.
    if hourly_7day and "hourly" in hourly_7day and _NBM_GUSTS and _serve_flag("serve_card_nbm_gust"):
        h7 = hourly_7day["hourly"]
        gusts = list(h7.get("wind_gusts") or [])
        for i, t in enumerate(h7.get("times") or []):
            try:
                ku = datetime.strptime(t[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=ET).astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
            except ValueError:
                continue
            if i < len(gusts) and ku in _NBM_GUSTS:
                gusts[i] = _NBM_GUSTS[ku]
        h7["wind_gusts"] = gusts
    if hourly_7day and "hourly" in hourly_7day and weather_data.get("daily"):
        _hyp_bias = (weather_data.get("hyperlocal") or {}).get("weighted_bias", 0) or 0
        ft = generate_forecast_text({"hrrr": hrs, "gfs": hourly_7day["hourly"]}, weather_data["daily"], nws_gridpoints,
                                    temp_bias=_hyp_bias, derived=derived, alerts=weather_data.get("alerts"))
        if ft:
            weather_data["forecast_text"] = ft
    log_card(weather_data, nws_gridpoints, hourly_7day)


def day_gusts(times_et, gusts):
    """{ET date: max gust mph over 06-17}; needs >= 10 of the 12 hours."""
    buckets = defaultdict(list)
    for t, v in zip(times_et or [], gusts or []):
        if v is not None and "06" <= t[11:13] <= "17":
            buckets[t[:10]].append(v)
    return {d: round(max(v), 1) for d, v in buckets.items() if len(v) >= 10}


def mix_rain_chance(probs, vote):
    """Hourly PoPs (%) moved so their max is the mean of that max and the model vote (0-1). Scales, so the timing of the rain is
    kept; a flat period when the PoP is under 5%, where there is no timing to keep."""
    known = [p for p in probs if p is not None]
    if not known or vote is None:
        return probs
    top = max(known)
    target = (top + 100 * vote) / 2
    if top < 5:
        return [None if p is None else target for p in probs]
    return [None if p is None else p * target / top for p in probs]


def _nws_periods(nws_gridpoints, key, agg):
    """weather.gov gridpoint property -> {(date, 'hi'|'lo' or 'day'|'night'): value}, hourly-expanded. Temperature in F."""
    prop = (nws_gridpoints or {}).get(key) or {}
    import re
    hours_t, hours_v = [], []
    for e in prop.get("values") or []:
        vt, v = e.get("validTime") or "", e.get("value")
        if v is None or "/" not in vt:
            continue
        start, dur = vt.split("/")
        t0 = datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(timezone.utc)
        m = re.match(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?)?", dur)
        n_h = (int(m.group(1) or 0) * 24 + int(m.group(2) or 0)) if m else 1
        for i in range(max(n_h, 1)):
            hours_t.append((t0 + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M"))
            hours_v.append(v * 9 / 5 + 32 if key == "temperature" else v)
    if agg == "temp":
        return periods(hours_t, hours_v)
    buckets = defaultdict(list)
    for t, v in zip(hours_t, hours_v):
        lt = datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).astimezone(ET)
        if 6 <= lt.hour < 18:
            buckets[(lt.date().isoformat(), "day")].append(v)
        else:
            d = lt.date() if lt.hour >= 18 else lt.date() - timedelta(days=1)
            buckets[(d.isoformat(), "night")].append(v)
    return {k: max(v) for k, v in buckets.items() if len(v) >= 10}


def _icon(text):
    """Same order as js/forecast.js: thunder > snow > rain > fog > overcast/mostly cloudy > partly cloudy > sunny."""
    for word, icon in (("thunder", "thunder"), ("snow", "snow"), ("rain", "rain"), ("fog", "fog"),
                       ("overcast", "cloudy"), ("mostly cloudy", "cloudy"), ("partly cloudy", "partly")):
        if word in text:
            return icon
    return "sunny"


def log_card(weather_data, nws_gridpoints, hourly_7day=None):
    """Once per hour (the run in minutes 00-09), append the card to GCS multiday_log.json. Best effort."""
    try:
        now = datetime.now(ET)
        if now.minute >= 10:
            return
        from ..gcs_io import load_json, upload_json
        derived = weather_data.get("derived") or {}
        card = {}
        ft = weather_data.get("forecast_text") or []
        for p in ft:
            d = p.get("date")
            if not d:
                continue
            e = card.setdefault(d, {})
            if p.get("is_simple_daily"):
                e["hi"] = p.get("temperature")
                e["lo"] = p.get("low_temp")
                e["pop_day"] = p.get("precip_probability")
            elif p.get("is_daytime"):
                e["hi"] = p.get("temperature")
                e["pop_day"] = p.get("precip_probability")
                e["pop_day_own"] = p.get("precip_probability_own")
            else:
                e["lo"] = p.get("temperature")
                e["pop_night"] = p.get("precip_probability")
                e["pop_night_own"] = p.get("precip_probability_own")
        for p in ft:   # the icon the 10-day card shows (js/forecast.js emoji rules, same text), per date
            d = p.get("date")
            if d:
                txt = " ".join(str(x.get("text") or "") for x in ft if x.get("date") == d).lower()
                card[d]["icon"] = _icon(txt)
        # Right Now "rain chance today" is daily.precipitation_probability_max[0] (Open-Meteo ECMWF daily, whole calendar day);
        # log it next to the max of our served hourly pp over the rest of today so the two can be graded on radar.
        hrs = weather_data.get("hourly") or {}
        today = now.strftime("%Y-%m-%d")
        srv_pp = [v for t, v in zip(hrs.get("times") or [], hrs.get("precipitation_probability") or [])
                  if v is not None and t[:10] == today and t[11:13] >= now.strftime("%H")]
        rightnow = {"pop_daily_max": ((weather_data.get("daily") or {}).get("precipitation_probability_max") or [None])[0],
                    "pop_served_rest_of_day": max(srv_pp) if srv_pp else None,
                    "code_daily": ((weather_data.get("daily") or {}).get("weather_code") or [None])[0]}
        nws_t = _nws_periods(nws_gridpoints, "temperature", "temp")
        nws_p = _nws_periods(nws_gridpoints, "probabilityOfPrecipitation", "pop")
        nws = {}
        for (d, k), v in list(nws_t.items()) + list(nws_p.items()):
            nws.setdefault(d, {})[k] = round(v, 1)
        # v0.7.234: daytime peak gust, the card's (the hourly series its wind labels read) and weather.gov's, so gusts can be graded.
        h7 = (hourly_7day or {}).get("hourly") or {}
        for d, v in day_gusts(h7.get("times"), h7.get("wind_gusts")).items():
            if d in card:
                card[d]["gust"] = v
        for (d, k), v in _nws_periods(nws_gridpoints, "windGust", "pop").items():
            if k == "day":
                nws.setdefault(d, {})["gust"] = round(v * 0.621371, 1)   # gridpoint gusts are km/h
        entry = {"run": now.strftime("%Y-%m-%dT%H:%M"), "card": card, "nws": nws, "rightnow": rightnow,
                 "candidate": derived.get("multiday") or {}, "models": derived.get("multiday_models") or {},
                 "rain_vote": derived.get("card_rain_vote") or {}, "serving": bool(derived.get("multiday_serve"))}
        doc = load_json(LOG_PATH, default=None) or {"entries": []}
        cutoff = (now - timedelta(days=LOG_KEEP_DAYS)).strftime("%Y-%m-%d")
        doc["entries"] = [x for x in doc.get("entries", []) if x.get("run", "") >= cutoff] + [entry]
        upload_json(doc, LOG_PATH, "multiday log")
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  multiday log failed ({e})")
