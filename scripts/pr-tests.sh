#!/usr/bin/env bash
# Runs inside a throwaway python:3.12 container started by scripts/local-run.ps1, in two steps:
#   pr-tests.sh install   unpack /in/src.tgz (the PR head, archived by `fetch-src`) and pip install it (network on)
#   pr-tests.sh test      the PR's own test files only (TESTS, validated in triage: plain tests/**/test_*.py paths);
#                         local-run.ps1 takes the container off the network before this step
# No secrets, no tokens, no capabilities, and only this PR's archive is mounted. The head=<sha> line of the
# log is written by local-run.ps1, never by this script or the PR's code.
case "$1" in
  install)
    mkdir -p /src && tar --no-same-owner -xzf /in/src.tgz -C /src || { echo "## could not unpack the PR"; exit 0; }
    cd /src || exit 0
    echo "## pip install"
    pip install -q --root-user-action=ignore --disable-pip-version-check -e ".[dev]" 2>&1 | tail -20
    ;;
  test)
    cd /src 2>/dev/null || { echo "## pytest: no source (unpack failed)"; exit 0; }
    files=""; for f in $TESTS; do [ -f "$f" ] && files="$files $f"; done
    if [ -n "$files" ]; then
      echo "## pytest: test files this PR touches:$files"
      python -m pytest $files -q --no-header -p no:cacheprovider -rfE 2>&1 | tail -80
      echo "pr_tests_exit=${PIPESTATUS[0]}"
    else
      echo "## pytest: this PR touches no test files"
    fi
    ;;
  *) echo "usage: pr-tests.sh install|test"; exit 2 ;;
esac
