"""Seeded fuzz: cas_untar.extract() raises a controlled error or stays in cache_dir."""

import contextlib
import hashlib
import io
import random
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import cas_untar  # noqa: E402

SEED = 20240601
CASES = 300
CONTROLLED = (tarfile.TarError, EOFError, OSError)

NAMES = ["a", "b/c", "..", "../x", "../../x", "/abs/x", "/etc/evil", "cas/objects/../../../x",
         "cas/objects/ab", "cas/objects/zz/" + "z" * 62, "./sub/./f", "x/../../y", "link/f"]


def object_name(digest):
    return f"cas/objects/{digest[:2]}/{digest[2:]}"


def random_member(rng, tar):
    kind = rng.choice(["file", "object", "badobject", "symlink", "hardlink", "dir"])
    data = rng.randbytes(rng.randint(0, 3000))
    if kind in ("object", "badobject"):
        digest = hashlib.sha256(data).hexdigest()
        if kind == "badobject":
            digest = hashlib.sha256(data + b"!").hexdigest()
        name = object_name(digest)
    else:
        name = rng.choice(NAMES)
    info = tarfile.TarInfo(name)
    info.mtime, info.mode = 1700000000, rng.choice([0o644, 0o444, 0o777])
    if kind == "symlink":
        info.type, info.linkname = tarfile.SYMTYPE, rng.choice(["..", "../outside", "/etc", "a", "b/c"])
        tar.addfile(info)
    elif kind == "hardlink":
        info.type, info.linkname = tarfile.LNKTYPE, rng.choice(["../outside", "/etc/passwd", "a"])
        tar.addfile(info)
    elif kind == "dir":
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
    else:
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))


def random_archive(rng):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for _ in range(rng.randint(1, 8)):
            random_member(rng, tar)
    raw = buffer.getvalue()
    if rng.random() < 0.3:
        raw = raw[: rng.randint(0, len(raw))]  # truncated stream
    if rng.random() < 0.1 and raw:
        pos = rng.randrange(len(raw))
        raw = raw[:pos] + bytes([raw[pos] ^ 0xFF]) + raw[pos + 1 :]
    return raw


def snapshot(root):
    return {p: (p.lstat().st_mtime_ns, p.lstat().st_size) for p in root.rglob("*")}


@pytest.mark.parametrize("case", range(CASES))
def test_extract_stays_inside_cache_dir(tmp_path, case):
    rng = random.Random(f"{SEED}:{case}")
    raw = random_archive(rng)
    sandbox = tmp_path / "sandbox"
    cache = sandbox / "deep" / "cache"
    cache.mkdir(parents=True)
    before = snapshot(sandbox)
    with contextlib.suppress(*CONTROLLED):
        cas_untar.extract(io.BytesIO(raw), str(cache))
    after = snapshot(sandbox)
    outside = [p for p in set(after) - set(before) if cache not in p.parents and p != cache]
    changed = [p for p in before if p in after and before[p] != after[p]
               and cache not in p.parents and p not in (cache, cache.parent)]
    assert not outside and not changed, (outside, changed)
    assert [p for p in tmp_path.iterdir() if p != sandbox] == []
    assert not any(p.name.count(".part.") for p in cache.rglob("*")), "temporary file left"
