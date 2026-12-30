"""Tests for scripts/chunkify.sh: the checks before it touches any image.

podman and sudo are stubs; the image work itself needs root and a real
image, so it is covered by the callers' builds.
"""

import hashlib
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "chunkify.sh"
IMAGE_ID = "a" * 64


def run(tmp_path, *args, env=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if not (bin_dir / "podman").exists():
        (bin_dir / "podman").write_text(f'#!/bin/sh\necho "{IMAGE_ID}"\n')
    if not (bin_dir / "sudo").exists():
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
    assert run(tmp_path).returncode == 2
    assert run(tmp_path, "--bogus", "x").returncode == 2
    assert run(tmp_path, "--oci-dir", tmp_path).returncode == 2


@pytest.mark.parametrize(("option", "value"), [("--version-id", "20261230"), ("--remove", "/usr/x")])
def test_rootfs_edits_require_oci_dir(tmp_path, option, value):
    result = run(tmp_path, option, value, "localhost/x:latest")
    assert result.returncode == 2
    assert "--oci-dir" in result.stderr


def _write_blob(oci_dir: Path, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    blob = oci_dir / "blobs" / "sha256" / digest
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(payload)
    return f"sha256:{digest}"


def _make_tar_layer(entries: list[tuple[str, bytes | None, int]]) -> bytes:
    """Build a tar layer with regular files or directories (`content is None`) at `mtime`."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, content, mtime in entries:
            info = tarfile.TarInfo(name=name)
            info.mtime = mtime
            if content is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            else:
                info.size = len(content)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_oci_layout(oci_dir: Path, mtime: int = 1_700_000_000) -> str:
    oci_dir.mkdir(parents=True, exist_ok=True)
    (oci_dir / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}\n')
    layer0 = _make_tar_layer(
        [
            ("usr", None, mtime),
            ("usr/lib", None, mtime),
            ("usr/lib/os-release", b'NAME="Brussels"\nVERSION_ID="0"\nIMAGE_VERSION="0"\n', mtime),
            ("usr/share", None, mtime),
            ("usr/share/wayland-sessions", None, mtime),
            ("usr/share/wayland-sessions/gnome.desktop", b"[Desktop Entry]\n", mtime),
            ("usr/share/wayland-sessions/xfwl4.desktop", b"[Desktop Entry]\n", mtime),
            ("etc", None, mtime),
            ("etc/old.conf", b"stale\n", mtime),
            ("etc/opaque", None, mtime),
            ("etc/opaque/stale", b"gone\n", mtime),
        ]
    )
    layer1 = _make_tar_layer(
        [
            ("etc/.wh.old.conf", b"", mtime),
            ("etc/opaque/.wh..wh..opq", b"", mtime),
            ("etc/opaque/fresh", b"kept\n", mtime),
        ]
    )
    l0_digest = _write_blob(oci_dir, layer0)
    l1_digest = _write_blob(oci_dir, layer1)
    config = {
        "architecture": "amd64",
        "os": "linux",
        "config": {"Labels": {"containers.bootc": "1"}},
    }
    cfg_bytes = json.dumps(config).encode()
    cfg_digest = _write_blob(oci_dir, cfg_bytes)
    manifest = {
        "schemaVersion": 2,
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": cfg_digest,
            "size": len(cfg_bytes),
        },
        "layers": [
            {"mediaType": "application/vnd.oci.image.layer.v1.tar", "digest": l0_digest, "size": len(layer0)},
            {"mediaType": "application/vnd.oci.image.layer.v1.tar", "digest": l1_digest, "size": len(layer1)},
        ],
    }
    m_bytes = json.dumps(manifest).encode()
    m_digest = _write_blob(oci_dir, m_bytes)
    (oci_dir / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": [{"digest": m_digest, "size": len(m_bytes)}]})
    )
    (oci_dir / ".dakota").mkdir(exist_ok=True)
    (oci_dir / ".dakota/ownership-final.json").write_text('{"schema":3,"binding":"oci-layout"}\n')
    return cfg_digest.removeprefix("sha256:")


def _install_single_pass_project(project: Path, snapshot_dir: Path) -> None:
    (project / "scripts").mkdir(parents=True, exist_ok=True)
    (project / "files/fakecap").mkdir(parents=True, exist_ok=True)
    (project / "scripts/ownership_export_removals.py").write_text(
        "import argparse, json, shutil\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--sidecar', required=True)\n"
        "p.add_argument('--output', required=True)\n"
        "p.add_argument('--remove', action='append', default=[])\n"
        "a = p.parse_args()\n"
        f"open({str(snapshot_dir / 'removals.json')!r}, 'w').write(json.dumps(a.remove))\n"
        "shutil.copyfile(a.sidecar, a.output)\n"
    )
    (project / "scripts/ownership_metadata.py").write_text(
        "import argparse, json, pathlib\n"
        "p = argparse.ArgumentParser()\n"
        "sub = p.add_subparsers(dest='cmd', required=True)\n"
        "r = sub.add_parser('rebind-exported')\n"
        "for k in ('--root', '--sidecar', '--image-id', '--arch', '--variant', '--output', '--manifest'):\n"
        "    r.add_argument(k)\n"
        "c = sub.add_parser('prepare-chunkify')\n"
        "for k in ('--sidecar', '--image-id', '--manifest', '--output'):\n"
        "    c.add_argument(k)\n"
        "a = p.parse_args()\n"
        "if a.cmd == 'rebind-exported':\n"
        "    pathlib.Path(a.output).write_text(json.dumps({'image_id': a.image_id, 'arch': a.arch}))\n"
        "    pathlib.Path(a.manifest).write_text('/usr/lib/os-release\\tbase\\tweekly\\n')\n"
        "else:\n"
        "    pathlib.Path(a.output).write_text(pathlib.Path(a.manifest).read_text())\n"
    )
    (project / "files/fakecap/fakecap-restore.c").write_text("int main(void) { return 0; }\n")
    fc = project / "files/fakecap/fakecap-restore"
    fc.write_text(
        "#!/bin/sh\n"
        f'printf "%s %s\\n" "$1" "$2" > {str(snapshot_dir / "fakecap.call")!r}\n'
    )
    fc.chmod(0o755)


def _install_chunkah_podman_stub(bin_dir: Path, snapshot_dir: Path) -> None:
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "podman").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, shutil, sys\n"
        "args = sys.argv[1:]\n"
        f"snap = pathlib.Path({str(snapshot_dir)!r})\n"
        "with open(snap / 'podman.calls', 'a') as f:\n"
        "    f.write(json.dumps(args) + '\\n')\n"
        "if args[0] == 'pull' and args[-1].startswith('oci:'):\n"
        f"    print({IMAGE_ID!r})\n"
        "elif args[0] == 'run':\n"
        "    mounts = {}\n"
        "    env_args = {}\n"
        "    for idx, tok in enumerate(args):\n"
        "        if tok == '-v':\n"
        "            src, dst, _ = args[idx + 1].split(':')\n"
        "            mounts[dst] = pathlib.Path(src)\n"
        "        elif tok == '-e' and '=' in args[idx + 1]:\n"
        "            k, v = args[idx + 1].split('=', 1)\n"
        "            env_args[k] = v\n"
        "    rootfs = mounts['/chunkah']\n"
        "    out_dir = mounts['/chunkah-output']\n"
        "    out_flag = args[args.index('--output') + 1]\n"
        "    sub = out_flag.removeprefix('oci:/chunkah-output/')\n"
        "    (out_dir / sub).mkdir(parents=True, exist_ok=True)\n"
        "    (out_dir / sub / 'oci-layout').write_text('{\"imageLayoutVersion\":\"1.0.0\"}\\n')\n"
        "    captured = {\n"
        "        'config_str': env_args.get('CHUNKAH_CONFIG_STR'),\n"
        "        'os_release': (rootfs / 'usr/lib/os-release').read_text(),\n"
        "        'os_release_mtime': int(os.lstat(rootfs / 'usr/lib/os-release').st_mtime),\n"
        "        'usr_lib_mtime': int(os.lstat(rootfs / 'usr/lib').st_mtime),\n"
        "        'sessions_mtime': int(os.lstat(rootfs / 'usr/share/wayland-sessions').st_mtime),\n"
        "        'sys_mtime': int(os.lstat(rootfs / 'sys').st_mtime),\n"
        "        'usr_mtime': int(os.lstat(rootfs / 'usr').st_mtime),\n"
        "        'gnome_exists': (rootfs / 'usr/share/wayland-sessions/gnome.desktop').exists(),\n"
        "        'xfwl4_exists': (rootfs / 'usr/share/wayland-sessions/xfwl4.desktop').exists(),\n"
        "        'old_conf_exists': (rootfs / 'etc/old.conf').exists(),\n"
        "        'opaque_stale_exists': (rootfs / 'etc/opaque/stale').exists(),\n"
        "        'opaque_fresh_exists': (rootfs / 'etc/opaque/fresh').exists(),\n"
        "        'files': [os.path.relpath(os.path.join(d, f), rootfs)"
        " for d, _, fs in os.walk(rootfs) for f in fs],\n"
        "    }\n"
        "    (snap / 'chunkah.json').write_text(json.dumps(captured))\n"
    )
    (bin_dir / "podman").chmod(0o755)


def test_oci_dir_rejects_missing_or_symlink_sidecar(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    oci_dir = tmp_path / "oci"
    oci_dir.mkdir()
    res = run(tmp_path, "--project-dir", project, "--oci-dir", oci_dir, "--output-oci", tmp_path / "out")
    assert res.returncode == 1
    assert "lacks a valid OCI index.json" in res.stderr

    (oci_dir / "index.json").write_text("{}")
    (oci_dir / ".dakota").mkdir()
    (oci_dir / ".dakota/real.json").write_text("{}")
    (oci_dir / ".dakota/ownership-final.json").symlink_to("real.json")
    res2 = run(tmp_path, "--project-dir", project, "--oci-dir", oci_dir, "--output-oci", tmp_path / "out")
    assert res2.returncode == 1


def test_oci_dir_single_pass_edits_rootfs_and_runs_chunkah_without_podman_load(tmp_path):
    project = tmp_path / "project"
    snap = tmp_path / "snap"
    snap.mkdir()
    _install_single_pass_project(project, snap)
    _install_chunkah_podman_stub(tmp_path / "bin", snap)

    mtime = 1_700_000_000
    oci_dir = project / ".build-out"
    _make_oci_layout(oci_dir, mtime=mtime)
    out_oci = tmp_path / "chunked-oci"

    res = run(
        tmp_path,
        "--project-dir",
        project,
        "--oci-dir",
        oci_dir,
        "--output-oci",
        out_oci,
        "--compressed",
        "--max-layers",
        "128",
        "--version-id",
        "20261214",
        "--remove",
        "/usr/share/wayland-sessions/gnome*.desktop",
        "--label",
        "org.opencontainers.image.revision=deadbeef",
    )
    assert res.returncode == 0, res.stderr
    assert (out_oci / "oci-layout").is_file()

    captured = json.loads((snap / "chunkah.json").read_text())
    assert 'VERSION_ID="20261214"' in captured["os_release"]
    assert 'IMAGE_VERSION="20261214"' in captured["os_release"]
    assert captured["os_release_mtime"] == mtime
    assert captured["usr_lib_mtime"] == mtime
    assert captured["sessions_mtime"] == mtime
    assert captured["sys_mtime"] == captured["usr_mtime"]
    assert captured["gnome_exists"] is False
    assert captured["xfwl4_exists"] is True
    assert captured["old_conf_exists"] is False
    assert captured["opaque_stale_exists"] is False
    assert captured["opaque_fresh_exists"] is True
    assert json.loads(captured["config_str"])["config"]["Labels"]["containers.bootc"] == "1"

    assert json.loads((snap / "removals.json").read_text()) == ["/usr/share/wayland-sessions/gnome*.desktop"]
    assert (snap / "fakecap.call").is_file()

    calls = [json.loads(line) for line in (snap / "podman.calls").read_text().splitlines()]
    run_call = next(c for c in calls if c[0] == "run")
    assert "--compressed" in run_call
    assert "--max-layers" in run_call and run_call[run_call.index("--max-layers") + 1] == "128"
    assert "org.opencontainers.image.revision=deadbeef" in run_call
    assert not any(c[0] == "pull" and c[-1].startswith("oci:") for c in calls)
    assert not any(c[0] == "build" for c in calls)


def test_oci_dir_also_imports_into_podman_when_image_ref_is_given(tmp_path):
    project = tmp_path / "project"
    snap = tmp_path / "snap"
    snap.mkdir()
    _install_single_pass_project(project, snap)
    _install_chunkah_podman_stub(tmp_path / "bin", snap)
    _make_oci_layout(project / ".build-out")

    res = run(
        tmp_path,
        "--project-dir",
        project,
        "--oci-dir",
        ".build-out",
        "--compressed",
        "localhost/brussels:latest",
    )
    assert res.returncode == 0, res.stderr
    calls = [json.loads(line) for line in (snap / "podman.calls").read_text().splitlines()]
    assert any(c[0] == "pull" and c[-1].startswith("oci:") for c in calls)
    assert any(c[0] == "tag" and c[-1] == "localhost/brussels:latest" for c in calls)


def _run_with_layers(tmp_path, layers: list[list[tuple[str, str]]], *args):
    """Run --oci-dir on the base layout plus `layers` of (name, symlink target or "" or "/")."""
    project = tmp_path / "project"
    snap = tmp_path / "snap"
    snap.mkdir()
    _install_single_pass_project(project, snap)
    _install_chunkah_podman_stub(tmp_path / "bin", snap)
    oci_dir = project / ".build-out"
    _make_oci_layout(oci_dir)
    index = json.loads((oci_dir / "index.json").read_text())
    blob = oci_dir / "blobs/sha256" / index["manifests"][0]["digest"].removeprefix("sha256:")
    manifest = json.loads(blob.read_text())
    for entries in layers:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name, kind in entries:
                info = tarfile.TarInfo(name=name)
                if kind == "/":
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                elif kind:
                    info.type, info.linkname = tarfile.SYMTYPE, kind
                tf.addfile(info)
        manifest["layers"].append({"digest": _write_blob(oci_dir, buf.getvalue())})
    index["manifests"][0]["digest"] = _write_blob(oci_dir, json.dumps(manifest).encode())
    (oci_dir / "index.json").write_text(json.dumps(index))
    res = run(
        tmp_path, "--project-dir", project, "--oci-dir", oci_dir, "--output-oci", tmp_path / "out", *args
    )
    captured = snap / "chunkah.json"
    return res, json.loads(captured.read_text())["files"] if captured.exists() else None


def _outside(tmp_path) -> Path:
    host = tmp_path / "host"
    (host / "sub").mkdir(parents=True)
    (host / "keep").write_text("host\n")
    (host / "sub/keep").write_text("host\n")
    return host


def _image_copy(host: Path) -> list[tuple[str, str]]:
    """The same files as `host`, at the same absolute path inside the image."""
    rel = str(host).lstrip("/")
    parts = rel.split("/")
    dirs = ["/".join(parts[: i + 1]) for i in range(len(parts))] + [f"{rel}/sub"]
    return [(d, "/") for d in dirs] + [(f"{rel}/keep", ""), (f"{rel}/sub/keep", "")]


@pytest.mark.parametrize("link", ["absolute", "relative"])
@pytest.mark.parametrize(
    "marker, removed",
    [
        ("var/run/.wh.keep", ["keep"]),
        ("var/run/sub/.wh.keep", ["sub/keep"]),
        ("var/run/.wh..wh..opq", ["keep", "sub/keep"]),
        ("var/run/sub/.wh..wh..opq", ["sub/keep"]),
    ],
)
def test_oci_dir_markers_resolve_symlinks_inside_the_rootfs(tmp_path, link, marker, removed):
    host = _outside(tmp_path)
    rel = str(host).lstrip("/")
    target = str(host) if link == "absolute" else "../" * 40 + rel
    base = [*_image_copy(host), ("var", "/"), ("var/run", target)]
    res, files = _run_with_layers(tmp_path, [base, [(marker, "")]])
    assert (host / "keep").is_file() and (host / "sub/keep").is_file()
    assert res.returncode == 0, res.stderr
    for name in ("keep", "sub/keep"):
        assert (f"{rel}/{name}" in files) is (name not in removed)


def test_oci_dir_remove_resolves_symlinked_ancestors_inside_the_rootfs(tmp_path):
    host = _outside(tmp_path)
    rel = str(host).lstrip("/")
    base = [*_image_copy(host), ("var", "/"), ("var/run", str(host))]
    res, files = _run_with_layers(tmp_path, [base], "--remove", "/var/run/sub/ke*")
    assert (host / "sub/keep").is_file()
    assert res.returncode == 0, res.stderr
    assert f"{rel}/sub/keep" not in files
    assert f"{rel}/keep" in files


@pytest.mark.parametrize("name", [".wh.", ".wh..", ".wh..."])
def test_oci_dir_rejects_a_whiteout_that_names_no_entry(tmp_path, name):
    res, _ = _run_with_layers(tmp_path, [[(f"etc/{name}", "")]])
    assert res.returncode == 1
    assert "invalid whiteout" in res.stderr


def test_oci_dir_rejects_a_symlink_loop_below_a_whiteout(tmp_path):
    res, _ = _run_with_layers(tmp_path, [[("loop", "loop")], [("loop/.wh.x", "")]])
    assert res.returncode == 1
    assert "too many symlinks" in res.stderr
