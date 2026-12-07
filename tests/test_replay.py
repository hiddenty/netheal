from __future__ import annotations

import pytest

from tests import replay


def test_every_payload_replays_to_its_expected_decision(capsys: pytest.CaptureFixture[str]):
    assert replay.main() == 0, capsys.readouterr()


def test_every_payload_file_has_an_expectation():
    names = {p.stem for p in replay.PAYLOADS.glob("*.json")}
    assert names == set(replay.EXPECTED)
