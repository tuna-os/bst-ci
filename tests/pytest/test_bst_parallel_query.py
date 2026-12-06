"""bst_parallel_query.py checks remotes for many elements at once, with the
same result as BuildStream's own one-at-a-time loop."""

import sys
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import bst_parallel_query as bpq  # noqa: E402


class FakeTask:
    def __init__(self):
        self.maximum = None
        self.progress = 0

    def set_maximum_progress(self, n):
        self.maximum = n

    def add_current_progress(self):
        self.progress += 1


class FakeMessenger:
    def __init__(self):
        self.task = FakeTask()
        self.names = []

    @contextmanager
    def simple_task(self, name, silent_nested=False):
        self.names.append(name)
        yield self.task


class FakeStream:
    def __init__(self):
        self._context = types.SimpleNamespace(messenger=FakeMessenger())


class FakeElement:
    """Answers like Element._cached_remotely and records overlap."""

    in_flight = 0
    most_in_flight = 0
    lock = threading.Lock()

    def __init__(self, cached, delay=0.0, error=None):
        self.cached = cached
        self.delay = delay
        self.error = error
        self.calls = 0

    def _cached_remotely(self):
        cls = FakeElement
        with cls.lock:
            cls.in_flight += 1
            cls.most_in_flight = max(cls.most_in_flight, cls.in_flight)
        try:
            time.sleep(self.delay)
            self.calls += 1
            if self.error:
                raise self.error
            return self.cached
        finally:
            with cls.lock:
                cls.in_flight -= 1


@pytest.fixture(autouse=True)
def reset_overlap():
    FakeElement.in_flight = 0
    FakeElement.most_in_flight = 0


def serial_never_called(self, targets):
    raise AssertionError("the parallel path should not fall back")


def test_every_element_is_checked_once_with_progress():
    elements = [FakeElement(i % 3 == 0) for i in range(50)]
    stream = FakeStream()
    bpq.make_parallel(serial_never_called, 8)(stream, elements)
    assert [e.calls for e in elements] == [1] * 50
    task = stream._context.messenger.task
    assert task.maximum == 50 and task.progress == 50
    assert stream._context.messenger.names == ["Querying remotes for cached status"]


def test_checks_overlap_up_to_the_pool_size():
    elements = [FakeElement(True, delay=0.05) for _ in range(12)]
    start = time.monotonic()
    bpq.make_parallel(serial_never_called, 4)(FakeStream(), elements)
    elapsed = time.monotonic() - start
    assert FakeElement.most_in_flight == 4
    # 12 checks of 0.05 s, 4 at a time: about 0.15 s, not 0.6 s.
    assert elapsed < 0.45


def test_an_error_in_a_check_reaches_the_caller():
    elements = [FakeElement(True), FakeElement(True, error=RuntimeError("remote down"))]
    with pytest.raises(RuntimeError, match="remote down"):
        bpq.make_parallel(serial_never_called, 4)(FakeStream(), elements)


@pytest.mark.parametrize("jobs, count", [(1, 10), (16, 1), (16, 0)])
def test_one_job_or_one_element_uses_buildstreams_loop(jobs, count):
    seen = []

    def serial(self, targets):
        seen.append(len(targets))

    bpq.make_parallel(serial, jobs)(FakeStream(), [FakeElement(True)] * count)
    assert seen == [count]


@pytest.mark.parametrize(
    "value, expected",
    [(None, 16), ("4", 4), ("1", 1), ("0", 16), ("-3", 16), ("many", 16)],
)
def test_query_jobs(value, expected):
    environ = {} if value is None else {"BST_CI_QUERY_JOBS": value}
    assert bpq.query_jobs(environ) == expected


def install_fake_buildstream(monkeypatch, stream_cls):
    buildstream = types.ModuleType("buildstream")
    stream_mod = types.ModuleType("buildstream._stream")
    stream_mod.Stream = stream_cls
    monkeypatch.setitem(sys.modules, "buildstream", buildstream)
    monkeypatch.setitem(sys.modules, "buildstream._stream", stream_mod)


def test_patch_stream_replaces_the_loop(monkeypatch):
    class Stream:
        def _resolve_cached_remotely(self, targets):
            raise AssertionError("still the serial loop")

    install_fake_buildstream(monkeypatch, Stream)
    assert bpq.patch_stream(4) is True
    stream = Stream()
    stream._context = FakeStream()._context
    elements = [FakeElement(True) for _ in range(3)]
    stream._resolve_cached_remotely(elements)
    assert [e.calls for e in elements] == [1, 1, 1]


def test_patch_stream_leaves_an_unknown_buildstream_alone(monkeypatch, capsys):
    class Stream:
        pass

    install_fake_buildstream(monkeypatch, Stream)
    assert bpq.patch_stream(4) is False
    assert not hasattr(Stream, "_resolve_cached_remotely")
    assert "one at a time" in capsys.readouterr().err
