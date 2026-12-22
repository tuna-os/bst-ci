#!/usr/bin/env bash
# Write $RUNNER_TEMP/public-objects.list: the CAS objects only publicly cached
# artifacts need, so `cas_transport.py archive --base-list` leaves them out
# (bst-ci#152 step 2, runbooks/prune-public-cached.md).
# Env: BST2_IMAGE, TARGETS, [EXTRA_CORE_TARGETS], [BST_ARCH], RUNNER_TEMP,
# GITHUB_WORKSPACE. Without buildstream-ci.conf it writes nothing, and the
# archive stays whole. Any failure writes no list.
set -euo pipefail
cache="$HOME/.cache/buildstream"
tmp="${RUNNER_TEMP:?}"
rm -f "$tmp/public-objects.list"
if [ ! -f buildstream-ci.conf ]; then
  echo "::warning::prune_public_cached needs buildstream-ci.conf; archiving everything"
  exit 0
fi
# Ask the remotes with an EMPTY cache, so "available" means a public remote
# has the element (the local cache would answer "cached").
scratch="$tmp/empty-cas"
mkdir -p "$scratch"
arch_opt=()
if [ -n "${BST_ARCH:-}" ]; then arch_opt=(-o arch "$BST_ARCH"); fi
bst2() {
  podman run --rm --privileged --device /dev/fuse \
    --security-opt apparmor=unconfined --cap-add SYS_ADMIN \
    -v "$GITHUB_WORKSPACE:/src:rw" \
    -v "$scratch:/root/.cache/buildstream:rw" -w /src "$BST2_IMAGE" "$@"
}
bst_flags=(--no-interactive --config /src/buildstream-ci.conf "${arch_opt[@]}")
# `bst artifact show` prints only "<state> <element>" and has no --format.
# `bst show` gives the key of each element; join the two on the name.
# shellcheck disable=SC2086  # target lists are space-separated element names
bst2 python3 /src/.bst-ci/scripts/bst_parallel_query.py "${bst_flags[@]}" \
  artifact show --deps all $TARGETS ${EXTRA_CORE_TARGETS:-} > "$tmp/public-availability.txt"
# shellcheck disable=SC2086
bst2 bst "${bst_flags[@]}" \
  show --deps all --format '%{name} %{full-key}' $TARGETS ${EXTRA_CORE_TARGETS:-} > "$tmp/public-keys.txt"
awk 'FILENAME == ARGV[1] { if (NF == 2) key[$1] = $2; next }
     $1 == "available" && ($2 in key) { print $1, $2, key[$2] }' \
  "$tmp/public-keys.txt" "$tmp/public-availability.txt" > "$tmp/public-show.txt"
python3 .bst-ci/scripts/element_cache.py public-refs "$cache" "$tmp/public-show.txt" "$tmp/public-refs.txt"
refs_count=$(wc -l < "$tmp/public-refs.txt" | tr -d ' ')
echo "public refs: $refs_count" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
python3 .bst-ci/scripts/element_cache.py public-objects "$cache" "$tmp/public-refs.txt" "$tmp/public-objects.list" \
  | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
