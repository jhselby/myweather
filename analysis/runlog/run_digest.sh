#!/bin/bash
# Run every analysis/*.py, extract verdict/headline lines, write one digest
# with an executive summary at the top (deltas vs prior run).
cd "$(cd "$(dirname "$0")/../.." && pwd)"
TOOL_DIR=analysis/runlog          # tracked tooling
LOG_DIR=analysis/output/runlog    # gitignored artifacts
DIGEST=analysis/output/DIGEST.txt
STATUS_TSV=$LOG_DIR/run_status.tsv
mkdir -p "$LOG_DIR"

: > "$STATUS_TSV"

# Body section accumulates first; executive summary is prepended at the end.
BODY=$(mktemp)
trap 'rm -f "$BODY"' EXIT

{
  echo "MyWeather analysis digest — $(date)"
  echo ""
  echo "=================================================="
  echo "PASS / FAIL TABLE"
  echo "=================================================="
} > "$BODY"

# Run non-walkers first, then walkers, so each walker reads its sibling
# fitter's fresh output for today. Bash glob order puts *_walker.py before
# the fitter *.py alphabetically under this locale ('_' < '.'), which left
# walkers reading yesterday's report and gating on stale n_today values.
FILES=""
for f in analysis/*.py; do
  case "$f" in *_walker.py) continue ;; esac
  FILES="$FILES $f"
done
for f in analysis/*_walker.py; do
  [ -e "$f" ] || continue
  FILES="$FILES $f"
done

for f in $FILES; do
  name=$(basename "$f" .py)
  [ "$name" = "_cache" ] && continue
  # Skip anything with .skip in the name (parked scripts).
  case "$name" in *.skip*) continue ;; esac
  out="$LOG_DIR/${name}.log"
  start=$(date +%s)

  python3 -m analysis."$name" >"$out" 2>&1
  rc=$?
  if [ $rc -ne 0 ] && grep -q "No module named '_cache'" "$out"; then
    python3 "$f" >"$out" 2>&1
    rc=$?
  fi

  dur=$(( $(date +%s) - start ))
  if [ $rc -eq 0 ]; then
    status="OK     "
  elif grep -qE "^[[:space:]]*(VERDICT|Verdict|→ [A-Z]|RESULT:)" "$out"; then
    # Non-zero exit but the script printed a verdict line — this is the
    # "didn't meet ship threshold" exit code pattern (r4_spread_analysis,
    # walkforward variants under some conditions). Treat as OK so it
    # doesn't squat in "Needs attention" every run.
    status="OK     "
  else
    status="FAIL($rc)"
  fi
  printf "  %-9s %4ds  %s\n" "$status" "$dur" "$name" >> "$BODY"
  printf "%s\t%s\t%s\n" "$name" "$status" "$dur" >> "$STATUS_TSV"
done

{
  echo ""
  echo "=================================================="
  echo "PER-SCRIPT FINDINGS (verdict lines + tail context)"
  echo "=================================================="
} >> "$BODY"

while IFS=$'\t' read -r name status secs; do
  out="$LOG_DIR/${name}.log"
  {
    echo ""
    echo "------------------------------------------------------------------"
    echo "[$status] $name"
    echo "------------------------------------------------------------------"
  } >> "$BODY"

  verdict=$(grep -nE "VERDICT|→ (SHIP|HOLD|KILL|PROMOTE|MARGINAL|CLOSE|WASH|REVIVE|RETIRE|DEFER|NOT READY|READY)|^Verdict:|recommend:|RECOMMEND|RESULT:" "$out" 2>/dev/null | head -8)
  if [ -n "$verdict" ]; then
    echo "  verdict lines:" >> "$BODY"
    echo "$verdict" | sed 's/^/    /' >> "$BODY"
  fi
  echo "  tail:" >> "$BODY"
  tail -15 "$out" | sed 's/^/    /' >> "$BODY"
done < "$STATUS_TSV"

echo "" >> "$BODY"
echo "Run finished $(date)" >> "$BODY"

# Build executive summary + divergence report, prepend to body, write final digest.
EXEC_SUM=$(python3 -m analysis.runlog.build_executive_summary)
DIVERGENCE=$(python3 -m analysis.runlog.divergence_report)
{
  echo "$EXEC_SUM"
  echo ""
  echo "$DIVERGENCE"
  echo ""
  cat "$BODY"
} > "$DIGEST"

echo "Digest: $DIGEST"
wc -l "$DIGEST"

# The one page to read (01-01): losing list, anything broken, recent changes. Everything above stays in DIGEST.txt.
echo ""
python3 -m analysis.runlog.daily_page || echo "🔴 one-page report FAILED; read $DIGEST"
