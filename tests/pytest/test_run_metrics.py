"""Tests for scripts/run_metrics.py (offline: log parsing and job summaries)."""
# ruff: noqa: E501 - the fixtures are real BuildStream log lines

import sys
from pathlib import Path

import pytest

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


@pytest.mark.parametrize(("name", "kind"), [
    ("pass1 / planning", "planning"),
    ("pass1 / build_core", "core"),
    ("pass1 / Build core-overflow0", "core"),
    ("multirunner / Build core-overflow0", "core"),
    ("pass1 / Build early0-kernel", "chunk"),
    ("multirunner / Build early0-kernel", "chunk"),
    ("pass1 / Build chunk0-foo", "chunk"),
    ("multirunner / Build chunk0-foo", "chunk"),
    ("build_final", "final"),
    ("sign_final", "other"),
    ("lint", "other"),
])
def test_job_kind_does_not_depend_on_the_callers_job_id(name, kind):
    assert r.job_kind(name) == kind


def test_noop_early_chunks_are_counted():
    jobs = [
        _job("pass1 / Build early0-a", "2026-12-05T00:01:00Z", "2026-12-05T00:02:00Z", ["Check GHCR for cached chunk"]),
        _job("pass1 / Build early1-b", "2026-12-05T00:01:00Z", "2026-12-05T00:31:00Z", ["Build Chunk"]),
    ]
    s = r.summarize_jobs(jobs)
    assert s["chunk"]["jobs"] == 2
    assert s["chunk"]["noop_chunks"] == 1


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


def _pjob(name, created, started, completed, steps=(), conclusion="success"):
    day = "2026-12-05T"
    return {
        "name": name,
        "conclusion": conclusion,
        "created_at": f"{day}{created}Z",
        "started_at": f"{day}{started}Z",
        "completed_at": f"{day}{completed}Z",
        "steps": [
            {"name": n, "conclusion": "success", "started_at": f"{day}{a}Z", "completed_at": f"{day}{b}Z"}
            for n, a, b in steps
        ],
    }


RUN_JOBS = [
    _pjob("multirunner / planning", "10:00:00", "10:05:00", "10:10:00", [("Generate Build Matrix", "10:06:00", "10:10:00")]),
    _pjob("multirunner / build_core", "10:10:00", "10:12:00", "10:40:00", [
        ("Free disk space", "10:12:00", "10:16:00"),
        ("Restore Core Cache from GHCR", "10:16:00", "10:21:00"),
        ("Build Core", "10:21:00", "10:30:00"),
        ("Archive and Push Core CAS", "10:30:00", "10:40:00"),
    ]),
    _pjob("multirunner / Build chunk0-a", "10:40:00", "10:50:00", "10:51:00", [("Check GHCR for cached chunk", "10:50:00", "10:51:00")]),
    _pjob("multirunner / Build chunk1-b", "10:40:00", "10:45:00", "11:20:00", [("Build Chunk", "10:46:00", "11:20:00")]),
    _pjob("multirunner / Build chunk2-c", "10:40:00", "10:40:00", "10:40:00", conclusion="skipped"),
    _pjob("build_final", "11:20:00", "11:25:00", "13:00:00", [
        ("Download and Merge CAS Chunks", "11:25:00", "12:30:00"),
        ("Build Final Target", "12:30:00", "12:45:00"),
        ("Export OCI image", "12:45:00", "13:00:00"),
    ]),
]


def test_step_phase():
    assert r.step_phase("Free disk space") == "setup"
    assert r.step_phase("Restore BuildStream sources") == "setup"
    assert r.step_phase("Restore Core Cache from GHCR") == "restore"
    assert r.step_phase("Download and Merge CAS Chunks") == "restore"
    assert r.step_phase("Archive and Push Core CAS") == "push"
    assert r.step_phase("Build Chunk") == "build"
    assert r.step_phase("Export OCI image") == "export"


def test_critical_path_follows_the_slowest_chunk():
    names = [j["name"] for j in r.critical_path(RUN_JOBS)]
    assert names == ["multirunner / planning", "multirunner / build_core", "multirunner / Build chunk1-b", "build_final"]


def test_phase_totals_on_the_critical_path():
    ph = r.summarize_phases(RUN_JOBS)
    cp = ph["critical_path_minutes"]
    assert cp["queue"] == 5 + 2 + 5 + 5
    assert cp["restore"] == 5 + 65
    assert cp["build"] == 4 + 9 + 34 + 15
    assert cp["push"] == 10
    assert cp["export"] == 15
    # The no-op chunk is off the chain but still costs runner time.
    assert ph["runner_minutes"]["restore"] == 5 + 1 + 65


def test_phases_markdown_names_the_chain():
    result = {"run_id": "1", "wall_minutes": 180.0, "runner_minutes": 170.0, "phases": r.summarize_phases(RUN_JOBS)}
    text = r.phases_markdown(result)
    assert "`multirunner / build_core` → `multirunner / Build chunk1-b`" in text
    assert "| restore | 70.0 | 71.0 |" in text


def _result(run_id, jobs, branch="main"):
    return {
        "repo": "o/r", "run_id": run_id, "branch": branch, "head_sha": "abc1234", "conclusion": "success",
        "wall_minutes": 100.0, "runner_minutes": 200.0,
        "phases": r.summarize_phases(jobs), "final_jobs": r.final_job_steps(jobs),
    }


def test_final_job_steps_lists_every_step_of_build_final():
    final = r.final_job_steps(RUN_JOBS)
    assert [j["name"] for j in final] == ["build_final"]
    assert final[0]["steps"][0] == {"name": "Download and Merge CAS Chunks", "minutes": 65.0, "conclusion": "success"}
    assert len(final[0]["steps"]) == 3


def test_compare_markdown_has_one_column_per_run_and_one_row_per_phase():
    quick = [dict(j) for j in RUN_JOBS]
    quick[-1] = _pjob("build_final", "11:20:00", "11:25:00", "11:45:00", [
        ("Pull the element cache", "11:25:00", "11:35:00"),
        ("Restore the core and chunk CAS", "11:35:00", "11:35:00"),
        ("Build Final Target", "11:35:00", "11:45:00"),
    ])
    text = r.compare_markdown([_result("111", RUN_JOBS), _result("222", quick)], title="Pruned vs baseline")
    assert text.startswith("### Pruned vs baseline")
    assert "| Phase | 111 | 222 |" in text
    for phase in r.PHASES:
        assert f"| {phase} |" in text
    assert "| restore | 70.0 | 5.0 |" in text
    assert "| Download and Merge CAS Chunks | 65.0 min, success | – |" in text
    assert "| Pull the element cache | – | 10.0 min, success |" in text


def test_compare_markdown_tolerates_a_run_without_final_job():
    text = r.compare_markdown([_result("1", RUN_JOBS[:2])])
    assert "| Phase | 1 |" in text
    assert "No run has a build_final job" in text
