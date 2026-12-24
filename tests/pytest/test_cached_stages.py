"""Tests for scripts/cached_stages.py (oras is faked)."""

import json
import subprocess
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2]))

import scripts.cached_stages as cs

BASE = "ghcr.io/tuna-os/ohio/cache-ohio"
DATA = {
    "core": "a.bst b.bst",
    "core_key": "corekey",
    "matrix": {"early0-linux": "linux.bst", "chunk0-deps": "boot.bst", "chunk1-apps": "apps.bst"},
    "cache_keys": {"early0-linux": "k-early", "chunk0-deps": "k-deps", "chunk1-apps": "k-apps"},
    "early": ["early0-linux"],
}


def fake_registry(present):
    def run(cmd, capture_output=True):
        return subprocess.CompletedProcess(cmd, 0 if cmd[-1] in present else 1)

    return run


def test_stages_on_ghcr_get_no_job():
    present = {f"{BASE}-early0-linux:k-early", f"{BASE}-chunk1-apps:k-apps", f"{BASE}-core:corekey"}
    result = cs.plan(BASE, DATA, run=fake_registry(present))
    assert result["early_keys"] == [] and result["late_keys"] == ["chunk0-deps"]
    assert result["core_cached"] is True and result["core_tag"] == "corekey"


def test_nothing_on_ghcr_runs_everything():
    result = cs.plan(BASE, DATA, run=fake_registry(set()))
    assert result["early_keys"] == ["early0-linux"]
    assert result["late_keys"] == ["chunk0-deps", "chunk1-apps"]
    assert result["core_cached"] is False and result["core_tag"] == "latest"


def test_missing_optional_matrix_fields_run_stages_as_late_chunks():
    data = {"matrix": {"chunk0-deps": "boot.bst"}}

    result = cs.plan(BASE, data, run=fake_registry(set()))

    assert result["early_keys"] == []
    assert result["late_keys"] == ["chunk0-deps"]
    assert result["core_cached"] is False
    assert result["final_cached"] is False


def test_empty_matrix_data_produces_an_empty_plan():
    result = cs.plan(BASE, {}, run=fake_registry(set()))

    assert result["early_keys"] == []
    assert result["late_keys"] == []
    assert result["core_cached"] is False
    assert result["final_cached"] is False


def test_a_stage_without_a_key_always_runs():
    data = {**DATA, "cache_keys": {}, "core_key": ""}
    present = {f"{BASE}-chunk1-apps:", f"{BASE}-core:"}
    result = cs.plan(BASE, data, run=fake_registry(present))
    assert result["late_keys"] == ["chunk0-deps", "chunk1-apps"]
    assert result["core_cached"] is False


def test_a_ref_prefix_scopes_the_exact_key_lookup():
    present = {f"{BASE}-early0-linux:ref-abc-k-early", f"{BASE}-core:ref-abc-corekey"}
    result = cs.plan(BASE, DATA, prefix="ref-abc-", run=fake_registry(present))
    assert result["early_keys"] == [] and result["late_keys"] == ["chunk0-deps", "chunk1-apps"]
    assert result["core_cached"] is True and result["core_tag"] == "ref-abc-corekey"


def test_a_ref_does_not_use_the_default_branch_exact_keys():
    # The unprefixed complete tags exist, but they were written by main.
    present = {f"{BASE}-early0-linux:k-early", f"{BASE}-chunk1-apps:k-apps", f"{BASE}-core:corekey"}
    result = cs.plan(BASE, DATA, prefix="ref-abc-", run=fake_registry(present))
    assert result["early_keys"] == ["early0-linux"]
    assert result["late_keys"] == ["chunk0-deps", "chunk1-apps"]
    assert result["core_cached"] is False and result["core_tag"] == "latest"


def test_missing_oras_counts_as_not_there():
    def run(cmd, capture_output=True):
        raise FileNotFoundError("oras")

    result = cs.plan(BASE, DATA, run=run)
    assert result["core_cached"] is False
    assert result["late_keys"] == ["chunk0-deps", "chunk1-apps"]


def test_outputs_are_github_step_outputs(tmp_path, capsys, monkeypatch):
    matrix = tmp_path / "matrix.json"
    matrix.write_text(json.dumps({"core": "", "matrix": {}, "cache_keys": {}, "final": "t.bst"}))
    monkeypatch.setattr(cs.subprocess, "run", fake_registry(set()))
    assert cs.main([BASE, str(matrix)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "early_keys=[]",
        "late_keys=[]",
        "core_cached=false",
        "core_tag=latest",
        "final_cached=false",
        "final_tag=",
    ]


def test_final_cached_tracks_final_key_on_ghcr():
    data = {**DATA, "final_key": "529ddb0d1111"}
    present = {f"{BASE}-final:529ddb0d1111"}
    assert cs.plan(BASE, data, run=fake_registry(present))["final_cached"] is True

    changed = {**DATA, "final_key": "529ddb0d2222"}
    assert cs.plan(BASE, changed, run=fake_registry(present))["final_cached"] is False

    empty = {**DATA, "final_key": ""}
    assert cs.plan(BASE, empty, run=fake_registry({f"{BASE}-final:"}))["final_cached"] is False

def test_final_tag_carries_the_cache_scope_prefix():
    data = {**DATA, "final_key": "529ddb0d1111"}
    scoped = {f"{BASE}-final:ref-abc-529ddb0d1111"}
    result = cs.plan(BASE, data, prefix="ref-abc-", run=fake_registry(scoped))
    assert result["final_cached"] is True
    assert result["final_tag"] == "ref-abc-529ddb0d1111"
    # An unscoped archive is never trusted by a scoped ref.
    unscoped = {f"{BASE}-final:529ddb0d1111"}
    assert cs.plan(BASE, data, prefix="ref-abc-", run=fake_registry(unscoped))["final_cached"] is False
    assert cs.plan(BASE, data, run=fake_registry(unscoped))["final_tag"] == "529ddb0d1111"


def test_on_ghcr_runs_the_exact_manifest_lookup(capsys):
    calls = []

    def run(command, capture_output=False):
        calls.append((command, capture_output))
        return subprocess.CompletedProcess(command, 0 if len(calls) == 1 else 1)

    assert cs.on_ghcr(BASE, "core", "key", run=run, prefix="ref-abc-")
    assert not cs.on_ghcr(BASE, "final", "finalkey", run=run)
    assert calls == [
        (["oras", "manifest", "fetch", f"{BASE}-core:ref-abc-key"], True),
        (["oras", "manifest", "fetch", f"{BASE}-final:finalkey"], True),
    ]
    assert capsys.readouterr().err == (
        f"{BASE}-core:ref-abc-key: on GHCR, no job\n"
        f"{BASE}-final:finalkey: not there\n"
    )


def test_outputs_encode_true_flags_and_nonempty_keys():
    assert cs.outputs(
        {
            "early_keys": ["early0"],
            "late_keys": ["chunk1"],
            "core_cached": True,
            "core_tag": "ref-core",
            "final_cached": True,
            "final_tag": "ref-final",
        }
    ) == "\n".join(
        [
            'early_keys=["early0"]',
            'late_keys=["chunk1"]',
            "core_cached=true",
            "core_tag=ref-core",
            "final_cached=true",
            "final_tag=ref-final",
        ]
    )


def test_main_passes_the_optional_key_prefix(tmp_path, capsys, monkeypatch):
    matrix = tmp_path / "matrix.json"
    matrix.write_text(json.dumps({"core": "a.bst", "core_key": "corekey", "matrix": {}, "cache_keys": {}}))
    seen = []
    real_plan = cs.plan

    def plan(base, data, run=subprocess.run, prefix=""):
        seen.append(prefix)
        return real_plan(base, data, run, prefix)

    monkeypatch.setattr(cs, "plan", plan)
    monkeypatch.setattr(cs.subprocess, "run", fake_registry(set()))
    assert cs.main([BASE, str(matrix), "ref-abc-"]) == 0
    assert seen == ["ref-abc-"]
    assert capsys.readouterr().out.splitlines() == [
        "early_keys=[]",
        "late_keys=[]",
        "core_cached=false",
        "core_tag=latest",
        "final_cached=false",
        "final_tag=",
    ]


def test_main_adds_the_core_key_suffix_to_core_only(tmp_path, capsys, monkeypatch):
    """prune_public_cached: an unpruned core archive must not count as cached."""
    matrix = tmp_path / "matrix.json"
    matrix.write_text(json.dumps(DATA))
    unpruned = {f"{BASE}-core:ref-abc-corekey", f"{BASE}-chunk1-apps:ref-abc-k-apps"}
    pruned = unpruned | {f"{BASE}-core:ref-abc-corekey-pruned"}

    def run(present, suffix):
        monkeypatch.setattr(
            cs, "on_ghcr", lambda base, stage, key, run, prefix: f"{base}-{stage}:{prefix}{key}" in present
        )
        assert cs.main([BASE, str(matrix), "ref-abc-", suffix]) == 0
        return capsys.readouterr().out.splitlines()

    off = run(pruned, "")
    assert "core_cached=true" in off and "core_tag=ref-abc-corekey" in off
    on = run(pruned, "-pruned")
    assert "core_cached=true" in on and "core_tag=ref-abc-corekey-pruned" in on
    first = run(unpruned, "-pruned")
    assert "core_cached=false" in first and "core_tag=latest" in first
    # Chunk keys keep the form that callers restore.
    assert 'late_keys=["chunk0-deps"]' in first


def test_main_adds_no_suffix_to_a_plan_without_a_core(tmp_path, capsys, monkeypatch):
    matrix = tmp_path / "matrix.json"
    matrix.write_text(json.dumps({"core": "", "core_key": "", "matrix": {}, "cache_keys": {}}))
    monkeypatch.setattr(cs.subprocess, "run", fake_registry({f"{BASE}-core:-pruned"}))
    assert cs.main([BASE, str(matrix), "", "-pruned"]) == 0
    assert "core_cached=false" in capsys.readouterr().out.splitlines()
