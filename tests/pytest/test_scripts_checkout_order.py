"""Every job of multirunner-build.yml checks bst-ci out before it uses .bst-ci/.

A runner starts with an empty workspace. The chunk jobs once ran
.bst-ci/scripts/cas_transport.py in their cache check, before the checkout,
and every chunk with a cache key failed (bst-ci#246).
"""

import json
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent.parent / ".github" / "workflows" / "multirunner-build.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text())["jobs"]
CHECKOUT = "Checkout bst-ci scripts"


def index_of(steps, name):
    return next((i for i, step in enumerate(steps) if step.get("name") == name), None)


def uses_scripts(step):
    return step.get("name") != CHECKOUT and ".bst-ci/" in json.dumps(step)


@pytest.mark.parametrize("job", JOBS)
def test_no_step_uses_bst_ci_before_its_checkout(job):
    steps = JOBS[job].get("steps", [])
    users = [i for i, step in enumerate(steps) if uses_scripts(step)]
    if not users:
        return
    checkout = index_of(steps, CHECKOUT)
    assert checkout is not None, f"{job} uses .bst-ci/ but never checks it out"
    early = [steps[i].get("name") for i in users if i < checkout]
    assert not early, f"{job}: {early} use .bst-ci/ before '{CHECKOUT}'"
    # A checkout that can be skipped is no checkout for the steps after it.
    assert "if" not in steps[checkout], f"{job}: '{CHECKOUT}' is conditional"


@pytest.mark.parametrize("job", JOBS)
def test_the_root_checkout_comes_before_the_bst_ci_checkout(job):
    """A root actions/checkout cleans the workspace, .bst-ci included."""
    steps = JOBS[job].get("steps", [])
    checkout = index_of(steps, CHECKOUT)
    if checkout is None:
        return
    late = [
        step
        for step in steps[checkout + 1 :]
        if step.get("uses", "").startswith("actions/checkout@") and "path" not in step.get("with", {})
    ]
    assert not late, f"{job}: a root checkout after '{CHECKOUT}' deletes .bst-ci"


@pytest.mark.parametrize("job", ["build_deps", "build_early"])
def test_an_exact_hit_still_skips_the_disk_cleanup(job):
    steps = JOBS[job]["steps"]
    cleanup = index_of(steps, "Free disk space")
    assert index_of(steps, "Check GHCR for cached chunk") < cleanup
    assert steps[cleanup]["if"] == "steps.cache_check.outputs.cache_hit != 'true'"
