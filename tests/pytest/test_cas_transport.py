"""Tests for scripts/cas_transport.py.

The CLI tests run the script as a subprocess with stub `oras`, `podman` and
`zstd` commands first on PATH, so no registry, container runtime or bst2
image is needed. The `zstd` stub passes bytes through unchanged, so the
archives in these tests are plain tar streams.
"""

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import textwrap
import urllib.error
from pathlib import Path

import pytest
import yaml

SCRIPT_PATH = Path(__file__).resolve().parent.parent.parent / "scripts" / "cas_transport.py"

_spec = importlib.util.spec_from_file_location("cas_transport", SCRIPT_PATH)
cas_transport = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cas_transport)

REF = "ghcr.io/tuna-os/tromso/cache-tromso-core:latest"
DIGEST = "sha256:" + "a" * 64

# Every stub appends one JSON line per call to $STUB_LOG and reads its
# behaviour from the JSON file at $STUB_CONFIG.
STUB_PRELUDE = f"""\
#!{sys.executable}
import json, os, subprocess, sys
config = json.load(open(os.environ["STUB_CONFIG"]))
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps([os.path.basename(sys.argv[0]), *sys.argv[1:]]) + "\\n")
args = sys.argv[1:]
"""

ORAS_STUB = """
if args[:2] == ["manifest", "fetch"]:
    manifest = config.get("manifests", {}).get(args[2])
    if manifest is None:
        sys.exit(1)
    print(json.dumps(manifest))
elif args[:2] == ["blob", "fetch"]:
    if config.get("blob_rc"):
        sys.exit(config["blob_rc"])
    sys.stdout.buffer.write(open(config["blobs"][args[-1]], "rb").read())
elif args[0] == "push":
    rcs = config.get("push_rcs", [0])
    calls = sum(1 for line in open(os.environ["STUB_LOG"]) if '"push"' in line)
    sys.exit(rcs[min(calls, len(rcs)) - 1])
"""

ZSTD_STUB = """
sys.stdout.buffer.write(sys.stdin.buffer.read())
"""

PODMAN_STUB = """
if args[0] == "ps":
    print("\\n".join(config.get("ps", [])))
elif args[0] == "inspect":
    source = config.get("mounts", {}).get(args[-1])
    if source is None:
        sys.exit(125)
    print(source)
elif args[:2] == ["container", "exists"]:
    sys.exit(config.get("exists_rc", {}).get(args[2], 0))
elif args[0] == "stop":
    pass
elif args[0] == "run":
    if config.get("run_rc"):
        sys.exit(config["run_rc"])
    mounts = {}
    rest = args[2:]
    while rest[0] == "-v":
        source, target, _mode = rest[1].split(":")
        mounts[target] = source
        rest = rest[2:]
    command = rest[-1]
    for target, source in mounts.items():
        command = command.replace(target, source)
    sys.exit(subprocess.run(["bash", "-o", "pipefail", "-c", command]).returncode)
"""


@pytest.fixture
def stubs(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("oras", ORAS_STUB), ("podman", PODMAN_STUB), ("zstd", ZSTD_STUB)):
        stub = bin_dir / name
        stub.write_text(STUB_PRELUDE + textwrap.dedent(body))
        stub.chmod(0o755)
    config_path = tmp_path / "stub-config.json"
    log_path = tmp_path / "stub-log.jsonl"
    log_path.touch()

    class Stubs:
        config = {}

        def run(self, *args):
            config_path.write_text(json.dumps(self.config))
            env = {
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "STUB_CONFIG": str(config_path),
                "STUB_LOG": str(log_path),
                "CAS_PUSH_RETRY_DELAY": "0",
                "CAS_FETCH_RETRY_DELAY": "0",
                "DOCKER_CONFIG": str(tmp_path / "no-docker-config"),
                "HOME": str(tmp_path),
            }
            return subprocess.run(
                [sys.executable, str(SCRIPT_PATH), *map(str, args)],
                capture_output=True,
                text=True,
                env=env,
            )

        def calls(self, tool=None):
            calls = [json.loads(line) for line in log_path.read_text().splitlines()]
            return [c for c in calls if tool is None or c[0] == tool]

    return Stubs()


# The name of a CAS object is the SHA-256 of its content.
OBJECT = "cas/objects/" + hashlib.sha256(b"object").hexdigest()
OBJECT = OBJECT[:14] + "/" + OBJECT[14:]


def make_cache(root):
    files = {
        OBJECT: "object",
        "artifacts/refs/tromso/core": "ref",
        "sources/git/repo": "source",
        "logs/build.log": "log",
        "cas/staging/partial": "staging",
        "cas/tmp/partial": "tmp",
        "casd.sock": "socket",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def files_under(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def tar_bytes(source):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        tar.add(source, arcname=".")
    return buffer.getvalue()


KEPT = ["artifacts/refs/tromso/core", OBJECT]


# ── reference format ────────────────────────────────────────────────


def test_ref_lowercases_repository():
    assert (
        cas_transport.ref("Tuna-OS/Tromso", "tromso", "", "core", "latest")
        == "ghcr.io/tuna-os/tromso/cache-tromso-core:latest"
    )


def test_ref_appends_arch_suffix_to_the_image_name():
    assert (
        cas_transport.ref("tuna-os/brussels", "brussels", "-aarch64", "chunk1-glib", "f00d")
        == "ghcr.io/tuna-os/brussels/cache-brussels-aarch64-chunk1-glib:f00d"
    )


def test_ref_cli_prints_the_reference(stubs):
    result = stubs.run("ref", "Tuna-OS/Tromso", "tromso", "", "core", "latest")
    assert result.returncode == 0
    assert result.stdout.strip() == REF


def test_ref_cli_accepts_leading_dash_arch_suffix_after_double_dash(stubs):
    result = stubs.run("ref", "--", "Tuna-OS/Tromso", "tromso", "-aarch64", "core", "latest")
    assert result.returncode == 0
    assert result.stdout.strip() == "ghcr.io/tuna-os/tromso/cache-tromso-aarch64-core:latest"


# ── exists ──────────────────────────────────────────────────────────


def test_exists_reports_manifest_presence(stubs):
    stubs.config = {"manifests": {REF: {"layers": []}}}
    assert stubs.run("exists", REF).returncode == 0
    assert stubs.run("exists", REF.replace("core", "chunk1")).returncode == 1


# ── restore ───────────────────────────────────────────────────
#
# The manifest still comes from the `oras` stub. The blob comes over HTTP
# from a registry on 127.0.0.1, so these tests run the real resume code.


class Registry:
    """A loopback registry: a token endpoint and blobs with Range support."""

    def __init__(self):
        import http.server
        import threading

        registry = self
        self.blobs = {}
        self.cut_after = None  # serve at most this many bytes per connection
        self.fail_first = 0  # answer this many blob requests with HTTP 502
        self.ranges = []
        self.authorizations = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.startswith("/token"):
                    registry.authorizations.append(self.headers.get("Authorization"))
                    body = json.dumps({"token": "t"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                digest = self.path.rsplit("/", 1)[-1]
                data = registry.blobs.get(digest)
                header = self.headers.get("Range")
                registry.ranges.append(header)
                if data is None:
                    self.send_error(404)
                    return
                if registry.fail_first:
                    registry.fail_first -= 1
                    self.send_error(502)
                    return
                start = int(header.removeprefix("bytes=").rstrip("-")) if header else 0
                body = data[start:]
                self.send_response(206 if header else 200)
                # The full length is announced, then the connection is cut short.
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if registry.cut_after is not None:
                    body = body[: registry.cut_after]
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server.server_address[1]}"
        self.ref = f"{self.host}/tuna-os/tromso/cache-tromso-core:latest"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def publish(self, stubs, data):
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        self.blobs[digest] = data
        layer = {"mediaType": cas_transport.MEDIA_TYPE, "digest": digest, "size": len(data)}
        config = {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": "sha256:0", "size": 2}
        stubs.config = {"manifests": {self.ref: {"layers": [config, layer]}}}
        return digest

    def publish_layers(self, stubs, datas):
        """One manifest whose CAS layers are `datas` (a sharded archive)."""
        layers = []
        for data in datas:
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            self.blobs[digest] = data
            layers.append({"mediaType": cas_transport.MEDIA_TYPE, "digest": digest, "size": len(data)})
        config = {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": "sha256:0", "size": 2}
        stubs.config = {"manifests": {self.ref: {"layers": [config, *layers]}}}


@pytest.fixture
def registry():
    reg = Registry()
    yield reg
    reg.server.shutdown()


def test_restore_extracts_the_cas_layer_without_excluded_paths(stubs, registry, tmp_path):
    source = tmp_path / "source"
    make_cache(source)
    registry.publish(stubs, tar_bytes(source))
    dest = tmp_path / "dest"

    result = stubs.run("restore", registry.ref, dest)

    assert result.returncode == 0, result.stderr
    assert files_under(dest) == KEPT
    assert registry.ranges == [None]
    assert not [c for c in stubs.calls("oras") if c[1] == "blob"], "the blob must not come through oras"


def test_restore_resumes_after_the_registry_cuts_the_stream(stubs, registry, tmp_path):
    """GHCR cuts large blobs mid-stream; the restore must continue, not fail."""
    source = tmp_path / "source"
    make_cache(source)
    data = tar_bytes(source)
    registry.publish(stubs, data)
    registry.cut_after = 3000
    dest = tmp_path / "dest"

    result = stubs.run("restore", registry.ref, dest)

    assert result.returncode == 0, result.stderr
    assert files_under(dest) == KEPT
    assert len(registry.ranges) > 1
    assert registry.ranges[:2] == [None, "bytes=3000-"]
    assert "complete after" in result.stderr


def test_restore_retries_a_registry_error(stubs, registry, tmp_path):
    source = tmp_path / "source"
    make_cache(source)
    registry.publish(stubs, tar_bytes(source))
    registry.fail_first = 2
    dest = tmp_path / "dest"

    result = stubs.run("restore", registry.ref, dest)

    assert result.returncode == 0, result.stderr
    assert files_under(dest) == KEPT


def _token_503():
    return urllib.error.HTTPError("https://ghcr.io/token", 503, "Service Unavailable", None, None)


def test_stream_blob_retries_a_failed_token_request():
    """One transient token error must not end the download (bst-ci#283)."""
    data = b"blob"
    answers = [_token_503(), "t"]

    def token_source():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def opener(request, timeout):
        response = io.BytesIO(data)
        response.status = 200
        return response

    out = io.BytesIO()
    sha = cas_transport.stream_blob(
        REF, DIGEST, len(data), out, token_source=token_source, opener=opener, pause=lambda s: None
    )

    assert out.getvalue() == data
    assert sha.hexdigest() == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("refresh", [False, True], ids=["first request", "after a 401"])
def test_stream_blob_gives_up_when_the_token_request_keeps_failing(refresh):
    calls = []

    def token_source():
        calls.append(None)
        if refresh and len(calls) == 1:
            return "expired"
        raise _token_503()

    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", None, None)

    with pytest.raises(SystemExit, match="attempts"):
        cas_transport.stream_blob(
            REF, DIGEST, 4, io.BytesIO(), token_source=token_source, opener=opener, pause=lambda s: None
        )

    assert len(calls) > 1


def test_restore_fails_when_the_stream_is_not_the_manifest_digest(stubs, registry, tmp_path):
    source = tmp_path / "source"
    make_cache(source)
    data = tar_bytes(source)
    digest = registry.publish(stubs, data)
    registry.blobs[digest] = data[:-1] + bytes([data[-1] ^ 1])

    result = stubs.run("restore", registry.ref, tmp_path / "dest")

    assert result.returncode != 0
    assert "the manifest says" in result.stderr


def test_restore_uses_the_login_that_oras_stored(stubs, registry, tmp_path):
    source = tmp_path / "source"
    make_cache(source)
    registry.publish(stubs, tar_bytes(source))
    config_dir = tmp_path / "no-docker-config"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(json.dumps({"auths": {registry.host: {"auth": "dTpw"}}}))

    assert stubs.run("restore", registry.ref, tmp_path / "dest").returncode == 0
    assert registry.authorizations == ["Basic dTpw"]


def test_restore_without_manifest_is_a_cold_start(stubs, tmp_path):
    dest = tmp_path / "dest"

    result = stubs.run("restore", REF, dest)

    assert result.returncode == 0
    assert "starting fresh" in result.stdout
    assert dest.is_dir()


def test_restore_fails_when_manifest_has_no_cas_layer(stubs, tmp_path):
    stubs.config = {"manifests": {REF: {"layers": [{"mediaType": "other", "digest": DIGEST}]}}}

    result = stubs.run("restore", REF, tmp_path / "dest")

    assert result.returncode != 0
    assert cas_transport.MEDIA_TYPE in result.stderr


def test_restore_fails_when_the_blob_is_missing(stubs, registry, tmp_path, monkeypatch):
    registry.publish(stubs, b"x" * 10)
    registry.blobs.clear()

    result = stubs.run("restore", registry.ref, tmp_path / "dest")

    assert result.returncode != 0
    assert "HTTP 404" in result.stderr
    assert len(registry.ranges) == 1, "a missing blob is not retried"


# ── stop-builders ───────────────────────────────────────────────────


def test_stop_builders_stops_only_containers_of_this_workspace(stubs, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    stubs.config = {
        "ps": ["mine", "peer", "gone"],
        "mounts": {"mine": str(workspace), "peer": str(tmp_path / "other")},
        "exists_rc": {"gone": 1},
    }

    result = stubs.run("stop-builders", "bst2:pin", workspace)

    assert result.returncode == 0, result.stderr
    stopped = [c[-1] for c in stubs.calls("podman") if c[1] == "stop"]
    assert stopped == ["mine"]


def test_stop_builders_fails_when_a_builder_cannot_be_inspected(stubs, tmp_path):
    stubs.config = {"ps": ["broken"], "exists_rc": {"broken": 125}}

    result = stubs.run("stop-builders", "bst2:pin", tmp_path)

    assert result.returncode != 0


# ── archive ─────────────────────────────────────────────────────────


def test_archive_omits_excluded_paths(stubs, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    out = tmp_path / "out"
    out.mkdir()

    result = stubs.run("archive", "bst2:pin", cache, out, "cas-core.tar.zst")

    assert result.returncode == 0, result.stderr
    with tarfile.open(out / "cas-core.tar.zst") as tar:
        members = sorted(m.name.removeprefix("./") for m in tar.getmembers() if m.isfile())
    assert members == KEPT


def test_archive_round_trips_through_restore(stubs, registry, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    out = tmp_path / "out"
    out.mkdir()
    assert stubs.run("archive", "bst2:pin", cache, out, "cas.tar.zst").returncode == 0
    registry.publish(stubs, (out / "cas.tar.zst").read_bytes())

    assert stubs.run("restore", registry.ref, tmp_path / "dest").returncode == 0
    assert files_under(tmp_path / "dest") == KEPT


def test_archive_with_remove_files_frees_the_archived_files(stubs, registry, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    out = tmp_path / "out"
    out.mkdir()

    result = stubs.run("archive", "bst2:pin", cache, out, "cas.tar.zst", "--remove-files")

    # tar cannot remove the directories that still hold excluded paths; that
    # alone does not fail the archive.
    assert result.returncode == 0, result.stderr
    run = next(c for c in stubs.calls("podman") if c[1] == "run")
    assert f"{cache}:/input:rw" in run
    assert files_under(cache) == [
        "cas/staging/partial",
        "cas/tmp/partial",
        "casd.sock",
        "logs/build.log",
        "sources/git/repo",
    ]
    assert not list(out.glob(".*"))
    registry.publish(stubs, (out / "cas.tar.zst").read_bytes())
    assert stubs.run("restore", registry.ref, tmp_path / "dest").returncode == 0
    assert files_under(tmp_path / "dest") == KEPT


def test_archive_with_remove_files_still_fails_on_other_tar_errors(stubs, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    out = tmp_path / "out"
    out.mkdir()
    # A tar that cannot read a file: exit 2, and not only rmdir errors.
    tar = tmp_path / "bin" / "tar"
    tar.write_text(
        "#!/bin/sh\n"
        "echo 'tar: ./cas/objects/ab/cd: Cannot open: Input/output error' >&2\n"
        "echo 'tar: Exiting with failure status due to previous errors' >&2\n"
        "exit 2\n"
    )
    tar.chmod(0o755)

    result = stubs.run("archive", "bst2:pin", cache, out, "cas.tar.zst", "--remove-files")

    assert result.returncode != 0
    assert not (out / "cas.tar.zst").exists()


def test_archive_failure_without_reserve_is_an_error(stubs, tmp_path):
    stubs.config = {"run_rc": 2}
    (tmp_path / "cas.tar.zst").write_text("partial")

    result = stubs.run("archive", "bst2:pin", tmp_path, tmp_path, "cas.tar.zst")

    assert result.returncode != 0
    assert not (tmp_path / "cas.tar.zst").exists()


def test_archive_failure_with_reserve_warns_and_removes_partial_file(stubs, tmp_path):
    stubs.config = {"run_rc": 141}
    (tmp_path / "cas.tar.zst").write_text("partial")

    result = stubs.run("archive", "bst2:pin", tmp_path, tmp_path, "cas.tar.zst", "--reserve-bytes", "1")

    assert result.returncode == 1
    assert "::warning::CAS archive failed" in result.stdout
    assert not (tmp_path / "cas.tar.zst").exists()


def test_archive_skips_when_free_space_is_below_reserve(stubs, tmp_path):
    huge = 1 << 62

    result = stubs.run("archive", "bst2:pin", tmp_path, tmp_path, "cas.tar.zst", "--reserve-bytes", huge)

    assert result.returncode == 1
    assert "skipping the CAS archive" in result.stdout
    assert not [c for c in stubs.calls("podman") if c[1] == "run"]


def test_archive_with_reserve_caps_the_archive_size(stubs, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)

    result = stubs.run("archive", "bst2:pin", cache, tmp_path, "cas.tar.zst", "--reserve-bytes", "1")

    assert result.returncode == 0, result.stderr
    run = next(c for c in stubs.calls("podman") if c[1] == "run")
    assert " | head -c " in run[-1]


def object_name(content):
    digest = hashlib.sha256(content.encode()).hexdigest()
    return f"cas/objects/{digest[:2]}/{digest[2:]}"


def test_snapshot_lists_only_cas_objects(stubs, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    (cache / "cas/objects/ab").mkdir()
    (cache / "cas/objects/ab/not-an-object.part").write_text("partial")

    result = stubs.run("snapshot", cache, tmp_path / "base.list")

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "base.list").read_text().splitlines() == [OBJECT]


def test_snapshot_of_a_missing_cache_is_empty(stubs, tmp_path):
    assert stubs.run("snapshot", tmp_path / "absent", tmp_path / "base.list").returncode == 0
    assert (tmp_path / "base.list").read_text() == ""


def test_archive_with_base_list_leaves_out_base_objects(stubs, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    assert stubs.run("snapshot", cache, tmp_path / "base.list").returncode == 0
    added = object_name("added")
    (cache / added).parent.mkdir(parents=True, exist_ok=True)
    (cache / added).write_text("added")
    (cache / "artifacts/refs/tromso/chunk").write_text("ref")
    out = tmp_path / "out"
    out.mkdir()

    result = stubs.run(
        "archive", "bst2:pin", cache, out, "cas.tar.zst", "--base-list", tmp_path / "base.list"
    )

    assert result.returncode == 0, result.stderr
    with tarfile.open(out / "cas.tar.zst") as tar:
        members = sorted(m.name.removeprefix("./") for m in tar.getmembers() if m.isfile())
    assert members == sorted(["artifacts/refs/tromso/chunk", "artifacts/refs/tromso/core", added])
    assert not list(out.glob(".*.members"))


def test_base_and_delta_restore_to_the_full_cache(stubs, registry, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    out = tmp_path / "out"
    out.mkdir()
    assert stubs.run("archive", "bst2:pin", cache, out, "core.tar.zst").returncode == 0
    assert stubs.run("snapshot", cache, tmp_path / "base.list").returncode == 0
    added = object_name("added")
    (cache / added).parent.mkdir(parents=True, exist_ok=True)
    (cache / added).write_text("added")
    assert (
        stubs.run(
            "archive", "bst2:pin", cache, out, "delta.tar.zst", "--base-list", tmp_path / "base.list"
        ).returncode
        == 0
    )

    dest = tmp_path / "dest"
    registry.publish(stubs, (out / "core.tar.zst").read_bytes())
    assert stubs.run("restore", registry.ref, dest).returncode == 0
    registry.publish(stubs, (out / "delta.tar.zst").read_bytes())
    assert stubs.run("restore", registry.ref, dest).returncode == 0

    assert files_under(dest) == sorted(KEPT + [added])


def test_archive_with_base_list_falls_back_to_full_when_the_cache_cannot_be_listed(stubs, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    (tmp_path / "base.list").write_text(OBJECT + "\n")
    locked = cache / "artifacts"
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as root: permissions are not enforced")
        result = stubs.run(
            "archive", "bst2:pin", cache, tmp_path, "cas.tar.zst", "--base-list", tmp_path / "base.list"
        )
    finally:
        locked.chmod(0o755)

    assert "writing a full archive" in result.stdout
    run = next(c for c in stubs.calls("podman") if c[1] == "run")
    assert "--no-recursion" not in run[-1]


# ── push ────────────────────────────────────────────────────────────


def test_push_sends_the_file_as_the_cas_layer(stubs, tmp_path):
    result = stubs.run("push", REF, "cas-core.tar.zst")

    assert result.returncode == 0
    assert stubs.calls("oras") == [["oras", "push", REF, f"cas-core.tar.zst:{cas_transport.MEDIA_TYPE}"]]


def test_push_failure_is_an_error_without_best_effort(stubs):
    stubs.config = {"push_rcs": [1]}

    result = stubs.run("push", REF, "cas.tar.zst")

    assert result.returncode != 0
    assert len(stubs.calls("oras")) == 1


def test_best_effort_push_retries_then_succeeds(stubs):
    stubs.config = {"push_rcs": [1, 0]}

    result = stubs.run("push", REF, "cas.tar.zst", "--best-effort")

    assert result.returncode == 0
    assert len(stubs.calls("oras")) == 2
    assert "::warning::" not in result.stdout


def test_best_effort_push_warns_after_three_failures(stubs):
    stubs.config = {"push_rcs": [1, 1, 1]}

    result = stubs.run("push", REF, "cas.tar.zst", "--best-effort")

    assert result.returncode == 0
    assert len(stubs.calls("oras")) == 3
    assert f"::warning::cache push to {REF} failed after 3 attempts" in result.stdout


# ── shards ──────────────────────────────────────────────────────────


def _many_objects(cache, count):
    names = []
    for i in range(count):
        name = object_name(f"object-{i}")
        (cache / name).parent.mkdir(parents=True, exist_ok=True)
        (cache / name).write_text(f"object-{i}")
        names.append(name)
    return names


def test_shard_of_spreads_objects_and_keeps_the_rest_in_shard_0():
    obj = "cas/objects/0b/" + "c" * 62
    assert cas_transport.shard_of("./" + obj, 4) == 0x0B % 4
    assert cas_transport.shard_of("./artifacts/refs/tromso/core", 4) == 0
    assert cas_transport.shard_of("./cas/objects/0b", 4) == 0
    assert cas_transport.shard_of("./" + obj, 1) == 0
    assert cas_transport.shard_files("c.tar.zst", 3) == ["c.tar.zst", "c.tar.zst.part1", "c.tar.zst.part2"]


def test_sharded_archive_round_trips_through_a_parallel_restore(stubs, registry, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    added = _many_objects(cache, 40)
    out = tmp_path / "out"
    out.mkdir()

    result = stubs.run("archive", "bst2:pin", cache, out, "cas.tar.zst", "--shards", "4")

    assert result.returncode == 0, result.stderr
    files = cas_transport.shard_files("cas.tar.zst", 4)
    assert sorted(p.name for p in out.iterdir()) == sorted(files)
    shards = []
    for f in files:
        with tarfile.open(out / f) as tar:
            shards.append({m.name.removeprefix("./") for m in tar.getmembers() if m.isfile()})
    # Disjoint, all non-empty, and refs only in shard 0.
    assert sum(len(x) for x in shards) == len(set().union(*shards))
    assert all(shards)
    assert all(not any(n.startswith("artifacts/") for n in x) for x in shards[1:])

    registry.publish_layers(stubs, [(out / f).read_bytes() for f in files])
    result = stubs.run("restore", registry.ref, tmp_path / "dest")
    assert result.returncode == 0, result.stderr
    assert "4 layers" in result.stdout
    assert files_under(tmp_path / "dest") == sorted(KEPT + added)


def test_sharded_delta_leaves_out_base_objects(stubs, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    assert stubs.run("snapshot", cache, tmp_path / "base.list").returncode == 0
    added = _many_objects(cache, 12)
    out = tmp_path / "out"
    out.mkdir()

    result = stubs.run(
        "archive", "bst2:pin", cache, out, "cas.tar.zst", "--shards", "3",
        "--base-list", tmp_path / "base.list",
    )  # fmt: skip

    assert result.returncode == 0, result.stderr
    names = set()
    for f in cas_transport.shard_files("cas.tar.zst", 3):
        with tarfile.open(out / f) as tar:
            names |= {m.name.removeprefix("./") for m in tar.getmembers() if m.isfile()}
    assert OBJECT not in names
    assert set(added) <= names


def test_parallel_restore_fails_when_one_layer_is_damaged(stubs, registry, tmp_path):
    cache = tmp_path / "cache"
    make_cache(cache)
    _many_objects(cache, 8)
    out = tmp_path / "out"
    out.mkdir()
    assert stubs.run("archive", "bst2:pin", cache, out, "cas.tar.zst", "--shards", "2").returncode == 0
    datas = [(out / f).read_bytes() for f in cas_transport.shard_files("cas.tar.zst", 2)]
    registry.publish_layers(stubs, datas)
    # Serve other bytes under the second digest.
    second = next(iter(list(registry.blobs)[-1:]))
    damaged = bytearray(datas[1])
    damaged[600] ^= 0xFF
    registry.blobs[second] = bytes(damaged)

    result = stubs.run("restore", registry.ref, tmp_path / "dest")

    assert result.returncode != 0
    assert second in result.stderr


def test_push_sends_every_shard_as_a_layer(stubs, tmp_path):
    files = [tmp_path / "a.tar.zst", tmp_path / "a.tar.zst.part1"]
    for f in files:
        f.write_bytes(b"x")
    assert stubs.run("push", REF, *files).returncode == 0
    push = next(c for c in stubs.calls("oras") if c[1] == "push")
    assert push[2:] == [REF, *(f"{f}:{cas_transport.MEDIA_TYPE}" for f in files)]


# ── final archive ───────────────────────────────────────────────────


def _make_final_trees(workspace):
    out = workspace / ".build-out"
    (out / "blobs/sha256").mkdir(parents=True)
    (out / ".dakota").mkdir(parents=True)
    (out / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}\n')
    (out / "index.json").write_text('{"schemaVersion":2,"manifests":[]}\n')
    (out / ".dakota/ownership-final.json").write_text('{"schema":3}\n')
    blob_names = []
    for i in range(16):
        digest = hashlib.sha256(f"layer-blob-{i}".encode()).hexdigest()
        (out / "blobs/sha256" / digest).write_text(f"layer-blob-{i}")
        blob_names.append(f".build-out/blobs/sha256/{digest}")
    variant = workspace / ".build-out-retro"
    (variant / "etc").mkdir(parents=True)
    (variant / "etc/retro.conf").write_text("enabled=1\n")
    (variant / "etc/link-abs").symlink_to("/usr/share/retro/theme")
    return blob_names


def test_ref_formats_final_stage_with_and_without_arch():
    assert (
        cas_transport.ref("Tuna-OS/Brussels", "xfce-linux", "", "final", "529ddb0d")
        == "ghcr.io/tuna-os/brussels/cache-xfce-linux-final:529ddb0d"
    )
    assert (
        cas_transport.ref("tuna-os/brussels", "xfce-linux", "-aarch64", "final", "529ddb0d")
        == "ghcr.io/tuna-os/brussels/cache-xfce-linux-aarch64-final:529ddb0d"
    )


def test_shard_of_spreads_oci_blobs_and_keeps_metadata_in_shard_0():
    blob = ".build-out/blobs/sha256/0b" + "c" * 62
    assert cas_transport.shard_of(blob, 4) == 0x0B % 4
    assert cas_transport.shard_of(".build-out/index.json", 4) == 0
    assert cas_transport.shard_of(".build-out-retro/etc/retro.conf", 4) == 0


def test_archive_final_and_restore_final_round_trip_with_shards_and_resume(stubs, registry, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    blob_names = _make_final_trees(workspace)
    out = tmp_path / "out"
    out.mkdir()

    result = stubs.run(
        "archive-final",
        workspace,
        out,
        "final.tar.zst",
        ".build-out",
        ".build-out-retro",
        "--bst2-image",
        "bst2:pin",
        "--shards",
        "4",
    )
    assert result.returncode == 0, result.stderr
    files = cas_transport.shard_files("final.tar.zst", 4)
    assert sorted(p.name for p in out.iterdir()) == sorted(files)

    registry.publish_layers(stubs, [(out / f).read_bytes() for f in files])
    registry.cut_after = 2000

    dest = tmp_path / "dest"
    dest.mkdir()
    res = stubs.run("restore-final", registry.ref, dest)
    assert res.returncode == 0, res.stderr
    assert (dest / ".build-out/oci-layout").read_text() == '{"imageLayoutVersion":"1.0.0"}\n'
    assert (dest / ".build-out/.dakota/ownership-final.json").read_text() == '{"schema":3}\n'
    assert (dest / ".build-out-retro/etc/retro.conf").read_text() == "enabled=1\n"
    assert os.readlink(dest / ".build-out-retro/etc/link-abs") == "/usr/share/retro/theme"
    for name in blob_names:
        assert (dest / name).is_file()
    assert not [p for p in dest.iterdir() if p.name.startswith(".final-restore-")]


def test_archive_final_works_without_bst2_image(stubs, registry, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _make_final_trees(workspace)
    out = tmp_path / "out"
    out.mkdir()

    result = stubs.run("archive-final", workspace, out, "final.tar.zst", ".build-out", "--shards", "2")
    assert result.returncode == 0, result.stderr
    assert not [c for c in stubs.calls("podman") if c[1] == "run"]
    files = cas_transport.shard_files("final.tar.zst", 2)
    registry.publish_layers(stubs, [(out / f).read_bytes() for f in files])

    dest = tmp_path / "dest"
    assert stubs.run("restore-final", registry.ref, dest).returncode == 0
    assert (dest / ".build-out/index.json").is_file()


def test_restore_final_fails_cleanly_when_deleted_or_corrupt(stubs, registry, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "keep.txt").write_text("existing")

    # Deleted / missing manifest fails so caller falls back to full build.
    missing = stubs.run("restore-final", REF, dest)
    assert missing.returncode != 0
    assert "not on GHCR" in missing.stderr
    assert (dest / "keep.txt").read_text() == "existing"

    # Corrupt layer fails and leaves no partial .build-out or staging dir.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _make_final_trees(workspace)
    out = tmp_path / "out"
    out.mkdir()
    assert stubs.run("archive-final", workspace, out, "final.tar.zst", ".build-out").returncode == 0
    data = (out / "final.tar.zst").read_bytes()
    digest = registry.publish(stubs, data)
    registry.blobs[digest] = data[:-1] + bytes([data[-1] ^ 1])

    corrupt = stubs.run("restore-final", registry.ref, dest)
    assert corrupt.returncode != 0
    assert "the manifest says" in corrupt.stderr
    assert not (dest / ".build-out").exists()
    assert not [p for p in dest.iterdir() if p.name.startswith(".final-restore-")]

    # Missing blob (404) also fails cleanly.
    registry.blobs.clear()
    gone = stubs.run("restore-final", registry.ref, dest)
    assert gone.returncode != 0
    assert "HTTP 404" in gone.stderr
    assert not (dest / ".build-out").exists()


def test_archive_final_rejects_traversal_and_respects_reserve(stubs, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    assert stubs.run("archive-final", ws, out, "f.tar.zst", "../outside").returncode != 0
    assert stubs.run("archive-final", ws, out, "f.tar.zst", "/etc/passwd").returncode != 0

    (ws / ".build-out").mkdir()
    (ws / ".build-out/x").write_text("x")
    huge = 1 << 62
    res = stubs.run("archive-final", ws, out, "f.tar.zst", ".build-out", "--reserve-bytes", huge)
    assert res.returncode == 1
    assert "skipping the final archive" in res.stdout


# ── scratch mount / drop ────────────────────────────────────────────


def _install_scratch_stubs(tmp_path, mounted=False, mount_rc=0):
    bin_dir = tmp_path / "bin"
    state = tmp_path / "mounted.flag"
    if mounted:
        state.write_text("1")
    for name, body in (
        ("sudo", 'exec "$@"\n'),
        ("mountpoint", f'[ -f "{state}" ]\n'),
        ("mkfs.ext4", 'echo "mkfs.ext4:$*" >> "$STUB_LOG"\n'),
        ("mkfs.xfs", 'echo "mkfs.xfs:$*" >> "$STUB_LOG"\n'),
        (
            "mount",
            f'echo "mount:$*" >> "$STUB_LOG"\n'
            f'if [ {mount_rc} -ne 0 ]; then exit {mount_rc}; fi\n'
            f'touch "{state}"\n',
        ),
        ("umount", f'echo "umount:$*" >> "$STUB_LOG"\nrm -f "{state}"\n'),
        ("chown", 'echo "chown:$*" >> "$STUB_LOG"\n'),
    ):
        p = bin_dir / name
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(0o755)
    return bin_dir, tmp_path / "stub-log.jsonl", state


def test_scratch_mount_and_drop_lifecycle(stubs, tmp_path):
    _bin, log, state = _install_scratch_stubs(tmp_path)
    mount_dir = tmp_path / "cache" / "buildstream"
    image = tmp_path / "cache" / "buildstream.img"

    res = stubs.run("scratch-mount", mount_dir, "--size", "64G", "--fstype", "ext4")
    assert res.returncode == 0, res.stderr
    assert mount_dir.is_dir()
    assert image.is_file()
    assert image.stat().st_size == 64 * 1024**3
    assert state.exists()
    events = log.read_text().splitlines()
    assert any(line.startswith("mkfs.ext4:-F -m 0 -q ") for line in events)
    assert any(line.startswith("mount:-o loop ") for line in events)

    # Idempotent when already mounted.
    before = len(events)
    assert stubs.run("scratch-mount", mount_dir).returncode == 0
    assert len(log.read_text().splitlines()) == before

    # scratch-drop unmounts and removes the sparse image file.
    drop = stubs.run("scratch-drop", mount_dir)
    assert drop.returncode == 0, drop.stderr
    assert not state.exists()
    assert not image.exists()
    assert any(line.startswith("umount:") for line in log.read_text().splitlines())

    # Idempotent when already dropped.
    assert stubs.run("scratch-drop", mount_dir).returncode == 0


def test_scratch_mount_cleans_image_when_mount_fails(stubs, tmp_path):
    _install_scratch_stubs(tmp_path, mount_rc=1)
    mount_dir = tmp_path / "cache" / "buildstream"
    image = tmp_path / "cache" / "custom.img"

    res = stubs.run("scratch-mount", mount_dir, "--image", image, "--fstype", "xfs")
    assert res.returncode != 0
    assert not image.exists()


def test_multirunner_build_jobs_use_cas_transport():
    workflow = SCRIPT_PATH.parent.parent / ".github" / "workflows" / "multirunner-build.yml"
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    for job_name in ("build_core", "build_core_overflow", "build_deps", "build_early"):
        for step in jobs[job_name]["steps"]:
            run = step.get("run", "")
            assert "ghcr.io/" not in run, f"{job_name} / {step.get('name')} hand-builds a GHCR ref"
            assert "podman stop" not in run, f"{job_name} / {step.get('name')} stops builders inline"
            assert "oras push" not in run, f"{job_name} / {step.get('name')} pushes CAS inline"
            assert "oras manifest fetch" not in run or step.get("id") == "cache_check", (
                f"{job_name} / {step.get('name')} checks manifest inline instead of cas_transport exists"
            )


def _tar_stream(entries):
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for info, data in entries:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    buf.seek(0)
    return buf


def test_extract_final_tar_refuses_to_write_through_symlink(tmp_path):
    import tarfile

    outside = tmp_path / "outside"
    outside.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    link = tarfile.TarInfo("x")
    link.type = tarfile.SYMTYPE
    link.linkname = str(outside)
    evil = tarfile.TarInfo("x/evil")
    evil.size = 4
    stream = _tar_stream([(link, None), (evil, b"evil")])
    with pytest.raises(SystemExit, match="symlink"):
        cas_transport._extract_final_tar(stream, str(staging))
    assert not (outside / "evil").exists()


def test_extract_final_tar_refuses_hardlink_through_symlink(tmp_path):
    import tarfile

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("secret")
    staging = tmp_path / "staging"
    staging.mkdir()
    link = tarfile.TarInfo("x")
    link.type = tarfile.SYMTYPE
    link.linkname = str(outside)
    hard = tarfile.TarInfo("h")
    hard.type = tarfile.LNKTYPE
    hard.linkname = "x/f"
    stream = _tar_stream([(link, None), (hard, None)])
    with pytest.raises(SystemExit, match="symlink"):
        cas_transport._extract_final_tar(stream, str(staging))
    assert not (staging / "h").exists()
