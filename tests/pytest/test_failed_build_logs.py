"""Tests for surfacing the failed BuildStream element logs."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import failed_build_logs  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def test_report_names_failed_element_and_prints_its_log_tail(capsys, tmp_path):
    build_log = ROOT / "fixtures" / "build-core.log"
    element_logs = ROOT / "fixtures" / "build-core-logs"
    summary = tmp_path / "summary.md"

    failed_build_logs.main(
        [
            str(build_log),
            "--log-dir",
            str(element_logs),
            "--summary",
            str(summary),
        ]
    )

    output = capsys.readouterr().out
    assert "kde/frameworks/prison.bst" in output
    assert "make: *** [Makefile:42: all] Error 2" in output
    assert "FAILED: build command failed with exit status 2" in output
    assert summary.read_text() == output


def test_report_limits_detailed_log_to_last_200_lines(tmp_path):
    log_path = "tromso/prison/441b48d1-build.20261204-024550.log"
    build_log = tmp_path / "build-core.log"
    build_log.write_text(
        "[02:46:00][00:00:10][441b48d1][   build:kde/frameworks/prison.bst ] "
        f"FAILURE {log_path}\n"
    )
    element_log = tmp_path / "logs" / log_path
    element_log.parent.mkdir(parents=True)
    element_log.write_text("".join(f"line-{number}\n" for number in range(205)))

    output = failed_build_logs.report(build_log, [tmp_path / "logs"])

    output_lines = output.splitlines()
    assert "    line-4" not in output_lines
    assert "    line-5" in output_lines
    assert "    line-204" in output_lines
