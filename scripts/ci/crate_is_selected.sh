#!/usr/bin/env bash
# Exit 0 when the crate is selected: AW_CI_FULL is true, or the crate is a
# comma-separated entry of AW_CI_PACKAGES. Exit 1 when it is not selected.
# Exit 2 when the argument is missing. Any other status means the helper
# broke. Callers fail the step on every status other than 0 or 1.
# Both env values are step env. ci.yml does not expand them.
set -euo pipefail

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
  echo "crate_is_selected.sh: expected one crate name" >&2
  exit 2
fi
crate="$1"
if [ "${AW_CI_FULL:-false}" = "true" ]; then
  exit 0
fi
needle=",${crate},"
list=",${AW_CI_PACKAGES:-},"
case "$list" in
  *"$needle"*) exit 0 ;;
esac
exit 1
