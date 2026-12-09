"""Tests for scripts/chunkify.sh: the checks before it touches any image.

podman and sudo are stubs; the image work itself needs root and a real
image, so it is covered by the callers' builds.
"""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "chunkify.sh"
IMAGE_ID = "a" * 64


def run(tmp_path, *args, env=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "podman").write_text(f'#!/bin/sh\necho "{IMAGE_ID}"\n')
    (bin_dir / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    full_env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **(env or {})}
    command = ["bash", str(SCRIPT), *map(str, args)]
    return subprocess.run(command, capture_output=True, text=True, env=full_env)


def test_skip_does_nothing(tmp_path):
    result = run(tmp_path, "localhost/x:latest", env={"BUILD_SKIP_CHUNKIFY": "1"})
    assert result.returncode == 0
    assert "Skipping chunkify" in result.stdout


def test_refuses_an_image_without_a_bound_ownership_manifest(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    result = run(tmp_path, "--project-dir", project, "localhost/x:latest")
    assert result.returncode == 1
    assert f"no validated ownership manifest bound to immutable image ID {IMAGE_ID}" in result.stderr


def test_names_the_missing_dakota_files(tmp_path):
    project = tmp_path / "project"
    owned = project / ".build-ownership" / IMAGE_ID
    owned.mkdir(parents=True)
    (owned / "fakecap-manifest.tsv").write_text("# manifest\n")
    (owned / "image-id").write_text(IMAGE_ID)
    result = run(tmp_path, "--project-dir", project, "localhost/x:latest")
    assert result.returncode == 1
    assert "scripts/ownership_metadata.py is missing; copy it from projectbluefin/dakota" in result.stderr


def test_usage_errors(tmp_path):
    assert run(tmp_path).returncode != 0
    assert run(tmp_path, "--bogus", "x").returncode == 2
