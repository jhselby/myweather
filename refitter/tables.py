"""Registry of runtime tables the refitter owns.

Each entry: the runtime file name (also its GCS name under runtime_tables/),
the fitter steps that write `out`, a publish guard, and a one-line summary
for the status file. Entries run in order; a later entry sees the tables
earlier entries left in place (published, or the previous copy restored).

A step is {"module", "call"} (call that function) or {"module", "argv"}
(run the module as __main__, as the digest does). `state` lists repo
files a fitter reads back the next day (gate histories); they persist at
runtime_tables/state/<name> and are saved only when the table publishes.

Add a table here only if it is meant to refit on its own. Ship decisions
stay in the repo (see analysis/_candidates.py). The runtime consumer must
read it through weather_collector/runtime_tables.get() or the refit has
no effect.
"""
from weather_collector.processors.ch_persistence_gate import validate_chp_gate as _chp_gate_structure
from weather_collector.processors.cloud_saturation_correction import (
    validate_gate as _lc_gate_structure,
    validate_table as _lc_structure,
)
from weather_collector.processors.l1_selector import (
    validate_learned as _learned_structure,
    validate_regime_walker as _walker_structure,
    validate_table as _selector_structure,
)
from weather_collector.processors.l3_nbm import validate_table as _l3_nbm_structure
from weather_collector.processors.l4_nbm import validate_table as _l4_nbm_structure
from weather_collector.processors.solar_correction import validate_table as _lsr_structure
from weather_collector.processors.sr_sea_breeze_lsr_override import validate_table as _sb_structure
from weather_collector.processors.terminal_static_blend import validate_field_table as _fblend_structure
from weather_collector.processors.urma_blend_shadow import validate_table as _urma_structure
from weather_collector.processors.cove_value import validate_table as _cove_structure
from weather_collector.processors.wind_cal import validate_table as _wind_cal_structure
from weather_collector.processors.multiday import validate_table as _multiday_structure
from weather_collector.processors.t_resid_gbm import validate_table as _tgbm_structure
from weather_collector.processors.t_nudge import validate_table as _nudge_structure

MIN_ROWS_RATIO = 0.5   # refuse a fit that saw < half the rows of the previous one


def _selector_guard(new, prev):
    reason = _selector_structure(new)
    if reason:
        return reason
    fields = set(new["table"])
    if prev:
        missing = set(prev.get("table") or {}) - fields
        if missing:
            return f"fields dropped vs previous: {sorted(missing)}"
        pk, nk = prev.get("n_rows_kept") or 0, new.get("n_rows_kept") or 0
        if pk and nk < MIN_ROWS_RATIO * pk:
            return f"n_rows_kept {nk:,} < {MIN_ROWS_RATIO:.0%} of previous {pk:,}"
        if (new.get("fitted_at") or "") < (prev.get("fitted_at") or ""):
            return f"fitted_at {new.get('fitted_at')} older than previous {prev.get('fitted_at')}"
    if (new.get("n_rows_kept") or 0) < 100_000:
        return f"n_rows_kept {new.get('n_rows_kept')} below 100,000 floor"
    return None


def _selector_summary(new, prev):
    def picks(d):
        return {(f, b): (c or {}).get("source") for f, cells in ((d or {}).get("table") or {}).items()
                for b, c in cells.items()}
    a, b = picks(prev), picks(new)
    changed = sorted(f"{f}/{band}:{a.get((f, band))}→{src}" for (f, band), src in b.items()
                     if a.get((f, band)) not in (None, src))
    return (f"n_rows_kept {new.get('n_rows_kept'):,}, overrides {new.get('override_count')}, "
            f"{len(changed)} pick change(s){': ' + ', '.join(changed) if changed else ''}")


def _rows_guard(structure, rows_key, floor):
    """Guard for a pooled fit: structure OK, ≥ MIN_ROWS_RATIO of the previous
    fit's rows, ≥ floor rows, fitted_at not older than the previous one."""
    def guard(new, prev):
        reason = structure(new)
        if reason:
            return reason
        nk = new.get(rows_key) or 0
        if prev:
            pk = prev.get(rows_key) or 0
            if pk and nk < MIN_ROWS_RATIO * pk:
                return f"{rows_key} {nk:,} < {MIN_ROWS_RATIO:.0%} of previous {pk:,}"
            if (new.get("fitted_at") or "") < (prev.get("fitted_at") or ""):
                return f"fitted_at {new.get('fitted_at')} older than previous {prev.get('fitted_at')}"
        if nk < floor:
            return f"{rows_key} {nk:,} below {floor:,} floor"
        return None
    return guard


def _rows_summary(rows_key):
    def summary(new, prev):
        return f"{rows_key} {new.get(rows_key):,} (previous {(prev or {}).get(rows_key)})"
    return summary


def _guard(structure, stamp, size, size_rule):
    """Generic guard: structure OK, `stamp` not older than the previous
    table's, and `size(table)` not collapsed vs the previous table.
    size_rule "ratio": size ≥ MIN_ROWS_RATIO × previous (row counts).
    size_rule "nonzero": size > 0 whenever previous > 0 (cell sets, which
    can legitimately shrink but never vanish without a human looking).
    size_rule "any": an empty table is a valid result."""
    def guard(new, prev):
        reason = structure(new)
        if reason:
            return reason
        if not prev:
            return None
        if str(new.get(stamp) or "") < str(prev.get(stamp) or ""):
            return f"{stamp} {new.get(stamp)} older than previous {prev.get(stamp)}"
        n, p = size(new), size(prev)
        if size_rule == "ratio" and p and n < MIN_ROWS_RATIO * p:
            return f"size {n:,} < {MIN_ROWS_RATIO:.0%} of previous {p:,}"
        if size_rule == "nonzero" and p and not n:
            return f"empty table (previous had {p})"
        return None
    return guard


def _size_summary(label, size):
    def summary(new, prev):
        return f"{label} {size(new):,} (previous {size(prev) if prev else None})"
    return summary


def _lc_rows(t):
    return sum((c or {}).get("n") or 0 for cells in (t.get("cells") or {}).values() for c in cells.values())


def _lc_ship(t):
    return sum(1 for cells in (t.get("cells") or {}).values() for c in cells.values()
               if (c or {}).get("verdict") == "SHIP")


def _lc_guard(new, prev):
    reason = _guard(_lc_structure, "generated_at", _lc_rows, "ratio")(new, prev)
    if reason or not prev:
        return reason
    missing = set(prev.get("cells") or {}) - set(new.get("cells") or {})
    return f"fields dropped vs previous: {sorted(missing)}" if missing else None


def _n_gate_cells(key):
    def size(t):
        return sum(len(bands) for regs in (t.get(key) or {}).values() for bands in regs.values())
    return size


def _learned_cells(t):
    return len(t.get("cells") or [])


def _lsr_regimes(t):
    return len(t.get("bias_by_regime_hour") or {})


def _sb_hours(t):
    return len(t.get("hourly_bias_wm2") or {}) + 1   # +1: overall bias always present


def _fblend_guard(new, prev):
    reason = _rows_guard(_fblend_structure, "n_rows_kept", 20_000)(new, prev)
    if reason or not prev:
        return reason
    missing = set(prev.get("fields") or {}) - set(new.get("fields") or {})
    return f"fields dropped vs previous: {sorted(missing)}" if missing else None


TABLES = [
    {
        "name": "l1_selector_table_curated.json",
        "out": "weather_collector/data/l1_selector_table_curated.json",
        "steps": [{"module": "analysis.l1_selector_fit", "call": "fit"}],
        "guard": _selector_guard,
        "summary": _selector_summary,
    },
    {   # L3_NBM per-lead bias (live on wg/ch/sr + wd). Goes no-op after 7 days unrefit.
        "name": "l3_nbm_curated.json",
        "out": "weather_collector/data/l3_nbm_curated.json",
        "steps": [{"module": "analysis.l3_nbm_fit", "call": "fit"}],
        "guard": _rows_guard(_l3_nbm_structure, "n_pairs", 100_000),
        "summary": _rows_summary("n_pairs"),
    },
    {   # L4_NBM diurnal residual (live on ch). Goes no-op after 7 days unrefit.
        "name": "l4_nbm_curated.json",
        "out": "weather_collector/data/l4_nbm_curated.json",
        "steps": [{"module": "analysis.l4_nbm_fit", "call": "fit"}],
        "guard": _rows_guard(_l4_nbm_structure, "n_pairs", 10_000),
        "summary": _rows_summary("n_pairs"),
    },
    {   # Lc cloud saturation fit (live on cm/ch). Before the recent-bias gate, which reads it.
        "name": "lc_correction_table.json",
        "out": "weather_collector/data/lc_correction_table.json",
        "steps": [{"module": "analysis.lc_fit", "argv": []}],
        "guard": _lc_guard,
        "summary": lambda new, prev: (f"rows {_lc_rows(new):,}, SHIP cells {_lc_ship(new)} "
                                      f"(previous {_lc_ship(prev) if prev else None})"),
    },
    {   # Lc recent-bias gate (live). Self-gating: 7-day streak in its history file.
        "name": "lc_recent_bias_gate.json",
        "out": "weather_collector/data/lc_recent_bias_gate.json",
        "steps": [{"module": "analysis.h_lc_recent_bias_gate", "argv": []}],
        "state": [".cache_lc_recent_bias_gate_history.json"],
        "guard": _guard(_lc_gate_structure, "generated_at", _n_gate_cells("per_cell"), "nonzero"),
        "summary": lambda new, prev: (f"fields_cleared {new.get('fields_cleared')}, "
                                      f"cells {_n_gate_cells('per_cell')(new)}"),
    },
    {   # Lsr solar bias by regime × hour (live).
        "name": "lsr_bias_table_curated.json",
        "out": "weather_collector/data/lsr_bias_table_curated.json",
        "steps": [{"module": "analysis.l5_recompute_biases_hourly", "argv": []}],
        "guard": _guard(_lsr_structure, "generated_at", _lsr_regimes, "nonzero"),
        "summary": _size_summary("regimes", _lsr_regimes),
    },
    {   # sr sea-breeze clear-sky override (live). `generated` = last sea_breeze obs fitted.
        "name": "sr_sea_breeze_lsr_curated.json",
        "out": "weather_collector/data/sr_sea_breeze_lsr_curated.json",
        "steps": [{"module": "analysis.sr_sea_breeze_lsr_refit_stage2", "argv": []}],
        "may_skip": "no sea_breeze sr rows in the window (seasonal; table from the last sea-breeze season stays live)",
        "guard": _guard(_sb_structure, "generated", _sb_hours, "nonzero"),
        "summary": lambda new, prev: (f"overall {new.get('overall_bias_wm2')} W/m², "
                                      f"{len(new.get('hourly_bias_wm2') or {})} hourly cells, "
                                      f"last obs {new.get('generated')}"),
    },
    {   # chp dynamic per-cell gate (live). Self-gating: 7-day streak in its history file.
        # Reads the live ch_persistence_gate_curated.json (a ship decision, bundled).
        "name": "chp_cell_gate.json",
        "out": "weather_collector/data/chp_cell_gate.json",
        "steps": [{"module": "analysis.h_ch_persistence_blend_stage2_vs_l6", "argv": []},
                  {"module": "analysis.h_chp_cell_gate", "argv": []}],
        "state": [".cache_chp_cell_gate_history.json"],
        "guard": _guard(_chp_gate_structure, "generated_at", _n_gate_cells("per_cell"), "nonzero"),
        "summary": lambda new, prev: (f"{new.get('n_cells_gated_off')} cell(s) gated off: "
                                      f"{new.get('cells_cleared_off')}"),
    },
    {   # Selector regime overrides (live). Self-gating: 3-day streak in its history file.
        "name": "l1_selector_by_regime_walker.json",
        "out": "weather_collector/data/l1_selector_by_regime_walker.json",
        "steps": [{"module": "analysis.l1_selector_fit_by_regime", "argv": []},
                  {"module": "analysis.l1_selector_fit_3way", "argv": []},
                  {"module": "analysis.l1_selector_fit_by_regime_walker", "argv": []}],
        "state": [".cache_l1_selector_by_regime_walker_history.json"],
        "guard": _guard(_walker_structure, "generated_at", _n_gate_cells("per_cell"), "nonzero"),
        "summary": lambda new, prev: (f"cleared nbm {new.get('n_cells_cleared')} / "
                                      f"hrrr {new.get('n_cells_cleared_hrrr')} / "
                                      f"nws {new.get('n_cells_cleared_nws')}"),
    },
    {   # Learned per-obs selector (live on sr). LIVE_DEMOTED in the curate script stays a ship decision.
        "name": "l1_learned_selector_curated.json",
        "out": "weather_collector/data/l1_learned_selector_curated.json",
        "steps": [{"module": "analysis.l1_selector_per_obs_classifier_stage1_v2", "argv": []},
                  {"module": "analysis.l1_selector_per_obs_classifier_stage1_v5", "argv": []},
                  {"module": "analysis.l1_learned_selector_curate", "argv": []}],
        # 12-24: empty is a valid verdict (no cell clears the lift bar); "nonzero" kept a cell the fit had dropped.
        "guard": _guard(_learned_structure, "generated_at", _learned_cells, "any"),
        "summary": lambda new, prev: "cells: " + (", ".join(
            f"{c['field']}/{c['regime']}/{c['band']}" for c in new.get("cells") or []) or "none"),
    },
    {   # Field-level terminal blend w (live on t/h/sr/wg, v0.7.71). Goes no-op after 3 days unrefit.
        "name": "terminal_blend_field_curated.json",
        "out": "weather_collector/data/terminal_blend_field_curated.json",
        "steps": [{"module": "analysis.terminal_blend_field_fit", "call": "fit"}],
        "guard": _fblend_guard,
        "summary": lambda new, prev: ", ".join(
            f"{f} w={v['w']:.2f}" + (f" (was {prev['fields'][f]['w']:.2f})"
                                     if prev and f in (prev.get("fields") or {}) else "")
            for f, v in (new.get("fields") or {}).items()),
    },
    {   # URMA-truth bias-then-blend for t, SHADOW only (stamps t_urmab; changes nothing served).
        # Needs eccodes + network to the AWS noaa-urma-pds bucket in the function image: check before deploy.
        "name": "urma_blend_shadow_curated.json",
        "out": "weather_collector/data/urma_blend_shadow_curated.json",
        "steps": [{"module": "analysis.urma_blend_table_fit", "call": "fit"}],
        "guard": _rows_guard(_urma_structure, "n_rows_kept", 5_000),
        "summary": lambda new, prev: ", ".join(
            f"{b} w={c['w']} bias={c['bias']}" for b, c in
            ((new.get("fields") or {}).get("t", {}).get("bands") or {}).items()),
    },
    {   # Cove adjustment (v0.7.138, SHADOW): Mesonet -> Cove value, learned from Neptune Rd. Reads the station archive.
        "name": "mesonet_cove_adjust_curated.json",
        "out": "weather_collector/data/mesonet_cove_adjust_curated.json",
        "steps": [{"module": "analysis.mesonet_cove_adjust_fit", "call": "fit"}],
        "guard": _rows_guard(_cove_structure, "n_rows_kept", 200),
        "summary": lambda new, prev: ", ".join(
            f"{f} {len(v.get('hourly') or {})}h/{v.get('n_days')}d" for f, v in (new.get("fields") or {}).items()),
    },
    {   # Mesonet wind calibration (v0.7.195, LIVE): per-station speed/gust gain + direction turn vs URMA. Reads the station archive + URMA stores.
        "name": "mesonet_wind_cal_curated.json",
        "out": "weather_collector/data/mesonet_wind_cal_curated.json",
        "steps": [{"module": "analysis.mesonet_wind_cal_fit", "call": "fit"}],
        "guard": _rows_guard(_wind_cal_structure, "n_rows_kept", 3_000),
        "summary": lambda new, prev: f"{len(new.get('stations') or {})} stations, {new.get('n_rows_kept'):,} rows",
    },
    {   # Multi-day high/low bias per model x days ahead (live on the 10-day card days 2-5, v0.7.203).
        "name": "multiday_bias_curated.json",
        "out": "weather_collector/data/multiday_bias_curated.json",
        "steps": [{"module": "analysis.multiday_bias_fit", "call": "fit"}],
        "guard": _rows_guard(_multiday_structure, "n_rows_kept", 300),
        "summary": lambda new, prev: f"{len(new.get('bias') or {})} models, {new.get('n_rows_kept'):,} rows",
    },
    {   # t residual GBM (v0.7.222 LIVE at 6-47 h; refit here since v0.7.225, was by hand). Rolling cloud pair log (~30 d), URMA truth.
        # The fit asserts the pure-Python evaluator equals sklearn. Collector stops serving it when fit_through is > 4 d old.
        "name": "t_resid_gbm.json",
        "out": "weather_collector/data/t_resid_gbm.json",
        "steps": [{"module": "refitter.t_resid_gbm_fit", "call": "fit"}],
        "guard": _rows_guard(_tgbm_structure, "n_rows_kept", 60_000),
        "summary": lambda new, prev: f"{len(new.get('trees') or [])} trees, {new.get('n_rows_kept'):,} rows through {new.get('fit_through')}",
    },
    {   # h residual GBM (v0.7.238, 6-47 h on top of hmix). Cloud pair log, Mesonet truth; same evaluator check and 4 d staleness cut.
        "name": "h_resid_gbm.json",
        "out": "weather_collector/data/h_resid_gbm.json",
        "steps": [{"module": "refitter.t_resid_gbm_fit", "call": "fit_h"}],
        "guard": _rows_guard(_tgbm_structure, "n_rows_kept", 40_000),
        "summary": lambda new, prev: f"{len(new.get('trees') or [])} trees, {new.get('n_rows_kept'):,} rows through {new.get('fit_through')}",
    },
    {   # wg residual GBM (v0.7.243, 2-47 h on top of raw NBM gust). Cloud pair log, long URMA gust truth; same checks.
        "name": "wg_resid_gbm.json",
        "out": "weather_collector/data/wg_resid_gbm.json",
        "steps": [{"module": "refitter.t_resid_gbm_fit", "call": "fit_wg"}],
        "guard": _rows_guard(_tgbm_structure, "n_rows_kept", 40_000),
        "summary": lambda new, prev: f"{len(new.get('trees') or [])} trees, {new.get('n_rows_kept'):,} rows through {new.get('fit_through')}",
    },
    {   # GEM / ECMWF trailing bias for the 2-5 h temperature nudge (v0.7.244).
        "name": "t_nudge.json",
        "out": "weather_collector/data/t_nudge.json",
        "steps": [{"module": "refitter.t_resid_gbm_fit", "call": "fit_nudge"}],
        "guard": _rows_guard(_nudge_structure, "n_rows_kept", 800),
        "summary": lambda new, prev: f"bias {new.get('bias')}, {new.get('n_rows_kept'):,} rows through {new.get('fit_through')}",
    },
    {   # t at 1 h (v0.7.246): residual model fit on 0-5 h rows.
        "name": "t_near_resid_gbm.json",
        "out": "weather_collector/data/t_near_resid_gbm.json",
        "steps": [{"module": "refitter.t_resid_gbm_fit", "call": "fit_t_near"}],
        "guard": _rows_guard(_tgbm_structure, "n_rows_kept", 4_000),
        "summary": lambda new, prev: f"{len(new.get('trees') or [])} trees, {new.get('n_rows_kept'):,} rows through {new.get('fit_through')}",
    },
    {   # h at 2-5 h (v0.7.246): residual model fit on 0-5 h rows.
        "name": "h_near_resid_gbm.json",
        "out": "weather_collector/data/h_near_resid_gbm.json",
        "steps": [{"module": "refitter.t_resid_gbm_fit", "call": "fit_h_near"}],
        "guard": _rows_guard(_tgbm_structure, "n_rows_kept", 4_000),
        "summary": lambda new, prev: f"{len(new.get('trees') or [])} trees, {new.get('n_rows_kept'):,} rows through {new.get('fit_through')}",
    },
    {   # sr residual GBM (v0.7.240, 24-47 h daylight on top of the field tblend). Cloud pair log, station solar truth; same checks as above.
        "name": "sr_resid_gbm.json",
        "out": "weather_collector/data/sr_resid_gbm.json",
        "steps": [{"module": "refitter.t_resid_gbm_fit", "call": "fit_sr"}],
        "guard": _rows_guard(_tgbm_structure, "n_rows_kept", 30_000),
        "summary": lambda new, prev: f"{len(new.get('trees') or [])} trees, {new.get('n_rows_kept'):,} rows through {new.get('fit_through')}",
    },
]
