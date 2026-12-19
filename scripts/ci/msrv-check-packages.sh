#!/usr/bin/env bash
# cargo check -p each comma-separated crate in AW_CI_PACKAGES.
# The MSRV step calls this only when AW_CI_FULL is not true.
set -euo pipefail

IFS=',' read -ra pkgs <<< "${AW_CI_PACKAGES:-}"
args=(cargo check --locked)
for pkg in "${pkgs[@]}"; do
  if [ -n "$pkg" ]; then
    args+=(-p "$pkg")
  fi
done
"${args[@]}"
