# Served path: field × lead → recipe

Built 12-15 (v0.7.208) from the code and checked against the live 10:17 ET tick (`forecast_log.json`, last snapshot:
`{f}_applied` / `{f}_selector_source` per lead). Switches live in `weather_collector/data/urma_blend_serve.json`; as of 12-30 three are off (`serve_t_short`, `serve_h_short`, `serve_wind_cal_speed`).
This is the spec for `serve.py`: one table that says, per field and lead band, what users see and what it falls back to.

**Inputs named below:** raw HRRR = `{f}_l1`; raw NBM = `{f}_raw_nbm` (nbm-ingester); weather.gov = `{f}_nws` (NWS gridpoints);
ECMWF = Open-Meteo IFS hourly; "cascade" = HRRR L2 station bias → L3/L4 decay tables → L5/L6 (`decay_apply`, `solar_correction`,
`cloud_saturation_correction`); "field tblend" = `terminal_static_blend.field_weight`: w·HRRR cascade + w_n·NBM (l3_nbm/l2_nbm/raw)
+ w_e·ECMWF, weights from `terminal_blend_field_curated.json` (refit daily; stale > 3 d → off).
"urmab" = `urma_blend_shadow.stamp`: weighted sum of (raw HRRR, raw NBM, ECMWF) each minus its trailing URMA bias, weights per band
from `urma_blend_shadow_curated.json` (refit daily; stale > 4 d → not stamped).

## Hourly forecast (0-47 h)

| Field | Lead | Served (live) | Falls back to, when an input is missing | Switch | Code |
|---|---|---|---|---|---|
| t | 0-1 | field tblend (live w: HRRR cascade 0.95, ECMWF 0.05) | per-cell blend → selector → HRRR cascade | — | forecast_snapshot.py:1231 |
| t | 2-5 | t_l2amp (field tblend + 1.0 × L2 station delta); t_urmab here is off since v0.7.215 | field tblend | serve_t_l2amp (serve_t_short off) | urma_blend_shadow.py:142 |
| t | 6-47 | t_urmab + 0.5 × residual model (gradient-boosted trees, runtime table t_resid_gbm.json refit nightly by the refitter, off when > 4 d old; clamp ±6 °F; v0.7.222/225) | t_urmab → field tblend | serve_t_gbm (falls back to serve) | t_resid_gbm.py |
| dp | 0-47 | dp_urmab (weights only, no bias term) | Magnus(t, h) of the field blends → selector | serve_dp_short / serve_dp / serve_dp_long | urma_blend_shadow.py:186 |
| h | 0-1 | field tblend (HRRR cascade + NBM, weights by valid-hour block) | selector | — | forecast_snapshot.py:1231 |
| h | 6-47 | the 2-47 row's value + 0.5 × residual model (h_resid_gbm.json, refit nightly, off when > 4 d old; clamp ±15; v0.7.238) | the 2-47 row | serve_h_gbm | h_resid_gbm.py |
| h | 2-47 | mean(field tblend h, weather.gov h), only on hours whose dp is dp_urmab | h rebuilt from (t, dp) after the snapshot (`recompute_derived_moisture_arrays`) | serve_h_short (2-5, off since v0.7.233) / serve_h | urma_blend_shadow.py:546 |
| ws | 0-47 | ws_urmab (HRRR/NBM/ECMWF weights, no bias) | 6-23 h: raw NBM (`apply_ws`); 0-5 and 24-47 h: field tblend | serve_ws_short / _mid / _12 / _long (+ serve_ws) | urma_blend_shadow.py:272-414 |
| wg | 2-47 | 0-47 row + 0.5 × residual model, open wind directions only, floored at ws (wg_resid_gbm.json, refit nightly; clamp ±10 mph; v0.7.243) | 0-47 row | serve_wg_gbm | wg_resid_gbm.py |
| wg | 0-47 | max(raw NBM gust, served ws) | field tblend | serve_wg | urma_blend_shadow.py:580 |
| wd | 0-47 | circular mean(weather.gov, raw NBM, ECMWF); the ones present (ECMWF under serve_wd_ecmwf, v0.7.218) | selector (wdp / L3_NBM) | serve_wd_short (0-1) / serve_wd / serve_wd_ecmwf | urma_blend_shadow.py:499 |
| pp | 0-11 | Platt(raw HRRR pp), (a, b) per band in the serve doc | raw HRRR pp | serve_pp_cal | urma_blend_shadow.py:649 |
| pp | 12-19 | mean(Platt(raw HRRR pp), logistic(HRRR, ECMWF precip), weather.gov); table pp_ecmwf | Platt(raw HRRR pp) | serve_pp_ecmwf | urma_blend_shadow.py:apply_pp_ecmwf |
| pp | 20-27 | linear ramp from Platt (12-23 h curve) to the 3-way mean | whichever of the two fired | serve_pp_seam | urma_blend_shadow.py:676 |
| pp | 28-47 | mean(raw HRRR, weather.gov, raw NBM); NBM dropped when > 60 pts off | mean(HRRR, weather.gov) → raw HRRR | serve_pp_long (+ serve_pp_long_nbm) | urma_blend_shadow.py:452 |
| pa | 0-5 | raw NBM | raw HRRR | serve_pa | urma_blend_shadow.py:614 |
| pa | 6-47 | mean(raw NBM, weather.gov); raw NBM if weather.gov missing | raw HRRR | serve_pa | urma_blend_shadow.py:614 |
| cc | 24-47 | mean(raw NBM, weather.gov) (v0.7.217) | the 0-47 row | serve_cc_long | urma_blend_shadow.py:apply_cc_long |
| cc | 0-47 | selector → NBM side, deepest layer = l2_nbm (raw NBM + station L2) | selector table per regime × band → HRRR cascade | — | forecast_snapshot.py:1339 |
| cl | 0-47 | raw HRRR; lead 0 replaced by the METAR blend | — | — | cloud_obs_blend.py, not in writeback |
| cm | 0-47 | HRRR cascade + Lc shift (see finding 1); lead 0 METAR blend | — | — | cloud_saturation_correction.py, not in writeback |
| ch | 0-47 | raw HRRR | selector / cascade | serve_ch | urma_blend_shadow.py:232 |
| t | 1 | field tblend + 0.5 × near-term residual model (t_near_resid_gbm.json, fit on 0-5 h, refit nightly; v0.7.246) | field tblend | serve_t_gbm_1h | t_resid_gbm.py |
| h | 2-5 | field tblend + 0.5 × near-term residual model (h_near_resid_gbm.json; v0.7.246) | field tblend | serve_h_gbm_short | h_resid_gbm.py |
| dp | 2-47, served wind < 5 mph | mean(the row for dp above, weather.gov dp), independent-dp hours only, so humidity does not move (v0.7.255) | the row for dp above | serve_dp_still | urma_blend_shadow.py `apply_dp_still` |
| dp | 0-47 | the row for dp above, capped at the final t (`dp_pre_cap` keeps the uncapped value; v0.7.247). The hourly array is capped again in `recompute_derived_moisture_arrays` | none | none (physical limit) | serve.py `_dp_cap` |
| t | 2-5 | the row below, moved 30% toward mean(GEM, ECMWF), each minus its trailing 14-day bias; never below dp (t_nudge.json, refit nightly; v0.7.244) | the row below | serve_t_nudge | t_nudge.py |
| t | 2-5 | l2amp value + 0.5 × residual model (t_resid_gbm.json, refit nightly; v0.7.242) | l2amp | serve_t_gbm_short | t_resid_gbm.py |
| sr | 24-47 | the 0-47 row's value + 0.5 × residual model, hours with the sun up (sr_resid_gbm.json, refit nightly, off when > 4 d old; clamp ±150 W/m²; v0.7.240/241) | the 0-47 row | serve_sr_gbm | sr_resid_gbm.py |
| sr | 2-23 | the 0-47 row's value + 0.5 × the same residual model (v0.7.251) | the 0-47 row | serve_sr_gbm_short | sr_resid_gbm.py |
| sr | 0-47 | field tblend (HRRR sr_l5 + NBM, weights by valid-hour block) | selector → cascade | — | forecast_snapshot.py:1231 |
| pressure | 0-47 | HRRR cascade (L3 ≤ ~17 h, raw after) | — | — | not in writeback |

Order matters inside `forecast_snapshot.py:1383-1410`: pp_seam reads what pp_cal and pp_long left; wg reads the final ws; h reads
`dp_urmab_independent`, set by apply_dp. The served arrays are then overwritten from the snapshot entries for the sources listed in
`_WRITEBACK_SOURCES` (forecast_snapshot.py:1494).

## Outside the hourly arrays

- **Right Now (`current.*`):** the final hourly[0], synced twice (`current_from_hourly.py`); wind is the station reading
  (`select_observed_wind`), calibrated per station under serve_wind_cal (`wind_cal.py`).
- **10-day card:** today and tomorrow from the final hourly (high = 06-17 ET max, serve_card_day_high, v0.7.248); highs and lows days 2-6 = mean of five debiased models,
  with weather.gov at 1/4 for highs and 0 for lows (serve_card_own_weight, v0.7.245; off = 1/2 each, serve_card_nws_mean); bias window 30 days;
  days 7-9 raw NBM (`multiday.py`, serve_multiday); gusts from NBM under serve_card_nbm_gust. Rain chance days 2-6 = mean(GFS-seamless
  PoP, share of ECMWF/GFS/GEM/ICON with rain in the period) under serve_card_pop_vote (v0.7.256); off = the PoP alone.
- **Briefing:** written last, from the final payload (`briefing_ai.py`).

## What the HRRR cascade still decides

Only t 0-1 h (through the field blend, at 0.95 weight), h 0-1 h and half of h 2-47 h, sr, cm and pressure. On the live tick
its L3/L4 tables moved t by 0.00 °F and h by 0.09 RH on average; nearly all of the cascade's effect on those fields is L2
(station bias). For dp, ws, wg, wd, pp, pa, ch and cc, nothing from L3 and up reaches the user.

Code that runs every tick but is overwritten whenever its replacement has inputs: `apply_ws` (6-23 h raw NBM, replaced by
ws_urmab), `apply_t_l2amp` (2-5 h, replaced by t_urmab), the dp Magnus blocks at forecast_snapshot.py:1373 and :1389 (replaced
by dp_urmab), the field tblend for ws and wg, the selector and NBM cascade for every field except cc, and the persistence /
bias gates on dp, wg, wd and ch.

## Findings from building the map

1. **Mid cloud: checked, no change.** The Lc table shifts cm by -80 points when HRRR says 95-100% (fit on METAR, which is blind
   above 12,000 ft). On GOES-19 mid-top truth, on hours with no high deck hiding the mid layer, served cm beats raw HRRR at every
   band (MAE ~12.4 vs 14-17, 25/26 days). In the 95-100% bin GOES sees ~42% mid where we serve ~26: right direction, ~16 points
   too strong. 75% of those hours are under a high deck and cannot be verified. Ledger row cm_lc_goes_check (12-15).
2. **The fallback for each recipe is untested.** When the URMA table goes stale (> 4 d) or ECMWF is missing, t, dp and ws
   quietly drop to the older recipes in the fallback column. The snapshot and pair log record which recipe served an hour; since
   v0.7.226 the collector also tallies consecutive fallback ticks per field (`serve_fallbacks_log.json`, `streak`), and the digest
   prints a red line when one lasts more than one tick. A cloud-refit table, or the refitter, not refit in 36 h prints a second line.
3. **Two of the 25 switches no longer change anything while their replacements have inputs:** serve_ws (6-23 h) and
   serve_t_l2amp.

## Switched off but still in the code (12-22, gate 5)

Deleted 12-22 (v0.7.227-229, nothing imported them): `confidence_layer`, `dp_residual_persistence`, `h_residual_persistence`,
`marine_layer_correction`, `ws_bias_persistence`, `persistence_gate_base`, and the digest scripts and tables that fed them.

Kept, and why:
- `cove_correction` (HRRR L6, t): ENABLED=False, but it still stamps `corrected_temperature_post_l4`, which the snapshot reads, and
  decay_fit watches its flag.
- `l6_nbm` (t): ENABLED=False scaffold. The `nbm_walkforward_validator` imports it and the applicability map lists it.
- `cl_persistence_gate` (cl): ENABLED=False; its `clp` key is in the pair-log layer list and the prod-key test.
- `cross_run_spread` + `c1_confidence_curated_v2.json`: live. The sr learned selector (5 GBM cells) reads the spread as a feature.
- `l5_nbm` (sr): applied, not off; `forecast_snapshot` has no switch on it.
Removing the first three means editing the pair-log layer lists, the validator and the applicability map together; do it only with a
before/after check of the served arrays.
