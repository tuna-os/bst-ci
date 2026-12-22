"""Tests for `element_cache.py public-objects` (bst-ci#152, step 2).

Artifacts are the synthetic ones that test_element_cache builds. The
round-trip test feeds the list to `cas_transport.py archive --base-list`
through the stubbed tools of test_cas_transport.
"""

import tarfile

import pytest
from test_cas_transport import stubs  # noqa: F401  (pytest fixture)
from test_element_cache import KEY_A, KEY_B, ec, make_artifact

REFS = "artifacts/refs"


def write_refs(tmp_path, *names):
    path = tmp_path / "public.refs"
    path.write_text("".join(f"{n}\n" for n in names))
    return path


def listed(path):
    return {line for line in path.read_text().splitlines() if line}


def objects_of(hashes, *names):
    return {f"cas/objects/{hashes[n][:2]}/{hashes[n][2:]}" for n in names}


def test_lists_only_objects_of_public_artifacts(tmp_path):
    cache = tmp_path / "cache"
    pub = make_artifact(cache, "p", "pub", KEY_A)
    make_artifact(cache, "p", "own", KEY_B)
    out = tmp_path / "out.list"

    count, size = ec.public_objects(cache, write_refs(tmp_path, f"{REFS}/p/pub/{KEY_A}"), out)

    # the files, subdir and root trees are unique to the public element; the
    # metadata, public data and log blobs are shared with the built one.
    assert listed(out) == objects_of(pub, "file", "subdir", "root")
    assert count == 3 and size > 0


def test_object_shared_with_a_built_artifact_is_not_listed(tmp_path):
    cache = tmp_path / "cache"
    pub = make_artifact(cache, "p", "pub", KEY_A)
    make_artifact(cache, "p", "own", KEY_B)
    out = tmp_path / "out.list"

    ec.public_objects(cache, write_refs(tmp_path, f"{REFS}/p/pub/{KEY_A}"), out)

    assert not listed(out) & objects_of(pub, "meta", "high", "pub", "log")


def test_weak_key_alias_of_a_public_artifact_does_not_protect_it(tmp_path):
    cache = tmp_path / "cache"
    pub = make_artifact(cache, "p", "pub", KEY_A, weak="c" * 64)
    out = tmp_path / "out.list"

    ec.public_objects(cache, write_refs(tmp_path, f"{REFS}/p/pub/{KEY_A}"), out)

    assert listed(out) == objects_of(pub, "file", "subdir", "root", "meta", "high", "pub", "log")


def test_failed_build_artifact_does_not_protect_objects(tmp_path):
    cache = tmp_path / "cache"
    pub = make_artifact(cache, "p", "pub", KEY_A)
    make_artifact(cache, "p", "bad", KEY_B, success=False)
    out = tmp_path / "out.list"

    ec.public_objects(cache, write_refs(tmp_path, f"{REFS}/p/pub/{KEY_A}"), out)

    assert objects_of(pub, "meta") <= listed(out)


def test_missing_ref_fails_without_writing_a_list(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "pub", KEY_A)
    out = tmp_path / "out.list"

    with pytest.raises(FileNotFoundError):
        ec.public_objects(cache, write_refs(tmp_path, f"{REFS}/p/pub/{KEY_A}", f"{REFS}/p/gone/{KEY_B}"), out)
    assert not out.exists()


def test_unparsable_ref_fails(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "pub", KEY_A)
    (cache / REFS / "p/pub" / KEY_A).write_bytes(b"\x0a\xff")
    out = tmp_path / "out.list"

    with pytest.raises(ValueError):
        ec.public_objects(cache, write_refs(tmp_path, f"{REFS}/p/pub/{KEY_A}"), out)
    assert not out.exists()


def test_cli_exits_nonzero_on_a_missing_ref(tmp_path, capsys):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "pub", KEY_A)
    refs = write_refs(tmp_path, f"{REFS}/p/gone/{KEY_B}")

    assert ec.main(["public-objects", str(cache), str(refs), str(tmp_path / "out.list")]) == 1
    assert not (tmp_path / "out.list").exists()


def test_cli_prints_object_and_byte_counts(tmp_path, capsys):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "pub", KEY_A)
    refs = write_refs(tmp_path, f"{REFS}/p/pub/{KEY_A}")

    assert ec.main(["public-objects", str(cache), str(refs), str(tmp_path / "out.list")]) == 0
    assert "public-objects: 7 CAS objects" in capsys.readouterr().out


def test_list_round_trips_through_archive_base_list(stubs, tmp_path):  # noqa: F811
    cache = tmp_path / "cache"
    pub = make_artifact(cache, "p", "pub", KEY_A)
    own = make_artifact(cache, "p", "own", KEY_B)
    out_list = tmp_path / "out.list"
    ec.public_objects(cache, write_refs(tmp_path, f"{REFS}/p/pub/{KEY_A}"), out_list)
    out = tmp_path / "out"
    out.mkdir()

    result = stubs.run("archive", "bst2:pin", cache, out, "cas.tar.zst", "--base-list", out_list)

    assert result.returncode == 0, result.stderr
    with tarfile.open(out / "cas.tar.zst") as tar:
        members = {m.name.removeprefix("./") for m in tar.getmembers() if m.isfile()}
    assert not members & objects_of(pub, "file", "subdir", "root")
    assert objects_of(own, "file", "subdir", "root", "meta", "log") <= members
    assert {f"{REFS}/p/pub/{KEY_A}", f"{REFS}/p/own/{KEY_B}"} <= members


def test_public_refs_maps_available_keys_to_local_refs(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "pub", KEY_A)
    make_artifact(cache, "p", "own", KEY_B)
    show = tmp_path / "show.txt"
    show.write_text(
        "   available j.bst:pub.bst\n      cached own.bst\n  not cached x.bst\n   available no-key.bst\n"
    )
    keys = tmp_path / "keys.txt"
    keys.write_text(f"j.bst:pub.bst {KEY_A}\nown.bst {KEY_B}\nx.bst {'f' * 64}\n")
    out = tmp_path / "refs.txt"

    assert ec.public_refs(cache, show, keys, out) == 1
    assert out.read_text() == f"{REFS}/p/pub/{KEY_A}\n"


def test_public_refs_cli_with_nothing_available_writes_empty_file(tmp_path):
    cache = tmp_path / "cache"
    make_artifact(cache, "p", "own", KEY_B)
    show = tmp_path / "show.txt"
    show.write_text("  not cached own.bst\n")
    keys = tmp_path / "keys.txt"
    keys.write_text(f"own.bst {KEY_B}\n")
    out = tmp_path / "refs.txt"

    assert ec.main(["public-refs", str(cache), str(show), str(keys), str(out)]) == 0
    assert out.read_text() == ""


def test_no_remotes_writes_an_empty_list_that_prunes_nothing(stubs, tmp_path):  # noqa: F811
    """No remote configured: no state is `available`."""
    cache = tmp_path / "cache"
    own = make_artifact(cache, "p", "own", KEY_B)
    show = tmp_path / "show.txt"
    show.write_text("      cached own.bst\n")
    keys = tmp_path / "keys.txt"
    keys.write_text(f"own.bst {KEY_B}\n")
    refs = tmp_path / "refs.txt"
    out_list = tmp_path / "out.list"

    assert ec.main(["public-refs", str(cache), str(show), str(keys), str(refs)]) == 0
    assert ec.main(["public-objects", str(cache), str(refs), str(out_list)]) == 0
    assert out_list.read_text() == ""

    out = tmp_path / "out"
    out.mkdir()
    result = stubs.run("archive", "bst2:pin", cache, out, "cas.tar.zst", "--base-list", out_list)
    assert result.returncode == 0, result.stderr
    with tarfile.open(out / "cas.tar.zst") as tar:
        members = {m.name.removeprefix("./") for m in tar.getmembers() if m.isfile()}
    assert objects_of(own, "file", "subdir", "root", "meta", "log") <= members
