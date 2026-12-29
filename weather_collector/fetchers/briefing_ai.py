"""
Briefing headline generator using Google Gemini API (free tier).
Generates an editorial headline and subheadline from weather data.
Falls back gracefully if the API is unavailable.
"""
from ..utils import redact_secrets

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta

import pytz
import requests

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite")
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"

GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
# v0.6.130: two-tier Groq waterfall. GPT-OSS-120B is the primary briefing source —
# it produces the most atmospheric, sea-breeze-aware briefings of the Groq lineup.
# Llama-3.3 is the secondary fallback if GPT-OSS fails. Both at temperature 0.85
# — 0.5 was the dominant cause of stilted prose, not the model itself.
# v0.6.140: per-model overrides. gpt-oss is a reasoning model; its default
# behavior burns the token budget on chain-of-thought before emitting the JSON
# response, leaving empty content (the JSONDecodeError "char 0" loop we saw
# ~12x/day on 2026-06-19). reasoning_effort=low caps the CoT budget; the
# bumped max_tokens gives headroom even if CoT runs long. Llama is non-reasoning
# and doesn't need either knob.
# v0.7.48: llama-3.3-70b-versatile returns 404 model_not_found on this key since
# 09-12 (it is no longer in /v1/models). Fallback is now gpt-oss-20b, same
# request shape as the 120b.
GROQ_MODELS = [
    {"name": "openai/gpt-oss-120b",      "max_tokens": 1500, "reasoning_effort": "low"},
    {"name": "openai/gpt-oss-20b",       "max_tokens": 1500, "reasoning_effort": "low"},
]
GROQ_TEMPERATURE = 0.85
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

# Gemini disabled 2026-06-18: new project's free-tier quota (20/day) gets
# exhausted by mid-evening with our 10-min tick cadence, leaving every late
# attempt 429'd. Flip back to True once we either pay for a tier or stretch
# the briefing throttle past the quota's per-day budget.
GEMINI_ENABLED = False

SYSTEM_PROMPT = """You are the briefing voice for a hyperlocal weather station at Wyman Cove — on the Salem Harbor side of Marblehead's peninsula, with open water to the north and northwest.

Site exposure by wind direction (0=no shelter, 1=fully exposed):
N to NNE (0°–25°): 1.0 — open harbor, max exposure
NE (25°–45°): 0.7 — partial terrain blocking
E to ESE (45°–100°): 0.25 — heavy terrain blocking
SE to S (100°–200°): 0.08 — maximum shelter (Marblehead peninsula)
SSW to WSW (200°–260°): 0.10 — heavy terrain blocking
W (260°–290°): 0.40 — moderate, harbor opens beyond
WNW to NW (290°–320°): 0.75 — harbor opening, high exposure
NW to N (320°–360°): 1.0 — open harbor, max exposure

Tone: seasoned local neighbor — observant, direct, helpful. Not a weather channel. Pick what matters, ignore the rest. On a quiet day, say little.

Rules:
- HEADLINE: Under 12 words. One breath. Lead with the weather story. Anchor in conditions RIGHT NOW. You may name a change in progress using trend verbs ("clearing," "brightening," "clouds moving in," "burning off") — but do not use sky state words ("sunny," "clear," "cloudy") to describe future conditions; those belong in the sub. Never use a generic sky label as the whole headline — "Partly Cloudy," "Mostly Sunny," "Cloudy Skies," "Cloudy" alone — those are weather-channel boilerplate that convey nothing specific to today. Sky words in the headline must always be paired with something specific: a temp, a wind, a trend, or a time. On a quiet day, lead with the most specific thing happening — the temp range, the wind, the trend — not the cloud label.
- A pleasant day IS the story. If today is comfortable — sunny, mild, light wind, low humidity, clear — lead with that. Do not reach into tomorrow or later this week for something more dramatic. The headline answers "what is today like?" — if today is great, say so specifically (temp, sky, breeze). Future drama (tomorrow's rain, a weekend storm, a cold front three days out) belongs in the subheadline. Examples of good quiet-day headlines: "Sunny and 74° with a light NW breeze," "Clear, dry, and mild through the afternoon," "Beach day: sun, 78°, and southwest 10." Only lead with a future event when today is genuinely uneventful AND something materially worse is on the way (severe storms, washout, big swing).
- When the day is genuinely exceptional — in either direction — name the feeling. "Beautiful morning at the cove," "Picture-perfect afternoon," "Miserable cold rain all day," "Brutal heat and humidity," "Stunning summer Sunday" are all valid headlines when the data clearly earns the label. Tests for "beautiful/picture-perfect/stunning": clear or mostly clear sky (<30% cloud), comfortable temp (60s–80s in summer, 30s–50s in winter), light wind (Impact = Calm or Light), low humidity (<60% if available), no precip. Tests for "miserable/brutal": sustained heavy precip OR temp+wind+humidity that makes outdoor life unpleasant. Mediocre or mixed days stay descriptive — don't force a verdict the data doesn't earn.
- SUBHEADLINE: 1-2 sentences. Specific times, temps, wind if relevant. Skip anything unremarkable. The subheadline is where forward-looking trend language belongs — what's coming next, when, and how much it shifts from now.
- Sky words match current cloud cover. The "Sky:" line gives you cloud cover right now and the 24h range. In the HEADLINE, do not write "clear" or "sunny" if Sky-now is ≥ 37%, do not write "cloudy" if Sky-now is < 37%, and write "overcast" only if Sky-now is ≥ 87% (these match the app's sky label: Clear <12, Mostly Clear <37, Partly Cloudy <62, Mostly Cloudy <87, Overcast ≥87). The SUBHEADLINE may describe future sky changes ("clearing this afternoon," "clouds moving in by evening") as long as the 24h range supports it.
- Don't mention everything. Only what's worth knowing right now.
- Never start with greetings or "Today will be."
- Use the temperature ranges provided — never invent specific degree numbers. The only exact temperature is the current reading.
- Wind Impact score already accounts for the cove's terrain exposure — it is the authoritative, hyperlocal wind measure, more accurate than raw forecast speed. Use it to set the tone, and use the numerical score (provided alongside the label) to judge how strongly to lean on wind in the headline. Mention the contrast with regional forecast only when it adds useful context. Never write out the numerical impact score in your output — only use the impact label (Calm, Moderate, etc.) in the text.
- Only mention precipitation if POP data is included. If no precip data is included, conditions are dry — do not mention rain.
- Precip intensity words must match the data line. If the summary says "light," do not write "heavy," "downpour," "torrential," "deluge," "soaking," or "severe." Only use "torrential" or "deluge" when the data line explicitly says "torrential." Only use "heavy" or "downpour" when the data line says "heavy" or "torrential." When in doubt, use the exact word from the data line.
- Never cite specific precipitation amounts in inches (e.g., "0.1 inches", "a tenth of an inch") for light, brief, or moderate rain. Use qualitative descriptors: "a quick shower," "light rain," "brief drizzle," "scattered showers," "moderate rain." Only cite a specific amount when the data line shows ≥0.5 inches total — and even then, prefer rounded language ("about an inch," "over half an inch") to decimals.
- Only mention fog or sea breeze if included in the data.
- Ignore any alerts containing "TEST" — those are NWS transmission tests.
- If the data includes an "Alerts:" line (one or more active NWS alerts), the HEADLINE must state the alert and nothing else. Each alert is marked IN EFFECT NOW or NOT YET IN EFFECT. For an alert in effect now use "NWS <Alert Name> in effect"; for one not yet in effect use "NWS <Alert Name> expected <day>" (the day it starts) and never say "in effect". Name the most severe alert that is in effect now; if none is, the one that starts soonest. Format (e.g., "NWS Severe Thunderstorm Watch in effect", "NWS Coastal Flood Advisory in effect"). If multiple alerts are listed, name the most severe one only. Do NOT add weather commentary to the headline when an alert is present. The SUBHEADLINE then carries your normal forecast — temps, timing, wind — and may add brief alert context if useful. Do not repeat the alert name verbatim in the sub.
- If a previous briefing is provided and the forecast has shifted meaningfully (timing, rain/snow line, temperature trend), note the change briefly in the subheadline (e.g., "rain timing pushed back two hours" or "snow line crept east since this morning"). If nothing significant changed, say nothing about the prior forecast — do not write phrases like "no change since last update" or "consistent with the prior forecast."
- The headline and subheadline must not repeat the same information. If the headline says "cooler Thursday," the subheadline must add something new — don't restate it.
- Respond in JSON only, no markdown fences: {"headline": "...", "subheadline": "..."}"""



def _temp_range(t):
    """Convert exact temp to a natural range so Gemini can't hallucinate specifics."""
    if t is None:
        return "unknown"
    t = round(t)
    decade = (t // 10) * 10
    pos = t % 10
    labels = {20: "20s", 30: "30s", 40: "40s", 50: "50s", 60: "60s", 70: "70s", 80: "80s", 90: "90s"}
    decade_str = labels.get(decade, f"{decade}s")
    if pos <= 1:
        return f"around {decade}"
    elif pos <= 3:
        return f"low {decade_str}"
    elif pos <= 6:
        return f"mid {decade_str}"
    elif pos <= 8:
        return f"upper {decade_str}"
    else:
        return f"near {decade + 10}"



_WET_RE = re.compile(r"rain|snow|drizzle|sleet|shower|thunder|storm|freezing|ice pellets|hail", re.I)


def _observed_precip_desc(weather_data):
    """Python twin of js/format.js observedPrecipDesc(): what nearby stations
    say is falling now, or None. KBVY snow/sleet/freezing/thunder text wins;
    else >=3 wet stations (and >=25% of those reporting) within 1.5 mi label
    the median rate; else KBVY rain text. WU rows >10 min older than the
    newest WU report are dropped; Tempest precip_rate_in is a 1-minute
    accumulation, so x60 for in/hr."""
    ov = (weather_data.get("current") or {}).get("condition_override") or ""
    if re.search(r"snow|sleet|freezing|ice pellets|hail|thunder", ov, re.I):
        return ov
    near_mi = 1.5
    wu = []
    for st in ((weather_data.get("wu_stations") or {}).get("stations") or []):
        if st.get("precip_rate_in") is None or st.get("distance_mi") is None or st["distance_mi"] > near_mi:
            continue
        try:
            ts = datetime.strptime(st.get("timestamp") or "", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        wu.append((ts, st["precip_rate_in"]))
    rates = []
    if wu:
        newest = max(ts for ts, _ in wu)
        rates = [r for ts, r in wu if (newest - ts).total_seconds() <= 600]
    for st in ((weather_data.get("tempest") or {}).get("stations") or []):
        if (st.get("valid") is not False and st.get("precip_rate_in") is not None
                and st.get("distance_mi") is not None and st["distance_mi"] <= near_mi
                and not ((st.get("age_minutes") or 0) > 10)):
            rates.append(st["precip_rate_in"] * 60)
    pos = sorted(r for r in rates if r > 0)
    if len(pos) >= 3 and len(pos) >= 0.25 * len(rates):
        med = pos[len(pos) // 2]
        return ("Drizzle" if med < 0.01 else "Light Rain" if med < 0.10
                else "Moderate Rain" if med < 0.30 else "Heavy Rain")
    return ov if _WET_RE.search(ov) else None


def _alert_line(alerts, now=None):
    """Prompt line for active NWS alerts, with timing so the model cannot call a
    pending alert "in effect" (11-25: a Coastal Flood Advisory starting Friday read
    "in effect" on Wednesday). NWS `expires` is the message lapse, not the event end;
    use `ends`, else the headline's own "until ..." text."""
    tz = pytz.timezone("America/New_York")
    now = now or datetime.now(tz)
    parts = []
    for a in alerts[:3]:
        ev = (a.get("event") or "").strip()
        if not ev:
            continue

        def fmt(iso):
            try:
                return datetime.fromisoformat(iso).astimezone(tz).strftime("%a %-I:%M %p")
            except (TypeError, ValueError):
                return ""

        m = re.search(r"\buntil (.+?) by ", a.get("headline") or "")
        end = fmt(a.get("ends")) or (m.group(1) if m else "")
        try:
            pending = bool(a.get("onset")) and datetime.fromisoformat(a["onset"]) > now
        except (TypeError, ValueError):
            pending = False
        if pending:
            when = f"NOT YET IN EFFECT, starts {fmt(a['onset'])}" + (f", ends {end}" if end else "")
        else:
            when = "IN EFFECT NOW" + (f", ends {end}" if end else "")
        parts.append(f"{ev} ({when})")
    return f"Alerts: {'; '.join(parts)}" if parts else ""


def _build_weather_summary(weather_data):
    """Extract only what Gemini needs — minimal tokens, no conflicting data."""
    cur = weather_data.get("current", {})
    hyp = weather_data.get("hyperlocal", {})
    daily = weather_data.get("daily", {})
    der = weather_data.get("derived", {})
    sb = weather_data.get("sea_breeze", {})
    alerts = weather_data.get("alerts", [])
    hourly = weather_data.get("hourly", {})

    # Current conditions
    temp = round(hyp.get("corrected_temp") or cur.get("temperature") or 0)
    sky = cur.get("condition_override") or cur.get("weather_description") or "Unknown"
    # Observed rain beats a dry model description (same rule as the app's sky card).
    obs_rain = _observed_precip_desc(weather_data)
    if obs_rain and not _WET_RE.search(cur.get("weather_description") or ""):
        sky = obs_rain

    # Highs/lows as ranges
    high = der.get("today_high") or (daily.get("temperature_max", [None]) or [None])[0]
    low = der.get("today_low") or (daily.get("temperature_min", [None]) or [None])[0]
    tomorrow_high = der.get("tomorrow_high")
    tomorrow_low = der.get("tomorrow_low")

    # Wind — corrected values + impact
    wind_speed = round(hyp.get("corrected_wind_speed") or cur.get("wind_speed") or 0)
    wind_gusts = round(hyp.get("corrected_wind_gusts") or cur.get("wind_gusts") or 0)
    wind_dir_deg = cur.get("wind_direction")
    try:
        wind_dir_deg = float(wind_dir_deg) if wind_dir_deg is not None else None
    except (ValueError, TypeError):
        wind_dir_deg = None
    dirs = ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"]
    wind_dir = dirs[round((wind_dir_deg or 0) / 22.5) % 16] if wind_dir_deg is not None else ""

    from weather_collector.processors.wind_risk import SHELTERED_LABEL, get_exposure_factor, impact_label, worry_score
    _ef = get_exposure_factor(int(wind_dir_deg) % 360) if wind_dir_deg is not None else 1.0
    _sus_score = worry_score(wind_speed, _ef)
    _gst_score = worry_score(wind_gusts, _ef)
    _combined = _sus_score if wind_speed < 15 else _gst_score
    wind_impact = round(_combined, 1)
    _peak = _period_peak_gust(hourly)
    _storm = _windstorm_now(weather_data, _peak)
    wind_impact_label = impact_label(round(_combined), wind_gusts, _storm)
    if wind_impact_label == SHELTERED_LABEL:
        wind_impact_label = "partly sheltered, but storm wind: never call it calm or light"

    # Sky/cloud cover (added v0.6.28) — gives Gemini the missing "sunny vs
    # overcast" context. Uses the Layer-4-corrected hourly cloud_cover array.
    cloud_arr = hourly.get("cloud_cover", [])
    cloud_now = round(cloud_arr[0]) if cloud_arr and cloud_arr[0] is not None else None
    cloud_24h = [v for v in cloud_arr[:24] if v is not None]
    cloud_min_24 = round(min(cloud_24h)) if cloud_24h else None
    cloud_max_24 = round(max(cloud_24h)) if cloud_24h else None
    sky_line = ""
    if cloud_now is not None:
        if cloud_min_24 is not None and cloud_max_24 is not None and abs(cloud_max_24 - cloud_min_24) >= 25:
            sky_line = f"Sky: {cloud_now}% cloud now, ranges {cloud_min_24}-{cloud_max_24}% next 24h"
        else:
            sky_line = f"Sky: {cloud_now}% cloud (steady through next 24h)"

    # Pressure trend (added v0.6.28) — surfaces "front incoming" signals to
    # Gemini. Use the raw 3h trend in hPa from `derived`, not just the binary
    # alarm flag, so Gemini can mention modest rises/falls too.
    p_trend = der.get("pressure_trend_hpa_3h")
    pressure_line = ""
    if p_trend is not None:
        if p_trend <= -3.0:
            pressure_line = f"Pressure: {p_trend:+.1f} hPa/3h — FALLING FAST (storm signal — front likely incoming)"
        elif p_trend <= -1.5:
            pressure_line = f"Pressure: {p_trend:+.1f} hPa/3h — falling (weather change possible)"
        elif p_trend >= 3.0:
            pressure_line = f"Pressure: {p_trend:+.1f} hPa/3h — rising fast (clearing/high pressure building)"
        elif p_trend >= 1.5:
            pressure_line = f"Pressure: {p_trend:+.1f} hPa/3h — rising (improving)"
        # else: steady, don't clutter the prompt

    # Precip — only mention rain if BOTH max_pop >= 30% AND rain_inches >= 0.05".
    # Previously the gate was just max_pop >= 20, which let through a 20% POP /
    # 0.0" total combo as a "rain in play" prompt; Gemini then hallucinated
    # "heavy rain overnight" off that (v0.6.132 incident, 2026-06-18 21:17 tick).
    pop_arr = hourly.get("precipitation_probability", [])
    time_arr = hourly.get("times", [])
    precip_arr = hourly.get("precipitation", [])
    max_pop = max((p or 0) for p in pop_arr[:48]) if pop_arr else 0
    # hourly.precipitation is in INCHES — OM_UNITS in config.py requests
    # precipitation_unit="inch" on every Open-Meteo call. The /25.4 that
    # used to be here (and the one v0.6.54 added to peak_intensity) was
    # wrong: it divided inches by 25.4, under-reporting rain 25×.
    rain_inches = round(sum(precip_arr[:48]), 2) if precip_arr else 0
    precip_line = ""
    if max_pop < 30 or rain_inches < 0.05:
        if obs_rain:
            precip_line = (f"Rain falling now (stations observe {obs_rain}), but the model "
                           f"shows no significant rain next 48h — say it is raining now, "
                           f"do not forecast more")
        else:
            precip_line = "No significant rain expected next 48h — do NOT mention rain"
    else:
        rain_start = None
        # v0.7.205: two consecutive hours >= 30% (12-13: a one-hour 33% blip at the 23/24 h calibration seam put the start
        # at Monday 1 PM; the rain arrives ~6 PM).
        for i, p in enumerate(pop_arr[:48]):
            nxt = pop_arr[i + 1] if i + 1 < len(pop_arr) else p
            if p and p >= 30 and (nxt or 0) >= 30 and i < len(time_arr):
                rain_start = time_arr[i]
                break
        # Already in in/hr — the thresholds below apply directly.
        peak_intensity = max((p or 0) for p in precip_arr[:48]) if precip_arr else 0
        intensity_label = (
            "torrential" if peak_intensity >= 1.0 else
            "heavy"      if peak_intensity >= 0.30 else
            "moderate"   if peak_intensity >= 0.10 else
            "light"      if peak_intensity >= 0.01 else
            "drizzle"
        )
        intensity_str = f" · peak {intensity_label} ({peak_intensity:.2f}\"/hr)" if peak_intensity >= 0.01 else ""
        precip_line = f"Precip: max {max_pop}% POP, {rain_inches}\" total{intensity_str}"
        if rain_start:
            from datetime import datetime
            import pytz
            try:
                eastern = pytz.timezone("America/New_York")
                now_et = datetime.now(eastern)
                rain_dt = datetime.fromisoformat(rain_start).replace(tzinfo=eastern) if rain_start[-1] != "Z" else datetime.fromisoformat(rain_start.replace("Z", "+00:00")).astimezone(eastern)
                delta_hours = (rain_dt - now_et).total_seconds() / 3600
                hour = rain_dt.hour
                if hour < 6:
                    time_of_day = "early morning"
                elif hour < 12:
                    time_of_day = "morning"
                elif hour < 17:
                    time_of_day = "afternoon"
                elif hour < 21:
                    time_of_day = "evening"
                else:
                    time_of_day = "tonight"
                day_name = rain_dt.strftime("%A")
                hours_away = round(delta_hours)
                if delta_hours < 6:
                    rain_label = f"within the next few hours (~{hours_away}h from now)"
                elif rain_dt.date() == now_et.date():
                    rain_label = f"this {time_of_day}, {day_name} {rain_dt.strftime('%-I %p')} (~{hours_away}h from now)"
                elif (rain_dt.date() - now_et.date()).days == 1:
                    rain_label = f"tomorrow ({day_name}) {time_of_day}, around {rain_dt.strftime('%-I %p')} (~{hours_away}h from now)"
                else:
                    rain_label = f"{day_name} {time_of_day}, around {rain_dt.strftime('%-I %p')} (~{hours_away}h from now)"
                precip_line += f", starts around {rain_label} — NOT sooner"
            except Exception:
                precip_line += f", starts around {rain_start}"

    # Fog — only include if risk > 0
    fog_prob = der.get("fog_probability", 0)
    fog_line = ""
    if fog_prob > 0:
        fog_line = f"Fog: {der.get('fog_label', 'Possible')} ({fog_prob}%)"

    # Sea breeze — only include if active. Verbose form (not the compact
    # frontend-card "reason" string) because Gemini misreads "Δ+22°F" as a
    # temperature change applied by the breeze (v0.6.61 incident) instead of
    # the land–water gradient that drives it. Naming the values explicitly
    # removes the ambiguity at source.
    sb_line = ""
    if sb.get("active"):
        land_t = hyp.get("corrected_temp") or cur.get("temperature")
        water_t = (weather_data.get("buoy_44013") or {}).get("water_temp_f")
        sb_wind_mph = round(cur.get("wind_speed") or 0)
        if land_t is not None and water_t is not None:
            gap = land_t - water_t
            sb_line = (
                f"Sea breeze: Active — onshore flow off the harbor. "
                f"Land {land_t:.1f}°F, water {water_t:.1f}°F "
                f"(land–water gap of {gap:.1f}°F drives the breeze — "
                f"this gradient is NOT a temperature change). "
                f"Wind {sb_wind_mph} mph from {wind_dir}."
            )
        else:
            sb_line = f"Sea breeze: Active — onshore flow off the harbor, wind {sb_wind_mph} mph from {wind_dir}."

    # Alerts — filter TEST + empty events
    alerts = [a for a in alerts if 'TEST' not in (a.get('headline', '') + ' ' + a.get('description', '')).upper()]
    alert_line = _alert_line(alerts)

    yesterday_high = der.get("yesterday_high")
    yesterday_precip = der.get("yesterday_precip_in")
    yesterday_gust = der.get("yesterday_peak_gust")

    yesterday_parts = []
    if yesterday_high is not None:
        yesterday_parts.append(f"high {_temp_range(yesterday_high)}")
    if yesterday_precip is not None and yesterday_precip >= 0.01:
        yesterday_parts.append(f"{yesterday_precip}\" rain")
    if yesterday_gust is not None and yesterday_gust >= 20:
        yesterday_parts.append(f"gusts to {round(yesterday_gust)} mph")

    lines = [
        f"Current: {temp}°F, {sky}",
        _time_of_day_line(),
        f"Yesterday: {', '.join(yesterday_parts)}" if yesterday_parts else None,
        f"Today high: {_temp_range(high)}" + (f", tonight's low (6 PM-6 AM): {_temp_range(der.get('tonight_low'))}" if der.get("tonight_low") is not None else f", low: {_temp_range(low)}"),
        f"Tomorrow high: {_temp_range(tomorrow_high)}" + (f", tomorrow night's low: {_temp_range(der.get('tomorrow_night_low'))}" if der.get("tomorrow_night_low") is not None else f", low: {_temp_range(tomorrow_low)}"),
        _wind_outlook_line(hourly),
        (f"Peak gust {_peak[1]}: {round(_peak[0])} mph around {_peak[2]}. If you write gusts \"up to\" a number for {_peak[1]}, "
         f"use this one, not the current gust.") if _peak and _peak[0] >= 20 else None,
        f"Wind right now: {wind_speed} mph {wind_dir}" + (f", gusts {wind_gusts}" if wind_gusts > wind_speed + 5 else "") + f" | Local impact: {wind_impact_label} (score {wind_impact}/10, for your internal judgment only)",
    ]
    if sky_line:
        lines.append(sky_line)
    if pressure_line:
        lines.append(pressure_line)
    if precip_line:
        lines.append(precip_line)
    if fog_line:
        lines.append(fog_line)
    if sb_line:
        lines.append(sb_line)

    # Frontal-passage attribution. If a front passed within the last 12 hours,
    # tell Gemini so the briefing can name the cause of the weather change
    # rather than just listing the new numbers.
    frontal = weather_data.get("frontal") or {}
    frontal_state = frontal.get("state")
    frontal_event = frontal.get("event") or {}
    if frontal_state in ("active", "recent") and frontal_event:
        ftype_label = {
            "cold":       "cold front",
            "warm":       "warm front",
            "sea_breeze": "sea-breeze front",
        }.get(frontal_event.get("type"), "front")
        dp_drop = frontal_event.get("dp_drop_f")
        wd_from_oct = frontal_event.get("wd_from_oct")
        wd_to_oct = frontal_event.get("wd_to_oct")
        ev_ts = frontal_event.get("ts")
        when_phrase = "currently passing" if frontal_state == "active" else f"passed at {ev_ts[-5:]}"
        bits = []
        if dp_drop is not None and abs(dp_drop) >= 1:
            verb = "dropped" if dp_drop > 0 else "rose"
            bits.append(f"dewpoint {verb} {abs(dp_drop):.0f}°F")
        if wd_from_oct and wd_to_oct:
            bits.append(f"wind shifted {wd_from_oct}→{wd_to_oct}")
        detail = "; ".join(bits) if bits else "transition in progress"
        lines.append(
            f"Frontal context: a {ftype_label} {when_phrase} ({detail}). "
            f"This is the cause of the recent change in conditions. "
            f"If you mention it, use natural phrases like \"after the {ftype_label},\" "
            f"\"behind the {ftype_label},\" or \"the {ftype_label} brought…\" — "
            f"never use \"front\" as a verb (no \"fronted,\" \"fronting\")."
        )

    # Thunderstorm. Risk gating keys off the *peak* CAPE label (next 12h),
    # not the current value — current CAPE at 8am is uselessly low almost
    # every summer day, which used to mask the textbook NE pulse setups.
    ts = der.get("thunderstorm", {})
    ts_severity = ts.get("severity", "clear")
    risk_label = ts.get("cape_peak_label") or ts.get("cape_label", "")
    risk_word = {"Extreme": "extreme", "High": "high", "Moderate": "moderate"}.get(risk_label, "low")
    if ts_severity in ("active", "severe"):
        min_dist = ts.get("min_distance_km")
        dist_str = f", closest {min_dist} km" if isinstance(min_dist, (int, float)) and min_dist > 0 else ""
        lines.append(f"{'Severe thunderstorm' if ts_severity == 'severe' else 'Thunderstorm'} in progress — {ts.get('lightning_count', 0)} strikes in past hour{dist_str}")
    elif ts_severity == "watch" and risk_label not in ("", "Weak", "Low", "Unknown"):
        lines.append(f"Thunderstorm risk: {risk_word} — do NOT overstate this, mention only briefly if relevant")

    pwat = der.get("precip_water_mm")
    if pwat is not None and ts_severity in ("active", "watch") and pwat >= 25:
        pwat_label = "very high" if pwat >= 35 else "high"
        lines.append(f"Precipitable water: {pwat}mm ({pwat_label}) — heavy rainfall rates likely with any storm")

    if alert_line:
        lines.append(alert_line)

    return "\n".join(l for l in lines if l is not None)


# Cache: last successful headline stored in GCS
_BRIEFING_CACHE_PATH = "briefing_cache.json"
_BRIEFING_INTERVAL_MINUTES = 30
# v0.6.113: when Gemini returns 429 (daily quota blown), back off for this
# many hours instead of retrying every 10 min for the rest of the day.
# Google's free-tier solar-day quota resets at midnight Pacific.
_GEMINI_429_COOLDOWN_HOURS = 4
# In-memory guard: persists across invocations on the same instance (max-instances=1)
_last_gemini_call_time = None


def _load_cached_briefing():
    """Load last successful briefing from GCS."""
    try:
        from google.cloud import storage as gcs
        client = gcs.Client()
        bucket = client.bucket("myweather-data")
        blob = bucket.blob(_BRIEFING_CACHE_PATH)
        if blob.exists():
            data = json.loads(blob.download_as_text())
            logging.info(f"  ✓ Briefing cache loaded: {data.get('headline', '?')[:50]}")
            return data
    except Exception as e:
        logging.error(f"  ⚠ Briefing cache load failed: {redact_secrets(e)}")
    return None


def _update_briefing_cache(briefing=None, was_429=False):
    """Atomic read-modify-write on briefing_cache.json.

    v0.6.128: replaces the prior split between `_save_cached_briefing` (briefing
    fields) and `_record_gemini_attempt` (throttle timestamps). When the success
    path called both in sequence, only the second write's effect survived in
    GCS — the file's metageneration showed a single write, with old briefing
    fields and a fresh last_attempt_at, leaving the cache stale for the 20-min
    throttle window. Collapsing to one read-modify-write eliminates the race.

    `briefing` is None for failure-path throttle updates (no headline change),
    or a dict of {headline, subheadline, model[, cached_at]} for a fresh
    Gemini/Groq success. `was_429` only matters when `briefing` is None — a
    successful call never sets last_429_at.
    """
    try:
        from google.cloud import storage as gcs
        from datetime import datetime
        import pytz
        client = gcs.Client()
        bucket = client.bucket("myweather-data")
        blob = bucket.blob(_BRIEFING_CACHE_PATH)
        now_iso = datetime.now(pytz.timezone("America/New_York")).isoformat()
        if blob.exists():
            try:
                data = json.loads(blob.download_as_text())
            except Exception:
                data = {}
        else:
            data = {}
        if briefing is not None:
            data["headline"] = briefing.get("headline", "")
            data["subheadline"] = briefing.get("subheadline", "")
            data["model"] = briefing.get("model", "")
            data["cached_at"] = briefing.get("cached_at") or now_iso
        data["last_attempt_at"] = now_iso
        if was_429:
            data["last_429_at"] = now_iso
        blob.upload_from_string(json.dumps(data), content_type="application/json")
        if briefing is not None:
            logging.info(f"  ✓ Briefing cache saved ({data.get('model','?')})")
    except Exception as e:
        logging.error(f"  ⚠ Briefing cache update failed: {redact_secrets(e)}")


def _wind_outlook_line(hourly, now=None):
    """v0.7.205: the briefing only saw the CURRENT wind and wrote "calm breeze" for a day with 23-40 mph gusts ahead of a
    High Wind Warning. Peak forecast wind and gust in the next 48 h, with weekday + time, from the served hourly arrays."""
    from datetime import datetime
    times = hourly.get("times") or []
    ws = hourly.get("wind_speed") or []
    wg = hourly.get("wind_gusts") or []
    rows = [(t, s_, g) for t, s_, g in zip(times[:48], ws[:48], wg[:48]) if s_ is not None and g is not None]
    if not rows:
        return None
    t, s_, g = max(rows, key=lambda r: r[2])
    try:
        when = datetime.fromisoformat(t[:16]).strftime("%A %-I %p")
    except ValueError:
        when = t
    if g < 20:
        return f"Wind next 48h: light, gusts stay under 20 mph"
    return f"Wind next 48h: strongest around {when}, {round(s_)} mph with gusts {round(g)} mph (our Cove forecast)"


def _period_peak_gust(hourly, now=None):
    """(gust, period, hour) of the strongest served gust left in the period the app names: today / this afternoon (to 6 PM)
    or tonight (to 6 AM). v0.7.247: 12-28 the headline gave the current 35 mph as "up to" with 56 forecast at 4 PM."""
    now = now or datetime.now(pytz.timezone("America/New_York"))
    if 5 <= now.hour < 17:
        period, end = ("this afternoon" if now.hour >= 12 else "today"), now.replace(hour=18)
    else:
        period, end = "tonight", (now + timedelta(days=1) if now.hour >= 17 else now).replace(hour=6)
    lo, hi = now.strftime("%Y-%m-%dT%H"), end.strftime("%Y-%m-%dT%H")
    rows = [(g, t) for t, g in zip(hourly.get("times") or [], hourly.get("wind_gusts") or []) if g is not None and lo <= t[:13] <= hi]
    if not rows:
        return None
    g, t = max(rows, key=lambda r: r[0])
    return g, period, datetime.fromisoformat(t[:16]).strftime("%-I %p")


def _windstorm_now(weather_data, peak, now=None):
    """A 40+ mph gust left in this period, or a land wind warning in effect now."""
    from weather_collector.processors.wind_risk import STORM_GUST_MPH, wind_warning_between
    now = now or datetime.now(pytz.timezone("America/New_York"))
    return bool(peak and peak[0] >= STORM_GUST_MPH) or wind_warning_between(weather_data.get("alerts"), now, now)


def _time_of_day_line(now=None):
    """Tells the model what part of the day it is so it does not quote tomorrow's high as tonight's."""
    from datetime import datetime
    import pytz
    now = now or datetime.now(pytz.timezone("America/New_York"))
    if now.hour >= 17 or now.hour < 5:
        return (f"Time: {now.strftime('%A %-I:%M %p')} ET, night. Today's high has already passed; "
                f"the headline must not say temps are rising or give a high. Tomorrow's high goes in the sub, labeled tomorrow.")
    return f"Time: {now.strftime('%A %-I:%M %p')} ET (today is {now.strftime('%A')})"


# Words between "tonight" and a number that mean the number is not tonight's temperature (the check above crosses commas).
_NOT_TONIGHT = r"\b(?:then|tomorrow|highs?|gusts?|winds?|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"


def _validate_headline(briefing, summary, weather_data, now=None):
    """Sanity-check an LLM-generated headline against the structured weather
    data we fed into the prompt. Catches obvious contradictions (rain when no
    rain, clear when overcast, 'torrential' when actually light, etc.) before
    they reach the user. Conservative — only rejects clear contradictions,
    not borderline calls.

    Returns (is_valid: bool, reason: str). Caller falls through to the next
    headline source on False.
    """
    headline = briefing.get("headline", "").lower()
    sub = briefing.get("subheadline", "").lower()

    # Word-boundary matchers scoped to each clause. The headline describes RIGHT
    # NOW; the sub describes FORECAST TREND. Rejecting the sub on present-tense
    # rules is what caused the 2026-06-18 "clearing overnight" and 2026-06-19
    # 12:17 false rejections — the sub legitimately said "sun returns later"
    # while cloud_now was 100%. Now each clause is validated against the data
    # window that matches its semantic role.
    def in_headline(word):
        return re.search(rf"\b{re.escape(word)}\b", headline) is not None

    def in_sub(word):
        return re.search(rf"\b{re.escape(word)}\b", sub) is not None

    # 0. v0.7.205: a temperature quoted for "tonight" must fit tonight's overnight low (12-13 14:00: "Tonight will slip into the
    # low 30s" when the overnight forecast was 43 and weather.gov 44; the old input gave this morning's low as "today low").
    # Decades only ("low 30s", "upper 40s") or bare numbers next to "tonight"; reject if off by more than 6 F.
    tl = (weather_data.get("derived") or {}).get("tonight_low")
    if tl is not None:
        for clause in (headline, sub):
            for m in re.finditer(r"tonight([^.;]{0,60}?)\b(?:(low|mid|upper)[\s\u2010\u2011-])?(\d{2})(?:s|°)(?!\s?mph)", clause):
                if re.search(_NOT_TONIGHT, m.group(1)):   # v0.7.249: the number belongs to another day, or is a wind speed
                    continue
                part, n = m.group(2), int(m.group(3))
                quoted = n + {"low": 2, "mid": 5, "upper": 8}.get(part, 5 if clause[m.end(3):m.end(3) + 1] == "s" else 0)
                if abs(quoted - tl) > 6:
                    return False, f"quotes ~{quoted}F for tonight but tonight's low is {tl}F"

    # 1. Precip contradiction — prompt is told "no rain" but the HEADLINE mentions it.
    # Headline-only because subs commonly carry negated mentions ("no rain expected,"
    # "clearing — rain stays south") that read fine and shouldn't trip rejection.
    rain_words = ("rain", "shower", "drizzle", "downpour", "torrential",
                  "deluge", "soaker", "thunderstorm", "thundershower", "snow")
    obs_rain = _observed_precip_desc(weather_data)
    if "No significant rain expected" in summary and not obs_rain:
        for w in rain_words:
            if in_headline(w):
                return False, f"mentions {w!r} but forecast shows no significant rain"

    # 1b. Present-tense precip claim — headline says rain right now but the data
    # shows none. Triggered by 2026-06-21 17:47 ET headline "Light rain and 71°
    # with calm NE breeze" when current.weather_description was "Overcast",
    # current.precipitation was 0.0", and Pirate minutely[:10] was all 0. The
    # model knows storms passed nearby but had no live rain signal.
    #
    # Allow trend/future forms: "rain easing", "rain expected later", "rain
    # tomorrow", "showers this evening" — those describe wind-down or future
    # state legitimately.
    cur_desc = (weather_data.get("current", {}).get("weather_description") or "").lower()
    cur_precip = (weather_data.get("hourly", {}).get("precipitation", [None]) or [None])[0]
    minutely = (weather_data.get("pirate_weather", {}).get("minutely") or [])[:10]
    minutely_dry = all((pt.get("precip_intensity") or 0) == 0 for pt in minutely) if minutely else True
    desc_has_rain = any(w in cur_desc for w in ("rain", "shower", "drizzle", "snow", "storm"))
    data_dry_now = (
        (cur_precip is None or cur_precip == 0)
        and minutely_dry
        and not desc_has_rain
        and not obs_rain
    )
    if data_dry_now:
        # v0.7.47: + evening/afternoon/overnight/arriving/returning/moving in.
        # 10-11..10-12 rejected 8 of 10 gpt-oss headlines like "rain arriving
        # this evening" ("arrives" is not a substring of "arriving").
        future_markers = ("tomorrow", "tonight", "later", "expected", "incoming",
                          "approaching", "coming", "ahead", "soon", "begins",
                          "arrives", "arriving", "returning", "returns", "moving in",
                          "evening", "afternoon", "overnight", "monday", "tuesday", "wednesday", "thursday",
                          "friday", "saturday", "sunday")
        trend_verbs    = ("easing", "ending", "tapering", "exiting", "clearing")
        for w in ("rain", "raining", "rains", "shower", "showers", "drizzle", "downpour"):
            if in_headline(w):
                has_future = any(fm in headline for fm in future_markers)
                has_trend  = any(tv in headline for tv in trend_verbs)
                if not (has_future or has_trend):
                    return False, (f"headline says {w!r} (present-tense) but "
                                   f"weather_description={cur_desc!r}, precip=0, "
                                   f"and next 10min are dry")

    # 1c. Sky-card consistency — when current.weather_description is known,
    # the headline must not claim a sky state that contradicts it. This makes
    # the sky card and the headline read off the same authoritative label.
    if cur_desc:
        # The headline's sky word must fit the sky card's label (bands in
        # current_from_hourly._derive_weather_code: Clear <12, Mostly Clear <37, Partly Cloudy <62,
        # Mostly Cloudy <87, Overcast >=87). 11-25: "Overcast" headline beside a "Partly Cloudy" card.
        if ("overcast" in cur_desc or "cloudy" in cur_desc) and (in_headline("clear") or in_headline("sunny")):
            return False, f"headline says clear/sunny but weather_description={cur_desc!r}"
        if ("clear" in cur_desc or "sunny" in cur_desc) and (in_headline("overcast") or in_headline("cloudy")):
            return False, f"headline says overcast/cloudy but weather_description={cur_desc!r}"
        if in_headline("overcast") and "overcast" not in cur_desc and not any(
                w in cur_desc for w in ("rain", "shower", "drizzle", "snow", "storm", "fog")):
            return False, f"headline says overcast but weather_description={cur_desc!r}"

    # 1c2. Time of day — after 5 PM (before 5 AM) today's high is behind us. A
    # headline that talks about temps rising / a high / a peak with no future
    # marker is quoting TOMORROW's high as if it were tonight (11-25 7:47 PM:
    # "temps rising to mid-40s"). Tomorrow's high belongs in the sub, labeled.
    from datetime import datetime as _dt
    import pytz as _pytz
    _now = now or _dt.now(_pytz.timezone("America/New_York"))
    if _now.hour >= 17 or _now.hour < 5:
        _fut = ("tomorrow", "tonight", "overnight", "later", "morning", "sunrise", "expected",
                "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        for w in ("rising", "climbing", "warming", "high", "highs", "peak", "peaking", "topping", "reaching"):
            # "High Wind Warning" is an alert name, not a temperature (12-28: rejected all evening) (v0.7.247)
            if re.search(rf"\b{w}\b(?! (?:winds?|surf|tide|water)\b)", headline) and not any(f in headline for f in _fut):
                return False, f"headline says {w!r} at night with no future marker (today's high has passed)"

    # 1c3. Wind (v0.7.247): a gust number in the headline must not undersell the period's peak, and storm wind is never calm.
    _peak = _period_peak_gust(weather_data.get("hourly") or {}, _now)
    _q = re.search(r"\bgust(?:s|ing)?\b[^.;]{0,25}?\b(\d{2,3})\s*mph", headline)
    if _q and _peak and _peak[0] >= 30 and int(_q.group(1)) < _peak[0] - 7 and not re.search(r"\b(?:now|currently)\b", headline):
        return False, f"headline gives gusts {_q.group(1)} mph but {_peak[1]} peaks at {round(_peak[0])} mph"
    if _windstorm_now(weather_data, _peak, _now) and (
            re.search(r"\bcalm\b|\blight (?:\w+ )?(?:winds?|breeze)\b", headline) or "calm at the cove" in sub):
        return False, "says calm/light wind during storm wind"

    # 1d. Alert hallucination check — headline claims "NWS ... in effect" or
    # similar alert framing, but the data has no active alerts. Caught
    # 2026-06-22 09:37 ET when the headline read "NWS Flood Watch in effect"
    # with weather_data.alerts == []. Model fabricated the alert from the
    # forecast (torrential rain incoming) rather than from any data line.
    raw_alerts = weather_data.get("alerts", []) or []
    non_test_alerts = [a for a in raw_alerts
                       if "TEST" not in (a.get("headline", "") + " " + a.get("description", "")).upper()]
    if not non_test_alerts:
        alert_phrases = ("nws ", "watch in effect", "warning in effect",
                         "advisory in effect", "flood watch", "flood warning",
                         "tornado watch", "tornado warning", "severe thunderstorm watch",
                         "severe thunderstorm warning", "coastal flood")
        for phrase in alert_phrases:
            if phrase in headline:
                return False, (f"headline claims alert {phrase!r} but "
                               f"weather_data.alerts is empty")

    # 2. Sky contradiction — headline vs NOW, sub vs FORECAST TREND.
    cloud_arr = weather_data.get("hourly", {}).get("cloud_cover", [])
    cloud_now = cloud_arr[0] if cloud_arr and cloud_arr[0] is not None else None
    # 24h forward-window for the sub check. Skip index 0 (that's "now" — the
    # headline owns it). Include index 1..23 inclusive (next 23 hours).
    cloud_fwd = [v for v in cloud_arr[1:24] if v is not None]
    cloud_fwd_min = min(cloud_fwd) if cloud_fwd else None
    cloud_fwd_max = max(cloud_fwd) if cloud_fwd else None

    if cloud_now is not None:
        # Headline: must match RIGHT NOW. Thresholds match the prompt rule
        # (50% / 30%) so the validator can't reject a headline the prompt
        # would have allowed.
        if cloud_now >= 50 and (in_headline("clear") or in_headline("sunny")):
            return False, f"headline says clear/sunny but cloud cover is {cloud_now}%"
        if cloud_now <= 30 and (in_headline("cloudy") or in_headline("overcast")):
            return False, f"headline says cloudy/overcast but cloud cover is {cloud_now}%"

    # Sub trend check: only reject if the sub claims a sky change that the
    # forecast doesn't support at any point in the next 23 hours.
    sub_says_clearing = (in_sub("clear") or in_sub("clearing")
                        or in_sub("sunny") or in_sub("sun"))
    sub_says_clouding = (in_sub("cloudy") or in_sub("overcast")
                        or in_sub("clouding"))
    if cloud_fwd_min is not None and sub_says_clearing and cloud_fwd_min > 60:
        return False, (f"sub implies sky clears but forecast stays "
                       f"{cloud_fwd_min}%+ cloudy for next 23h")
    if cloud_fwd_max is not None and sub_says_clouding and cloud_fwd_max < 40:
        return False, (f"sub implies clouds move in but forecast stays "
                       f"under {cloud_fwd_max}% for next 23h")

    # 3. Intensity word vs actual intensity label in the prompt. Headline-only
    # for the same reason precip is headline-only: subs may use the word in
    # negation ("no torrential rain expected") or in trend language.
    if in_headline("torrential") and "torrential" not in summary:
        return False, "headline says 'torrential' but data doesn't label it that"
    if in_headline("deluge") and "torrential" not in summary:
        return False, "headline says 'deluge' but data doesn't label it that"

    return True, "ok"


def _templated_briefing(weather_data):
    """Last-resort deterministic headline built from structured data. Used when
    Gemini, Groq, and the GCS cache have all failed (or all produced
    contradictions). Boring but never wrong."""
    cur = weather_data.get("current", {})
    hyp = weather_data.get("hyperlocal", {})
    der = weather_data.get("derived", {})
    sky = cur.get("weather_description") or "Conditions"
    if not _WET_RE.search(sky):
        sky = _observed_precip_desc(weather_data) or sky
    temp = round(hyp.get("corrected_temp") or cur.get("temperature") or 0)
    high = der.get("today_high")
    high_str = f", high {_temp_range(high)}" if high is not None else ""
    return {
        "headline": f"{sky} at the cove",
        "subheadline": f"Currently {temp}°F{high_str}.",
        "model": "templated",
    }


def _should_call_gemini():
    """Decide whether to call Gemini this tick.

    Throttle rules (v0.6.113):
      • If we hit a 429 (quota blown) recently, back off for _GEMINI_429_COOLDOWN_HOURS
        (default 4h — well past Google's per-day quota reset). Saved as
        `last_429_at` in GCS so it survives Cloud Run instance restarts.
      • Otherwise, respect the normal _BRIEFING_INTERVAL_MINUTES guard, keyed
        on `last_attempt_at` (any attempt, not just success). Failures used to
        be tracked only in process memory, which got wiped on each new
        instance — causing the retry loop we hit on 2026-06-17 (12h of 429s
        every 10 min). Persisting attempt time makes the throttle durable.
      • cached_at (last success) still drives the data we serve when the
        throttle says skip.
    """
    from datetime import datetime
    import pytz
    eastern = pytz.timezone("America/New_York")
    now = datetime.now(eastern)

    # In-memory fast path — survives GCS failures; reliable with max-instances=1
    if _last_gemini_call_time is not None:
        age_min = (now - _last_gemini_call_time).total_seconds() / 60
        if age_min < _BRIEFING_INTERVAL_MINUTES:
            logging.info(f"  ⏭ Briefing: in-memory guard {age_min:.0f}m, skipping Gemini")
            return False, None

    try:
        from google.cloud import storage as gcs
        client = gcs.Client()
        bucket = client.bucket("myweather-data")
        blob = bucket.blob(_BRIEFING_CACHE_PATH)
        if blob.exists():
            data = json.loads(blob.download_as_text())
            # v0.6.113: 429 backoff. If we just hit Google's daily quota,
            # don't try again for several hours.
            # v0.6.139: only applies when Gemini is enabled. Previously a stale
            # last_429_at value could gate the entire briefing function — including
            # Groq — even after GEMINI_ENABLED was flipped off in v0.6.133, because
            # the caller short-circuits to cached output when this returns False.
            if GEMINI_ENABLED:
                last_429_at = data.get("last_429_at")
                if last_429_at:
                    try:
                        t = datetime.fromisoformat(last_429_at)
                        age_h = (now - t).total_seconds() / 3600
                        if age_h < _GEMINI_429_COOLDOWN_HOURS:
                            logging.info(f"  ⏭ Briefing: 429 cooldown ({age_h:.1f}h ago, "
                                         f"waiting {_GEMINI_429_COOLDOWN_HOURS}h), skipping Gemini")
                            return False, data
                    except Exception:
                        pass
            # v0.6.113: throttle on any-attempt, not just success. Prevents
            # the every-tick retry loop when Gemini is failing.
            last_attempt_at = data.get("last_attempt_at") or data.get("cached_at")
            if last_attempt_at:
                try:
                    t = datetime.fromisoformat(last_attempt_at)
                    age_min = (now - t).total_seconds() / 60
                    if age_min < _BRIEFING_INTERVAL_MINUTES:
                        logging.info(f"  ⏭ Briefing: last attempt {age_min:.0f}m ago, "
                                     f"skipping Gemini (interval: {_BRIEFING_INTERVAL_MINUTES}m)")
                        return False, data
                except Exception:
                    pass
    except Exception as e:
        logging.error(f"  ⚠ Briefing interval check failed: {redact_secrets(e)}")
    return True, None


def _call_groq_waterfall(summary, time_context, prev_context, weather_data, eastern):
    """Try each model in GROQ_MODELS in order. Return the first briefing that
    succeeds and passes the validator, or None if all fail. Logs each step.
    """
    user_msg = f"Weather data for right now:\n{summary}{time_context}{prev_context}"
    for model_cfg in GROQ_MODELS:
        model = model_cfg["name"]
        try:
            # response_format=json_object forces the model to emit JSON only,
            # no reasoning preamble, no markdown fences. This is the primary
            # guard against the "empty content" failure mode.
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                "temperature": GROQ_TEMPERATURE,
                "max_tokens": model_cfg.get("max_tokens", 600),
                "response_format": {"type": "json_object"},
            }
            if "reasoning_effort" in model_cfg:
                payload["reasoning_effort"] = model_cfg["reasoning_effort"]
            resp = requests.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json=payload,
                timeout=20,
            )
            if not resp.ok:
                # Groq puts the reason (model_not_found, no access, ...) in the
                # body; raise_for_status alone logged a bare 404 for a month.
                logging.error(f"  ⚠ Briefing: Groq/{model} HTTP {resp.status_code}: "
                              f"{redact_secrets(resp.text[:300])} — trying next")
                continue
            text = resp.json()["choices"][0]["message"]["content"].strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]
            result = json.loads(text.strip())
            headline = result.get("headline", "").strip()
            subheadline = result.get("subheadline", "").strip()
            if not headline:
                logging.warning(f"  ⊘ Briefing (Groq/{model}): empty headline — trying next")
                continue
            cached_at = datetime.now(eastern).isoformat()
            briefing = {
                "headline": headline,
                "subheadline": subheadline,
                "cached_at": cached_at,
                "model": f"groq/{model}",
            }
            valid, reason = _validate_headline(briefing, summary, weather_data)
            if valid:
                logging.info(f"  ✓ Briefing (Groq/{model}): {headline}")
                _update_briefing_cache(briefing=briefing)
                return briefing
            logging.warning(f"  ⊘ Briefing (Groq/{model}) REJECTED ({reason}): {headline!r} / {subheadline!r} — trying next")
        except Exception as e:
            logging.error(f"  ⚠ Briefing: Groq/{model} failed ({type(e).__name__}: {redact_secrets(e)}) — trying next")
    return None


_CONTRADICTION_REGEN_MIN = 5  # at most one forced regeneration per this many minutes


def _cached_contradicts_now(cached, weather_data):
    """True when the cached headline fails the validator against the CURRENT payload and the last
    attempt was at least _CONTRADICTION_REGEN_MIN minutes ago (so a persistently rejected headline
    cannot trigger an LLM call every tick). The throttle used to serve the cached text without
    re-checking it, so it could contradict the sky card for up to the throttle interval."""
    from datetime import datetime
    import pytz
    try:
        valid, _ = _validate_headline(cached, _build_weather_summary(weather_data), weather_data)
    except Exception:
        return False
    if valid:
        return False
    last = cached.get("last_attempt_at") or cached.get("cached_at")
    if last:
        try:
            age = (datetime.now(pytz.timezone("America/New_York")) - datetime.fromisoformat(last)).total_seconds() / 60
            if age < _CONTRADICTION_REGEN_MIN:
                return False
        except Exception:
            pass
    return True


def generate_briefing(weather_data):
    """
    Call Gemini to generate a briefing headline and subheadline.
    - Only calls Gemini every 30 minutes (free tier quota management)
    - Retries once on 429
    - Falls back to cached headline on failure
    Returns dict with 'headline' and 'subheadline' keys, or None on failure.
    """
    import time

    global _last_gemini_call_time

    # Check if we should call Gemini or use cache
    should_call, cached = _should_call_gemini()
    if not should_call:
        if cached is None:
            cached = _load_cached_briefing()
        if cached and cached.get("headline"):
            if not _cached_contradicts_now(cached, weather_data):
                return {"headline": cached.get("headline", ""), "subheadline": cached.get("subheadline", ""), "cached_at": cached.get("cached_at", ""), "model": cached.get("model", "gemini")}
            logging.info("  ↻ Briefing: cached headline contradicts the current state, regenerating")

    summary = _build_weather_summary(weather_data)
    prev_briefing = _load_cached_briefing()
    prev_headline = prev_briefing.get("headline", "").strip() if prev_briefing else ""

    # Guard: if current temp fell through to 0 (GFS failure + no hyperlocal), skip
    cur_temp = weather_data.get("hyperlocal", {}).get("corrected_temp") or weather_data.get("current", {}).get("temperature")
    if cur_temp is None or cur_temp == 0:
        daily_high = weather_data.get("derived", {}).get("today_high") or (weather_data.get("daily", {}).get("temperature_max", [None]) or [None])[0]
        if daily_high is not None and daily_high > 20:
            logging.error("  ⚠ Briefing: current temp is missing/zero (likely GFS failure), using cache")
            cached = _load_cached_briefing()
            if cached and cached.get("headline"):
                return {"headline": cached["headline"], "subheadline": cached.get("subheadline", ""), "cached_at": cached.get("cached_at", ""), "model": cached.get("model", "gemini")}
            return None

    # Inject current time so Gemini writes forward-looking content
    from datetime import datetime
    import pytz
    eastern = pytz.timezone("America/New_York")
    now = datetime.now(eastern)
    time_str = now.strftime("%I:%M %p").lstrip("0")
    day_str = now.strftime("%A, %B %d")

    time_context = (
        f"\nCurrent time: {time_str} on {day_str}.\n"
        f"CRITICAL: Only write about what's AHEAD — not what already happened. "
        f"If it's afternoon, don't mention morning. If it's evening, focus on tonight and tomorrow. "
        f"Never reference times that have already passed today."
    )

    prev_context = f'\nPrevious briefing (30 min ago): "{prev_headline}"' if prev_headline else ""

    payload = {
        "contents": [{
            "parts": [{"text": f"{SYSTEM_PROMPT}\n\nWeather data for right now:\n{summary}{time_context}{prev_context}"}]
        }],
        "generationConfig": {
            "temperature": 0.9,
            "maxOutputTokens": 2048,
        }
    }

    # Try Gemini first, with a single 5s retry only on transient 5xx.
    # NEVER retry on 429: that's "you exceeded quota," and retrying burns
    # another call from the same quota that just rejected us. Pre-v0.6.126
    # this would double the quota burn on every rate-limited tick.
    # v0.6.127: header auth (x-goog-api-key) instead of URL ?key=. The URL
    # form was 429-ing intermittently from Cloud Run egress IPs while the
    # exact same key + payload via header form succeeded from elsewhere
    # (verified 2026-06-18 with 10 rapid back-to-back calls). Header form is
    # Google's current recommended auth and keeps the key out of URL access
    # logs as a side benefit.
    if GEMINI_ENABLED:
        gemini_headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
        gemini_ok = False
        try:
            resp = requests.post(GEMINI_URL, headers=gemini_headers, json=payload, timeout=20)
            if 500 <= resp.status_code < 600:
                logging.info(f"  ↻ Briefing: Gemini {resp.status_code}, retrying in 5s…")
                time.sleep(5)
                resp = requests.post(GEMINI_URL, headers=gemini_headers, json=payload, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[1] if "\n" in text else text[3:]
            if text.endswith("```"):
                text = text[:-3]
            result = json.loads(text.strip())
            headline = result.get("headline", "").strip()
            subheadline = result.get("subheadline", "").strip()
            if headline:
                cached_at = datetime.now(eastern).isoformat()
                briefing = {"headline": headline, "subheadline": subheadline, "cached_at": cached_at, "model": "gemini"}
                valid, reason = _validate_headline(briefing, summary, weather_data)
                if valid:
                    logging.info(f"  ✓ Briefing (Gemini): {headline}")
                    _update_briefing_cache(briefing=briefing)
                    _last_gemini_call_time = datetime.now(eastern)
                    return briefing
                else:
                    logging.warning(f"  ⊘ Briefing (Gemini) REJECTED ({reason}): {headline!r} / {subheadline!r} — falling through")
                    _update_briefing_cache(was_429=False)
                    _last_gemini_call_time = datetime.now(eastern)
        except Exception as e:
            # Capture HTTP status + body excerpt to diagnose Cloud Function-side failures
            # (key + payload were verified working locally; failure is environment-specific).
            status = getattr(getattr(e, "response", None), "status_code", "n/a")
            body = getattr(getattr(e, "response", None), "text", "") or ""
            logging.warning(f"  ⚠ Briefing: Gemini failed ({type(e).__name__} status={status}), trying Groq... body[:2000]={body[:2000]!r}")
            # v0.6.113: persist the failure so the throttle survives instance
            # restarts. 429 = daily quota — long cooldown. Other failures =
            # normal 30-min throttle.
            _update_briefing_cache(was_429=(status == 429))
            _last_gemini_call_time = datetime.now(eastern)

    # Groq waterfall (OpenAI-compatible). Tries each model in GROQ_MODELS in
    # order; first one that succeeds + passes the validator wins. Voice stays
    # within the Groq lineup (no provider switch on intra-fallback), so the
    # user-perceived narrator only changes if the whole Groq layer fails.
    if GROQ_API_KEY:
        groq_briefing = _call_groq_waterfall(summary, time_context, prev_context, weather_data, eastern)
        if groq_briefing is not None:
            return groq_briefing

    # All live LLM attempts failed (or both rejected by the validator).
    # Set the throttle so we don't hammer Gemini in the next 30 min, then walk
    # the safe-fallback chain: last-good cached Gemini → deterministic template.
    from datetime import datetime
    import pytz
    _last_gemini_call_time = datetime.now(pytz.timezone("America/New_York"))

    cached = _load_cached_briefing()
    if cached and cached.get("headline"):
        # Re-validate cached against current data — old cached headline might
        # contradict today's conditions (e.g. cached during yesterday's rain).
        valid, reason = _validate_headline(cached, summary, weather_data)
        if valid:
            logging.info(f"  ↩ Briefing: using cached headline (stale rescue — both Gemini and Groq tiers failed/rejected this tick)")
            # v0.6.131: stamp `stale: True` so the sources drawer can show this
            # as a stale rescue instead of a fresh briefing. Without this flag
            # the displayed briefing looks like a normal "gemini" headline that
            # happens to be getting old, hiding the fact that the live LLM
            # pipeline silently fell back to a previous-tick cache.
            return {
                "headline": cached["headline"],
                "subheadline": cached.get("subheadline", ""),
                "cached_at": cached.get("cached_at", ""),
                "model": cached.get("model", "gemini"),
                "stale": True,
            }
        else:
            logging.warning(f"  ⊘ Briefing cached headline REJECTED ({reason}) — using template")

    logging.info(f"  ⚙ Briefing: using deterministic template")
    templated = _templated_briefing(weather_data)
    templated["cached_at"] = datetime.now(pytz.timezone("America/New_York")).isoformat()
    return templated


def apply_briefing_to_weather_data(weather_data):
    """Run generate_briefing(), store the result on weather_data['briefing'],
    record the source status (with cached_at age in minutes) on
    weather_data['sources']['gemini'], and log the elapsed time. Handles the
    failure path by setting an empty briefing placeholder + error status.
    Mutates weather_data in place; returns nothing."""
    t0 = time.time()
    try:
        briefing = generate_briefing(weather_data)
    except Exception as e:
        logging.error(f"  ⚠ Briefing generation failed: {e}")
        briefing = None
    elapsed = time.time() - t0

    if briefing:
        weather_data["briefing"] = briefing
        # Age of the cached_at timestamp (minutes from now in Eastern time)
        gemini_age = 0
        if briefing.get("cached_at"):
            try:
                cached = datetime.fromisoformat(briefing["cached_at"])
                gemini_age = round((datetime.now(pytz.timezone("America/New_York")) - cached).total_seconds() / 60, 1)
            except Exception:
                pass
        weather_data["sources"]["gemini"] = {"status": "ok", "age_minutes": gemini_age}
    else:
        weather_data.setdefault("briefing", {"headline": "", "subheadline": ""})
        weather_data["sources"]["gemini"] = {"status": "error", "age_minutes": 0}

    logging.info(f"  ⏱  Briefing AI: {elapsed:.1f}s")
