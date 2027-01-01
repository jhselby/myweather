"""The served recipes: what replaces each field's value, per lead, after the cascade + selector + blends have run.

One ordered list (RECIPES) instead of a hand-written call sequence inside forecast_snapshot, and one table (EXPECTED) that
says which recipe should be serving each field x lead when its switches are on. docs/SERVED_PATH.md is the prose version.

Order matters:
  - t (urmab) runs before the dp Magnus rebuild, which needs the new t;
  - dp (urmab) runs before h (hmix), which fires only on hours dp_urmab_independent marks;
  - ws runs before wg (gust is floored at the final ws);
  - pp_long and pp_cal run before pp_seam, which reads their pre-values;
  - t_l2amp steps aside when t_urmab served; t_gbm runs last (its features read the final ws, wd, cc, sr, pa).
Each step runs in its own try, so one failure does not skip the steps after it (before 12-15 one try wrapped them all).

fallbacks(hours) counts, per field, the hours whose switches are on but whose applied tag is not the expected recipe: the
older recipe in the fallback column of SERVED_PATH.md served instead (stale URMA table, missing ECMWF / NBM / weather.gov).
"""
import logging

from ..utils import magnus_dew_point_f
from . import h_resid_gbm
from . import sr_resid_gbm
from . import t_nudge
from . import t_resid_gbm
from . import urma_blend_shadow as u
from . import wg_resid_gbm


def _t_urmab(entry, lead_h):
    """t_urmab replaces t; when the t and h field blends both served, dp follows as Magnus(t, h) (v0.7.114)."""
    if not u.apply(entry, lead_h):
        return False
    if entry.get("h_tblend_scope_shadow") == "field" and entry.get("dp_tblend_scope_shadow") == "field":
        dpv = magnus_dew_point_f(entry.get("t"), entry.get("h"))
        if dpv is not None:
            entry["dp_pre_urmab"] = entry.get("dp")
            entry["dp_tblend_shadow"] = dpv
            entry["dp"] = dpv
    return True


def _dp_cap(entry, lead_h):
    """Dew point cannot exceed temperature. t and dp are served by separate models, so on near-saturated hours dp could end
    up above t (12-24: 159 hours, max 4.2 F). The uncapped value stays in dp_pre_cap (v0.7.247)."""
    t, dp = entry.get("t"), entry.get("dp")
    if t is None or dp is None or dp <= t:
        return False
    entry["dp_pre_cap"] = dp
    entry["dp"] = t
    return True


RECIPES = (
    ("stamp", u.stamp),            # computes t/ws/wg/dp_urmab (+ t_stnoff shadow); serves nothing
    ("t_urmab", _t_urmab),
    ("dp_urmab", u.apply_dp),
    ("h_hmix", u.apply_h),
    ("ch_hrrr", u.apply_ch),
    ("ws_raw_nbm", u.apply_ws),    # 6-23h; overwritten below whenever ws_urmab exists
    ("ws_short", u.apply_ws_short),
    ("ws_mid", u.apply_ws_mid),
    ("ws_12", u.apply_ws_12),
    ("ws_long", u.apply_ws_long),
    ("pp_long", u.apply_pp_long),
    ("wg_nbm", u.apply_wg),
    ("pa_mix", u.apply_pa),
    ("cc_long", u.apply_cc_long),
    ("wd_mix", u.apply_wd),
    ("pp_cal", u.apply_pp_cal),
    ("pp_seam", u.apply_pp_seam),
    ("pp_ecmwf", u.apply_pp_ecmwf),
    ("t_l2amp", u.apply_t_l2amp),  # 2-5h only when t_urmab did not serve
    ("t_gbm", t_resid_gbm.apply),  # residual on t_urmab (6-47h) / t_l2amp (2-5h); last, so every feature field is final (v0.7.222)
    ("h_gbm", h_resid_gbm.apply),  # 6-47h residual on h_hmix; same features (v0.7.238)
    ("wg_gbm", wg_resid_gbm.apply),  # 2-47h residual on raw-NBM gust, open wind directions only (v0.7.243)
    ("sr_gbm", sr_resid_gbm.apply),  # 2-47h daylight residual on the sr tblend; after t_gbm and h_gbm, which read sr (v0.7.240)
    ("t_nudge", t_nudge.apply),  # 2-5h toward debiased mean(GEM, ECMWF); after the models above, which read the t they were fit on (v0.7.244)
    ("dp_still", u.apply_dp_still),  # light wind: dp half weather.gov; after every step that reads dp, before the cap (v0.7.255)
    ("dp_cap", _dp_cap),  # dp <= final t; last (v0.7.247)
)


def apply(entry, lead_h):
    """Run RECIPES in order on one snapshot hour. Returns the names that fired ('!name' for a step that raised)."""
    fired = []
    for name, fn in RECIPES:
        try:
            if fn(entry, lead_h):
                fired.append(name)
        except Exception as e:  # noqa: BLE001
            fired.append("!" + name)
            logging.warning(f"  ⚠  serve.{name} failed at lead {lead_h} ({e})")
    return fired


# field -> [(lead_lo, lead_hi inclusive, switches that must all be on, applied tags that count as the expected recipe)]
EXPECTED = {
    "t":  [(1, 1, ("serve", "serve_t_gbm_1h"), {"tgbm"}),
           (2, 5, ("serve", "serve_t_gbm_short", "serve_t_nudge"), {"tnud"}),
           (2, 5, ("serve", "serve_t_gbm_short"), {"tgbm"}),
           (2, 5, ("serve", "serve_t_short"), {"urmab"}),
           (6, 47, ("serve", "serve_t_gbm"), {"tgbm"}),
           (6, 47, ("serve",), {"urmab"})],
    "dp": [(0, 5, ("serve_dp_short",), {"urmab", "dpstill"}),   # dpstill only on light-wind hours
           (6, 23, ("serve_dp",), {"urmab", "dpstill"}),
           (24, 47, ("serve_dp_long",), {"urmab", "dpstill"})],
    "h":  [(2, 5, ("serve_h_short",), {"hmix"}),
           (2, 5, ("serve", "serve_h_gbm_short"), {"hgbm"}),
           (6, 47, ("serve_h", "serve_h_gbm"), {"hgbm"}),
           (6, 47, ("serve_h",), {"hmix"})],
    "ws": [(0, 5, ("serve_ws_short",), {"urmab"}),
           (6, 11, ("serve_ws_mid",), {"urmab"}),
           (12, 23, ("serve_ws_12",), {"urmab"}),
           (24, 47, ("serve_ws_long",), {"urmab"})],
    "wg": [(2, 47, ("serve_wg", "serve", "serve_wg_gbm"), {"ggbm"}),   # open directions only (fallbacks skips sheltered)
           (0, 47, ("serve_wg",), {"wgnbm"})],
    "wd": [(0, 1, ("serve_wd_short",), {"wdmix"}),
           (2, 47, ("serve_wd",), {"wdmix"})],
    "pp": [(0, 11, ("serve_pp_cal",), {"ppcal"}),
           (12, 19, ("serve_pp_cal",), {"ppcal", "ppecmwf"}),
           (20, 23, ("serve_pp_cal",), {"ppcal", "ppseam"}),
           (24, 27, ("serve_pp_long",), {"ppmix", "ppseam"}),
           (28, 47, ("serve_pp_long",), {"ppmix"})],
    "pa": [(0, 47, ("serve_pa",), {"pamix"})],
    "cc": [(24, 47, ("serve_cc_long",), {"ccmix"})],
    "ch": [(0, 47, ("serve_ch",), {"hrrr_sat"})],
    "sr": [(2, 23, ("serve", "serve_sr_gbm_short"), {"sgbm"}),
           (24, 47, ("serve", "serve_sr_gbm"), {"sgbm"})],   # daylight hours only (fallbacks skips night)
}


def _switches():
    try:
        from .. import runtime_tables
        return runtime_tables.get(u.SERVE_TABLE, u.SERVE_PATH, u._valid_serve) or {}
    except Exception as e:  # noqa: BLE001
        logging.warning(f"  ⚠  serve: switch doc unreadable ({e})")
        return {}


def expected_tags(field, lead_h, doc):
    """The applied tags that count as the expected recipe for field at lead_h, or None when no switch-on recipe covers it."""
    for lo, hi, keys, tags in EXPECTED.get(field, ()):
        if lo <= lead_h <= hi and all(doc.get(k) is True for k in keys):
            return tags
    return None


# Lead 47 is not counted: at the top of the hour the NBM extract often lacks the newest hour yet, so pa/wg/wd fall back
# there on one tick (12-15 12:07, pa lead 47). A real failure (stale table, missing source) shows at every lead.
LAST_LEAD_SKIPPED = 47
# v0.7.235: NBM publishes hourly rain amounts only to about f049 of its cycle, so with a cycle a few hours old the far
# hours have no value to serve (12-24: pa lead 46 counted on every afternoon tick). Those are not counted; a missing
# extract still shows at every nearer hour.
PA_HORIZON_LEAD = 44
LOG_PATH = "serve_fallbacks_log.json"
LOG_KEEP_DAYS = 14


def update_log(doc, day, fb):
    """Fold one tick's fallbacks into the per-day tally {day: {ticks, fallback_ticks, by_field: {field: hours}}}."""
    days = doc.setdefault("days", {})
    d = days.setdefault(day, {"ticks": 0, "fallback_ticks": 0, "by_field": {}})
    d["ticks"] += 1
    # streak = consecutive ticks a field has been on a fallback (carries across days); a fallback that lasts > 1 tick is
    # a real failure, not the top-of-hour NBM lag. max_streak is the day's longest, for the digest alert (gate 4).
    streak = doc.setdefault("streak", {})
    for f in list(streak):
        if f not in fb:
            del streak[f]
    if fb:
        d["fallback_ticks"] += 1
        for f, n in fb.items():
            d["by_field"][f] = d["by_field"].get(f, 0) + n
            streak[f] = streak.get(f, 0) + 1
            ms = d.setdefault("max_streak", {})
            ms[f] = max(ms.get(f, 0), streak[f])
    for k in sorted(days)[:-LOG_KEEP_DAYS]:
        del days[k]
    return doc


def log_fallbacks(fb, day):
    """Read-modify-write the small GCS tally (digest: analysis/runlog/build_executive_summary.serve_fallback_summary)."""
    from ..gcs_io import load_json, upload_json
    upload_json(update_log(load_json(LOG_PATH, default={}) or {}, day, fb), LOG_PATH, LOG_PATH)


def fallbacks(hours, doc=None):
    """{field: hours not on the expected recipe} over one snapshot's hours (index = lead). Empty dict = all on recipe."""
    doc = _switches() if doc is None else doc
    if not (u.ENABLED and u.SERVE):
        return {}
    out = {}
    for lead_h, entry in enumerate(hours):
        if lead_h >= LAST_LEAD_SKIPPED:
            continue
        for field in EXPECTED:
            if field == "pa" and lead_h >= PA_HORIZON_LEAD and entry.get("pa_raw_nbm") is None:
                continue
            if field == "sr" and (entry.get("sr") is None or not sr_resid_gbm.daylight(entry.get("v"), entry["sr"])):
                continue   # night: the residual never runs
            if field == "wg" and entry.get("wg_applied") == "wgnbm" and not wg_resid_gbm.open_direction(entry.get("wd")):
                continue   # sheltered wind: the residual never runs
            tags = expected_tags(field, lead_h, doc)
            if tags is not None and entry.get(f"{field}_applied") not in tags:
                out[field] = out.get(field, 0) + 1
    return out
