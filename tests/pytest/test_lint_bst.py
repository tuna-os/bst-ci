"""Unit tests for scripts/lint_bst.py, using synthetic element trees
(no real BuildStream project needed)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import lint_bst  # noqa: E402


def write(root: Path, relpath: str, content: str) -> Path:
    p = root / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return p


def test_valid_element_no_findings(tmp_path):
    write(tmp_path, "foo.bst", "kind: manual\nsources: []\n")
    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    errors, warnings = [], []
    for f, doc in docs.items():
        lint_bst.lint_file(f, doc, errors, warnings)
    assert errors == []
    assert warnings == []


def test_invalid_yaml_is_an_error(tmp_path):
    write(tmp_path, "bad.bst", "kind: manual\n  bad indent: [\n")
    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    errors, warnings = [], []
    for f, doc in docs.items():
        lint_bst.lint_file(f, doc, errors, warnings)
    assert len(errors) == 1
    assert "invalid YAML" in errors[0]


def test_missing_kind_is_an_error(tmp_path):
    write(tmp_path, "nokind.bst", "sources: []\n")
    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    errors, warnings = [], []
    for f, doc in docs.items():
        lint_bst.lint_file(f, doc, errors, warnings)
    assert any("missing `kind:`" in e for e in errors)


def test_unknown_kind_is_a_warning(tmp_path):
    write(tmp_path, "weird.bst", "kind: totally-not-a-real-kind\nsources: []\n")
    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    errors, warnings = [], []
    for f, doc in docs.items():
        lint_bst.lint_file(f, doc, errors, warnings)
    assert errors == []
    assert any("not in the known-kinds list" in w for w in warnings)


def test_dependency_used_elsewhere_is_not_flagged(tmp_path):
    write(tmp_path, "existing.bst", "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/gtk4.bst\n")
    new_file = write(
        tmp_path,
        "new.bst",
        "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/gtk4.bst\n",
    )

    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    dep_users = {}
    for f, doc in docs.items():
        for dep in lint_bst.extract_junction_deps(doc):
            dep_users.setdefault(dep, set()).add(f)

    check_new = {new_file}
    unconfirmed = []
    for f in check_new:
        for dep in lint_bst.extract_junction_deps(docs[f]):
            if dep_users.get(dep, set()) <= check_new:
                unconfirmed.append(dep)
    assert unconfirmed == []


def test_dependency_used_only_by_new_file_is_flagged(tmp_path):
    new_file = write(
        tmp_path,
        "new.bst",
        "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/never-seen.bst\n",
    )

    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    dep_users = {}
    for f, doc in docs.items():
        for dep in lint_bst.extract_junction_deps(doc):
            dep_users.setdefault(dep, set()).add(f)

    check_new = {new_file}
    unconfirmed = []
    for f in check_new:
        for dep in lint_bst.extract_junction_deps(docs[f]):
            if dep_users.get(dep, set()) <= check_new:
                unconfirmed.append(dep)
    assert unconfirmed == ["freedesktop-sdk.bst:components/never-seen.bst"]


def test_local_dependency_names_are_ignored(tmp_path):
    # No ':' in the name means it's a same-project element, not a junction
    # reference — nothing to cross-check against an external project.
    write(tmp_path, "local.bst", "kind: manual\ndepends:\n- xfce-linux/deps.bst\n")
    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    deps = lint_bst.extract_junction_deps(docs[files[0]])
    assert deps == set()


def test_mapping_dependencies_across_all_dependency_keys_are_extracted():
    doc = {
        "depends": [
            {"filename": "sdk.bst:components/glib.bst", "type": "build"},
            {"type": "runtime"},
        ],
        "build-depends": [
            {"filename": "sdk.bst:components/meson.bst"},
        ],
        "runtime-depends": [
            {"filename": "sdk.bst:components/gtk4.bst"},
        ],
    }

    assert lint_bst.extract_junction_deps(doc) == {
        "sdk.bst:components/glib.bst",
        "sdk.bst:components/meson.bst",
        "sdk.bst:components/gtk4.bst",
    }


def test_main_end_to_end_exit_code(tmp_path, capsys):
    write(tmp_path, "existing.bst", "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/gtk4.bst\n")
    new_file = write(
        tmp_path,
        "new.bst",
        "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/mystery.bst\n",
    )

    # main() parses sys.argv directly, so drive it as a subprocess.
    import subprocess
    script = Path(__file__).resolve().parents[2] / "scripts" / "lint_bst.py"
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "--check-new", str(new_file)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0  # unconfirmed warnings don't fail by default
    assert "mystery.bst" in result.stdout

    result_strict = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "--check-new", str(new_file), "--strict"],
        capture_output=True, text=True,
    )
    assert result_strict.returncode == 1


def test_empty_file_is_an_error(tmp_path):
    write(tmp_path, "empty.bst", "")
    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    errors, warnings = [], []
    for f, doc in docs.items():
        lint_bst.lint_file(f, doc, errors, warnings)
    assert any("top level is not a mapping" in e for e in errors)


def test_non_dict_top_level_is_an_error(tmp_path):
    write(tmp_path, "list.bst", "- item1\n- item2\n")
    files = lint_bst.find_bst_files(tmp_path)
    docs = {f: lint_bst.load_yaml(f) for f in files}
    errors, warnings = [], []
    for f, doc in docs.items():
        lint_bst.lint_file(f, doc, errors, warnings)
    assert any("top level is not a mapping" in e for e in errors)


def test_main_no_files_found(tmp_path, monkeypatch, capsys):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.setattr(sys, "argv", ["lint_bst.py", str(empty_dir)])
    exit_code = lint_bst.main()
    assert exit_code == 1
    stderr = capsys.readouterr().err
    assert "No .bst files found under the given root(s)" in stderr


def test_main_with_yaml_errors(tmp_path, monkeypatch, capsys):
    write(tmp_path, "bad.bst", "kind: manual\n  bad indent: [\n")
    monkeypatch.setattr(sys, "argv", ["lint_bst.py", str(tmp_path)])
    exit_code = lint_bst.main()
    assert exit_code == 1
    stdout = capsys.readouterr().out
    assert "ERROR: " in stdout
    assert "invalid YAML" in stdout


def test_main_prints_warnings_for_unknown_kind(tmp_path, monkeypatch, capsys):
    write(tmp_path, "weird.bst", "kind: totally-not-a-real-kind\nsources: []\n")
    monkeypatch.setattr(sys, "argv", ["lint_bst.py", str(tmp_path)])
    exit_code = lint_bst.main()
    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert "WARNING: " in stdout
    assert "not in the known-kinds list" in stdout


def test_main_reports_unconfirmed_dependency_and_exits_zero(tmp_path, monkeypatch, capsys):
    write(tmp_path, "existing.bst", "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/gtk4.bst\n")
    new_file = write(
        tmp_path,
        "new.bst",
        "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/mystery.bst\n",
    )
    monkeypatch.setattr(sys, "argv", ["lint_bst.py", str(tmp_path), "--check-new", str(new_file)])
    exit_code = lint_bst.main()
    assert exit_code == 0  # unconfirmed warnings don't fail by default
    stdout = capsys.readouterr().out
    assert "WARNING: " in stdout
    assert "mystery.bst" in stdout
    assert "is not referenced anywhere else" in stdout


def test_main_check_new_strict_unconfirmed_exits_one(tmp_path, monkeypatch, capsys):
    new_file = write(
        tmp_path,
        "new.bst",
        "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/mystery.bst\n",
    )
    monkeypatch.setattr(
        sys, "argv", ["lint_bst.py", str(tmp_path), "--check-new", str(new_file), "--strict"]
    )
    exit_code = lint_bst.main()
    assert exit_code == 1
    stdout = capsys.readouterr().out
    assert "ERROR: " in stdout
    assert "mystery.bst" in stdout


def test_main_check_new_non_dict(tmp_path, monkeypatch, capsys):
    valid_file = write(tmp_path, "valid.bst", "kind: manual\n")
    bad_file = write(tmp_path, "bad.bst", "invalid_yaml: [\n")
    monkeypatch.setattr(
        sys,
        "argv",
        ["lint_bst.py", str(tmp_path), "--check-new", str(bad_file), str(valid_file)],
    )
    exit_code = lint_bst.main()
    assert exit_code == 1
    stdout = capsys.readouterr().out
    assert "invalid YAML" in stdout


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"kind: [a, b]\n", "`kind:` is not a string"),
        (b"kind: manual\ndepends:\n  - 5\n", "`depends:` entry 5 is not"),
        (b"kind: manual\nbuild-depends:\n  - filename: 5\n", "`build-depends:` entry"),
        (b"kind: manual\ndepends:\n  - filename: [a.bst, 5]\n", "`depends:` entry"),
        (b"kind: manual\ndepends:\n  - type: build\n", "`depends:` entry"),
        (b"kind: manual\ndepends: foo.bst\n", "`depends:` is not a list"),
        (b"kind: manual\nruntime-depends: 5\n", "`runtime-depends:` is not a list"),
        (b"kind: manual\ndepends:\n  (>): foo.bst\n", "`depends:` is not a list"),
        (b"kind: manual\ndescription: \xff\xfe\n", "invalid YAML"),
        (b"kind: manual\ndate: 2026-99-99\n", "invalid YAML"),
    ],
)
def test_main_reports_malformed_element(tmp_path, monkeypatch, capsys, content, message):
    bad_file = tmp_path / "bad.bst"
    bad_file.write_bytes(content)
    # --check-new also runs extract_junction_deps on the malformed file.
    monkeypatch.setattr(sys, "argv", ["lint_bst.py", str(tmp_path), "--check-new", str(bad_file)])
    assert lint_bst.main() == 1
    errors = [line for line in capsys.readouterr().out.splitlines() if line.startswith("ERROR: ")]
    assert len(errors) == 1
    assert errors[0].startswith(f"ERROR: {bad_file}: ")
    assert message in errors[0]


def test_main_reports_unreadable_path(tmp_path, monkeypatch, capsys):
    (tmp_path / "dir.bst").mkdir()
    monkeypatch.setattr(sys, "argv", ["lint_bst.py", str(tmp_path)])
    assert lint_bst.main() == 1
    assert f"ERROR: {tmp_path / 'dir.bst'}: invalid YAML" in capsys.readouterr().out


@pytest.mark.parametrize(
    "depends",
    [
        "depends:\n",
        "depends: []\n",
        "depends:\n- foo.bst\n- filename: bar.bst\n",
        # BuildStream accepts a list of names, and list composition directives.
        "depends:\n- filename:\n  - foo.bst\n  - bar.bst\n",
        "depends:\n  (>):\n  - foo.bst\n",
    ],
)
def test_valid_dependency_forms_have_no_findings(tmp_path, depends):
    path = write(tmp_path, "foo.bst", "kind: manual\n" + depends)
    errors, warnings = [], []
    lint_bst.lint_file(path, lint_bst.load_yaml(path), errors, warnings)
    assert errors == []
    assert warnings == []


@pytest.mark.parametrize(
    "depends",
    [
        "depends:\n  (>):\n  - x.bst:y.bst\n",
        "depends:\n  (<):\n  - x.bst:y.bst\n  (=):\n  - local.bst\n",
        "depends:\n- filename: [x.bst:y.bst]\n",
        "depends:\n- filename:\n  - local.bst\n  - x.bst:y.bst\n",
        "depends:\n- x.bst:y.bst\n",
    ],
)
def test_extract_junction_deps_unwraps_directives_and_filename_lists(depends):
    import yaml

    assert lint_bst.extract_junction_deps(yaml.safe_load(depends)) == {"x.bst:y.bst"}


@pytest.mark.parametrize(
    "depends",
    [
        "depends:\n  (>):\n  - x.bst:y.bst\n",
        "depends:\n- filename: [x.bst:y.bst]\n",
    ],
)
def test_main_check_new_flags_junction_dep_in_composed_forms(tmp_path, monkeypatch, capsys, depends):
    new_file = write(tmp_path, "new.bst", "kind: manual\n" + depends)
    argv = ["lint_bst.py", str(tmp_path), "--check-new", str(new_file)]
    monkeypatch.setattr(sys, "argv", argv)
    assert lint_bst.main() == 0
    assert "'x.bst:y.bst' is not referenced anywhere else" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", argv + ["--strict"])
    assert lint_bst.main() == 1
    assert "ERROR: " + str(new_file) in capsys.readouterr().out


MYSTERY = "kind: manual\ndepends:\n- freedesktop-sdk.bst:components/mystery.bst\n"


def test_main_check_new_absolute_path_with_relative_root(tmp_path, monkeypatch, capsys):
    (tmp_path / "elements").mkdir()
    new_file = write(tmp_path / "elements", "new.bst", MYSTERY)
    monkeypatch.chdir(tmp_path)
    argv = ["lint_bst.py", "elements", "--strict", "--check-new", str(new_file)]
    monkeypatch.setattr(sys, "argv", argv)
    assert lint_bst.main() == 1
    stdout = capsys.readouterr().out
    assert "ERROR: elements/new.bst: 'freedesktop-sdk.bst:components/mystery.bst'" in stdout


@pytest.mark.parametrize("strict", [[], ["--strict"]])
@pytest.mark.parametrize("name", ["nope.bst", "outside.bst"])
def test_main_check_new_unscanned_file_fails(tmp_path, monkeypatch, capsys, name, strict):
    (tmp_path / "elements").mkdir()
    write(tmp_path / "elements", "old.bst", "kind: manual\n")
    write(tmp_path, "outside.bst", MYSTERY)
    monkeypatch.chdir(tmp_path)
    argv = ["lint_bst.py", "elements", "--check-new", name, *strict]
    monkeypatch.setattr(sys, "argv", argv)
    assert lint_bst.main() == 1
    assert f"ERROR: {name}: --check-new file" in capsys.readouterr().out


def test_main_check_new_symlink_alias_is_not_its_target(tmp_path, monkeypatch, capsys):
    write(tmp_path, "old.bst", MYSTERY)
    alias = tmp_path / "alias.bst"
    alias.symlink_to("old.bst")
    argv = ["lint_bst.py", str(tmp_path), "--strict", "--check-new", str(alias)]
    monkeypatch.setattr(sys, "argv", argv)
    assert lint_bst.main() == 0
    assert "0 unconfirmed dependencies" in capsys.readouterr().out


@pytest.mark.parametrize(
    "entry",
    [
        {"filename": "y.bst", "junction": "x.bst"},
        {"filename": ["y.bst"], "junction": "x.bst"},
    ],
)
def test_extract_junction_deps_joins_the_junction_key(entry):
    assert lint_bst.extract_junction_deps({"depends": [entry]}) == {"x.bst:y.bst"}


@pytest.mark.parametrize("junction", [None, 5, ["x.bst"], {"a": "b"}])
def test_extract_junction_deps_ignores_a_non_string_junction(junction):
    doc = {"depends": [{"filename": "y.bst", "junction": junction}, "a.bst:b.bst"]}
    assert lint_bst.extract_junction_deps(doc) == {"a.bst:b.bst"}


def test_main_check_new_strict_flags_an_unused_mapping_form_dep(tmp_path, monkeypatch, capsys):
    new_file = write(
        tmp_path, "new.bst", "kind: manual\ndepends:\n- filename: y.bst\n  junction: x.bst\n"
    )
    monkeypatch.setattr(
        sys, "argv", ["lint_bst.py", str(tmp_path), "--check-new", str(new_file), "--strict"]
    )
    assert lint_bst.main() == 1
    assert "'x.bst:y.bst' is not referenced anywhere else" in capsys.readouterr().out


def test_main_mapping_form_use_confirms_a_short_form_use(tmp_path, monkeypatch, capsys):
    write(tmp_path, "existing.bst", "kind: manual\ndepends:\n- filename: y.bst\n  junction: x.bst\n")
    new_file = write(tmp_path, "new.bst", "kind: manual\ndepends:\n- x.bst:y.bst\n")
    monkeypatch.setattr(
        sys, "argv", ["lint_bst.py", str(tmp_path), "--check-new", str(new_file), "--strict"]
    )
    assert lint_bst.main() == 0
    assert "0 unconfirmed dependencies" in capsys.readouterr().out
