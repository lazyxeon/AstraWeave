#!/usr/bin/env bash
# GitHub-hosted Ubuntu enables a packages.microsoft.com apt source. On
# ubuntu-26.04 that repo returns 403 and apt treats the index as unsigned,
# so apt-get update exits 100 (#859). Nothing the toolchain jobs install
# comes from that host. Disable each source file that names it.
#
# A missing source file is a no-op. APT_ROOT overrides /etc/apt in tests.
# A file that also names the Ubuntu archive is left in place and this
# script exits 1, so the archive source is not removed by mistake.
# This script does not run apt-get. Callers must not mask apt-get update.
set -euo pipefail

apt_root="${APT_ROOT:-/etc/apt}"
shopt -s nullglob

# grep -q returns 1 when the pattern is absent. Call this from `if` so
# that miss is not an error under `set -e`.
file_matches() {
  local src="$1"
  shift
  if [ -r "$src" ]; then
    grep -q "$@" "$src"
  else
    sudo grep -q "$@" "$src"
  fi
}

for src in "$apt_root/sources.list" "$apt_root/sources.list.d/"*; do
  [ -f "$src" ] || continue
  case "$src" in
    *.disabled) continue ;;
  esac
  if file_matches "$src" -F 'packages.microsoft.com'; then
    if file_matches "$src" -E 'archive\.ubuntu\.com|security\.ubuntu\.com'; then
      echo "::error::${src} mixes packages.microsoft.com with the Ubuntu archive. Refusing to disable the whole file." >&2
      exit 1
    fi
    echo "Disabling apt source that references packages.microsoft.com: $src"
    if [ -w "$src" ] && [ -w "$(dirname "$src")" ]; then
      mv "$src" "${src}.disabled"
    else
      sudo mv "$src" "${src}.disabled"
    fi
  fi
done
