"""Tests for scripts/ci-build-matrix.py.

Tests the pure functions (chunk_list, make_chunk_name, compute_cache_key)
and the get_build_plan function with a mock plan file.
"""

import hashlib
import importlib.util
import os
import re
import subprocess
import tempfile
from pathlib import Path

# Load ci-build-matrix.py as a module (hyphen in filename prevents regular import)
SCRIPT_PATH = str(Path(__file__).resolve().parent.parent.parent / "scripts" / "ci-build-matrix.py")
spec = importlib.util.spec_from_file_location("ci_build_matrix", SCRIPT_PATH)
ci_build_matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_build_matrix)

chunk_list = ci_build_matrix.chunk_list
make_chunk_name = ci_build_matrix.make_chunk_name
sanitize_chunk_label = ci_build_matrix.sanitize_chunk_label
compute_cache_key = ci_build_matrix.compute_cache_key
get_build_plan = ci_build_matrix.get_build_plan


class TestChunkList:
    """Tests for chunk_list() — round-robin distribution."""

    def test_empty_list(self):
        assert chunk_list([], 3) == [[], [], []]

    def test_single_chunk(self):
        data = [1, 2, 3]
        result = chunk_list(data, 1)
        assert result == [[1, 2, 3]]

    def test_two_chunks(self):
        data = [1, 2, 3, 4]
        result = chunk_list(data, 2)
        # Round-robin: [1, 3], [2, 4]
        assert result == [[1, 3], [2, 4]]

    def test_more_chunks_than_items(self):
        data = [1, 2]
        result = chunk_list(data, 4)
        assert len(result) == 4
        assert result[0] == [1]
        assert result[1] == [2]
        assert result[2] == []
        assert result[3] == []

    def test_odd_items(self):
        data = [1, 2, 3, 4, 5]
        result = chunk_list(data, 3)
        # Round-robin: [1, 4], [2, 5], [3]
        assert result == [[1, 4], [2, 5], [3]]


class TestMakeChunkName:
    """Tests for make_chunk_name() — descriptive chunk naming."""

    def test_empty_elements(self):
        assert make_chunk_name(0, []) == "chunk0"

    def test_single_element(self):
        elements = [{"name": "oci/layers/bluefin.bst", "state": "wait", "key": "abc"}]
        name = make_chunk_name(1, elements)
        assert name == "chunk1-bluefin"

    def test_extracts_label_from_path(self):
        elements = [{"name": "components/nested/devel/base.bst", "state": "cached", "key": ""}]
        name = make_chunk_name(3, elements)
        assert name == "chunk3-base"

    def test_shell_metacharacters_are_stripped(self):
        # Chunk names reach `run:` shell bodies and GHCR refs verbatim.
        elements = [{"name": "components/a;id`whoami`.bst", "state": "wait", "key": ""}]
        name = make_chunk_name(2, elements)
        assert name == "chunk2-a-id-whoami-"
        assert not (set(name) & set("$`;&|<>()'\"\\ \n\t/"))

    def test_label_reducible_to_nothing_falls_back_to_index(self):
        elements = [{"name": "components/;;;.bst", "state": "wait", "key": ""}]
        assert make_chunk_name(5, elements) == "chunk5"


class TestSanitizeChunkLabel:
    """Tests for sanitize_chunk_label() — chunk names are interpolated into shell."""

    def test_ordinary_names_are_unchanged(self):
        # Guards the GHCR cache tags of existing chunks against churn.
        for label in ("popt", "gtk-4", "python3.14", "llvm_18", "webkit2gtk-4.1"):
            assert sanitize_chunk_label(label) == label

    def test_rejects_shell_and_path_metacharacters(self):
        for label in ("a;rm -rf /", "a$(id)", "a`id`", "a|b", "a&b", "a\nb", "a/b", "a'b\"c"):
            cleaned = sanitize_chunk_label(label)
            assert re.fullmatch(r"[A-Za-z0-9._-]*", cleaned), cleaned

    def test_strips_leading_dash_and_dot(self):
        assert sanitize_chunk_label("--rm").startswith("rm")
        assert sanitize_chunk_label("../../etc/passwd").startswith("etc")

    def test_length_is_bounded(self):
        assert len(sanitize_chunk_label("x" * 500)) <= 48


class TestComputeCacheKey:
    """Tests for compute_cache_key() — composite SHA-256."""

    def test_empty_elements(self):
        assert compute_cache_key([]) == ""

    def test_elements_without_keys(self):
        elements = [{"name": "a", "key": ""}, {"name": "b", "key": ""}]
        assert compute_cache_key(elements) == ""

    def test_single_key(self):
        elements = [{"name": "a", "key": "abc123"}]
        expected = hashlib.sha256(b"abc123").hexdigest()
        assert compute_cache_key(elements) == expected

    def test_multiple_keys_sorted(self):
        elements = [
            {"name": "b", "key": "bbb"},
            {"name": "a", "key": "aaa"},
        ]
        # Keys should be sorted
        combined = "aaa\nbbb"
        expected = hashlib.sha256(combined.encode()).hexdigest()
        assert compute_cache_key(elements) == expected

    def test_mixed_keys(self):
        elements = [
            {"name": "a", "key": "aaa"},
            {"name": "b", "key": ""},
            {"name": "c", "key": "ccc"},
        ]
        # Empty keys are filtered out
        combined = "aaa\nccc"
        expected = hashlib.sha256(combined.encode()).hexdigest()
        assert compute_cache_key(elements) == expected


class TestGetBuildPlan:
    """Tests for get_build_plan() — build plan parsing."""

    def test_parse_plan_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write(
                "core/glibc.bst||wait||key1\n"
                "core/systemd.bst||wait||key2\n"
                "core/gcc.bst||cached||key3\n"
            )
            plan_file = f.name

        try:
            elements = get_build_plan("target", plan_file=plan_file)
            # Only non-cached elements should be returned
            assert len(elements) == 2
            assert elements[0]["name"] == "core/glibc.bst"
            assert elements[0]["state"] == "wait"
            assert elements[0]["key"] == "key1"
            assert elements[1]["name"] == "core/systemd.bst"
        finally:
            os.unlink(plan_file)

    def test_parse_empty_plan_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("")
            plan_file = f.name

        try:
            elements = get_build_plan("target", plan_file=plan_file)
            assert elements == []
        finally:
            os.unlink(plan_file)

    def test_parse_all_cached(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write("core/all.bst||cached||key1\n")
            plan_file = f.name

        try:
            elements = get_build_plan("target", plan_file=plan_file)
            assert elements == []
        finally:
            os.unlink(plan_file)

    def test_skip_malformed_lines(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write(
                "valid.bst||wait||k1\n"
                "||bad||\n"
                "also-valid.bst||wait||k2\n"
            )
            plan_file = f.name

        try:
            elements = get_build_plan("target", plan_file=plan_file)
            assert len(elements) == 2
            assert elements[0]["name"] == "valid.bst"
            assert elements[1]["name"] == "also-valid.bst"
        finally:
            os.unlink(plan_file)

    def test_invokes_bst_show_with_arch_override(self, monkeypatch):
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=(
                    "@@BSTCI@@core/glibc.bst||cached||key1||[]||[]@@END@@\n"
                    "@@BSTCI@@target/image.bst||wait||key2||- core/glibc.bst||[]@@END@@\n"
                ),
            )

        monkeypatch.setattr(ci_build_matrix.subprocess, "run", fake_run)

        elements = get_build_plan("target/image.bst", arch="aarch64")

        assert elements == [
            {"name": "target/image.bst", "state": "wait", "key": "key2"}
        ]
        assert calls == [
            (
                [
                    "bst",
                    "-o",
                    "arch",
                    "aarch64",
                    "show",
                    "--deps",
                    "all",
                    "--order",
                    "stage",
                    "--format",
                    ci_build_matrix.graph_plan.SHOW_FORMAT,
                    "target/image.bst",
                ],
                {"capture_output": True, "text": True, "check": True},
            )
        ]

    def test_invokes_bst_show_without_empty_arch_override(self, monkeypatch):
        def fake_run(command, **kwargs):
            assert command[:2] == ["bst", "show"]
            assert kwargs == {"capture_output": True, "text": True, "check": True}
            return subprocess.CompletedProcess(command, 0, stdout="")

        monkeypatch.setattr(ci_build_matrix.subprocess, "run", fake_run)

        assert get_build_plan("target/image.bst", arch="") == []


class TestPlanSummary:
    """plan-summary.md counts (bst-ci#89, item 1)."""

    def test_counts_from_legacy_plan(self):
        raw = (
            "core/glibc.bst||wait||key1\n"
            "core/systemd.bst||cached||key2\n"
            "leaf/a.bst||wait||key3\n"
        )
        assert ci_build_matrix.plan_counts(raw) == (3, 1)

    def test_counts_from_framed_show(self):
        raw = (
            "@@BSTCI@@core/glibc.bst||cached||key1||[]||[]@@END@@\n"
            "@@BSTCI@@leaf/a.bst||wait||key2||- core/glibc.bst||[]@@END@@\n"
        )
        assert ci_build_matrix.plan_counts(raw) == (2, 1)

    def test_counts_ignore_blank_and_malformed_lines(self):
        raw = "\ncore/glibc.bst||wait||key1\nnot-a-record\n"
        assert ci_build_matrix.plan_counts(raw) == (1, 0)

    def test_summary_markdown_lists_plan_counts(self):
        raw = (
            "core/glibc.bst||wait||key1\n"
            "core/systemd.bst||cached||key2\n"
            "leaf/a.bst||wait||key3\n"
        )
        text = ci_build_matrix.plan_summary_markdown(
            raw, planned=2, remote_cached=1, core=1, chunks=[1], cache_keys=2
        )
        assert "### Build plan" in text
        assert "| Total in `bst show` | 3 |" in text
        assert "| Cached locally | 1 |" in text
        assert "| On a remote cache | 1 |" in text
        assert "| Planned (uncached) | 2 |" in text
        assert "| Core | 1 |" in text
        assert "| Chunks | 1 |" in text
        assert "| Cache keys computed | 2 |" in text
        assert "Chunk sizes: 1" in text

    def test_summary_markdown_handles_no_chunks(self):
        text = ci_build_matrix.plan_summary_markdown(
            "", planned=0, remote_cached=0, core=0, chunks=[], cache_keys=0
        )
        assert "| Chunks | 0 |" in text
        assert "Chunk sizes: none" in text

    def test_write_plan_summary_writes_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        ci_build_matrix.write_plan_summary("hello\n")
        assert (tmp_path / "plan-summary.md").read_text() == "hello\n"

    def test_main_writes_plan_summary(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "build-plan.txt").write_text(
            "core/glibc.bst||wait||key1\n"
            "core/systemd.bst||cached||key2\n"
            "leaf/a.bst||wait||key3\n"
            "leaf/b.bst||wait||key4\n"
            "leaf/c.bst||wait||key5\n"
            "target.bst||wait||key6\n"
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            ci_build_matrix.sys, "argv", ["ci-build-matrix.py", "target.bst", "3", "2"]
        )

        ci_build_matrix.main()

        capsys.readouterr()
        summary = (tmp_path / "plan-summary.md").read_text()
        # systemd is cached, so 5 of the 6 elements are planned; the
        # target is built by build_final, so 2 leaves fill 2 chunks.
        assert "| Total in `bst show` | 6 |" in summary
        assert "| Cached locally | 1 |" in summary
        assert "| Planned (uncached) | 5 |" in summary
        assert "| Core | 2 |" in summary
        assert "| Chunks | 2 |" in summary

    def test_main_writes_summary_when_nothing_to_build(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "build-plan.txt").write_text("target.bst||cached||key1\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            ci_build_matrix.sys, "argv", ["ci-build-matrix.py", "target.bst", "5", "2"]
        )

        ci_build_matrix.main()

        capsys.readouterr()
        summary = (tmp_path / "plan-summary.md").read_text()
        assert "| Total in `bst show` | 1 |" in summary
        assert "| Cached locally | 1 |" in summary
        assert "| Planned (uncached) | 0 |" in summary
        assert "| Chunks | 0 |" in summary


class TestMainInProcess:
    """In-process equivalents of test_ci_build_matrix_cli.py's subprocess
    tests. The CLI suite drives main() as a subprocess to test the real
    executable, but a subprocess isn't visible to a coverage instrumentation
    run against this process, so main()'s body reads as uncovered despite
    being exercised end-to-end. These calls hit the same code paths in-process
    so coverage reflects the CLI suite's actual reach."""

    def test_full_pipeline_splits_core_and_chunks(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "build-plan.txt").write_text(
            "core/glibc.bst||wait||key1\n"
            "core/systemd.bst||wait||key2\n"
            "leaf/a.bst||wait||key3\n"
            "leaf/b.bst||wait||key4\n"
            "leaf/c.bst||wait||key5\n"
            "target.bst||wait||key6\n"
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(ci_build_matrix.sys, "argv", ["ci-build-matrix.py", "target.bst", "3", "2"])

        ci_build_matrix.main()

        data = __import__("json").loads(capsys.readouterr().out)
        assert data["core"] == "core/glibc.bst core/systemd.bst"
        assert data["final"] == "target.bst"
        assert data["final_key"] == "key6"
        all_chunk_targets = " ".join(data["matrix"].values())
        assert "target.bst" not in all_chunk_targets
        assert len(data["matrix"]) == 3
        assert set(data["cache_keys"].keys()) == set(data["matrix"].keys())


class TestComputeFinalKey:
    """Tests for compute_final_key() and extra final target queries."""

    def test_single_target_returns_exact_full_key(self):
        raw = "@@BSTCI@@target.bst||wait||529ddb0dabcd||[]||[]@@END@@\n"
        assert ci_build_matrix.compute_final_key(raw, "target.bst") == "529ddb0dabcd"

    def test_extra_targets_fold_into_final_key_and_detect_changes(self):
        raw_base = (
            "@@BSTCI@@oci/xfce-linux.bst||wait||529ddb0d1111||[]||[]@@END@@\n"
            "@@BSTCI@@oci/layers/brussels-retro.bst||wait||abcd0001||[]||[]@@END@@\n"
        )
        raw_changed_variant = raw_base.replace("abcd0001", "abcd0002")
        raw_changed_final = raw_base.replace("529ddb0d1111", "529ddb0d2222")
        k1 = ci_build_matrix.compute_final_key(
            raw_base, "oci/xfce-linux.bst", ["oci/layers/brussels-retro.bst"]
        )
        k2 = ci_build_matrix.compute_final_key(
            raw_changed_variant, "oci/xfce-linux.bst", ["oci/layers/brussels-retro.bst"]
        )
        k3 = ci_build_matrix.compute_final_key(
            raw_changed_final, "oci/xfce-linux.bst", ["oci/layers/brussels-retro.bst"]
        )
        assert k1.startswith("529ddb0d1111-")
        assert len({k1, k2, k3}) == 3

    def test_missing_target_or_variant_key_returns_empty(self):
        raw = "@@BSTCI@@oci/xfce-linux.bst||wait||529ddb0d1111||[]||[]@@END@@\n"
        assert ci_build_matrix.compute_final_key(raw, "missing.bst") == ""
        assert (
            ci_build_matrix.compute_final_key(
                raw, "oci/xfce-linux.bst", ["oci/layers/brussels-retro.bst"]
            )
            == ""
        )

    def test_read_plan_output_queries_extra_targets_with_deps_none(self, monkeypatch):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            name = command[-1]
            return subprocess.CompletedProcess(
                command, 0, stdout=f"@@BSTCI@@{name}||wait||k-{name}||[]||[]@@END@@\n"
            )

        monkeypatch.setattr(ci_build_matrix.subprocess, "run", fake_run)
        raw = ci_build_matrix.read_plan_output(
            "oci/xfce-linux.bst", extra_targets=["oci/layers/brussels-retro.bst"]
        )
        assert len(calls) == 2
        assert "--deps" in calls[1] and calls[1][calls[1].index("--deps") + 1] == "none"
        assert calls[1][-1] == "oci/layers/brussels-retro.bst"
        keys = ci_build_matrix.all_keys_from_output(raw)
        assert keys == {
            "oci/xfce-linux.bst": "k-oci/xfce-linux.bst",
            "oci/layers/brussels-retro.bst": "k-oci/layers/brussels-retro.bst",
        }

    def test_nothing_to_build_emits_empty_matrix(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "build-plan.txt").write_text("target.bst||cached||key1\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(ci_build_matrix.sys, "argv", ["ci-build-matrix.py", "target.bst", "5", "2"])

        ci_build_matrix.main()

        data = __import__("json").loads(capsys.readouterr().out)
        assert data == {"core": "", "matrix": {}, "cache_keys": {}, "final": "target.bst"}

    def test_missing_required_args_exits_with_usage(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(ci_build_matrix.sys, "argv", ["ci-build-matrix.py"])

        try:
            ci_build_matrix.main()
            raise AssertionError("expected SystemExit")
        except SystemExit as exc:
            assert exc.code == 1

        assert "Usage:" in capsys.readouterr().err


class TestStructuredEvents:
    """JSON event lines on stderr (bst-ci#89, steps 1 and 3)."""

    @staticmethod
    def _events(err):
        import json

        return [json.loads(line) for line in err.splitlines() if line.startswith("{")]

    def test_log_event_writes_one_json_line_to_stderr(self, capsys):
        ci_build_matrix.log_event("x", a=1)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert self._events(captured.err) == [{"event": "x", "a": 1}]

    def test_main_emits_plan_and_chunk_events(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "build-plan.txt").write_text(
            "core/glibc.bst||wait||key1\n"
            "core/systemd.bst||cached||key2\n"
            "leaf/a.bst||wait||key3\n"
            "leaf/b.bst||wait||key4\n"
            "leaf/c.bst||wait||key5\n"
            "target.bst||wait||key6\n"
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            ci_build_matrix.sys, "argv", ["ci-build-matrix.py", "target.bst", "3", "2"]
        )
        ci_build_matrix.main()
        captured = capsys.readouterr()
        import json

        result = json.loads(captured.out)
        events = self._events(captured.err)
        plan = [e for e in events if e["event"] == "build_plan_generated"]
        assert len(plan) == 1
        assert plan[0]["total_elements"] == 6
        assert plan[0]["cached_elements"] == 1
        assert plan[0]["uncached_elements"] == 5
        assert plan[0]["num_chunks"] == len(result["matrix"])
        assert plan[0]["cache_keys_computed"] == len(result["cache_keys"])
        chunks = {e["chunk_name"]: e for e in events if e["event"] == "chunk_generated"}
        assert set(chunks) == set(result["matrix"])
        for name, e in chunks.items():
            assert e["element_count"] == len(result["matrix"][name].split())
            assert e["cache_key"] == result["cache_keys"].get(name)

    def test_main_emits_plan_event_when_nothing_to_build(self, tmp_path, monkeypatch, capsys):
        (tmp_path / "build-plan.txt").write_text("target.bst||cached||key1\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            ci_build_matrix.sys, "argv", ["ci-build-matrix.py", "target.bst", "5", "2"]
        )
        ci_build_matrix.main()
        plan = [e for e in self._events(capsys.readouterr().err) if e["event"] == "build_plan_generated"]
        assert len(plan) == 1
        assert plan[0]["total_elements"] == 1 and plan[0]["num_chunks"] == 0


def test_single_owner_fallback_replans_remote_available_dependencies():
    raw = (
        "@@BSTCI@@core/glibc.bst||wait||key1||[]||[]@@END@@\n"
        "@@BSTCI@@leaf/a.bst||wait||key3||\n- core/glibc.bst||[]@@END@@\n"
        "@@BSTCI@@leaf/b.bst||wait||key4||\n- core/glibc.bst||[]@@END@@\n"
        "@@BSTCI@@target.bst||wait||key6||\n- leaf/a.bst\n- leaf/b.bst||[]@@END@@\n"
    )
    availability = (
        "available core/glibc.bst\n"
        "available leaf/a.bst\n"
        "available leaf/b.bst\n"
    )

    pruned = ci_build_matrix.single_owner_split(raw, "target.bst", 2, availability)
    fallback = ci_build_matrix.single_owner_split(raw, "target.bst", 2, peel=False)

    assert pruned == ([], [])
    assert fallback == (
        ["core/glibc.bst"],
        [["leaf/a.bst"], ["leaf/b.bst"]],
    )
