"""Tests for scripts/run_metrics.py (offline: log parsing and job summaries)."""
# ruff: noqa: E501 - the fixtures are real BuildStream log lines

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))
import run_metrics as r  # noqa: E402

LOG_A = """\
[01:52:51][--:--:--][5ba36032][   build:kde/qt6/qt6-qtsvg.bst         ] START   tromso/kde-qt6-qt6-qtsvg/5ba36032-build.20261204-015251.log
[01:53:42][00:00:44][5ba36032][   build:kde/qt6/qt6-qtsvg.bst         ] SUCCESS Running commands
[01:53:42][00:00:50][5ba36032][   build:kde/qt6/qt6-qtsvg.bst         ] SUCCESS tromso/kde-qt6-qt6-qtsvg/5ba36032-build.20261204-015251.log
[02:00:00][00:02:00][aaaa1111][   build:a.bst                         ] SUCCESS tromso/a/aaaa1111-build.20261204-015800.log
[02:46:00][00:00:10][441b48d1][   build:kde/frameworks/prison.bst     ] FAILURE tromso/prison/441b48d1-build.20261204-024550.log
    [02:46:00][00:00:10][441b48d1][   build:kde/frameworks/prison.bst     ] FAILURE tromso/prison/441b48d1-build.20261204-024550.log
[02:46:00][00:00:10][441b48d1][   build:kde/frameworks/prison.bst     ] FAILURE tromso/prison/441b48d1-build.20261204-024550.log
"""
LOG_B = """\
[03:00:00][00:04:00][aaaa1111][   build:a.bst                         ] SUCCESS tromso/a/aaaa1111-build.20261204-025600.log
"""


def _logs(tmp_path):
    (tmp_path / "build-a.log").write_text(LOG_A)
    (tmp_path / "build-b.log").write_text(LOG_B)
    return [tmp_path / "build-a.log", tmp_path / "build-b.log"]


def test_parse_counts_each_build_once(tmp_path):
    builds = r.parse_build_logs(_logs(tmp_path))
    assert [(b["element"], b["seconds"], b["status"]) for b in builds] == [
        ("kde/qt6/qt6-qtsvg.bst", 50, "SUCCESS"),
        ("a.bst", 120, "SUCCESS"),
        ("kde/frameworks/prison.bst", 10, "FAILURE"),
        ("a.bst", 240, "SUCCESS"),
    ]


def test_duplicate_factor(tmp_path):
    s = r.summarize_builds(r.parse_build_logs(_logs(tmp_path)))
    assert s["element_builds"] == 3
    assert s["distinct_elements"] == 2
    assert s["failed_builds"] == 1
    assert s["duplicate_factor_count"] == 1.5
    # 410 s built; once = slowest build of each element = 50 + 240.
    assert s["duplicate_factor_time"] == round(410 / 290, 2)
    assert s["top_repeats"] == [{"element": "a.bst", "builds": 2, "minutes": 6.0}]


def _job(name, start, end, steps, conclusion="success"):
    return {
        "name": name, "conclusion": conclusion,
        "created_at": "2026-12-05T00:00:00Z", "started_at": start, "completed_at": end,
        "steps": [{"name": n, "conclusion": "success", "started_at": start, "completed_at": end} for n in steps],
    }


def test_noop_chunks_are_those_without_a_build_step():
    jobs = [
        _job("multirunner / Build chunk0-a", "2026-12-05T00:01:00Z", "2026-12-05T00:02:00Z", ["Check GHCR for cached chunk"]),
        _job("multirunner / Build chunk1-b", "2026-12-05T00:01:00Z", "2026-12-05T00:31:00Z", ["Build Chunk"]),
        _job("multirunner / build_core", "2026-12-05T00:00:00Z", "2026-12-05T00:10:00Z", ["Build Core"]),
        _job("build_final", "2026-12-05T00:00:00Z", "2026-12-05T00:10:00Z", [], conclusion="skipped"),
    ]
    s = r.summarize_jobs(jobs)
    assert s["chunk"]["jobs"] == 2
    assert s["chunk"]["noop_chunks"] == 1
    assert s["chunk"]["noop_avg_minutes"] == 1.0
    assert s["chunk"]["total_wait_minutes"] == 2.0
    assert s["core"]["runner_minutes"] == 10.0
    assert "final" not in s
