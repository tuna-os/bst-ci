"""Every multirunner-build.yml job checks .bst-ci out before a step uses it.

The chunk jobs once ran cas_transport.py in the cache check, ahead of the
checkout, so every chunk with a cache key failed (#247).
"""

from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent.parent / ".github" / "workflows" / "multirunner-build.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text())["jobs"]
NOT_CACHED = "steps.cache_check.outputs.cache_hit != 'true'"


def checkouts(steps):
    """(index of each workspace-root checkout, index of each .bst-ci checkout)."""
    found = [
        (i, step.get("with", {}).get("path"))
        for i, step in enumerate(steps)
        if step.get("uses", "").startswith("actions/checkout@")
    ]
    return [i for i, path in found if path is None], [i for i, path in found if path == ".bst-ci"]


@pytest.mark.parametrize("job", JOBS)
def test_scripts_are_checked_out_before_use(job):
    steps = JOBS[job].get("steps", [])
    root, scripts = checkouts(steps)
    users = [i for i, step in enumerate(steps) if ".bst-ci/" in yaml.safe_dump(step, width=10**6)]
    if not users:
        return
    assert scripts, f"{job} uses .bst-ci/ but never checks it out"
    early = [steps[i].get("name") for i in users if i < scripts[0]]
    assert not early, f"{job} uses .bst-ci/ before its checkout: {early}"
    assert "if" not in steps[scripts[0]], f"{job} can skip the .bst-ci checkout"
    # A checkout into the workspace root removes untracked files, .bst-ci too.
    assert all(i < scripts[0] for i in root), f"{job} checks the caller out after .bst-ci"


@pytest.mark.parametrize("job", ["build_deps", "build_early"])
def test_exact_key_hit_skips_the_slow_steps(job):
    steps = JOBS[job]["steps"]
    check = next(i for i, step in enumerate(steps) if step.get("id") == "cache_check")
    slow = {
        "Free disk space",
        "Restore Core Cache",
        "Restore Chunk Cache (fallback to latest)",
        "Build Chunk",
    }
    gated = [
        (i, step)
        for i, step in enumerate(steps)
        if step.get("name") in slow or "podman pull" in step.get("run", "")
    ]
    assert len(gated) == len(slow) + 1
    for i, step in gated:
        assert i > check and NOT_CACHED in step.get("if", ""), step
