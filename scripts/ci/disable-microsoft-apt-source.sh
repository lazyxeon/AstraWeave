#!/usr/bin/env bash
# GitHub-hosted Ubuntu enables a packages.microsoft.com apt source. On
# ubuntu-26.04 that repo returns 403 and apt treats the index as unsigned,
# so apt-get update exits 100 (#859). Nothing the toolchain jobs install
# comes from that host. Disable each source file that names it on an
# uncommented line.
#
# A missing source file is a no-op. APT_ROOT overrides /etc/apt in tests.
# A line that is empty or whose first non-space character is # is not an
# active source. A comment that names packages.microsoft.com does not
# select the file, and a comment that names the archive does not protect it.
# An uncommented line that also names an Ubuntu archive source is left in
# place and this script exits 1. That signal is mirror+file:, archive.ubuntu.com,
# security.ubuntu.com, ports.ubuntu.com (including security.ports.ubuntu.com),
# or ubuntu-archive-keyring. Host names are matched case-insensitively.
# Only sources.list and sources.list.d/* are inspected. An external
# mirror+file: list such as apt-mirrors.txt is out of scope and is not read.
# This script does not run apt-get. Callers must not mask apt-get update.
set -euo pipefail

apt_root="${APT_ROOT:-/etc/apt}"
archive_re='mirror\+file:|ports\.ubuntu\.com|archive\.ubuntu\.com|security\.ubuntu\.com|ubuntu-archive-keyring'
shopt -s nullglob

# Print uncommented lines. grep -v returns 1 when every line is a comment
# or blank. The if keeps that miss from failing under set -e.
active_lines() {
  local src="$1"
  if [ -r "$src" ]; then
    if grep -vE '^[[:space:]]*(#|$)' "$src"; then
      :
    fi
  else
    if sudo grep -vE '^[[:space:]]*(#|$)' "$src"; then
      :
    fi
  fi
}

for src in "$apt_root/sources.list" "$apt_root/sources.list.d/"*; do
  [ -f "$src" ] || continue
  case "$src" in
    *.disabled) continue ;;
  esac
  body="$(active_lines "$src")"
  if printf '%s\n' "$body" | grep -qiF 'packages.microsoft.com'; then
    if printf '%s\n' "$body" | grep -qiE "$archive_re"; then
      echo "::error::${src} mixes packages.microsoft.com with an Ubuntu archive source. Refusing to disable the whole file." >&2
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
