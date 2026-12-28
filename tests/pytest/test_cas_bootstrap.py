"""Tests for scripts/cas_bootstrap.py.

Offline: the registry is replaced by fake `fetch_manifest` and `opener`
functions, and the archives are small tar files. The extraction tests need
a real `zstd` and are skipped without it.
"""

import argparse
import base64
import hashlib
import http.server
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.error
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
_spec = importlib.util.spec_from_file_location("cas_bootstrap", SCRIPTS / "cas_bootstrap.py")
cas_bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cas_bootstrap)

REAL_PULL_TOKEN = cas_bootstrap.pull_token

REF = "ghcr.io/tuna-os/tromso/cache-tromso-core:latest"
MEDIA_TYPE = "application/vnd.buildstream.cas.tar.zst"


def sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def manifest_for(data, created="2026-11-24T10:32:14Z"):
    return {
        "layers": [{"mediaType": MEDIA_TYPE, "digest": sha256(data), "size": len(data)}],
        "annotations": {"org.opencontainers.image.created": created},
    }


class FakeResponse(io.BytesIO):
    def __init__(self, data, status):
        super().__init__(data)
        self.status = status


def fake_registry(data, cut_after=None, ignore_range=False):
    """An opener that serves `data`, honours Range, and can cut each response."""
    requests = []

    def opener(request, timeout=None):
        start = 0
        header = request.get_header("Range")
        requests.append(header)
        if header and not ignore_range:
            start = int(header.removeprefix("bytes=").rstrip("-"))
        body = data[start:]
        if cut_after is not None:
            body = body[:cut_after]
        return FakeResponse(body, 206 if header and not ignore_range else 200)

    opener.requests = requests
    return opener


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(cas_bootstrap, "pull_token", lambda *a, **k: "token")


def pull_args(**overrides):
    values = {"auth_file": None, "keep_archives": False, "reserve_gib": 0}
    values.update(overrides)
    return argparse.Namespace(**values)


def test_split_ref():
    assert cas_bootstrap.split_ref(REF) == ("ghcr.io", "tuna-os/tromso/cache-tromso-core", "latest")


def test_stage_refs_use_the_transport_reference_format():
    args = argparse.Namespace(
        repository="Tuna-OS/Brussels", image_name="brussels", arch_suffix="-aarch64", tag="latest", stage=[]
    )
    assert cas_bootstrap.stage_refs(args) == [
        ("core", "ghcr.io/tuna-os/brussels/cache-brussels-aarch64-core:latest")
    ]


def test_cas_layer_needs_the_cas_media_type():
    assert cas_bootstrap.cas_layer(manifest_for(b"abc")) == (sha256(b"abc"), 3)
    with pytest.raises(SystemExit):
        cas_bootstrap.cas_layer({"layers": [{"mediaType": "application/x-other", "digest": "x", "size": 1}]})


def test_download_verifies_the_digest(tmp_path):
    data = b"cas-archive-bytes" * 100
    target = tmp_path / "blob"
    cas_bootstrap.download(REF, sha256(data), len(data), target, opener=fake_registry(data))
    assert target.read_bytes() == data
    assert not Path(f"{target}.part").exists()


def test_download_resumes_a_partial_file(tmp_path):
    data = bytes(range(256)) * 40
    target = tmp_path / "blob"
    Path(f"{target}.part").write_bytes(data[:1000])
    opener = fake_registry(data)
    cas_bootstrap.download(REF, sha256(data), len(data), target, opener=opener)
    assert target.read_bytes() == data
    assert opener.requests == ["bytes=1000-"]


def test_download_continues_after_cut_connections(tmp_path):
    data = bytes(range(256)) * 40
    target = tmp_path / "blob"
    opener = fake_registry(data, cut_after=3000)
    cas_bootstrap.download(REF, sha256(data), len(data), target, opener=opener, pause=lambda s: None)
    assert target.read_bytes() == data
    assert opener.requests[:3] == [None, "bytes=3000-", "bytes=6000-"]


def test_download_retries_http_errors(tmp_path):
    data = b"x" * 5000
    good = fake_registry(data)
    calls = []

    def opener(request, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.HTTPError(request.full_url, 502, "bad gateway", {}, None)
        return good(request)

    target = tmp_path / "blob"
    cas_bootstrap.download(REF, sha256(data), len(data), target, opener=opener, pause=lambda s: None)
    assert target.read_bytes() == data


def test_download_rejects_a_wrong_digest_and_removes_the_file(tmp_path):
    data = b"tampered" * 10
    target = tmp_path / "blob"
    with pytest.raises(SystemExit, match="digest mismatch"):
        cas_bootstrap.download(REF, sha256(b"expected"), len(data), target, opener=fake_registry(data))
    assert not target.exists()
    assert not Path(f"{target}.part").exists()


def test_download_refuses_a_server_that_ignores_range(tmp_path):
    data = b"y" * 4000
    target = tmp_path / "blob"
    Path(f"{target}.part").write_bytes(data[:100])
    with pytest.raises(SystemExit, match="ignored Range"):
        cas_bootstrap.download(
            REF, sha256(data), len(data), target, opener=fake_registry(data, ignore_range=True)
        )


BLOB = b"blob"
BLOB_HEX = hashlib.sha256(BLOB).hexdigest()
BLOB_OBJECT = f"cas/objects/{BLOB_HEX[:2]}/{BLOB_HEX[2:]}"


def make_archive(tmp_path, objects=None):
    """A zstd tar of a tiny cache tree, with one path the filter must drop.

    `objects` maps a CAS object path to its content; the default is one
    object whose content matches its name.
    """
    tree = tmp_path / "tree"
    for name, content in (objects or {BLOB_OBJECT: BLOB}).items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_bytes(content)
    (tree / "artifacts/refs/tromso/x").mkdir(parents=True)
    (tree / "artifacts/refs/tromso/x/key").write_text("ref")
    (tree / "sources").mkdir()
    (tree / "sources/big").write_text("not wanted")
    plain = tmp_path / "cas.tar"
    with tarfile.open(plain, "w") as tar:
        tar.add(tree, arcname=".")
    packed = tmp_path / "cas.tar.zst"
    subprocess.run(["zstd", "-q", "-f", str(plain), "-o", str(packed)], check=True)
    return packed.read_bytes()


needs_zstd = pytest.mark.skipif(not shutil.which("zstd"), reason="needs zstd")


@needs_zstd
def test_pull_stage_seeds_then_skips(tmp_path, monkeypatch):
    data = make_archive(tmp_path)
    cache = tmp_path / "cache"
    cache.mkdir()
    downloads = []

    def fake_download(reference, digest, size, target, auth_file=None):
        downloads.append(reference)
        Path(target).write_bytes(data)
        return 1.0

    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: manifest_for(data))
    monkeypatch.setattr(cas_bootstrap, "download", fake_download)

    row = cas_bootstrap.pull_stage(REF, "core", cache, pull_args())
    assert row["status"].startswith("seeded")
    assert (cache / BLOB_OBJECT).read_bytes() == BLOB
    assert (cache / "artifacts/refs/tromso/x/key").read_text() == "ref"
    assert not (cache / "sources").exists(), "the transport filter must apply"
    stamp = json.loads((cache / ".cas-bootstrap/core.json").read_text())
    assert stamp["digest"] == sha256(data)
    assert stamp["ref"] == REF
    assert not list((cache / ".cas-bootstrap").glob("*.tar.zst")), "archive is removed by default"

    row = cas_bootstrap.pull_stage(REF, "core", cache, pull_args())
    assert row["status"] == "already seeded"
    assert downloads == [REF], "a seeded digest must not be downloaded again"


@needs_zstd
def test_pull_stage_reseeds_when_the_published_digest_changes(tmp_path, monkeypatch):
    data = make_archive(tmp_path)
    cache = tmp_path / "cache"
    (cache / ".cas-bootstrap").mkdir(parents=True)
    (cache / ".cas-bootstrap/core.json").write_text(json.dumps({"digest": "sha256:old"}))
    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: manifest_for(data))
    monkeypatch.setattr(
        cas_bootstrap, "download", lambda ref, digest, size, target, auth=None: Path(target).write_bytes(data)
    )
    row = cas_bootstrap.pull_stage(REF, "core", cache, pull_args(keep_archives=True))
    assert row["status"].startswith("seeded")
    assert len(list((cache / ".cas-bootstrap").glob("*.tar.zst"))) == 1


@needs_zstd
def test_pull_stage_drops_a_damaged_object_from_a_verified_archive(tmp_path, monkeypatch):
    # The layer digest proves the download, not the objects CI packed: an
    # archive can carry a truncated object on (tuna-os/bst-ci#132).
    data = make_archive(tmp_path, {BLOB_OBJECT: BLOB[:2]})
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: manifest_for(data))
    monkeypatch.setattr(
        cas_bootstrap, "download", lambda ref, digest, size, target, auth=None: Path(target).write_bytes(data)
    )
    row = cas_bootstrap.pull_stage(REF, "core", cache, pull_args())
    assert row["status"].startswith("seeded")
    assert not (cache / BLOB_OBJECT).exists(), "a damaged object must not be seeded"
    assert (cache / "artifacts/refs/tromso/x/key").read_text() == "ref"


def test_pull_needs_zstd_and_not_tar(tmp_path, monkeypatch):
    # README: "It needs Python 3 and `zstd`." The extraction is cas_transport.untar.
    monkeypatch.setattr(cas_bootstrap.shutil, "which", lambda tool: None if tool == "tar" else f"/bin/{tool}")
    monkeypatch.setattr(cas_bootstrap, "stage_refs", lambda args: [])
    assert cas_bootstrap.command_pull(argparse.Namespace(cache_dir=str(tmp_path / "cache"))) == 0
    monkeypatch.setattr(cas_bootstrap.shutil, "which", lambda tool: None)
    with pytest.raises(SystemExit, match="zstd is required"):
        cas_bootstrap.command_pull(argparse.Namespace(cache_dir=str(tmp_path / "cache")))


def test_pull_stage_refuses_when_the_disk_is_too_small(tmp_path, monkeypatch):
    data = b"z" * 100
    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: manifest_for(data))
    monkeypatch.setattr(
        cas_bootstrap.shutil, "disk_usage", lambda path: argparse.Namespace(free=50, total=100, used=50)
    )
    with pytest.raises(SystemExit, match="free in"):
        cas_bootstrap.pull_stage(REF, "core", tmp_path, pull_args())


def test_pull_stage_explains_a_missing_or_private_package(tmp_path, monkeypatch):
    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: None)
    with pytest.raises(SystemExit, match="read:packages"):
        cas_bootstrap.pull_stage(REF, "core", tmp_path, pull_args())


def test_count_states_ignores_log_noise():
    lines = [
        "[--:--:--] START   Loading elements",
        "core/a.bst||cached",
        "core/b.bst||buildable",
        "freedesktop-sdk.bst:components/c.bst||waiting",
        "core/d.bst||cached",
        "",
    ]
    assert cas_bootstrap.count_states(lines) == {"cached": 2, "buildable": 1, "waiting": 1}


def test_states_command_prints_the_share(tmp_path, capsys):
    report = tmp_path / "show.txt"
    report.write_text("a.bst||cached\nb.bst||cached\nc.bst||cached\nd.bst||buildable\n")
    assert cas_bootstrap.main(["states", str(report)]) == 0
    assert "3 of 4 elements are in the local cache (75%), 1 to build" in capsys.readouterr().out


def test_the_script_has_no_push_path():
    """A developer machine must never write to the shared cache."""
    source = (SCRIPTS / "cas_bootstrap.py").read_text()
    assert "cas_transport.push" not in source
    assert "cas_transport.archive" not in source
    assert '"oras"' not in source
    assert source.count("scope=repository:") == 1
    assert "scope=repository:{name}:pull" in source
    with pytest.raises(SystemExit):
        cas_bootstrap.main(["push", "x"])


@needs_zstd
def test_pull_stage_seeds_every_shard_of_a_sharded_archive(tmp_path, monkeypatch):
    second_blob = b"second shard"
    second_hex = hashlib.sha256(second_blob).hexdigest()
    second_object = f"cas/objects/{second_hex[:2]}/{second_hex[2:]}"

    first = make_archive(tmp_path / "a")
    tree = tmp_path / "b" / "tree"
    (tree / second_object).parent.mkdir(parents=True)
    (tree / second_object).write_bytes(second_blob)
    plain = tmp_path / "b" / "cas.tar"
    with tarfile.open(plain, "w") as tar:
        tar.add(tree, arcname=".")
    subprocess.run(["zstd", "-q", "-f", str(plain), "-o", str(plain) + ".zst"], check=True)
    second = Path(str(plain) + ".zst").read_bytes()
    blobs = {sha256(first): first, sha256(second): second}
    manifest = {
        "layers": [
            {"mediaType": MEDIA_TYPE, "digest": d, "size": len(b)}
            for d, b in blobs.items()
        ]
    }
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: manifest)

    def fake_download(ref, digest, size, target, auth=None):
        return Path(target).write_bytes(blobs[digest])

    monkeypatch.setattr(cas_bootstrap, "download", fake_download)

    row = cas_bootstrap.pull_stage(REF, "core", cache, pull_args())

    assert row["status"].startswith("seeded")
    assert (cache / BLOB_OBJECT).read_bytes() == BLOB
    assert (cache / second_object).read_bytes() == second_blob
    assert row["size"] == len(first) + len(second)


# ── registry: token, manifest, list ───────────────────────────


class LoopbackRegistry:
    """A registry on 127.0.0.1 with a token endpoint and manifests.

    `manifests` maps a repository path (`owner/repo/name`) to a manifest
    dict, or to an int that is served as the HTTP status of the answer.
    """

    def __init__(self):
        registry = self
        self.manifests = {}
        self.token_status = 200
        self.requests = []  # (path, Authorization header)

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=b""):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                registry.requests.append((self.path, self.headers.get("Authorization")))
                if self.path.startswith("/token"):
                    if registry.token_status != 200:
                        return self.reply(registry.token_status)
                    return self.reply(200, json.dumps({"token": "t0k"}).encode())
                name = self.path.removeprefix("/v2/").partition("/manifests/")[0]
                answer = registry.manifests.get(name, 404)
                if isinstance(answer, int):
                    return self.reply(answer)
                return self.reply(200, json.dumps(answer).encode())

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ref(self, stage="core"):
        return f"{self.host}/tuna-os/tromso/cache-tromso-{stage}:latest"

    def name(self, stage="core"):
        return f"tuna-os/tromso/cache-tromso-{stage}"


@pytest.fixture
def loopback():
    reg = LoopbackRegistry()
    yield reg
    reg.server.shutdown()
    reg.server.server_close()


@pytest.fixture
def real_registry_calls(monkeypatch):
    monkeypatch.setattr(cas_bootstrap, "pull_token", REAL_PULL_TOKEN)


def test_pull_token_asks_for_pull_scope_only_and_sends_no_credential(loopback, real_registry_calls):
    assert cas_bootstrap.pull_token(loopback.host, "tuna-os/tromso/cache-tromso-core") == "t0k"
    [(path, authorization)] = loopback.requests
    assert path == (
        f"/token?service={loopback.host}&scope=repository:tuna-os/tromso/cache-tromso-core:pull"
    )
    assert authorization is None


def test_pull_token_sends_the_stored_credential_as_basic_with_an_auth_file(
    loopback, real_registry_calls, tmp_path
):
    credential = base64.b64encode(b"user:secret").decode()
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"auths": {loopback.host: {"auth": credential}}}))
    assert cas_bootstrap.pull_token(loopback.host, "o/r/n", str(auth_file)) == "t0k"
    [(path, authorization)] = loopback.requests
    assert authorization == f"Basic {credential}"
    assert path.endswith("scope=repository:o/r/n:pull")


def test_pull_token_does_not_read_stored_credentials_unless_asked(
    loopback, real_registry_calls, tmp_path, monkeypatch
):
    home = tmp_path / "home"
    (home / ".docker").mkdir(parents=True)
    credential = base64.b64encode(b"user:secret").decode()
    (home / ".docker/config.json").write_text(json.dumps({"auths": {loopback.host: {"auth": credential}}}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_CONFIG", str(home / ".docker"))
    cas_bootstrap.pull_token(loopback.host, "o/r/n")
    assert [authorization for _, authorization in loopback.requests] == [None]


def test_stored_auth_returns_the_credential_for_the_registry(tmp_path):
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"auths": {"https://ghcr.io": {"auth": "abc"}}}))
    assert cas_bootstrap.stored_auth(str(auth_file), "ghcr.io") == "abc"


@pytest.mark.parametrize(
    "content",
    [json.dumps({"auths": {"quay.io": {"auth": "abc"}}}), json.dumps({}), "not json", None],
    ids=["other registry", "no auths", "unreadable", "no file"],
)
def test_stored_auth_exits_when_the_file_has_no_credential(tmp_path, content):
    auth_file = tmp_path / "auth.json"
    if content is not None:
        auth_file.write_text(content)
    with pytest.raises(SystemExit, match="has no credential for ghcr.io"):
        cas_bootstrap.stored_auth(str(auth_file), "ghcr.io")


def test_fetch_manifest_returns_the_manifest_with_a_bearer_token(loopback, real_registry_calls):
    manifest = manifest_for(b"abc")
    loopback.manifests[loopback.name()] = manifest
    assert cas_bootstrap.fetch_manifest(loopback.ref()) == manifest
    token_request, manifest_request = loopback.requests
    assert token_request[1] is None
    assert manifest_request == (f"/v2/{loopback.name()}/manifests/latest", "Bearer t0k")


@pytest.mark.parametrize("status", [401, 403, 404])
def test_fetch_manifest_is_none_when_the_registry_has_no_readable_manifest(
    loopback, real_registry_calls, status
):
    loopback.manifests[loopback.name()] = status
    assert cas_bootstrap.fetch_manifest(loopback.ref()) is None


@pytest.mark.parametrize("status", [401, 403])
def test_fetch_manifest_is_none_when_the_token_is_refused(loopback, real_registry_calls, status):
    loopback.token_status = status
    assert cas_bootstrap.fetch_manifest(loopback.ref()) is None


@pytest.mark.parametrize("status", [500, 502])
def test_fetch_manifest_raises_other_http_errors(loopback, real_registry_calls, status):
    loopback.manifests[loopback.name()] = status
    with pytest.raises(urllib.error.HTTPError) as caught:
        cas_bootstrap.fetch_manifest(loopback.ref())
    assert caught.value.code == status


def list_args(stages, **overrides):
    values = {
        "repository": "tuna-os/tromso",
        "image_name": "tromso",
        "arch_suffix": "",
        "tag": "latest",
        "stage": stages,
        "auth_file": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_command_list_prints_one_five_column_row_per_stage(monkeypatch, capsys):
    data = b"a" * 1024
    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: manifest_for(data))
    args = list_args(["core", "chunk0-cmake"])
    assert cas_bootstrap.command_list(args) == 0
    rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    assert rows == [
        [
            stage,
            "0.0 GiB",
            "2026-11-24T10:32:14Z",
            f"ghcr.io/tuna-os/tromso/cache-tromso-{stage}:latest",
            sha256(data),
        ]
        for stage in ("core", "chunk0-cmake")
    ]


def test_command_list_defaults_to_the_core_stage(monkeypatch, capsys):
    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: manifest_for(b"x"))
    assert cas_bootstrap.command_list(list_args([])) == 0
    assert capsys.readouterr().out.startswith("core\t")


def test_command_list_prints_a_dash_when_the_manifest_has_no_created_annotation(monkeypatch, capsys):
    manifest = {"layers": manifest_for(b"x")["layers"]}
    monkeypatch.setattr(cas_bootstrap, "fetch_manifest", lambda ref, auth=None: manifest)
    assert cas_bootstrap.command_list(list_args(["core"])) == 0
    assert capsys.readouterr().out.split("\t")[2] == "-"


def test_command_list_exits_1_when_a_stage_is_missing(monkeypatch, capsys):
    manifests = {"core": manifest_for(b"x")}
    monkeypatch.setattr(
        cas_bootstrap,
        "fetch_manifest",
        lambda ref, auth=None: manifests.get(ref.split("cache-tromso-")[1][:-7]),
    )
    assert cas_bootstrap.command_list(list_args(["core", "nope"])) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("core\t0.0 GiB\t")
    assert lines[1] == "nope\t-\t-\tghcr.io/tuna-os/tromso/cache-tromso-nope:latest\tno readable manifest"


def test_list_command_line_reaches_the_registry_end_to_end(
    loopback, real_registry_calls, monkeypatch, capsys
):
    loopback.manifests[loopback.name()] = manifest_for(b"abc")
    monkeypatch.setattr(cas_bootstrap.cas_transport, "ref", lambda *a, **k: loopback.ref())
    assert cas_bootstrap.main(["list", "tuna-os/tromso", "tromso"]) == 0
    assert capsys.readouterr().out.split("\t")[4].strip() == sha256(b"abc")
    loopback.manifests[loopback.name()] = 404
    assert cas_bootstrap.main(["list", "tuna-os/tromso", "tromso"]) == 1


# ── extract failures ──────────────────────────────────────────


@needs_zstd
def test_extract_exits_when_zstd_fails_on_a_damaged_archive(tmp_path, capsys):
    archive = tmp_path / "bad.tar.zst"
    archive.write_bytes(b"this is not a zstd frame")
    cache = tmp_path / "cache"
    cache.mkdir()
    with pytest.raises(SystemExit, match="extraction of .* failed"):
        cas_bootstrap.extract(archive, cache)
    assert not any(cache.iterdir())


@needs_zstd
def test_extract_exits_with_the_zstd_exit_code_when_the_tar_is_complete(tmp_path, monkeypatch):
    """zstd can fail after it wrote a whole tar (a bad checksum at the end)."""
    archive = tmp_path / "cas.tar.zst"
    archive.write_bytes(make_archive(tmp_path))
    real_popen = subprocess.Popen

    def failing_zstd(command, **kwargs):
        process = real_popen(command, **kwargs)
        wait = process.wait
        process.wait = lambda *a, **k: (wait(*a, **k), 1)[1]
        return process

    monkeypatch.setattr(cas_bootstrap.subprocess, "Popen", failing_zstd)
    cache = tmp_path / "cache"
    cache.mkdir()
    with pytest.raises(SystemExit, match=r"zstd exit code: 1"):
        cas_bootstrap.extract(archive, cache)


@needs_zstd
def test_extract_exits_when_the_tar_is_truncated(tmp_path):
    plain = tmp_path / "cas.tar"
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "sources").mkdir()
    (tree / "sources/big").write_bytes(b"x" * 50_000)
    (tree / "refs").write_text("ref")
    with tarfile.open(plain, "w") as tar:
        tar.add(tree, arcname=".")
    plain.write_bytes(plain.read_bytes()[:800])  # cut inside the first member
    packed = tmp_path / "cut.tar.zst"
    subprocess.run(["zstd", "-q", "-f", str(plain), "-o", str(packed)], check=True)
    cache = tmp_path / "cache"
    cache.mkdir()
    with pytest.raises(SystemExit, match="extraction of .* failed"):
        cas_bootstrap.extract(packed, cache)


@needs_zstd
def test_extract_exits_when_the_tar_is_cut_inside_a_cas_object(tmp_path):
    plain = tmp_path / "cas.tar"
    big = b"o" * 50_000
    name = hashlib.sha256(big).hexdigest()
    tree = tmp_path / "tree"
    (tree / "cas/objects" / name[:2]).mkdir(parents=True)
    (tree / "cas/objects" / name[:2] / name[2:]).write_bytes(big)
    with tarfile.open(plain, "w") as tar:
        tar.add(tree, arcname=".")
    plain.write_bytes(plain.read_bytes()[:3000])
    packed = tmp_path / "cut.tar.zst"
    subprocess.run(["zstd", "-q", "-f", str(plain), "-o", str(packed)], check=True)
    cache = tmp_path / "cache"
    cache.mkdir()
    with pytest.raises(SystemExit, match="extraction of .* failed"):
        cas_bootstrap.extract(packed, cache)
    assert not (cache / "cas/objects" / name[:2] / name[2:]).exists()
