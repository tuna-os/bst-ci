#!/usr/bin/env bash
# Split an exported bootc image into component layers with chunkah.
#
# Usage: chunkify.sh [options] <image_ref>
#
#   --project-dir DIR   BuildStream project that exported the image (default: .)
#   --max-layers N      chunkah --max-layers (default: 120)
#
# One copy for every tuna-os BuildStream image (bst-ci#152). It is Dakota's
# method, as Ohio runs it:
#
# - The ownership manifest comes from the build: Dakota's chunkah-ownership
#   plugin writes it, `ownership_metadata.py prepare-chunkify` checks it
#   against the image ID, and fakecap-restore applies it as user.component
#   xattrs on a writable overlay of the image (chunkah reads xattrs with raw
#   syscalls, so an LD_PRELOAD shim does not work; coreos/chunkah#113).
# - chunkah writes the layer blobs to a directory and `podman pull oci:`
#   imports them (coreos/chunkah#137). Piping an OCI archive into `podman
#   load` took 21.3 + 4.5 min on brussels run 47989162624; this took 1 + 1.9
#   min on Ohio.
# - `--prune /sysroot/` leaves the ostree object store out of the chunks.
#
# The project provides, as copies of Dakota's files (follow-junctions.yml
# `files` keeps them the same):
#   scripts/ownership_metadata.py
#   files/fakecap/fakecap-restore.c
# and `.build-ownership/<image id>/` from its export.
#
# Environment: BUILD_SKIP_CHUNKIFY=1 skips; BUILD_CHUNKIFY_COPY_TO_USER=1
# also loads the result into the rootless store.
set -euo pipefail

CHUNKAH_REF="quay.io/coreos/chunkah:v0.6.0@sha256:ff8b8b466a942ec6000445d4001fc661e2fc5a952ad9ee29b4de9ab09d1d1708"
PROJECT_DIR=.
MAX_LAYERS=120
while [ $# -gt 0 ]; do
    case "$1" in
        --project-dir) PROJECT_DIR=$2; shift 2 ;;
        --max-layers) MAX_LAYERS=$2; shift 2 ;;
        -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
        -*) echo "chunkify: unknown option $1" >&2; exit 2 ;;
        *) break ;;
    esac
done
IMAGE_REF=${1:?usage: chunkify.sh [options] <image_ref>}
PROJECT_DIR=$(cd "$PROJECT_DIR" && pwd)
cd "$PROJECT_DIR"

if [ "${BUILD_SKIP_CHUNKIFY:-}" = "1" ]; then
    echo "==> Skipping chunkify (BUILD_SKIP_CHUNKIFY=1)"
    exit 0
fi

SUDO_CMD=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO_CMD="sudo"
fi

echo "==> Chunkifying ${IMAGE_REF}..."

# Resolve the mutable tag once; config, metadata and mount use that ID.
IMAGE_ID=$($SUDO_CMD podman image inspect --format '{{.Id}}' "$IMAGE_REF")
IMAGE_ID=${IMAGE_ID#sha256:}
if [[ ! "$IMAGE_ID" =~ ^[0-9a-f]{64}$ ]]; then
    echo "ERROR: invalid image ID: $IMAGE_ID" >&2
    exit 1
fi
CONFIG=$($SUDO_CMD podman inspect "$IMAGE_ID")
EXPORT_MANIFEST=".build-ownership/${IMAGE_ID}/fakecap-manifest.tsv"
if [ ! -f "$EXPORT_MANIFEST" ] || [ -L "$EXPORT_MANIFEST" ] \
    || [ "$(cat ".build-ownership/${IMAGE_ID}/image-id" 2>/dev/null || true)" != "$IMAGE_ID" ]; then
    echo "ERROR: no validated ownership manifest bound to immutable image ID $IMAGE_ID" >&2
    exit 1
fi
for needed in scripts/ownership_metadata.py files/fakecap/fakecap-restore.c; do
    if [ ! -f "$needed" ]; then
        echo "ERROR: $PROJECT_DIR/$needed is missing; copy it from projectbluefin/dakota" >&2
        exit 1
    fi
done

# Two images can be chunkified at once: build privately, then rename, so no
# run executes a partly written binary.
FAKECAP_RESTORE="$PROJECT_DIR/files/fakecap/fakecap-restore"
if [ ! -x "$FAKECAP_RESTORE" ]; then
    echo "==> Compiling fakecap-restore..."
    FAKECAP_BUILD=$(mktemp "${FAKECAP_RESTORE}.XXXXXX")
    gcc -O2 -o "$FAKECAP_BUILD" "$PROJECT_DIR/files/fakecap/fakecap-restore.c"
    mv -f "$FAKECAP_BUILD" "$FAKECAP_RESTORE"
fi

# Cleanup is in place before anything is allocated.
LOWER=""; UPPER=""; WORK=""; MERGED=""; MANIFEST_DIR=""; OUTPUT_DIR=""
cleanup() {
    status=$?
    trap - EXIT
    set +e
    mounted=false
    if [ -n "$MERGED" ] && $SUDO_CMD mountpoint -q "$MERGED"; then
        if ! $SUDO_CMD umount "$MERGED"; then
            echo "ERROR: overlay still mounted at $MERGED; keeping the overlay and the lower mount" >&2
            mounted=true
            [ "$status" -ne 0 ] || status=1
        fi
    fi
    if [ "$mounted" = false ]; then
        for directory in "$UPPER" "$WORK" "$MERGED"; do
            if [ -n "$directory" ]; then
                $SUDO_CMD rm -rf -- "$directory" || { [ "$status" -ne 0 ] || status=1; }
            fi
        done
        if [ -n "$LOWER" ]; then
            $SUDO_CMD podman image umount "$IMAGE_ID" >/dev/null || { [ "$status" -ne 0 ] || status=1; }
        fi
    fi
    for directory in "$MANIFEST_DIR" "$OUTPUT_DIR"; do
        if [ -n "$directory" ]; then
            $SUDO_CMD rm -rf -- "$directory" || { [ "$status" -ne 0 ] || status=1; }
        fi
    done
    exit "$status"
}
trap cleanup EXIT

# Check the TSV bytes against the final-image sidecar, then use a private
# copy, so a concurrent export cannot change them after the check.
MANIFEST_DIR=$(mktemp -d)
MANIFEST="$MANIFEST_DIR/manifest.tsv"
$SUDO_CMD python3 scripts/ownership_metadata.py prepare-chunkify \
    --sidecar ".build-ownership/${IMAGE_ID}/ownership-final.json" \
    --image-id "$IMAGE_ID" --manifest "$EXPORT_MANIFEST" --output "$MANIFEST"

LOWER=$($SUDO_CMD podman image mount "$IMAGE_ID")

# Disk-backed scratch with room for the overlay copy-ups and the
# uncompressed OCI directory. Not /tmp: a runner tmpfs can be smaller than
# one image.
SCRATCH="/var/tmp"
for candidate in /var/lib/containers /var/tmp; do
    if [ -d "$candidate" ]; then
        free=$(df --output=avail "$candidate" 2>/dev/null | tail -1 || echo 0)
        best=$(df --output=avail "$SCRATCH" 2>/dev/null | tail -1 || echo 0)
        if (( free > best )); then SCRATCH="$candidate"; fi
    fi
done
echo "==> scratch: ${SCRATCH} ($(df -h --output=avail "$SCRATCH" | tail -1 | tr -d ' ') free)"
UPPER=$($SUDO_CMD mktemp -d -p "$SCRATCH")
WORK=$($SUDO_CMD mktemp -d -p "$SCRATCH")
MERGED=$($SUDO_CMD mktemp -d -p "$SCRATCH")
OUTPUT_DIR=$($SUDO_CMD mktemp -d -p "$SCRATCH")
$SUDO_CMD chmod 755 "$UPPER" "$WORK" "$MERGED"
$SUDO_CMD mount -t overlay overlay -o "lowerdir=${LOWER},upperdir=${UPPER},workdir=${WORK}" "$MERGED"

echo "==> Applying user.component xattrs via fakecap-restore..."
$SUDO_CMD "$FAKECAP_RESTORE" "$MANIFEST" "$MERGED"

# A squash RUN gives /sys the build time as its mtime, which would change the
# unclaimed layer on every export. Pin it to /usr's BuildStream mtime.
if [ -d "$MERGED/sys" ]; then
    $SUDO_CMD touch -r "$MERGED/usr" "$MERGED/sys"
fi

for attempt in 1 2 3; do
    $SUDO_CMD podman pull "$CHUNKAH_REF" && break
    echo "==> chunkah pull attempt $attempt failed, retrying in 10s..."
    [ "$attempt" -lt 3 ] && sleep 10
done
# CHUNKAH_CONFIG_STR keeps the OCI labels (containers.bootc=1).
$SUDO_CMD podman run --rm \
    --pull never \
    --security-opt label=type:unconfined_t \
    -v "${MERGED}:/chunkah:ro" \
    -v "${OUTPUT_DIR}:/chunkah-output:rw" \
    -e "CHUNKAH_ROOTFS=/chunkah" \
    -e "CHUNKAH_CONFIG_STR=$CONFIG" \
    "$CHUNKAH_REF" build --max-layers "$MAX_LAYERS" --prune /sysroot/ \
    --label ostree.commit- --label ostree.final-diffid- \
    --output oci:/chunkah-output/image

NEW_ID=$($SUDO_CMD podman pull --quiet "oci:${OUTPUT_DIR}/image")
NEW_ID=${NEW_ID#sha256:}
if [[ ! "$NEW_ID" =~ ^[0-9a-f]{64}$ ]]; then
    echo "ERROR: invalid imported chunkah image ID: $NEW_ID" >&2
    exit 1
fi
echo "==> Tagging the chunked image as ${IMAGE_REF}..."
$SUDO_CMD podman tag "$NEW_ID" "$IMAGE_REF"

if [ "${BUILD_CHUNKIFY_COPY_TO_USER:-0}" = "1" ] && [ -n "$SUDO_CMD" ]; then
    $SUDO_CMD podman save "$NEW_ID" | podman load
    podman tag "$NEW_ID" "$IMAGE_REF"
fi
