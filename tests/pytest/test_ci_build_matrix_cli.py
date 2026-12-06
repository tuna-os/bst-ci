"""End-to-end CLI tests for scripts/ci-build-matrix.py.

Unlike test_ci_build_matrix.py (unit tests for the pure functions),
this drives the script as a subprocess against a synthetic build-plan.txt
-- no BuildStream, podman, or bst2 container required. Catches breakage
in argument parsing, the build-plan.txt lookup, and the final JSON shape
that the unit tests alone wouldn't.
"""

import json
import subprocess
import sys
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent.parent / "scripts" / "ci-build-matrix.py"


def run_matrix(tmp_path, plan_lines, target, num_chunks, core_split):
    plan_file = tmp_path / "build-plan.txt"
    plan_file.write_text("\n".join(plan_lines) + "\n" if plan_lines else "")
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), target, str(num_chunks), str(core_split)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_full_pipeline_splits_core_and_chunks(tmp_path):
    data = run_matrix(
        tmp_path,
        [
            "core/glibc.bst||wait||key1",
            "core/systemd.bst||wait||key2",
            "leaf/a.bst||wait||key3",
            "leaf/b.bst||wait||key4",
            "leaf/c.bst||wait||key5",
            "target.bst||wait||key6",
        ],
        target="target.bst",
        num_chunks=3,
        core_split=2,
    )
    assert data["core"] == "core/glibc.bst core/systemd.bst"
    assert data["final"] == "target.bst"
    # target.bst must never appear in a chunk -- build_final builds it
    # directly and shouldn't need to archive/restore a chunk CAS for it.
    all_chunk_targets = " ".join(data["matrix"].values())
    assert "target.bst" not in all_chunk_targets
    assert len(data["matrix"]) == 3
    assert set(data["cache_keys"].keys()) == set(data["matrix"].keys())


def test_nothing_to_build_emits_empty_matrix(tmp_path):
    data = run_matrix(
        tmp_path,
        ["target.bst||cached||key1"],
        target="target.bst",
        num_chunks=5,
        core_split=2,
    )
    assert data == {"core": "", "matrix": {}, "cache_keys": {}, "final": "target.bst"}


def test_fewer_leaf_elements_than_chunks_shrinks_matrix(tmp_path):
    # chunk_list() caps chunk count at len(leaf_elements) -- verify the
    # CLI path actually exercises that, not just the unit-tested function.
    data = run_matrix(
        tmp_path,
        [
            "core/a.bst||wait||key1",
            "leaf/x.bst||wait||key2",
        ],
        target="target.bst",
        num_chunks=10,
        core_split=1,
    )
    assert len(data["matrix"]) == 1


def test_missing_required_args_exits_with_usage(tmp_path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "Usage:" in result.stderr



def _framed(name, state, key, build=()):
    deps = "\n".join(f"- {d}" for d in build) if build else "[]"
    return f"@@BSTCI@@{name}||{state}||{key}||{deps}||[]@@END@@"


LEGACY = [
    "core/glibc.bst||wait||key1",
    "leaf/a.bst||wait||key3",
    "leaf/b.bst||wait||key4",
    "target.bst||wait||key6",
]
FRAMED = [
    _framed("core/glibc.bst", "wait", "key1"),
    _framed("leaf/a.bst", "wait", "key3", build=["core/glibc.bst"]),
    _framed("leaf/b.bst", "wait", "key4", build=["core/glibc.bst"]),
    _framed("target.bst", "wait", "key6", build=["leaf/a.bst", "leaf/b.bst"]),
]


def test_framed_output_gives_the_same_matrix(tmp_path):
    # The dependency-carrying bst show format must not change chunk names
    # or cache keys: those are GHCR tags that existing caches live under.
    (tmp_path / "legacy").mkdir()
    (tmp_path / "framed").mkdir()
    legacy = run_matrix(tmp_path / "legacy", LEGACY, "target.bst", 2, 1)
    framed = run_matrix(tmp_path / "framed", FRAMED, "target.bst", 2, 1)
    assert framed == legacy


def test_framed_output_writes_plan_report(tmp_path):
    run_matrix(tmp_path, FRAMED, "target.bst", 2, 1)
    report = json.loads((tmp_path / "plan-report.json").read_text())
    assert report["uncached"] == 3
    assert report["waves"] == [["core/glibc.bst"], ["leaf/a.bst", "leaf/b.bst"]]
    assert report["single_owner"] == {"core": 1, "chunks": [1, 1], "duplicate_factor": 1.0}
    assert "Build plan report" in (tmp_path / "plan-report.md").read_text()


def test_legacy_plan_file_writes_no_report(tmp_path):
    run_matrix(tmp_path, LEGACY, "target.bst", 2, 1)
    assert not (tmp_path / "plan-report.json").exists()


def test_plan_availability_leaves_out_remote_artifacts(tmp_path):
    (tmp_path / "artifacts.txt").write_text(
        "available core/glibc.bst\n"
        "not cached core/systemd.bst\n"
        "available leaf/a.bst\n"
        "failed leaf/b.bst\n"
        "not cached target.bst\n"
    )
    plan_file = tmp_path / "build-plan.txt"
    plan_file.write_text(
        "core/glibc.bst||wait||key1\n"
        "core/systemd.bst||wait||key2\n"
        "leaf/a.bst||wait||key3\n"
        "leaf/b.bst||wait||key4\n"
        "leaf/c.bst||wait||key5\n"
        "target.bst||wait||key6\n"
    )
    env = {"PLAN_AVAILABILITY": str(tmp_path / "artifacts.txt"), "PATH": "/usr/bin:/bin"}
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "target.bst", "2", "1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    data = json.loads(result.stdout)
    # glibc and leaf/a are on a remote; a failed artifact and one that the
    # output does not list (leaf/c) stay in the plan.
    assert data["core"] == "core/systemd.bst"
    planned = " ".join(data["matrix"].values()).split()
    assert sorted(planned) == ["leaf/b.bst", "leaf/c.bst"]
    assert "Left out 2 elements" in result.stderr


def test_missing_plan_availability_file_plans_everything(tmp_path):
    plan_file = tmp_path / "build-plan.txt"
    plan_file.write_text("core/glibc.bst||wait||key1\nleaf/a.bst||wait||key2\n")
    env = {"PLAN_AVAILABILITY": str(tmp_path / "missing.txt"), "PATH": "/usr/bin:/bin"}
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "target.bst", "2", "1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    data = json.loads(result.stdout)
    assert data["core"] == "core/glibc.bst"
    assert "not found" in result.stderr
