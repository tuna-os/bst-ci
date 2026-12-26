# Only for the canary (tests/canary/README.md): multirunner-build.yml runs
# `just bst ...` in the caller's checkout. Not a developer entry point.

export bst2_image := env("BST2_IMAGE", "registry.gitlab.com/freedesktop-sdk/infrastructure/freedesktop-sdk-docker-images/bst2@sha256:daab3c7e7e1b88283d22b41096c1d8b463eda6d5e703fde6a0ae11c093b71851")

bst *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    CACHE_DIR="${BST_CACHE_DIR:-${HOME}/.cache/buildstream}"
    mkdir -p "$CACHE_DIR"
    # shellcheck disable=SC2086 # BST_FLAGS is a space-separated flag list
    podman run --rm --privileged --device /dev/fuse --network=host \
        -v "{{justfile_directory()}}:/src:rw" \
        -v "${CACHE_DIR}:/root/.cache/buildstream:rw" \
        -w /src "{{bst2_image}}" \
        bash -c 'bst --colors "$@"' -- ${BST_FLAGS:-} {{ARGS}}
