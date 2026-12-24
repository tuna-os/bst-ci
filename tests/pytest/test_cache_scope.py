"""Only the default branch writes the cache tags that every other run restores.

A run of the caller's workflow on a branch executes that branch's Justfile and
elements with `packages: write`. Its CAS archives go under a tag derived from
the ref, and the run restores that tag first and the default branch's tag
second. These tests run the scope step and the restore steps as shell, with
stub `python3` and `oras`, and read the push steps for the references they
write.
"""

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parents[2] / ".github/workflows/multirunner-build.yml"
CONFIG = yaml.safe_load(WORKFLOW.read_text())
JOBS = CONFIG["jobs"]
# PyYAML reads the key `on` as the boolean True.
CALL = CONFIG.get("on", CONFIG.get(True))["workflow_call"]

EXPRESSIONS = {
    "${{ github.repository }}": "Tuna-OS/Tromso",
    "${{ matrix.chunk }}": "chunk3-glib",
}


def step(job, name):
    return next(s for s in JOBS[job]["steps"] if s.get("name") == name)


def scope_of(tmp_path, ref, default_branch="main"):
    output = tmp_path / "output"
    output.write_text("")
    result = subprocess.run(
        ["bash", "-c", step("planning", "Select cache scope")["run"]],
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_REF": ref,
            "DEFAULT_BRANCH": default_branch,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return result, values


def test_the_default_branch_keeps_the_tags_that_exist_today(tmp_path):
    result, values = scope_of(tmp_path, "refs/heads/main")
    assert result.returncode == 0
    assert values == {"cache_tag": "latest", "cache_key_prefix": ""}


@pytest.mark.parametrize(
    "ref",
    [
        "refs/heads/fix/trial",
        "refs/heads/stable",
        "refs/heads/latest",
        "refs/tags/main",
        "refs/pull/12/merge",
        "refs/heads/main2",
    ],
)
def test_any_other_ref_gets_a_scope_of_its_own(tmp_path, ref):
    result, values = scope_of(tmp_path, ref)
    assert result.returncode == 0
    expected = "ref-" + hashlib.sha256(ref.encode()).hexdigest()[:16]
    assert values == {"cache_tag": expected, "cache_key_prefix": expected + "-"}
    assert re.fullmatch(r"ref-[0-9a-f]{16}", values["cache_tag"])


def test_the_default_branch_is_read_from_the_event_not_assumed(tmp_path):
    _, on_main = scope_of(tmp_path, "refs/heads/main", default_branch="trunk")
    _, on_trunk = scope_of(tmp_path, "refs/heads/trunk", default_branch="trunk")
    assert on_main["cache_tag"] != "latest"
    assert on_trunk["cache_tag"] == "latest"


def test_a_run_with_no_default_branch_chooses_no_scope(tmp_path):
    result, values = scope_of(tmp_path, "refs/heads/main", default_branch="")
    assert result.returncode == 1
    assert values == {}


def test_the_scope_is_chosen_first_and_reaches_every_build_job():
    assert JOBS["planning"]["steps"][0]["name"] == "Select cache scope"
    outputs = JOBS["planning"]["outputs"]
    assert outputs["cache_tag"] == "${{ steps.cache_scope.outputs.cache_tag }}"
    assert outputs["cache_key_prefix"] == "${{ steps.cache_scope.outputs.cache_key_prefix }}"
    assert CALL["outputs"]["cache_tag"]["value"] == "${{ jobs.planning.outputs.cache_tag }}"
    for job in ("build_core", "build_core_overflow", "build_deps", "build_early"):
        assert JOBS[job]["env"]["CACHE_TAG"] == "${{ needs.planning.outputs.cache_tag }}"
    for job in ("build_deps", "build_early"):
        assert JOBS[job]["env"]["CACHE_KEY_PREFIX"] == "${{ needs.planning.outputs.cache_key_prefix }}"


def pushing_steps():
    for job in ("build_core", "build_deps", "build_early"):
        for item in JOBS[job]["steps"]:
            run = item.get("run", "")
            # Every push goes through cas_transport.py.
            if "oras push" in run or "cas_transport.py push" in run or "transport push" in run:
                yield job, item


def test_every_reference_a_push_step_builds_uses_the_scope():
    found = 0
    for job, item in pushing_steps():
        for line in item["run"].splitlines():
            if "cas_transport.py ref " not in line and "transport ref " not in line:
                continue
            found += 1
            assert line.rstrip().endswith(('"$CACHE_TAG")', '"${CACHE_KEY_PREFIX}${CHUNK_CACHE_KEY}")')), (
                f"{job} / {item['name']}: {line.strip()}"
            )
    # One core tag, and a rolling plus an exact-key tag in each chunk job.
    assert found == 5


def test_no_push_step_writes_the_default_branch_tag():
    for job, item in pushing_steps():
        for line in item["run"].splitlines():
            if "transport ref " in line:
                assert not line.rstrip().endswith(" latest)"), f"{job} / {item['name']}: {line.strip()}"


def test_the_chunk_hit_check_reads_the_scoped_exact_key_tag():
    for job in ("build_deps", "build_early"):
        run = step(job, "Check GHCR for cached chunk")["run"]
        assert '"${CACHE_KEY_PREFIX}${CHUNK_CACHE_KEY}")' in run


def test_the_planning_skip_lookup_uses_the_scoped_exact_keys():
    run = step("planning", "Skip stages that GHCR already has")["run"]
    assert "cached_stages.py" in run
    assert '"$CACHE_KEY_PREFIX"' in run

PACKAGES = "ghcr.io/tuna-os/tromso/cache-tromso"
SCOPE = "ref-0123456789abcdef"

# python3 stands in for cas_transport.py: the command is $2 and the ref $3.
# oras stands in for `oras manifest fetch`, `oras tag` and `oras push`.
# jq reads the one-key CACHE_KEYS object the early-chunk restore step uses.
STUBS = {
    "python3": """#!/bin/bash
echo "python3 $*" >> "$CALLS"
if [ "$2" = ref ]; then
  # ref -- repository image_name arch_suffix stage tag
  repo=${4,,}
  echo "ghcr.io/$repo/cache-$5$6-$7:$8"
  exit 0
fi
if [ "$2" = exists ]; then
  grep -Fxq "$3" "$PRESENT" && exit 0
  exit 1
fi
exit 0
""",
    "oras": """#!/bin/bash
echo "oras $*" >> "$CALLS"
if [ "$1 $2" = "manifest fetch" ]; then
  grep -Fxq "$3" "$PRESENT" && exit 0
  exit 1
fi
exit 0
""",
}


def run_step(tmp_path, job, name, cache_tag, present=(), extra_env=None):
    script = step(job, name)["run"]
    for expression, value in EXPRESSIONS.items():
        script = script.replace(expression, value)
    assert "${{" not in script
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for command, body in STUBS.items():
        stub = bin_dir / command
        stub.write_text(body)
        stub.chmod(0o755)
    if not shutil.which("jq"):
        jq = bin_dir / "jq"
        jq.write_text("#!/bin/bash\ncat >/dev/null\nprintf 'earlykey\\n'\n")
        jq.chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("")
    present_file = tmp_path / "present"
    present_file.write_text("".join(f"{ref}\n" for ref in present))
    output = tmp_path / "github-output"
    output.write_text("")
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": "Tuna-OS/Tromso",
        "IMAGE_NAME": "tromso",
        "ARCH_SUFFIX": "",
        "CACHE_TAG": cache_tag,
        "CACHE_KEY_PREFIX": "" if cache_tag == "latest" else cache_tag + "-",
        "CHUNK": "chunk3-glib",
        "CHUNK_CACHE_KEY": "chunkkey",
        "CORE_KEY": "corekey",
        "CORE_TAG": "latest",
        "PUSH_OUTCOME": "success",
        "RESTORED_CORE_REF": "",
        "CACHE_KEYS": '{"chunk3-glib":"earlykey"}',
        "EARLY_NEEDED": "chunk3-glib",
        "CALLS": str(calls),
        "PRESENT": str(present_file),
    }
    env.update(extra_env or {})
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    # The restore steps also pass the runner's cache directory. Keep it out of
    # the expected calls, which are about the references the step chooses.
    cache_dir = f"{tmp_path}/.cache/buildstream"
    return [
        line.replace(f" {cache_dir}", "")
        for line in calls.read_text().splitlines()
        # The overflow restore also snapshots core's objects for its delta
        # archive. That is not a cache-reference choice.
        # `ref` only formats a reference; its result shows in the later calls.
        if "cas_transport.py snapshot " not in line and "cas_transport.py ref " not in line
    ]


CORE_RESTORES = [
    ("build_core", "Restore Core Cache from GHCR"),
    ("build_core_overflow", "Restore Core Cache from GHCR"),
]


@pytest.mark.parametrize(("job", "name"), CORE_RESTORES)
def test_the_default_branch_restores_only_the_latest_tag(tmp_path, job, name):
    assert run_step(tmp_path, job, name, "latest") == [
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-core:latest"
    ]


@pytest.mark.parametrize(("job", "name"), CORE_RESTORES)
def test_another_ref_restores_its_own_core_archive_when_it_has_one(tmp_path, job, name):
    assert run_step(tmp_path, job, name, SCOPE, present=[f"{PACKAGES}-core:{SCOPE}"]) == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-core:{SCOPE}",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-core:{SCOPE}",
    ]


@pytest.mark.parametrize(("job", "name"), CORE_RESTORES)
def test_another_ref_falls_back_to_the_default_branch_core(tmp_path, job, name):
    assert run_step(tmp_path, job, name, SCOPE) == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-core:{SCOPE}",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-core:latest",
    ]


def test_chunk_core_restore_uses_the_scoped_exact_key_on_the_default_branch(tmp_path):
    calls = run_step(
        tmp_path, "build_deps", "Restore Core Cache", "latest", extra_env={"CORE_TAG": "corekey"}
    )
    assert calls == [
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-core:corekey"
    ]


def test_chunk_core_restore_uses_this_refs_complete_core_archive(tmp_path):
    scoped_key = f"{SCOPE}-corekey"
    calls = run_step(
        tmp_path, "build_deps", "Restore Core Cache", SCOPE, extra_env={"CORE_TAG": scoped_key}
    )
    assert calls == [
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-core:{scoped_key}"
    ]


def test_chunk_core_restore_falls_back_to_this_refs_rolling_archive(tmp_path):
    calls = run_step(
        tmp_path, "build_deps", "Restore Core Cache", SCOPE, present=[f"{PACKAGES}-core:{SCOPE}"]
    )
    assert calls == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-core:{SCOPE}",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-core:{SCOPE}",
    ]


def test_chunk_core_restore_falls_back_to_the_default_branch(tmp_path):
    assert run_step(tmp_path, "build_deps", "Restore Core Cache", SCOPE) == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-core:{SCOPE}",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-core:latest",
    ]


def test_the_default_branch_chunk_restore_uses_latest(tmp_path):
    assert run_step(tmp_path, "build_deps", "Restore Chunk Cache (fallback to latest)", "latest") == [
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-chunk3-glib:latest"
    ]


def test_another_ref_restores_its_own_chunk_archive(tmp_path):
    assert run_step(
        tmp_path,
        "build_deps",
        "Restore Chunk Cache (fallback to latest)",
        SCOPE,
        present=[f"{PACKAGES}-chunk3-glib:{SCOPE}"],
    ) == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-chunk3-glib:{SCOPE}",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-chunk3-glib:{SCOPE}",
    ]


def test_another_ref_falls_back_to_the_default_branch_chunk(tmp_path):
    assert run_step(tmp_path, "build_deps", "Restore Chunk Cache (fallback to latest)", SCOPE) == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-chunk3-glib:{SCOPE}",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-chunk3-glib:latest",
    ]


def test_early_chunk_restore_uses_the_scoped_exact_key(tmp_path):
    assert run_step(
        tmp_path,
        "build_deps",
        "Restore early chunk caches",
        SCOPE,
        present=[f"{PACKAGES}-chunk3-glib:{SCOPE}-earlykey"],
    ) == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-chunk3-glib:{SCOPE}-earlykey",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-chunk3-glib:{SCOPE}-earlykey",
    ]


def test_early_chunk_restore_falls_back_to_the_scoped_rolling_tag(tmp_path):
    assert run_step(
        tmp_path,
        "build_deps",
        "Restore early chunk caches",
        SCOPE,
        present=[f"{PACKAGES}-chunk3-glib:{SCOPE}"],
    ) == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-chunk3-glib:{SCOPE}-earlykey",
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-chunk3-glib:{SCOPE}",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-chunk3-glib:{SCOPE}",
    ]


def test_early_chunk_restore_falls_back_to_the_default_branch(tmp_path):
    assert run_step(tmp_path, "build_deps", "Restore early chunk caches", SCOPE) == [
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-chunk3-glib:{SCOPE}-earlykey",
        f"python3 .bst-ci/scripts/cas_transport.py exists {PACKAGES}-chunk3-glib:{SCOPE}",
        f"python3 .bst-ci/scripts/cas_transport.py restore {PACKAGES}-chunk3-glib:latest",
    ]


def test_the_core_exact_key_tag_uses_this_refs_archive_after_a_push(tmp_path):
    calls = run_step(tmp_path, "build_core", "Tag the core archive with its key", SCOPE)
    assert calls == [
        f"oras tag {PACKAGES}-core:{SCOPE} {SCOPE}-corekey"
    ]


def test_the_core_exact_key_tag_uses_the_restored_archive_when_nothing_changed(tmp_path):
    calls = run_step(
        tmp_path,
        "build_core",
        "Tag the core archive with its key",
        SCOPE,
        extra_env={
            "PUSH_OUTCOME": "skipped",
            "RESTORED_CORE_REF": f"{PACKAGES}-core:latest",
        },
    )
    assert calls == [
        f"oras tag {PACKAGES}-core:latest {SCOPE}-corekey"
    ]

def tag_core(tmp_path, cache_tag, **env):
    return run_step(tmp_path, "build_core", "Tag the core archive with its key", cache_tag, extra_env=env)


def test_prune_public_cached_is_off_by_default_and_suffixes_only_the_core_key():
    assert CALL["inputs"]["prune_public_cached"]["default"] is False
    assert CONFIG["env"]["CORE_KEY_SUFFIX"] == "${{ inputs.prune_public_cached && '-pruned' || '' }}"
    assert '"$CORE_KEY_SUFFIX"' in step("planning", "Skip stages that GHCR already has")["run"]
    for job in ("build_deps", "build_early"):
        assert "CORE_KEY_SUFFIX" not in str(JOBS[job])


@pytest.mark.parametrize(("cache_tag", "prefix"), [("latest", ""), (SCOPE, f"{SCOPE}-")])
def test_the_core_key_tag_differs_when_the_archive_is_pruned(tmp_path, cache_tag, prefix):
    off = tag_core(tmp_path, cache_tag, PRUNE_PUBLIC_CACHED="false", CORE_KEY_SUFFIX="")
    assert off == [f"oras tag {PACKAGES}-core:{cache_tag} {prefix}corekey"]

    # An empty list (no remote has anything) is a list too.
    (tmp_path / "public-objects.list").write_text("")
    on = tag_core(tmp_path, cache_tag, PRUNE_PUBLIC_CACHED="true", CORE_KEY_SUFFIX="-pruned")
    assert on == [f"oras tag {PACKAGES}-core:{cache_tag} {prefix}corekey-pruned"]


def test_a_core_archive_without_a_public_list_gets_no_key_tag(tmp_path):
    assert tag_core(tmp_path, SCOPE, PRUNE_PUBLIC_CACHED="true", CORE_KEY_SUFFIX="-pruned") == []


@pytest.mark.parametrize(("prune", "unchanged"), [("false", True), ("true", False)])
def test_an_unchanged_core_is_pushed_again_only_when_pruning(tmp_path, prune, unchanged):
    """The restored archive can be an unpruned one; it must not get the pruned key."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # `timeout` stands in for the build, python3 for "bst_summary.py unchanged".
    for command in ("timeout", "python3"):
        (bin_dir / command).write_text("#!/bin/bash\nexit 0\n")
        (bin_dir / command).chmod(0o755)
    output = tmp_path / "output"
    output.write_text("")
    subprocess.run(
        ["bash", "-e", "-c", step("build_core", "Build Core")["run"]],
        cwd=tmp_path,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "PRUNE_PUBLIC_CACHED": prune,
        },
        check=True,
    )
    assert ("cas_unchanged=true" in output.read_text()) is unchanged
