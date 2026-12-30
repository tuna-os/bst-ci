"""Tests for scripts/element_cache.py (bst-ci#187).

Artifacts and Directory messages are written here with a small protobuf
encoder, so no BuildStream or protobuf module is needed. The round trip uses
the real `zstd` and skips without it. Registry access is replaced by fakes.
"""

import email.message
import functools
import hashlib
import http.server
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
_spec = importlib.util.spec_from_file_location("element_cache", SCRIPTS / "element_cache.py")
ec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ec)
import cas_untar  # noqa: E402

BASE = "ghcr.io/tuna-os/brussels/bst-cache-brussels"


# ── a minimal protobuf writer ──


def varint(n):
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def field_bytes(number, payload):
    return varint(number << 3 | 2) + varint(len(payload)) + payload


def field_int(number, value):
    return varint(number << 3) + varint(value)


def pb_digest(content):
    return field_bytes(1, hashlib.sha256(content).hexdigest().encode()) + field_int(2, len(content))


def store(cache, content):
    """Put `content` in the cache's CAS; return its serialized Digest."""
    h = hashlib.sha256(content).hexdigest()
    path = cache / "cas" / "objects" / h[:2] / h[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return pb_digest(content)


def make_artifact(cache, project, element, key, *, success=True, weak=None, skip_object=None, log=True):
    """Write an artifact with one file in a subdirectory; return its object hashes."""
    contents = {
        "file": f"{element} payload".encode(),
        "meta": b"low",
        "high": b"high",
        "pub": b"public",
        "log": b"log",
    }
    hashes = {name: hashlib.sha256(c).hexdigest() for name, c in contents.items()}
    file_node = field_bytes(1, b"payload.txt") + field_bytes(2, store(cache, contents["file"]))
    subdir = field_bytes(1, file_node)
    subdir_digest = store(cache, subdir)
    root = field_bytes(2, field_bytes(1, b"usr") + field_bytes(2, subdir_digest))
    root_digest = store(cache, root)
    hashes["subdir"] = hashlib.sha256(subdir).hexdigest()
    hashes["root"] = hashlib.sha256(root).hexdigest()
    artifact = (
        field_int(2, 1 if success else 0)
        + field_bytes(5, key.encode())
        + field_bytes(8, root_digest)
        + field_bytes(10, store(cache, contents["pub"]))
        + field_bytes(11, field_bytes(1, b"build.log") + field_bytes(2, store(cache, contents["log"])))
        + field_bytes(12, pb_digest(b"buildtree not stored"))
        + field_bytes(14, store(cache, contents["meta"]))
        + field_bytes(15, store(cache, contents["high"]))
    )
    refs = cache / "artifacts" / "refs" / project / element
    refs.mkdir(parents=True, exist_ok=True)
    (refs / key).write_bytes(artifact)
    if weak:
        (refs / weak).write_bytes(artifact)
    if log:
        logs = cache / "logs" / project / element
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"{key[:8]}-build.20261214-000000.log").write_text("built\n")
    if skip_object:
        h = hashes[skip_object]
        (cache / "cas" / "objects" / h[:2] / h[2:]).unlink()
    return hashes


KEY_A = "a" * 64
KEY_B = "b" * 64
WEAK_A = "c" * 64


def test_ref_names_a_separate_package():
    assert ec.ref("Tuna-OS/Brussels", "brussels", "") == "ghcr.io/tuna-os/brussels/bst-cache-brussels"
    assert ec.ref("tuna-os/ohio", "ohio", "-aarch64").endswith("/bst-cache-ohio-aarch64")


def test_fields_reads_varints_and_bytes():
    message = field_int(2, 300) + field_bytes(5, b"hello")
    assert list(ec.fields(message)) == [(2, 300), (5, b"hello")]


def test_fields_refuses_truncated_input():
    with pytest.raises(ValueError):
        list(ec.fields(field_bytes(5, b"hello")[:-2]))


@pytest.mark.parametrize("message", [bytes([0x09, 1, 2]), bytes([0x0D, 1])])
def test_fields_refuses_truncated_fixed_width_input(message):
    with pytest.raises(ValueError, match="truncated field"):
        list(ec.fields(message))


def test_artifact_objects_walks_the_files_tree_and_metadata(tmp_path):
    hashes = make_artifact(tmp_path, "p", "e", KEY_A)
    artifact = (tmp_path / "artifacts/refs/p/e" / KEY_A).read_bytes()
    found = {Path(p).parent.name + Path(p).name for p in ec.artifact_objects(tmp_path, artifact)}
    assert found == set(hashes.values())


def test_artifact_objects_reports_a_missing_object(tmp_path):
    make_artifact(tmp_path, "p", "e", KEY_A, skip_object="file")
    artifact = (tmp_path / "artifacts/refs/p/e" / KEY_A).read_bytes()
    with pytest.raises(ec.Incomplete):
        ec.artifact_objects(tmp_path, artifact)


def test_artifact_objects_refuses_a_failed_build(tmp_path):
    make_artifact(tmp_path, "p", "e", KEY_A, success=False)
    artifact = (tmp_path / "artifacts/refs/p/e" / KEY_A).read_bytes()
    with pytest.raises(ValueError, match="failed build"):
        ec.artifact_objects(tmp_path, artifact)


def test_the_empty_blob_need_not_be_on_disk(tmp_path):
    root = field_bytes(1, field_bytes(1, b"empty") + field_bytes(2, pb_digest(b"")))
    artifact = field_int(2, 1) + field_bytes(8, store(tmp_path, root))
    assert len(ec.artifact_objects(tmp_path, artifact)) == 1


def test_built_here_needs_the_build_log(tmp_path):
    make_artifact(tmp_path, "p", "built", KEY_A)
    make_artifact(tmp_path, "p", "pulled", KEY_B, log=False)
    assert ec.built_here(tmp_path, f"artifacts/refs/p/built/{KEY_A}")
    assert not ec.built_here(tmp_path, f"artifacts/refs/p/pulled/{KEY_B}")


def test_read_keys_takes_bare_keys_and_pairs(tmp_path):
    f = tmp_path / "keys"
    f.write_text(f"{KEY_A}\nelement/x.bst={KEY_B}\nnot-a-key\n\n")
    assert ec.read_keys(f) == {KEY_A, KEY_B}
    assert ec.read_keys(tmp_path / "absent") == set()


class FakePusher:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def __call__(self, reference, path):
        self.calls.append((reference, Path(path).stat().st_size))
        return self.ok


def test_push_sends_planned_artifacts_built_here(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "built", KEY_A)
    make_artifact(cache, "p", "pulled", KEY_B, log=False)
    pusher = FakePusher()
    pushed, skipped = ec.push(cache, BASE, {KEY_A, KEY_B}, tags=set(), pusher=pusher)
    assert (pushed, skipped) == (1, 0)
    assert [c[0] for c in pusher.calls] == [f"{BASE}:{KEY_A}"]


def test_push_sends_own_keys_even_without_a_build_log(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "restored", KEY_B, log=False)
    pusher = FakePusher()
    assert ec.push(cache, BASE, {KEY_B}, own_keys={KEY_B}, tags=set(), pusher=pusher) == (1, 0)


def test_push_leaves_out_unplanned_and_already_pushed_keys(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "public", KEY_A)
    make_artifact(cache, "p", "there", KEY_B)
    pusher = FakePusher()
    assert ec.push(cache, BASE, {KEY_B}, tags={KEY_B}, pusher=pusher) == (0, 0)
    assert pusher.calls == []


def test_push_skips_an_incomplete_artifact_with_a_warning(tmp_path, capsys):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "e", KEY_A, skip_object="meta")
    assert ec.push(cache, BASE, {KEY_A}, tags=set(), pusher=FakePusher()) == (0, 1)
    assert "::warning::" in capsys.readouterr().out


def test_push_never_sends_a_failed_build(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "e", KEY_A, success=False)
    pusher = FakePusher()
    assert ec.push(cache, BASE, {KEY_A}, tags=set(), pusher=pusher) == (0, 0)
    assert pusher.calls == []


def test_a_failed_push_is_a_warning_and_is_retried_later(tmp_path, capsys):
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    make_artifact(cache, "p", "e", KEY_A)
    assert ec.push(cache, BASE, {KEY_A}, state=state, tags=set(), pusher=FakePusher(ok=False)) == (0, 1)
    assert "::warning::" in capsys.readouterr().out
    assert ec.push(cache, BASE, {KEY_A}, state=state, tags=set(), pusher=FakePusher()) == (1, 0)
    # The state file now names it, so a third pass sends nothing.
    pusher = FakePusher()
    assert ec.push(cache, BASE, {KEY_A}, state=state, tags=set(), pusher=pusher) == (0, 0)
    assert pusher.calls == []


def test_push_without_a_tag_list_sends_nothing(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "e", KEY_A)
    monkeypatch.setattr(ec, "remote_tags", lambda base: None)
    pusher = FakePusher()
    assert ec.push(cache, BASE, {KEY_A}, pusher=pusher) == (0, 1)
    assert pusher.calls == []


def test_watch_pushes_until_the_stop_file_then_once_more(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    stop = tmp_path / "stop"
    monkeypatch.setattr(ec, "remote_tags", lambda base: set())
    sent = []
    monkeypatch.setattr(ec, "oras_push", lambda reference, path: sent.append(reference) or True)
    passes = []

    def sleep(_seconds):
        passes.append(1)
        if len(passes) == 1:
            make_artifact(cache, "p", "late", KEY_B)
        else:
            stop.touch()

    make_artifact(cache, "p", "early", KEY_A)
    totals = ec.watch(cache, BASE, {KEY_A, KEY_B}, set(), tmp_path / "state", stop, interval=0, sleep=sleep)
    assert totals == (2, 0)
    assert sent == [f"{BASE}:{KEY_A}", f"{BASE}:{KEY_B}"]


@pytest.mark.skipif(shutil.which("zstd") is None, reason="needs zstd")
def test_bundle_round_trip_gives_a_complete_artifact(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "e", KEY_A, weak=WEAK_A)
    out = tmp_path / "bundle.tar.zst"
    with open(out, "wb") as f:
        members = ec.bundle(cache, f"artifacts/refs/p/e/{KEY_A}", f)
    assert members == 2 + 7  # two refs, seven objects
    data = subprocess.run(["zstd", "-d", "-c", str(out)], capture_output=True, check=True).stdout
    fresh = tmp_path / "fresh"
    cas_untar.extract(io.BytesIO(data), str(fresh))
    assert set(ec.local_refs(fresh)) == {KEY_A, WEAK_A}
    artifact = (fresh / "artifacts/refs/p/e" / KEY_A).read_bytes()
    assert len(ec.artifact_objects(fresh, artifact)) == 7
    # Only the element's own data travels: no logs directory, no other refs.
    assert not (fresh / "logs").exists()


def test_bundle_layer_needs_the_bundle_media_type():
    manifest = {"layers": [{"mediaType": ec.BUNDLE_MEDIA_TYPE, "digest": "sha256:" + "d" * 64, "size": 5}]}
    assert ec.bundle_layer(json.dumps(manifest)) == ("sha256:" + "d" * 64, 5)
    with pytest.raises(ValueError):
        ec.bundle_layer(json.dumps({"layers": [{"mediaType": "other", "digest": "x", "size": 1}]}))


def test_pull_takes_only_absent_keys_and_reports_misses(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "local", KEY_A)
    asked = []

    def puller(cache_dir, base, key):
        asked.append(key)
        make_artifact(Path(cache_dir), "p", "pulled", key)
        return None

    missing = tmp_path / "missing"
    hits, misses = ec.pull(cache, BASE, {KEY_A, KEY_B, WEAK_A}, missing, tags={KEY_B}, puller=puller)
    assert (hits, misses) == (1, 1)
    assert asked == [KEY_B]
    assert missing.read_text() == WEAK_A + "\n"


def test_pull_counts_a_failed_bundle_as_a_miss(tmp_path, capsys):
    hits, misses = ec.pull(
        tmp_path / "cache", BASE, {KEY_A}, tags={KEY_A}, puller=lambda c, b, k: "stream is wrong"
    )
    assert (hits, misses) == (0, 1)
    assert "::warning::" in capsys.readouterr().out


def test_pull_one_flags_a_bundle_without_the_ref(tmp_path, monkeypatch, capsys):
    manifest = {"layers": [{"mediaType": ec.BUNDLE_MEDIA_TYPE, "digest": "sha256:" + "d" * 64, "size": 5}]}
    monkeypatch.setattr(
        ec.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=json.dumps(manifest), stderr=""),
    )
    reason = ec.pull_one(tmp_path, BASE, KEY_A, restore_layer=lambda *a: None)
    assert reason == "empty bundle"
    assert "::error::" in capsys.readouterr().out


@pytest.mark.skipif(shutil.which("zstd") is None, reason="needs zstd")
def test_pull_writes_the_missing_file_when_the_token_endpoint_keeps_failing(tmp_path, monkeypatch):
    """The tag listing gets a token; every later token request fails (bst-ci#283)."""
    token_requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/token"):
                token_requests.append(self.path)
                if len(token_requests) > 1:
                    self.send_error(503)
                    return
                body = {"token": "t"}
            else:
                body = {"tags": [KEY_A, KEY_B]}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    manifest = {"layers": [{"mediaType": ec.BUNDLE_MEDIA_TYPE, "digest": "sha256:" + "d" * 64, "size": 5}]}
    monkeypatch.setattr(
        ec.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=json.dumps(manifest), stderr=""),
    )
    monkeypatch.setattr(
        ec.cas_transport,
        "restore_layer",
        functools.partial(ec.cas_transport.restore_layer, pause=lambda s: None),
    )
    plan = tmp_path / "plan"
    plan.write_text(f"{KEY_A}\n{KEY_B}\n")
    missing = tmp_path / "missing"
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"127.0.0.1:{server.server_address[1]}/tuna-os/brussels/bst-cache-brussels"
    try:
        argv = ["pull", str(tmp_path / "cache"), base, "--plan-keys", str(plan), "--missing", str(missing)]
        code = ec.main(argv)
    finally:
        server.shutdown()
        server.server_close()

    assert not code
    assert missing.read_text().split() == sorted([KEY_A, KEY_B])
    assert len(token_requests) > 3


class FakeResponse:
    def __init__(self, body, link=""):
        self.body = json.dumps(body).encode()
        self.headers = email.message.Message()
        if link:
            self.headers["Link"] = link

    def read(self, *a):
        body, self.body = self.body, b""
        return body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_remote_tags_follows_pages(monkeypatch):
    monkeypatch.setattr(ec.cas_transport, "pull_token", lambda *a: "t")
    pages = [
        FakeResponse({"tags": ["one"]}, '</v2/x/tags/list?n=1000&last=one>; rel="next"'),
        FakeResponse({"tags": ["two"]}),
    ]
    urls = []

    def opener(request, timeout):
        urls.append(request.full_url)
        return pages.pop(0)

    assert ec.remote_tags(BASE, opener=opener) == {"one", "two"}
    assert urls[1] == "https://ghcr.io/v2/x/tags/list?n=1000&last=one"


def test_remote_tags_of_a_new_package_is_empty(monkeypatch):
    monkeypatch.setattr(ec.cas_transport, "pull_token", lambda *a: "t")

    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 404, "not found", None, None)

    assert ec.remote_tags(BASE, opener=opener) == set()


def test_remote_tags_on_a_registry_error_is_none(monkeypatch, capsys):
    monkeypatch.setattr(ec.cas_transport, "pull_token", lambda *a: "t")

    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 500, "boom", None, None)

    assert ec.remote_tags(BASE, opener=opener) is None
    assert "::warning::" in capsys.readouterr().out


def test_cli_keys_writes_one_key_per_line(capsys):
    assert ec.main(["keys", f"a.bst={KEY_A}", "junk", KEY_B]) == 0
    assert capsys.readouterr().out == f"{KEY_A}\n{KEY_B}\n"


def test_own_keys_for_maps_names_through_the_plan(tmp_path):
    plan = tmp_path / "plan"
    plan.write_text(f"core/a.bst={KEY_A}\nleaf/b.bst={KEY_B}\n")
    assert ec.own_keys_for(plan, "core/a.bst other.bst") == {KEY_A}
    assert ec.own_keys_for(plan, "") == set()
