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

import pytest
import yaml

SCRIPT_PATH = Path(__file__).resolve().parent.parent.parent / "scripts" / "ci-build-matrix.py"
REPO = SCRIPT_PATH.parent.parent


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



PLAN_ABCT = [
    "a.bst||wait||k1",
    "b.bst||wait||k2",
    "c.bst||wait||k3",
    "t.bst||wait||k4",
]


def run_matrix_args(tmp_path, *args):
    (tmp_path / "build-plan.txt").write_text("\n".join(PLAN_ABCT) + "\n")
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "args, name",
    [
        (("t.bst", "2", "-1"), "core_split"),
        (("t.bst", "-1", "1"), "num_chunks"),
        (("t.bst", "x", "1"), "num_chunks"),
        (("t.bst", "2", "x"), "core_split"),
    ],
)
def test_invalid_num_chunks_or_core_split_exits_with_message(tmp_path, args, name):
    result = run_matrix_args(tmp_path, *args)
    assert result.returncode == 1
    assert result.stdout == ""
    assert name in result.stderr
    assert "Traceback" not in result.stderr
    assert len(result.stderr.strip().splitlines()) == 1


def test_zero_core_split_keeps_its_plan(tmp_path):
    result = run_matrix_args(tmp_path, "t.bst", "0", "1")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["core"] == "a.bst"
    assert data["matrix"] == {}
    assert data["final"] == "t.bst"


def test_zero_num_chunks_keeps_its_plan(tmp_path):
    result = run_matrix_args(tmp_path, "t.bst", "2", "0")
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["core"] == ""
    assert data["matrix"] == {"chunk0-a": "a.bst c.bst", "chunk1-b": "b.bst"}
    assert data["final"] == "t.bst"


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


def run_matrix_env(tmp_path, plan_lines, target, num_chunks, core_split, extra_env):
    (tmp_path / "build-plan.txt").write_text("\n".join(plan_lines) + "\n")
    env = {"PATH": "/usr/bin:/bin", **extra_env}
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), target, str(num_chunks), str(core_split)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return json.loads(result.stdout), result.stderr


def test_single_owner_puts_shared_elements_in_core(tmp_path):
    # Both leaves need glibc, so it goes to core; each leaf to its own chunk.
    # core_split does not apply.
    data, err = run_matrix_env(
        tmp_path, FRAMED, "target.bst", 2, 200, {"PLAN_STRATEGY": "single_owner"}
    )
    assert data["core"] == "core/glibc.bst"
    assert sorted(data["matrix"].values()) == ["leaf/a.bst", "leaf/b.bst"]
    assert set(data["cache_keys"]) == set(data["matrix"])
    assert data["final"] == "target.bst"
    assert "single_owner plan: core 1, chunks [1, 1]" in err


def test_single_owner_counts_remote_artifacts_as_cached(tmp_path):
    (tmp_path / "artifacts.txt").write_text("available core/glibc.bst\n")
    data, _ = run_matrix_env(
        tmp_path, FRAMED, "target.bst", 2, 200,
        {"PLAN_STRATEGY": "single_owner", "PLAN_AVAILABILITY": str(tmp_path / "artifacts.txt")},
    )
    assert data["core"] == ""
    assert sorted(data["matrix"].values()) == ["leaf/a.bst", "leaf/b.bst"]


def test_remote_only_plan_schedules_parallel_fallback_and_element_keys(tmp_path):
    (tmp_path / "artifacts.txt").write_text(
        "available core/glibc.bst\n"
        "available leaf/a.bst\n"
        "available leaf/b.bst\n"
    )
    data, err = run_matrix_env(
        tmp_path, FRAMED, "target.bst", 2, 200,
        {
            "PLAN_STRATEGY": "single_owner",
            "PLAN_AVAILABILITY": str(tmp_path / "artifacts.txt"),
        },
    )

    assert data["core"] == "core/glibc.bst"
    assert sorted(data["matrix"].values()) == ["leaf/a.bst", "leaf/b.bst"]
    assert (tmp_path / "plan-keys.txt").read_text() == (
        "core/glibc.bst=key1\n"
        "leaf/a.bst=key3\n"
        "leaf/b.bst=key4\n"
    )
    assert "fallback" in err


def test_remote_query_and_final_build_share_config_and_element_keys():
    multirunner = yaml.load(
        (REPO / ".github/workflows/multirunner-build.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    canary = yaml.load((REPO / ".github/workflows/canary.yml").read_text(), Loader=yaml.BaseLoader)
    canary_final = yaml.load(
        (REPO / ".github/workflows/canary-final.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    matrix_step = next(
        step
        for step in multirunner["jobs"]["planning"]["steps"]
        if step.get("name") == "Generate Build Matrix"
    )
    assert "--config /src/buildstream-ci.conf" in matrix_step["run"]
    for job_name, step_name in (
        ("build_core", "Build Core"),
        ("build_deps", "Build Chunk"),
        ("build_early", "Build Chunk"),
    ):
        build_step = next(
            step for step in multirunner["jobs"][job_name]["steps"] if step.get("name") == step_name
        )
        assert "--config /src/buildstream-ci.conf" in build_step["env"]["BST_FLAGS"]

    planning_outputs = multirunner["jobs"]["planning"]["outputs"]
    assert planning_outputs["element_keys"] == "${{ steps.matrix.outputs.element_keys }}"
    assert multirunner["on"]["workflow_call"]["outputs"]["element_keys"]["value"] == (
        "${{ jobs.planning.outputs.element_keys }}"
    )
    assert canary["jobs"]["final1"]["with"]["plan_artifact"] == "${{ needs.pass1.outputs.plan_artifact }}"

    final_job = canary_final["jobs"]["final"]
    restore_step = next(
        step for step in final_job["steps"] if step.get("name") == "Restore the pass's caches"
    )
    assert "--plan-keys" in restore_step["run"]
    build_step = next(step for step in final_job["steps"] if step.get("name") == "Build the target")
    assert "--config /src/buildstream-ci.conf" in build_step["env"]["BST_FLAGS"]


def test_single_owner_balances_by_recorded_minutes(tmp_path):
    # Three independent leaves on two chunks: by count, two share a chunk.
    # With times, the 60-minute leaf gets a chunk of its own.
    plan = [
        _framed("leaf/a.bst", "wait", "ka"),
        _framed("leaf/b.bst", "wait", "kb"),
        _framed("leaf/heavy.bst", "wait", "kh"),
        _framed("target.bst", "wait", "kt", build=["leaf/a.bst", "leaf/b.bst", "leaf/heavy.bst"]),
    ]
    (tmp_path / "times.json").write_text(json.dumps(
        {"seconds": {"leaf/a.bst": [60], "leaf/b.bst": [60], "leaf/heavy.bst": [3600]}}
    ))
    data, _ = run_matrix_env(
        tmp_path, plan, "target.bst", 2, 200,
        {"PLAN_STRATEGY": "single_owner", "PLAN_TIMES": str(tmp_path / "times.json")},
    )
    chunks = sorted(sorted(v.split()) for v in data["matrix"].values())
    assert chunks == [["leaf/a.bst", "leaf/b.bst"], ["leaf/heavy.bst"]]


def test_single_owner_without_dependency_data_uses_round_robin(tmp_path):
    (tmp_path / "rr").mkdir()
    (tmp_path / "so").mkdir()
    rr = run_matrix(tmp_path / "rr", LEGACY, "target.bst", 2, 1)
    so, err = run_matrix_env(
        tmp_path / "so", LEGACY, "target.bst", 2, 1, {"PLAN_STRATEGY": "single_owner"}
    )
    assert so == rr
    assert "using round-robin" in err


def test_unreadable_plan_times_balances_by_count(tmp_path):
    (tmp_path / "times.json").write_text("not json")
    data, err = run_matrix_env(
        tmp_path, FRAMED, "target.bst", 2, 200,
        {"PLAN_STRATEGY": "single_owner", "PLAN_TIMES": str(tmp_path / "times.json")},
    )
    assert data["core"] == "core/glibc.bst"
    assert "balancing by count" in err


# Ohio's shape (run 48148720021): a kernel that needs only what a remote has,
# then a boot layer that needs the kernel and a core element.
EARLY_PLAN = [
    _framed("sdk/toolchain.bst", "wait", "kt"),
    _framed("os-release.bst", "wait", "ko"),
    _framed("kernel.bst", "wait", "kk", build=["sdk/toolchain.bst"]),
    _framed("boot.bst", "wait", "kb", build=["kernel.bst", "os-release.bst"]),
    _framed("apps.bst", "wait", "ka", build=["os-release.bst"]),
    _framed("target.bst", "wait", "kx", build=["boot.bst", "apps.bst"]),
]


def _early(tmp_path, extra=None):
    (tmp_path / "artifacts.txt").write_text("available sdk/toolchain.bst\n")
    env = {
        "PLAN_STRATEGY": "single_owner",
        "PLAN_AVAILABILITY": str(tmp_path / "artifacts.txt"),
        **(extra or {}),
    }
    return run_matrix_env(tmp_path, EARLY_PLAN, "target.bst", 2, 200, env)


def test_early_chunks_split_off_what_needs_nothing_from_core(tmp_path):
    data, err = _early(tmp_path, {"EARLY_CHUNKS": "true"})
    assert data["core"] == "os-release.bst"
    early = data["early"]
    assert len(early) == 1 and early[0].startswith("early")
    assert data["matrix"][early[0]] == "kernel.bst"
    late = {k: v for k, v in data["matrix"].items() if k not in early}
    assert sorted(late.values()) == ["apps.bst", "boot.bst"]
    boot = next(k for k, v in late.items() if v == "boot.bst")
    apps = next(k for k, v in late.items() if v == "apps.bst")
    assert data["early_needs"] == {boot: early, apps: []}
    assert set(data["cache_keys"]) == set(data["matrix"])
    assert "start beside core" in err


def test_early_chunks_off_keeps_the_plan(tmp_path):
    (tmp_path / "off").mkdir()
    (tmp_path / "default").mkdir()
    off, _ = _early(tmp_path / "off", {"EARLY_CHUNKS": "false"})
    default, _ = _early(tmp_path / "default")
    assert off == default
    assert "early" not in default
    assert sorted(default["matrix"].values()) == ["apps.bst", "boot.bst kernel.bst"] or sorted(
        default["matrix"].values()
    ) == ["apps.bst", "kernel.bst boot.bst"]


def test_offline_plan_replay_with_variant_layers_updates_final_key(tmp_path):
    plan = [
        _framed("core/glibc.bst", "wait", "k1"),
        _framed("leaf/a.bst", "wait", "k2", build=["core/glibc.bst"]),
        _framed("oci/xfce-linux.bst", "wait", "529ddb0ddeadbeef", build=["leaf/a.bst"]),
        _framed("oci/layers/brussels-retro.bst", "wait", "0737148acafebabe"),
    ]
    (tmp_path / "base").mkdir()
    (tmp_path / "var").mkdir()
    (tmp_path / "fin").mkdir()
    env = {"PLAN_STRATEGY": "single_owner", "EXTRA_FINAL_TARGETS": "oci/layers/brussels-retro.bst"}
    base, _ = run_matrix_env(tmp_path / "base", plan, "oci/xfce-linux.bst", 2, 200, env)
    changed_var, _ = run_matrix_env(
        tmp_path / "var",
        [line.replace("0737148acafebabe", "0737148acafebabf") for line in plan],
        "oci/xfce-linux.bst",
        2,
        200,
        env,
    )
    changed_fin, _ = run_matrix_env(
        tmp_path / "fin",
        [line.replace("529ddb0ddeadbeef", "529ddb0ddeadbee0") for line in plan],
        "oci/xfce-linux.bst",
        2,
        200,
        env,
    )
    assert base["final_key"].startswith("529ddb0ddeadbeef-")
    assert base["final_key"] != changed_var["final_key"]
    assert base["final_key"] != changed_fin["final_key"]
    # Variant layers stay out of core and chunks.
    planned = base["core"] + " " + " ".join(base["matrix"].values())
    assert "brussels-retro.bst" not in planned


def test_plan_summary_counts(tmp_path):
    run_matrix(
        tmp_path,
        [
            "core/glibc.bst||wait||key1",
            "core/systemd.bst||cached||key2",
            "leaf/a.bst||wait||key3",
            "leaf/b.bst||wait||key4",
            "target.bst||wait||key5",
        ],
        target="target.bst",
        num_chunks=2,
        core_split=2,
    )
    summary = (tmp_path / "plan-summary.md").read_text()
    assert "### Build plan" in summary
    assert "| Total in `bst show` | 5 |" in summary
    # systemd is cached, so 4 of the 5 elements are planned; the target is
    # built by build_final, leaving one leaf -> one chunk.
    assert "| Cached locally | 1 |" in summary
    assert "| Planned (uncached) | 4 |" in summary
    assert "| Core | 2 |" in summary
    assert "| Chunks | 1 |" in summary


def test_plan_keys_name_every_planned_element(tmp_path):
    # element_cache (bst-ci#187) pushes and pulls exactly these keys.
    run_matrix(
        tmp_path,
        ["core/glibc.bst||wait||key1", "leaf/a.bst||cached||key2", "target.bst||wait||key3"],
        target="target.bst",
        num_chunks=1,
        core_split=1,
    )
    # The final target is left out: only the final job builds it.
    assert (tmp_path / "plan-keys.txt").read_text() == "core/glibc.bst=key1\n"


def test_nothing_to_build_writes_empty_plan_keys(tmp_path):
    run_matrix(tmp_path, ["target.bst||cached||key1"], target="target.bst", num_chunks=1, core_split=1)
    assert (tmp_path / "plan-keys.txt").read_text() == ""


def test_final_keys_name_the_peeled_sinks(tmp_path):
    # single_owner peels the cheap aggregate off for the final job, so no
    # build job makes it; final-keys.txt names it for the caller's pull.
    plan = [_framed("base.bst", "wait", "kb")]
    plan += [_framed(f"a{i}.bst", "wait", f"k{i}", build=["base.bst"]) for i in range(1, 5)]
    plan += [
        _framed("agg.bst", "wait", "kg", build=[f"a{i}.bst" for i in range(1, 5)]),
        _framed("tool.bst", "wait", "kt"),
        _framed("target.bst", "wait", "kx", build=["agg.bst", "tool.bst"]),
    ]
    minutes = {"base.bst": 1, "agg.bst": 1, "tool.bst": 1}
    minutes.update({f"a{i}.bst": 10 for i in range(1, 5)})
    (tmp_path / "times.json").write_text(json.dumps({"seconds": {n: [m * 60] for n, m in minutes.items()}}))
    data, err = run_matrix_env(
        tmp_path, plan, "target.bst", 4, 200,
        {"PLAN_STRATEGY": "single_owner", "PLAN_TIMES": str(tmp_path / "times.json")},
    )
    assert "final job builds agg.bst" in err
    assert "agg.bst" not in " ".join(data["matrix"].values()).split() + data["core"].split()
    assert (tmp_path / "final-keys.txt").read_text() == "agg.bst=kg\n"
    assert "agg.bst=kg\n" in (tmp_path / "plan-keys.txt").read_text()


def test_final_keys_empty_when_every_element_has_a_job(tmp_path):
    run_matrix(
        tmp_path,
        ["core/glibc.bst||wait||key1", "leaf/a.bst||wait||key2", "target.bst||wait||key3"],
        target="target.bst",
        num_chunks=1,
        core_split=1,
    )
    assert (tmp_path / "final-keys.txt").read_text() == ""


def test_nothing_to_build_writes_empty_final_keys(tmp_path):
    run_matrix(tmp_path, ["target.bst||cached||key1"], target="target.bst", num_chunks=1, core_split=1)
    assert (tmp_path / "final-keys.txt").read_text() == ""


def test_target_not_in_core_when_elements_fit_core_split(tmp_path):
    data = run_matrix(
        tmp_path,
        ["core/a.bst||wait||k1", "oci/image.bst||wait||k2"],
        target="oci/image.bst",
        num_chunks=10,
        core_split=200,
    )
    assert data["core"] == "core/a.bst"
    assert "oci/image.bst" not in " ".join(data["matrix"].values())
    assert data["final"] == "oci/image.bst"


def test_target_not_in_core_when_only_target_uncached(tmp_path):
    data = run_matrix(
        tmp_path,
        ["core/a.bst||cached||k1", "oci/image.bst||wait||k2"],
        target="oci/image.bst",
        num_chunks=10,
        core_split=200,
    )
    assert data["core"] == ""
    assert data["matrix"] == {}
    assert data["final"] == "oci/image.bst"
