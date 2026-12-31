#!/usr/bin/env bash
# Print rollup inputs. The values stay in step env so ci.yml run blocks do
# not expand expression-backed names inside a larger string.
set -euo pipefail

case "${1:?}" in
  pr-rust)
    echo "changes=${CHANGES_RESULT} gate=${GATE_RESULT} linux_build=${LINUX_BUILD_RESULT} linux=${LINUX_RESULT} windows=${WINDOWS_RESULT} msrv=${MSRV_RESULT} docs_only=${DOCS_ONLY} full=${AW_FULL}"
    ;;
  windows-full)
    echo "build=${BUILD_RESULT} parts=${PARTS_RESULT}"
    ;;
  *)
    echo "unknown log set: $1" >&2
    exit 1
    ;;
esac
