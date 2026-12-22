from pathlib import Path

import yaml

WORKFLOW = Path(__file__).parents[2] / ".github/workflows/multirunner-build.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text())["jobs"]


def named_step(job, name):
    return next(step for step in JOBS[job]["steps"] if step.get("name") == name)


def test_source_cache_keys_are_stable_across_runs():
    for job in ("build_core", "build_core_overflow", "build_deps", "build_early"):
        step = named_step(job, "Restore BuildStream sources")
        key = step["with"]["key"]

        assert "github.run_id" not in key
        assert "github.run_attempt" not in key
        assert key.startswith(
            "bst-sources-${{ env.IMAGE_NAME }}-${{ runner.os }}-${{ runner.arch }}-"
            "${{ hashFiles('elements/**/*.bst', 'project.conf', 'include/**', 'patches/**') }}-"
        )
        suffix = "-core" if job.startswith("build_core") else "-${{ matrix.chunk }}"
        assert key.endswith(suffix)
        assert step["with"]["restore-keys"].splitlines() == [
            "bst-sources-${{ env.IMAGE_NAME }}-${{ runner.os }}-${{ runner.arch }}-"
            "${{ hashFiles('elements/**/*.bst', 'project.conf', 'include/**', 'patches/**') }}-",
            "bst-sources-${{ env.IMAGE_NAME }}-${{ runner.os }}-${{ runner.arch }}-",
        ]


def test_source_cache_saves_only_run_when_exact_key_missed():
    for job in ("build_core", "build_deps", "build_early"):
        step = named_step(job, "Save BuildStream sources after checkpoint")

        assert step["uses"] .startswith("actions/cache/save@")
        assert "steps.sources.outputs.cache-hit != 'true'" in step["if"]
