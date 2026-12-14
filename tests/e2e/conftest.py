"""Shared fixtures for offline end-to-end tests under tests/e2e/."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"


@pytest.fixture
def repo_root():
    """Return the repository root path."""
    return REPO_ROOT


@pytest.fixture
def run_script():
    """Run a script under scripts/ as a subprocess and return CompletedProcess."""

    def _run(
        script_name: str,
        *args: object,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        full_env = {**os.environ, **(env or {})}
        return subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / script_name), *map(str, args)],
            cwd=cwd,
            env=full_env,
            input=input_text,
            capture_output=True,
            text=True,
            check=check,
        )

    return _run


@pytest.fixture
def stub_bin(tmp_path: Path):
    """Create executable CLI stubs on PATH for offline E2E runs."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()

    def _make(name: str, body: str) -> Path:
        stub = bin_dir / name
        stub.write_text(f"#!{sys.executable}\n{body}")
        stub.chmod(0o755)
        return stub

    def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
        return {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            **(extra or {}),
        }

    return _make, _env
