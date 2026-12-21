"""Seeded fuzz tests for the element-cache protobuf wire reader."""

import contextlib
import random

import pytest
from test_element_cache import KEY_A, ec, make_artifact

SEED = 20261221
CASES = 300
CONTROLLED = (ValueError, ec.Incomplete, ec.FailedBuild)
TRUNCATED_FIXED_FIELDS = [
    (wire, width, length)
    for wire, width in ((1, 8), (5, 4))
    for length in range(width)
]


@pytest.mark.parametrize(("wire", "width", "length"), TRUNCATED_FIXED_FIELDS)
def test_fields_rejects_truncated_fixed_width_fields(wire, width, length):
    tag = bytes([(1 << 3) | wire])
    with pytest.raises(ValueError):
        list(ec.fields(tag + bytes(length)))


def _mutated_artifact(rng, artifact):
    data = bytearray(artifact)
    for _ in range(rng.randint(1, 4)):
        operation = rng.choice(("replace", "insert", "delete"))
        position = rng.randrange(len(data) + (operation == "insert"))
        if operation == "replace" and data:
            data[position] = rng.randrange(256)
        elif operation == "insert":
            data[position:position] = bytes([rng.randrange(256)])
        elif data:
            del data[position]
    return bytes(data)


def _exercise(parser, *args):
    with contextlib.suppress(*CONTROLLED):
        parser(*args)


def test_protobuf_parsers_handle_seeded_random_and_mutated_inputs(tmp_path):
    make_artifact(tmp_path, "fuzz", "artifact", KEY_A)
    artifact = (tmp_path / "artifacts/refs/fuzz/artifact" / KEY_A).read_bytes()
    rng = random.Random(SEED)

    for case in range(CASES):
        data = _mutated_artifact(rng, artifact) if case % 2 else rng.randbytes(rng.randint(0, 256))

        _exercise(lambda data=data: list(ec.fields(data)))
        _exercise(ec.digest, data)
        _exercise(ec.artifact_objects, tmp_path, data)
