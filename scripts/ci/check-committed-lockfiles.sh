#!/usr/bin/env bash
# Run cargo-deny or cargo-audit on every committed Cargo.lock.
# `git ls-files` is the list, so a newly committed lockfile is covered
# without editing this script. cargo-deny 0.20 rejects `yanked` under
# [bans]; `-D yanked` denies that advisories lint. The config is the root
# deny.toml unless the lockfile's directory has its own.
set -euo pipefail

mode="${1:?usage: check-committed-lockfiles.sh deny|audit}"
case "$mode" in
  deny|audit) ;;
  *)
    echo "unknown mode: ${mode}" >&2
    exit 2
    ;;
esac

root=$(cd "$(dirname "$0")/../.." && pwd)
cd "$root"

lock_list=$(mktemp)
trap 'rm -f "$lock_list"' EXIT
git ls-files -z -- '*Cargo.lock' > "$lock_list"

locks=()
while IFS= read -r -d '' lock; do
  locks+=("$lock")
done < "$lock_list"

if ((${#locks[@]} == 0)); then
  echo "no committed Cargo.lock" >&2
  exit 1
fi

status=0
for lock in "${locks[@]}"; do
  lock_dir=$(dirname -- "$lock")
  if [[ "$lock_dir" == "." ]]; then
    manifest="Cargo.toml"
    config="deny.toml"
  else
    manifest="${lock_dir}/Cargo.toml"
    if [[ -f "${lock_dir}/deny.toml" ]]; then
      config="${lock_dir}/deny.toml"
    else
      config="deny.toml"
    fi
  fi
  if [[ ! -f "$manifest" ]]; then
    echo "missing manifest for ${lock}" >&2
    status=1
    continue
  fi
  echo "::group::${mode} ${lock}"
  if [[ "$mode" == "deny" ]]; then
    if ! cargo deny --locked --manifest-path "$manifest" --config "$config" \
      check advisories bans sources licenses -D yanked; then
      status=1
    fi
  else
    if ! cargo audit --file "$lock"; then
      status=1
    fi
  fi
  echo "::endgroup::"
done

exit "$status"
