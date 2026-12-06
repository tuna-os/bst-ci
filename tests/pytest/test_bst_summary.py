"""bst_summary.py says whether a bst build changed the local CAS."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import bst_summary  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bst_summary.py"


def summary(pull, fetch, build, colour=False):
    text = (
        "[22:58:14][00:00:51][        ][    main:core activity] SUCCESS Build\n"
        "\n"
        "Pipeline Summary\n"
        "    Total:       916\n"
        "    Session:     916\n"
        f"    Pull Queue:  processed {pull}, skipped 916, failed 0 \n"
        f"    Fetch Queue: processed {fetch}, skipped 916, failed 0 \n"
        f"    Build Queue: processed {build}, skipped 916, failed 0 \n"
    )
    if colour:
        text = text.replace("Pull Queue", "\x1b[36m\x1b[2mPull Queue\x1b[0m")
        text = text.replace("processed 0", "processed \x1b[0m\x1b[32m0\x1b[0m")
    return text


def test_nothing_processed_is_unchanged():
    assert bst_summary.unchanged(summary(0, 0, 0)) is True


def test_colour_codes_are_ignored():
    assert bst_summary.unchanged(summary(0, 0, 0, colour=True)) is True


@pytest.mark.parametrize("pull, fetch, build", [(3, 0, 0), (0, 1, 0), (0, 0, 2)])
def test_any_processed_element_is_a_change(pull, fetch, build):
    assert bst_summary.unchanged(summary(pull, fetch, build)) is False


def test_the_last_summary_counts():
    text = summary(0, 0, 5) + "\nmore output\n" + summary(0, 0, 0)
    assert bst_summary.unchanged(text) is True
    text = summary(0, 0, 0) + summary(0, 0, 5)
    assert bst_summary.unchanged(text) is False


def test_no_summary_is_unknown():
    assert bst_summary.unchanged("[..] START Build\nTerminated\n") is None
    assert bst_summary.unchanged("Pipeline Summary\n    Total: 3\n") is None


def test_text_after_the_summary_is_not_read_as_a_queue():
    text = summary(0, 0, 0) + "\nother text\n    Build Queue: processed 7, skipped 0, failed 0\n"
    assert bst_summary.unchanged(text) is True


@pytest.mark.parametrize("text, code", [(summary(0, 0, 0), 0), (summary(0, 0, 1), 1), ("no summary\n", 2)])
def test_exit_codes(tmp_path, text, code):
    log = tmp_path / "build-core.log"
    log.write_text(text)
    assert bst_summary.main(["bst_summary.py", "unchanged", str(log)]) == code


def test_usage_error():
    assert bst_summary.main(["bst_summary.py"]) == 2
