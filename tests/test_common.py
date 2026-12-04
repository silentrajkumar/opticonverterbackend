import sys

import pytest

from opticonverterbackend.converters import common


def test_run_discards_unneeded_process_output():
    result = common.run(
        [sys.executable, "-c", "print('not captured')"],
        capture_stdout=False,
    )

    assert result.stdout == b""


def test_run_captures_stdout_by_default():
    result = common.run([sys.executable, "-c", "print('captured')"])

    assert result.stdout == b"captured\n"


def test_run_bounds_captured_process_output(monkeypatch):
    monkeypatch.setattr(common, "MAX_CAPTURED_STDOUT_BYTES", 4)

    with pytest.raises(common.ConversionFailure, match="output exceeded the processing limit"):
        common.run(
            [sys.executable, "-c", "print('too much output')"],
            capture_stdout=True,
        )
