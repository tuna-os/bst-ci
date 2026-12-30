#!/usr/bin/env bash
# Split an exported bootc image into component layers with chunkah.
#
# Usage: chunkify.sh [options] [<image_ref>]
#
#   --project-dir DIR   BuildStream project that exported the image (default: .)
#   --max-layers N      chunkah --max-layers (default: 120)
#   --oci-dir DIR       Single-pass export from a checked-out OCI layout DIR
#                       (skips podman load, squash build, and overlay mount)
#   --output-oci DIR    Write chunkah's OCI layout to DIR (for skopeo push)
#   --compressed        Have chunkah write compressed layers
#   --version-id VAL    Rewrite VERSION_ID and IMAGE_VERSION in /usr/lib/os-release
#                       (needs --oci-dir)
#   --remove PATTERN    Remove matching files/symlinks from the rootfs (repeatable;
#                       needs --oci-dir)
#   --label KEY=VALUE   Pass --label KEY=VALUE to chunkah build (repeatable)
#   --variant NAME      Expected ownership sidecar variant (optional)
#
# One copy for every tuna-os BuildStream image (bst-ci#152). It is Dakota's
# method, as Ohio runs it:
#
# - The ownership manifest comes from the build: Dakota's chunkah-ownership
#   plugin writes it, `ownership_metadata.py prepare-chunkify` checks it
#   against the image ID, and fakecap-restore applies it as user.component
#   xattrs on a writable overlay of the image (or directly on the unpacked
#   rootfs in --oci-dir mode; chunkah reads xattrs with raw syscalls, so an
#   LD_PRELOAD shim does not work; coreos/chunkah#113).
# - chunkah writes the layer blobs to a directory; `--output-oci` keeps them
#   for `skopeo copy --preserve-digests`, and providing <image_ref> imports
#   them with `podman pull oci:` (coreos/chunkah#137).
# - `--prune /sysroot/` leaves the ostree object store out of the chunks.
#
# The project provides, as copies of Dakota's files (follow-junctions.yml
# `files` keeps them the same):
#   scripts/ownership_metadata.py
#   files/fakecap/fakecap-restore.c
# and `.build-ownership/<image id>/` from its export (or
# `<oci_dir>/.dakota/ownership-final.json` in `--oci-dir` mode).
#
# Environment: BUILD_SKIP_CHUNKIFY=1 skips; BUILD_CHUNKIFY_COPY_TO_USER=1
# also loads the result into the rootless store.
set -euo pipefail

CHUNKAH_REF="quay.io/coreos/chunkah:v0.6.0@sha256:ff8b8b466a942ec6000445d4001fc661e2fc5a952ad9ee29b4de9ab09d1d1708"
PROJECT_DIR=.
MAX_LAYERS=120
OCI_DIR=""
OUTPUT_OCI=""
COMPRESSED=false
VERSION_ID=""
VARIANT=""
REMOVES=()
LABELS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --project-dir) PROJECT_DIR=$2; shift 2 ;;
        --max-layers) MAX_LAYERS=$2; shift 2 ;;
        --oci-dir) OCI_DIR=$2; shift 2 ;;
        --output-oci) OUTPUT_OCI=$2; shift 2 ;;
        --compressed) COMPRESSED=true; shift ;;
        --version-id) VERSION_ID=$2; shift 2 ;;
        --variant) VARIANT=$2; shift 2 ;;
        --remove) REMOVES+=("$2"); shift 2 ;;
        --label) LABELS+=("$2"); shift 2 ;;
        -h|--help) sed -n '2,42p' "$0"; exit 0 ;;
        -*) echo "chunkify: unknown option $1" >&2; exit 2 ;;
        *) break ;;
    esac
done
IMAGE_REF=${1:-}
if [ -z "$OCI_DIR" ] && [ -z "$IMAGE_REF" ]; then
    echo "usage: chunkify.sh [options] <image_ref>" >&2
    exit 2
fi
if [ -n "$OCI_DIR" ] && [ -z "$OUTPUT_OCI" ] && [ -z "$IMAGE_REF" ]; then
    echo "chunkify: --oci-dir requires --output-oci DIR or <image_ref>" >&2
    exit 2
fi
if [ -z "$OCI_DIR" ] && { [ -n "$VERSION_ID" ] || [ "${#REMOVES[@]}" -gt 0 ]; }; then
    echo "chunkify: --version-id and --remove require --oci-dir DIR" >&2
    exit 2
fi
CALLER_PWD=$(pwd)
PROJECT_DIR=$(cd "$PROJECT_DIR" && pwd)
if [ -n "$OCI_DIR" ] && [[ "$OCI_DIR" != /* ]]; then
    if [ -e "${CALLER_PWD}/${OCI_DIR}" ]; then
        OCI_DIR="${CALLER_PWD}/${OCI_DIR}"
    else
        OCI_DIR="${PROJECT_DIR}/${OCI_DIR}"
    fi
fi
if [ -n "$OUTPUT_OCI" ] && [[ "$OUTPUT_OCI" != /* ]]; then
    OUTPUT_OCI="${CALLER_PWD}/${OUTPUT_OCI}"
fi
cd "$PROJECT_DIR"

if [ "${BUILD_SKIP_CHUNKIFY:-}" = "1" ]; then
    echo "==> Skipping chunkify (BUILD_SKIP_CHUNKIFY=1)"
    exit 0
fi

SUDO_CMD=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO_CMD="sudo"
fi

# Cleanup is in place before anything is allocated.
LOWER=""; UPPER=""; WORK=""; MERGED=""; ROOTFS=""; MANIFEST_DIR=""; OUTPUT_DIR=""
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
        for directory in "$UPPER" "$WORK" "$MERGED" "$ROOTFS"; do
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

ensure_dakota_tools() {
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
}

pick_scratch() {
    # Disk-backed scratch with room for the rootfs/overlay and the
    # chunked OCI directory. Not /tmp: a runner tmpfs can be smaller than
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
}

pull_chunkah() {
    for attempt in 1 2 3; do
        $SUDO_CMD podman pull "$CHUNKAH_REF" && break
        echo "==> chunkah pull attempt $attempt failed, retrying in 10s..."
        [ "$attempt" -lt 3 ] && sleep 10
    done
}

run_chunkah() {
    local root_dir=$1
    local out_mount=$2
    local out_sub=$3
    local config_str=$4
    local extra_args=()
    for lbl in "${LABELS[@]}"; do
        extra_args+=(--label "$lbl")
    done
    if [ "$COMPRESSED" = true ]; then
        extra_args+=(--compressed)
    fi
    # CHUNKAH_CONFIG_STR keeps the OCI labels (containers.bootc=1).
    $SUDO_CMD podman run --rm \
        --pull never \
        --security-opt label=type:unconfined_t \
        -v "${root_dir}:/chunkah:ro" \
        -v "${out_mount}:/chunkah-output:rw" \
        -e "CHUNKAH_ROOTFS=/chunkah" \
        -e "CHUNKAH_CONFIG_STR=$config_str" \
        "$CHUNKAH_REF" build --max-layers "$MAX_LAYERS" --prune /sysroot/ \
        --label ostree.commit- --label ostree.final-diffid- \
        "${extra_args[@]}" \
        --output "oci:/chunkah-output/${out_sub}"
}

import_into_podman() {
    local oci_path=$1
    NEW_ID=$($SUDO_CMD podman pull --quiet "oci:${oci_path}")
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
}

if [ -n "$OCI_DIR" ]; then
    echo "==> Single-pass chunkify from ${OCI_DIR}..."
    SIDECAR="${OCI_DIR}/.dakota/ownership-final.json"
    if [ ! -f "${OCI_DIR}/index.json" ] || [ ! -f "$SIDECAR" ] || [ -L "$SIDECAR" ]; then
        echo "ERROR: ${OCI_DIR} lacks a valid OCI index.json or regular .dakota/ownership-final.json" >&2
        exit 1
    fi
    ensure_dakota_tools
    pick_scratch

    MANIFEST_DIR=$(mktemp -d)
    ROOTFS=$($SUDO_CMD mktemp -d -p "$SCRATCH")
    $SUDO_CMD chmod 755 "$ROOTFS"

    META_OUT="$MANIFEST_DIR/meta.json"
    $SUDO_CMD python3 - "$OCI_DIR" "$ROOTFS" "$MANIFEST_DIR/config.json" "$META_OUT" "$VERSION_ID" "${REMOVES[@]}" <<'PY'
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath

oci_dir = Path(sys.argv[1])
rootfs = Path(sys.argv[2])
config_out = Path(sys.argv[3])
meta_out = Path(sys.argv[4])
version_id = sys.argv[5]
removes = sys.argv[6:]

index = json.loads((oci_dir / "index.json").read_text(encoding="utf-8"))
manifests = index.get("manifests") or []
if len(manifests) != 1:
    raise SystemExit(f"expected 1 OCI manifest in {oci_dir}/index.json, found {len(manifests)}")
manifest_digest = manifests[0]["digest"]
if not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_digest):
    raise SystemExit(f"invalid manifest digest: {manifest_digest}")
manifest_path = oci_dir / "blobs" / "sha256" / manifest_digest.removeprefix("sha256:")
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

config_digest = manifest["config"]["digest"]
if not re.fullmatch(r"sha256:[0-9a-f]{64}", config_digest):
    raise SystemExit(f"invalid config digest: {config_digest}")
config_hex = config_digest.removeprefix("sha256:")
config_raw = (oci_dir / "blobs" / "sha256" / config_hex).read_text(encoding="utf-8")
config_out.write_text(config_raw, encoding="utf-8")
config_data = json.loads(config_raw)


def _remove_entry(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        if path.exists() or path.is_symlink():
            path.unlink()
    else:
        shutil.rmtree(path)


def _dir_in_rootfs(rel: PurePosixPath) -> Path | None:
    """The directory `rel` names, following symlinks as if the rootfs were `/`."""
    todo = list(rel.parts)
    done: list[str] = []
    links = 0
    while todo:
        part = todo.pop(0)
        if part == "..":
            del done[-1:]
            continue
        path = rootfs.joinpath(*done, part)
        if path.is_symlink():
            links += 1
            if links > 40:
                raise SystemExit(f"too many symlinks in image path: {str(rel)!r}")
            target = PurePosixPath(os.readlink(path))
            if target.is_absolute():
                done = []
            todo[:0] = target.parts[1:] if target.is_absolute() else target.parts
        elif path.is_dir():
            done.append(part)
        else:
            return None
    return rootfs.joinpath(*done)


for layer in manifest.get("layers") or []:
    digest = layer["digest"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise SystemExit(f"invalid layer digest: {digest}")
    layer_path = oci_dir / "blobs" / "sha256" / digest.removeprefix("sha256:")
    opaque_dirs = []
    whiteouts = []
    with tarfile.open(layer_path, "r:*") as tf:
        for member in tf:
            rel = PurePosixPath(os.path.normpath(member.name))
            if rel.is_absolute() or ".." in rel.parts:
                raise SystemExit(f"unsafe path in OCI layer: {member.name!r}")
            name = rel.name
            if name == ".wh..wh..opq":
                opaque_dirs.append(rel.parent)
            elif name.startswith(".wh."):
                if name[len(".wh."):] in ("", ".", ".."):
                    raise SystemExit(f"invalid whiteout in OCI layer: {member.name!r}")
                whiteouts.append(rel.parent / name[len(".wh."):])
    for rel_dir in opaque_dirs:
        target_dir = _dir_in_rootfs(rel_dir)
        if target_dir is not None:
            for child in list(target_dir.iterdir()):
                _remove_entry(child)
    for rel_target in whiteouts:
        parent_dir = _dir_in_rootfs(rel_target.parent)
        if parent_dir is not None:
            _remove_entry(parent_dir / rel_target.name)
    subprocess.run(
        [
            "tar",
            "--numeric-owner",
            "--xattrs",
            "--xattrs-include=*",
            "--delay-directory-restore",
            "--exclude=*/.wh.*",
            "--exclude=.wh.*",
            "-xf",
            str(layer_path),
            "-C",
            str(rootfs),
        ],
        check=True,
    )

if removes:
    by_parent: dict[PurePosixPath, list[str]] = {}
    for pattern in removes:
        if not pattern.startswith("/") or ".." in PurePosixPath(pattern).parts:
            raise SystemExit(f"invalid --remove pattern: {pattern!r}")
        p = PurePosixPath(pattern.lstrip("/"))
        by_parent.setdefault(p.parent, []).append(p.name)
    for rel_parent, name_patterns in by_parent.items():
        parent_dir = _dir_in_rootfs(rel_parent)
        if parent_dir is None:
            continue
        st = os.lstat(parent_dir)
        for child in list(parent_dir.iterdir()):
            if any(fnmatch.fnmatchcase(child.name, pat) for pat in name_patterns):
                if child.is_dir() and not child.is_symlink():
                    raise SystemExit(f"--remove matched a directory: {child}")
                child.unlink()
        os.utime(parent_dir, ns=(st.st_atime_ns, st.st_mtime_ns))

if version_id:
    os_release = rootfs / "usr/lib/os-release"
    if not os_release.is_file() or os_release.is_symlink():
        raise SystemExit(f"missing {os_release} for --version-id")
    usr_lib = os_release.parent
    lib_st = os.lstat(usr_lib)
    rel_st = os.lstat(os_release)
    lines = os_release.read_text(encoding="utf-8").splitlines(keepends=True)
    new_lines = []
    for line in lines:
        if line.startswith("VERSION_ID="):
            ending = "\n" if line.endswith("\n") else ""
            new_lines.append(f'VERSION_ID="{version_id}"{ending}')
        elif line.startswith("IMAGE_VERSION="):
            ending = "\n" if line.endswith("\n") else ""
            new_lines.append(f'IMAGE_VERSION="{version_id}"{ending}')
        else:
            new_lines.append(line)
    os_release.write_text("".join(new_lines), encoding="utf-8")
    os.utime(os_release, ns=(rel_st.st_atime_ns, rel_st.st_mtime_ns))
    os.utime(usr_lib, ns=(lib_st.st_atime_ns, lib_st.st_mtime_ns))

sys_dir = rootfs / "sys"
if not sys_dir.exists() and not sys_dir.is_symlink():
    os.mkdir(sys_dir, 0o755)
    os.chmod(sys_dir, 0o755)

meta_out.write_text(
    json.dumps({"config_id": config_hex, "arch": config_data.get("architecture", "")}),
    encoding="utf-8",
)
PY

    CONFIG_ID=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["config_id"])' "$META_OUT")
    OCI_ARCH=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["arch"])' "$META_OUT")
    CONFIG=$(cat "$MANIFEST_DIR/config.json")

    SOURCE_SIDECAR="$SIDECAR"
    if [ "${#REMOVES[@]}" -gt 0 ]; then
        if [ ! -f scripts/ownership_export_removals.py ]; then
            echo "ERROR: --remove requires scripts/ownership_export_removals.py in $PROJECT_DIR" >&2
            exit 1
        fi
        REMOVE_ARGS=()
        for pattern in "${REMOVES[@]}"; do
            REMOVE_ARGS+=(--remove "$pattern")
        done
        python3 scripts/ownership_export_removals.py \
            --sidecar "$SIDECAR" \
            --output "$MANIFEST_DIR/ownership-source.json" \
            "${REMOVE_ARGS[@]}"
        SOURCE_SIDECAR="$MANIFEST_DIR/ownership-source.json"
    fi

    REBIND_ARGS=(
        --root "$ROOTFS"
        --sidecar "$SOURCE_SIDECAR"
        --image-id "$CONFIG_ID"
        --output "$MANIFEST_DIR/ownership-final.json"
        --manifest "$MANIFEST_DIR/fakecap-manifest.tsv"
    )
    if [ -n "$OCI_ARCH" ]; then REBIND_ARGS+=(--arch "$OCI_ARCH"); fi
    if [ -n "$VARIANT" ]; then REBIND_ARGS+=(--variant "$VARIANT"); fi
    $SUDO_CMD python3 scripts/ownership_metadata.py rebind-exported "${REBIND_ARGS[@]}"

    MANIFEST="$MANIFEST_DIR/manifest.tsv"
    $SUDO_CMD python3 scripts/ownership_metadata.py prepare-chunkify \
        --sidecar "$MANIFEST_DIR/ownership-final.json" \
        --image-id "$CONFIG_ID" \
        --manifest "$MANIFEST_DIR/fakecap-manifest.tsv" \
        --output "$MANIFEST"

    echo "==> Applying user.component xattrs via fakecap-restore..."
    $SUDO_CMD "$FAKECAP_RESTORE" "$MANIFEST" "$ROOTFS"

    # Keep /sys's mtime deterministic (same as /usr's BuildStream mtime).
    if [ -d "$ROOTFS/sys" ] && [ -d "$ROOTFS/usr" ]; then
        $SUDO_CMD touch -r "$ROOTFS/usr" "$ROOTFS/sys"
    fi

    pull_chunkah
    if [ -n "$OUTPUT_OCI" ]; then
        $SUDO_CMD rm -rf -- "$OUTPUT_OCI"
        mkdir -p "$(dirname "$OUTPUT_OCI")"
        OUT_MOUNT=$(cd "$(dirname "$OUTPUT_OCI")" && pwd)
        OUT_SUB=$(basename "$OUTPUT_OCI")
        OUT_OCI_PATH="${OUT_MOUNT}/${OUT_SUB}"
    else
        OUTPUT_DIR=$($SUDO_CMD mktemp -d -p "$SCRATCH")
        OUT_MOUNT="$OUTPUT_DIR"
        OUT_SUB="image"
        OUT_OCI_PATH="${OUTPUT_DIR}/image"
    fi

    run_chunkah "$ROOTFS" "$OUT_MOUNT" "$OUT_SUB" "$CONFIG"

    if [ -n "$IMAGE_REF" ]; then
        import_into_podman "$OUT_OCI_PATH"
    fi
    exit 0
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
ensure_dakota_tools

# Check the TSV bytes against the final-image sidecar, then use a private
# copy, so a concurrent export cannot change them after the check.
MANIFEST_DIR=$(mktemp -d)
MANIFEST="$MANIFEST_DIR/manifest.tsv"
$SUDO_CMD python3 scripts/ownership_metadata.py prepare-chunkify \
    --sidecar ".build-ownership/${IMAGE_ID}/ownership-final.json" \
    --image-id "$IMAGE_ID" --manifest "$EXPORT_MANIFEST" --output "$MANIFEST"

LOWER=$($SUDO_CMD podman image mount "$IMAGE_ID")

pick_scratch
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

pull_chunkah
run_chunkah "$MERGED" "$OUTPUT_DIR" "image" "$CONFIG"

if [ -n "$OUTPUT_OCI" ]; then
    $SUDO_CMD rm -rf -- "$OUTPUT_OCI"
    mkdir -p "$(dirname "$OUTPUT_OCI")"
    $SUDO_CMD mv "${OUTPUT_DIR}/image" "$OUTPUT_OCI"
    OUT_OCI_PATH="$OUTPUT_OCI"
else
    OUT_OCI_PATH="${OUTPUT_DIR}/image"
fi

if [ -n "$IMAGE_REF" ]; then
    import_into_podman "$OUT_OCI_PATH"
fi
