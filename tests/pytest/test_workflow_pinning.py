import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).parents[2] / ".github/workflows/multirunner-build.yml"


def planning_steps():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    return workflow["jobs"]["planning"]["steps"]


def named_step(name):
    return next(step for step in planning_steps() if step.get("name") == name)


def test_helper_checkout_uses_resolved_workflow_sha():
    checkout = named_step("Checkout bst-ci scripts")

    assert checkout["with"]["repository"] == "tuna-os/bst-ci"
    assert checkout["with"]["ref"] == "${{ job.workflow_sha }}"


def test_workflow_revision_is_validated_before_helper_checkout():
    steps = planning_steps()
    validation = named_step("Validate bst-ci workflow revision")
    checkout = named_step("Checkout bst-ci scripts")

    assert steps.index(validation) < steps.index(checkout)
    assert validation["env"]["WORKFLOW_SHA"] == "${{ job.workflow_sha }}"
    assert validation["env"]["WORKFLOW_REF"] == "${{ job.workflow_ref }}"
    assert "job.workflow_sha is missing or is not a full commit SHA" in validation["run"]
    assert "Conflicting bst_ci_ref" in validation["run"]


def test_planning_does_not_use_caller_scoped_workflow_identity():
    # In a reusable workflow, github.workflow_sha/github.workflow_ref describe
    # the caller's workflow; only job.workflow_* identify this bst-ci file.
    for step in planning_steps():
        assert "github.workflow_sha" not in str(step)
        assert "github.workflow_ref" not in str(step)


def test_every_bst2_image_default_names_a_digest():
    # The registry can repoint a tag with no change in this repository. This
    # image runs --privileged, in multirunner-build.yml in jobs that hold
    # `packages: write`, and callers that do not pass `bst2_image` build
    # their published image with it.
    found = 0
    for path in sorted(WORKFLOW.parent.glob("*.yml")):
        # PyYAML reads the bare `on:` key as boolean True.
        triggers = yaml.safe_load(path.read_text())[True]
        call = triggers.get("workflow_call") if isinstance(triggers, dict) else None
        default = ((call or {}).get("inputs") or {}).get("bst2_image", {}).get("default")
        if default is None:
            continue
        found += 1
        assert re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", default), path.name
    # A rename of the input must not leave this test with nothing to check.
    assert found >= 1


def test_every_external_action_is_pinned_to_a_commit_with_a_version_comment():
    # An owner can move a tag with no change in this repository. The comment
    # names the version for a reader and for Renovate.
    pinned = re.compile(r"[^@\s]+@[0-9a-f]{40}  # v\d+(\.\d+)*( |$)")
    # canary.yml calls this repository's own workflows; a docker:// reference
    # has a digest instead of a commit.
    exempt = re.compile(r"\./|docker://\S+@sha256:[0-9a-f]{64}$")
    found = 0
    for path in sorted(WORKFLOW.parent.glob("*.y*ml")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            uses = re.match(r"\s*(?:- )?uses:\s*(.+)", line)
            if not uses or exempt.match(uses[1]):
                continue
            found += 1
            assert pinned.match(uses[1]), f"{path.name}:{number}: {uses[1]}"
    assert found >= 1
