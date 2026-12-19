"""Validate .github/auto-qa-tuning.json against the shared tuner schema and workflows."""

import json
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / ".github/auto-qa-tuning.json"
WORKFLOWS = REPO / ".github/workflows"


def _load_config():
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def test_auto_qa_tuning_schema():
    """Config matches tuna-os/.github/scripts/auto-qa-tuner.mjs validateConfig()."""
    config = _load_config()
    assert isinstance(config, dict)
    assert config.get("version") == 1

    for key in ("window_days", "min_sample_runs", "step"):
        value = config.get(key)
        assert isinstance(value, (int, float)) and not isinstance(value, bool)
        assert value > 0, f"{key} must be positive"

    gates = config.get("gates")
    assert isinstance(gates, list) and len(gates) > 0

    seen_names = set()
    for gate in gates:
        assert isinstance(gate, dict)
        for key in ("name", "workflow"):
            assert isinstance(gate.get(key), str) and gate[key]
        assert gate["name"] not in seen_names, f"duplicate gate name: {gate['name']}"
        seen_names.add(gate["name"])

        for key in ("alert_threshold", "min_threshold", "max_threshold"):
            threshold = gate.get(key)
            assert isinstance(threshold, (int, float)) and not isinstance(threshold, bool)
            assert 0 <= threshold <= 1, f"{gate['name']}.{key} out of [0, 1]"

        assert gate["min_threshold"] <= gate["alert_threshold"] <= gate["max_threshold"]


def test_auto_qa_tuning_gates_reference_real_workflow_jobs():
    """Every configured gate points to a real workflow file and job in this repo."""
    config = _load_config()
    for gate in config["gates"]:
        workflow_path = WORKFLOWS / gate["workflow"]
        assert workflow_path.is_file(), f"missing workflow: {gate['workflow']}"
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        jobs = workflow.get("jobs") or {}
        known_names = set(jobs.keys()) | {
            job["name"] for job in jobs.values() if isinstance(job, dict) and job.get("name")
        }
        workflow_name = workflow.get("name")
        if isinstance(workflow_name, str) and workflow_name:
            known_names.add(workflow_name)
        assert gate["name"] in known_names, (
            f"gate {gate['name']!r} not found in {gate['workflow']} jobs ({sorted(known_names)})"
        )
