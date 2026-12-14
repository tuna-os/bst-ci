#!/usr/bin/env python3
"""Per-element GHCR artifact cache and sidecar driver (bst-ci#187).

Stores each built BuildStream element as its own OCI artifact on GHCR:

    ghcr.io/<owner>/<repo>-bst-cache:<64-hex cache key>

Each OCI artifact holds:
- config (``application/vnd.buildstream.element.v1+json``): element name,
  cache key, artifact ref path/digest/size, and reachable CAS object list;
- layer (``application/vnd.buildstream.cas.tar.zst``): zstd tar containing the
  element's ``artifacts/refs/...`` file and every ``cas/objects/...`` reachable
  from that element's own output (not its dependencies' outputs).

``oras push`` uploads blobs first and writes the manifest last, so a present
manifest means a complete bundle. On restore, key, sizes, and hashes are
verified in a staging directory before the ref is committed to the cache.

Subcommands:
    element_cache.py ref <repository> <cache_key>
    element_cache.py create <cache_dir> <cache_key> <output_dir> [--element NAME]
    element_cache.py restore <ref> <cache_dir> <cache_key> [--element NAME]
    element_cache.py push <ref> <tar_file> <config_file>
    element_cache.py cached-stages <repository> <matrix.json> <plan-show.txt>
    element_cache.py restore-deps <repository> <cache_dir> <targets...> [...]
    element_cache.py driver <repository> <cache_dir> <targets...> [...]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import dataclasses
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cas_transport  # noqa: E402
import graph_plan  # noqa: E402

ELEMENT_KEY = re.compile(r"^[0-9a-f]{64}$")
SHA256_DIGEST = re.compile(r"^sha256:([0-9a-f]{64})$")
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

BUNDLE_SCHEMA = 1
BUNDLE_CONFIG_MEDIA_TYPE = "application/vnd.buildstream.element.v1+json"
BUNDLE_LAYER_MEDIA_TYPE = cas_transport.MEDIA_TYPE
MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.artifact.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)

DEFAULT_PULL_WORKERS = 8
DEFAULT_WATCH_INTERVAL = 2.0
BLOCK = 1024 * 1024

_CAS_UNTAR_SUMMARY = re.compile(r"cas_untar:\s*(\d+)\s+objects written,\s*(\d+)\s+dropped")
_LOG_ACTIVITY = re.compile(
    r"^\[[0-9:]+\]\[(?P<elapsed>[0-9:]+)\]\[[^\]]*\]\[\s*(?:build|fetch|pull):(?P<element>\S+)\s*\]\s+"
    r"(?P<action>START|SUCCESS|FAILURE)\b"
)


class ElementCacheError(RuntimeError):
    """Base error for per-element cache operations."""


class BundleError(ElementCacheError):
    """Refused bundle (damaged blob, corrupt archive, or metadata mismatch)."""


class EmptyBundleError(BundleError):
    """Bundle pulled from registry, but its payload is empty."""


class TransportError(ElementCacheError):
    """Transient or auth registry failure (caller warns and falls back)."""


@dataclasses.dataclass
class ParsedArtifact:
    version: int
    build_success: bool
    strong_key: str
    weak_key: str
    strict_key: str
    dir_digests: list[tuple[str, int]]
    blob_digests: list[tuple[str, int]]


def require_key(key: str) -> str:
    if not ELEMENT_KEY.fullmatch(key):
        raise ValueError(f"cache key must be 64 lowercase hex characters, got {key!r}")
    return key


def element_ref(repository: str, cache_key: str) -> str:
    """GHCR reference for one element's cache bundle."""
    return f"ghcr.io/{repository.lower()}-bst-cache:{require_key(cache_key)}"


def is_trusted_ref(event_name: str, ref: str, default_branch: str) -> bool:
    """True when this run is allowed to push element bundles to GHCR.

    Only default branch, schedule, and dispatch runs may write; pull requests
    and other untrusted refs are read-only.
    """
    if event_name in ("pull_request", "pull_request_target"):
        return False
    if event_name in ("schedule", "workflow_dispatch"):
        return True
    return bool(default_branch and ref == f"refs/heads/{default_branch}")


def cas_object_rel(digest: str) -> str:
    require_key(digest)
    return f"cas/objects/{digest[:2]}/{digest[2:]}"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(BLOCK):
            sha.update(chunk)
    return sha.hexdigest()


# ── Minimal protobuf wire decoder (Artifact & Directory) ───────────────


def _read_varint(buf: memoryview, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise BundleError("truncated protobuf varint")
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7
        if shift > 70:
            raise BundleError("protobuf varint overflow")


def _iter_proto_fields(data: bytes):
    buf = memoryview(data)
    pos = 0
    end = len(buf)
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise BundleError("invalid protobuf field number 0")
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:
            if pos + 8 > end:
                raise BundleError("truncated 64-bit protobuf field")
            yield field_num, wire_type, bytes(buf[pos : pos + 8])
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if pos + length > end:
                raise BundleError("truncated length-delimited protobuf field")
            yield field_num, wire_type, bytes(buf[pos : pos + length])
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                raise BundleError("truncated 32-bit protobuf field")
            yield field_num, wire_type, bytes(buf[pos : pos + 4])
            pos += 4
        else:
            raise BundleError(f"unsupported protobuf wire type {wire_type}")


def _decode_digest(data: bytes) -> tuple[str, int]:
    digest_hash = ""
    size_bytes = 0
    for field_num, wire_type, val in _iter_proto_fields(data):
        if field_num == 1 and wire_type == 2:
            digest_hash = bytes(val).decode("utf-8", errors="strict")
        elif field_num == 2 and wire_type == 0:
            size_bytes = int(val)
    if not ELEMENT_KEY.fullmatch(digest_hash):
        raise BundleError(f"invalid CAS digest hash in protobuf: {digest_hash!r}")
    if size_bytes < 0:
        raise BundleError(f"negative CAS digest size in protobuf: {size_bytes}")
    return digest_hash, size_bytes


def parse_artifact_proto(data: bytes) -> ParsedArtifact:
    """Decode a serialized BuildStream 2 ``buildstream.v2.Artifact`` message."""
    if not data:
        raise BundleError("artifact ref file is empty")
    version = 0
    build_success = False
    strong_key = ""
    weak_key = ""
    strict_key = ""
    dir_digests: list[tuple[str, int]] = []
    blob_digests: list[tuple[str, int]] = []

    for field_num, wire_type, val in _iter_proto_fields(data):
        if field_num == 1 and wire_type == 0:
            version = int(val)
        elif field_num == 2 and wire_type == 0:
            build_success = bool(val)
        elif field_num == 5 and wire_type == 2:
            strong_key = bytes(val).decode("utf-8", errors="strict")
        elif field_num == 6 and wire_type == 2:
            weak_key = bytes(val).decode("utf-8", errors="strict")
        elif field_num == 14 and wire_type == 2:
            strict_key = bytes(val).decode("utf-8", errors="strict")
        elif field_num in (8, 9, 15) and wire_type == 2:
            dir_digests.append(_decode_digest(bytes(val)))
        elif field_num in (10, 12, 13) and wire_type == 2:
            blob_digests.append(_decode_digest(bytes(val)))
        elif field_num == 11 and wire_type == 2:
            for sub_num, sub_wire, sub_val in _iter_proto_fields(bytes(val)):
                if sub_num == 2 and sub_wire == 2:
                    blob_digests.append(_decode_digest(bytes(sub_val)))

    return ParsedArtifact(
        version=version,
        build_success=build_success,
        strong_key=strong_key,
        weak_key=weak_key,
        strict_key=strict_key,
        dir_digests=dir_digests,
        blob_digests=blob_digests,
    )


def parse_directory_proto(data: bytes) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Decode a REAPI ``Directory`` message into (file_digests, subdir_digests)."""
    files: list[tuple[str, int]] = []
    subdirs: list[tuple[str, int]] = []
    for field_num, wire_type, val in _iter_proto_fields(data):
        if field_num in (1, 2) and wire_type == 2:
            target = files if field_num == 1 else subdirs
            for sub_num, sub_wire, sub_val in _iter_proto_fields(bytes(val)):
                if sub_num == 2 and sub_wire == 2:
                    target.append(_decode_digest(bytes(sub_val)))
    return files, subdirs


# ── CAS reachability & bundle creation ─────────────────────────────────


def find_artifact_ref(cache_dir: Path, cache_key: str) -> Path | None:
    """Locate the BuildStream artifact ref file for ``cache_key`` under ``cache_dir``."""
    require_key(cache_key)
    refs_root = cache_dir / "artifacts" / "refs"
    if not refs_root.is_dir():
        return None
    matches: list[Path] = []
    for top, _, files in os.walk(refs_root):
        if cache_key in files:
            candidate = Path(top, cache_key)
            if candidate.is_file() and not candidate.is_symlink():
                matches.append(candidate)
    if not matches:
        return None
    return sorted(matches)[0]


def _check_artifact_key(parsed: ParsedArtifact, expected_key: str) -> None:
    if not parsed.build_success:
        raise BundleError(f"artifact for {expected_key} did not succeed (build_success=false)")
    keys = [k for k in (parsed.strong_key, parsed.strict_key, parsed.weak_key) if k]
    if keys and expected_key not in keys:
        raise BundleError(f"artifact key mismatch: expected {expected_key}, found {keys}")


def _verify_cas_object(
    cache_dir: Path,
    digest: str,
    expected_size: int,
    verify_hash: bool = True,
    fallback_dir: Path | None = None,
) -> tuple[Path | None, bytes | None]:
    rel = cas_object_rel(digest)
    path = cache_dir / rel
    if not path.is_file() or path.is_symlink():
        if fallback_dir is not None:
            alt = fallback_dir / rel
            if alt.is_file() and not alt.is_symlink():
                path = alt
            elif expected_size == 0 and digest == EMPTY_SHA256:
                return None, b""
            else:
                raise BundleError(f"missing reachable CAS object {digest}")
        elif expected_size == 0 and digest == EMPTY_SHA256:
            return None, b""
        else:
            raise BundleError(f"missing reachable CAS object {digest}")
    actual_size = path.stat().st_size
    if actual_size != expected_size:
        raise BundleError(
            f"CAS object {digest} size mismatch: expected {expected_size}, got {actual_size}"
        )
    if verify_hash:
        actual_hash = _sha256_file(path)
        if actual_hash != digest:
            raise BundleError(f"CAS object {digest} hash mismatch: got {actual_hash}")
    return path, None


def collect_reachable_objects(
    cache_dir: Path,
    artifact_bytes: bytes,
    expected_key: str,
    verify_hashes: bool = True,
    fallback_dir: Path | None = None,
) -> dict[str, int]:
    """Return ``{digest: size}`` of every CAS object reachable from ``artifact_bytes``."""
    parsed = parse_artifact_proto(artifact_bytes)
    _check_artifact_key(parsed, expected_key)

    objects: dict[str, int] = {}
    dir_queue = list(parsed.dir_digests)
    leaf_queue = list(parsed.blob_digests)

    def record(digest: str, size: int) -> None:
        if digest in objects and objects[digest] != size:
            raise BundleError(f"conflicting sizes for CAS object {digest}")
        objects[digest] = size

    visited_dirs: set[str] = set()
    while dir_queue:
        d_hash, d_size = dir_queue.pop(0)
        if d_hash in visited_dirs:
            record(d_hash, d_size)
            continue
        visited_dirs.add(d_hash)
        path, inline = _verify_cas_object(
            cache_dir, d_hash, d_size, verify_hash=verify_hashes, fallback_dir=fallback_dir
        )
        data = path.read_bytes() if path is not None else (inline or b"")
        if path is not None:
            record(d_hash, d_size)
        file_digests, subdir_digests = parse_directory_proto(data)
        leaf_queue.extend(file_digests)
        dir_queue.extend(subdir_digests)

    for b_hash, b_size in leaf_queue:
        if b_hash in objects:
            record(b_hash, b_size)
            continue
        path, _ = _verify_cas_object(
            cache_dir, b_hash, b_size, verify_hash=verify_hashes, fallback_dir=fallback_dir
        )
        if path is not None:
            record(b_hash, b_size)

    return objects


def create_bundle(
    cache_dir: Path,
    cache_key: str,
    output_dir: Path,
    element_name: str = "",
) -> tuple[Path, Path, dict[str, Any]]:
    """Create ``<cache_key>.tar.zst`` and ``<cache_key>.config.json`` in ``output_dir``."""
    require_key(cache_key)
    ref_path = find_artifact_ref(cache_dir, cache_key)
    if ref_path is None:
        raise BundleError(f"artifact ref for {cache_key} not found in {cache_dir}")
    ref_bytes = ref_path.read_bytes()
    ref_rel = ref_path.relative_to(cache_dir).as_posix()
    objects = collect_reachable_objects(cache_dir, ref_bytes, cache_key, verify_hashes=True)

    output_dir.mkdir(parents=True, exist_ok=True)
    tar_path = output_dir / f"{cache_key}.tar.zst"
    config_path = output_dir / f"{cache_key}.config.json"

    with open(tar_path, "wb") as out_file:
        zstd = subprocess.Popen(["zstd", "-T0", "-c"], stdin=subprocess.PIPE, stdout=out_file)
        try:
            with tarfile.open(fileobj=zstd.stdin, mode="w|") as archive:
                members = [ref_path, *(cache_dir / cas_object_rel(d) for d in sorted(objects))]
                for src in members:
                    rel = "./" + src.relative_to(cache_dir).as_posix()
                    st = src.stat()
                    info = tarfile.TarInfo(rel)
                    info.size = st.st_size
                    info.mode = st.st_mode & 0o777
                    info.mtime = int(st.st_mtime)
                    with open(src, "rb") as handle:
                        archive.addfile(info, handle)
        finally:
            if zstd.stdin:
                with contextlib.suppress(OSError):
                    zstd.stdin.close()
        rc = zstd.wait()
        if rc != 0:
            tar_path.unlink(missing_ok=True)
            raise ElementCacheError(f"zstd compression failed (exit {rc})")

    meta: dict[str, Any] = {
        "schema": BUNDLE_SCHEMA,
        "element": element_name,
        "cache_key": cache_key,
        "ref_path": ref_rel,
        "ref_digest": f"sha256:{_sha256_bytes(ref_bytes)}",
        "ref_size": len(ref_bytes),
        "objects": [{"digest": d, "size": s} for d, s in sorted(objects.items())],
    }
    config_path.write_text(json.dumps(meta, sort_keys=True, separators=(",", ":")) + "\n")
    return tar_path, config_path, meta


# ── Registry transport & restore ───────────────────────────────────────


def _token_for(registry: str, name: str, token_source=None) -> str:
    if token_source is not None:
        return token_source()
    try:
        return cas_transport.pull_token(registry, name, cas_transport.stored_auth(registry))
    except urllib.error.HTTPError as err:
        raise TransportError(f"auth failed for {registry}/{name}: HTTP {err.code}") from err
    except (OSError, http.client.HTTPException, ValueError, KeyError) as err:
        raise TransportError(f"token request failed for {registry}/{name}: {err}") from err


def fetch_manifest(
    reference: str,
    token_source=None,
    opener=None,
) -> dict[str, Any] | None:
    """Fetch OCI manifest for ``reference``; return None on 404 (miss)."""
    registry, name, tag = cas_transport.split_ref(reference)
    opener = opener or urllib.request.urlopen
    url = f"{cas_transport.registry_url(registry)}/v2/{name}/manifests/{tag}"
    for attempt in range(2):
        token = _token_for(registry, name, token_source)
        request = urllib.request.Request(url)
        request.add_header("Authorization", f"Bearer {token}")
        request.add_header("Accept", MANIFEST_ACCEPT)
        try:
            with opener(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            if err.code == 401 and attempt == 0:
                continue
            if err.code in (401, 403):
                raise TransportError(f"auth error fetching {reference}: HTTP {err.code}") from err
            raise TransportError(f"pull error fetching {reference}: HTTP {err.code}") from err
        except (OSError, http.client.HTTPException, ValueError) as err:
            raise TransportError(f"pull error fetching {reference}: {err}") from err
    raise TransportError(f"auth error fetching {reference}: HTTP 401")


def _fast_fail_opener(base_opener=None):
    base = base_opener or urllib.request.urlopen
    auth_failures = 0

    def open_req(request, timeout=120):
        nonlocal auth_failures
        try:
            return base(request, timeout=timeout)
        except urllib.error.HTTPError as err:
            if err.code == 403:
                raise TransportError(f"auth error pulling blob: HTTP {err.code}") from err
            if err.code == 401:
                auth_failures += 1
                if auth_failures > 1:
                    raise TransportError("auth error pulling blob: HTTP 401") from err
            raise

    return open_req


def _download_blob_bytes(
    reference: str,
    digest: str,
    size: int,
    token_source=None,
    opener=None,
    pause=time.sleep,
) -> bytes:
    buf = io.BytesIO()
    registry, name, _ = cas_transport.split_ref(reference)
    ts = token_source or (lambda: _token_for(registry, name))
    try:
        found = "sha256:" + cas_transport.stream_blob(
            reference,
            digest,
            size,
            buf,
            token_source=ts,
            opener=_fast_fail_opener(opener),
            pause=pause,
        ).hexdigest()
    except SystemExit as err:
        raise TransportError(f"pull failed for {reference} ({digest}): {err}") from err
    if len(buf.getvalue()) != size:
        raise BundleError(f"blob {digest} size mismatch: got {len(buf.getvalue())}, expected {size}")
    if found != digest:
        raise BundleError(f"blob {digest} hash mismatch: got {found}")
    return buf.getvalue()


def _validate_bundle_config(
    meta: dict[str, Any],
    expected_key: str,
    expected_element: str | None,
) -> None:
    if not isinstance(meta, dict) or meta.get("schema") != BUNDLE_SCHEMA:
        raise BundleError("unsupported element bundle schema")
    if meta.get("cache_key") != expected_key:
        raise BundleError(
            f"bundle cache_key mismatch: expected {expected_key}, got {meta.get('cache_key')!r}"
        )
    if expected_element and meta.get("element") and meta["element"] != expected_element:
        raise BundleError(
            f"bundle element mismatch: expected {expected_element}, got {meta['element']!r}"
        )
    ref_path = str(meta.get("ref_path", ""))
    pure = Path(ref_path)
    if (
        not ref_path.startswith("artifacts/refs/")
        or pure.is_absolute()
        or ".." in pure.parts
        or pure.name != expected_key
    ):
        raise BundleError(f"unsafe or invalid bundle ref_path: {ref_path!r}")
    ref_size = meta.get("ref_size")
    if not isinstance(ref_size, int) or ref_size <= 0:
        raise EmptyBundleError("bundle config reports empty artifact ref")
    if not SHA256_DIGEST.fullmatch(str(meta.get("ref_digest", ""))):
        raise BundleError(f"invalid bundle ref_digest: {meta.get('ref_digest')!r}")
    objects = meta.get("objects")
    if not isinstance(objects, list):
        raise BundleError("bundle config objects must be a list")
    for item in objects:
        if not isinstance(item, dict):
            raise BundleError("malformed object entry in bundle config")
        require_key(str(item.get("digest", "")))
        if not isinstance(item.get("size"), int) or item["size"] < 0:
            raise BundleError("invalid object size in bundle config")


def _extract_to_stage(
    reference: str,
    layer_digest: str,
    layer_size: int,
    stage_dir: Path,
    token_source=None,
    opener=None,
    pause=time.sleep,
) -> None:
    registry, name, _ = cas_transport.split_ref(reference)
    ts = token_source or (lambda: _token_for(registry, name))
    unzstd = subprocess.Popen(["zstd", "-d", "-c", "-T0"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    untar = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("cas_untar.py")), str(stage_dir)],
        stdin=unzstd.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if unzstd.stdout:
        unzstd.stdout.close()
    found = None
    stream_err: Exception | None = None
    try:
        found = (
            "sha256:"
            + cas_transport.stream_blob(
                reference,
                layer_digest,
                layer_size,
                unzstd.stdin,
                token_source=ts,
                opener=_fast_fail_opener(opener),
                pause=pause,
            ).hexdigest()
        )
    except (SystemExit, TransportError) as err:
        stream_err = err
    finally:
        if unzstd.stdin:
            with contextlib.suppress(OSError):
                unzstd.stdin.close()
    untar_out, untar_err = untar.communicate()
    unzstd_rc = unzstd.wait()
    if stream_err is not None:
        if isinstance(stream_err, TransportError):
            raise stream_err
        raise TransportError(f"pull failed for {reference}: {stream_err}") from stream_err
    if found != layer_digest:
        raise BundleError(f"layer stream is {found}, manifest says {layer_digest}")
    if untar.returncode != 0 or unzstd_rc != 0:
        raise BundleError(f"extraction failed (untar={untar.returncode}, zstd={unzstd_rc}): {untar_err}")
    summary = _CAS_UNTAR_SUMMARY.search(untar_out)
    if summary and int(summary.group(2)) > 0:
        raise BundleError(f"cas_untar dropped {summary.group(2)} damaged CAS object(s)")


def _commit_staged_bundle(stage_dir: Path, cache_dir: Path, ref_rel: str) -> None:
    src_cas = stage_dir / "cas" / "objects"
    if src_cas.is_dir():
        for prefix in os.scandir(src_cas):
            if not prefix.is_dir(follow_symlinks=False):
                continue
            dst_prefix = cache_dir / "cas" / "objects" / prefix.name
            dst_prefix.mkdir(parents=True, exist_ok=True)
            for entry in os.scandir(prefix.path):
                dst_obj = dst_prefix / entry.name
                if dst_obj.exists() and dst_obj.stat().st_size == entry.stat().st_size:
                    continue
                os.replace(entry.path, dst_obj)
    src_ref = stage_dir / ref_rel
    dst_ref = cache_dir / ref_rel
    dst_ref.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src_ref, dst_ref)


def restore_bundle(
    reference: str,
    cache_dir: Path,
    expected_key: str,
    expected_element: str | None = None,
    token_source=None,
    opener=None,
    pause=time.sleep,
) -> bool:
    """Restore an element bundle from ``reference`` into ``cache_dir``.

    Returns True on verified hit, False on missing manifest (miss).
    Raises ``EmptyBundleError`` if a pulled bundle has an empty payload,
    ``BundleError`` if verification fails (damaged blob / size / hash / key),
    and ``TransportError`` on auth or transient pull errors.
    """
    require_key(expected_key)
    manifest = fetch_manifest(reference, token_source=token_source, opener=opener)
    if manifest is None:
        return False

    layers = manifest.get("layers")
    if not isinstance(layers, list) or not layers:
        raise EmptyBundleError(f"manifest at {reference} has no layers")
    cas_layers = [layer for layer in layers if layer.get("mediaType") == BUNDLE_LAYER_MEDIA_TYPE]
    if not cas_layers:
        raise BundleError(f"manifest at {reference} has no {BUNDLE_LAYER_MEDIA_TYPE} layer")
    layer = cas_layers[0]
    layer_digest = str(layer.get("digest", ""))
    layer_size = int(layer.get("size", 0))
    if not SHA256_DIGEST.fullmatch(layer_digest):
        raise BundleError(f"invalid layer digest in manifest: {layer_digest!r}")
    if layer_size <= 0:
        raise EmptyBundleError(f"pulled bundle {reference} has empty layer ({layer_size} bytes)")

    meta: dict[str, Any] | None = None
    config_desc = manifest.get("config")
    if isinstance(config_desc, dict) and config_desc.get("mediaType") == BUNDLE_CONFIG_MEDIA_TYPE:
        cfg_digest = str(config_desc.get("digest", ""))
        cfg_size = int(config_desc.get("size", 0))
        if not SHA256_DIGEST.fullmatch(cfg_digest) or cfg_size <= 0:
            raise BundleError(f"invalid config descriptor in {reference}")
        cfg_bytes = _download_blob_bytes(
            reference, cfg_digest, cfg_size, token_source=token_source, opener=opener, pause=pause
        )
        try:
            meta = json.loads(cfg_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as err:
            raise BundleError(f"invalid JSON in bundle config: {err}") from err
        _validate_bundle_config(meta, expected_key, expected_element)

    cache_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".element-restore-", dir=cache_dir))
    try:
        _extract_to_stage(
            reference,
            layer_digest,
            layer_size,
            stage_dir,
            token_source=token_source,
            opener=opener,
            pause=pause,
        )
        ref_path = find_artifact_ref(stage_dir, expected_key)
        if ref_path is None:
            raise EmptyBundleError(f"pulled bundle {reference} contains no artifact ref for {expected_key}")
        ref_bytes = ref_path.read_bytes()
        if not ref_bytes:
            raise EmptyBundleError(f"pulled bundle {reference} has an empty artifact ref")
        ref_rel = ref_path.relative_to(stage_dir).as_posix()
        if meta is not None:
            if ref_rel != meta["ref_path"]:
                raise BundleError(f"ref path mismatch: expected {meta['ref_path']}, got {ref_rel}")
            if len(ref_bytes) != meta["ref_size"]:
                raise BundleError(
                    f"ref size mismatch: expected {meta['ref_size']}, got {len(ref_bytes)}"
                )
            if f"sha256:{_sha256_bytes(ref_bytes)}" != meta["ref_digest"]:
                raise BundleError("ref digest mismatch against bundle config")

        reachable = collect_reachable_objects(
            stage_dir, ref_bytes, expected_key, verify_hashes=True, fallback_dir=cache_dir
        )
        if meta is not None:
            for item in meta["objects"]:
                d = item["digest"]
                s = item["size"]
                if d in reachable and reachable[d] != s:
                    raise BundleError(f"object {d} size mismatch: expected {s}, got {reachable[d]}")
                _verify_cas_object(stage_dir, d, s, verify_hash=True, fallback_dir=cache_dir)

        _commit_staged_bundle(stage_dir, cache_dir, ref_rel)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
    return True


def push_bundle(
    reference: str,
    tar_path: Path,
    config_path: Path,
    retry_delay: float = 10.0,
) -> None:
    """Push config and layer blobs first, manifest last via ``oras push``."""
    if tar_path.parent != config_path.parent:
        raise ValueError("tar_path and config_path must reside in the same directory")
    command = [
        "oras",
        "push",
        reference,
        "--config",
        f"{config_path.name}:{BUNDLE_CONFIG_MEDIA_TYPE}",
        f"{tar_path.name}:{BUNDLE_LAYER_MEDIA_TYPE}",
    ]
    last_rc = 1
    for attempt in range(1, cas_transport.PUSH_ATTEMPTS + 1):
        result = subprocess.run(command, cwd=tar_path.parent, capture_output=True, text=True, check=False)
        if result.returncode == 0:
            return
        last_rc = result.returncode
        if attempt < cas_transport.PUSH_ATTEMPTS:
            print(
                f"element_cache: push attempt {attempt} for {reference} failed (exit {last_rc}); "
                f"retrying in {attempt * retry_delay}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(attempt * retry_delay)
    raise TransportError(
        f"push to {reference} failed after {cas_transport.PUSH_ATTEMPTS} attempts (exit {last_rc})"
    )


# ── Planning stage skip helper ─────────────────────────────────────────


def cached_stages(
    repository: str,
    matrix_data: dict[str, Any],
    elements: list[graph_plan.Element],
    check_fn=None,
    workers: int = DEFAULT_PULL_WORKERS,
) -> dict[str, Any]:
    """Compute cached stages when every element in a stage is in GHCR ``bst-cache``."""
    check_fn = check_fn or (lambda r: fetch_manifest(r) is not None)
    key_of = {e.name: e.key for e in elements if e.key}
    early = matrix_data.get("early", [])
    matrix = matrix_data.get("matrix", {})
    core_names = (matrix_data.get("core") or "").split()

    needed_names: set[str] = set(core_names)
    for val in matrix.values():
        needed_names.update(val.split())

    keys_to_check = {key_of[n] for n in needed_names if n in key_of and ELEMENT_KEY.fullmatch(key_of[n])}
    present: dict[str, bool] = {}

    def probe(k: str) -> tuple[str, bool]:
        ref = element_ref(repository, k)
        try:
            return k, bool(check_fn(ref))
        except ElementCacheError:
            return k, False

    if keys_to_check:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for k, ok in pool.map(probe, sorted(keys_to_check)):
                present[k] = ok

    def all_present(names: list[str]) -> bool:
        return bool(names) and all(
            n in key_of and present.get(key_of[n], False) for n in names
        )

    todo = [chunk for chunk, targets in matrix.items() if not all_present(targets.split())]
    core_cached = bool(core_names) and all_present(core_names)
    return {
        "early_keys": [c for c in todo if c in early],
        "late_keys": [c for c in todo if c not in early],
        "core_cached": core_cached,
        "core_tag": "latest",
    }


# ── BuildStream invocation & log parsing ───────────────────────────────


def _bst2_prefix(bst2_image: str, workspace: Path, cache_dir: Path) -> list[str]:
    return [
        "podman",
        "run",
        "--rm",
        "--privileged",
        "--device",
        "/dev/fuse",
        "--security-opt",
        "apparmor=unconfined",
        "--cap-add",
        "SYS_ADMIN",
        "-v",
        f"{workspace}:/src:rw",
        "-v",
        f"{cache_dir}:/root/.cache/buildstream:rw",
        "-w",
        "/src",
        bst2_image,
    ]


def run_bst_show(
    targets: list[str],
    bst2_image: str,
    workspace: Path,
    cache_dir: Path,
    arch: str | None = None,
) -> str:
    arch_opt = ["-o", "arch", arch] if arch else []
    cmd = [
        *_bst2_prefix(bst2_image, workspace, cache_dir),
        "bst",
        "--no-interactive",
        *arch_opt,
        "show",
        "--deps",
        "all",
        "--order",
        "stage",
        "--format",
        graph_plan.SHOW_FORMAT,
        *targets,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return result.stdout


def query_upstream_availability(
    targets: list[str],
    bst2_image: str,
    workspace: Path,
    cache_dir: Path,
    config_path: str = "/src/buildstream-ci.conf",
    arch: str | None = None,
) -> set[str]:
    """Return element names reported as ``available`` or ``cached`` by remotes."""
    host_config = workspace / config_path.removeprefix("/src/")
    if not host_config.is_file():
        return set()
    arch_opt = ["-o", "arch", arch] if arch else []
    cmd = [
        *_bst2_prefix(bst2_image, workspace, cache_dir),
        "python3",
        "/src/.bst-ci/scripts/bst_parallel_query.py",
        "--no-interactive",
        "--config",
        config_path,
        *arch_opt,
        "artifact",
        "show",
        "--deps",
        "all",
        *targets,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        cas_transport.warn("bst artifact show failed; continuing without remote availability cache")
        return set()
    avail = graph_plan.read_availability(result.stdout)
    return {name for name, ok in avail.items() if ok}


def parse_bst_startup_seconds(log_text: str) -> float | None:
    """Return elapsed seconds from bst session start to first element activity."""
    for line in log_text.splitlines():
        m = _LOG_ACTIVITY.match(line)
        if m and m.group("action") == "START":
            h, mins, secs = (int(x) for x in m.group("elapsed").split(":"))
            return float(h * 3600 + mins * 60 + secs)
    return None


# ── Dependency restore & Sidecar driver loop ───────────────────────────


def restore_deps(
    repository: str,
    cache_dir: Path,
    elements: list[graph_plan.Element],
    upstream_available: set[str] | None = None,
    workers: int = DEFAULT_PULL_WORKERS,
    restore_fn=None,
) -> dict[str, Any]:
    """Pull every available per-element bundle for uncached non-upstream elements."""
    upstream = upstream_available or set()
    restore_fn = restore_fn or restore_bundle
    candidates: list[graph_plan.Element] = []
    seen_keys: set[str] = set()
    for elem in elements:
        if elem.cached or elem.name in upstream:
            continue
        if not elem.key or not ELEMENT_KEY.fullmatch(elem.key):
            continue
        if elem.key in seen_keys:
            continue
        if find_artifact_ref(cache_dir, elem.key) is not None:
            continue
        seen_keys.add(elem.key)
        candidates.append(elem)

    pulled: list[str] = []
    misses: list[str] = []
    errors: list[dict[str, str]] = []

    def pull_one(elem: graph_plan.Element) -> tuple[str, str, str | None]:
        ref = element_ref(repository, elem.key)
        try:
            hit = restore_fn(ref, cache_dir, elem.key, expected_element=elem.name)
            return elem.name, ("hit" if hit else "miss"), None
        except EmptyBundleError:
            raise
        except ElementCacheError as err:
            return elem.name, "error", str(err)

    if candidates:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, len(candidates)))) as pool:
            futures = [pool.submit(pull_one, elem) for elem in candidates]
            for fut in concurrent.futures.as_completed(futures):
                name, status, msg = fut.result()
                if status == "hit":
                    pulled.append(name)
                elif status == "miss":
                    misses.append(name)
                else:
                    cas_transport.warn(f"pull failed for {name}: {msg} — falling back to building")
                    errors.append({"element": name, "error": msg or "pull failed"})

    return {
        "checked": len(candidates),
        "pulled": sorted(pulled),
        "misses": sorted(misses),
        "errors": errors,
    }


def _compute_ready_set(
    remaining_owned: list[str],
    by_name: dict[str, graph_plan.Element],
    satisfied: set[str],
    pull_errored: set[str],
) -> list[str]:
    """Largest set of owned elements whose dependencies are locally satisfied."""
    ready = []
    for name in remaining_owned:
        elem = by_name[name]
        if all(
            dep not in by_name or dep in satisfied
            for dep in elem.deps
        ):
            ready.append(name)
    if ready:
        return ready

    # Fallback: if no element has all deps locally satisfied (for example, an
    # unowned dependency missed GHCR or failed to pull), unblock the earliest
    # elements whose missing deps are not other remaining owned elements.
    remaining_set = set(remaining_owned)
    fallback = []
    for name in remaining_owned:
        elem = by_name[name]
        if all(
            dep not in remaining_set or dep in satisfied or dep in pull_errored
            for dep in elem.deps
        ):
            fallback.append(name)
    return fallback or remaining_owned[:1]


def _default_bst_build(
    batch_targets: list[str],
    bst2_image: str,
    workspace: Path,
    cache_dir: Path,
    config_path: str,
    arch: str | None,
    batch_log: Path,
    timeout_seconds: float | None,
) -> subprocess.Popen:
    arch_opt = ["-o", "arch", arch] if arch else []
    host_config = workspace / config_path.removeprefix("/src/")
    config_opt = ["--config", config_path] if host_config.is_file() else []
    rel_log = "/src/" + batch_log.relative_to(workspace).as_posix()
    cmd = [
        *_bst2_prefix(bst2_image, workspace, cache_dir),
        "bst",
        "--no-interactive",
        "--on-error",
        "quit",
        *config_opt,
        *arch_opt,
        "--log-file",
        rel_log,
        "build",
        *batch_targets,
    ]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _write_verdict(
    report: dict[str, Any],
    summary_file: Path | None,
) -> None:
    lines = [
        "### Element cache summary",
        "",
        f"- **Mode**: {'read-write (trusted ref)' if report['trusted_ref'] else 'read-only (untrusted ref)'}",
        f"- **Batches**: {len(report['batches'])} "
        f"(avg bst startup {report['bst_startup_avg_seconds']:.1f}s, "
        f"total {report['bst_startup_total_seconds']:.1f}s)",
        f"- **Pulled**: {len(report['pulled'])} | **Pushed**: {len(report['pushed'])} | "
        f"**Skipped pushes**: {len(report['skipped_pushes'])}",
    ]
    if report["trusted_ref"] and report["skipped_pushes"]:
        lines.append("")
        lines.append("#### Run verdict warning: skipped pushes on trusted ref")
        lines.append("")
        for item in report["skipped_pushes"]:
            lines.append(f"- `{item['element']}` (`{item['key'][:12]}`): {item['reason']}")
    text = "\n".join(lines) + "\n"
    if summary_file is not None:
        summary_file.parent.mkdir(parents=True, exist_ok=True)
        with open(summary_file, "a") as handle:
            handle.write(text)


def run_driver(
    repository: str,
    cache_dir: Path,
    targets: list[str],
    elements: list[graph_plan.Element],
    upstream_available: set[str] | None = None,
    trusted_ref: bool = False,
    budget_minutes: int | None = None,
    soft_budget: bool = False,
    bst2_image: str = "",
    workspace: Path | None = None,
    config_path: str = "/src/buildstream-ci.conf",
    arch: str | None = None,
    log_file: Path | None = None,
    report_file: Path | None = None,
    summary_file: Path | None = None,
    github_output: Path | None = None,
    watch_interval: float = DEFAULT_WATCH_INTERVAL,
    pull_workers: int = DEFAULT_PULL_WORKERS,
    restore_fn=None,
    manifest_fn=None,
    push_fn=None,
    build_launcher=None,
    stop_builders_fn=None,
    push_retry_delay: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    """Run the sidecar pull -> build-ready -> immediate-push driver loop."""
    workspace = workspace or Path.cwd()
    restore_fn = restore_fn or restore_bundle
    manifest_fn = manifest_fn or fetch_manifest
    push_fn = push_fn or (lambda r, t, c: push_bundle(r, t, c, retry_delay=push_retry_delay))
    build_launcher = build_launcher or _default_bst_build
    stop_builders_fn = stop_builders_fn or (
        lambda: cas_transport.stop_builders(bst2_image, str(workspace)) if bst2_image else None
    )

    upstream = set(upstream_available or set())
    by_name = {e.name: e for e in elements}
    key_to_names: dict[str, list[str]] = {}
    for e in elements:
        if e.key:
            key_to_names.setdefault(e.key, []).append(e.name)

    dedup_targets = list(dict.fromkeys(t for t in targets if t in by_name))
    remaining_owned = list(dedup_targets)

    pulled: set[str] = set()
    pushed: set[str] = set()
    pushed_keys: set[str] = set()
    failed_keys: set[str] = set()
    pull_errored: set[str] = set()
    pull_errored_keys: set[str] = set()
    ghcr_leaf_done: set[str] = set()
    skipped_pushes: list[dict[str, str]] = []
    batches: list[dict[str, Any]] = []

    started_at = time.monotonic()
    deadline = started_at + budget_minutes * 60 if budget_minutes else None
    timed_out = False
    final_rc = 0

    def locally_cached_names() -> set[str]:
        cached = {e.name for e in elements if e.cached}
        for e in elements:
            if e.name not in cached and e.key and find_artifact_ref(cache_dir, e.key) is not None:
                cached.add(e.name)
        return cached

    # Track keys already in local CAS before the driver runs, so we do not
    # re-push pre-cached artifacts.
    initial_keys = {
        e.key for e in elements if e.key and (e.cached or find_artifact_ref(cache_dir, e.key) is not None)
    }
    handled_keys: set[str] = set(initial_keys)
    push_lock = threading.Lock()

    def scan_and_push_new(final: bool = False) -> None:
        refs_root = cache_dir / "artifacts" / "refs"
        if not refs_root.is_dir():
            return
        found_refs: list[tuple[str, Path]] = []
        for top, _, files in os.walk(refs_root):
            for fname in sorted(files):
                if ELEMENT_KEY.fullmatch(fname) and fname not in handled_keys:
                    found_refs.append((fname, Path(top, fname)))
        for key, ref_file in found_refs:
            names = key_to_names.get(key, [])
            elem_name = names[0] if names else key
            if names and all(n in upstream for n in names):
                with push_lock:
                    handled_keys.add(key)
                continue
            try:
                ref_bytes = ref_file.read_bytes()
                parsed = parse_artifact_proto(ref_bytes)
            except (OSError, BundleError):
                continue
            if not parsed.build_success:
                with push_lock:
                    handled_keys.add(key)
                    failed_keys.add(key)
                continue

            if not trusted_ref:
                with push_lock:
                    handled_keys.add(key)
                continue

            with tempfile.TemporaryDirectory(prefix="ec-push-") as tmp:
                tmp_dir = Path(tmp)
                try:
                    tar_path, cfg_path, _ = create_bundle(
                        cache_dir, key, tmp_dir, element_name=elem_name
                    )
                except (ElementCacheError, OSError, subprocess.SubprocessError) as err:
                    if not final:
                        continue
                    with push_lock:
                        handled_keys.add(key)
                    msg = f"skipped push for {elem_name} ({key[:12]}): {err}"
                    cas_transport.warn(msg)
                    skipped_pushes.append({"element": elem_name, "key": key, "reason": str(err)})
                    continue

                with push_lock:
                    if key in handled_keys:
                        continue
                    handled_keys.add(key)

                try:
                    ref = element_ref(repository, key)
                    push_fn(ref, tar_path, cfg_path)
                    pushed_keys.add(key)
                    pushed.add(elem_name)
                except (ElementCacheError, OSError, subprocess.SubprocessError) as err:
                    msg = f"skipped push for {elem_name} ({key[:12]}): {err}"
                    cas_transport.warn(msg)
                    skipped_pushes.append({"element": elem_name, "key": key, "reason": str(err)})

    batch_num = 0
    while remaining_owned:
        local = locally_cached_names()
        remaining_owned = [n for n in remaining_owned if n not in local and n not in ghcr_leaf_done]
        if not remaining_owned:
            break

        # Step 2: Pull available dependency bundles (and check owned leaves on GHCR).
        needed_closure: set[str] = set()
        stack = list(remaining_owned)
        while stack:
            cur = stack.pop()
            if cur in needed_closure or cur not in by_name:
                continue
            needed_closure.add(cur)
            stack.extend(by_name[cur].deps)

        dep_names = needed_closure - set(remaining_owned)
        pull_candidates = [
            by_name[n]
            for n in sorted(needed_closure)
            if n in by_name
            and n not in local
            and n not in upstream
            and by_name[n].key
            and ELEMENT_KEY.fullmatch(by_name[n].key)
            and by_name[n].key not in pull_errored_keys
            and (n in dep_names or any(n in by_name[o].deps for o in remaining_owned if o in by_name))
        ]
        # Pull dependencies (or elements needed by remaining owned elements).
        if pull_candidates:
            res = restore_deps(
                repository,
                cache_dir,
                pull_candidates,
                upstream_available=upstream,
                workers=pull_workers,
                restore_fn=restore_fn,
            )
            for name in res["pulled"]:
                pulled.add(name)
                k = by_name[name].key
                if k:
                    handled_keys.add(k)
            for err_item in res["errors"]:
                name = err_item["element"]
                pull_errored.add(name)
                if name in by_name and by_name[name].key:
                    pull_errored_keys.add(by_name[name].key)

        # Check remaining owned leaves that are not needed by another owned element.
        local = locally_cached_names()
        leaf_check = [
            by_name[n]
            for n in remaining_owned
            if n not in local
            and n not in upstream
            and n not in pull_errored
            and by_name[n].key
            and ELEMENT_KEY.fullmatch(by_name[n].key)
        ]
        if leaf_check:
            def _probe(elem: graph_plan.Element) -> tuple[str, bool]:
                try:
                    return elem.name, manifest_fn(element_ref(repository, elem.key)) is not None
                except ElementCacheError as err:
                    cas_transport.warn(f"manifest check failed for {elem.name}: {err}")
                    return elem.name, False

            workers = max(1, min(pull_workers, len(leaf_check)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for name, present in pool.map(_probe, leaf_check):
                    if present:
                        ghcr_leaf_done.add(name)

        local = locally_cached_names()
        remaining_owned = [n for n in remaining_owned if n not in local and n not in ghcr_leaf_done]
        if not remaining_owned:
            break

        # Step 3: Compute largest ready set.
        satisfied = local | upstream | ghcr_leaf_done
        ready = _compute_ready_set(remaining_owned, by_name, satisfied, pull_errored)

        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            break

        batch_num += 1
        batch_start = time.monotonic()
        batch_log_dir = (log_file.parent if log_file else workspace / "logs")
        batch_log_dir.mkdir(parents=True, exist_ok=True)
        batch_log = batch_log_dir / f".element-cache-batch{batch_num}.log"
        remaining_budget = (deadline - time.monotonic()) if deadline is not None else None

        proc = build_launcher(
            ready,
            bst2_image,
            workspace,
            cache_dir,
            config_path,
            arch,
            batch_log,
            remaining_budget,
        )

        # Step 4: Watch artifacts/refs and push newly built bundles immediately.
        stop_watch = threading.Event()

        def _watcher() -> None:
            while not stop_watch.is_set():
                scan_and_push_new()
                stop_watch.wait(watch_interval)

        watcher = threading.Thread(target=_watcher, daemon=True)
        watcher.start()

        stdout_lines: list[str] = []

        def _drain_stdout() -> None:
            if proc.stdout is None:
                return
            for line in proc.stdout:
                stdout_lines.append(line)
                sys.stdout.write(line)
                sys.stdout.flush()

        drainer = threading.Thread(target=_drain_stdout, daemon=True)
        drainer.start()

        rc = 0
        try:
            proc.wait(timeout=remaining_budget)
            rc = proc.returncode or 0
        except subprocess.TimeoutExpired:
            timed_out = True
            rc = 124
            proc.terminate()
            try:
                proc.wait(timeout=300)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            with contextlib.suppress(Exception):
                stop_builders_fn()
        finally:
            stop_watch.set()
            watcher.join()
            drainer.join()

        # Final scan after batch finishes so every completed element is pushed.
        scan_and_push_new(final=True)

        batch_log_text = (
            batch_log.read_text(errors="replace") if batch_log.is_file() else "".join(stdout_lines)
        )
        if log_file is not None and batch_log.is_file():
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(log_file, "a") as combined:
                combined.write(batch_log_text)
        batch_log.unlink(missing_ok=True)

        startup = parse_bst_startup_seconds(batch_log_text)
        batches.append(
            {
                "batch": batch_num,
                "targets": ready,
                "duration_seconds": round(time.monotonic() - batch_start, 2),
                "bst_startup_seconds": startup,
                "returncode": rc,
            }
        )

        if timed_out:
            final_rc = 0 if soft_budget else 124
            break
        if rc != 0:
            final_rc = rc
            break

        local = locally_cached_names()
        # Mark built ready targets done (or if build didn't populate ref, stop looping forever).
        progressed = [n for n in ready if n in local]
        if not progressed:
            raise ElementCacheError(f"batch {batch_num} exited 0 but did not cache ready targets: {ready}")
        remaining_owned = [n for n in remaining_owned if n not in local and n not in ghcr_leaf_done]

    startups = [b["bst_startup_seconds"] for b in batches if b["bst_startup_seconds"] is not None]
    report = {
        "repository": repository,
        "trusted_ref": trusted_ref,
        "timed_out": timed_out,
        "batches": batches,
        "bst_startup_total_seconds": round(sum(startups), 2),
        "bst_startup_avg_seconds": round(sum(startups) / len(startups), 2) if startups else 0.0,
        "pulled": sorted(pulled),
        "pushed": sorted(pushed),
        "pushed_keys": sorted(pushed_keys),
        "skipped_pushes": skipped_pushes,
    }

    if report_file is not None:
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(json.dumps(report, indent=2) + "\n")

    _write_verdict(report, summary_file)

    if github_output is not None and timed_out:
        with open(github_output, "a") as out:
            out.write("timed_out=true\n")

    return final_rc, report


# ── CLI ────────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ref")
    p.add_argument("repository")
    p.add_argument("cache_key")

    p = sub.add_parser("create")
    p.add_argument("cache_dir", type=Path)
    p.add_argument("cache_key")
    p.add_argument("output_dir", type=Path)
    p.add_argument("--element", default="")

    p = sub.add_parser("restore")
    p.add_argument("ref")
    p.add_argument("cache_dir", type=Path)
    p.add_argument("cache_key")
    p.add_argument("--element", default=None)

    p = sub.add_parser("push")
    p.add_argument("ref")
    p.add_argument("tar_file", type=Path)
    p.add_argument("config_file", type=Path)

    p = sub.add_parser("cached-stages")
    p.add_argument("repository")
    p.add_argument("matrix_json", type=Path)
    p.add_argument("plan_show", type=Path)
    p.add_argument("--workers", type=int, default=DEFAULT_PULL_WORKERS)

    p = sub.add_parser("restore-deps")
    p.add_argument("repository")
    p.add_argument("cache_dir", type=Path)
    p.add_argument("targets", nargs="+")
    p.add_argument("--bst2-image", required=True)
    p.add_argument("--workspace", type=Path, default=Path.cwd())
    p.add_argument("--config", default="/src/buildstream-ci.conf")
    p.add_argument("--arch", default=None)
    p.add_argument("--availability-file", type=Path, default=None)
    p.add_argument("--workers", type=int, default=DEFAULT_PULL_WORKERS)

    p = sub.add_parser("driver")
    p.add_argument("repository")
    p.add_argument("cache_dir", type=Path)
    p.add_argument("targets", nargs="+")
    p.add_argument("--bst2-image", required=True)
    p.add_argument("--workspace", type=Path, default=Path.cwd())
    p.add_argument("--config", default="/src/buildstream-ci.conf")
    p.add_argument("--arch", default=None)
    p.add_argument("--availability-file", type=Path, default=None)
    p.add_argument("--budget-minutes", type=int, default=None)
    p.add_argument("--soft-budget", action="store_true")
    p.add_argument("--push", dest="trusted_ref", action="store_true")
    p.add_argument("--read-only", dest="trusted_ref", action="store_false")
    p.set_defaults(trusted_ref=None)
    p.add_argument("--log-file", type=Path, default=None)
    p.add_argument("--report-file", type=Path, default=None)
    p.add_argument("--workers", type=int, default=DEFAULT_PULL_WORKERS)
    p.add_argument("--watch-interval", type=float, default=DEFAULT_WATCH_INTERVAL)

    return parser


def _load_upstream_availability(args: argparse.Namespace) -> set[str]:
    if args.availability_file and args.availability_file.is_file():
        avail = graph_plan.read_availability(args.availability_file.read_text())
        return {n for n, ok in avail.items() if ok}
    return query_upstream_availability(
        args.targets,
        args.bst2_image,
        args.workspace,
        args.cache_dir,
        config_path=args.config,
        arch=args.arch or None,
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "ref":
        print(element_ref(args.repository, args.cache_key))
        return 0

    if args.command == "create":
        tar_path, cfg_path, _ = create_bundle(args.cache_dir, args.cache_key, args.output_dir, args.element)
        print(json.dumps({"tar": str(tar_path), "config": str(cfg_path)}))
        return 0

    if args.command == "restore":
        hit = restore_bundle(args.ref, args.cache_dir, args.cache_key, expected_element=args.element)
        return 0 if hit else 1

    if args.command == "push":
        delay = float(os.environ.get("CAS_PUSH_RETRY_DELAY", "10"))
        push_bundle(args.ref, args.tar_file, args.config_file, retry_delay=delay)
        return 0

    if args.command == "cached-stages":
        matrix_data = json.loads(args.matrix_json.read_text())
        elements = graph_plan.parse_show(args.plan_show.read_text()) if args.plan_show.is_file() else []
        result = cached_stages(args.repository, matrix_data, elements, workers=args.workers)
        for key in ("early_keys", "late_keys", "core_cached", "core_tag"):
            val = json.dumps(result[key]) if isinstance(result[key], (list, bool)) else result[key]
            print(f"{key}={val}")
        return 0

    if args.command == "restore-deps":
        raw = run_bst_show(args.targets, args.bst2_image, args.workspace, args.cache_dir, args.arch or None)
        elements = graph_plan.parse_show(raw)
        upstream = _load_upstream_availability(args)
        res = restore_deps(
            args.repository,
            args.cache_dir,
            elements,
            upstream_available=upstream,
            workers=args.workers,
        )
        print(json.dumps(res))
        return 0

    if args.command == "driver":
        trusted = args.trusted_ref
        if trusted is None:
            trusted = is_trusted_ref(
                os.environ.get("GITHUB_EVENT_NAME", ""),
                os.environ.get("GITHUB_REF", ""),
                os.environ.get("GITHUB_DEFAULT_BRANCH", ""),
            )
        raw = run_bst_show(args.targets, args.bst2_image, args.workspace, args.cache_dir, args.arch or None)
        elements = graph_plan.parse_show(raw)
        upstream = _load_upstream_availability(args)
        summary_env = os.environ.get("GITHUB_STEP_SUMMARY")
        output_env = os.environ.get("GITHUB_OUTPUT")
        rc, _ = run_driver(
            args.repository,
            args.cache_dir,
            args.targets,
            elements,
            upstream_available=upstream,
            trusted_ref=trusted,
            budget_minutes=args.budget_minutes,
            soft_budget=args.soft_budget,
            bst2_image=args.bst2_image,
            workspace=args.workspace,
            config_path=args.config,
            arch=args.arch or None,
            log_file=args.log_file,
            report_file=args.report_file,
            summary_file=Path(summary_env) if summary_env else None,
            github_output=Path(output_env) if output_env else None,
            watch_interval=args.watch_interval,
            pull_workers=args.workers,
            push_retry_delay=float(os.environ.get("CAS_PUSH_RETRY_DELAY", "10")),
        )
        return rc

    return 2


if __name__ == "__main__":
    sys.exit(main())
