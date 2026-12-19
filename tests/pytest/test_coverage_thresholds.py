"""Pin .coverage-thresholds.json to the coverage gate in .github/workflows/test.yml.

Issue #57 removed Codecov in favor of enforcing --cov-fail-under locally in
CI (#170). Keeping .coverage-thresholds.json checked against test.yml prevents
the threshold record from drifting into an unenforced placeholder.
"""

import json
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
THRESHOLDS_PATH = REPO_ROOT / ".coverage-thresholds.json"
TEST_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "test.yml"


def _find_workflow_cov_gate(workflow_text: str) -> tuple[str, int | float]:
    """Return (source, minimum_percent) from the pytest --cov step in test.yml."""
    workflow = yaml.safe_load(workflow_text)
    matches: list[tuple[str, int | float]] = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            run_cmd = step.get("run")
            if not isinstance(run_cmd, str) or "pytest" not in run_cmd or "--cov=" not in run_cmd:
                continue
            cov_match = re.search(r"--cov=([^\s]+)", run_cmd)
            floor_match = re.search(r"--cov-fail-under=(\d+(?:\.\d+)?)", run_cmd)
            assert cov_match is not None, f"Missing --cov=<source> in step: {run_cmd!r}"
            assert floor_match is not None, f"Missing --cov-fail-under=<N> in step: {run_cmd!r}"
            raw_floor = floor_match.group(1)
            floor: int | float = float(raw_floor) if "." in raw_floor else int(raw_floor)
            matches.append((cov_match.group(1), floor))

    assert len(matches) == 1, f"Expected exactly 1 pytest --cov gate in {TEST_WORKFLOW_PATH}, found {matches}"
    return matches[0]


def test_coverage_thresholds_file_matches_workflow_gate():
    data = json.loads(THRESHOLDS_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)

    assert data.get("gate") == ".github/workflows/test.yml"
    assert (REPO_ROOT / data["gate"]).is_file()

    wf_source, wf_floor = _find_workflow_cov_gate(TEST_WORKFLOW_PATH.read_text(encoding="utf-8"))

    assert data.get("source") == wf_source
    assert (REPO_ROOT / data["source"]).is_dir()

    threshold = data.get("minimumStatementPercent")
    assert isinstance(threshold, (int, float)) and not isinstance(threshold, bool)
    assert threshold == wf_floor
