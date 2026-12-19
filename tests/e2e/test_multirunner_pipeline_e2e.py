"""End-to-end tests for the multirunner planning, stage-filtering, and overflow pipeline."""

import json
from pathlib import Path


def _framed(name: str, state: str, key: str, build: tuple[str, ...] = ()) -> str:
    deps = "\n".join(f"- {d}" for d in build) if build else "[]"
    return f"@@BSTCI@@{name}||{state}||{key}||{deps}||[]@@END@@"


def _parse_outputs(stdout: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            parsed[key] = value
    return parsed


def test_planning_to_cached_stages_pipeline(tmp_path: Path, run_script, stub_bin):
    """Plan with single_owner + early_chunks + remote availability, then filter cached stages."""
    plan_lines = [
        _framed("base/sdk.bst", "wait", "k-sdk"),
        _framed("core/shared.bst", "wait", "k-shared", build=("base/sdk.bst",)),
        _framed("early/kernel.bst", "wait", "k-kernel", build=("base/sdk.bst",)),
        _framed("late/ui.bst", "wait", "k-ui", build=("core/shared.bst",)),
        _framed("late/cli.bst", "wait", "k-cli", build=("core/shared.bst",)),
        _framed(
            "final/image.bst",
            "wait",
            "k-final",
            build=("early/kernel.bst", "late/ui.bst", "late/cli.bst"),
        ),
    ]
    (tmp_path / "build-plan.txt").write_text("\n".join(plan_lines) + "\n")
    avail_file = tmp_path / "plan-artifacts.txt"
    avail_file.write_text(
        "\n".join(
            [
                "available base/sdk.bst",
                "not cached core/shared.bst",
                "not cached early/kernel.bst",
                "not cached late/ui.bst",
                "not cached late/cli.bst",
                "not cached final/image.bst",
            ]
        )
        + "\n"
    )
    times_file = tmp_path / "times.json"
    times_file.write_text(
        json.dumps(
            {
                "seconds": {
                    "core/shared.bst": [300],
                    "early/kernel.bst": [600],
                    "late/ui.bst": [240],
                    "late/cli.bst": [180],
                }
            }
        )
    )

    plan_res = run_script(
        "ci-build-matrix.py",
        "final/image.bst",
        "3",
        "10",
        cwd=tmp_path,
        env={
            "PLAN_STRATEGY": "single_owner",
            "EARLY_CHUNKS": "true",
            "PLAN_AVAILABILITY": str(avail_file),
            "PLAN_TIMES": str(times_file),
        },
    )
    matrix_data = json.loads(plan_res.stdout)
    matrix_file = tmp_path / "matrix.json"
    matrix_file.write_text(plan_res.stdout)

    assert matrix_data["final"] == "final/image.bst"
    assert "base/sdk.bst" not in matrix_data["core"]
    assert "core/shared.bst" in matrix_data["core"].split()
    assert matrix_data["core_key"]
    assert matrix_data["early"]
    assert all("base/sdk.bst" not in elems for elems in matrix_data["matrix"].values())
    assert (tmp_path / "plan-show.txt").is_file()
    assert (tmp_path / "plan-report.json").is_file()
    assert (tmp_path / "plan-report.md").is_file()

    # Stub oras: mark core and the first early chunk as already present on GHCR.
    base_ref = "ghcr.io/tuna-os/tromso/cache-tromso"
    cached_early = matrix_data["early"][0]
    cached_refs = {
        f"{base_ref}-core:{matrix_data['core_key']}",
        f"{base_ref}-{cached_early}:{matrix_data['cache_keys'][cached_early]}",
    }
    make_stub, stub_env = stub_bin
    make_stub(
        "oras",
        f"""
import sys
cached = {sorted(cached_refs)!r}
sys.exit(0 if sys.argv[1:3] == ["manifest", "fetch"] and sys.argv[3] in cached else 1)
""",
    )

    stages_res = run_script(
        "cached_stages.py",
        base_ref,
        matrix_file,
        env=stub_env(),
    )
    outputs = _parse_outputs(stages_res.stdout)
    assert outputs["core_cached"] == "true"
    assert outputs["core_tag"] == matrix_data["core_key"]
    assert cached_early not in json.loads(outputs["early_keys"])
    assert json.loads(outputs["late_keys"])


def test_core_timeout_summary_and_overflow_split_e2e(tmp_path: Path, run_script):
    """After a partial core build, bst_summary detects work and core_overflow splits leftovers."""
    changed_log = tmp_path / "core-changed.log"
    changed_log.write_text(
        "Pipeline Summary\n"
        "    Pull Queue:  processed 0, skipped 5, failed 0\n"
        "    Fetch Queue: processed 1, skipped 4, failed 0\n"
        "    Build Queue: processed 2, skipped 3, failed 0\n"
    )
    unchanged_log = tmp_path / "core-unchanged.log"
    unchanged_log.write_text(
        "Pipeline Summary\n"
        "    Pull Queue:  processed 0, skipped 5, failed 0\n"
        "    Build Queue: processed 0, skipped 5, failed 0\n"
    )

    assert run_script("bst_summary.py", "unchanged", changed_log, check=False).returncode == 1
    assert run_script("bst_summary.py", "unchanged", unchanged_log, check=False).returncode == 0

    show_file = tmp_path / "core-leftovers.txt"
    show_file.write_text(
        "\n".join(
            [
                _framed("core/done.bst", "cached", "k-done"),
                _framed("core/branch-a1.bst", "wait", "k-a1", build=("core/done.bst",)),
                _framed("core/branch-a2.bst", "wait", "k-a2", build=("core/branch-a1.bst",)),
                _framed("core/branch-b1.bst", "wait", "k-b1", build=("core/done.bst",)),
                _framed("core/branch-b2.bst", "wait", "k-b2", build=("core/branch-b1.bst",)),
            ]
        )
        + "\n"
    )
    times_file = tmp_path / "times.json"
    times_file.write_text(
        json.dumps(
            {
                "seconds": {
                    "core/branch-a2.bst": [120],
                    "core/branch-b2.bst": [120],
                }
            }
        )
    )

    job0 = run_script("core_overflow.py", show_file, "2", "0", "--times", times_file)
    job1 = run_script("core_overflow.py", show_file, "2", "1", "--times", times_file)
    targets0 = job0.stdout.strip().split()
    targets1 = job1.stdout.strip().split()

    assert targets0 and targets1
    assert set(targets0).isdisjoint(set(targets1))
    assert set(targets0) | set(targets1) == {
        "core/branch-a1.bst",
        "core/branch-a2.bst",
        "core/branch-b1.bst",
        "core/branch-b2.bst",
    }

    bad_idx = run_script("core_overflow.py", show_file, "2", "2", check=False)
    assert bad_idx.returncode != 0
