from __future__ import annotations

import json

import pytest

from netheal import cli
from netheal.drivers import srl
from tests.fake_srl import FakeSRL
from tests.test_srl_driver import BGP, RUNNING


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SRL_USER", raising=False)
    monkeypatch.delenv("SRL_PASS", raising=False)
    path = tmp_path / ".env"
    path.write_text("SRL_USER=admin\nSRL_PASS=NokiaSrl1!\n", encoding="utf-8")
    return path


@pytest.fixture
def fake(monkeypatch):
    fake = FakeSRL(RUNNING)
    real_connect = srl.connect

    def connect(device, inventory=None, creds=None, transport=None):
        return real_connect(device, inventory, creds, transport=fake.transport)

    monkeypatch.setattr(cli, "connect", connect)
    return fake


def test_get_prints_json(fake, env_file, capsys):
    assert cli.main(["--env-file", str(env_file), "get", "srl1", BGP]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["autonomous-system"] == 65001


def test_get_defaults_to_root(fake, env_file, capsys):
    assert cli.main(["--env-file", str(env_file), "get", "srl1"]) == 0
    assert json.loads(capsys.readouterr().out) == RUNNING


def test_get_error_exits_1(fake, env_file, capsys):
    assert cli.main(["--env-file", str(env_file), "get", "srl1", "/nope"]) == 1
    assert "Path not valid" in capsys.readouterr().err


def test_unknown_device_exits_1(fake, env_file, capsys):
    assert cli.main(["--env-file", str(env_file), "get", "srl9"]) == 1
    assert "not in inventory" in capsys.readouterr().err


def test_diff_prints_changed_paths(fake, env_file, netdrift, capsys):
    from netheal.lkg import bless

    bless("srl1", RUNNING)
    fake.running["srl_nokia-interfaces:interface"][0]["description"] = "rogue"
    assert cli.main(["--env-file", str(env_file), "diff", "srl1"]) == 0
    out = capsys.readouterr().out
    assert "1 changed" in out
    assert "/interface[name=ethernet-1/1]/description" in out


def test_diff_without_lkg_exits_1(fake, env_file, netdrift, capsys):
    assert cli.main(["--env-file", str(env_file), "diff", "srl1"]) == 1
    assert "no tag lkg/srl1" in capsys.readouterr().err


def test_bless_all_then_no_diff(fake, env_file, netdrift, capsys):
    assert cli.main(["--env-file", str(env_file), "bless", "--all"]) == 0  # all share one fake
    capsys.readouterr()
    assert cli.main(["--env-file", str(env_file), "diff", "srl1"]) == 0
    assert "0 changed" in capsys.readouterr().out


def test_bless_needs_devices(env_file, netdrift, capsys):
    assert cli.main(["--env-file", str(env_file), "bless"]) == 2
