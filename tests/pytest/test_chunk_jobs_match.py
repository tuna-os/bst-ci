"""build_early and build_deps in multirunner-build.yml run the same chunk steps.

The steps are written out twice: zizmor cannot audit YAML anchors that carry
its suppression comments. This test keeps the two copies the same.
"""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent.parent / ".github" / "workflows" / "multirunner-build.yml"


def test_early_and_late_chunk_jobs_run_the_same_steps():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert jobs["build_early"]["steps"] == jobs["build_deps"]["steps"], (
        "Change the chunk steps in build_deps, then copy them to build_early."
    )


def test_only_the_stage_and_dependencies_differ():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    early, late = jobs["build_early"], jobs["build_deps"]
    assert early["needs"] == "planning"
    assert "build_core" in late["needs"] and "build_early" in late["needs"]
    assert early["env"]["CHUNK_STAGE"] == "early" and late["env"]["CHUNK_STAGE"] == "late"
