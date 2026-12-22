"""staleness-check.yml opens, updates and closes one alert issue (run against a stub gh)."""

import datetime
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/staleness-check.yml"
TITLE = "Stale build: no successful build.yml run"

GH = """#!/usr/bin/env bash
case "$1 $2" in
"run list") echo "$STUB_LAST" ;;
"issue list") echo "$STUB_ISSUE" ;;
*) printf '%s\\n' "$1 $2 $3" >>"$STUB_LOG" ;;
esac
"""


def run_check(tmp_path, last_hours, issue):
    """Run the step with a last success `last_hours` ago (None: never) and an open issue or ''."""
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["check"]["steps"]
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(GH)
    gh.chmod(0o755)
    log = tmp_path / "log"
    log.touch()
    last = ""
    if last_hours is not None:
        then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=last_hours)
        last = then.strftime("%Y-%m-%dT%H:%M:%SZ")
    env = dict(
        os.environ,
        PATH=f"{gh.parent}:{os.environ['PATH']}",
        STUB_LAST=last,
        STUB_ISSUE=issue,
        STUB_LOG=str(log),
        WORKFLOW="build.yml",
        BRANCH="main",
        STALE_HOURS="48",
        TITLE=TITLE,
        GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
        GITHUB_SERVER_URL="https://github.com",
        GITHUB_REPOSITORY="tuna-os/example",
        GITHUB_RUN_ID="1",
    )
    subprocess.run(["bash", "-c", steps[0]["run"]], env=env, check=True, capture_output=True, text=True)
    return log.read_text().splitlines()


@pytest.mark.parametrize(
    ("last_hours", "issue", "calls"),
    [
        (2, "", []),
        (2, "7", ["issue close 7"]),
        (50, "", ["issue create --title"]),
        (50, "7", ["issue comment 7"]),
        (None, "", ["issue create --title"]),
    ],
)
def test_one_alert_follows_the_last_success(tmp_path, last_hours, issue, calls):
    assert run_check(tmp_path, last_hours, issue) == calls
