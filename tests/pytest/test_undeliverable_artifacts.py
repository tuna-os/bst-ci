"""A remote can list an artifact whose content it no longer has (bst-ci#239).

The index then answers "available", the pull finds no blob, and BuildStream
builds the element in whichever job needs it. These tests cover the three
parts that keep such an element out of the caller's final job, or save it
there: the content check of the planning query, the plan and stage lookup
that follow from it, and the element cache keys.
"""

import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bst_parallel_query as bpq  # noqa: E402
import cached_stages  # noqa: E402

_spec = importlib.util.spec_from_file_location("element_cache", SCRIPTS / "element_cache.py")
ec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ec)

# ── The planning query ──


class CASError(Exception):
    pass


class RpcError(Exception):
    def code(self):
        return self.args[0]


class Digest(types.SimpleNamespace):
    def CopyFrom(self, other):  # noqa: N802 - protobuf's name
        self.hash = other.hash


def d(name):
    return Digest(hash=name)


class Artifact:
    """Artifact proto: `ParseFromString` reads the fields from a dict."""

    def ParseFromString(self, data):  # noqa: N802 - protobuf's name
        self.__dict__.update(data)

    def HasField(self, name):  # noqa: N802 - protobuf's name
        return getattr(self, name, None) is not None


ARTIFACT = {
    "files": d("root"),
    "public_data": d("public"),
    "low_diversity_meta": d("low"),
    "high_diversity_meta": d("high"),
    "logs": [types.SimpleNamespace(digest=d("log"))],
}
BLOBS = {"proto", "root", "payload", "public", "low", "high", "log"}


class Remote:
    def __init__(self, blobs=(), index=None, error=None, find_error=None, url="https://cache"):
        self.blobs, self.index, self.error = set(blobs), index, error
        self.find_error, self.url = find_error, url
        self.local_cas_instance_name = self

    def __str__(self):
        return self.url

    def init(self):
        pass

    def fetch_blob(self, uris):
        assert uris == ["urn:p/e/key"]
        return types.SimpleNamespace(blob_digest=self.index) if self.index else None


class Cas:
    """The CASCache calls the check makes; no file content is downloaded."""

    def __init__(self):
        self._casd = types.SimpleNamespace(get_local_cas=lambda: self)

    def fetch_blobs(self, remote, digests):
        if remote.error:
            raise remote.error
        names = {x.hash for x in digests}
        assert not names & {"root", "payload"}, "no file content is downloaded"
        if names != {"proto"}:
            assert remote.find_error, "only the artifact proto is downloaded"
        if names - remote.blobs:
            raise CASError(f"{names - remote.blobs} not found")

    def open(self, digest, mode):
        import contextlib

        return contextlib.nullcontext(types.SimpleNamespace(read=lambda: ARTIFACT))

    def FetchTree(self, request):  # noqa: N802 - gRPC's name
        assert request.fetch_file_blobs is False
        if request.root_digest.hash not in request.instance_name.blobs:
            raise RpcError("NOT_FOUND")

    def required_blobs_for_directory(self, digest):
        yield digest
        yield d("payload")

    def missing_blobs(self, blobs, *, remote):
        if remote.find_error:
            raise remote.find_error
        return [b for b in blobs if b.hash not in remote.blobs]


@pytest.fixture
def check(monkeypatch):
    """`check(index_remotes, storage_remotes)` -> what the patched query says."""

    class ArtifactCache:
        def check_remotes_for_element(self, element):
            raise AssertionError("still the index-only check")

    class FetchTreeRequest:
        def __init__(self):
            self.root_digest = d("")

    for name, attributes in {
        "grpc": {
            "RpcError": RpcError,
            "StatusCode": types.SimpleNamespace(UNIMPLEMENTED="UNIMPLEMENTED"),
        },
        "buildstream": {},
        "buildstream._artifactcache": {
            "ArtifactCache": ArtifactCache,
            "REMOTE_ASSET_ARTIFACT_URN_TEMPLATE": "urn:{}",
        },
        "buildstream._exceptions": {"CASError": CASError},
        "buildstream._protos": {},
        "buildstream._protos.build": {},
        "buildstream._protos.build.buildgrid": {
            "local_cas_pb2": types.SimpleNamespace(FetchTreeRequest=FetchTreeRequest)
        },
        "buildstream._protos.buildstream": {},
        "buildstream._protos.buildstream.v2": {"artifact_pb2": types.SimpleNamespace(Artifact=Artifact)},
    }.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    assert bpq.patch_artifact_cache() is True

    def run(index, storage):
        cache = ArtifactCache()
        cache.cas = Cas()
        cache.get_remotes = lambda project, push: (index, storage)
        element = types.SimpleNamespace(
            _get_project=lambda: types.SimpleNamespace(name="p"),
            get_artifact_name=lambda: "p/e/key",
            _get_full_name=lambda: "junction.bst:e.bst",
        )
        return cache.check_remotes_for_element(element)

    return run


LISTED = d("proto")


def test_an_artifact_with_all_its_content_is_available(check):
    assert check([Remote(index=LISTED)], [Remote(BLOBS)]) is True


def test_an_artifact_no_index_lists_is_not_available(check):
    assert check([Remote(), Remote()], [Remote(BLOBS)]) is False
    assert check([], [Remote(BLOBS)]) is False


@pytest.mark.parametrize("evicted", sorted(BLOBS))
def test_a_listed_artifact_with_evicted_content_is_not_available(check, capsys, evicted):
    assert check([Remote(index=LISTED)], [Remote(BLOBS - {evicted})]) is False
    captured = capsys.readouterr()
    # stdout is plan-artifacts.txt, so the reason goes to stderr.
    assert captured.out == ""
    assert "junction.bst:e.bst" in captured.err and "cannot be pulled" in captured.err


def test_only_listed_elements_go_to_the_undeliverable_file(tmp_path, monkeypatch, request):
    out = tmp_path / "undeliverable.txt"
    monkeypatch.setenv("BST_CI_UNDELIVERABLE", str(out))
    check = request.getfixturevalue("check")
    assert out.read_text() == ""
    assert check([Remote(index=LISTED)], [Remote(BLOBS)]) is True
    assert check([Remote()], [Remote(BLOBS)]) is False
    assert out.read_text() == ""
    assert check([Remote(index=LISTED)], [Remote(BLOBS - {"payload"})]) is False
    assert out.read_text() == "junction.bst:e.bst\n"


def test_one_storage_remote_must_have_everything(check):
    # As in ArtifactCache.pull: the next remote is tried for the whole artifact.
    assert check([Remote(index=LISTED)], [Remote(BLOBS - {"payload"}), Remote(BLOBS)]) is True
    assert check([Remote(index=LISTED)], []) is False


def test_a_storage_error_counts_as_not_available(check):
    assert check([Remote(index=LISTED)], [Remote(BLOBS, error=RpcError("UNAVAILABLE"))]) is False


def no_find(blobs=BLOBS, url="https://no-find"):
    """A remote that serves blobs but answers 404 to FindMissingBlobs, as the
    public BuildStream caches do (bst-ci#244)."""
    return Remote(blobs, find_error=RpcError("UNIMPLEMENTED"), url=url)


def test_a_remote_without_find_missing_blobs_is_available_with_one_warning(check, capsys):
    # The file blobs cannot be asked for, so a missing one goes unnoticed.
    for blobs in (BLOBS, BLOBS, BLOBS - {"payload"}):
        assert check([Remote(index=LISTED)], [no_find(blobs)]) is True
    assert check([Remote(index=LISTED)], [no_find(url="https://other")]) is True
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 2, "one warning per remote, not per element"
    assert "https://no-find" in lines[0] and "https://other" in lines[1]
    assert all("file blobs were not checked" in line for line in lines)


@pytest.mark.parametrize("evicted", sorted(BLOBS - {"payload"}))
def test_a_remote_without_find_missing_blobs_must_serve_the_rest(check, capsys, evicted):
    assert check([Remote(index=LISTED)], [no_find(BLOBS - {evicted})]) is False
    assert "cannot be pulled" in capsys.readouterr().err


def test_a_mix_of_remotes_with_and_without_find_missing_blobs(check, capsys):
    index = [Remote(index=LISTED)]
    lacks_file = Remote(BLOBS - {"payload"}, url="https://find")
    assert check(index, [lacks_file, no_find()]) is True
    assert check(index, [no_find(BLOBS - {"high"}), Remote(BLOBS)]) is True
    assert "cannot be pulled" not in capsys.readouterr().err
    assert check(index, [lacks_file, no_find(BLOBS - {"high"})]) is False
    err = capsys.readouterr().err
    assert "https://find: 1 blobs missing, first payload" in err and "https://no-find: " in err


def test_another_find_missing_blobs_error_is_not_available(check):
    remote = Remote(BLOBS, find_error=RpcError("UNAVAILABLE"))
    assert check([Remote(index=LISTED)], [remote]) is False


def test_an_unknown_buildstream_keeps_its_own_check(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "buildstream", types.ModuleType("buildstream"))
    assert bpq.patch_artifact_cache() is False
    assert "index only" in capsys.readouterr().err


# ── The plan and the stage lookup ──


def _framed(name, key, build=()):
    deps = "\n".join(f"- {x}" for x in build) if build else "[]"
    return f"@@BSTCI@@{name}||wait||{key}||{deps}||[]@@END@@"


BOOTSTRAP = "freedesktop-sdk.bst:bootstrap/gcc.bst"
PLAN = [
    _framed(BOOTSTRAP, "1" * 64),
    _framed("core/glibc.bst", "2" * 64, [BOOTSTRAP]),
    _framed("leaf/a.bst", "3" * 64, ["core/glibc.bst"]),
    _framed("leaf/b.bst", "4" * 64, ["core/glibc.bst"]),
    _framed("oci/image.bst", "5" * 64, ["leaf/a.bst", "leaf/b.bst"]),
]


def plan(directory, states, strategy, lines=PLAN):
    directory.mkdir()
    (directory / "build-plan.txt").write_text("\n".join(lines) + "\n")
    (directory / "artifacts.txt").write_text("".join(f"{s} {n}\n" for n, s in states.items()))
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "ci-build-matrix.py"), "oci/image.bst", "2", "1"],
        cwd=directory,
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": "/usr/bin:/bin",
            "PLAN_STRATEGY": strategy,
            "PLAN_AVAILABILITY": str(directory / "artifacts.txt"),
        },
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("strategy", ["round_robin", "single_owner"])
def test_an_undeliverable_element_gets_a_job_when_every_other_stage_is_on_ghcr(tmp_path, strategy):
    # Brussels run 50918509114: the plan was not empty, and GHCR had all of it.
    before = plan(tmp_path / "before", {BOOTSTRAP: "available"}, strategy)
    ghcr = {before["core_key"], *before["cache_keys"].values()}

    def registry(cmd, **kwargs):
        return types.SimpleNamespace(returncode=0 if cmd[-1].rpartition(":")[2] in ghcr else 1)

    def jobs(data):
        """Elements that some job of this run gets."""
        stages = cached_stages.plan("ghcr.io/o/r/cache-i", data, run=registry)
        names = [] if stages["core_cached"] else data["core"].split()
        for chunk in stages["early_keys"] + stages["late_keys"]:
            names += data["matrix"][chunk].split()
        return names

    assert before["core"] and before["matrix"]
    assert jobs(before) == []
    # What the content check makes of the same remote.
    after = plan(tmp_path / "after", {BOOTSTRAP: "not cached"}, strategy)
    assert BOOTSTRAP in jobs(after)
    assert f"{BOOTSTRAP}={'1' * 64}\n" in (tmp_path / "after" / "plan-keys.txt").read_text()


def test_graph_keys_name_the_unplanned_elements_too(tmp_path):
    plan(tmp_path / "some", {BOOTSTRAP: "available"}, "single_owner")
    plan(
        tmp_path / "all",
        {line.split("||")[0].removeprefix("@@BSTCI@@"): "available" for line in PLAN},
        "single_owner",
    )
    for name in ("some", "all"):
        text = (tmp_path / name / "graph-keys.txt").read_text()
        assert f"{BOOTSTRAP}={'1' * 64}\n" in text
        # Only the final job builds the target, and it is no cache entry.
        assert text.count("\n") == 4 and "oci/image.bst" not in text
    assert BOOTSTRAP not in (tmp_path / "some" / "plan-keys.txt").read_text()


# ── The element cache ──

PLANNED, UNPLANNED, FOREIGN = "a" * 64, "b" * 64, "c" * 64
BASE = "ghcr.io/o/r/bst-cache-i"


def keys_file(path, *pairs):
    path.write_text("".join(f"{n}={k}\n" for n, k in pairs))
    return str(path)


def built(cache, name, key):
    """An artifact this job built: BuildStream left its build log."""
    # build_success, and nothing else to store.
    ref = cache / "artifacts" / "refs" / "p" / name / key
    log = cache / "logs" / "p" / name / f"{key[:8]}-build.20261217-000000.log"
    for path, content in ((ref, b"\x10\x01"), (log, b"built\n")):
        path.parent.mkdir(parents=True)
        path.write_bytes(content)


@pytest.mark.parametrize("command", ["push", "watch"])
def test_the_final_job_saves_the_unplanned_elements_it_built(tmp_path, monkeypatch, command):
    cache = tmp_path / "cache"
    for name, key in (("planned", PLANNED), ("unplanned", UNPLANNED), ("foreign", FOREIGN)):
        built(cache, name, key)
    pushed = []
    monkeypatch.setattr(ec, "remote_tags", lambda base: set())
    monkeypatch.setattr(ec, "oras_push", lambda reference, path: pushed.append(reference) or True)
    (tmp_path / "stop").touch()
    argv = [command, str(cache), BASE, "--plan-keys", keys_file(tmp_path / "plan", ("planned.bst", PLANNED))]
    if command == "watch":
        argv += ["--state", str(tmp_path / "state"), "--stop-file", str(tmp_path / "stop")]
    graph = keys_file(tmp_path / "graph", ("planned.bst", PLANNED), ("unplanned.bst", UNPLANNED))
    assert ec.main([*argv, "--graph-keys", graph]) == 0
    assert sorted(pushed) == [f"{BASE}:{PLANNED}", f"{BASE}:{UNPLANNED}"]


def test_a_later_final_job_pulls_the_saved_element(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    pulled = []

    def puller(cache_dir, base, key):
        pulled.append(key)
        built(Path(cache_dir), key[:4], key)

    missing = tmp_path / "missing"
    graph = {PLANNED, UNPLANNED, FOREIGN}
    counts = ec.pull(
        cache, BASE, {PLANNED}, missing, tags={UNPLANNED}, puller=puller, graph_keys=graph
    )
    assert pulled == [UNPLANNED]
    # An unplanned element that is not saved comes from its remote: no miss,
    # or the caller would restore every stage archive for it.
    assert counts == (1, 1)
    assert missing.read_text() == PLANNED + "\n"


def test_pull_takes_graph_keys_on_the_command_line(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(ec, "pull", lambda *args, **kwargs: seen.update(kwargs))
    graph = keys_file(tmp_path / "graph", ("unplanned.bst", UNPLANNED))
    plan_file = keys_file(tmp_path / "plan")
    assert ec.main(["pull", str(tmp_path), BASE, "--plan-keys", plan_file, "--graph-keys", graph]) == 0
    assert seen["graph_keys"] == {UNPLANNED}


def test_a_pull_without_a_plan_file_reports_a_miss(tmp_path, monkeypatch, capsys):
    # The download of the plan artifact failed. "Nothing is missing" would make
    # the final job skip the stage archives and build everything itself.
    monkeypatch.setattr(ec, "remote_tags", lambda base: {PLANNED})
    missing = tmp_path / "missing"
    argv = ["pull", str(tmp_path / "cache"), BASE, "--missing", str(missing), "--plan-keys"]
    assert ec.main([*argv, str(tmp_path / "no-plan")]) == 0
    assert missing.read_text().strip()
    assert "::warning" in capsys.readouterr().out
    # An empty plan is not a missing one.
    assert ec.main([*argv, keys_file(tmp_path / "plan")]) == 0
    assert missing.read_text() == ""


# ── The size of element_keys ──

# Linux: the longest single `NAME=value` string execve takes (MAX_ARG_STRLEN).
MAX_ARG_STRLEN = 128 * 1024


def outputs(tmp_path, capsys, count):
    pairs = [
        (f"freedesktop-sdk.bst:components/element-with-a-long-name-{i}.bst", f"{i:064x}")
        for i in range(1, count + 1)
    ]
    plan_file = keys_file(tmp_path / "plan", *pairs)
    final_file = keys_file(tmp_path / "final", pairs[0])
    assert ec.main(["outputs", plan_file, final_file]) == 0
    captured = capsys.readouterr()
    lines = dict(line.split("=", 1) for line in captured.out.splitlines())
    return pairs, lines, captured.err


def test_a_small_plan_keeps_its_keys_in_the_outputs(tmp_path, capsys):
    pairs, lines, err = outputs(tmp_path, capsys, 3)
    assert lines["element_keys"].split() == [f"{n}={k}" for n, k in pairs]
    assert lines["final_element_keys"].split() == [f"{pairs[0][0]}={pairs[0][1]}"]
    assert err == ""


def test_a_1100_element_plan_does_not_go_through_the_environment(tmp_path, capsys):
    pairs, lines, err = outputs(tmp_path, capsys, 1100)
    assert (tmp_path / "plan").stat().st_size > MAX_ARG_STRLEN
    env = {"PATH": "/usr/bin:/bin", "ELEMENT_KEYS": lines["element_keys"]}
    script = "tr ' ' '\\n' <<<\"$ELEMENT_KEYS\""
    old_caller = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
    # A caller that still reads the output must not take a cut list for the
    # whole plan: it gets one key that no cache has, and restores the archives.
    keys = tmp_path / "old-caller"
    keys.write_text(old_caller.stdout)
    assert len(ec.read_keys(keys)) == 1
    missing = tmp_path / "missing"
    ec.pull(tmp_path / "cache", BASE, ec.read_keys(keys), missing, tags={k for _, k in pairs})
    assert missing.read_text().strip()
    assert lines["final_element_keys"] == ""
    assert "::warning" in err and "plan_artifact" in err


def test_a_missing_plan_file_gives_empty_outputs(tmp_path, capsys):
    assert ec.main(["outputs", str(tmp_path / "no-plan"), str(tmp_path / "no-final")]) == 0
    assert capsys.readouterr().out == "element_keys=\nfinal_element_keys=\n"


# ── The workflows ──


def workflow(name):
    return yaml.load((REPO / ".github" / "workflows" / name).read_text(), Loader=yaml.BaseLoader)


def test_no_job_reads_the_keys_from_an_environment_variable():
    for name in ("multirunner-build.yml", "canary-final.yml"):
        for job_name, job in workflow(name)["jobs"].items():
            for scope in (job, *job["steps"]):
                for value in scope.get("env", {}).values():
                    assert "element_keys" not in value, f"{name}: {job_name}"


@pytest.mark.parametrize("job", ["build_core", "build_core_overflow", "build_early", "build_deps"])
def test_every_build_job_pushes_from_the_plan_artifact(job):
    multirunner = workflow("multirunner-build.yml")
    steps = {s.get("name"): s for s in multirunner["jobs"][job]["steps"]}
    names = list(steps)
    get, start = steps["Get the element cache keys"], steps["Start the element cache push"]
    assert names.index("Get the element cache keys") < names.index("Start the element cache push")
    assert get["with"]["name"] == "${{ needs.planning.outputs.plan_artifact }}"
    # The cache is an extra: without its keys the job builds as before.
    assert get["continue-on-error"] == "true"
    assert "steps.element_keys.outcome == 'success'" in start["if"]
    assert get["with"]["path"] == "${{ runner.temp }}/plan"
    for name in ("plan", "graph"):
        assert f'--{name}-keys "$RUNNER_TEMP/plan/{name}-keys.txt"' in start["run"]


def test_the_plan_artifact_holds_the_key_files():
    multirunner = workflow("multirunner-build.yml")
    planning = multirunner["jobs"]["planning"]
    upload = next(s for s in planning["steps"] if s.get("uses", "").startswith("actions/upload-artifact"))
    assert upload["with"]["name"] == planning["outputs"]["plan_artifact"]
    assert {"plan-keys.txt", "final-keys.txt", "graph-keys.txt"} <= set(upload["with"]["path"].split())
    assert multirunner["on"]["workflow_call"]["outputs"]["plan_artifact"]["value"] == (
        "${{ jobs.planning.outputs.plan_artifact }}"
    )


def test_no_job_fails_when_the_plan_artifact_is_missing():
    downloads = [
        (name, job_name, step)
        for name in ("multirunner-build.yml", "canary-final.yml")
        for job_name, job in workflow(name)["jobs"].items()
        for step in job["steps"]
        if "plan_artifact" in step.get("with", {}).get("name", "")
    ]
    assert len(downloads) == 5
    for name, job_name, step in downloads:
        assert step.get("continue-on-error") == "true", f"{name}: {job_name}"


# `python3` for the canary's restore step: logs the call, and `pull` leaves
# $MISSING in the --missing file.
FAKE_PYTHON = """#!/bin/bash
echo "$*" >> "$CALLS"
if [ "$2" = pull ]; then printf '%s' "$MISSING" > "${@: -1}"; fi
"""


@pytest.mark.parametrize(
    ("plan_text", "missing", "pulls", "archives"),
    [
        (None, "", False, True),
        ("", "", False, True),
        (f"a.bst={PLANNED}\n", "", True, False),
        (f"a.bst={PLANNED}\n", f"{PLANNED}\n", True, True),
    ],
    ids=["no plan artifact", "empty plan", "all pulled", "one missing"],
)
def test_the_canary_final_job_falls_back_to_the_stage_archives(
    tmp_path, plan_text, missing, pulls, archives
):
    steps = workflow("canary-final.yml")["jobs"]["final"]["steps"]
    restore = next(s for s in steps if s.get("name") == "Restore the pass's caches")
    if plan_text is not None:
        (tmp_path / "plan").mkdir()
        (tmp_path / "plan" / "plan-keys.txt").write_text(plan_text)
    fake = tmp_path / "bin" / "python3"
    fake.parent.mkdir()
    fake.write_text(FAKE_PYTHON)
    fake.chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        "PATH": f"{fake.parent}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "RUNNER_TEMP": str(tmp_path),
        "CALLS": str(calls),
        "MISSING": missing,
        "GITHUB_REPOSITORY": "o/r",
        "IMAGE_NAME": "canary",
        "CORE_TAG": "core-key",
        "MATRIX_KEYS": '["chunk1"]',
        "CACHE_KEYS": '{"chunk1": "chunk-key"}',
    }
    subprocess.run(["bash", "-e", "-c", restore["run"]], env=env, cwd=tmp_path, check=True)
    log = calls.read_text()
    assert ("element_cache.py pull" in log) is pulls
    for ref in ("cache-canary-core:core-key", "cache-canary-chunk1:chunk-key"):
        assert (f"cas_transport.py restore ghcr.io/o/r/{ref}" in log) is archives
