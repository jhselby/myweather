// ======================================================
// Pressure alarm + Storm mode
// ======================================================
// Two related displays that both react to the collector's derived
// alarm fields, plus other signals (wind, precip type, lightning):
//
//   renderPressureAlarm(data) — paints the #pressureAlarmBanner with the
//     collector's pressure_alarm classification ("falling"/etc.) or a
//     dim "Pressure: Normal (+0.2 hPa)" line when no alarm is firing.
//
//   renderStormMode(data) — builds the composite stormFlags list
//     (pressure dropping, approaching trough, high gusts, frozen precip
//     likely, heavy rain, lightning), stores it on window for briefing
//     consumption, re-renders the briefing, and toggles the colored dot
//     on the alert badge.
//
// Both depend on the renderBriefing() function from js/briefing.js
// being globally available (only renderStormMode actually calls it).

function renderPressureAlarm(data) {
  const alarmBanner = document.getElementById("pressureAlarmBanner");
  if (!alarmBanner) return;
  const der = data.derived || {};
  const alarm      = der.pressure_alarm;
  const alarmLabel = der.pressure_alarm_label;
  if (alarm && alarmLabel) {
    alarmBanner.textContent  = alarmLabel;
    alarmBanner.className    = `pressure-alarm ${alarm}`;
    alarmBanner.style.display = "";
  } else {
    const tend = der.best_pressure_tend;
    const src  = der.best_pressure_tend_src ?? "model";
    const sign = tend != null && tend > 0 ? "+" : "";
    const tendStr = tend != null ? ` (${sign}${tend.toFixed(1)} hPa, ${src})` : "";
    alarmBanner.textContent  = `Pressure: Normal${tendStr}`;
    alarmBanner.className    = "pressure-alarm";
    alarmBanner.style.display = "";
    alarmBanner.style.background = "rgba(255,255,255,0.04)";
    alarmBanner.style.border = "1px solid rgba(255,255,255,0.08)";
    alarmBanner.style.color  = "rgba(255,255,255,0.45)";
  }
}

// Precip flags look only at hours still ahead. The daily totals cover the whole
// calendar day, so after a wet morning they kept warning about rain that had
// already fallen (12-25). The type comes from the wet hours, not from the
// current wet bulb, which reads "snow" on any cold dry evening.
function upcomingPrecipFlags(data, now = Date.now()) {
  const h = data.hourly || {};
  let total = 0, popMax = 0;
  const frozen = new Set();
  (h.times || []).forEach((time, i) => {
    const ahead = new Date(time).getTime() - now;
    if (!(ahead > -3600e3 && ahead <= 23 * 3600e3)) return;
    const amount = h.precipitation?.[i] ?? 0;
    const pop = h.precipitation_probability?.[i] ?? 0;
    const type = h.surface_precip_type?.[i];
    total += amount;
    popMax = Math.max(popMax, pop);
    if (amount >= 0.01 && pop >= 60 && type && type !== "rain") frozen.add(type);
  });
  const names = { snow: "Snow", freezing_rain: "Freezing rain", sleet: "Sleet", mixed: "Mixed precip" };
  const flags = [...frozen].map(t => `${names[t] || t} likely`);
  if (popMax >= 60 && total >= 0.5 && !frozen.has("snow")) {
    flags.push(`Heavy rain expected — ${total.toFixed(1)}" in 24h`);
  }
  return flags;
}

// Right Now's rain line: the chance and type over the same next 24 hours as the flags above (was the whole
// calendar day, so it read "Rain 100%" after the rain had ended).
function upcomingPrecip(data, now = Date.now()) {
  const h = data.hourly || {};
  const names = { rain: "Rain", snow: "Snow", freezing_rain: "Freezing Rain", sleet: "Sleet", mixed: "Mixed" };
  let popMax = null, typePop = 0, type = null, thunder = false;
  (h.times || []).forEach((time, i) => {
    const ahead = new Date(time).getTime() - now;
    if (!(ahead > -3600e3 && ahead <= 23 * 3600e3)) return;
    const pop = h.precipitation_probability?.[i];
    if (pop == null) return;
    popMax = Math.max(popMax ?? 0, pop);
    if ((h.weather_code?.[i] ?? 0) >= 95 && pop >= 20) thunder = true;
    if ((h.precipitation?.[i] ?? 0) >= 0.01 && pop >= 20 && pop > typePop) {
      typePop = pop;
      type = names[h.surface_precip_type?.[i]] || "Rain";
    }
  });
  return { popMax, type: thunder ? "Thunderstorm" : type };
}

function renderStormMode(data) {
  const der = data.derived || {};
  const stormFlags = [];

  if (der.pressure_alarm === "falling") stormFlags.push("Pressure dropping");
  if (der.trough_signal === "Approaching") stormFlags.push("Weather system approaching");

  const gustWorry = (data.wind_risk?.gust?.level ?? "");
  if (["High","Extreme"].includes(gustWorry)) stormFlags.push(`${gustWorry} wind gusts expected`);

  stormFlags.push(...upcomingPrecipFlags(data));

  const tempestStations = data.tempest?.stations || [];
  const lightningCount1hr = Math.max(0, ...tempestStations.map(st => st.lightning_count_1hr || 0));
  const lightningDists = tempestStations.map(st => st.lightning_last_distance_km).filter(d => d != null && d > 0);
  const lightningMinDist = lightningDists.length > 0 ? Math.min(...lightningDists) : null;
  const lightningActive = lightningCount1hr >= 3 || (lightningCount1hr >= 1 && lightningMinDist != null && lightningMinDist <= 20);
  if (lightningActive) {
    stormFlags.push(`Lightning detected — ${lightningCount1hr} strike${lightningCount1hr !== 1 ? "s" : ""} in past hour`);
  }
  window.__lightningStrike = lightningActive ? { count: lightningCount1hr, distKm: lightningMinDist } : null;

  // Publish storm flags + refresh briefing so it can render them
  window.__stormFlags = stormFlags;
  renderBriefing(data);

  // Toggle the colored dot on the always-visible alert badge
  const badge = document.getElementById("alertBadge");
  if (badge) {
    const dot = badge.querySelector(".alert-badge-dot");
    const container = document.getElementById("alertsContainer");
    const hasAlerts = container && container.innerHTML.trim().length > 0;
    const hasStorm = stormFlags.length >= 2;
    if (dot) dot.style.display = (hasAlerts || hasStorm || !!window.__lightningStrike || !!window.__thunderstorm) ? "" : "none";
  }
}
