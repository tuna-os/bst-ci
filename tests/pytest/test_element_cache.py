"""Offline tests for scripts/element_cache.py and element_cache workflow wiring."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
WORKFLOW = REPO / ".github" / "workflows" / "multirunner-build.yml"

sys.path.insert(0, str(SCRIPTS))
import element_cache  # noqa: E402
import graph_plan  # noqa: E402
import run_metrics  # noqa: E402


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field_bytes(field_num: int, payload: bytes) -> bytes:
    return _varint((field_num << 3) | 2) + _varint(len(payload)) + payload


def _field_varint(field_num: int, value: int) -> bytes:
    return _varint((field_num << 3) | 0) + _varint(value)


def _encode_digest(digest_hash: str, size: int) -> bytes:
    data = _field_bytes(1, digest_hash.encode())
    if size:
        data += _field_varint(2, size)
    return data


def _encode_directory(files: list[tuple[str, str, int]], subdirs: list[tuple[str, str, int]] = ()) -> bytes:
    buf = bytearray()
    for name, digest_hash, size in files:
        node = _field_bytes(1, name.encode()) + _field_bytes(2, _encode_digest(digest_hash, size))
        buf += _field_bytes(1, node)
    for name, digest_hash, size in subdirs:
        node = _field_bytes(1, name.encode()) + _field_bytes(2, _encode_digest(digest_hash, size))
        buf += _field_bytes(2, node)
    return bytes(buf)


def _encode_artifact(
    key: str,
    files_digest: tuple[str, int],
    *,
    build_success: bool = True,
    public_data: tuple[str, int] | None = None,
    logs: list[tuple[str, str, int]] = (),
) -> bytes:
    buf = bytearray()
    buf += _field_varint(1, 1)
    if build_success:
        buf += _field_varint(2, 1)
    buf += _field_bytes(5, key.encode())
    buf += _field_bytes(14, key.encode())
    buf += _field_bytes(8, _encode_digest(*files_digest))
    if public_data is not None:
        buf += _field_bytes(10, _encode_digest(*public_data))
    for log_name, h, sz in logs:
        lf = _field_bytes(1, log_name.encode()) + _field_bytes(2, _encode_digest(h, sz))
        buf += _field_bytes(11, lf)
    return bytes(buf)


def _write_cas_object(cache_dir: Path, content: bytes) -> tuple[str, int]:
    digest = hashlib.sha256(content).hexdigest()
    path = cache_dir / element_cache.cas_object_rel(digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return digest, len(content)


def _populate_element(
    cache_dir: Path,
    project: str,
    elem_rel: str,
    key: str,
    file_payloads: dict[str, bytes],
    *,
    build_success: bool = True,
) -> Path:
    file_nodes = []
    for fname, data in sorted(file_payloads.items()):
        h, sz = _write_cas_object(cache_dir, data)
        file_nodes.append((fname, h, sz))
    dir_bytes = _encode_directory(file_nodes)
    dir_h, dir_sz = _write_cas_object(cache_dir, dir_bytes)
    pub_h, pub_sz = _write_cas_object(cache_dir, b"public: {}\n")
    art_bytes = _encode_artifact(
        key,
        (dir_h, dir_sz),
        build_success=build_success,
        public_data=(pub_h, pub_sz),
    )
    ref_path = cache_dir / "artifacts" / "refs" / project / elem_rel / key
    ref_path.parent.mkdir(parents=True, exist_ok=True)
    ref_path.write_bytes(art_bytes)
    return ref_path


def _install_zstd_stub(tmp_path: Path, monkeypatch) -> Path:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    zstd = bin_dir / "zstd"
    zstd.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n")
    zstd.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return bin_dir


class LoopbackRegistry:
    """HTTP OCI registry supporting token auth, manifests, and Range blob fetches."""

    def __init__(self):
        reg = self
        self.manifests: dict[str, dict] = {}
        self.blobs: dict[str, bytes] = {}
        self.auth_status: int | None = None
        self.manifest_status: dict[str, int] = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.startswith("/token"):
                    if reg.auth_status:
                        self.send_error(reg.auth_status)
                        return
                    body = json.dumps({"token": "tok"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if "/manifests/" in self.path:
                    tag = self.path.rsplit("/", 1)[-1]
                    if tag in reg.manifest_status:
                        self.send_error(reg.manifest_status[tag])
                        return
                    manifest = reg.manifests.get(tag)
                    if manifest is None:
                        self.send_error(404)
                        return
                    body = json.dumps(manifest).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.oci.image.manifest.v1+json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if "/blobs/" in self.path:
                    digest = self.path.rsplit("/", 1)[-1]
                    data = reg.blobs.get(digest)
                    if data is None:
                        self.send_error(404)
                        return
                    header = self.headers.get("Range")
                    start = int(header.removeprefix("bytes=").rstrip("-")) if header else 0
                    body = data[start:]
                    self.send_response(206 if header else 200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_error(404)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ref(self, repo: str, key: str) -> str:
        return f"{self.host}/{repo.lower()}-bst-cache:{key}"

    def publish_bundle(self, key: str, tar_path: Path, config_path: Path) -> tuple[str, str]:
        cfg_bytes = config_path.read_bytes()
        cfg_digest = "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()
        self.blobs[cfg_digest] = cfg_bytes
        tar_bytes = tar_path.read_bytes()
        tar_digest = "sha256:" + hashlib.sha256(tar_bytes).hexdigest()
        self.blobs[tar_digest] = tar_bytes
        self.manifests[key] = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": element_cache.BUNDLE_CONFIG_MEDIA_TYPE,
                "digest": cfg_digest,
                "size": len(cfg_bytes),
            },
            "layers": [
                {
                    "mediaType": element_cache.BUNDLE_LAYER_MEDIA_TYPE,
                    "digest": tar_digest,
                    "size": len(tar_bytes),
                }
            ],
        }
        return cfg_digest, tar_digest

    def close(self):
        self.server.shutdown()


@pytest.fixture
def registry():
    reg = LoopbackRegistry()
    yield reg
    reg.close()


KEY_A = "a" * 64
KEY_B = "b" * 64
KEY_C = "c" * 64
KEY_D = "d" * 64


# ── Reference & trust rules ────────────────────────────────────────────


def test_element_ref_format_and_validation():
    assert (
        element_cache.element_ref("Tuna-OS/Brussels", KEY_A)
        == f"ghcr.io/tuna-os/brussels-bst-cache:{KEY_A}"
    )
    with pytest.raises(ValueError):
        element_cache.element_ref("tuna-os/brussels", "not-a-key")


@pytest.mark.parametrize(
    "event,ref,default_branch,expected",
    [
        ("push", "refs/heads/main", "main", True),
        ("push", "refs/heads/feature", "main", False),
        ("pull_request", "refs/heads/main", "main", False),
        ("pull_request_target", "refs/heads/main", "main", False),
        ("schedule", "refs/heads/main", "main", True),
        ("workflow_dispatch", "refs/heads/main", "main", True),
        ("workflow_dispatch", "refs/heads/test", "main", True),
        ("merge_group", "refs/heads/gh-readonly-queue/main/pr-1", "main", False),
    ],
)
def test_is_trusted_ref(event, ref, default_branch, expected):
    assert element_cache.is_trusted_ref(event, ref, default_branch) is expected


# ── Bundle creation & reachability ─────────────────────────────────────


def test_create_bundle_includes_only_elements_own_reachable_objects(tmp_path, monkeypatch):
    _install_zstd_stub(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    _populate_element(cache, "xfce-linux", "a.bst", KEY_A, {"bin/a": b"alpha"})
    _populate_element(cache, "xfce-linux", "b.bst", KEY_B, {"bin/b": b"bravo"})
    # Unreachable noise in cache must not enter A's bundle.
    (cache / "logs" / "build.log").parent.mkdir(parents=True, exist_ok=True)
    (cache / "logs" / "build.log").write_text("log")

    out = tmp_path / "out"
    tar_path, cfg_path, meta = element_cache.create_bundle(cache, KEY_A, out, element_name="a.bst")

    assert meta["cache_key"] == KEY_A
    assert meta["element"] == "a.bst"
    assert cfg_path.is_file()
    with tarfile.open(tar_path) as tar:
        members = sorted(m.name.removeprefix("./") for m in tar.getmembers() if m.isfile())

    a_obj = element_cache.cas_object_rel(hashlib.sha256(b"alpha").hexdigest())
    b_obj = element_cache.cas_object_rel(hashlib.sha256(b"bravo").hexdigest())
    assert f"artifacts/refs/xfce-linux/a.bst/{KEY_A}" in members
    assert a_obj in members
    assert b_obj not in members
    assert f"artifacts/refs/xfce-linux/b.bst/{KEY_B}" not in members
    assert "logs/build.log" not in members


def test_create_bundle_refuses_failed_artifact_and_missing_object(tmp_path, monkeypatch):
    _install_zstd_stub(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    _populate_element(cache, "xfce-linux", "fail.bst", KEY_A, {"bin/x": b"x"}, build_success=False)
    with pytest.raises(element_cache.BundleError, match="build_success=false"):
        element_cache.create_bundle(cache, KEY_A, tmp_path / "out", element_name="fail.bst")

    _populate_element(cache, "xfce-linux", "ok.bst", KEY_B, {"bin/y": b"y"})
    obj_path = cache / element_cache.cas_object_rel(hashlib.sha256(b"y").hexdigest())
    obj_path.unlink()
    with pytest.raises(element_cache.BundleError, match="missing reachable CAS object"):
        element_cache.create_bundle(cache, KEY_B, tmp_path / "out", element_name="ok.bst")


# ── Bundle restore: round trip, missing manifest, damaged blob, empty ──


def _tar_extract_fallback(reference, layer_digest, layer_size, stage_dir, **kwargs):
    """Extract via Python tarfile when running on Python < 3.12 without tar_filter."""
    data = element_cache._download_blob_bytes(reference, layer_digest, layer_size, **kwargs)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for member in archive.getmembers():
            name = os.path.normpath(member.name)
            if name == "." or not member.isfile():
                continue
            pure = Path(name)
            if pure.is_absolute() or ".." in pure.parts:
                raise element_cache.BundleError(f"unsafe member {name}")
            target = stage_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = archive.extractfile(member).read()
            match = element_cache.ELEMENT_KEY.fullmatch(pure.name)
            if name.startswith("cas/objects/") and match and (
                hashlib.sha256(payload).hexdigest() != pure.parent.name + pure.name
            ):
                raise element_cache.BundleError("cas_untar dropped 1 damaged CAS object(s)")
            target.write_bytes(payload)


def _patch_extract_if_py311(monkeypatch):
    if not hasattr(tarfile, "tar_filter"):
        monkeypatch.setattr(element_cache, "_extract_to_stage", _tar_extract_fallback)


def test_bundle_round_trip_create_and_restore(tmp_path, registry, monkeypatch):
    _install_zstd_stub(tmp_path, monkeypatch)
    _patch_extract_if_py311(monkeypatch)
    src = tmp_path / "src"
    _populate_element(src, "xfce-linux", "a.bst", KEY_A, {"usr/bin/app": b"hello world"})
    tar_path, cfg_path, meta = element_cache.create_bundle(src, KEY_A, tmp_path / "out", element_name="a.bst")
    registry.publish_bundle(KEY_A, tar_path, cfg_path)

    dest = tmp_path / "dest"
    hit = element_cache.restore_bundle(
        registry.ref("tuna-os/brussels", KEY_A),
        dest,
        KEY_A,
        expected_element="a.bst",
    )
    assert hit is True
    assert (dest / meta["ref_path"]).read_bytes() == (src / meta["ref_path"]).read_bytes()
    for obj in meta["objects"]:
        assert (dest / element_cache.cas_object_rel(obj["digest"])).is_file()


def test_missing_manifest_is_miss(tmp_path, registry):
    dest = tmp_path / "dest"
    hit = element_cache.restore_bundle(
        registry.ref("tuna-os/brussels", KEY_A),
        dest,
        KEY_A,
    )
    assert hit is False
    assert not (dest / "artifacts").exists()


def test_damaged_blob_refused_and_leaves_cache_untouched(tmp_path, registry, monkeypatch):
    _install_zstd_stub(tmp_path, monkeypatch)
    _patch_extract_if_py311(monkeypatch)
    src = tmp_path / "src"
    _populate_element(src, "xfce-linux", "a.bst", KEY_A, {"usr/bin/app": b"hello world"})
    tar_path, cfg_path, _ = element_cache.create_bundle(src, KEY_A, tmp_path / "out", element_name="a.bst")
    _, tar_digest = registry.publish_bundle(KEY_A, tar_path, cfg_path)

    # Corrupt layer bytes so digest check fails.
    original = registry.blobs[tar_digest]
    registry.blobs[tar_digest] = original[:-1] + bytes([original[-1] ^ 0xFF])
    dest = tmp_path / "dest"
    with pytest.raises(element_cache.BundleError):
        element_cache.restore_bundle(registry.ref("tuna-os/brussels", KEY_A), dest, KEY_A)
    assert not list((dest / "artifacts").rglob("*")) if (dest / "artifacts").exists() else True

    # Corrupt CAS object inside a validly-hashed tar so cas_untar/verification rejects it.
    registry.blobs[tar_digest] = original
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(original), mode="r:*") as src_tar, tarfile.open(
        fileobj=buf, mode="w"
    ) as dst_tar:
        for m in src_tar.getmembers():
            data = src_tar.extractfile(m).read()
            if "cas/objects/" in m.name and m.name.endswith(
                hashlib.sha256(b"hello world").hexdigest()[2:]
            ):
                data = b"corrupted!!"
                m.size = len(data)
            dst_tar.addfile(m, io.BytesIO(data))
    bad_tar = buf.getvalue()
    bad_digest = "sha256:" + hashlib.sha256(bad_tar).hexdigest()
    registry.blobs[bad_digest] = bad_tar
    registry.manifests[KEY_A]["layers"][0]["digest"] = bad_digest
    registry.manifests[KEY_A]["layers"][0]["size"] = len(bad_tar)

    with pytest.raises(element_cache.BundleError):
        element_cache.restore_bundle(registry.ref("tuna-os/brussels", KEY_A), dest, KEY_A)
    assert element_cache.find_artifact_ref(dest, KEY_A) is None

    # Wrong cache_key in config is refused.
    cfg = json.loads(cfg_path.read_text())
    cfg["cache_key"] = KEY_B
    bad_cfg = json.dumps(cfg).encode()
    bad_cfg_digest = "sha256:" + hashlib.sha256(bad_cfg).hexdigest()
    registry.blobs[bad_cfg_digest] = bad_cfg
    registry.manifests[KEY_A]["config"]["digest"] = bad_cfg_digest
    registry.manifests[KEY_A]["config"]["size"] = len(bad_cfg)
    with pytest.raises(element_cache.BundleError, match="cache_key mismatch"):
        element_cache.restore_bundle(registry.ref("tuna-os/brussels", KEY_A), dest, KEY_A)


def test_empty_bundle_fails_loudly(tmp_path, registry, monkeypatch):
    _install_zstd_stub(tmp_path, monkeypatch)
    _patch_extract_if_py311(monkeypatch)
    empty_digest = "sha256:" + hashlib.sha256(b"").hexdigest()
    registry.blobs[empty_digest] = b""
    registry.manifests[KEY_A] = {
        "schemaVersion": 2,
        "layers": [
            {
                "mediaType": element_cache.BUNDLE_LAYER_MEDIA_TYPE,
                "digest": empty_digest,
                "size": 0,
            }
        ],
    }
    with pytest.raises(element_cache.EmptyBundleError):
        element_cache.restore_bundle(registry.ref("tuna-os/brussels", KEY_A), tmp_path / "dest", KEY_A)

    # Valid non-empty tar with no artifact ref also fails loudly.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("./cas/objects")
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
    tar_bytes = buf.getvalue()
    d = "sha256:" + hashlib.sha256(tar_bytes).hexdigest()
    registry.blobs[d] = tar_bytes
    registry.manifests[KEY_A]["layers"][0] = {
        "mediaType": element_cache.BUNDLE_LAYER_MEDIA_TYPE,
        "digest": d,
        "size": len(tar_bytes),
    }
    with pytest.raises(element_cache.EmptyBundleError):
        element_cache.restore_bundle(registry.ref("tuna-os/brussels", KEY_A), tmp_path / "dest2", KEY_A)


def test_restore_deps_warns_and_falls_back_on_transport_error_but_raises_on_empty(
    tmp_path, registry, capsys
):
    elements = [
        graph_plan.Element("a.bst", "buildable", KEY_A),
        graph_plan.Element("b.bst", "buildable", KEY_B),
    ]
    registry.auth_status = 403
    res = element_cache.restore_deps(
        "tuna-os/brussels",
        tmp_path / "cache",
        elements,
        restore_fn=lambda r, c, k, expected_element=None: element_cache.restore_bundle(
            registry.ref("tuna-os/brussels", k), c, k, expected_element=expected_element
        ),
    )
    assert res["pulled"] == []
    assert len(res["errors"]) == 2
    assert "::warning::pull failed for" in capsys.readouterr().out

    def empty_fail(*_args, **_kwargs):
        raise element_cache.EmptyBundleError("empty")

    with pytest.raises(element_cache.EmptyBundleError):
        element_cache.restore_deps("tuna-os/brussels", tmp_path / "cache", elements, restore_fn=empty_fail)


# ── Push ordering & retries ────────────────────────────────────────────


def test_push_bundle_passes_config_and_layer_to_oras_and_retries(tmp_path, monkeypatch):
    calls: list[list[str]] = []
    rcs = [1, 0]

    def fake_run(cmd, cwd=None, capture_output=True, text=True, check=False):
        calls.append(cmd)
        rc = rcs.pop(0)
        return subprocess.CompletedProcess(cmd, rc, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    tar_path = tmp_path / f"{KEY_A}.tar.zst"
    cfg_path = tmp_path / f"{KEY_A}.config.json"
    tar_path.write_bytes(b"z")
    cfg_path.write_text("{}")

    ref = element_cache.element_ref("tuna-os/brussels", KEY_A)
    element_cache.push_bundle(ref, tar_path, cfg_path, retry_delay=0)

    assert len(calls) == 2
    assert calls[0][:3] == ["oras", "push", ref]
    assert "--config" in calls[0]
    assert f"{cfg_path.name}:{element_cache.BUNDLE_CONFIG_MEDIA_TYPE}" in calls[0]
    assert f"{tar_path.name}:{element_cache.BUNDLE_LAYER_MEDIA_TYPE}" in calls[0]

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, "", "err"),
    )
    with pytest.raises(element_cache.TransportError):
        element_cache.push_bundle(ref, tar_path, cfg_path, retry_delay=0)


# ── cached-stages ──────────────────────────────────────────────────────


def test_cached_stages_skips_fully_cached_stages():
    elements = [
        graph_plan.Element("core1.bst", "buildable", KEY_A),
        graph_plan.Element("early1.bst", "buildable", KEY_B),
        graph_plan.Element("late1.bst", "buildable", KEY_C),
        graph_plan.Element("late2.bst", "buildable", KEY_D),
    ]
    matrix_data = {
        "core": "core1.bst",
        "early": ["early0-early1"],
        "matrix": {
            "early0-early1": "early1.bst",
            "chunk0-late1": "late1.bst late2.bst",
        },
    }
    present = {
        element_cache.element_ref("tuna-os/brussels", KEY_A),
        element_cache.element_ref("tuna-os/brussels", KEY_B),
        element_cache.element_ref("tuna-os/brussels", KEY_C),
    }
    res = element_cache.cached_stages(
        "tuna-os/brussels", matrix_data, elements, check_fn=lambda r: r in present
    )
    assert res["core_cached"] is True
    assert res["early_keys"] == []
    assert res["late_keys"] == ["chunk0-late1"]


# ── Driver loop ────────────────────────────────────────────────────────


def test_driver_pulls_deps_builds_ready_batches_and_pushes_immediately(tmp_path):
    cache = tmp_path / "cache"
    store: dict[str, bytes] = {}
    pulled_order: list[str] = []
    pushed_order: list[str] = []
    batches_seen: list[list[str]] = []

    # Graph: upstream_u (upstream remote) -> ext_d (on GHCR) -> a -> b -> c
    # Owned by driver: [a, b, c]
    elements = [
        graph_plan.Element("u.bst", "buildable", KEY_D, []),
        graph_plan.Element("d.bst", "buildable", KEY_A, ["u.bst"]),
        graph_plan.Element("a.bst", "buildable", KEY_B, ["d.bst"]),
        graph_plan.Element("b.bst", "buildable", KEY_C, ["a.bst"]),
    ]

    def fake_restore(ref, cdir, key, expected_element=None):
        if key == KEY_A:
            pulled_order.append(expected_element or key)
            _populate_element(cdir, "xfce-linux", "d.bst", KEY_A, {"d": b"dep"})
            return True
        return False

    def fake_push(ref, tar_path, cfg_path):
        pushed_order.append(ref.rsplit(":", 1)[-1])
        store[ref] = tar_path.read_bytes()

    def fake_create(cdir, key, out_dir, element_name=""):
        out_dir.mkdir(parents=True, exist_ok=True)
        t = out_dir / f"{key}.tar.zst"
        c = out_dir / f"{key}.config.json"
        t.write_bytes(b"tar")
        c.write_text("{}")
        return t, c, {}

    # Patch create_bundle only if zstd missing; easier to monkeypatch or let _populate_element work.
    key_map = {"a.bst": KEY_B, "b.bst": KEY_C}

    class FakeProc:
        def __init__(self, targets, batch_log: Path):
            self.targets = targets
            self.batch_log = batch_log
            self.stdout = io.StringIO(
                "[00:00:00][00:00:07][        ][    main:core activity] START   Build\n"
                f"[00:00:07][00:00:07][aaaaaaaa][   build:{targets[0]}] START   build.log\n"
            )
            self.returncode = 0

        def wait(self, timeout=None):
            for t in self.targets:
                _populate_element(cache, "xfce-linux", t, key_map[t], {t: t.encode()})
            self.batch_log.write_text(
                "[00:00:00][00:00:07][        ][    main:core activity] START   Build\n"
                f"[00:00:07][00:00:07][aaaaaaaa][   build:{self.targets[0]}] START   build.log\n"
            )
            return 0

    def fake_launcher(targets, bst2_image, ws, cdir, cfg, arch, batch_log, timeout_s):
        batches_seen.append(list(targets))
        return FakeProc(targets, batch_log)

    orig_create = element_cache.create_bundle
    element_cache.create_bundle = fake_create
    try:
        rc, report = element_cache.run_driver(
            "tuna-os/brussels",
            cache,
            ["a.bst", "b.bst"],
            elements,
            upstream_available={"u.bst"},
            trusted_ref=True,
            workspace=tmp_path,
            log_file=tmp_path / "logs" / "build-chunk0.log",
            report_file=tmp_path / "logs" / "element-cache-chunk0.json",
            summary_file=tmp_path / "summary.md",
            watch_interval=0.05,
            restore_fn=fake_restore,
            manifest_fn=lambda r: {} if r in store else None,
            push_fn=fake_push,
            build_launcher=fake_launcher,
        )
    finally:
        element_cache.create_bundle = orig_create

    assert rc == 0
    assert pulled_order == ["d.bst"]
    assert batches_seen == [["a.bst"], ["b.bst"]]
    assert pushed_order == [KEY_B, KEY_C]
    assert report["bst_startup_avg_seconds"] == 7.0
    assert report["bst_startup_total_seconds"] == 14.0
    assert report["skipped_pushes"] == []


def test_driver_pr_run_is_read_only_and_trusted_skipped_push_in_verdict(tmp_path, monkeypatch, capsys):
    _install_zstd_stub(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    elements = [graph_plan.Element("a.bst", "buildable", KEY_A, [])]
    pushes: list[str] = []

    class FakeProc:
        def __init__(self, cdir: Path, batch_log: Path):
            self.stdout = io.StringIO("")
            self.returncode = 0
            self.cdir = cdir
            self.batch_log = batch_log

        def wait(self, timeout=None):
            _populate_element(self.cdir, "xfce-linux", "a.bst", KEY_A, {"a": b"1"})
            self.batch_log.write_text("")
            return 0

    # 1. PR run (trusted_ref=False): never pushes, no skipped-push warning.
    summary_pr = tmp_path / "pr-summary.md"
    rc, report_pr = element_cache.run_driver(
        "tuna-os/brussels",
        cache,
        ["a.bst"],
        elements,
        trusted_ref=False,
        workspace=tmp_path,
        summary_file=summary_pr,
        watch_interval=0.05,
        manifest_fn=lambda r: None,
        push_fn=lambda r, t, c: pushes.append(r),
        build_launcher=lambda *args: FakeProc(args[3], args[6]),
    )
    assert rc == 0
    assert pushes == []
    assert report_pr["skipped_pushes"] == []
    assert "read-only" in summary_pr.read_text()

    # 2. Trusted ref with push failure: warns and reports skipped push in verdict.
    cache2 = tmp_path / "cache2"
    summary_main = tmp_path / "main-summary.md"

    def failing_push(ref, t, c):
        raise element_cache.TransportError("GHCR 502")

    rc2, report_main = element_cache.run_driver(
        "tuna-os/brussels",
        cache2,
        ["a.bst"],
        elements,
        trusted_ref=True,
        workspace=tmp_path,
        summary_file=summary_main,
        watch_interval=0.05,
        manifest_fn=lambda r: None,
        push_fn=failing_push,
        build_launcher=lambda *args: FakeProc(args[3], args[6]),
    )
    assert rc2 == 0
    assert len(report_main["skipped_pushes"]) == 1
    assert report_main["skipped_pushes"][0]["element"] == "a.bst"
    assert "Run verdict warning: skipped pushes on trusted ref" in summary_main.read_text()
    assert "::warning::skipped push for a.bst" in capsys.readouterr().out


def test_driver_timeout_pushes_completed_elements_before_kill(tmp_path, monkeypatch):
    _install_zstd_stub(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    elements = [
        graph_plan.Element("a.bst", "buildable", KEY_A, []),
        graph_plan.Element("b.bst", "buildable", KEY_B, []),
    ]
    pushed_keys: list[str] = []

    class SlowProc:
        def __init__(self, batch_log: Path):
            self.stdout = io.StringIO("")
            self.returncode = None
            self.batch_log = batch_log

        def wait(self, timeout=None):
            # A finishes and writes its ref; B is still in flight when timeout fires.
            _populate_element(cache, "xfce-linux", "a.bst", KEY_A, {"a": b"done"})
            if self.returncode is None:
                time.sleep(0.05)
                raise subprocess.TimeoutExpired("bst", timeout or 0)
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

    gh_out = tmp_path / "gh_output.txt"
    rc, report = element_cache.run_driver(
        "tuna-os/brussels",
        cache,
        ["a.bst", "b.bst"],
        elements,
        trusted_ref=True,
        budget_minutes=1,
        soft_budget=True,
        workspace=tmp_path,
        github_output=gh_out,
        watch_interval=0.02,
        manifest_fn=lambda r: None,
        push_fn=lambda r, t, c: pushed_keys.append(r.rsplit(":", 1)[-1]),
        build_launcher=lambda *args: SlowProc(args[6]),
        stop_builders_fn=lambda: None,
    )
    assert rc == 0
    assert report["timed_out"] is True
    assert pushed_keys == [KEY_A]
    assert "timed_out=true" in gh_out.read_text()


# ── Workflow & run_metrics wiring ──────────────────────────────────────


def test_multirunner_workflow_gates_element_cache_off_by_default():
    wf = yaml.safe_load(WORKFLOW.read_text())
    triggers = wf.get("on", wf.get(True))
    inputs = triggers["workflow_call"]["inputs"]
    assert "element_cache" in inputs
    assert inputs["element_cache"]["type"] == "boolean"
    assert inputs["element_cache"]["default"] is False

    jobs = wf["jobs"]
    assert jobs["build_deps"]["steps"] == jobs["build_early"]["steps"]
    # Tarball path steps remain untouched when element_cache is false.
    core_steps = {s.get("name"): s for s in jobs["build_core"]["steps"] if s.get("name")}
    assert "env.ELEMENT_CACHE != 'true'" in core_steps["Restore Core Cache from GHCR"]["if"]
    assert "env.ELEMENT_CACHE != 'true'" in core_steps["Archive and Push Core CAS"]["if"]
    assert core_steps["Build Core (element cache)"]["if"] == "env.ELEMENT_CACHE == 'true'"


def test_run_metrics_summarizes_element_cache_and_noop_chunks(tmp_path):
    jobs = [
        {
            "name": "multirunner / Build chunk0-a",
            "conclusion": "success",
            "created_at": "2026-12-14T00:00:00Z",
            "started_at": "2026-12-14T00:01:00Z",
            "completed_at": "2026-12-14T00:02:00Z",
            "steps": [
                {
                    "name": "Build Chunk (element cache)",
                    "conclusion": "success",
                    "started_at": "2026-12-14T00:01:00Z",
                    "completed_at": "2026-12-14T00:02:00Z",
                }
            ],
        }
    ]
    summary = run_metrics.summarize_jobs(jobs)
    assert summary["chunk"]["noop_chunks"] == 0

    rep = tmp_path / "element-cache-chunk0.json"
    rep.write_text(
        json.dumps(
            {
                "trusted_ref": True,
                "pulled": ["d.bst"],
                "pushed": ["a.bst"],
                "batches": [{"batch": 1, "bst_startup_seconds": 12.0}],
                "skipped_pushes": [{"element": "b.bst", "key": KEY_B, "reason": "502"}],
            }
        )
    )
    ec = run_metrics.summarize_element_cache([rep])
    assert ec["pulled"] == 1
    assert ec["pushed"] == 1
    assert ec["bst_startup_avg_seconds"] == 12.0
    assert len(ec["trusted_skipped_pushes"]) == 1


def test_driver_empty_bundle_fails_loudly(tmp_path):
    elements = [
        graph_plan.Element("dep.bst", "buildable", KEY_A, []),
        graph_plan.Element("app.bst", "buildable", KEY_B, ["dep.bst"]),
    ]

    def empty_restore(*_args, **_kwargs):
        raise element_cache.EmptyBundleError("pulled bundle is empty")

    with pytest.raises(element_cache.EmptyBundleError):
        element_cache.run_driver(
            "tuna-os/brussels",
            tmp_path / "cache",
            ["app.bst"],
            elements,
            restore_fn=empty_restore,
        )


def test_element_cache_cli_ref_and_create(tmp_path, monkeypatch):
    _install_zstd_stub(tmp_path, monkeypatch)
    res = subprocess.run(
        [sys.executable, str(SCRIPTS / "element_cache.py"), "ref", "tuna-os/brussels", KEY_A],
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == f"ghcr.io/tuna-os/brussels-bst-cache:{KEY_A}"

    cache = tmp_path / "cache"
    _populate_element(cache, "xfce-linux", "a.bst", KEY_A, {"bin/x": b"x"})
    out = tmp_path / "out"
    res2 = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "element_cache.py"),
            "create",
            str(cache),
            KEY_A,
            str(out),
            "--element",
            "a.bst",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    paths = json.loads(res2.stdout)
    assert Path(paths["tar"]).is_file()
    assert Path(paths["config"]).is_file()
