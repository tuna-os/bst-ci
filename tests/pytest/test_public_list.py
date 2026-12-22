"""Tests for scripts/public_list.sh (bst-ci#152, step 2)."""

import os
import subprocess
from pathlib import Path

from test_element_cache import KEY_A, KEY_B, make_artifact

REPO = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO / "scripts" / "public_list.sh"


def run_public_list(tmp_path, show_output="", *, has_conf=True, podman_rc=0, stale_list=False):
    home = tmp_path / "home"
    cache = home / ".cache" / "buildstream"
    cache.mkdir(parents=True, exist_ok=True)

    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir(exist_ok=True)
    if stale_list:
        (runner_temp / "public-objects.list").write_text("stale\n")

    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    bst_ci_link = ws / ".bst-ci"
    if not bst_ci_link.exists():
        bst_ci_link.symlink_to(REPO)
    if has_conf:
        (ws / "buildstream-ci.conf").write_text("projects: {}\n")

    summary = tmp_path / "step_summary.txt"
    show_stub = tmp_path / "stub_show.txt"
    show_stub.write_text(show_output)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    podman = bin_dir / "podman"
    podman.write_text(
        "#!/usr/bin/env bash\n"
        f'cat "{show_stub}"\n'
        f"exit {podman_rc}\n"
    )
    podman.chmod(0o755)

    env = {
        **os.environ,
        "HOME": str(home),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_WORKSPACE": str(ws),
        "GITHUB_STEP_SUMMARY": str(summary),
        "BST2_IMAGE": "bst2:pin",
        "TARGETS": "all.bst",
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
    }
    result = subprocess.run(["bash", str(SCRIPT)], cwd=ws, capture_output=True, text=True, env=env)
    return result, runner_temp / "public-objects.list", summary


def test_writes_public_refs_count_to_stdout_and_step_summary(tmp_path):
    cache = tmp_path / "home" / ".cache" / "buildstream"
    pub = make_artifact(cache, "p", "pub", KEY_A)
    make_artifact(cache, "p", "own", KEY_B)

    result, out_list, summary = run_public_list(
        tmp_path,
        f"available pub.bst {KEY_A}\ncached own.bst {KEY_B}\n",
    )

    assert result.returncode == 0, result.stderr
    assert "public refs: 1" in result.stdout.splitlines()
    assert "public refs: 1" in summary.read_text().splitlines()
    listed = set(out_list.read_text().splitlines())
    assert f"cas/objects/{pub['file'][:2]}/{pub['file'][2:]}" in listed


def test_no_remotes_writes_zero_public_refs_and_empty_list(tmp_path):
    cache = tmp_path / "home" / ".cache" / "buildstream"
    make_artifact(cache, "p", "own", KEY_B)

    result, out_list, summary = run_public_list(
        tmp_path,
        f"cached own.bst {KEY_B}\nbuildable x.bst {'f' * 64}\n",
    )

    assert result.returncode == 0, result.stderr
    assert "public refs: 0" in result.stdout.splitlines()
    assert "public refs: 0" in summary.read_text().splitlines()
    assert out_list.read_text() == ""


def test_without_config_writes_no_list(tmp_path):
    result, out_list, _summary = run_public_list(tmp_path, has_conf=False, stale_list=True)

    assert result.returncode == 0, result.stderr
    assert not out_list.exists()


def test_podman_failure_leaves_no_list(tmp_path):
    result, out_list, _summary = run_public_list(tmp_path, podman_rc=1, stale_list=True)

    assert result.returncode != 0
    assert not out_list.exists()
