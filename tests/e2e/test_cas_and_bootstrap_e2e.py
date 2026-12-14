"""End-to-end CLI tests for CAS archive/snapshot/push/exists and developer bootstrap states."""

import hashlib
import json
import tarfile
from pathlib import Path


def _cas_object(cache_dir: Path, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    obj = cache_dir / "cas/objects" / digest[:2] / digest[2:]
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(payload)
    return f"cas/objects/{digest[:2]}/{digest[2:]}"


def test_cas_snapshot_delta_sharded_archive_push_and_exists_e2e(tmp_path: Path, run_script, stub_bin):
    """Run snapshot -> delta sharded archive -> push -> exists across cas_transport.py."""
    cache_dir = tmp_path / "cache"
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    base_obj = _cas_object(cache_dir, b"base-cas-payload")
    # Excluded paths must never enter the archived tarballs.
    (cache_dir / "sources/tarball.xz").parent.mkdir(parents=True, exist_ok=True)
    (cache_dir / "sources/tarball.xz").write_bytes(b"source-data")
    (cache_dir / "logs/build.log").parent.mkdir(parents=True, exist_ok=True)
    (cache_dir / "logs/build.log").write_text("log line\n")
    (cache_dir / "cas/staging/part").parent.mkdir(parents=True, exist_ok=True)
    (cache_dir / "cas/staging/part").write_bytes(b"staging")
    (cache_dir / "cas/tmp/temp").parent.mkdir(parents=True, exist_ok=True)
    (cache_dir / "cas/tmp/temp").write_bytes(b"tmp")
    (cache_dir / "cas/live.sock").write_bytes(b"sock")

    make_stub, stub_env = stub_bin
    registry_state = tmp_path / "oras-registry.json"
    registry_state.write_text("{}")

    make_stub(
        "zstd",
        "import sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n",
    )
    make_stub(
        "podman",
        """
import shlex
import subprocess
import sys

args = sys.argv[1:]
if args[0] != "run":
    sys.exit(0)
mounts = {}
i = 1
while i < len(args):
    if args[i] == "--rm":
        i += 1
    elif args[i] == "-v":
        src, dst, _ = args[i + 1].split(":", 2)
        mounts[dst] = src
        i += 2
    else:
        break
# Remaining args: <image> bash -o pipefail -c <command>
cmd = args[-1]
for dst, src in mounts.items():
    cmd = cmd.replace(dst, shlex.quote(src))
res = subprocess.run(["bash", "-o", "pipefail", "-c", cmd], check=False)
sys.exit(res.returncode)
""",
    )
    make_stub(
        "oras",
        f"""
import json
import pathlib
import sys

state_path = pathlib.Path({str(registry_state)!r})
state = json.loads(state_path.read_text())
args = sys.argv[1:]
if args[0] == "push":
    ref = args[1]
    state[ref] = args[2:]
    state_path.write_text(json.dumps(state))
    sys.exit(0)
if args[:2] == ["manifest", "fetch"]:
    sys.exit(0 if args[2] in state else 1)
sys.exit(1)
""",
    )

    ref_res = run_script("cas_transport.py", "ref", "tuna-os/tromso", "tromso", "", "chunk0", "key123")
    ref = ref_res.stdout.strip()
    assert ref == "ghcr.io/tuna-os/tromso/cache-tromso-chunk0:key123"

    base_list = tmp_path / "base.list"
    run_script("cas_transport.py", "snapshot", cache_dir, base_list)
    assert base_obj in base_list.read_text()

    # Add two new CAS objects and an artifact ref after the base snapshot.
    delta_obj1 = _cas_object(cache_dir, b"delta-cas-payload-alpha")
    delta_obj2 = _cas_object(cache_dir, b"delta-cas-payload-beta")
    art_ref = cache_dir / "artifacts/refs/app.bst/key1"
    art_ref.parent.mkdir(parents=True, exist_ok=True)
    art_ref.write_bytes(b"ref-bytes")

    run_script(
        "cas_transport.py",
        "archive",
        "bst2:test",
        cache_dir,
        output_dir,
        "delta.tar.zst",
        "--base-list",
        base_list,
        "--shards",
        "2",
        env=stub_env(),
    )

    shard0 = output_dir / "delta.tar.zst"
    shard1 = output_dir / "delta.tar.zst.part1"
    assert shard0.is_file()
    assert shard1.is_file()

    archived_members: set[str] = set()
    for shard in (shard0, shard1):
        with tarfile.open(shard, "r:*") as tf:
            archived_members.update(m.name.lstrip("./") for m in tf.getmembers())

    assert delta_obj1 in archived_members
    assert delta_obj2 in archived_members
    assert "artifacts/refs/app.bst/key1" in archived_members
    assert base_obj not in archived_members
    assert not any(
        m.startswith(("sources/", "logs/", "cas/staging/", "cas/tmp/")) or m.endswith(".sock")
        for m in archived_members
    )

    run_script("cas_transport.py", "push", ref, shard0, shard1, env=stub_env())
    assert run_script("cas_transport.py", "exists", ref, env=stub_env(), check=False).returncode == 0
    assert (
        run_script(
            "cas_transport.py",
            "exists",
            "ghcr.io/tuna-os/tromso/cache-tromso-chunk0:missing",
            env=stub_env(),
            check=False,
        ).returncode
        == 1
    )


def test_cas_bootstrap_states_e2e(tmp_path: Path, run_script):
    """Run cas_bootstrap.py states on BuildStream element state output."""
    states_file = tmp_path / "states.txt"
    states_file.write_text(
        "core/a.bst||cached\n"
        "core/b.bst||cached\n"
        "leaf/c.bst||buildable\n"
        "leaf/d.bst||waiting\n"
    )
    res = run_script("cas_bootstrap.py", "states", states_file)
    assert "2 of 4 elements are in the local cache (50%), 2 to build" in res.stdout
    assert "buildable 1, cached 2, waiting 1" in res.stdout
