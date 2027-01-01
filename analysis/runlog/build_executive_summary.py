#!/usr/bin/env python3
"""Build the executive-summary section of DIGEST.txt.

Inputs:
  - analysis/output/runlog/<script>.log  — per-script logs from run_digest.sh
  - analysis/output/runlog/run_status.tsv — name<TAB>status<TAB>secs per script
  - analysis/output/runlog/digest_state.json — prior-run verdicts (delta source)

Outputs:
  - prints the executive-summary block to stdout
  - rewrites digest_state.json with current verdicts

Verdict extraction: searches each log for the LAST line matching one of the
canonical verdict shapes, then buckets by keyword. Comparison against the
prior digest_state.json drives the "new" / "changed" sections.
"""
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Tooling lives in analysis/runlog/; outputs live in analysis/output/runlog/.
LOG_DIR = HERE.parent / "output" / "runlog"
STATE_PATH = LOG_DIR / "digest_state.json"
HISTORY_PATH = LOG_DIR / "digest_history.jsonl"
STATUS_TSV = LOG_DIR / "run_status.tsv"

VERDICT_LINE_RE = re.compile(
    r"(VERDICT\s*[:\(]|^[ \t]*Verdict\s*:|^[ \t]*→[ \t]*[A-Z]|^[ \t]*RESULT\s*:)"
)

# Scripts that emit per-(field, regime, lead_band) or per-cell verdicts — the
# resolution required to ship a live-pipeline change without hiding regime-
# specific damage in an aggregate. Only "promote" verdicts from these scripts
# get surfaced as "New promotions." Everything else routes to "New candidates
# (aggregate-only — cross-cut required before shipping)" so morning-digest
# readers don't act on a single-number ship signal.
#
# This list is a WHITELIST — new scripts default to aggregate until proven
# otherwise. Codified 2026-07-03 after the h + L4 walkforward-vs-cross-cut
# incident: aggregate said +5.2% overall win; per-cell cross-cut said 21
# L4 LOSES / 4 WIN. See feedback_do_it_right.
# Scripts that emit action verbs (SHIP/PROMOTE/IMPLEMENT/"Move to Stage N"/
# "STAGE 1 HIT") for pipelines that are ALREADY LIVE. The verdict is a stability
# re-check, not a new action item. Relabels to STABLE before bucketing so the
# morning-digest reader doesn't propose already-done work.
#
# Six prior instances documented (feedback_stated_intent_vs_code_behavior +
# project_07_18_session): divergence-reporter regex (07-07), scorecard-Brier
# folding (07-07), wind-shift-rate ortho=0 (07-09 AM), C1f precip_fc live
# (07-09 PM), simulate_windows R6 (07-09 PM), h_l3_asymmetric_stage1 "Move
# to Stage 2 wiring" (07-23). Ideal fix is to add a STABLE self-check to the
# emitting script following h_precip_fc_orthogonality.py's pattern; this
# registry is the digest-side backstop that catches scripts not yet fixed.
KNOWN_LIVE_PIPELINES = {
    "h_l3_asymmetric_stage1": {
        "target": "L3 asymmetric fc-bin SKIP tables (wg, ws)",
        "since": "v0.6.366 (wg) / v0.6.370 (ws)",
        "date": "2026-07-20",
    },
    "h_ch_persistence_blend": {
        "target": "ch persistence gate (chp) — L4-vs-persistence regime gate",
        "since": "v0.6.358",
        "date": "2026-07-19",
    },
    "h_ch_persistence_blend_stage2": {
        "target": "ch persistence gate (chp) Stage 2 curated skip table "
                  "(ch_persistence_gate_curated.json)",
        "since": "v0.6.358",
        "date": "2026-07-19",
    },
    "h_cl_persistence_blend": {
        "target": "cl persistence gate (clp) — regime x lead_band bypass "
                  "(cl_persistence_gate.py, ENABLED=False pending 7-day flip gate)",
        "since": "v0.6.379",
        "date": "2026-07-24",
    },
    "h_cl_persistence_blend_stage2": {
        "target": "cl persistence gate (clp) Stage 2 curated cell table "
                  "(cl_persistence_gate_curated.json)",
        "since": "v0.6.379",
        "date": "2026-07-24",
    },
    "h_wd_persistence_gate_stage1": {
        "target": "wd persistence gate (wdp) — regime × lead_band L1 override "
                  "on predicted-transition fires (wd_persistence_gate.py, ENABLED=True)",
        "since": "v0.6.382",
        "date": "2026-07-27",
    },
    "h_wd_persistence_gate_stage2": {
        "target": "wd persistence gate (wdp) Stage 2 curated cell table "
                  "(wd_persistence_gate_curated.json). Predicted-transition "
                  "fire signal on 3 SHIP cells: calm/12-23, calm/24-47, "
                  "sw_flow/0-5.",
        "since": "v0.6.382",
        "date": "2026-07-27",
    },
    "lc_fit": {
        "target": "Lc lead-decay correction (lc_correction_table.json). "
                  "Fitter re-emits SHIP cells each run; live table already reads them.",
        "since": "v0.6.354",
        "date": "2026-07-17",
    },
    "l5_solar_analysis": {
        "target": "Lsr base solar_correction (solar_correction.py, "
                  "ENABLED=True). Script's 'flip solar_correction.ENABLED = True' "
                  "verdict is stale — target already live.",
        "since": "v0.6.248",
        "date": "2026-06-28",
    },
    "h_cc_derivation": {
        "target": "Ccd — cc from-derivation (cc_from_derivation.py, "
                  "ENABLED=True). Overwrites hourly.cloud_cover with "
                  "max(cl_l6, cm_l6, ch_l6) except in SKIP_REGIMES. Script's "
                  "'PROMOTE derived-max' verdict is stale — target already live.",
        "since": "v0.6.390",
        "date": "2026-07-30",
    },
    "h_hsf_orthogonality": {
        "target": "C1e hours-since-front axis in confidence_layer.py "
                  "(_current_hsf_group + hsf-keyed by_axes curated tables). "
                  "Script's 'PROMOTE Ship as C1e axis' verdict is stale — "
                  "target already live. THIN warning on the verdict is a "
                  "sparse-passages artifact of the live measurement, not a "
                  "blocker to a wire that already happened.",
        "since": "v0.6.316",
        "date": "2026-07-01",
    },
    "h_cross_run_spread_c1_stage1": {
        "target": "cross_run_spread xr_q axis — weather_data['cross_run_spread'] "
                  "stamped upstream by cross_run_spread.py; consumed by "
                  "_apply_c1h_marginals in confidence_layer.py.",
        "since": "v0.6.401g",
        "date": "2026-08-12",
    },
    "h_cross_run_spread_c1_stage2": {
        "target": "cross_run_spread xr_q axis — same target as stage1. "
                  "Stage 2 verdict is a stability re-check on the live axis.",
        "since": "v0.6.401g",
        "date": "2026-08-12",
    },
    # NOT registered (deliberate):
    #   walkforward_l3l4_validator — composite. L4 {ch,cc} half live but L3
    #     half proposes real drop of wg/ws. Registering would suppress the
    #     drop signal.
    #   cluster_spread_orthogonality / cluster_spread_smoketest — already
    #     emit their own STABLE self-check line.
    #   h_precip_fc_orthogonality — already emits its own STABLE self-check.
    #
    # Add entries as instances are caught. When adding, prefer to also add a
    # STABLE self-check to the script itself (see h_precip_fc_orthogonality.py).
}


# Same class as KNOWN_LIVE_PIPELINES, one layer down: NBM per-layer scope where
# a field is in L*_NBM_FIELDS but the module is ENABLED=False, so the
# walkforward's DROP proposal is a stale echo (the layer is already effectively
# off — flipping the FIELDS constant would just lose telemetry + gate readiness).
# Register the (layer, field) pair to suppress the divergence line. Real DROP
# signals for enabled layers still surface.
KNOWN_DISABLED_NBM_DROPS = {
    ("l5_nbm", "sr"): {
        "reason": "ENABLED=False since v0.6.471 (2026-08-25 kill; "
                  "sentry+walkforward agreed layer is net loss)",
        "date": "2026-08-25",
    },
    ("l6_nbm", "t"): {
        "reason": "ENABLED=False scaffold; enablement gated on NBM L2 "
                  "double-count investigation (HRRR L6 also disabled)",
        "date": "2026-08-26",
    },
}


def relabel_stable_recheck(script_name, verdict):
    """If script_name is a KNOWN_LIVE_PIPELINES entry and the verdict is
    action-verb-shaped, relabel to STABLE. Returns (new_verdict, was_relabeled).
    HOLD/MARGIN/KILL/WASH verdicts pass through unchanged — they're their own
    signals even for live pipelines.
    """
    if script_name not in KNOWN_LIVE_PIPELINES or verdict is None:
        return verdict, False
    v_upper = verdict.upper()
    action_verbs = ("SHIP", "PROMOTE", "IMPLEMENT",
                    "MOVE TO STAGE", "STAGE 1 HIT", "STAGE 2 HIT",
                    "STAGE 1 PROMOTE", "STAGE 2 PROMOTE")
    if not any(verb in v_upper for verb in action_verbs):
        return verdict, False
    entry = KNOWN_LIVE_PIPELINES[script_name]
    relabeled = (f"STABLE — {entry['target']} already live since "
                 f"{entry['since']} ({entry['date']}). Re-check pass. "
                 f"Original: {verdict}")
    return relabeled, True


# Cross-script contradictions on the same target. Same failure family as
# KNOWN_LIVE_PIPELINES (proposing action based on one script's verdict without
# checking whether other scripts on the same target disagree), just a different
# manifestation. Class case (2026-07-23): ch persistence gate — h_ch_persistence_blend
# says SHIP with 15-30% regime wins, h_persistence_skill says ch Prod −1.32 BEHIND.
# Both readings are real; they measure different windows (blend script uses fresh
# 30d; persistence_skill uses full pair log including pre-flip Lc-only rows). A
# morning read of only one produces a wrong action.
#
# Each entry lists the scripts that measure a live target + a resolution note
# explaining how to interpret disagreement. If bucket() gives different results
# across the listed scripts, digest emits a CROSS-SCRIPT CONTRADICTIONS section.
TARGET_SCRIPT_GROUPS = {
    "ch_persistence_gate": {
        "target_desc": "ch persistence gate (chp) — live layer since 07-19 v0.6.358",
        "scripts": [
            "h_ch_persistence_blend",
            "h_ch_persistence_blend_stage2",
            "h_persistence_skill",
        ],
        "resolution_note": (
            "h_persistence_skill scans full pair log (~30d, no date filter). "
            "chp shipped 07-19 → only ~4-14d of clean post-flip rows. "
            "h_ch_persistence_blend uses fresh windows. Expect blend script to "
            "lead persistence-skill until pair log ages out pre-flip. See "
            "[[project_chp_midlead_regression_watch]]."
        ),
    },
    # Add entries as instances are caught. Only add when both scripts really
    # measure the same target; don't over-register (a busy contradictions
    # section becomes noise).
}


def cross_script_contradictions(current):
    """Return a list of contradiction records for the digest output.

    A contradiction fires when the scripts in a TARGET_SCRIPT_GROUPS entry
    have MORE THAN ONE non-info bucket. Info/no_verdict buckets are skipped
    (a stability re-check or non-verdict script isn't a real disagreement).
    """
    out = []
    for target, group in TARGET_SCRIPT_GROUPS.items():
        rows = []
        buckets = set()
        for script in group["scripts"]:
            info = current.get(script)
            if not info:
                continue
            b = info.get("bucket")
            v = info.get("verdict")
            if b in (None, "no_verdict"):
                continue
            rows.append((script, b, v))
            if b != "info":
                buckets.add(b)
        if len(buckets) > 1:
            out.append({
                "target": target,
                "target_desc": group["target_desc"],
                "rows": rows,
                "resolution_note": group["resolution_note"],
            })
    return out


SHIP_RESOLUTION_SCRIPTS = frozenset({
    "walkforward_l3l4_validator",
    "l3_regime_lead_analysis",
    "l4_regime_lead_analysis",
    "l5_solar_analysis",
    "c1_stage4_audit",
    "production_whatif",
    # Orthogonality checks emit per-axis-pair verdicts — sufficient for the
    # promote/kill signals they're designed to give.
    "h_c1g_orthogonality",
    "h_hsf_orthogonality",
    "h_precip_fc_orthogonality",
    "h_pre_front_orthogonality",
    "h_wind_shift_rate_orthogonality",
})

# Live-layer change gate (codified 2026-07-03):
#   1. 7 consecutive daily digest reads all agreeing on the verdict.
#   2. At least 2 tools answering DIFFERENT questions agreeing (not just 2
#      tools reading the same data).
#   3. Per-cell resolution (SHIP_RESOLUTION_SCRIPTS whitelist above).
#   4. Post-deploy verification within 1 Fitter cycle (separate infra, TODO).
#   5. Post-ship 14-day watch for verdict flips (separate infra, TODO).
# This dict groups tools by the question they answer. A ship candidate needs
# promote-verdicts from AT LEAST 2 GROUPS.
TOOL_QUESTION_GROUPS = {
    "per_cell_aggregate": {
        "walkforward_l3l4_validator",       # per-(regime, lead_band), MAE
    },
    "regime_conditional": {
        "l3_regime_lead_analysis",
        "l4_regime_lead_analysis",
        "l5_solar_analysis",
    },
    "live_pipeline_replay": {
        "production_whatif",                # simulates the actual pipeline
    },
    "calibration_drift": {
            "c1_stage4_audit",
    },
    "orthogonality": {
        "h_c1g_orthogonality",
        "h_hsf_orthogonality",
        "h_precip_fc_orthogonality",
        "h_pre_front_orthogonality",
        "h_wind_shift_rate_orthogonality",
    },
}
CONFIRMATION_STREAK_DAYS = 7

# Companion-tool pairs — two-step designs where Step 1 measures a signal
# (magnitude / stability / orthogonality) and Step 2 is the authoritative
# ship-decision cross-cut. When both ran in the same digest, the "New
# candidates" section emits the resolved combined verdict (Step 2 wins)
# instead of leaving Step 1 as a task for the reader. Added 2026-07-22
# (v0.6.373) after the r5_cove_analysis SHIP vs r5_audit HOLD re-triage:
# both ran in the same digest and the resolution was already in the file
# 200 lines later, but the exec summary listed Step 1 alone as "cross-cut
# required" as if the audit hadn't run.
#
# Format: step1_script -> step2_script. Both must be in `current` for the
# resolution to apply; otherwise Step 1 emits standalone as before.
COMPANION_PAIRS = {
    "r5_cove_analysis": "r5_audit",
    "h_wg_residual_persistence_stage1": "h_wg_residual_persistence_stage2",
}

# Post-ship 14-day watch. Any live-layer change is monitored for verdict
# flips during the 14 days after it ships. The ledger lives at
# analysis/output/runlog/shipped_ledger.jsonl — one JSON line per ship.
# Format: {"shipped_at": "YYYY-MM-DD", "script": "walkforward_l3l4_validator",
#          "change": "human-readable description of what shipped",
#          "verdict_at_ship": "the winning verdict text at ship time"}
# Watch window is computed as shipped_at + POST_SHIP_WATCH_DAYS.
POST_SHIP_WATCH_DAYS = 14
SHIPPED_LEDGER_PATH = HERE / "shipped_ledger.jsonl"

# Persistence-skill watch. h_persistence_skill.py emits per-field ADDS
# VALUE / MIXED / NO SKILL every digest run. Watch detects two conditions:
#   1. Regression: a field that was ADDS VALUE last run and isn't today.
#   2. At-risk: currently ADDS VALUE but skill_l4_mae_pooled below margin
#      (thin — could slip on the next run).
# Snapshot of last run's per-field verdicts lives at the path below;
# overwritten each digest.
PERSISTENCE_SKILL_JSON_PATH = HERE.parent / "output" / "h_persistence_skill.json"
PERSISTENCE_SKILL_SNAPSHOT_PATH = LOG_DIR / "persistence_skill_snapshot.json"
PERSISTENCE_SKILL_THIN_MARGIN = 0.20

# Anomaly detector — pair-log distribution-shift alert per field. Motivated
# by the 07-11 cm Stage 4 flip that would have been visible a week earlier
# if forecast-value distribution shift were tracked as its own signal.
ANOMALY_DETECTOR_JSON_PATH = HERE.parent / "output" / "anomaly_detector.json"

# NBM per-layer regression sentry (F1, 2026-08-21). Fresh 3d vs sustained 7d
# MAE by (field, NBM layer) — surfaces a degrading l4_nbm/chp_nbm/etc. before
# it hurts user-visible Prod.
NBM_SENTRY_JSON_PATH = HERE.parent / "output" / "nbm_regression_sentry.json"
# NBM walkforward validator (F2, 2026-08-21). Per-layer per-field aggregate
# lift; emits proposed L3_NBM_FIELDS / L4_NBM_FIELDS whitelists and diffs
# against runtime-live tuples.
NBM_WALKFORWARD_JSON_PATH = HERE.parent / "output" / "nbm_walkforward.json"
NBM_SKIP_EARNING_JSON_PATH = HERE.parent / "output" / "nbm_skip_earning_audit.json"
NBM_SKIP_ADD_AUDIT_JSON_PATH = HERE.parent / "output" / "nbm_skip_add_audit.json"

# Regression sentry (added v0.6.389i, 2026-07-30; sustained-vs-fresh split
# added v0.6.390f, 2026-07-31 after the cl field-kill exposed the flat-window
# lag). Two windows per field, weighted-by-n across daily prod/raw MAE:
#   sustained_pct = trailing 7 days (the sustained-behavior signal)
#   fresh_pct     = trailing 3 days (the current-state signal)
# 4-verdict classifier from the pair:
#   sustained hot + fresh hot  → ⚠ SUSTAINED FIRE (real, ship a fix)
#   sustained hot + fresh cool → ✓ HEALING       (intervention landed, watch)
#   sustained cool + fresh hot → 🔥 FRESH FIRE    (new regression, catch early)
#   sustained cool + fresh cool → clean
# Cool < FRESH_COOL_PCT, hot ≥ SENTRY_HOT_PCT. Between the two = "watch"
# neither-fire-nor-clean band, currently rendered as a NEUTRAL info line.
MAE_OVER_TIME_JSON_PATH = HERE.parent / "output" / "mae_over_time.json"
SENTRY_HOT_PCT = 15.0          # ≥ this in a window = "hot"
SENTRY_FRESH_COOL_PCT = 5.0    # < this in fresh window = "cool" (used with sustained hot to detect HEALING)
SENTRY_SUSTAINED_DAYS = 7
SENTRY_FRESH_DAYS = 3
SENTRY_MIN_N_PER_WINDOW = 200  # thin-guard: sub-window with less than this reports THIN, not a verdict

# Layer-shape sentry (added v0.6.390d, 2026-07-30). Fires on per-(field, band)
# breakage that daily-total regression_sentry misses. Motivated by h L2 which
# helps at 0-5h (−18%) but hurts +11 to +13% at 6-47h — τ-too-long signature
# that never triggered the daily sentry because the day-level mean stayed
# within threshold. Reads time_series_diagnostic.json from GCS via cached_path.
TIMESERIES_DIAGNOSTIC_URL = "https://data.wymancove.com/time_series_diagnostic.json"
LAYER_SHAPE_THRESHOLD_PCT = 10.0    # per-band production-vs-raw breach
LAYER_SHAPE_MIN_N_PER_BAND = 100
LAYER_SHAPE_TAU_HELP_PCT   = -5.0   # short-lead help threshold for τ signature
LAYER_SHAPE_TAU_HURT_PCT   = +5.0   # long-lead hurt threshold for τ signature
LAYER_SHAPE_BANDS = [(1, 6, "0-5h"), (6, 12, "6-11h"),
                     (12, 24, "12-23h"), (24, 48, "24-47h")]

# Marine-layer stratum bias-collapse detector — companion to the global
# anomaly detector, targeting the ~3%-of-cc stratum where MLC lives.
MARINE_LAYER_ANOMALY_JSON_PATH = HERE.parent / "output" / "marine_layer_anomaly.json"

# Suppress-until registry — settled-known signals that should route to a
# "Suppressed (known)" section instead of the top-of-digest alert slot.
# See weather_collector/data/digest_suppress.json for entry format.
# Added 2026-07-22 (v0.6.373) after the MLC ★ COLLAPSE re-triage incident:
# the 07-16 diagnosis had already settled that the collapse was a real 06-30
# seasonal break, and the alert would continue firing daily until the
# anomaly detector's 21d baseline window rolls past 06-30 (~08-06).
SUPPRESS_REGISTRY_PATH = HERE.parent.parent / "weather_collector" / "data" / "digest_suppress.json"


def _load_suppress_registry():
    """Load the suppress-until registry as a list of entries with parsed dates.
    Filters out entries whose suppress_until date has passed."""
    if not SUPPRESS_REGISTRY_PATH.exists():
        return []
    try:
        doc = json.loads(SUPPRESS_REGISTRY_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    import datetime
    today = datetime.date.today()
    active = []
    for entry in doc.get("suppressions") or []:
        end_str = entry.get("suppress_until") or ""
        try:
            end_date = datetime.date.fromisoformat(end_str)
        except ValueError:
            continue
        if today > end_date:
            continue
        active.append(entry)
    return active


def check_suppression(tool: str, signal: str | None = None, verdict: str | None = None):
    """Return the matching suppression entry or None.

    Match rules:
      - tool must equal entry.tool
      - if entry.signal is None → matches any signal for that tool
      - if entry.signal is a string → matches when signal == entry.signal OR
        when the verdict string contains entry.signal (case-insensitive).
    """
    for entry in _load_suppress_registry():
        if entry.get("tool") != tool:
            continue
        want_sig = entry.get("signal")
        if want_sig is None:
            return entry
        if signal is not None and signal == want_sig:
            return entry
        if verdict is not None and want_sig.upper() in verdict.upper():
            return entry
    return None


def extract_verdict(log_path: Path) -> str | None:
    """Return a one-line verdict string or None."""
    try:
        text = log_path.read_text(errors="replace")
    except FileNotFoundError:
        return None
    matches = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if VERDICT_LINE_RE.search(line):
            stripped = line.strip()
            if len(stripped) > 140:
                stripped = stripped[:137] + "..."
            matches.append(stripped)
    if not matches:
        return None
    return matches[-1]


def bucket(verdict: str | None) -> str:
    """Classify a verdict line into a bucket."""
    if verdict is None:
        return "no_verdict"
    v = verdict.upper()
    # STABLE must be checked BEFORE SHIP/PROMOTE — the KNOWN_LIVE_PIPELINES
    # relabel prefixes with "STABLE — ..." but keeps "Original: <PROMOTE>" for
    # transparency, so a naive SHIP/PROMOTE check would still bucket as promote.
    if v.startswith("STABLE") or "STABLE —" in v[:20]:
        return "info"
    if "KILL" in v or "RETIRE" in v or "DRIFT" in v:
        return "kill"
    if "SHIP" in v or "PROMOTE" in v or "IMPLEMENT" in v:
        return "promote"
    if "HOLD" in v or "CLOSE" in v or "WASH" in v or "MIXED" in v or "NOT READY" in v or "DEFER" in v or "WATCH" in v:
        return "hold"
    return "info"


# v0.6.408: disqualifier scanner. Surfaces per-ship red flags inline under
# SHIP-ELIGIBLE / STILL-CONFIRMING / NEW-CANDIDATES entries so first-pass
# digest reads don't miss context that's buried elsewhere in the digest.
# Motivated by 2026-08-13 session review: 4 wrong ship reads in one morning,
# each because a disqualifier existed (THIN keyword in the same verdict line,
# sibling vs_l6 WATCH verdict 3000 lines down, PROPOSED CONFIG matching live).
_DISQUAL_KEYWORDS = ("THIN", "UNSTABLE", "CHURN", "MARGINAL")


def _walkforward_already_live(name, log_dir):
    """For walkforward_*_validator scripts, return a warning if PROPOSED
    CONFIG lines match the current live config from applied_layer_audit.
    Returns None on no match or missing data.

    Motivated by 2026-08-13 walkforward_l3l4_validator misread: script's
    'L3 ship 3 fields, L4 ship 2 fields' verdict language reads as a NEW
    ship signal, but the proposed L3={wg,ch,cm}/L4={cc,ch} matched the
    already-deployed config verbatim. The 'shipped-if-different' framing
    is missing from the verdict line itself."""
    try:
        log = (log_dir / f"{name}.log").read_text()
        applied = (log_dir / "applied_layer_audit.log").read_text()
    except (FileNotFoundError, OSError):
        return None

    def _parse_set(s):
        import ast
        try:
            v = ast.literal_eval(s)
            return frozenset(v) if isinstance(v, (set, frozenset, list, tuple)) else None
        except Exception:
            return None

    m3 = re.search(r"L3_FIELDS\s*=\s*(\{[^}]+\})", log)
    m4 = re.search(r"L4_FIELDS\s*=\s*(\{[^}]+\})", log)
    proposed_l3 = _parse_set(m3.group(1)) if m3 else None
    proposed_l4 = _parse_set(m4.group(1)) if m4 else None

    live_l3 = frozenset(re.findall(r"L3_FIELDS:\s+(\w+)", applied))
    live_l4 = frozenset(re.findall(r"L4_FIELDS:\s+(\w+)", applied))

    if proposed_l3 is None or proposed_l4 is None:
        return None
    if proposed_l3 == live_l3 and proposed_l4 == live_l4:
        return (f"PROPOSED CONFIG matches current live config "
                f"(L3={sorted(live_l3)}, L4={sorted(live_l4)}) — no new ship")
    return None


def ship_disqualifiers(name, verdict, current, log_dir):
    """Return a list of disqualifier warning strings for a ship-eligible entry.
    Empty list = no known disqualifiers to surface.

    Checks:
      1. Verdict text keywords: THIN, UNSTABLE, CHURN, MARGINAL
      2. Sibling *_vs_l6 / *_vs_l4 verdicts in the hold or kill bucket
      3. walkforward_*_validator PROPOSED CONFIG matches live config
    """
    warnings = []
    v = (verdict or "").upper()
    for kw in _DISQUAL_KEYWORDS:
        if kw in v:
            warnings.append(f"⚠ verdict text contains '{kw}' — check before shipping")
            break

    for suffix in ("_vs_l6", "_vs_l4"):
        sib_name = f"{name}{suffix}"
        # Handle _stage suffixes: strip trailing _stageN before appending suffix
        variants = [sib_name]
        m = re.match(r"(.+)_stage\d+$", name)
        if m:
            variants.append(f"{m.group(1)}{suffix}")
        for candidate in variants:
            sib = current.get(candidate)
            if sib and sib.get("bucket") in ("hold", "kill"):
                sib_v = sib.get("verdict") or "?"
                short = sib_v if len(sib_v) <= 120 else sib_v[:117] + "..."
                warnings.append(f"⚠ sibling {candidate} bucket={sib['bucket']}: {short}")
                break

    if "walkforward_" in name and "_validator" in name:
        wf = _walkforward_already_live(name, log_dir)
        if wf:
            warnings.append(f"⚠ {wf}")

    return warnings


def load_prior_state():
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


STALE_WINDOW_DAYS = 3  # any script whose max date literal is older than
                       # today − STALE_WINDOW_DAYS is a fossil-window suspect.
DATE_LITERAL_RE = re.compile(r'"(20\d\d)-(\d\d)-(\d\d)T?')


def stale_window_audit():
    """Scan analysis/*.py for hardcoded date literals in window constants.

    Return a list of warning lines for scripts whose max date literal is
    older than today − STALE_WINDOW_DAYS. This catches the fossil-window
    class of bug: hardcoded WIN_A_LO/HI/WIN_FULL_LO/HI constants that
    were set once and never refreshed, causing the daily digest to
    re-read the same fossilized verdict for weeks. See
    [[feedback_fossil_windows]] (07-19 h/l4 narrow-add incident:
    7/7 gate cleared on a window that ended 8 days behind today).
    """
    import datetime
    analysis_dir = HERE.parent  # analysis/
    today = datetime.date.today()
    threshold = today - datetime.timedelta(days=STALE_WINDOW_DAYS)

    stale = []
    for py in sorted(analysis_dir.glob("*.py")):
        try:
            src = py.read_text()
        except OSError:
            continue
        # Only care about assignments to WIN_* names — this scopes the
        # audit to window constants and avoids false positives on scripts
        # that print historical dates in log text.
        max_date = None
        for line in src.splitlines():
            s = line.strip()
            if not s.startswith("WIN_"):
                continue
            for m in DATE_LITERAL_RE.finditer(line):
                try:
                    d = datetime.date(int(m.group(1)), int(m.group(2)),
                                      int(m.group(3)))
                except ValueError:
                    continue
                if max_date is None or d > max_date:
                    max_date = d
        if max_date is not None and max_date < threshold:
            age = (today - max_date).days
            stale.append(f"  ⚠ {py.name}: max window date {max_date.isoformat()} "
                        f"({age}d behind today)")
    return stale


def anomaly_detector_summary():
    """Return list of alert lines from anomaly_detector.json, or None if absent."""
    if not ANOMALY_DETECTOR_JSON_PATH.exists():
        return None
    try:
        doc = json.loads(ANOMALY_DETECTOR_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    fields = doc.get("fields") or {}
    lines = []
    for f, d in sorted(fields.items()):
        v = d.get("verdict")
        if v not in ("ANOMALY", "WATCH"):
            continue
        mae_pct = d.get("mae_pct_change")
        sigmas = d.get("d_fc_mean_sigmas")
        bin_shift = d.get("max_bin_shift_pp")
        parts = []
        if mae_pct is not None:
            parts.append(f"ΔMAE {mae_pct:+.1f}%")
        if sigmas is not None:
            parts.append(f"Δfc_mean {sigmas:+.1f}σ")
        if bin_shift is not None:
            parts.append(f"bin shift {bin_shift:.1f}pp")
        mark = "★" if v == "ANOMALY" else "⚠"
        lines.append(f"  {mark} {f}: {v} — {', '.join(parts)}")
    return lines


def nbm_regression_sentry_summary():
    """Return list of alert lines from nbm_regression_sentry.json, or None if absent."""
    if not NBM_SENTRY_JSON_PATH.exists():
        return None
    try:
        doc = json.loads(NBM_SENTRY_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    cells = doc.get("cells") or {}
    lines = []
    for key, c in sorted(cells.items()):
        v = c.get("verdict")
        if v not in ("HOT", "WATCH"):
            continue
        mark = "★" if v == "HOT" else "⚠"
        if c.get("marginal_available"):
            lines.append(
                f"  {mark} {c.get('field')}.{c.get('layer')}: {v} — "
                f"layer help {c.get('layer_help_pct_sustained'):+.1f}% → "
                f"{c.get('layer_help_pct_fresh'):+.1f}% "
                f"(Δ {c.get('marginal_degradation_pp'):+.1f}pp; "
                f"n_sust {c.get('n_paired_sustained'):,}, "
                f"n_fresh {c.get('n_paired_fresh'):,}; vs {c.get('input_layer')})"
            )
        else:
            mae_pct = c.get("mae_pct_change")
            lines.append(
                f"  {mark} {c.get('field')}.{c.get('layer')}: {v} — ΔMAE {mae_pct:+.1f}% "
                f"(sust {c.get('mae_sustained')}, fresh {c.get('mae_fresh')}, "
                f"n_sust {c.get('n_sustained'):,}, n_fresh {c.get('n_fresh'):,}) "
                "[absolute fallback — no input pair]"
            )
    return lines


def nbm_walkforward_divergence_summary():
    """Return list of divergence lines from nbm_walkforward.json, or None if absent."""
    if not NBM_WALKFORWARD_JSON_PATH.exists():
        return None
    try:
        doc = json.loads(NBM_WALKFORWARD_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    divergence = doc.get("divergence") or {}
    lines = []
    suppressed = []
    for cand in ("l3_nbm", "l4_nbm", "l5_nbm", "l6_nbm", "chp_nbm", "wdp_nbm"):
        d = divergence.get(cand) or {}
        add = list(d.get("add") or [])
        drop = list(d.get("drop") or [])
        kept_drop = []
        for f in drop:
            if (cand, f) in KNOWN_DISABLED_NBM_DROPS:
                suppressed.append((cand, f))
            else:
                kept_drop.append(f)
        drop = kept_drop
        if not add and not drop:
            continue
        parts = []
        if add:  parts.append(f"ADD {','.join(add)}")
        if drop: parts.append(f"DROP {','.join(drop)}")
        lines.append(f"  • {cand}: {'; '.join(parts)}")
    if suppressed:
        for cand, f in suppressed:
            reason = KNOWN_DISABLED_NBM_DROPS[(cand, f)]["reason"]
            lines.append(f"  · {cand} DROP {f} suppressed — {reason}")
    return lines


def nbm_skip_proposals_summary():
    """Return list of per-cell skip_table_nbm proposals from nbm_walkforward.json."""
    if not NBM_WALKFORWARD_JSON_PATH.exists():
        return None
    try:
        doc = json.loads(NBM_WALKFORWARD_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    props = doc.get("skip_proposals") or {}
    lines = []
    for lyr in ("l3_nbm", "l4_nbm", "l5_nbm", "l6_nbm", "chp_nbm", "wdp_nbm"):
        by_field = props.get(lyr) or {}
        for field, cells in sorted(by_field.items()):
            for c in cells:
                note = f" [{c['note']}]" if c.get("note") else ""
                lines.append(
                    f"  • {lyr} {field} {c.get('regime','*')} {c.get('band')}: "
                    f"n={c.get('n'):,} lift={c.get('lift_pct'):+.1f}%{note}"
                )
    return lines


def nbm_skip_earning_summary():
    """Return (remove_lines, watch_lines) from nbm_skip_earning_audit.json —
    skip cells that no longer earn their skip on recent data. REMOVE candidates
    clear both 14d fresh and 50d long windows; WATCH clears only 14d (flagged
    but not proposed for action)."""
    if not NBM_SKIP_EARNING_JSON_PATH.exists():
        return None, None
    try:
        doc = json.loads(NBM_SKIP_EARNING_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None, None
    removes = []
    watches = []
    for c in doc.get("per_cell") or []:
        sf = c.get("score_fresh") or c.get("score") or {}
        sl = c.get("score_long") or {}
        if c.get("verdict") == "REMOVE":
            removes.append(
                f"  • {c['layer']} {c['field']} {c['regime']} {c['band']}: "
                f"14d n={sf.get('n', 0):,} lift={sf.get('lift_pct', 0):+.2f}%  ·  "
                f"50d n={sl.get('n', 0):,} lift={sl.get('lift_pct', 0):+.2f}%"
            )
        elif c.get("verdict") == "WATCH":
            watches.append(
                f"  • {c['layer']} {c['field']} {c['regime']} {c['band']}: "
                f"14d lift={sf.get('lift_pct', 0):+.2f}% but 50d only "
                f"{sl.get('lift_pct', 0):+.2f}% (halves "
                f"{sl.get('halves_first_lift', 0):+.2f}/{sl.get('halves_second_lift', 0):+.2f}) — "
                f"regime-transient, hold"
            )
    return removes, watches


def nbm_skip_add_summary():
    """Return (confirmed_lines, fresh_lines, stale_lines) from
    nbm_skip_add_audit.json — walkforward's 14d ADD proposals rescored
    against a 50d long window. CONFIRMED clears both windows and
    both halves; FRESH is 14d-only regime-transient; STALE is 14d-hurts
    but 50d-helps (drop the proposal)."""
    if not NBM_SKIP_ADD_AUDIT_JSON_PATH.exists():
        return None, None, None
    try:
        doc = json.loads(NBM_SKIP_ADD_AUDIT_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None, None, None
    confirmed, fresh, stale = [], [], []
    for c in doc.get("proposals") or []:
        prefix = f"  • {c['layer']} {c['field']} {c['regime']} {c['band']}"
        if c.get("verdict") == "CONFIRMED":
            confirmed.append(
                f"{prefix}: 14d n={c.get('n_14d', 0):,} lift={c.get('lift_14d_pct', 0):+.2f}%  ·  "
                f"50d n={c.get('n_50d', 0):,} lift={c.get('lift_50d', 0):+.2f}% "
                f"(halves {c.get('lift_h1') or 0:+.2f}/{c.get('lift_h2') or 0:+.2f})"
            )
        elif c.get("verdict") == "FRESH":
            fresh.append(
                f"{prefix}: 14d lift={c.get('lift_14d_pct', 0):+.2f}% but 50d "
                f"{c.get('lift_50d') or 0:+.2f}% — regime-transient, hold"
            )
        elif c.get("verdict") == "STALE":
            stale.append(
                f"{prefix}: 14d lift={c.get('lift_14d_pct', 0):+.2f}% but 50d "
                f"{c.get('lift_50d') or 0:+.2f}% helping — drop proposal"
            )
    return confirmed, fresh, stale


def tempest_health_summary():
    """Alert line (or None) when the live Tempest feed is down or thin. Tempest
    is the only station source (WU throttled since ~10-07) and L2 depends on it."""
    import gzip
    try:
        from analysis._cache import cached_path
        raw = open(cached_path("https://data.wymancove.com/weather_data.json", max_age_hours=0.5), "rb").read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        doc = json.loads(raw)
    except Exception as e:
        return f"  ⚠ Tempest sentry: could not read live weather_data ({type(e).__name__})"
    src = (doc.get("sources") or {}).get("tempest") or {}
    stations = (doc.get("tempest") or {}).get("stations") or []
    valid = sum(1 for s in stations if s.get("valid"))
    expected = src.get("stations_expected") or 19
    ages = sorted(s["age_minutes"] for s in stations if s.get("age_minutes") is not None)
    med_age = ages[len(ages) // 2] if ages else None
    if "tempest" in (doc.get("stale_sources") or []) or src.get("status") == "error":
        return f"  ★ Tempest feed DOWN ({src.get('error') or 'stale fallback'}) — L2 has no station input"
    if valid < 0.75 * expected or (med_age is not None and med_age > 30):
        return f"  ⚠ Tempest feed thin: {valid}/{expected} valid, median age {med_age} min"
    return None


def serve_fallback_summary(doc=None, today=None):
    """Alert line (or None) when served recipes fell back (v0.7.209 serve_fallbacks_log.json), today + yesterday ET.
    Also flags a tally that stopped updating, since then fallbacks would go unseen."""
    from datetime import date, timedelta
    if doc is None:
        import gzip
        try:
            from analysis._cache import cached_path
            raw = open(cached_path("https://data.wymancove.com/serve_fallbacks_log.json", max_age_hours=0.5), "rb").read()
            doc = json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
        except Exception as e:
            return f"  ⚠ Serve fallbacks: could not read serve_fallbacks_log.json ({type(e).__name__})"
    today = today or date.today()
    days = doc.get("days") or {}
    want = [(today - timedelta(days=k)).isoformat() for k in (1, 0)]
    if not any(d in days for d in want):
        return f"  ⚠ Serve fallbacks: tally not updated since {max(days) if days else 'ever'} (collector not logging)"
    parts = []
    for d in want:
        r = days.get(d)
        if r and r.get("fallback_ticks"):
            fields = ", ".join(f"{f} {n} h" for f, n in sorted(r["by_field"].items(), key=lambda x: -x[1]))
            parts.append(f"{d[5:]}: {r['fallback_ticks']}/{r['ticks']} ticks ({fields})")
    if parts:
        # gate 4: a fallback that lasted more than one tick is a failure, not the top-of-hour lag
        persist = sorted({f"{f} {n} ticks" for d in want for f, n in ((days.get(d) or {}).get("max_streak") or {}).items() if n > 1})
        now = ", ".join(f"{f} {n} ticks" for f, n in sorted((doc.get("streak") or {}).items()))
        head = "  🔴 Served recipe on a FALLBACK for more than one tick" if persist else "  ⚠ Served recipes fell back"
        tail = (f" [longest run: {', '.join(persist)}" + (f"; ongoing now: {now}" if now else "") + "]") if persist else ""
        return head + " (stale table or missing input; see docs/SERVED_PATH.md): " + "; ".join(parts) + tail
    return None


REFIT_MAX_AGE_H = 36   # refitter runs 04:30 ET daily; one missed night is tolerated, two is not


def refit_staleness_summary(status=None, now=None):
    """Alert line (or None) when a cloud-refit served table, or the refitter itself, has not run for REFIT_MAX_AGE_H (gate 4:
    a staleness alarm on each table). Reads runtime_tables/_status.json. A table the refitter skipped on purpose (seasonal,
    e.g. sr sea-breeze in winter) carries no fitted_at and is exempt."""
    from datetime import datetime, timezone
    if status is None:
        try:
            from analysis._cache import cached_path
            raw = open(cached_path("https://data.wymancove.com/runtime_tables/_status.json", max_age_hours=0.5), "rb").read()
            status = json.loads(raw)
        except Exception as e:
            return f"  ⚠ Refitter: could not read runtime_tables/_status.json ({type(e).__name__})"
    now = now or datetime.now(timezone.utc)

    def age_h(stamp):
        try:
            t = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            return None
        return (now - (t if t.tzinfo else t.replace(tzinfo=timezone.utc))).total_seconds() / 3600

    bad = []
    run_age = age_h(status.get("last_run_at"))
    if run_age is None or run_age > REFIT_MAX_AGE_H:
        bad.append(f"refitter last ran {'never' if run_age is None else f'{run_age:.0f} h ago'}")
    elif status.get("last_run_ok") is False:
        bad.append("last refitter run reported failures")
    for name, st in sorted((status.get("tables") or {}).items()):
        if st.get("skipped") or not st.get("fitted_at"):
            continue
        a = age_h(st["fitted_at"])
        if a is None or a > REFIT_MAX_AGE_H or st.get("reason"):
            bad.append(f"{name} {'fit failed: ' + str(st['reason'])[:60] if st.get('reason') else f'fitted {a:.0f} h ago'}")
    if bad:
        return "  🔴 Refit staleness (gate 4): " + "; ".join(bad)
    return None


def cc_short_layer_summary(log=None, today=None, days=3):
    """Alert line (or None) when cc at 0-23h was served from anything but raw NBM (applied_layer l2_nbm) on a recent run day.
    The serve-fallback tally does not cover cc 0-23h (no applied tag on served hours), so read the pair log. 12-07: 0-5h served
    l1 for six runs (cc 2-5 Losing-list row, ledger losing_list_cc_2-5_reprove_12_18); every hour 12-08..12-18 was l2_nbm."""
    from datetime import date, timedelta
    from analysis.urma_blend_wf import LOG
    log = log or LOG
    today = today or date.today()
    want = {(today - timedelta(days=k)).isoformat() for k in range(days)}
    rx = re.compile(r'"field": ?"cc"')
    bad = {}
    try:
        with open(log) as fh:
            for line in fh:
                if not rx.search(line):
                    continue
                r = json.loads(line)
                d, lead = (r.get("run_time") or "")[:10], r.get("lead_h")
                if d not in want or lead is None or not 0 <= lead < 24 or r.get("applied_layer") in (None, "l2_nbm"):
                    continue
                b = bad.setdefault(d, {})
                b[r["applied_layer"]] = b.get(r["applied_layer"], 0) + 1
    except OSError as e:
        return f"  ⚠ cc 0-23h layer check: could not read the pair log ({type(e).__name__})"
    if not bad:
        return None
    parts = [f"{d[5:]}: " + ", ".join(f"{k} {n} h" for k, n in sorted(v.items())) for d, v in sorted(bad.items())]
    return "  ⚠ cc 0-23h served from a layer other than raw NBM (l2_nbm): " + "; ".join(parts)


def serve_switch_drift_summary(live=None, repo=None):
    """Alert line (or None) when the live serve switches (runtime_tables/urma_blend_serve.json, read by the collector)
    differ from the repo copy (the source of truth; `make push-serve-switches` publishes it)."""
    from pathlib import Path
    if repo is None:
        repo = json.loads((Path(__file__).resolve().parents[2] / "weather_collector/data/urma_blend_serve.json").read_text())
    if live is None:
        try:
            from analysis._cache import cached_path
            live = json.loads(open(cached_path("https://data.wymancove.com/runtime_tables/urma_blend_serve.json",
                                               max_age_hours=0.5)).read())
        except Exception as e:
            return f"  ⚠ Serve switches: could not read the live copy ({type(e).__name__}); collector may be on the bundled file"
    diff = sorted(k for k in set(live) | set(repo) if live.get(k) != repo.get(k))
    if diff:
        return f"  ★ Serve switches: live copy differs from repo on {', '.join(diff)} (run make push-serve-switches, or commit the live state)"
    return None


def marine_layer_anomaly_summary():
    """Return (line, suppression_entry_or_None). `line` is the alert text or None
    if no alert. If a suppression matches, the alert routes to the Suppressed
    section instead of the top-of-digest slot."""
    if not MARINE_LAYER_ANOMALY_JSON_PATH.exists():
        return None, None
    try:
        doc = json.loads(MARINE_LAYER_ANOMALY_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None, None
    verdict = doc.get("verdict")
    if verdict not in ("COLLAPSE", "DECAY"):
        return None, None
    base = doc.get("in_bin_bias_baseline_mean")
    rec = doc.get("in_bin_bias_recent_mean")
    if base is None or rec is None:
        line = f"  ★ MLC in-bin bias: {verdict}"
    else:
        mark = "★" if verdict == "COLLAPSE" else "⚠"
        line = f"  {mark} MLC in-bin bias: {verdict} — baseline {base:+.2f} → recent {rec:+.2f} (Δ {rec - base:+.2f})"
    suppression = check_suppression("marine_layer_anomaly", signal=verdict, verdict=verdict)
    return line, suppression


def sustained_vs_fresh(series_for_field, tail_days, window_days):
    """Aggregate Prod-vs-Raw over the trailing `window_days`, weighted by n.

    Reads a series_for_field dict shaped {layer: {day: {mae, n, ...}}}.
    Returns (pct, n_total) or (None, 0) if there's no usable data.

    Weighted aggregation avoids day-level ratio noise on small-n days —
    each day contributes proportional to its sample size. Same math as
    a pooled MAE across the window, keeps consistency with how digest
    scripts report."""
    raw_series = series_for_field.get("raw", {}) or {}
    prod_series = (series_for_field.get("prod_real") or
                   series_for_field.get("prod") or {})
    if not isinstance(raw_series, dict) or not isinstance(prod_series, dict):
        return None, 0
    window = tail_days[-window_days:] if len(tail_days) >= window_days else tail_days
    prod_num = raw_num = n_tot = 0
    for day in window:
        r = raw_series.get(day) or {}
        p = prod_series.get(day) or {}
        raw_mae = r.get("mae") if isinstance(r, dict) else r
        prod_mae = p.get("mae") if isinstance(p, dict) else p
        n = (r.get("n") if isinstance(r, dict) else 0) or 0
        if raw_mae is None or prod_mae is None or n <= 0 or raw_mae <= 0.05:
            continue
        prod_num += prod_mae * n
        raw_num += raw_mae * n
        n_tot += n
    if n_tot == 0 or raw_num == 0:
        return None, 0
    pct = (prod_num - raw_num) / raw_num * 100.0
    return pct, n_tot


FIXED_TRUTH_SENTRY = {"t": "URMA", "dp": "URMA", "ws": "URMA", "wg": "URMA", "h": "Mesonet 6-47h"}


def fixed_truth_sentry_series():
    """Prod-vs-Raw per valid day on each field's fixed truth (plan Step 3.1, 11-22), from the local
    pair log: t/dp/ws/wg on URMA, h on observed_stations (the Mesonet) at leads >= 6 h (L2 reads the
    same stations below that). Raw = forecast_l1 (raw HRRR), prod = forecast_{applied_layer}, same rows.
    The pair log's `observed` is partly model, so sentries on it fired false alarms (t 11-20, h/dp 11-22).

    Returns {field: (acc, sorted days)} with acc = {"raw": {day: {mae, n}}, "prod_real": {...}}, or {}."""
    log = Path.home() / ".cache" / "myweather" / "forecast_error_log.jsonl"
    if not log.exists():
        return {}
    try:
        sys.path.insert(0, str(HERE.parent.parent))
        from analysis.truth_compare import _urma, _urma_t, _utc_hour
        from analysis._truth import wind_open
        urma = {"t": _urma_t(), "dp": _urma("DPT", "urma_truth_dpt.json"),
                "ws": _urma("WIND", "urma_truth_wind.json"), "wg": _urma("GUST", "urma_truth_gust.json")}
    except Exception:
        return {}
    acc = {f: {"raw": {}, "prod_real": {}} for f in FIXED_TRUTH_SENTRY}
    rx = re.compile(r'"field": ?"(t|dp|ws|wg|h)"')
    with open(log) as fh:
        for line in fh:
            m = rx.search(line)
            if not m:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            f = r.get("field")
            if f not in acc:
                continue
            if f == "h":
                if (r.get("lead_h") or 0) < 6:
                    continue
                tr = r.get("observed_stations")
            elif not wind_open(r):   # 11-28: ws/wg on URMA only in directions the Cove is open to
                continue
            else:
                tr = (urma.get(f) or {}).get(_utc_hour(r.get("valid_time") or ""))
            ap = r.get("applied_layer")
            prod = r.get(f"forecast_{ap}") if ap else None
            if prod is None:
                prod = r.get("forecast")
            raw = r.get("forecast_l1")
            if tr is None or prod is None or raw is None:
                continue
            day = r["valid_time"][:10]
            for key, v in (("raw", raw), ("prod_real", prod)):
                a = acc[f][key].setdefault(day, {"sum": 0.0, "n": 0})
                a["sum"] += abs(v - tr)
                a["n"] += 1
    out = {}
    for f, sf in acc.items():
        for s_ in sf.values():
            for a in s_.values():
                a["mae"] = a.pop("sum") / a["n"]
        days = sorted(sf["raw"])
        if days:
            out[f] = (sf, days)
    return out


def regression_sentry():
    """Return list of alert lines classifying each field's Prod-vs-Raw state
    into one of four verdicts by comparing a sustained (7d) vs fresh (3d)
    window. See constants block for the classifier.

    Motivation: flat 7d averaging lags interventions by 7 days. During that
    lag the sentry either mis-fires (post-intervention window still red from
    old damage) or misses fresh damage (drowned out by prior clean days).
    Pairing the windows separates 'sustained state' from 'current state'
    honestly and turns the divergence itself into a signal (HEALING when
    old > new, FRESH FIRE when new > old).

    Reads mae_over_time.json. Returns None if the file is missing or
    malformed (silent — this is diagnostic, not blocking)."""
    if not MAE_OVER_TIME_JSON_PATH.exists():
        return None
    try:
        doc = json.loads(MAE_OVER_TIME_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    days = doc.get("days") or []
    series = doc.get("series") or {}
    if not days:
        return []

    lines = []
    healing = []
    watch = []
    fixed = fixed_truth_sentry_series()
    for field in sorted(series.keys()):
        sf = series.get(field) or {}
        if field in fixed:
            # 11-22: every field the scorecard grades on a fixed truth is sentried on it too.
            sf, days_f, field = fixed[field][0], fixed[field][1], f"{field} ({FIXED_TRUTH_SENTRY[field]} truth)"
        else:
            days_f = days
        s_pct, s_n = sustained_vs_fresh(sf, days_f, SENTRY_SUSTAINED_DAYS)
        f_pct, f_n = sustained_vs_fresh(sf, days_f, SENTRY_FRESH_DAYS)
        if s_pct is None and f_pct is None:
            continue

        # THIN guard: report thin fresh window when it has <MIN_N.
        # Still show sustained if hot (real signal, just no fresh corroboration).
        thin_fresh = f_pct is None or f_n < SENTRY_MIN_N_PER_WINDOW
        thin_sustained = s_pct is None or s_n < SENTRY_MIN_N_PER_WINDOW

        s_hot = (s_pct is not None) and (s_pct >= SENTRY_HOT_PCT)
        f_hot = (f_pct is not None) and (f_pct >= SENTRY_HOT_PCT)
        f_cool = (f_pct is not None) and (f_pct < SENTRY_FRESH_COOL_PCT)

        def fmt(p, n): return f"{p:+.1f}% (n={n:,})" if p is not None else "n/a"

        if s_hot and f_hot:
            lines.append(f"  ⚠ {field}: SUSTAINED FIRE — 7d {fmt(s_pct, s_n)}, "
                         f"3d {fmt(f_pct, f_n)}. Real regression, ship a fix.")
        elif s_hot and f_cool and not thin_fresh:
            healing.append(f"  ✓ {field}: HEALING — 7d {fmt(s_pct, s_n)}, "
                           f"3d {fmt(f_pct, f_n)}. Intervention landed; watch it roll off.")
        elif f_hot and not s_hot and not thin_fresh:
            lines.append(f"  🔥 {field}: FRESH FIRE — 7d {fmt(s_pct, s_n)}, "
                         f"3d {fmt(f_pct, f_n)}. New regression, catch it early.")
        elif s_hot and thin_fresh:
            # Sustained hot, fresh window can't disambiguate — show as watch.
            watch.append(f"  ? {field}: SUSTAINED hot ({fmt(s_pct, s_n)}) but fresh window THIN "
                         f"({fmt(f_pct, f_n)}). Wait a day.")
        # else: both cool → clean, no line

    return lines + healing + watch


def layer_shape_sentry():
    """Return alert lines for (field, layer, lead_band) combos where the
    production layer is hurting worse than raw at a specific band. Catches
    the τ-too-long / band-conditional failure mode that daily-total
    regression_sentry can't see because band-level breaches average out
    across the 48h horizon.

    Reads tsDoc's per_layer_mae_by_lead + per_layer_n_by_lead. For each
    field's production layer, compares band-averaged production MAE vs
    raw MAE. Fires per-band if delta ≥ LAYER_SHAPE_THRESHOLD_PCT with
    n ≥ LAYER_SHAPE_MIN_N_PER_BAND.

    Also detects τ-suspect signature: production layer HELPS at 0-5h
    (delta ≤ LAYER_SHAPE_TAU_HELP_PCT) AND HURTS at some later band
    (delta ≥ LAYER_SHAPE_TAU_HURT_PCT). This is the shape that hid h
    from us — L2 helps short, hurts long, day-total looks fine.

    Silent on missing file. Diagnostic, not blocking."""
    try:
        from analysis._cache import cached_path
        with open(cached_path(TIMESERIES_DIAGNOSTIC_URL, max_age_hours=6)) as f:
            tsd = json.load(f)
    except Exception:
        return None
    mae = tsd.get("per_layer_mae_by_lead") or {}
    n_by = tsd.get("per_layer_n_by_lead") or {}
    if not mae:
        return []

    def _band_avg(arr, lo, hi):
        if not isinstance(arr, list):
            return None, 0
        vals = []
        for i in range(lo, min(hi, len(arr))):
            if arr[i] is not None:
                vals.append(arr[i])
        return (sum(vals) / len(vals) if vals else None), len(vals)

    def _band_n(arr, lo, hi):
        if not isinstance(arr, list):
            return 0
        return sum(arr[i] for i in range(lo, min(hi, len(arr))) if arr[i])

    lines = []
    tau_suspects = []
    for field in sorted(mae.keys()):
        layers = mae[field] or {}
        raw_arr = layers.get("l1")
        if not raw_arr:
            continue
        # Pick production series. Prefer explicit `production` key; else fall
        # back to deepest non-raw layer with data.
        prod_arr = layers.get("production")
        prod_key = "production"
        if not prod_arr:
            for k in ("wdp", "chp", "clp", "l6", "l5", "l4", "l3", "l2"):
                if isinstance(layers.get(k), list):
                    prod_arr = layers[k]
                    prod_key = k
                    break
        if not prod_arr:
            continue
        band_deltas = {}  # label -> pct
        for lo, hi, lbl in LAYER_SHAPE_BANDS:
            r, _ = _band_avg(raw_arr, lo, hi)
            p, _ = _band_avg(prod_arr, lo, hi)
            n_band = _band_n(n_by.get(field, {}).get("l1"), lo, hi)
            if r is None or p is None or r == 0 or n_band < LAYER_SHAPE_MIN_N_PER_BAND:
                continue
            pct = (p - r) / r * 100.0
            band_deltas[lbl] = pct
            if pct >= LAYER_SHAPE_THRESHOLD_PCT:
                lines.append(
                    f"  ⚠ {field}/{prod_key}@{lbl}: production +{pct:.1f}% vs raw "
                    f"(raw {r:.2f}, prod {p:.2f}, n={n_band})"
                )
        # τ-signature check: helps short, hurts long. Gated on L2 actually
        # being applied at the hurt band — a "helps short, hurts long" shape
        # is only a decay-τ problem if L2 is materially the top-of-stack
        # correction at the long band. When L2 has fully decayed (L2 MAE
        # matches L1 within 1%), the hurt must be coming from something
        # above L2 (selector routing, deeper layer). Flagging those as
        # τ-suspect misdirects the fix — 2026-09-08 t case: L2 τ=4h had
        # fully decayed by lead 6, sentry still labeled it τ-suspect but
        # the real driver was the L1 selector routing to NBM at 12-27h.
        L2_APPLIED_MIN_PCT = 1.0
        l2_arr = layers.get("l2")
        def _l2_applied(lbl_lo, lbl_hi):
            if not l2_arr:
                return False
            r_v, _ = _band_avg(raw_arr, lbl_lo, lbl_hi)
            l2_v, _ = _band_avg(l2_arr, lbl_lo, lbl_hi)
            if r_v is None or l2_v is None or r_v == 0:
                return False
            return abs(l2_v - r_v) / r_v * 100.0 >= L2_APPLIED_MIN_PCT
        _band_bounds = {lbl: (lo, hi) for lo, hi, lbl in LAYER_SHAPE_BANDS}
        short = band_deltas.get("0-5h")
        long_hurts_raw = [(lbl, band_deltas[lbl]) for lbl in ("6-11h", "12-23h", "24-47h")
                         if lbl in band_deltas and band_deltas[lbl] >= LAYER_SHAPE_TAU_HURT_PCT]
        long_hurts = [(lbl, pct) for lbl, pct in long_hurts_raw
                      if _l2_applied(*_band_bounds[lbl])]
        if short is not None and short <= LAYER_SHAPE_TAU_HELP_PCT and long_hurts:
            hurt_txt = ", ".join(f"{lbl} {pct:+.1f}%" for lbl, pct in long_hurts)
            tau_suspects.append(
                f"  ★ {field}/{prod_key} τ-suspect: helps 0-5h ({short:+.1f}%) "
                f"but hurts {hurt_txt}. Classic 'decay time-constant too long' "
                f"signature — shorten τ or add lead-band SKIP."
            )
    # τ-suspects head the section — they're the most actionable.
    return tau_suspects + lines


FIELD_SKIP_DIVERGENCE_PCT = 5.0
FIELD_SKIP_DERIVED_EXEMPT = frozenset({"cc"})  # cc is Ccd-derived; prod ≠ raw by design.


def field_skip_sanity_check():
    """For each field in cloud_saturation_correction._FIELD_SKIP, prod_real
    should equal raw (Lc is off; no other layer touches the field). If it
    diverges, something is stamping applied_layer to a specialist that
    shouldn't be running.

    Added v0.6.390j after the clp-shadow-stamp bug ran silently for 5 days
    (07-27 → 08-01) inflating cl.prod_real to shadow values while real
    production tracked raw. See [[feedback_shadow_write_applied_layer_trap]].

    Silent on missing files. Diagnostic, not blocking."""
    if not MAE_OVER_TIME_JSON_PATH.exists():
        return None
    try:
        doc = json.loads(MAE_OVER_TIME_JSON_PATH.read_text())
        from weather_collector.processors.cloud_saturation_correction import _FIELD_SKIP
    except Exception:
        return None
    series = doc.get("series") or {}
    days = doc.get("days") or []
    if not days or not _FIELD_SKIP:
        return []

    def _trailing_mean(sf, layer, n_days):
        vals = []
        for day in days[-n_days:]:
            row = (sf.get(layer) or {}).get(day) or {}
            m = row.get("mae")
            if m is not None:
                vals.append(m)
        return sum(vals) / len(vals) if vals else None

    lines = []
    for field in sorted(_FIELD_SKIP):
        if field in FIELD_SKIP_DERIVED_EXEMPT:
            continue
        sf = series.get(field) or {}
        raw = _trailing_mean(sf, "raw", SENTRY_SUSTAINED_DAYS)
        prod = _trailing_mean(sf, "prod_real", SENTRY_SUSTAINED_DAYS)
        if raw is None or prod is None or raw == 0:
            continue
        pct = (prod - raw) / raw * 100.0
        if abs(pct) >= FIELD_SKIP_DIVERGENCE_PCT:
            lines.append(
                f"  ⚠ {field}: FIELD_SKIP'd (no active correction) but "
                f"prod_real diverges from raw by {pct:+.1f}% over 7d "
                f"(raw {raw:.2f}, prod {prod:.2f}). Something is stamping "
                f"applied_layer to a layer that shouldn't be running — "
                f"check forecast_snapshot._derive_applied_layer guards."
            )
    return lines


def persistence_skill_watch():
    """Return (regression_lines, at_risk_lines, prod_delta_lines). Compares today's
    h_persistence_skill.json against last run's snapshot; overwrites the snapshot.

    Regression: field was ADDS VALUE last run, isn't today.
    At-risk: currently ADDS VALUE but pooled skill below PERSISTENCE_SKILL_THIN_MARGIN.
    Prod-delta: |skill_prod_mae_pooled - skill_l4_mae_pooled| >= 0.02 — specialists
      or L3 actually moving the number vs the L4-only reference.
    """
    if not PERSISTENCE_SKILL_JSON_PATH.exists():
        return None, None, None
    try:
        today = json.loads(PERSISTENCE_SKILL_JSON_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None, None, None
    fields_today = today.get("fields") or {}
    if not fields_today:
        return None, None, None

    prior_fields = {}
    if PERSISTENCE_SKILL_SNAPSHOT_PATH.exists():
        try:
            prior_fields = (json.loads(PERSISTENCE_SKILL_SNAPSHOT_PATH.read_text())
                            .get("fields") or {})
        except (json.JSONDecodeError, OSError):
            prior_fields = {}

    regression_lines = []
    at_risk_lines = []
    prod_delta_lines = []
    for f in sorted(fields_today.keys()):
        info = fields_today[f] or {}
        v_today = info.get("verdict")
        skill = info.get("skill_l4_mae_pooled")
        skill_prod = info.get("skill_prod_mae_pooled")
        v_prior = (prior_fields.get(f) or {}).get("verdict")
        skill_prior = (prior_fields.get(f) or {}).get("skill_l4_mae_pooled")
        if v_prior == "ADDS VALUE" and v_today != "ADDS VALUE":
            sk_txt = f"skill {skill:+.2f}" if skill is not None else "skill n/a"
            sk_prior_txt = f" (was {skill_prior:+.2f})" if skill_prior is not None else ""
            regression_lines.append(
                f"  ⚠ {f}: ADDS VALUE → {v_today} — {sk_txt}{sk_prior_txt}"
            )
        if v_today == "ADDS VALUE" and skill is not None and skill < PERSISTENCE_SKILL_THIN_MARGIN:
            at_risk_lines.append(
                f"  · {f}: ADDS VALUE but pooled skill {skill:+.2f} "
                f"(< {PERSISTENCE_SKILL_THIN_MARGIN:+.2f} margin — could slip)"
            )
        # Prod-vs-L4 delta: catches cases where L3 or specialists move the
        # persistence skill number materially. Positive delta = Production
        # helps vs L4 (specialists working). Negative = Production hurts vs L4
        # (L3/specialist damaging skill; wg L3 and ch L3 pattern).
        if (skill is not None and skill_prod is not None
                and abs(skill_prod - skill) >= 0.02):
            direction = "→" if skill_prod > skill else "↓"
            prod_delta_lines.append(
                f"  {direction} {f}: L4 {skill:+.2f} → Prod {skill_prod:+.2f} "
                f"(Δ {skill_prod - skill:+.2f})"
            )

    snapshot = {
        "recorded_at": today.get("generated_at"),
        "fields": {
            f: {
                "verdict": (info or {}).get("verdict"),
                "skill_l4_mae_pooled": (info or {}).get("skill_l4_mae_pooled"),
                "skill_prod_mae_pooled": (info or {}).get("skill_prod_mae_pooled"),
            }
            for f, info in fields_today.items()
        },
    }
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        PERSISTENCE_SKILL_SNAPSHOT_PATH.write_text(
            json.dumps(snapshot, indent=2, sort_keys=True)
        )
    except OSError:
        pass
    return regression_lines, at_risk_lines, prod_delta_lines


SELECTOR_WORK = Path(__file__).resolve().parent / "selector_open_work.txt"


def mesonet_cove_test_status(path=None):
    """One line for the pre-registered Cove-side temperature / dew point test (plan 1.8). Reads
    analysis/mesonet_cove_qualify.json, which the digest regenerates. The scorer withholds scores until every
    reference has 10 nights; this line only reports progress, then the verdict once it exists."""
    p = Path(path) if path else Path(__file__).resolve().parent.parent / "mesonet_cove_qualify.json"
    if not p.exists():
        return ["  Mesonet Cove-side test (plan 1.8): no result file yet (analysis.mesonet_cove_qualify did not run)"]
    try:
        d = json.load(open(p))
        import time as _time
        age_d = (_time.time() - p.stat().st_mtime) / 86400
        refs = d["references"]
        need = d.get("min_nights", 10)
        stale = " — STALE (digest did not refresh it)" if age_d > 2 else ""
        if all(r.get("eligible") for r in refs.values()):
            v = d["verdict"]
            return [f"  Mesonet Cove-side test (plan 1.8): read 12-10, t/dp still graded on URMA. Today: t qualifies: {v['t'].get('qualifies')} · "
                    f"dp qualifies: {v['dp'].get('qualifies')}{stale}"]
        parts = " · ".join(f"{k} {r['nights']}/{need}" for k, r in refs.items())
        return [f"  Mesonet Cove-side test (plan 1.8): waiting, nights {parts}; no scores shown until all reach {need} (earliest read ~12-06){stale}"]
    except Exception as e:  # noqa: BLE001
        return [f"  Mesonet Cove-side test (plan 1.8): result file unreadable ({e})"]


def losing_ledger_closed(rows, today, max_age_days=3):
    """{(field, band): 'MM-DD'} for losing-list cells with a ship_tests.jsonl verdict row
    (test == losing_list_<field>_<band>_inspection) newer than max_age_days. Expires on purpose:
    a 'closed' note is re-proved with numbers after 3 days (CLAUDE.md 0a)."""
    from datetime import datetime
    out = {}
    for r in rows:
        t = r.get("test") or ""
        m = re.fullmatch(r"losing_list_(\w+?)_([\d-]+)_inspection", t)
        if not m:
            continue
        try:
            d = datetime.strptime(r["ts"][:10], "%Y-%m-%d")
        except (KeyError, ValueError):
            continue
        if 0 <= (today - d).days <= max_age_days:
            out[(m.group(1), m.group(2))] = max(out.get((m.group(1), m.group(2)), ""), r["ts"][5:10])
    return out


ROADMAP = HERE / "roadmap.json"
BEHIND_GRACE_DAYS = 3


def roadmap_lines(today=None):
    """12-21: v0.8 milestones (docs/ROADMAP.md) with due dates; a gate more than BEHIND_GRACE_DAYS past due and not done is BEHIND."""
    from datetime import date
    today = today or date.today()
    try:
        gates = json.loads(ROADMAP.read_text())["gates"]
    except (OSError, ValueError, KeyError) as e:
        return [f"  ⚠ roadmap unreadable ({e})"]
    out = ["  🗺  ROADMAP TO v0.8 (docs/ROADMAP.md; behind = > 3 d past due, not done)"]
    for g in gates:
        due = date.fromisoformat(g["due"])
        late = (today - due).days
        if g.get("done"):
            st = f"done {g['done']}"
        elif late > BEHIND_GRACE_DAYS:
            st = "waiting on weather (rain reads lack wet days)" if g.get("waiting_on_weather") else f"🔴 BEHIND {late} d"
        elif late >= 0:
            st = f"due now ({late} d past)"
        else:
            st = f"{-late} d left"
        out.append(f"    gate {g['id']:<4} due {g['due']}  {st:<22} {g['name']}")
    return out


def big_miss_lines(doc=None, today=None):
    """01-01: where served loses to the normal source by kind of weather (analysis/big_miss_watch.py)."""
    from datetime import date
    if doc is None:
        try:
            doc = json.loads((HERE.parent / "output" / "big_miss_watch.json").read_text())
        except (OSError, ValueError):
            doc = {}
    if not doc.get("built"):
        return ["  ⚠ BEHIND BY WEATHER TYPE: report missing (analysis/big_miss_watch.py)"]
    stale = "" if doc["built"][:10] == str(today or date.today()) else f" ⚠ stale, built {doc['built'][:10]}"
    out = [f"  🌦  BEHIND BY WEATHER TYPE (>= 5% worse than weather.gov, wg vs raw NBM; >= 7 days){stale}"]
    behind = [c for c in doc.get("cells", []) if c.get("behind")]
    for c in behind:
        out.append(f"    {c['field']:3} {c['group']:24} served {c['served']:.3g} vs {c['bar']:.3g} ({c['days']} d, {c['rows']} rows)")
    return out if behind else out + ["    none"]


def selector_status():
    """Selector block for the head of the digest (CLAUDE.md §0a). The selector
    is the work; the sentries below it are health checks. Grade = Selector
    Score from per_field_scoring.json (served vs best fixed routing, scaled by
    what the best constant HRRR/NBM blend weight could have gained)."""
    out = ["=" * 50,
           "👤 ROLES: CLAUDE = FOUNDER. JOE = PRINCIPAL INVESTOR.",
           "   The startup: a Cove/Marblehead forecast that beats what a normal user gets: weather.gov (NWS forecast)",
           "   for t/dp/ws/wd/pp, NBM for its other fields, HRRR only where neither. Joe wants it to succeed; that is all you need from him.",
           "   Your one constraint: you work through Joe's terminal. You do not run on your own.",
           "   When Joe types the digest: say what pushes the product forward, then DO it. Never ask Joe a question.",
           "   Before building anything: name the baseline (what the normal user sees) and whether it moves us past it.",
           "   Every session moves the selector forward: a ship, or the test that decides one. Triage is not progress.",
           "   Report what shipped and what is next. Joe has had to say all of this dozens of times.",
           "=" * 50,
           "🎯 SELECTOR — the work. Read this first; alerts below are health checks.", "=" * 50]
    # 12-13 (Joe: "we never actually do anything after the digest"): the Losing list is the agenda. Every field x band where
    # served loses to the normal source on independent truth, forecasts issued after the band's last serve change
    # (analysis/losing_list.py, run by the digest). The top non-THIN LOSING / losing? line is today's work; the session ends
    # with a ship or a ledger row (ship_tests.jsonl) on it.
    try:
        ll = json.loads((HERE.parent / "output" / "losing_list.json").read_text())
        from analysis.losing_list import lines as _ll_lines
        bad = [r for r in ll["rows"] if r["state"] in ("LOSING", "losing?") and not r["mixed"]]
        thin = [r for r in ll["rows"] if r["state"] in ("LOSING", "losing?") and r["mixed"]]
        out.append(f"  🔴 LOSING LIST ({ll['generated']}; served vs normal source, forecasts issued since each band's last change)")
        try:
            from datetime import datetime as _dt
            _led = [json.loads(x) for x in (HERE / "ship_tests.jsonl").read_text().splitlines() if x.strip()]
            closed = losing_ledger_closed(_led, _dt.now())
        except (OSError, ValueError):
            closed = {}
        if bad:
            out.extend(f"    {ln}" for ln in _ll_lines(bad))
            opn = [r for r in bad if (r["field"], r["band"]) not in closed]
            if opn:
                out.append(f"    → TODAY'S WORK: {opn[0]['field']} {opn[0]['band']}. End the session with a ship or a ship_tests.jsonl verdict on it.")
            if len(opn) < len(bad):
                out.append("    ledger verdict < 3 d old (re-prove after that): " + ", ".join(f"{r['field']} {r['band']} ({closed[(r['field'], r['band'])]})" for r in bad if (r["field"], r["band"]) in closed))
            if not opn:
                out.append("    nothing open on the losing list: work the largest 'level' gap or a new input")
        else:
            out.append("    nothing losing with >= 5 days: work the largest 'level' gap or a new input")
        if thin:
            # 12-21: errors, not %: card rows are one value per day, so a near-perfect weather.gov day (0.16 F) made a 2.8 F card miss read -1701%
            out.append(f"    thin (too few days since the change, not trusted; served vs base error): " + ", ".join(f"{r['field']} {r['band']} {r['served']:.3g} vs {r['base']:.3g} ({r['days']} d)" for r in thin))
        lv = [r for r in ll["rows"] if r["state"] == "level" and not r["mixed"]]
        if lv:
            out.append("    level (not yet beating it): " + ", ".join(f"{r['field']} {r['band']} {r['gain']:+.1f}%" for r in lv))
    except (OSError, ValueError, KeyError, ImportError) as e:
        out.append(f"  ⚠ Losing list unavailable ({e}); run PYTHONPATH=. .venv/bin/python -m analysis.losing_list")
    try:
        doc = json.loads((HERE.parent / "output" / "per_field_scoring.json").read_text())
        w7 = doc["windows"]["7d"]["per_field"]
        w24 = (doc["windows"].get("24h") or {}).get("per_field") or {}
    except (OSError, KeyError, json.JSONDecodeError) as e:
        return out + [f"  ⚠ per_field_scoring.json unreadable ({e})", ""]

    def num(v, fmt):
        if isinstance(v, (int, float)):
            return format(v, fmt)
        width = re.match(r"\d*", fmt).group(0)
        return "—".rjust(int(width) if width else 0)

    rows, flat = [], []
    for f, x in w7.items():
        head = x.get("selector_headroom_pct")
        if head is None or head < 2.0:
            flat.append(f)
            continue
        rows.append((head, f, x))
    rows.sort(key=lambda r: -r[0])
    out.append(f"  7d (score: 100 = best blend rule fit on the prior 14d, 0 = best fixed routing, − = worse)")
    tr = doc.get("truth") or {}
    if tr:   # 11-27: graded on the scorecard's fixed truths, not the model-blended `observed`
        groups = {}
        for f, t in tr.items():
            groups.setdefault(t, []).append(f)
        out.append("  truth: " + " · ".join(f"{'/'.join(fs)} on {t}" for t, fs in groups.items()) + " · other fields on logged observed")
    else:
        out.append("  ⚠ truth: logged observed (model-blended); per_field_scoring.json predates the 11-27 fixed-truth change")
    out.append(f"  {'field':5} {'score':>7} {'24h':>7} {'room':>6} {'left':>6} {'24h vs fx':>9}  {'served':>7} {'fixed':>7} {'blend':>7}  rule   (room = best blend vs best FIXED; left = best blend vs SERVED)")
    for head, f, x in rows:
        # The score divides by headroom: at 24h a 5% headroom turns a 15% gap
        # into −287. Under 10% headroom the 24h score is not a read, so show n/m.
        _sv, _bl = x.get("chosen_prod_mae"), x.get("best_rule_mae")
        left_txt = f"{100 * (_sv - _bl) / _sv:5.1f}%" if isinstance(_sv, (int, float)) and isinstance(_bl, (int, float)) and _sv else "—"
        w24_f = w24.get(f) or {}
        w24_head = w24_f.get("selector_headroom_pct")
        w24_score = "n/m".rjust(7) if (w24_head is not None and w24_head < 10.0) else num(w24_f.get("selector_score_pct"), "7.1f")
        # 24h vs fixed is shown even when the 24h score is n/m: its sign is the
        # live read (served vs always-HRRR/NBM on the same 24h rows), and n/m
        # on a small headroom hid an 18% loss on h (10-31).
        out.append(f"  {f:5} {num(x.get('selector_score_pct'), '7.1f')} "
                   f"{w24_score} {head:5.1f}% {left_txt:>6} {num(w24_f.get('selector_vs_fixed_pct'), '+8.1f')}%  "
                   f"{num(x.get('chosen_prod_mae'), '7.2f')} {num(x.get('best_fixed_mae'), '7.2f')} "
                   f"{num(x.get('best_rule_mae'), '7.2f')}  {x.get('best_rule_kind') or '—'}"
                   + ("  ← scored on METAR-shrunk cc, not a read; see URMA line" if f == "cc" and "cc" not in tr else "")
                   + ("  ← airport truth, blind above 12k ft; the ch read is ch_goes_score (GOES)" if f == "ch" else ""))
    if flat:
        out.append(f"  no room (<2%): {', '.join(flat)}")
    # 11-15: cc's scored `observed` (HRRR shrunk toward KBOS/KBVY METAR, ceilometers blind
    # above 12,000 ft) sits 13-15 points off URMA TCDC, so the cc row above measures the wrong
    # thing. The URMA line is the cc read: served vs raw NBM (the normal source) on URMA.
    try:
        cu = json.loads((HERE.parent / "output" / "truth_compare.json").read_text()).get("cc_urma") or {}
        parts = [f"{b} {v['total_lift_urma_pct']:+.1f}%" for b, v in (cu.get("bands") or {}).items() if v]
        if parts:
            out.append(f"  cc on URMA (served vs raw NBM, all days): {' · '.join(parts)}")
        # 11-15: the NWS gridpoint forecast (weather.gov) is what a person reads; raw NBM runs ~3F
        # cold at night at the Cove's cell, so "vs NBM" overstates the user-facing t gain.
        tcd = json.loads((HERE.parent / "output" / "truth_compare.json").read_text())
        nws = []
        # 11-20: t/dp/ws graded on URMA (wind truth = URMA, Joe 11-20); station truth was sheltered.
        for f in ("t", "dp", "ws"):
            v = ((tcd.get("fields") or {}).get(f) or {}).get("lead_2h_plus") or {}
            if v.get("lift_vs_nws_urma_pct") is not None:
                nws.append(f"{f} {v['lift_vs_nws_urma_pct']:+.1f}%")
        for f, v in (tcd.get("nws_shrunk") or {}).items():
            if v and f != "pp":   # 11-30: pp is a probability; MAE vs the 0/1 outcome is not its score (below: Brier)
                nws.append(f"{f} {v['lift_vs_nws_pct']:+.1f}%")
        # 11-30: pp on Brier, days with full weather.gov coverage only (n >= 1000 rows of ~1100: before v0.7.127 pp_nws was
        # stamped mostly on wet hours, and 11-10..11 / 11-15..18 / 11-21 / 11-22 are partial). A 9-day window since 11-22 read -16.8%
        # and 14 full days since 11-05 read positive: the short window was 5 rain days.
        _pb = {d: b for d, b in ((tcd.get("pp_brier") or {}).get("days") or {}).items() if b["n"] >= 1000}
        _bar = sum(b["bar"] for b in _pb.values())
        if _bar > 0:
            nws.append(f"pp {100 * (_bar - sum(b['srv'] for b in _pb.values())) / _bar:+.1f}% (Brier, {len(_pb)} full-coverage d)")
        if nws:
            out.append(f"  vs weather.gov (served vs NWS forecast, 2-47h; t/dp/ws/wd on URMA, ws open directions only, wd URMA wind >= 8 mph): {' · '.join(nws)}")
        # 12-11 (CLAUDE.md s0, rows that shipped): the pooled line above averages in valid days whose forecasts were issued before
        # the field's last serve change (dp read +4.7% pooled against ~+19..26% on the days since; wd is now on URMA direction and
        # the old serve is in the pool). This line scores only valid days every 2-47h forecast of which was issued after the change.
        try:
            import datetime as _dt
            from zoneinfo import ZoneInfo as _Z
            from analysis.ship_rule import last_change_day as _lcd
            _today = _dt.datetime.now(_Z("America/New_York")).strftime("%Y-%m-%d")
            _since = []
            for f in ("t", "dp", "ws", "wd", "pp"):
                _d0 = _lcd(f)
                if f == "pp":
                    _days = [(b["srv"], b["bar"]) for d, b in ((tcd.get("pp_brier") or {}).get("days") or {}).items()
                             if _d0 <= d < _today and b["n"] >= 1000]
                else:
                    _days = [(b["srv"], b["bar"]) for d, b in (((tcd.get("daily") or {}).get("fields") or {}).get(f, {}).get("days") or {}).items()
                             if _d0 <= d < _today and b["n"]]
                _bar = sum(x[1] for x in _days)
                _since.append(f"{f} {100 * (_bar - sum(x[0] for x in _days)) / _bar:+.1f}% ({len(_days)} d)" if _bar > 0 else f"{f} n/a (0 d, from {_d0})")
            out.append(f"  vs weather.gov, only days after each field's last serve change (pp Brier; wd URMA wind >= 8 mph): {' · '.join(_since)}")
        except Exception as _e:  # noqa: BLE001
            out.append(f"  (since-change vs weather.gov line unavailable: {_e})")
        if tcd.get("gate1"):
            out.append("  gate 1: t/h/dp vs weather.gov since last serve change (a win needs both truths; * = under 7 d; pp has no station truth)")
            for f, bands in tcd["gate1"].items():
                for b, truths in bands.items():
                    cells = " · ".join(f"{k} {v['gain']:+.1f}% ({v['days']} d{'*' if v['thin'] else ''})" for k, v in truths.items())
                    note = "  [L2 reads these stations]" if b == "2-5" and f == "t" else ""
                    out.append(f"    {f} {b:>5}: {cells}{note}")
        wind = []
        for f in ("ws", "wg"):
            v = ((tcd.get("fields") or {}).get(f) or {}).get("lead_2h_plus") or {}
            if f == "wg":
                # 11-25: wg has served raw NBM since v0.7.141 (11-23 evening); the pooled number still grades the old
                # wg_l3_nbm serve (-22%). Same rule as js/scorecard.js SHIPS: valid day >= ship day + 2, finished, wait for 3.
                wd = ((tcd.get("daily") or {}).get("fields") or {}).get("wg", {}).get("days") or {}
                from analysis.ship_rule import last_change_day as _lcd_wg
                # 12-19: graded 11-25 on, which mixed the v0.7.141 serve with the v0.7.198 one (raw NBM floored at ws): -4.4% was the
                # old config, the new one sits at +0.0% (12-15..12-17). Start at the field's last serve change like the other fields.
                ds = sorted(d for d in wd if d >= _lcd_wg("wg"))[:-1]   # drop the latest (unfinished) day
                if len(ds) >= 3:
                    sv, br = sum(wd[d]["srv"] for d in ds), sum(wd[d]["bar"] for d in ds)
                    wind.append(f"wg since last serve change {100 * (br - sv) / br:+.1f}% ({len(ds)} d; pooled since 11-02 {v.get('total_lift_urma_pct', 0):+.1f}% = old serve)")
                else:
                    wind.append(f"wg since last serve change: waiting ({len(ds)}/3 clean days; pooled since 11-02 {v.get('total_lift_urma_pct', 0):+.1f}% = old serve)")
            elif v.get("total_lift_urma_pct") is not None:
                wind.append(f"{f} {v['total_lift_urma_pct']:+.1f}%")
        if wind:
            out.append(f"  wind on URMA, open directions (served vs raw NBM, 2-47h; - = served worse): {' · '.join(wind)}")
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as e:
        out.append(f"  ⚠ cc on URMA unreadable ({e})")
    out.extend(big_miss_lines())
    out.extend(roadmap_lines())
    try:
        work = SELECTOR_WORK.read_text().strip()
        from datetime import datetime
        age = (datetime.now() - datetime.fromtimestamp(SELECTOR_WORK.stat().st_mtime)).days
        out.append(f"  Open selector work (updated {age}d ago{' — STALE, update it' if age > 3 else ''}):")
        out.extend(f"    {ln.strip()}" for ln in work.splitlines()[-5:])   # 12-13: last 5 entries; the full file is history
    except OSError:
        out.append(f"  ⚠ no open selector work recorded ({SELECTOR_WORK.name})")
    out.append("")
    return out


def main():
    if not STATUS_TSV.exists():
        print("ERROR: run_status.tsv missing — run runner first.", file=sys.stderr)
        return 1

    rows = []
    for line in STATUS_TSV.read_text().splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        name, status, secs = parts[0], parts[1], parts[2]
        rows.append((name, status, secs))

    n_total = len(rows)
    n_pass = sum(1 for _, s, _ in rows if s.startswith("OK"))
    n_fail = n_total - n_pass

    prior = load_prior_state()
    current = {}
    # "promotes_new" is only for scripts at ship resolution. Aggregate-only
    # scripts route to "candidates_new" so morning readers see the signal
    # without treating it as ship-ready.
    promotes_new, candidates_new, kills_new, changed, failures = [], [], [], [], []
    # Track what got auto-relabeled by KNOWN_LIVE_PIPELINES so the digest can
    # show it explicitly rather than silently suppressing.
    stable_recheck_relabels = []

    for name, status, secs in rows:
        log = LOG_DIR / f"{name}.log"
        verdict = extract_verdict(log)
        verdict, relabeled = relabel_stable_recheck(name, verdict)
        if relabeled:
            stable_recheck_relabels.append((name, verdict))
        b = bucket(verdict)
        current[name] = {"verdict": verdict, "bucket": b}

        if not status.startswith("OK"):
            failures.append((name, status, verdict))
            continue

        prior_b = prior.get(name, {}).get("bucket")
        prior_v = prior.get(name, {}).get("verdict")
        ship_res = name in SHIP_RESOLUTION_SCRIPTS

        if prior_b is None:
            # first time we've seen this script — only count it as "new" if it
            # actually produced a verdict
            if b == "promote":
                (promotes_new if ship_res else candidates_new).append((name, verdict))
            elif b == "kill":
                kills_new.append((name, verdict))
            continue

        if b != prior_b:
            changed.append((name, prior_v, verdict))
            if b == "promote" and prior_b != "promote":
                (promotes_new if ship_res else candidates_new).append((name, verdict))
            if b == "kill" and prior_b != "kill":
                kills_new.append((name, verdict))

    out = selector_status()
    out.extend(mesonet_cove_test_status())

    # v0.6.390k action list: mirror the highest-severity sentry alerts at
    # the very top so the digest's actionable content is above the
    # process content. Same data as the sentries below — this is a
    # priority-reorder, not new signal. Empty when nothing is firing.
    action_lines = []
    reg = regression_sentry() or []
    shape = layer_shape_sentry() or []
    skip = field_skip_sanity_check() or []
    for line in reg:
        if "SUSTAINED FIRE" in line:
            action_lines.append(line.strip())
    for line in shape:
        if "τ-suspect" in line:
            action_lines.append(line.strip())
    for line in skip:
        action_lines.append(line.strip())
    if action_lines:
        out.append("=" * 50)
        out.append("🚨 TOP ALERTS (see sentry sections for full context)")
        out.append("=" * 50)
        for line in action_lines[:5]:  # cap so it never dominates
            out.append(f"  {line}")
        out.append("")

    out.append("==================================================")
    out.append("EXECUTIVE SUMMARY")
    out.append("==================================================")
    out.append("")
    out.append(f"Scripts run: {n_total}")
    out.append(f"Pass: {n_pass}")
    out.append(f"Fail: {n_fail}")
    out.append("")

    stale_lines = stale_window_audit()
    if stale_lines:
        out.append("⚠ STALE ANALYSIS WINDOWS (fossil-window suspects):")
        out.extend(stale_lines)
        out.append(f"  → Windows are ≥{STALE_WINDOW_DAYS}d behind today. Any 7-day "
                   "streak or gate-cleared verdict on these scripts is likely a")
        out.append("    fossil (re-read of the same data). Slide the WIN_ constants "
                   "forward before trusting a ship signal. See feedback_fossil_windows.")
        out.append("")

    # Compute confirmation streaks across HISTORY_PATH. For each ship-resolution
    # script currently in promote bucket, walk back through history to count
    # consecutive daily reads that were also in promote bucket. Ship-eligible
    # verdicts require CONFIRMATION_STREAK_DAYS AND multi-group agreement.
    from collections import defaultdict as _dd
    streaks = {}  # script_name -> consecutive days in promote AND same proposal

    # Normalize verdict text so meta-only bracket clauses that shift day-to-day
    # (e.g. "[entangled: 0]" ↔ "[entangled: 1]", "[N thin]") don't reset the
    # streak. Ship-count and skip-count digits stay in the string so a real
    # proposal change (e.g. "L3 ship 3" → "L3 ship 2") resets the streak.
    # v0.6.626: previously the streak counted bucket-continuity only, so
    # scripts like walkforward_l3l4_validator that keep proposing new items
    # after prior ships (ws → cc L4 → cm) accumulated a streak that outlived
    # any individual proposal, misleadingly reading as "N days confirmed" on
    # the current proposal. Now the streak resets when the normalized verdict
    # text changes.
    def _normalize_verdict(v):
        if not v:
            return ""
        v = re.sub(r"\s*\[[^\[\]]*\]", "", v)  # strip bracket clauses
        v = re.sub(r"\s+", " ", v).strip().lower()
        return v

    prior_by_script_day = _dd(dict)
    if HISTORY_PATH.exists():
        for row in HISTORY_PATH.read_text().splitlines():
            try:
                r = json.loads(row)
            except json.JSONDecodeError:
                continue
            if not r.get("script") or r["script"].startswith("_claim:"):
                continue
            day = (r.get("run_at") or "")[:10]  # YYYY-MM-DD
            if day:
                prior_by_script_day[r["script"]][day] = (
                    r.get("bucket"), _normalize_verdict(r.get("verdict")))
    from datetime import date as _date, timedelta as _td
    today_d = _date.today()
    for name, info in current.items():
        if info["bucket"] != "promote":
            continue
        current_v_norm = _normalize_verdict(info.get("verdict"))
        s = 1  # today counts
        d = today_d
        while True:
            d = d - _td(days=1)
            prev = prior_by_script_day.get(name, {}).get(d.isoformat())
            if prev is None:
                break
            prev_bucket, prev_v_norm = prev
            if prev_bucket == "promote" and prev_v_norm == current_v_norm:
                s += 1
                continue
            break
        streaks[name] = s

    # Split promotes_new into ship-eligible vs still-confirming.
    def _group_of(script_name):
        for g, members in TOOL_QUESTION_GROUPS.items():
            if script_name in members:
                return g
        return None
    all_promote_ship_res = [n for n in current
                            if current[n]["bucket"] == "promote" and n in SHIP_RESOLUTION_SCRIPTS]
    promoting_groups = {_group_of(n) for n in all_promote_ship_res if _group_of(n)}
    n_groups = len(promoting_groups)

    ship_eligible = []      # cleared 7 days + ≥2 groups agreeing
    still_confirming = []   # in promote bucket but streak < 7 OR only 1 group
    # v0.6.364: iterate ALL ship-resolution scripts currently in promote
    # bucket, not just those that transitioned to promote today
    # (`promotes_new`). Previous behaviour missed sustained promotes — a
    # script that hit promote days ago and stayed there never re-entered
    # promotes_new, so it never surfaced in ship-eligible even after its
    # streak cleared. Uncovered while investigating v0.6.362 (C1h/C1d
    # narrow-promote GATE CLEARED but SHIP-ELIGIBLE said "none"; those
    # C1h/C1d specifically use the narrow-promote gate walker rather than
    # this SHIP-eligible walker, so this fix targets a related but distinct
    # class of the same problem — sustained promotes on ship-resolution
    # scripts).
    for name in sorted(all_promote_ship_res):
        verdict = current[name]["verdict"]
        streak = streaks.get(name, 1)
        if streak >= CONFIRMATION_STREAK_DAYS and n_groups >= 2:
            ship_eligible.append((name, verdict, streak))
        else:
            reason = []
            if streak < CONFIRMATION_STREAK_DAYS:
                reason.append(f"{streak}/{CONFIRMATION_STREAK_DAYS} days confirmed")
            if n_groups < 2:
                reason.append(f"only {n_groups} tool-group agreeing (need 2)")
            still_confirming.append((name, verdict, "; ".join(reason)))

    out.append("SHIP-ELIGIBLE (cleared 7-day + multi-tool gate):")
    if ship_eligible:
        for n, v, s in ship_eligible:
            out.append(f"  • {n} — {v}  [{s}/7 days confirmed]")
            for w in ship_disqualifiers(n, v, current, LOG_DIR):
                out.append(f"      {w}")
    else:
        out.append("  • none")
    out.append("")
    out.append("Still confirming (per-cell tool says promote but gate not cleared):")
    if still_confirming:
        for n, v, why in still_confirming:
            out.append(f"  • {n} — {v}  [{why}]")
            for w in ship_disqualifiers(n, v, current, LOG_DIR):
                out.append(f"      {w}")
    else:
        out.append("  • none")
    out.append("")
    out.append("New candidates (aggregate-only tools — cross-cut required before shipping):")
    if candidates_new:
        for n, v in candidates_new:
            companion = COMPANION_PAIRS.get(n)
            comp_info = current.get(companion) if companion else None
            if comp_info and comp_info.get("verdict"):
                # Companion (Step 2) ran and produced a verdict → resolve.
                # Step 2's bucket determines the resolution: promote/hold/kill.
                comp_verdict = comp_info["verdict"]
                comp_bucket = comp_info.get("bucket", "info")
                if comp_bucket == "promote":
                    tag = "RESOLVED SHIP"
                elif comp_bucket == "kill":
                    tag = "RESOLVED KILL"
                elif comp_bucket == "hold":
                    tag = "RESOLVED HOLD"
                else:
                    tag = "RESOLVED (see companion)"
                out.append(f"  • {n} — {tag} per {companion}")
                out.append(f"      step 1 said: {v}")
                out.append(f"      step 2 says: {comp_verdict}")
                for w in ship_disqualifiers(n, v, current, LOG_DIR):
                    out.append(f"      {w}")
            else:
                out.append(f"  • {n} — {v}")
                for w in ship_disqualifiers(n, v, current, LOG_DIR):
                    out.append(f"      {w}")
    else:
        out.append("  • none")
    out.append("")

    # STABLE re-check relabels — transparency for what KNOWN_LIVE_PIPELINES
    # auto-suppressed this run. Prevents silent suppression from hiding a
    # verdict that should be re-checked (e.g., if the target got unwired
    # without updating the registry).
    if stable_recheck_relabels:
        out.append("Auto-relabeled STABLE (KNOWN_LIVE_PIPELINES — target already live):")
        for n, v in stable_recheck_relabels:
            entry = KNOWN_LIVE_PIPELINES.get(n, {})
            out.append(f"  • {n} — {entry.get('target', '?')} "
                       f"(since {entry.get('since', '?')})")
        out.append("  → Verify these targets are actually still live if any "
                   "look stale. Registry lives in build_executive_summary.py.")
        out.append("")

    # Cross-script contradictions — same target, disagreeing verdicts. The
    # class case (2026-07-23) is chp: h_ch_persistence_blend SHIP vs
    # h_persistence_skill BEHIND. Both real, measuring different windows.
    # A morning read of only one produces a wrong action.
    contradictions = cross_script_contradictions(current)
    if contradictions:
        out.append("⚠ CROSS-SCRIPT CONTRADICTIONS (same target, disagreeing verdicts):")
        for c in contradictions:
            out.append(f"  • {c['target']} — {c['target_desc']}")
            for script, bucket_name, verdict in c["rows"]:
                short_v = verdict if len(verdict) <= 90 else verdict[:87] + "..."
                out.append(f"      {script} [{bucket_name}] → {short_v}")
            out.append(f"      Resolution: {c['resolution_note']}")
        out.append("  → Do NOT act on one script's verdict alone. Read the "
                   "resolution note before proposing action.")
        out.append("")

    # Post-ship 14-day watch: scan shipped_ledger for any active-watch ships,
    # flag any whose responsible script has flipped verdict since ship.
    post_ship_alerts = []
    suppressed_alerts = []
    if SHIPPED_LEDGER_PATH.exists():
        from datetime import date as _dt_date, timedelta as _dt_td
        today_date = _dt_date.today()
        for line in SHIPPED_LEDGER_PATH.read_text().splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            shipped_str = entry.get("shipped_at")
            script = entry.get("script")
            if not shipped_str or not script:
                continue
            try:
                shipped_date = _dt_date.fromisoformat(shipped_str)
            except ValueError:
                continue
            watch_until = shipped_date + _dt_td(days=POST_SHIP_WATCH_DAYS)
            if today_date > watch_until:
                continue  # watch window closed
            # Suppression: ledger entry can carry `suppress_until` (YYYY-MM-DD)
            # and `suppress_reason`. Used when a verdict is known-contaminated
            # (e.g., a bug was fixed and the rolling window needs N days of
            # clean rows before the verdict is trustworthy again). Alerts in
            # this state route to a separate suppressed-alerts list instead
            # of the noisy top-of-digest slot.
            suppress_until_str = entry.get("suppress_until")
            if suppress_until_str:
                try:
                    suppress_until_date = _dt_date.fromisoformat(suppress_until_str)
                except ValueError:
                    suppress_until_date = None
                if suppress_until_date and today_date <= suppress_until_date:
                    suppressed_alerts.append({
                        "script": script,
                        "change": entry.get("change") or "(no change description)",
                        "suppress_until": suppress_until_str,
                        "suppress_reason": entry.get("suppress_reason") or "(no reason given)",
                    })
                    continue
            # Fetch current verdict.
            cur_info = current.get(script) or {}
            cur_bucket = cur_info.get("bucket")
            verdict_at_ship = entry.get("verdict_at_ship") or ""
            # Divergence if current bucket is no longer "promote" (assuming ship
            # was of a promote-verdict). Includes flip to kill or hold.
            if cur_bucket not in ("promote", None):
                days_since = (today_date - shipped_date).days
                post_ship_alerts.append({
                    "script": script,
                    "shipped_at": shipped_str,
                    "change": entry.get("change") or "(no change description)",
                    "verdict_at_ship": verdict_at_ship,
                    "current_verdict": cur_info.get("verdict") or "(no current verdict)",
                    "days_since": days_since,
                    "watch_remaining": (watch_until - today_date).days,
                })

    out.append("Post-ship 14-day watch alerts (verdict flipped after ship):")
    if post_ship_alerts:
        for a in post_ship_alerts:
            out.append(f"  ⚠  {a['script']} — {a['change']}")
            out.append(f"     shipped {a['shipped_at']} ({a['days_since']}d ago; {a['watch_remaining']}d watch remaining)")
            out.append(f"     verdict at ship:   {a['verdict_at_ship']}")
            out.append(f"     current verdict:   {a['current_verdict']}")
    else:
        out.append("  • none")
    out.append("")
    if suppressed_alerts:
        out.append("Suppressed (known contamination — do not act):")
        for a in suppressed_alerts:
            out.append(f"  · {a['script']} — {a['change']}")
            out.append(f"    suppress until {a['suppress_until']}: {a['suppress_reason']}")
        out.append("")

    # Regression sentry: field-level Prod-vs-Raw daily trajectory. Fires as
    # a headline alert BEFORE persistence-skill because "we made a field
    # worse than untouched HRRR for N consecutive days" is more actionable
    # than a distribution-shift signal buried in the anomaly detector.
    sentry_lines = regression_sentry()
    out.append(f"Regression sentry (sustained 7d vs fresh 3d, hot ≥{SENTRY_HOT_PCT:.0f}%):")
    if sentry_lines is None:
        out.append("  • mae_over_time.json missing — sentry offline")
    elif sentry_lines:
        for line in sentry_lines:
            out.append(line)
        out.append("  → SUSTAINED FIRE = ship a fix. FRESH FIRE = new regression, "
                   "catch early. HEALING = intervention landed, will roll off. "
                   "Verify the field's per-lead layer table + mae_over_time chart.")
    else:
        out.append("  • all fields clean")
    out.append("")

    # Layer-shape sentry — per-(field, band) breaches + τ-suspect signatures.
    # Catches the failure mode that hid h L2 for 5+ days: layer that helps at
    # short lead but hurts at longer lead — daily total looks fine but users
    # see degraded forecasts past 6h. Complements regression_sentry above.
    shape_lines = layer_shape_sentry()
    out.append("Layer-shape sentry (per-band production-vs-raw + τ-suspect):")
    if shape_lines is None:
        out.append("  • time_series_diagnostic.json unavailable — sentry offline")
    elif shape_lines:
        for line in shape_lines:
            out.append(line)
        out.append("  → τ-suspect (★) means a layer helps at short lead but hurts long — "
                   "shorten τ or add lead-band SKIP. Per-band ⚠ means a layer is "
                   "broken at that band regardless of shape.")
    else:
        out.append("  • all applied layers clean at all bands")
    out.append("")

    # Field-skip sanity check: catches applied_layer mislabels that inflate
    # a dormant field's prod_real to specialist-shadow values while real
    # production is untouched raw. Added v0.6.390j after clp-shadow-stamp
    # bug ran silently for 5 days.
    fs_lines = field_skip_sanity_check()
    out.append("Field-skip sanity check (dormant fields' prod_real vs raw):")
    if fs_lines is None:
        out.append("  • mae_over_time.json missing — check offline")
    elif fs_lines:
        for line in fs_lines:
            out.append(line)
        out.append("  → prod_real should equal raw for any field in "
                   "_FIELD_SKIP. Divergence = applied_layer stamp bug.")
    else:
        out.append("  • all FIELD_SKIP'd fields track raw")
    out.append("")

    # Persistence-skill watch: field-level regressions and at-risk fields.
    ps_regressions, ps_at_risk, ps_prod_delta = persistence_skill_watch()
    out.append("Persistence-skill watch (per-field verdict flips vs prior run):")
    if ps_regressions is None:
        out.append("  • no snapshot yet (h_persistence_skill.json missing or unparseable)")
    elif ps_regressions:
        for line in ps_regressions:
            out.append(line)
    else:
        out.append("  • no regressions")
    if ps_at_risk:
        out.append("  At-risk (currently ADDS VALUE, thin margin):")
        for line in ps_at_risk:
            out.append(line)
    if ps_prod_delta:
        out.append("  Production vs L4 delta (L3 + specialists visibly moving persistence skill):")
        for line in ps_prod_delta:
            out.append(line)
    out.append("")

    # Pair-log distribution-shift alerts.
    anomaly_lines = anomaly_detector_summary()
    out.append("Pair-log anomaly alerts (distribution shift vs baseline):")
    if anomaly_lines is None:
        out.append("  • detector not run yet (anomaly_detector.json missing)")
    elif anomaly_lines:
        for line in anomaly_lines:
            out.append(line)
    else:
        out.append("  • all fields CLEAN")
    # NBM per-layer regression sentry (F1, 2026-08-21).
    nbm_sentry_lines = nbm_regression_sentry_summary()
    out.append("NBM regression sentry (per-layer fresh 3d vs sustained 7d):")
    if nbm_sentry_lines is None:
        out.append("  • sentry not run yet (nbm_regression_sentry.json missing)")
    elif nbm_sentry_lines:
        for line in nbm_sentry_lines:
            out.append(line)
    else:
        out.append("  • all NBM cells CLEAN")
    out.append("")

    # NBM walkforward whitelist divergence (F2, 2026-08-21).
    nbm_wf_lines = nbm_walkforward_divergence_summary()
    out.append("NBM walkforward — proposed whitelist divergence vs live runtime:")
    if nbm_wf_lines is None:
        out.append("  • walkforward not run yet (nbm_walkforward.json missing)")
    elif nbm_wf_lines:
        for line in nbm_wf_lines:
            out.append(line)
    else:
        out.append("  • all NBM whitelists match live runtime")
    out.append("")

    # NBM per-cell skip proposals (F5, 2026-08-21).
    nbm_skip_lines = nbm_skip_proposals_summary()
    out.append("NBM skip-table proposals (per-band cells hurting ≥ 3% with n ≥ 200):")
    if nbm_skip_lines is None:
        out.append("  • walkforward not run yet")
    elif nbm_skip_lines:
        for line in nbm_skip_lines:
            out.append(line)
    else:
        out.append("  • no per-band cells hit the skip threshold")
    out.append("")

    # NBM stale-skip audit — symmetric REMOVE proposals (2026-09-09).
    # Two-window verdict (v0.6.574): REMOVE requires 14d+50d both clearing;
    # WATCH clears 14d only (regime-transient, no action).
    nbm_remove_lines, nbm_watch_lines = nbm_skip_earning_summary()
    out.append("NBM stale-skip proposals (current skip cells no longer earning — REMOVE candidates):")
    if nbm_remove_lines is None:
        out.append("  • skip-earning audit not run yet")
    elif nbm_remove_lines:
        for line in nbm_remove_lines:
            out.append(line)
    else:
        out.append("  • every current skip cell still earns its skip (or is THIN/WATCH)")
    if nbm_watch_lines:
        out.append("NBM stale-skip WATCH (14d flags earn-back, 50d does not confirm — hold, do not remove):")
        for line in nbm_watch_lines:
            out.append(line)
    out.append("")

    # NBM skip-ADD two-window audit — 14d walkforward proposals rescored
    # against 50d long window. CONFIRMED is ship-ready; FRESH/STALE hold or drop.
    add_confirmed, add_fresh, add_stale = nbm_skip_add_summary()
    out.append("NBM skip-ADD two-window audit (walkforward proposals × 50d long window):")
    if add_confirmed is None:
        out.append("  • skip-add audit not run yet")
    elif add_confirmed:
        out.append("  CONFIRMED (ship candidates — both windows + halves agree):")
        for line in add_confirmed:
            out.append(line)
    else:
        out.append("  • no proposals cleared the 14d + 50d two-window verdict")
    if add_stale:
        out.append("  STALE (14d proposal but 50d shows helping — drop):")
        for line in add_stale:
            out.append(line)
    out.append("")

    tp_line = tempest_health_summary()
    if tp_line:
        out.append(tp_line)
        out.append("")

    for sf_line in (serve_fallback_summary(), refit_staleness_summary(), serve_switch_drift_summary(), cc_short_layer_summary()):
        if sf_line:
            out.append(sf_line)
            out.append("")

    ml_line, ml_suppression = marine_layer_anomaly_summary()
    ml_suppressed_line = None
    if ml_line:
        if ml_suppression:
            ml_suppressed_line = (ml_line, ml_suppression)
        else:
            out.append(ml_line)
    out.append("")

    # Suppressed alerts (settled-known signals per digest_suppress.json). Kept
    # visible but out of the top-of-digest slot so they don't retrigger triage.
    suppressed_signals = []
    if ml_suppressed_line:
        line, sup = ml_suppressed_line
        suppressed_signals.append({
            "line": line,
            "reason": sup.get("reason") or "(no reason)",
            "until": sup.get("suppress_until") or "(no date)",
            "memory": sup.get("memory_ref") or "",
        })
    if suppressed_signals:
        out.append("Suppressed (known — see memory; do not re-triage):")
        for s in suppressed_signals:
            out.append(s["line"] + f"    [suppressed → {s['until']}]")
            memref = f"  [[{s['memory']}]]" if s["memory"] else ""
            out.append(f"    reason: {s['reason']}{memref}")
        out.append("")

    out.append("New kills:")
    if kills_new:
        for n, v in kills_new:
            out.append(f"  • {n} — {v}")
    else:
        out.append("  • none")
    out.append("")
    out.append("Changed verdicts:")
    if changed:
        for n, pv, nv in changed:
            pv_s = pv if pv else "(no prior verdict)"
            nv_s = nv if nv else "(no verdict)"
            # Bucket annotation lets readers (and future audits) spot same-
            # bucket flips instantly. The gate at the append site above
            # requires bucket_prior != bucket_new, so anything printed here
            # SHOULD read as a cross-bucket transition (e.g. promote→hold).
            # If a line ever prints [X→X], that's a suppression bug.
            bt = f"[{bucket(pv)}→{bucket(nv)}]"
            out.append(f"  • {n}  {bt}: {pv_s}  →  {nv_s}")
    else:
        out.append("  • none")
    out.append("")
    out.append("Needs attention:")
    if failures:
        for n, s, v in failures:
            out.append(f"  • {n} {s} — {v or '(no verdict captured)'}")
    else:
        out.append("  • none")
    out.append("")

    # Narrow-promote gates for the C1 marginal-axis Stage 3 tables. The gate
    # is "7 consecutive daily digest reads agreeing on the SHIP scope of the
    # curated table." Wired 2026-07-10 — same session that caught the L3/L4
    # streak-infra wedge; C1h/C1d gates had been aspirational text with no
    # counter behind them for weeks. today_claims is computed inline here
    # (the history-append block below also uses it — that block runs after
    # print so we compute claims eagerly to feed both consumers).
    from datetime import datetime as _dt_datetime, timezone as _dt_timezone
    sys.path.insert(0, str(HERE))
    from claims import compute_claims as _compute_claims
    _early_run_at = _dt_datetime.now(_dt_timezone.utc).strftime("%Y-%m-%dT%H:%M")
    _early_today_claims = _compute_claims(current)
    # Third tuple element is the backing script name; if that script is in
    # KNOWN_LIVE_PIPELINES the axis is already shipped and this section
    # should not render a "ready to ship" line for it. Added 2026-08-11
    # after C1h had been rendering "GATE CLEARED — ready to ship" for
    # three consecutive mornings post-ship (v0.6.393 8-05, v0.6.396 8-08).
    _NARROW_PROMOTE_GATES = {
        "PRE_FRONTAL_SHIP_CELLS": ("pre-frontal", 7, "h_pre_front_orthogonality"),
        "H_L4_ADD_CANDIDATES": ("h/l4 narrow-add", 7, None),
    }
    # Jaccard threshold for cell-set match across consecutive daily reads.
    # v0.6.362: relaxed from exact-identity (== comparison) to Jaccard ≥ 0.8
    # to tolerate single-cell borderline drift. Three failures on 2026-07-19
    # traced to exact-match brittleness: h/l4 fossil catch (Jaccard = 0 →
    # correctly resets), pre-frontal same-day 5-cell shuffle with 2 cells
    # different (Jaccard = 0.43 → still resets with 0.8 gate — appropriate
    # because 40% turnover is real churn), hsf verdict flips (bucket-level,
    # different walker). Threshold picked at 0.8 so single-cell drift in a
    # 5-cell set (Jaccard = 4/6 ≈ 0.67) doesn't clear — one-cell tolerance is
    # 6/7 ≈ 0.86 in a 6-cell set, 5/6 ≈ 0.83 in a 5-cell set. Deliberately
    # tight; the goal is to catch fossils and true instability, not to paper
    # over half-cell churn.
    _JACCARD_MATCH_THRESHOLD = 0.8

    def _claim_match(prior_claim, today_claim, threshold=_JACCARD_MATCH_THRESHOLD):
        """Return True if prior_claim's SHIP-cell set matches today's under
        Jaccard similarity >= threshold. Cells are [field, band] pairs; we
        normalize to a set of tuples so order/serialization variance doesn't
        break the compare. Empty-vs-empty is a perfect match (1.0)."""
        sa = {tuple(x) for x in (prior_claim or [])}
        sb = {tuple(x) for x in (today_claim or [])}
        if not sa and not sb:
            return True
        union = sa | sb
        if not union:
            return False
        return (len(sa & sb) / len(union)) >= threshold
    _narrow_lines = []
    for key, (label, gate_n, backing_script) in _NARROW_PROMOTE_GATES.items():
        if backing_script and backing_script in KNOWN_LIVE_PIPELINES:
            continue
        today_claim = _early_today_claims.get(key)
        if today_claim is None:
            _narrow_lines.append(f"  • {label}: no claim today (curated table missing or empty)")
            continue
        streak = 0
        oldest = None
        if HISTORY_PATH.exists():
            needle = f'"_claim:{key}"'
            rows = []
            for line in HISTORY_PATH.read_text().splitlines():
                if needle not in line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            rows.sort(key=lambda r: r["run_at"])
            per_day = {}
            for r in rows:
                per_day[r["run_at"][:10]] = r
            rows = sorted(per_day.values(), key=lambda r: r["run_at"])
            today_str = _early_run_at[:10]
            for r in reversed([x for x in rows if x["run_at"][:10] != today_str]):
                c = r.get("claim")
                if _claim_match(c, today_claim):
                    streak += 1
                    oldest = r["run_at"]
                else:
                    break
        count = streak + 1
        n_cells_today = len(today_claim)
        if count >= gate_n:
            if n_cells_today == 0:
                # Live-empty fossil guard: the streak walker treats
                # empty-vs-empty as a Jaccard match, so N consecutive empty
                # days count toward the gate. That's a legitimate "stable
                # nothing to ship" signal — but rendering it as "GATE
                # CLEARED" reads as ship-ready, which triggered a manual
                # decline on 07-26 (see debug page h/L4 narrow-add entry
                # and [[feedback_fossil_windows]]). Distinct marker so the
                # empty-stable case can't be confused with ship-ready.
                marker = f"⚫ STABLE-EMPTY ({count}/{gate_n} days) — nothing to ship"
            else:
                marker = f"✓ GATE CLEARED ({count}/{gate_n} days, oldest match {oldest}) — ready to ship {n_cells_today} cells"
        else:
            marker = f"⏳ {count}/{gate_n} ({gate_n - count} to go)"
        _narrow_lines.append(f"  • {label}: {marker}  · {n_cells_today} SHIP cells today")
    out.append("Narrow-promote gates (C1 marginal-axis Stage 3):")
    out.extend(_narrow_lines)
    out.append("")

    out.append("==================================================")
    out.append("")

    print("\n".join(out))

    STATE_PATH.write_text(json.dumps(current, indent=2, sort_keys=True))

    # Append per-script verdicts to the history log (one row per script per
    # run). Used by divergence_report.py to compute disagreement streaks.
    # We also stash one history row per *claim* (production-state derived
    # from today's verdicts) so streak counting can compare structured state,
    # not just truncated verdict text.
    from datetime import datetime, timezone
    sys.path.insert(0, str(HERE))
    from claims import compute_claims
    run_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    today_claims = compute_claims(current)
    with HISTORY_PATH.open("a") as f:
        for name, info in sorted(current.items()):
            f.write(json.dumps({
                "run_at": run_at,
                "script": name,
                "verdict": info["verdict"],
                "bucket": info["bucket"],
            }) + "\n")
        # Claim rows are stored under a "_claim:" prefix so streak walkers
        # can grep them efficiently.
        #
        # Dormancy guard (2026-07-10): the L3/L4 streak sat wedged at 0 for a
        # week because compute_claims() returned {L3_FIELDS: None, L4_FIELDS:
        # None} on every digest run while the source script's verdict was
        # populated. Writing that null row RESETS the streak on the next
        # divergence read. So: if the source script's verdict is present but
        # the derived claim is None, skip the row and warn — the streak
        # walker will then find yesterday's row and hold, not reset.
        _claim_source = {
            "L3_FIELDS": "walkforward_l3l4_validator",
            "L4_FIELDS": "walkforward_l3l4_validator",
            # LSR_ENABLED comes from the live Fitter gate history cache
            # (.cache_l5_gate_history.json), not a script's verdict — no
            # source-script null-protect applies. Fixed 2026-07-20.
            "LSR_ENABLED": None,
            "LT_ENABLED": "r5_cove_analysis",
            "LC_ENABLED": "lc_fit",
            "PRE_FRONTAL_SHIP_CELLS": "h_pre_front_orthogonality",
            "H_L4_ADD_CANDIDATES": "h_full_regime_sweep",
        }
        for key, val in today_claims.items():
            if val is None:
                src = _claim_source.get(key)
                if src and current.get(src, {}).get("verdict"):
                    print(f"WARN: _claim:{key} came back None but {src} verdict "
                          f"is populated — skipping row to protect streak. "
                          f"Likely walkforward summary parse failure.",
                          file=sys.stderr)
                    continue
                # LSR_ENABLED-specific: null claim can also mean the gate
                # history cache is transiently missing (network failure on
                # yesterday's divergence_report fetch). Preserve streak by
                # skipping the row in that case; only write None when the
                # cache is present but yields a mixed / non-decisive history.
                if key == "LSR_ENABLED":
                    from claims import L5_GATE_HISTORY_CACHE
                    if not L5_GATE_HISTORY_CACHE.exists():
                        print("WARN: _claim:LSR_ENABLED came back None and "
                              "L5 gate history cache is missing — skipping "
                              "row to protect streak.", file=sys.stderr)
                        continue
            f.write(json.dumps({
                "run_at": run_at,
                "script": f"_claim:{key}",
                "claim": list(val) if isinstance(val, (set, frozenset)) else val,
            }) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
