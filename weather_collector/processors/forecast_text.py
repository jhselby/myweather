"""
Generate human-readable 10-day forecast text.
Days 1-7: Rich day/night periods (14 periods) from hourly data
Days 8-10: Simple daily summaries from ECMWF daily data
Uses local time (America/New_York) to determine period boundaries.
"""
from datetime import datetime, timezone, timedelta
import re
import pytz
from .multiday import RAIN_VOTE_DAYS, mix_rain_chance
from .wind_risk import SHELTERED_LABEL, get_exposure_factor, impact_label, wind_warning_between, worry_score


WEATHER_CODES = {
    0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}



_ISO_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?")


def _extract_nws_value(nws_property, target_time):
    """Extract NWS value for a specific datetime from gridpoint property."""
    value, _hours = _extract_nws_interval(nws_property, target_time)
    return value


def _extract_nws_interval(nws_property, target_time):
    """(value, interval length in hours) of the validTime interval holding
    target_time, or (None, None). Accumulated properties (QPF) need the
    length to turn a block total into a per-hour amount."""
    # Ensure target_time is timezone-aware
    if target_time.tzinfo is None:
        target_time = target_time.replace(tzinfo=timezone.utc)
    if not nws_property or "values" not in nws_property:

        return None, None
    for entry in nws_property["values"]:
        valid_time = entry.get("validTime", "")
        if not valid_time:
            continue
        
        # Parse ISO8601 duration format: "2024-03-21T12:00:00+00:00/PT1H"
        parts = valid_time.split("/")
        if len(parts) != 2:
            continue
        
        start_str = parts[0]
        start_dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
        
        # ISO 8601 duration: PT3H, P1D, P1DT13H (11-21: day parts were read as 1 h, so long dry
        # POP / weather intervals returned None after their first hour).
        m = _ISO_DURATION.fullmatch(parts[1])
        if not m or not any(m.groups()):
            continue
        d, h, mi = (int(x or 0) for x in m.groups())
        end_dt = start_dt + timedelta(days=d, hours=h, minutes=mi)
        
        # Check if target_time falls within this interval
        if start_dt <= target_time < end_dt:
            return entry.get("value"), (end_dt - start_dt).total_seconds() / 3600.0

    return None, None

def generate_forecast_text(hourly_data, daily_data, nws_gridpoints=None, temp_bias=0, derived=None, alerts=None):
    """Generate 10-day forecast: 14 periods (days 1-7) + 3 simple dailies (days 8-10)."""
    # Handle both old format (single dict) and new format (hrrr + gfs)
    if isinstance(hourly_data, dict) and "hrrr" in hourly_data:
        hrrr_data = hourly_data["hrrr"]
        gfs_data = hourly_data["gfs"]
    else:
        # Fallback: treat as single source
        hrrr_data = hourly_data
        gfs_data = hourly_data
    
    if not hrrr_data or not daily_data:
        return []
    forecasts = []
    eastern = pytz.timezone('America/New_York')
    now_local = datetime.now(eastern)
    current_hour = now_local.hour
    
    # Determine starting period for days 1-7
    if current_hour < 18:
        start_with_day = True
    else:
        start_with_day = False  # Start with "Tonight"
    
    # Generate 14 periods (7 days × 2 periods) - rich hourly-based
    for period_num in range(14):
        is_daytime = (period_num % 2 == 0) if start_with_day else (period_num % 2 == 1)
        
        # Calculate which calendar day this period belongs to
        if start_with_day:
            current_day_offset = period_num // 2
        else:
            current_day_offset = (period_num + 1) // 2
        
        target_date = (now_local + timedelta(days=current_day_offset)).date()
        
        # Generate period name
        if period_num == 0:
            period_name = "Today" if start_with_day else "Tonight"
        elif period_num == 1:
            period_name = "Tonight" if start_with_day else target_date.strftime('%A')
        else:
            if is_daytime:
                period_name = target_date.strftime('%A')
            else:
                period_name = target_date.strftime('%A') + " Night"
        
        # Generate forecast for this period
        forecast = _generate_period_forecast(
            hrrr_data,
            gfs_data,
            target_date,
            is_daytime,
            period_name,
            eastern,
            nws_gridpoints,
            temp_bias=temp_bias if current_day_offset <= 1 else 0,
            derived=derived,
            current_day_offset=current_day_offset,
            alerts=alerts
        )
        
        if forecast:
            forecasts.append(forecast)
    
    # Generate days 8-10 from daily data (simple summaries)
    for day_offset in range(7, 10):
        target_date = (now_local + timedelta(days=day_offset)).date()
        forecast = _generate_daily_forecast(daily_data, target_date, derived=derived)
        if forecast:
            forecasts.append(forecast)
    
    return forecasts


def _generate_period_forecast(hrrr_data, gfs_data, target_date, is_daytime, period_name, eastern, nws_gridpoints=None, temp_bias=0, derived=None, current_day_offset=0, alerts=None):
    """Generate forecast for a single day or night period (days 1-7). Merges HRRR (48h) + GFS (7day)."""
    
    # Merge HRRR and GFS data - prefer HRRR when available
    hourly_data = {}
    
    # Check which source has data for this period
    hrrr_times = hrrr_data.get("times", []) if hrrr_data else []
    gfs_times = gfs_data.get("times", []) if gfs_data else []
    
    # Determine time bounds for coverage check
    if is_daytime:
        need_start = datetime.combine(target_date, datetime.min.time()).replace(hour=6, tzinfo=eastern)
        need_end = datetime.combine(target_date, datetime.min.time()).replace(hour=18, tzinfo=eastern)
    else:
        need_start = datetime.combine(target_date, datetime.min.time()).replace(hour=18, tzinfo=eastern)
        need_end = datetime.combine(target_date + timedelta(days=1), datetime.min.time()).replace(hour=6, tzinfo=eastern)
    
    # Always prefer corrected 48h data; only fall back to GFS for periods fully beyond coverage
    # Use 2-hour tolerance so corrected data is preferred when it covers most of the period
    hrrr_end = eastern.localize(datetime.fromisoformat(hrrr_times[-1])) if hrrr_times else None
    if hrrr_end and hrrr_end >= need_end - timedelta(hours=2):
        hourly_data = hrrr_data
    elif gfs_data:
        hourly_data = gfs_data
    else:
        hourly_data = {}

    # Define time bounds for the period
    if is_daytime:
        start_hour = 6
        end_hour = 18
    else:
        start_hour = 18
        end_hour = 6  # Next day
    
    # Extract hours for this period
    period_indices = []
    period_hours = []
    
    for i, time_str in enumerate(hourly_data.get('times', [])):
        dt = eastern.localize(datetime.fromisoformat(time_str))
        
        # Check if this hour belongs to our period
        if is_daytime:
            # Daytime: 6 AM - 6 PM on target_date
            if dt.date() == target_date and start_hour <= dt.hour < end_hour:
                period_indices.append(i)
                period_hours.append(dt.hour)
        else:
            # Nighttime: 6 PM on target_date through 6 AM next day
            if dt.date() == target_date and dt.hour >= start_hour:
                period_indices.append(i)
                period_hours.append(dt.hour)
            elif dt.date() == target_date + timedelta(days=1) and dt.hour < end_hour:
                period_indices.append(i)
                period_hours.append(dt.hour)
    
    if not period_indices:
        return None

    # Guard: when both HRRR + GFS fail and we fall back to a partial cached
    # hourly block, period_indices may point past the end of the trimmed
    # arrays. Trim to the shortest required array's length so we don't crash
    # the whole collector run on a partial cache. If nothing usable survives,
    # bail and let the caller skip this period.
    required = ('temperature', 'apparent_temperature', 'wind_speed',
                'wind_gusts', 'wind_direction',
                'precipitation_probability', 'weather_code')
    safe_len = min((len(hourly_data.get(k) or []) for k in required), default=0)
    paired = [(i, h) for i, h in zip(period_indices, period_hours) if i < safe_len]
    if not paired:
        return None
    period_indices = [i for i, _ in paired]
    period_hours = [h for _, h in paired]

    # Extract data for this period
    temps = [hourly_data['temperature'][i] for i in period_indices]
    
    # Override with NWS temperatures if available (NBM is more accurate than GFS)
    if nws_gridpoints and "temperature" in nws_gridpoints:
        nws_temps = []
        for i in period_indices:
            time_str = hourly_data.get("times", [])[i]
            dt = eastern.localize(datetime.fromisoformat(time_str)).astimezone(pytz.utc)
            nws_temp = _extract_nws_value(nws_gridpoints["temperature"], dt)
            if nws_temp is not None:
                # NWS returns Celsius, convert to Fahrenheit
                nws_temps.append(nws_temp * 9/5 + 32)
            else:
                nws_temps.append(temps[len(nws_temps)])  # Fallback to GFS
        if nws_temps:
            temps = nws_temps
    apparent_temps = [hourly_data['apparent_temperature'][i] for i in period_indices]
    wind_speeds = [hourly_data['wind_speed'][i] for i in period_indices]
    wind_gusts = [hourly_data['wind_gusts'][i] for i in period_indices]
    wind_directions = [hourly_data["wind_direction"][i] for i in period_indices]
    
    precip_types = [
        hourly_data.get("surface_precip_type", hourly_data.get("col_precip_type_850mb", []))[i] 
        if i < len(hourly_data.get("surface_precip_type", hourly_data.get("col_precip_type_850mb", []))) 
        else None 
        for i in period_indices
    ]
    precip_probs = [hourly_data["precipitation_probability"][i] for i in period_indices]
    # v0.7.256: days 2-6 average the PoP with the share of models calling for rain. Done on the hours, so the %, the words and the
    # icon all follow one number. precip_probability_own keeps the replaced value for grading.
    own_max_pop = max((p for p in precip_probs if p is not None), default=0)
    if (derived or {}).get("card_rain_vote_serve") and current_day_offset in RAIN_VOTE_DAYS:
        precip_probs = mix_rain_chance(precip_probs, derived["card_rain_vote"].get(f"{target_date.isoformat()}|{'day' if is_daytime else 'night'}"))
    weather_codes = [hourly_data["weather_code"][i] for i in period_indices]
    # Prefer solar-derived cloud cover when present (catches model
    # contradictions like "100% cloud_cover + 600 W/m² direct_radiation").
    # Falls back to raw cloud_cover for nighttime hours where
    # transmissivity is undefined. Built in current_derived.py.
    _solar_cc = (derived or {}).get("forecast_cloud_cover_solar") or []
    cloud_cover = [
        (_solar_cc[i] if i < len(_solar_cc) and _solar_cc[i] is not None
         else hourly_data["cloud_cover"][i])
        for i in period_indices
    ]
    # Fallback: infer precip type from weather_code if col_precip_type_850mb is None
    weather_codes_list = [hourly_data["weather_code"][i] for i in period_indices]
    for idx, ptype in enumerate(precip_types):
        if ptype is None and weather_codes_list[idx] is not None:
            code = weather_codes_list[idx]
            if code in [61, 63, 65, 80, 81, 82]:  # Rain
                precip_types[idx] = "rain"
            elif code in [71, 73, 75, 77, 85, 86]:  # Snow
                precip_types[idx] = "snow"
            elif code in [66, 67]:  # Freezing rain
                precip_types[idx] = "freezing rain"
            elif code in [56, 57]:  # Freezing drizzle
                precip_types[idx] = "freezing drizzle"
            elif code in [51, 53, 55]:  # Drizzle
                precip_types[idx] = "drizzle"
    
    # Override with NWS weather conditions if available (NBM is more accurate)
    if nws_gridpoints and "weather" in nws_gridpoints:
        for idx, i in enumerate(period_indices):
            time_str = hourly_data.get("times", [])[i]
            dt = eastern.localize(datetime.fromisoformat(time_str)).astimezone(pytz.utc)
            nws_weather = _extract_nws_value(nws_gridpoints["weather"], dt)
            if nws_weather and isinstance(nws_weather, list):
                # NWS weather is array of conditions - check for rain/snow mix
                has_rain = False
                has_snow = False
                for condition in nws_weather:
                    weather_type = condition.get("weather")
                    if weather_type is None:
                        continue
                    weather_lower = weather_type.lower()
                    if "snow" in weather_lower:
                        has_snow = True
                    if "rain" in weather_lower:
                        has_rain = True
                    if "freezing" in weather_lower:
                        precip_types[idx] = "freezing rain"
                        break
                else:
                    # No freezing, check for mix or single type
                    if has_rain and has_snow:
                        precip_types[idx] = "mixed"
                    elif has_snow:
                        precip_types[idx] = "snow"
                    elif has_rain:
                        precip_types[idx] = "rain"
    
    # Temperature (high for day, low for night)
    if is_daytime:
        temp = max([t for t in temps if t is not None]) if any(t is not None for t in temps) else None
        temp_label = "High"
    else:
        temp = min([t for t in temps if t is not None]) if any(t is not None for t in temps) else None
        temp_label = "Low"
    
    feels_like_low = min([t for t in apparent_temps if t is not None]) if any(t is not None for t in apparent_temps) else None
    
    # Find timing of high/low temperature
    if is_daytime:
        temp_hour_idx = temps.index(max(temps))
    else:
        temp_hour_idx = temps.index(min(temps))
    temp_hour = period_hours[temp_hour_idx]
    # Use derived corrected high/low for today/tomorrow (single source of truth)
    _ms_tom = ((derived or {}).get("multiday_serve") or {}).get(target_date.isoformat(), {}) if current_day_offset == 1 and not is_daytime else {}
    if _ms_tom.get("lo") is not None:
        temp = _ms_tom["lo"]   # v0.7.204: tomorrow night's overnight low (processors/multiday.py)
    elif derived and current_day_offset <= 1:
        if is_daytime:
            _key = "today_high" if current_day_offset == 0 else "tomorrow_high"
            if derived.get(_key) is not None:
                temp = derived[_key]
        else:
            # v0.7.205: "Tonight" is the overnight low (processors/multiday.overnight_lows), not the calendar-day minimum.
            _key = "today_low" if current_day_offset == 0 else "tomorrow_low"
            if current_day_offset == 0 and derived.get("tonight_low") is not None:
                _key = "tonight_low"
            if derived.get(_key) is not None:
                temp = derived[_key]
    elif ((derived or {}).get("multiday_serve") or {}).get(target_date.isoformat(), {}).get("hi" if is_daytime else "lo") is not None:
        # v0.7.203: days 2-5 highs / 2-4 lows = mean of five debiased models (processors/multiday.py), not weather.gov's hourly max/min.
        temp = derived["multiday_serve"][target_date.isoformat()]["hi" if is_daytime else "lo"]
    elif temp_bias:
        temp = temp + temp_bias
    
    def format_temp_time(h):
        if h == 0: return "midnight"
        elif h == 12: return "noon"
        elif h < 12: return f"{h}am"
        else: return f"{h-12}pm"
    
    
    # Build NWS-style flowing narrative
    narrative_parts = []
    
    # Get wind stats and direction
    max_gust = max([g for g in wind_gusts if g is not None]) if any(g is not None for g in wind_gusts) else None
    valid_winds = [w for w in wind_speeds if w is not None]; avg_wind = sum(valid_winds) / len(valid_winds) if valid_winds else None
    min_wind = min([w for w in wind_speeds if w is not None]) if any(w is not None for w in wind_speeds) else None
    max_wind = max([w for w in wind_speeds if w is not None]) if any(w is not None for w in wind_speeds) else None
    
    from collections import Counter
    dir_counts = Counter(wind_directions)
    dominant_dir = dir_counts.most_common(1)[0][0] if dir_counts else None
    
    def degrees_to_compass(deg, full=False):
        if deg is None: return ""
        dirs_short = ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"]
        dirs_full = ["north","north-northeast","northeast","east-northeast","east","east-southeast","southeast","south-southeast",
                     "south","south-southwest","southwest","west-southwest","west","west-northwest","northwest","north-northwest"]
        idx = int((deg + 11.25) / 22.5) % 16
        return dirs_full[idx].capitalize() if full else dirs_short[idx]
    
    wind_dir_short = degrees_to_compass(dominant_dir, full=False)
    wind_dir_full = degrees_to_compass(dominant_dir, full=True)
    

    # Check for fog first
    has_fog = any(code in [45, 48] for code in weather_codes)
    
    # Sky condition (cloud-based only - fog removed from this function)
    sky_narrative = _build_sky_narrative(cloud_cover, weather_codes, period_hours, skip_fog=True)
    
    # Precipitation
    precip_narrative = _build_precip_narrative(precip_probs, precip_types, period_hours, temps)
    
    # Build main sentence: precip priority, then sky, fog as modifier
    # Suppress contradictory sky descriptions during heavy precip
    max_precip_prob = max([p for p in precip_probs if p is not None]) if any(p is not None for p in precip_probs) else 0
    if precip_narrative:
        if max_precip_prob >= 70:
            # Heavy precip — sky is implied, don't say "partly cloudy" during rain
            main_sent = f"{precip_narrative.capitalize()}"
        else:
            main_sent = f"{precip_narrative.capitalize()}. {sky_narrative.capitalize()}"
        if has_fog:
            main_sent = main_sent.rstrip(".") + ", with areas of fog."
    else:
        main_sent = sky_narrative.capitalize()
        if has_fog:
            valid_clouds = [c for c in cloud_cover if c is not None]; avg_clouds = sum(valid_clouds) / len(valid_clouds) if valid_clouds else 0
            if avg_clouds > 80:
                main_sent = "Foggy and " + main_sent.lower()
            else:
                main_sent = main_sent.rstrip(".") + ", with areas of fog."
    
    # Add temperature with timing
    mid_period = len(period_hours) // 2
    temp_position = period_hours.index(temp_hour) if temp_hour in period_hours else mid_period
    
    # Only add timing if temp occurs notably early or late in period
    # Skip timing for GFS days (3h resolution = false precision)
    temp_timing = ""
    if is_daytime:
        if current_day_offset <= 2 and temp_position > len(period_hours) * 0.6 and temp_hour >= 14:
            temp_timing = f" around {format_temp_time(temp_hour)}"
        main_sent = main_sent.rstrip(".") + f", with a high near {round(temp)}{temp_timing}."
    else:
        if temp_position < len(period_hours) * 0.3:
            temp_timing = f" in the evening"
        # "toward morning" is almost always true for lows — only mention evening
        main_sent = main_sent.rstrip(".") + f", with a low around {round(temp)}{temp_timing}."
    
    narrative_parts.append(main_sent)
    
    # Wind impact at the cove (exposure-adjusted) — compute before narrative
    _peak_wind = max_gust if max_gust and max_gust > (avg_wind or 0) else (avg_wind or 0)
    _exp = get_exposure_factor(dominant_dir) if dominant_dir is not None else 0.5
    _wscore = worry_score(_peak_wind, _exp)
    _p0 = eastern.localize(datetime.combine(target_date, datetime.min.time()).replace(hour=6 if is_daytime else 18))
    _p0 = max(_p0, datetime.now(eastern)) if current_day_offset == 0 else _p0
    _p1 = eastern.localize(datetime.combine(target_date, datetime.min.time()).replace(hour=18)) if is_daytime \
        else eastern.localize(datetime.combine(target_date + timedelta(days=1), datetime.min.time()).replace(hour=6))
    _wlabel = impact_label(round(_wscore), max_gust, wind_warning_between(alerts, _p0, _p1))   # v0.7.247

    # Build raw wind detail string (used in both narrative and wind_full)
    _raw_detail = ""
    if (avg_wind and avg_wind > 3) or (max_gust and max_gust > 15):
        if min_wind is not None and max_wind is not None and min_wind < max_wind - 3:
            _raw_detail = f"{wind_dir_full.lower()} wind {int(min_wind)} to {int(max_wind)} mph"
        else:
            _aw = avg_wind if avg_wind else max_gust
            _raw_detail = f"{wind_dir_full.lower()} wind around {int(_aw)} mph"
        if max_gust is not None and avg_wind is not None and max_gust > avg_wind + 8:
            _raw_detail += f", with gusts as high as {int(max_gust)} mph"

    # Wind sentence — exposure-aware narrative
    _notable_raw = (max_gust and max_gust >= 25) or (avg_wind and avg_wind > 12)
    if _wlabel in ("Windy", "Very windy"):
        # High impact — lead with impact, emphasize gusts over sustained
        if max_gust and max_gust > (avg_wind or 0) + 5:
            wind_sent = f"{_wlabel} at the cove, {wind_dir_full.lower()} gusts to {int(max_gust)} mph."
        elif _raw_detail:
            wind_sent = f"{_wlabel} at the cove, {_raw_detail}."
        else:
            wind_sent = f"{_wlabel} at the cove."
        narrative_parts.append(wind_sent)
    elif _wlabel == "Breezy":
        # Breezy — lead with gusts to avoid "breezy + 3 mph" contradiction
        if max_gust and max_gust > (avg_wind or 0) + 5:
            wind_sent = f"Breezy at the cove, {wind_dir_full.lower()} gusts to {int(max_gust)} mph."
        elif _raw_detail:
            wind_sent = f"Breezy at the cove, {_raw_detail}."
        else:
            wind_sent = "Breezy at the cove."
        narrative_parts.append(wind_sent)
    elif _wlabel == SHELTERED_LABEL:
        # Storm wind from a sheltered side (v0.7.247): lead with the gusts, never "calm"
        _gust_part = f"gusts to {int(max_gust)} mph" if max_gust else "wind"
        wind_sent = f"{wind_dir_full} {_gust_part}, partly sheltered at the cove."
        narrative_parts.append(wind_sent)
    elif _notable_raw and _wlabel in ("Calm", "Light winds") and _exp < 0.5:
        # High raw wind but sheltered — explain the contrast
        _gust_part = f"gusts to {int(max_gust)} mph" if max_gust and max_gust >= 25 else _raw_detail
        wind_sent = f"Calm at the cove despite {wind_dir_full.lower()} {_gust_part}."
        narrative_parts.append(wind_sent)
    elif _raw_detail:
        # Normal wind — just report the raw detail, no label prefix
        wind_sent = f"{_raw_detail.capitalize()}."
        narrative_parts.append(wind_sent)
    else:
        wind_sent = ""

    # Build wind_full for structured data
    if (avg_wind and avg_wind > 3) or (max_gust and max_gust > 15):
        wind_full_val = f"{int(avg_wind)} mph {wind_dir_short}"
        if max_gust is not None and avg_wind is not None and max_gust > avg_wind + 8:
            wind_full_val += f", gusts {int(max_gust)} mph"
    else:
        wind_full_val = ""
    
    # Wind chill note
    if feels_like_low is not None and feels_like_low < 25 and feels_like_low < temp - 8:
        narrative_parts.append(f"Wind chill values as low as {int(feels_like_low)}.")

    return {
        "period_name": period_name,
        "date": target_date.isoformat(),
        "is_daytime": is_daytime,
        "text": " ".join(narrative_parts),
        "temperature": round(temp),
        "wind_speed": f"{int(avg_wind)} mph" if avg_wind and avg_wind > 3 else "",
        "wind_direction": wind_dir_short if avg_wind and avg_wind > 3 else "",
        "wind_full": wind_full_val,
        "wind_worry_score": round(_wscore, 1),
        "wind_worry_label": _wlabel,
        "wind_exposure_factor": round(_exp, 2),
        "precip_probability": round(max_precip_prob),
        "precip_probability_own": round(own_max_pop)
    }
def _generate_daily_forecast(daily_data, target_date, derived=None):
    """Generate simple daily summary from ECMWF data (days 8-10)."""
    
    # Find matching day in daily data
    daily_times = daily_data.get('time', [])
    day_index = None
    for i, date_str in enumerate(daily_times):
        if date_str == target_date.isoformat():
            day_index = i
            break
    
    if day_index is None:
        return None
    
    high = daily_data['temperature_max'][day_index]
    low = daily_data['temperature_min'][day_index]

    if high is None or low is None:
        return None

    # Override with corrected derived values (single source of truth)
    if derived:
        from datetime import datetime, timedelta
        import pytz
        eastern = pytz.timezone("America/New_York")
        now = datetime.now(eastern)
        today_str = now.strftime("%Y-%m-%d")
        tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")
        target_str = target_date.isoformat()

        if target_str == today_str:
            high = derived.get("today_high", high)
            low  = derived.get("today_low", low)
        elif target_str == tomorrow_str:
            high = derived.get("tomorrow_high", high)
            low  = derived.get("tomorrow_low", low)
        # v0.7.204: days 7-9 high/low = raw NBM (processors/multiday.py), not raw ECMWF (inland cell; NBM highs +20-26% at d5-7).
        _ms = (derived.get("multiday_serve") or {}).get(target_str) or {}
        high = _ms.get("hi", high)
        low = _ms.get("lo", low)
    # Open-Meteo can return null for a single day (10-15 overnight: 34 crashed runs).
    precip_prob = daily_data.get('precipitation_probability_max', [0] * len(daily_times))[day_index] or 0
    wind_max = daily_data.get('wind_speed_max', [0] * len(daily_times))[day_index] or 0
    
    parts = []
    
    # Sky condition from weather code
    _wcode = daily_data.get('weather_code', [])
    _sky = None
    if day_index < len(_wcode) and _wcode[day_index] is not None:
        code = _wcode[day_index]
        if code <= 1:
            _sky = "Sunny"
        elif code == 2:
            _sky = "Partly cloudy"
        elif code == 3:
            _sky = "Cloudy"
        elif code in [45, 48]:
            _sky = "Foggy"
        # Skip sky for precip codes — precip sentence covers it
    
    if _sky and (precip_prob <= 30):
        parts.append(f"{_sky}.")
    
    # Temperature
    parts.append(f"High {round(high)}°F, low {round(low)}°F.")
    
    # Precipitation
    if precip_prob > 0:
        precip_word = "rain"
        if low is not None and low < 32:
            precip_word = "snow"
        elif low is not None and low < 36:
            precip_word = "rain and snow"
        if precip_prob > 60:
            parts.append(f"{precip_word.capitalize()} likely ({int(precip_prob)}%).")
        elif precip_prob > 30:
            parts.append(f"Chance of {precip_word} ({int(precip_prob)}%).")
    
    # Wind — use gusts if available
    _gusts_max = daily_data.get('wind_gusts_max', [])
    _gust = _gusts_max[day_index] if day_index < len(_gusts_max) else None
    if _gust and _gust > 25:
        parts.append(f"Windy, gusts to {int(_gust)} mph.")
    elif wind_max > 20:
        parts.append(f"Windy, gusts to {int(wind_max)} mph.")
    elif wind_max > 12:
        parts.append(f"Breezy, winds to {int(wind_max)} mph.")
    
    return {
        'period_name': target_date.strftime('%A'),
        'date': target_date.isoformat(),
        'is_simple_daily': True,
        'text': ' '.join(parts),
        'temperature': round(high),
        'low_temp': round(low),
        'precip_probability': round(precip_prob)
    }



def _build_sky_narrative(cloud_cover, weather_codes, hours, skip_fog=False):
    """Generate sky condition narrative for a period."""
    if not cloud_cover:
        return None
    
    # Check for significant weather first
    has_fog = any(code in [45, 48] for code in weather_codes)
    has_storms = any(code >= 95 for code in weather_codes if code is not None)
    
    if has_storms:
        return "thunderstorms"
    
    # Split into morning (6am-12pm) and afternoon (12pm-6pm) for daytime periods
    morning_indices = [i for i, h in enumerate(hours) if 6 <= h < 12]
    afternoon_indices = [i for i, h in enumerate(hours) if 12 <= h < 18]
    
    def avg_clouds(indices):
        if not indices:
            return None
        return sum(cloud_cover[i] for i in indices if cloud_cover[i] is not None) / len([i for i in indices if cloud_cover[i] is not None]) if any(cloud_cover[i] is not None for i in indices) else 0
    
    def describe_sky(avg_cloud, hour):
        if avg_cloud is None:
            return None
        # Daytime vs nighttime descriptions
        is_day = 6 <= hour < 18
        if avg_cloud < 25:
            return "sunny" if is_day else "clear"
        elif avg_cloud < 50:
            return "mostly sunny" if is_day else "mostly clear"
        elif avg_cloud < 75:
            return "partly cloudy"
        elif avg_cloud < 88:
            return "mostly cloudy"
        else:
            return "overcast"
    
    morning_avg = avg_clouds(morning_indices)
    afternoon_avg = avg_clouds(afternoon_indices)
    
    # Build narrative based on trend
    if morning_avg is not None and afternoon_avg is not None:
        # Both periods exist - check for significant change
        if abs(afternoon_avg - morning_avg) < 20:
            # Steady conditions - use afternoon
            result = describe_sky(afternoon_avg, 14).capitalize()
        elif afternoon_avg > morning_avg + 20:
            # Increasing clouds
            morning_desc = describe_sky(morning_avg, 9)
            result = f"{morning_desc.capitalize()}, then becoming cloudy"
        else:
            # Decreasing clouds (like today!)
            morning_desc = describe_sky(morning_avg, 9)
            afternoon_desc = describe_sky(afternoon_avg, 14)
            result = f"{morning_desc.capitalize()}, then {afternoon_desc}"
    elif morning_avg is not None:
        result = describe_sky(morning_avg, 9).capitalize()
    elif afternoon_avg is not None:
        result = describe_sky(afternoon_avg, 14).capitalize()
    else:
        # Fallback to overall average
        valid_clouds = [c for c in cloud_cover if c is not None]; avg_clouds = sum(valid_clouds) / len(valid_clouds) if valid_clouds else 0
        result = describe_sky(avg_clouds, hours[0] if hours else 12).capitalize()
    
    # Skip fog if requested (handled by caller)
    if not skip_fog and has_fog:
        valid_clouds = [c for c in cloud_cover if c is not None]; avg_all = sum(valid_clouds) / len(valid_clouds) if valid_clouds else 0
        if avg_all > 80:
            result = "foggy and " + result.lower()
        else:
            result = result + ", with areas of fog"
    
    return result

def _build_precip_narrative(precip_probs, precip_types, hours, surface_temps):
    """Generate precipitation narrative for a period."""
    if not precip_probs:
        return None
    
    max_prob = max([p for p in precip_probs if p is not None]) if any(p is not None for p in precip_probs) else 0
    
    if max_prob < 20:
        return None
    
    
    # Calculate average surface temp during precipitation
    high_prob_indices = [i for i, p in enumerate(precip_probs) if p > 50]
    if high_prob_indices and surface_temps:
        valid_temps = [surface_temps[i] for i in high_prob_indices if surface_temps[i] is not None]; avg_surface_temp = sum(valid_temps) / len(valid_temps) if valid_temps else None
    elif surface_temps:
        valid_temps = [t for t in surface_temps if t is not None]; avg_surface_temp = sum(valid_temps) / len(valid_temps) if valid_temps else None
    else:
        avg_surface_temp = None
    # Determine precipitation type
    precip_type_counts = {}
    frozen_keywords = ["snow", "mixed", "ice", "freezing", "sleet"]
    for ptype in precip_types:
        # Physical reality check: override 850mb classification if surface temp makes it impossible
        if ptype and avg_surface_temp is not None:
            ptype_lower = str(ptype).lower()
            if avg_surface_temp > 40 and any(k in ptype_lower for k in frozen_keywords):
                ptype = "Rain"  # No frozen precip reaching surface above 40°F
            elif avg_surface_temp > 35 and any(k in ptype_lower for k in ["snow", "ice", "sleet"]):
                ptype = "Mixed"  # Marginal zone: snow melts, freezing rain possible
            elif avg_surface_temp < 34 and ptype_lower == "rain":
                ptype = "Mixed"  # May be mixed near freezing
        if ptype:
            precip_type_counts[ptype] = precip_type_counts.get(ptype, 0) + 1
    
    if not precip_type_counts:
        precip_desc = "rain" if avg_surface_temp is not None and avg_surface_temp > 40 else "rain or snow"
    else:
        dominant_type = max(precip_type_counts, key=precip_type_counts.get)
        precip_desc = "mixed rain and snow" if dominant_type.lower() == "mixed" else dominant_type
    
    # Build likelihood phrase (lowercase, no period)
    if max_prob >= 90:
        likelihood = f"{precip_desc}"
    elif max_prob > 70:
        likelihood = f"{precip_desc} likely"
    elif max_prob >= 25:  # NWS wording: slight chance ~20%, chance 30-50% (was > 50 until v0.7.257)
        likelihood = f"chance of {precip_desc}"
    else:
        likelihood = f"slight chance of {precip_desc}"
    # Add timing if precipitation occurs during specific hours
    timing = None
    high_prob_indices = [i for i, p in enumerate(precip_probs) if p > 50]
    
    if high_prob_indices and len(high_prob_indices) < len(precip_probs) * 0.7:
        # Precip is concentrated in part of the period
        start_hour = hours[high_prob_indices[0]]
        end_hour = hours[high_prob_indices[-1]]
        
        def format_time(h):
            if h == 0: return "midnight"
            elif h == 12: return "noon"
            elif h < 12: return f"{h}am"
            else: return f"{h-12}pm"
        
        if len(high_prob_indices) <= 2:
            # Short window
            if start_hour == end_hour:
                timing = f" around {format_time(start_hour)}"
            else:
                timing = f" between {format_time(start_hour)} and {format_time(end_hour)}"
        elif high_prob_indices[0] > len(hours) // 2:
            timing = f" after {format_time(start_hour)}"
        elif high_prob_indices[-1] < len(hours) // 2:
            timing = f" before {format_time(end_hour)}"
    
    if timing:
        likelihood = likelihood + timing
    return likelihood


def _format_hour(hour_index):
    """Convert 0-23 hour index to 12-hour format."""
    if hour_index == 0:
        return "12 AM"
    elif hour_index < 12:
        return f"{hour_index} AM"
    elif hour_index == 12:
        return "12 PM"
    else:
        return f"{hour_index - 12} PM"
