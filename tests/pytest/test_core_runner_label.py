"""core_runner_label moves build_core, and only build_core, to another runner.

With the input empty every job must run as it did before the input existed.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parents[2] / ".github/workflows/multirunner-build.yml"
DOC = yaml.safe_load(WORKFLOW.read_text())
JOBS = DOC["jobs"]
DEFAULT_LABEL = "inputs.arch == 'aarch64' && inputs.runner_label_aarch64 || inputs.runner_label }}"


def core_step(name):
    return next(step for step in JOBS["build_core"]["steps"] if step.get("name") == name)


def test_the_default_is_empty():
    # PyYAML reads the bare `on:` key as boolean True.
    spec = DOC[True]["workflow_call"]["inputs"]["core_runner_label"]
    assert spec["default"] == ""
    assert spec["required"] is False


def test_only_core_reads_the_label():
    for name, job in JOBS.items():
        if name == "build_core":
            continue
        assert "core_runner_label" not in str(job), name
        assert job["runs-on"] == "${{ " + DEFAULT_LABEL, name


TRUSTED = (
    "${{ (github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"
    " || github.event_name == 'merge_group' || github.event_name == 'push'"
    " && github.ref == format('refs/heads/{0}', github.event.repository.default_branch))"
    " && inputs.core_runner_label || "
)


def test_only_trusted_events_reach_the_label():
    """The whole expression: an allowlist, then the label of the other jobs."""
    assert JOBS["build_core"]["runs-on"] == TRUSTED + DEFAULT_LABEL
    assert "pull_request" not in JOBS["build_core"]["runs-on"]


def test_hosted_core_keeps_its_steps():
    assert core_step("Free disk space")["if"] == (
        "inputs.core_runner_label == '' || runner.environment == 'github-hosted'"
    )
    assert core_step("Prepare the custom core runner")["if"] == (
        "inputs.core_runner_label != '' && runner.environment == 'self-hosted'"
    )
    # The skipped step has no output, so the flags end where they did before.
    flags = core_step("Build Core")["env"]["BST_FLAGS"]
    assert flags == (
        "--no-interactive --on-error ${{ inputs.keep_going && 'continue' || 'quit' }} "
        "--config /src/buildstream-ci.conf "
        "${{ steps.custom_runner.outputs.bst_flags }}"
    )


def test_user_namespaces_are_allowed_before_podman_runs():
    steps = JOBS["build_core"]["steps"]
    podman = next(i for i, step in enumerate(steps) if "podman" in step.get("run", "") and "id" not in step)
    assert steps.index(core_step("Prepare the custom core runner")) < podman


@pytest.mark.parametrize(("cpus", "builders"), [(2, 1), (4, 1), (8, 2), (16, 4)])
def test_builders_follow_the_cpu_count(tmp_path, cpus, builders):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in {
        "sudo": 'echo "$@" >> "$SUDO_LOG"',
        "nproc": f"echo {cpus}",
        "free": ":",
        "df": ":",
    }.items():
        (stubs / name).write_text(f"#!/bin/sh\n{body}\n")
        (stubs / name).chmod(0o755)
    output = tmp_path / "output"
    sudo_log = tmp_path / "sudo"
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "SUDO_LOG": str(sudo_log),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_WORKSPACE": str(tmp_path),
    }
    script = core_step("Prepare the custom core runner")["run"]
    subprocess.run(["bash", "-e", "-c", script], env=env, check=True)
    assert output.read_text() == f"bst_flags=--builders {builders}\n"
    assert "sysctl -e -w kernel.apparmor_restrict_unprivileged_userns=0" in sudo_log.read_text()
