#!/usr/bin/env bash
# Exit 0 when AW_CI_FULL is true or the crate is a comma-separated entry of
# AW_CI_PACKAGES. Both values are step env. ci.yml does not expand them.
set -euo pipefail

crate="${1:?crate}"
if [ "${AW_CI_FULL:-false}" = "true" ]; then
  exit 0
fi
needle=",${crate},"
list=",${AW_CI_PACKAGES:-},"
case "$list" in
  *"$needle"*) exit 0 ;;
esac
exit 1
