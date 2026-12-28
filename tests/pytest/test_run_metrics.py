"""Tests for scripts/run_metrics.py (offline: log parsing and job summaries)."""
# ruff: noqa: E501 - the fixtures are real BuildStream log lines

import json
import subprocess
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


# --- main(): gh paging, --logs, --markdown, text report, --compare ---------

RUN = {
    "head_sha": "0123456789abcdef", "head_branch": "main", "event": "push", "conclusion": "success",
    "run_started_at": "2026-12-05T10:00:00Z", "updated_at": "2026-12-05T13:00:00Z",
}
PLAN_REPORT = {
    "uncached": 12,
    "round_robin": {"duplicate_factor": 1.4},
    "single_owner": {"core": 3},
    "waves": [["a"], ["b"], ["c"]],
}


def _filler(i):
    """A skipped job: it adds to the page size but not to any total."""
    return _pjob(f"filler {i}", "10:00:00", "10:00:00", "10:00:00", conclusion="skipped")


@pytest.fixture
def gh(monkeypatch):
    """Replace run_metrics.gh_json; `calls` records each API path."""
    calls = []
    pages = {"jobs": [RUN_JOBS]}

    def fake(path):
        calls.append(path)
        if path.endswith("/jobs") or "/jobs?" in path:
            page = int(path.rsplit("page=", 1)[1])
            assert "per_page=100" in path
            return {"jobs": pages["jobs"][page - 1] if page <= len(pages["jobs"]) else []}
        return RUN

    monkeypatch.setattr(r, "gh_json", fake)
    fake.calls, fake.pages = calls, pages
    return fake


def _run_main(capsys, *argv):
    code = r.main(list(argv))
    return code, capsys.readouterr().out


def test_main_reads_every_page_of_jobs(gh, capsys):
    gh.pages["jobs"] = [[_filler(i) for i in range(99)] + [RUN_JOBS[0]], RUN_JOBS[1:]]
    code, out = _run_main(capsys, "o/r", "42", "--json")
    assert code == 0
    assert [c.rsplit("page=", 1)[1] for c in gh.calls if "/jobs?" in c] == ["1", "2"]
    assert gh.calls[0] == "repos/o/r/actions/runs/42"
    result = json.loads(out)
    # The planning job is on page 1, the others on page 2.
    assert set(result["jobs"]) == {"planning", "core", "chunk", "final"}
    assert result["jobs"]["planning"]["jobs"] == 1
    assert result["jobs"]["chunk"]["jobs"] == 2


def test_main_stops_after_a_short_first_page(gh, capsys):
    _run_main(capsys, "o/r", "42", "--json")
    assert len([c for c in gh.calls if "/jobs?" in c]) == 1


def test_main_json_has_the_expected_keys(gh, capsys):
    code, out = _run_main(capsys, "o/r", "42", "--json")
    assert code == 0
    result = json.loads(out)
    assert set(result) == {
        "repo", "run_id", "head_sha", "branch", "event", "conclusion", "wall_minutes",
        "jobs", "phases", "final_jobs", "runner_minutes",
    }
    assert result["repo"] == "o/r"
    assert result["run_id"] == "42"
    assert result["head_sha"] == "0123456"
    assert result["branch"] == "main"
    assert result["event"] == "push"
    assert result["wall_minutes"] == 180.0
    assert result["runner_minutes"] == round(sum(k["runner_minutes"] for k in result["jobs"].values()), 1)
    assert [j["name"] for j in result["final_jobs"]] == ["build_final"]
    assert set(result["phases"]) == {"critical_path", "critical_path_minutes", "runner_minutes", "path_jobs"}


def test_main_markdown_writes_the_phase_report(gh, capsys, tmp_path):
    md = tmp_path / "phases.md"
    code, out = _run_main(capsys, "o/r", "42", "--markdown", str(md))
    assert code == 0
    text = md.read_text()
    assert text.startswith("### Run 42: where the time went")
    assert "`multirunner / build_core` → `multirunner / Build chunk1-b`" in text
    # The text report still goes to stdout.
    assert out.startswith("o/r run 42 (push, main@0123456): success")


def _logs_dir(tmp_path, report=PLAN_REPORT):
    logs = tmp_path / "build-logs-chunk0" / "logs"
    logs.mkdir(parents=True)
    (logs / "build-a.log").write_text(LOG_A)
    (logs / "build-b.log").write_text(LOG_B)
    (logs / "other.log").write_text(LOG_A)  # not build-*.log: must not be counted
    if report is not None:
        plan = tmp_path / "plan-report-x"
        plan.mkdir()
        (plan / "plan-report.json").write_text(json.dumps(report))
    return tmp_path


def test_main_logs_adds_builds_and_plan_report(gh, capsys, tmp_path):
    code, out = _run_main(capsys, "o/r", "42", "--json", "--logs", str(_logs_dir(tmp_path)))
    assert code == 0
    result = json.loads(out)
    assert result["builds"]["element_builds"] == 3
    assert result["builds"]["distinct_elements"] == 2
    assert result["builds"]["failed_builds"] == 1
    assert result["plan_report"] == {
        "uncached": 12,
        "round_robin": {"duplicate_factor": 1.4},
        "single_owner": {"core": 3},
        "waves": 3,
    }


def test_main_logs_without_plan_report_has_only_builds(gh, capsys, tmp_path):
    code, out = _run_main(capsys, "o/r", "42", "--json", "--logs", str(_logs_dir(tmp_path, report=None)))
    assert code == 0
    result = json.loads(out)
    assert "builds" in result
    assert "plan_report" not in result


def test_main_markdown_with_logs_has_the_build_line(gh, capsys, tmp_path):
    md = tmp_path / "phases.md"
    _run_main(capsys, "o/r", "42", "--logs", str(_logs_dir(tmp_path / "d")), "--markdown", str(md))
    assert "3 element builds of 2 elements" in md.read_text()


def test_main_text_report(gh, capsys, tmp_path):
    code, out = _run_main(capsys, "o/r", "42")
    assert code == 0
    lines = out.splitlines()
    assert lines[0].startswith("o/r run 42 (push, main@0123456): success, wall 180.0 min, runner ")
    kinds = [ln.split()[0] for ln in lines[1:5]]
    assert kinds == ["chunk", "core", "final", "planning"]
    assert "jobs=  2" in lines[1]
    assert "noop=1 (avg 1.0 min)" in lines[1]
    assert lines[-1].startswith("  wall by phase: ")
    assert "restore 70.0" in lines[-1]
    assert "builds:" not in out
    assert "plan report" not in out


def test_main_text_report_with_logs(gh, capsys, tmp_path):
    code, out = _run_main(capsys, "o/r", "42", "--logs", str(_logs_dir(tmp_path)))
    assert code == 0
    assert "  builds: 3 of 2 elements, 0.11 h (once: 0.08 h), dup x1.5 by count, x1.41 by time" in out
    assert "  plan report: predicted round-robin x1.4, single-owner core=3" in out


def test_main_compare_of_saved_json_files(capsys, tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(_result("111", RUN_JOBS)))
    b.write_text(json.dumps(_result("222", RUN_JOBS, branch="feature")))
    code, out = _run_main(capsys, "--compare", str(a), str(b), "--title", "A vs B")
    assert code == 0
    assert out.startswith("### A vs B")
    assert "| Run | 111 | 222 |" in out
    assert "| branch | main | feature |" in out


def test_main_compare_does_not_call_gh(monkeypatch, capsys, tmp_path):
    def boom(path):
        raise AssertionError(path)

    monkeypatch.setattr(r, "gh_json", boom)
    a = tmp_path / "a.json"
    a.write_text(json.dumps(_result("111", RUN_JOBS)))
    assert r.main(["--compare", str(a)]) == 0


def test_main_requires_repo_and_run_id(capsys):
    with pytest.raises(SystemExit) as exc:
        r.main([])
    assert exc.value.code == 2
    assert "repo and run_id are required" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["uncached", "round_robin", "single_owner", "waves"])
def test_main_plan_report_missing_a_key_is_a_clear_error(gh, capsys, tmp_path, missing):
    report = {k: v for k, v in PLAN_REPORT.items() if k != missing}
    with pytest.raises(SystemExit) as exc:
        r.main(["o/r", "42", "--json", "--logs", str(_logs_dir(tmp_path, report))])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "plan-report.json" in err
    assert repr(missing) in err or missing in err


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])
@pytest.mark.parametrize(
    "broken, missing",
    [
        ({"round_robin": {}}, "duplicate_factor"),
        ({"single_owner": {}}, "core"),
        ({"round_robin": 1.4}, "round_robin"),
        ({"single_owner": [3]}, "single_owner"),
        ({"round_robin": None}, "round_robin"),
    ],
    ids=["no-duplicate_factor", "no-core", "rr-not-a-dict", "so-not-a-dict", "rr-null"],
)
def test_main_plan_report_with_a_bad_nested_value_is_a_clear_error(gh, capsys, tmp_path, flags, broken, missing):
    report = {**PLAN_REPORT, **broken}
    with pytest.raises(SystemExit) as exc:
        r.main(["o/r", "42", *flags, "--logs", str(_logs_dir(tmp_path, report))])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "plan-report.json" in err
    assert missing in err


def test_main_plan_report_that_is_not_json_is_a_clear_error(gh, capsys, tmp_path):
    _logs_dir(tmp_path, report=None)
    (tmp_path / "plan-report.json").write_text("{not json")
    with pytest.raises(SystemExit) as exc:
        r.main(["o/r", "42", "--logs", str(tmp_path)])
    assert exc.value.code == 2
    assert "plan-report.json" in capsys.readouterr().err


def test_gh_json_runs_gh_api(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return subprocess.CompletedProcess(cmd, 0, stdout='{"jobs": []}', stderr="")

    monkeypatch.setattr(r.subprocess, "run", fake_run)
    assert r.gh_json("repos/o/r/actions/runs/1") == {"jobs": []}
    assert seen["cmd"] == ["gh", "api", "repos/o/r/actions/runs/1"]
    assert seen["kw"]["check"] is True
