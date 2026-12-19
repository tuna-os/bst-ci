"""Check the caller examples in this repo's Markdown against the workflow inputs.

Consumers copy these examples. GitHub rejects a `workflow_call` that passes an
undeclared input, so an example that names an input the workflow does not
declare, or that leaves out a required one, fails the caller's run before any
job starts (#41).
"""
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github/workflows"
USES = re.compile(r"^tuna-os/bst-ci/\.github/workflows/([^@]+)@(\S+)$")
# A full commit SHA, or a placeholder for one such as <sha>.
COMMIT_REF = re.compile(r"^(?:[0-9a-f]{40}|<[^<>\s]+>)$")
FENCE = re.compile(r"^```ya?ml[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL)


def markdown_files():
    return sorted(
        p for p in REPO.rglob("*.md")
        if ".git" not in p.relative_to(REPO).parts
    )


def caller_examples():
    """Yield (location, workflow file name, ref, `with:` mapping) per example job."""
    for md in markdown_files():
        text = md.read_text()
        for match in FENCE.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            location = f"{md.relative_to(REPO)}:{line}"
            doc = yaml.safe_load(match.group(1))
            if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
                continue
            for job in doc["jobs"].values():
                uses = USES.match(str((job or {}).get("uses", "")))
                if uses:
                    yield location, uses.group(1), uses.group(2), job.get("with") or {}


def declared_inputs(workflow_file):
    workflow = yaml.safe_load((WORKFLOWS / workflow_file).read_text())
    # PyYAML reads the bare `on:` key as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    return triggers["workflow_call"].get("inputs") or {}


EXAMPLES = list(caller_examples())

# Reusable only inside this repository: canary.yml calls it with
# `uses: ./...`, and no consumer may.
INTERNAL = {"canary-final.yml"}


def test_every_reusable_workflow_has_a_checked_example():
    reusable = {
        p.name for p in WORKFLOWS.glob("*.yml")
        if "workflow_call" in (yaml.safe_load(p.read_text()).get(True) or {})
    }
    assert reusable, "no reusable workflows found"
    assert reusable - INTERNAL <= {name for _, name, _, _ in EXAMPLES}


@pytest.mark.parametrize(
    "location,workflow_file,ref",
    [(loc, name, ref) for loc, name, ref, _ in EXAMPLES],
    ids=[f"{loc}:{name}" for loc, name, _, _ in EXAMPLES],
)
def test_example_pins_a_commit(location, workflow_file, ref):
    # The caller's job token goes to the code that the ref names, and
    # multirunner-build.yml asks for `packages: write`. A branch ref runs each
    # new push to that branch in the caller with no change in the caller's
    # repository. This repository has no tags, so a commit is the only fixed ref.
    assert COMMIT_REF.match(ref), (
        f"{location} calls {workflow_file}@{ref}; an example must name a "
        "commit SHA or a placeholder such as <sha>, not a branch"
    )


@pytest.mark.parametrize(
    "location,workflow_file,with_",
    [(loc, name, with_) for loc, name, _, with_ in EXAMPLES],
    ids=[f"{loc}:{name}" for loc, name, _, _ in EXAMPLES],
)
def test_example_passes_only_declared_inputs(location, workflow_file, with_):
    assert (WORKFLOWS / workflow_file).is_file(), (
        f"{location} calls {workflow_file}, which does not exist"
    )
    inputs = declared_inputs(workflow_file)

    undeclared = sorted(set(with_) - set(inputs))
    assert not undeclared, (
        f"{location} passes inputs {workflow_file} does not declare: {undeclared}"
    )

    required = {name for name, spec in inputs.items() if spec.get("required")}
    missing = sorted(required - set(with_))
    assert not missing, (
        f"{location} omits required inputs of {workflow_file}: {missing}"
    )
