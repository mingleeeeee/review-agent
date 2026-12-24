#!/usr/bin/env bash
# Commit state/ and reports/ and push to main, rebasing over anything pushed meanwhile.
# Usage: scripts/save-state.sh <label>   (needs PUSH_TOKEN and GITHUB_REPOSITORY)
set -euo pipefail
label="${1:-save}"
url="https://x-access-token:${PUSH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
git config user.name "review-agent"
git config user.email "review-agent@users.noreply.github.com"
mkdir -p state reports
git add -A state reports
if git diff --cached --quiet; then
  echo "nothing to save"
  exit 0
fi
git commit -q -m "${label} $(date -u +%FT%TZ)"
for attempt in 1 2 3 4; do
  if git push -q "$url" HEAD:main; then
    echo "saved (${label})"
    exit 0
  fi
  echo "push rejected, rebasing (attempt ${attempt})"
  git pull -q --rebase "$url" main
done
echo "could not push state after 4 attempts" >&2
exit 1
