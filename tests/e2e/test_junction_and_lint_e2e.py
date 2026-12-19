"""End-to-end tests for junction following, static .bst lint, alignment check, and build estimate."""

import json
from pathlib import Path


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _framed(name: str, state: str, key: str, build: tuple[str, ...] = ()) -> str:
    deps = "\n".join(f"- {d}" for d in build) if build else "[]"
    return f"@@BSTCI@@{name}||{state}||{key}||{deps}||[]@@END@@"


def test_follow_junctions_then_lint_bst_e2e(tmp_path: Path, run_script):
    """Sync junctions and patch queues from upstream, then run lint_bst across the caller tree."""
    upstream = tmp_path / "upstream"
    caller = tmp_path / "caller"

    _write_tree(
        upstream,
        {
            "elements/freedesktop-sdk.bst": (
                "kind: junction\n"
                "sources:\n"
                "- kind: git_repo\n"
                "  url: gitlab:freedesktop-sdk/freedesktop-sdk.git\n"
                "  track: release/25.08\n"
                "  ref: deadbeef22222222222222222222222222222222\n"
            ),
            "patches/freedesktop-sdk/0001-upstream.patch": "upstream patch v2\n",
        },
    )
    _write_tree(
        caller,
        {
            "elements/freedesktop-sdk.bst": (
                "kind: junction\n"
                "sources:\n"
                "- kind: git_repo\n"
                "  url: gitlab:freedesktop-sdk/freedesktop-sdk.git\n"
                "  track: release/24.08\n"
                "  ref: 1111111111111111111111111111111111111111\n"
                "config:\n"
                "  options:\n"
                "    target_arch: x86_64\n"
            ),
            "elements/base.bst": (
                "kind: stack\n"
                "depends:\n"
                "- freedesktop-sdk.bst:components/systemd.bst\n"
            ),
            "patches/freedesktop-sdk/0001-upstream.patch": "upstream patch v1\n",
            "patches/freedesktop-sdk/0002-stale.patch": "stale upstream patch\n",
            "patches/freedesktop-sdk/0100-caller.patch": "caller local patch\n",
        },
    )

    summary_file = tmp_path / "follow-summary.md"
    run_script(
        "follow_junctions.py",
        "--upstream-dir",
        upstream,
        "--repo-dir",
        caller,
        "--upstream-name",
        "projectbluefin/dakota",
        "--upstream-sha",
        "abc1234567890",
        "--junction",
        "elements/freedesktop-sdk.bst",
        "--queue",
        "patches/freedesktop-sdk",
        "--summary",
        summary_file,
    )

    updated_junction = (caller / "elements/freedesktop-sdk.bst").read_text()
    assert "deadbeef22222222222222222222222222222222" in updated_junction
    assert "release/25.08" in updated_junction
    assert "target_arch: x86_64" in updated_junction
    assert (caller / "patches/freedesktop-sdk/0001-upstream.patch").read_text() == "upstream patch v2\n"
    assert not (caller / "patches/freedesktop-sdk/0002-stale.patch").exists()
    assert (caller / "patches/freedesktop-sdk/0100-caller.patch").read_text() == "caller local patch\n"
    assert "0100-caller.patch" in summary_file.read_text()

    # Lint the synced caller tree and exercise --check-new / --strict on a new element.
    assert run_script("lint_bst.py", caller / "elements").returncode == 0

    new_el = caller / "elements/new-app.bst"
    new_el.write_text(
        "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/novel-lib.bst\n"
    )
    warn_only = run_script(
        "lint_bst.py",
        caller / "elements",
        "--check-new",
        new_el,
        check=False,
    )
    assert warn_only.returncode == 0
    assert "WARNING:" in warn_only.stdout

    strict_fail = run_script(
        "lint_bst.py",
        caller / "elements",
        "--check-new",
        new_el,
        "--strict",
        check=False,
    )
    assert strict_fail.returncode == 1
    assert "ERROR:" in strict_fail.stdout

    # Confirming the dependency elsewhere in the tree clears --strict.
    (caller / "elements/existing-peer.bst").write_text(
        "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/novel-lib.bst\n"
    )
    assert (
        run_script(
            "lint_bst.py",
            caller / "elements",
            "--check-new",
            new_el,
            "--strict",
        ).returncode
        == 0
    )


def test_harvest_alignment_check_and_estimate_pipeline_e2e(tmp_path: Path, run_script):
    """Harvest build times from a log, check Dakota alignment, and estimate build wall time."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "core.log").write_text(
        "[12:00:01][00:02:30][abcdef01][ build:gnome-build-meta.bst:core/app.bst ] "
        "SUCCESS core-app-build.20261201-120001.log\n"
        "[12:05:01][00:01:00][abcdef02][ build:tuna/goa.bst ] "
        "SUCCESS tuna-goa-build.20261201-120501.log\n"
    )
    times_file = tmp_path / "times.json"
    harvest_res = run_script("estimate_build.py", "harvest", "--times", times_file, log_dir)
    assert "added 2 builds" in harvest_res.stdout
    assert json.loads(times_file.read_text())["seconds"]["gnome-build-meta.bst:core/app.bst"] == [150]

    show_file = tmp_path / "show.txt"
    show_file.write_text(
        "\n".join(
            [
                _framed("gnome-build-meta.bst:sdk/gtk.bst", "wait", "k1"),
                _framed("tuna/goa.bst", "wait", "k2", build=("gnome-build-meta.bst:sdk/gtk.bst",)),
                _framed("gnome-build-meta.bst:core/app.bst", "wait", "k3", build=("tuna/goa.bst",)),
                _framed("tuna/image.bst", "wait", "k4", build=("gnome-build-meta.bst:core/app.bst",)),
            ]
        )
        + "\n"
    )
    artifacts_file = tmp_path / "artifacts.txt"
    artifacts_file.write_text(
        "\n".join(
            [
                "available gnome-build-meta.bst:sdk/gtk.bst",
                "not cached tuna/goa.bst",
                "not cached gnome-build-meta.bst:core/app.bst",
                "not cached tuna/image.bst",
            ]
        )
        + "\n"
    )

    allow_file = tmp_path / "allow.txt"
    allow_file.write_text("# accepted later\n")
    align_json = tmp_path / "align.json"
    align_md = tmp_path / "align.md"

    # Without tuna/goa.bst in allow_file, --fatal exits 2.
    drift_res = run_script(
        "alignment_check.py",
        "--show",
        show_file,
        "--artifacts",
        artifacts_file,
        "--times",
        times_file,
        "--allow",
        allow_file,
        "--fatal",
        "--json",
        align_json,
        "--markdown",
        align_md,
        check=False,
    )
    assert drift_res.returncode == 2
    align_data = json.loads(align_json.read_text())
    assert align_data["misses"] == 1
    assert align_data["new_causes"] == ["tuna/goa.bst"]
    assert "tuna/goa.bst" in align_md.read_text()

    # Adding tuna/goa.bst to the allowlist turns --fatal green.
    allow_file.write_text("tuna/goa.bst  # intentional override\n")
    allowed_res = run_script(
        "alignment_check.py",
        "--show",
        show_file,
        "--artifacts",
        artifacts_file,
        "--times",
        times_file,
        "--allow",
        allow_file,
        "--fatal",
    )
    assert allowed_res.returncode == 0

    est_json = tmp_path / "estimate.json"
    est_md = tmp_path / "estimate.md"
    est_res = run_script(
        "estimate_build.py",
        "estimate",
        "--show",
        show_file,
        "--artifacts",
        artifacts_file,
        "--times",
        times_file,
        "--target",
        "tuna/image.bst",
        "--num-chunks",
        "2",
        "--core-split",
        "10",
        "--plan-from-remotes",
        "--overhead-minutes",
        "15",
        "--json",
        est_json,
        "--markdown",
        est_md,
    )
    assert est_res.returncode == 0
    est_data = json.loads(est_json.read_text())
    assert est_data["to_build"] == 3
    assert est_data["build_minutes_once"] > 0
    assert est_data["overhead_minutes"] == 15.0
    assert est_md.is_file()
