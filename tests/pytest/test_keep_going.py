"""keep_going chooses between stopping at the first failure and building on."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).parents[2] / ".github/workflows/multirunner-build.yml"
DOC = yaml.safe_load(WORKFLOW.read_text())
ON_ERROR = "--on-error ${{ inputs.keep_going && 'continue' || 'quit' }} "


def test_stopping_at_the_first_failure_stays_the_default():
    spec = DOC[True]["workflow_call"]["inputs"]["keep_going"]
    assert spec["type"] == "boolean"
    assert spec["default"] is False


def test_every_build_step_follows_the_input():
    flags = [
        step["env"]["BST_FLAGS"]
        for job in DOC["jobs"].values()
        for step in job.get("steps", [])
        if "--on-error" in step.get("env", {}).get("BST_FLAGS", "")
    ]
    assert len(flags) == WORKFLOW.read_text().count("--on-error ")
    assert flags and all(ON_ERROR in value for value in flags)
