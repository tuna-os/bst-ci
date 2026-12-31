"""Tests for scripts/cache_retention.py (bst-ci#188). No network: a fake GitHub."""

import datetime
import email.message
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[2]))

import scripts.cache_retention as cr  # noqa: E402

NOW = datetime.datetime(2026, 12, 14, tzinfo=datetime.UTC)


def version(vid, days_old, tags=()):
    when = (NOW - datetime.timedelta(days=days_old)).isoformat().replace("+00:00", "Z")
    return {"id": vid, "updated_at": when, "metadata": {"container": {"tags": list(tags)}}}


def reasons(pairs):
    return {v["id"]: reason for v, reason in pairs}


def test_scope_is_cache_packages_only():
    assert cr.in_scope("brussels/cache-brussels-core")
    assert cr.in_scope("ohio/bst-cache-ohio")
    assert cr.in_scope("cache-canary-chunk1")
    assert not cr.in_scope("brussels")
    assert not cr.in_scope("brussels/brussels")
    assert not cr.in_scope("cache-x/published-image")


def test_tags_and_timestamp_handle_incomplete_api_records():
    created = NOW.isoformat().replace("+00:00", "Z")

    assert cr.tags_of({}) == []
    assert cr.tags_of({"metadata": {"container": {"tags": None}}}) == []
    assert cr.timestamp({"created_at": created}) == NOW


def test_plan_keeps_latest_grace_newest_and_keep_file():
    versions = [
        version(1, 30, ["latest"]),
        version(2, 2),  # untagged but within grace
        version(3, 20, ["k3"]),
        version(4, 21, ["k4"]),
        version(5, 22, ["k5"]),
        version(6, 23, ["k6"]),  # fourth newest tagged: not kept by keep_newest
        version(7, 40, ["k7"]),  # in the keep file
        version(8, 40),  # old and untagged
    ]
    kept, deletable = cr.plan(versions, NOW, grace_days=7, keep_newest=3, keep_keys={"k7"})
    assert reasons(kept) == {
        1: "kept tag",
        2: "within grace",
        3: "newest tagged",
        4: "newest tagged",
        5: "newest tagged",
        7: "in keep file",
    }
    assert reasons(deletable) == {6: "old tag", 8: "untagged"}


def test_plan_defaults_keep_seven_days_and_three_newest_tagged_versions():
    versions = [
        version(1, 7),
        version(2, 8),
        version(3, 20, ["k3"]),
        version(4, 21, ["k4"]),
        version(5, 22, ["k5"]),
        version(6, 23, ["k6"]),
        version(7, 30, ["latest"]),
    ]

    kept, deletable = cr.plan(versions, NOW)

    assert reasons(kept) == {
        1: "within grace",
        3: "newest tagged",
        4: "newest tagged",
        5: "newest tagged",
        7: "kept tag",
    }
    assert reasons(deletable) == {2: "untagged", 6: "old tag"}


class FakeGitHub:
    def __init__(self, packages):
        self.packages = packages
        self.deleted = []

    def versions(self, owner, package):
        return self.packages.get(package, [])

    def delete(self, owner, package, version_id):
        self.deleted.append((package, version_id))


def test_report_only_deletes_nothing_and_writes_a_summary(tmp_path, capsys):
    gh = FakeGitHub({"b/cache-b-core": [version(1, 1, ["latest"]), version(2, 30)]})
    summary = tmp_path / "summary.md"
    assert cr.main(["tuna-os", "b/cache-b-core", "--summary", str(summary)], github=gh, now=NOW) == 0
    assert gh.deleted == []
    text = summary.read_text()
    assert "report only, nothing deleted" in text
    assert "| `b/cache-b-core` | 2 | 1 | 1 | 1 |" in text


def test_delete_mode_deletes_only_deletable_versions_up_to_the_cap():
    gh = FakeGitHub(
        {"b/cache-b-core": [version(1, 1, ["latest"]), version(2, 30), version(3, 31), version(4, 32)]}
    )
    cr.main(["tuna-os", "b/cache-b-core", "--delete", "--max-delete", "2"], github=gh, now=NOW)
    assert gh.deleted == [("b/cache-b-core", 2), ("b/cache-b-core", 3)]


def test_a_package_outside_the_scope_is_refused():
    gh = FakeGitHub({})
    assert cr.main(["tuna-os", "b/cache-b-core", "brussels", "--delete"], github=gh, now=NOW) == 2
    assert gh.deleted == []


def test_packages_may_be_one_space_separated_argument():
    gh = FakeGitHub({"a/cache-a-core": [version(1, 30)], "a/bst-cache-a": [version(2, 30)]})
    cr.main(["tuna-os", "a/cache-a-core a/bst-cache-a", "--delete"], github=gh, now=NOW)
    assert sorted(gh.deleted) == [("a/bst-cache-a", 2), ("a/cache-a-core", 1)]


def test_keep_file_takes_name_key_pairs(tmp_path):
    keep = tmp_path / "keep"
    keep.write_text("x.bst=k1\nk2\n")
    gh = FakeGitHub(
        {"a/bst-cache-a": [version(1, 30, ["k1"]), version(2, 30, ["k2"]), version(3, 30, ["k3"])]}
    )
    cr.main(
        ["tuna-os", "a/bst-cache-a", "--keep-file", str(keep), "--keep-newest", "0", "--delete"],
        github=gh,
        now=NOW,
    )
    assert gh.deleted == [("a/bst-cache-a", 3)]


def test_grace_period_includes_the_exact_boundary():
    boundary = version(1, 7)
    older = version(2, 8)

    kept, deletable = cr.plan([boundary, older], NOW, grace_days=7, keep_newest=0, keep_tags=())

    assert reasons(kept) == {1: "within grace"}
    assert reasons(deletable) == {2: "untagged"}


def test_keep_tags_uses_the_configured_tags():
    versions = [version(1, 30, ["stable"]), version(2, 30, ["latest"])]

    kept, deletable = cr.plan(versions, NOW, grace_days=7, keep_newest=0, keep_tags=("stable",))

    assert reasons(kept) == {1: "kept tag"}
    assert reasons(deletable) == {2: "old tag"}


class Response(io.BytesIO):
    def __init__(self, body, link=""):
        super().__init__(json.dumps(body).encode())
        self.headers = email.message.Message()
        if link:
            self.headers["Link"] = link

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_github_versions_pages_and_encodes_the_name():
    urls = []
    pages = [
        Response({}),  # GET /orgs/tuna-os
        Response([{"id": 1}], '<https://api.github.com/next>; rel="next"'),
        Response([{"id": 2}]),
    ]

    def opener(request, timeout):
        urls.append((request.get_method(), request.full_url))
        return pages.pop(0)

    gh = cr.GitHub("t", opener=opener)
    assert [v["id"] for v in gh.versions("tuna-os", "brussels/cache-brussels-core")] == [1, 2]
    assert urls[1][1].startswith(
        "https://api.github.com/orgs/tuna-os/packages/container/brussels%2Fcache-brussels-core/versions"
    )
    assert urls[2][1] == "https://api.github.com/next"


def test_github_falls_back_to_a_user_and_treats_404_as_no_package():
    def opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 404, "nf", None, None)

    gh = cr.GitHub("t", opener=opener)
    assert gh.versions("someone", "x/cache-x") == []
    assert gh.owner_path("someone") == "users/someone"


def test_github_delete_uses_the_encoded_package_and_version_url():
    urls = []
    responses = [Response({}), Response({})]

    def opener(request, timeout):
        urls.append((request.get_method(), request.full_url))
        return responses.pop(0)

    cr.GitHub("token", opener=opener).delete("tuna-os", "brussels/cache-brussels-core", 42)

    assert urls == [
        ("GET", "https://api.github.com/orgs/tuna-os"),
        (
            "DELETE",
            "https://api.github.com/orgs/tuna-os/packages/container/"
            "brussels%2Fcache-brussels-core/versions/42",
        ),
    ]


@pytest.mark.parametrize("mode", [["--delete"], []])
@pytest.mark.parametrize("name", ["missing", ".", ""])
def test_an_unreadable_keep_file_stops_the_run(tmp_path, capsys, mode, name):
    path = str(tmp_path / name) if name else ""
    gh = FakeGitHub({"a/bst-cache-a": [version(1, 30, ["k1"])]})
    gh.versions = lambda owner, package: pytest.fail("GitHub was called")

    rc = cr.main(["tuna-os", "a/bst-cache-a", "--keep-file", path, *mode], github=gh, now=NOW)

    assert rc == 2
    assert f"::error::cannot read keep file {path!r}" in capsys.readouterr().err
    assert gh.deleted == []
