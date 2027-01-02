import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/follow_junctions.py"
spec = importlib.util.spec_from_file_location("follow_junctions", SCRIPT)
fj = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fj
spec.loader.exec_module(fj)

UPSTREAM_FDSDK = """\
kind: junction
sources:
- kind: git_repo
  url: gitlab:freedesktop-sdk/freedesktop-sdk.git
  track: freedesktop-sdk-26.08*
  ref: freedesktop-sdk-26.08.6-0-gc5c56baf
- kind: patch_queue
  path: patches/freedesktop-sdk
- kind: patch_queue
  path: patches/freedesktop-sdk-dakota
config:
  options:
    target_arch: '%{arch}'
"""

OUR_FDSDK = """\
kind: junction
# A comment the sync must keep.
sources:
- kind: git_repo
  url: gitlab:freedesktop-sdk/freedesktop-sdk.git
  track: freedesktop-sdk-26.08*
  ref: freedesktop-sdk-26.08.4-0-g114ae909
- kind: patch_queue
  path: patches/freedesktop-sdk
- kind: patch_queue
  path: patches/freedesktop-sdk-dakota
config:
  options:
    target_arch: '%{arch}'
  overrides:
    components/glib.bst: gnome-build-meta.bst:sdk/glib.bst
"""


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


@pytest.fixture
def trees(tmp_path):
    up, ours = tmp_path / "up", tmp_path / "ours"
    write(
        up,
        {
            "elements/freedesktop-sdk.bst": UPSTREAM_FDSDK,
            "patches/freedesktop-sdk/0001-cas.patch": "cas\n",
            "patches/freedesktop-sdk-dakota/0001-new.patch": "new upstream\n",
            "patches/freedesktop-sdk-dakota/0002-same.patch": "same\n",
            "patches/freedesktop-sdk-dakota/0003-changed.patch": "v2\n",
        },
    )
    write(
        ours,
        {
            "elements/freedesktop-sdk.bst": OUR_FDSDK,
            "patches/freedesktop-sdk/0001-cas.patch": "cas\n",
            "patches/freedesktop-sdk-dakota/0002-same.patch": "same\n",
            "patches/freedesktop-sdk-dakota/0003-changed.patch": "v1\n",
            "patches/freedesktop-sdk-dakota/0004-dropped-upstream.patch": "old\n",
            "patches/freedesktop-sdk-dakota/0107-ours.patch": "local\n",
        },
    )
    return up, ours


def run(up, ours):
    return fj.follow(
        up,
        ours,
        ["elements/freedesktop-sdk.bst"],
        ["patches/freedesktop-sdk", "patches/freedesktop-sdk-dakota"],
        fj.DEFAULT_KEEP,
    )


def test_ref_is_copied_and_the_rest_of_the_junction_kept(trees):
    up, ours = trees
    summary = run(up, ours)
    text = (ours / "elements/freedesktop-sdk.bst").read_text()
    assert "ref: freedesktop-sdk-26.08.6-0-gc5c56baf\n" in text
    assert "26.08.4" not in text
    # Local comments, options and overrides survive.
    assert "# A comment the sync must keep." in text
    assert "components/glib.bst: gnome-build-meta.bst:sdk/glib.bst" in text
    assert text == OUR_FDSDK.replace("26.08.4-0-g114ae909", "26.08.6-0-gc5c56baf")
    assert summary.refs == [
        (
            "elements/freedesktop-sdk.bst",
            "ref",
            "freedesktop-sdk-26.08.4-0-g114ae909",
            "freedesktop-sdk-26.08.6-0-gc5c56baf",
        )
    ]


def test_patch_queues_mirror_upstream_but_keep_local_patches(trees):
    up, ours = trees
    summary = run(up, ours)
    queue = ours / "patches/freedesktop-sdk-dakota"
    assert sorted(p.name for p in queue.iterdir()) == [
        "0001-new.patch",
        "0002-same.patch",
        "0003-changed.patch",
        "0107-ours.patch",
    ]
    assert (queue / "0003-changed.patch").read_text() == "v2\n"
    assert summary.added == ["patches/freedesktop-sdk-dakota/0001-new.patch"]
    assert summary.updated == ["patches/freedesktop-sdk-dakota/0003-changed.patch"]
    assert summary.removed == ["patches/freedesktop-sdk-dakota/0004-dropped-upstream.patch"]
    assert summary.kept == ["patches/freedesktop-sdk-dakota/0107-ours.patch"]


def test_second_run_changes_nothing(trees):
    up, ours = trees
    run(up, ours)
    again = run(up, ours)
    assert not again.changed
    assert "already match" in fj.markdown(again, "projectbluefin/dakota", "5104b27bf025")


def test_missing_upstream_patch_queue_in_junction_is_a_warning(trees):
    up, ours = trees
    text = (ours / "elements/freedesktop-sdk.bst").read_text()
    text = text.replace("- kind: patch_queue\n  path: patches/freedesktop-sdk-dakota\n", "")
    (ours / "elements/freedesktop-sdk.bst").write_text(text)
    summary = run(up, ours)
    assert any("patches/freedesktop-sdk-dakota" in w for w in summary.warnings)


def test_junction_without_git_source_is_an_error(trees):
    up, ours = trees
    (ours / "elements/freedesktop-sdk.bst").write_text("kind: junction\nsources: []\n")
    with pytest.raises(fj.FollowError):
        run(up, ours)


def test_cli_writes_summary(trees, tmp_path, capsys):
    up, ours = trees
    out = tmp_path / "summary.md"
    rc = fj.main(
        [
            "--upstream-dir",
            str(up),
            "--repo-dir",
            str(ours),
            "--upstream-sha",
            "5104b27bf02577dfed88d2b60c0805360573095b",
            "--junction",
            "elements/freedesktop-sdk.bst",
            "--queue",
            "patches/freedesktop-sdk-dakota",
            "--summary",
            str(out),
        ]
    )
    assert rc == 0
    body = out.read_text()
    assert "`projectbluefin/dakota` at `5104b27bf025`" in body
    assert "26.08.6-0-gc5c56baf" in body
    assert body == capsys.readouterr().out


def test_real_dakota_junctions_parse():
    # The shapes the script must handle, as projectbluefin/dakota writes them.
    for text in (UPSTREAM_FDSDK, OUR_FDSDK):
        _, fields = fj.source_fields(text, "x")
        assert fields["ref"].startswith("freedesktop-sdk-26.08")
        assert fields["track"] == "freedesktop-sdk-26.08*"


def test_copied_files_follow_upstream(trees):
    up, ours = trees
    (up / "patches/freedesktop-sdk.manifest.json").write_text('{"v": 2}\n')
    (ours / "patches/freedesktop-sdk.manifest.json").write_text('{"v": 1}\n')
    summary = fj.follow(
        up, ours, [], [], fj.DEFAULT_KEEP, ["patches/freedesktop-sdk.manifest.json", "missing.json"]
    )
    assert (ours / "patches/freedesktop-sdk.manifest.json").read_text() == '{"v": 2}\n'
    assert summary.updated == ["patches/freedesktop-sdk.manifest.json"]
    assert any("missing.json" in w for w in summary.warnings)


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def outside(tmp_path):
    # Files of the runner, in neither tree. Upstream must not be able to
    # name them: the job's token is in one (/proc/self/environ).
    root = tmp_path / "runner"
    write(root, {"secret": "token\n", "queue/0001-secret.patch": "token\n", "junction.bst": UPSTREAM_FDSDK})
    return root


def test_link_in_an_upstream_patch_queue_is_an_error(trees, outside):
    up, ours = trees
    (up / "patches/freedesktop-sdk-dakota/0005-link.patch").symlink_to(outside / "secret")
    before = tree(ours)
    with pytest.raises(fj.FollowError):
        fj.follow(up, ours, [], ["patches/freedesktop-sdk-dakota"], fj.DEFAULT_KEEP)
    # Nothing was copied or removed, not even the files that are not links.
    assert tree(ours) == before


def test_link_to_a_file_inside_upstream_is_an_error_too(trees):
    up, ours = trees
    (up / "patches/freedesktop-sdk-dakota/0005-link.patch").symlink_to("0001-new.patch")
    with pytest.raises(fj.FollowError):
        fj.follow(up, ours, [], ["patches/freedesktop-sdk-dakota"], fj.DEFAULT_KEEP)


def test_upstream_patch_queue_that_is_a_link_is_an_error(trees, outside):
    up, ours = trees
    (up / "patches/linked").symlink_to(outside / "queue")
    with pytest.raises(fj.FollowError):
        fj.follow(up, ours, [], ["patches/linked"], fj.DEFAULT_KEEP)
    assert not (ours / "patches/linked").exists()


@pytest.mark.parametrize("rel", ["copied.json", "linked-dir/secret"])
def test_copied_file_that_is_or_is_under_a_link_is_an_error(trees, outside, rel):
    up, ours = trees
    (up / "copied.json").symlink_to(outside / "secret")
    (up / "linked-dir").symlink_to(outside)
    with pytest.raises(fj.FollowError):
        fj.follow(up, ours, [], [], fj.DEFAULT_KEEP, [rel])
    assert not (ours / rel).exists()


@pytest.mark.parametrize("rel", ["../x", "a/../../x", "/etc/passwd"])
def test_upstream_path_outside_the_tree_is_an_error(trees, rel):
    up, ours = trees
    with pytest.raises(fj.FollowError):
        fj.upstream_path(up, rel)
    with pytest.raises(fj.FollowError):
        fj.follow(up, ours, [], [], fj.DEFAULT_KEEP, [rel])
    with pytest.raises(fj.FollowError):
        fj.follow(up, ours, [], [rel], fj.DEFAULT_KEEP)
    with pytest.raises(fj.FollowError):
        fj.follow(up, ours, [rel], [], fj.DEFAULT_KEEP)


def test_upstream_junction_that_is_a_link_is_an_error(trees, outside):
    up, ours = trees
    (up / "elements/freedesktop-sdk.bst").unlink()
    (up / "elements/freedesktop-sdk.bst").symlink_to(outside / "junction.bst")
    with pytest.raises(fj.FollowError):
        fj.follow(up, ours, ["elements/freedesktop-sdk.bst"], [], fj.DEFAULT_KEEP)
    assert (ours / "elements/freedesktop-sdk.bst").read_text() == OUR_FDSDK


def test_cli_fails_on_an_upstream_link(trees, outside, tmp_path):
    up, ours = trees
    (up / "patches/freedesktop-sdk-dakota/0005-link.patch").symlink_to(outside / "secret")
    out = tmp_path / "summary.md"
    rc = fj.main(
        [
            "--upstream-dir",
            str(up),
            "--repo-dir",
            str(ours),
            "--junction",
            "elements/freedesktop-sdk.bst",
            "--queue",
            "patches/freedesktop-sdk-dakota",
            "--summary",
            str(out),
        ]
    )
    # Non-zero stops the workflow step before the commit and the push.
    assert rc != 0
    assert not out.exists()


@pytest.mark.parametrize("side", ["upstream", "caller"])
def test_junction_that_is_not_utf8_is_an_error(trees, capsys, side):
    up, ours = trees
    rel = "elements/freedesktop-sdk.bst"
    bad = (up if side == "upstream" else ours) / rel
    bad.write_bytes(b"ref: \xff\xfe\n")
    before = tree(ours)
    with pytest.raises(fj.FollowError, match="not valid UTF-8"):
        fj.follow_junction(up, ours, rel, fj.Summary())
    rc = fj.main(["--upstream-dir", str(up), "--repo-dir", str(ours), "--junction", rel])
    assert rc == 1
    err = capsys.readouterr().err
    assert err.startswith("error: ")
    assert rel in err
    assert "Traceback" not in err
    assert tree(ours) == before
