#!/bin/bash
# Prints a directory holding exactly the committed tree (git archive HEAD), for `gcloud functions deploy --source`.
# 12-21: deploys used --source=. and so shipped whatever the morning digest had last written into weather_collector/data
# (about 40 auto-refit tables, uncommitted for weeks). A deploy now ships the last commit and nothing else.
# Refuses when a code file is modified but not committed (it would silently not ship); data-file churn is reported, not shipped.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
code=$(git status --porcelain --untracked-files=no | awk '{print $2}' | grep -E '\.(py|txt|sh|cfg|toml)$' | grep -v '^analysis/' || true)
if [ -n "$code" ]; then
  echo "deploy_src: uncommitted code would not ship; commit it first:" >&2
  echo "$code" | sed 's/^/  /' >&2
  exit 1
fi
churn=$(git status --porcelain --untracked-files=no | wc -l | tr -d ' ')
dir=$(mktemp -d "${TMPDIR:-/tmp}/myweather-deploy.XXXXXX")
git archive HEAD | tar -x -C "$dir"
echo "deploy_src: HEAD $(git rev-parse --short HEAD) -> $dir ($churn uncommitted data/analysis files left out)" >&2
echo "$dir"
