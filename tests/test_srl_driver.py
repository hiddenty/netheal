from __future__ import annotations

import copy
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from netheal.drivers.srl import (
    VOLATILE_KEYS,
    Command,
    Inventory,
    SRLClient,
    SRLCredentials,
    SRLError,
    SRLTarget,
    connect,
    diff,
    running_config,
)
from tests.fake_srl import FakeSRL, parse_path

# Shape and prefixes as SR Linux v26.7.2 returns them for srl1 (trimmed; no TLS material).
RUNNING: dict[str, Any] = {
    "srl_nokia-interfaces:interface": [
        {"name": "ethernet-1/1", "admin-state": "enable", "mtu": 9232},
        {"name": "ethernet-1/2", "admin-state": "enable", "mtu": 9232},
    ],
    "srl_nokia-network-instance:network-instance": [
        {
            "name": "default",
            "protocols": {
                "srl_nokia-bgp:bgp": {
                    "admin-state": "enable",
                    "autonomous-system": 65001,
                    "router-id": "10.0.0.1",
                    "neighbor": [
                        {"peer-address": "10.1.12.1", "description": "srl2", "peer-as": 65002},
                        {"peer-address": "10.1.13.1", "description": "srl3", "peer-as": 65003},
                    ],
                }
            },
        }
    ],
    "srl_nokia-system:system": {"name": {"host-name": "srl1"}},
}
STATE = {
    "srl_nokia-interfaces:interface": [
        {"name": "ethernet-1/1", "oper-state": "up", "statistics": {"in-octets": "1"}},
    ]
}
CREDS = SRLCredentials(username="admin", password=SecretStr("NokiaSrl1!"))
TARGET = SRLTarget(device="srl1", host="10.80.80.11")
BGP = "/network-instance[name=default]/protocols/bgp"


@pytest.fixture
def fake() -> FakeSRL:
    return FakeSRL(RUNNING, STATE)


@pytest.fixture
def client(fake: FakeSRL):
    with SRLClient(TARGET, CREDS, transport=fake.transport) as c:
        yield c


# --- wire format -------------------------------------------------------------------------


def test_url_is_http_port_80_jsonrpc():
    assert TARGET.url == "http://10.80.80.11:80/jsonrpc"
    assert SRLTarget(device="x", host="h", scheme="https").url == "https://h:443/jsonrpc"


def test_get_sends_srl_wire_format(client, fake):
    client.get(BGP)
    assert fake.requests[-1] == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "get",
        "params": {"commands": [{"path": BGP, "datastore": "running"}]},
    }


def test_set_sends_actions_and_omits_value_on_delete(client, fake):
    client.set(
        [
            Command(action="update", path="/interface[name=ethernet-1/1]/mtu", value=1500),
            Command(action="delete", path="/interface[name=ethernet-1/2]"),
        ]
    )
    assert fake.requests[-1]["method"] == "set"
    assert fake.requests[-1]["params"]["commands"] == [
        {"action": "update", "path": "/interface[name=ethernet-1/1]/mtu", "value": 1500},
        {"action": "delete", "path": "/interface[name=ethernet-1/2]"},
    ]


def test_request_ids_increase(client, fake):
    client.get("/")
    client.get("/")
    assert [r["id"] for r in fake.requests] == [1, 2]


# --- get / running_config -----------------------------------------------------------------


def test_get_bgp_subtree(client):
    bgp = client.get(BGP)
    assert bgp["autonomous-system"] == 65001
    assert [n["peer-address"] for n in bgp["neighbor"]] == ["10.1.12.1", "10.1.13.1"]


def test_get_state_includes_oper_data(client):
    intf = client.get("/interface[name=ethernet-1/1]", "state")
    assert intf["oper-state"] == "up"
    assert "oper-state" not in client.get("/interface[name=ethernet-1/1]")


def test_running_config_is_full_tree(client):
    assert client.running_config() == RUNNING


def test_module_function_running_config_uses_inventory(fake):
    inv = Inventory.model_validate({"devices": {"srl1": {"host": "10.80.80.11"}}})
    assert running_config("srl1", inv, CREDS, transport=fake.transport) == RUNNING


# --- validate / set -----------------------------------------------------------------------


def test_validate_commits_nothing(client, fake):
    client.validate([Command(action="update", path="/system/name/host-name", value="x")])
    assert fake.running == RUNNING


def test_set_update_replace_delete(client):
    client.set([Command(action="update", path=f"{BGP}/router-id", value="10.0.0.99")])
    client.set(
        [
            Command(
                action="replace",
                path="/interface[name=ethernet-1/2]",
                value={"admin-state": "disable"},
            )
        ]
    )
    client.set([Command(action="delete", path=f"{BGP}/neighbor[peer-address=10.1.13.1]")])
    assert client.get(f"{BGP}/router-id") == "10.0.0.99"
    assert client.get("/interface[name=ethernet-1/2]") == {
        "name": "ethernet-1/2",
        "admin-state": "disable",
    }
    assert [n["peer-address"] for n in client.get(BGP)["neighbor"]] == ["10.1.12.1"]


def test_set_is_all_or_nothing(client, fake):
    with pytest.raises(SRLError):
        client.set(
            [
                Command(action="update", path=f"{BGP}/router-id", value="10.0.0.99"),
                Command(action="delete", path="/interface[name=ethernet-9/9]"),
            ]
        )
    assert fake.running == RUNNING


def test_empty_command_list_is_rejected(client):
    with pytest.raises(ValueError):
        client.set([])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"action": "delete", "path": "/x", "value": 1},
        {"action": "update", "path": "/x"},
        {"action": "merge", "path": "/x", "value": 1},
        {"action": "update", "path": "", "value": 1},
    ],
)
def test_bad_commands_fail_validation(kwargs):
    with pytest.raises(ValidationError):
        Command(**kwargs)


# --- errors -------------------------------------------------------------------------------


def test_jsonrpc_error_raises_with_code(client, fake):
    fake.fail_next = "Schema leaf '/interface/mtu' could not parse json element value 'abc'"
    with pytest.raises(SRLError, match="could not parse") as info:
        client.get("/")
    assert info.value.code == -1
    assert info.value.device == "srl1"


def test_unknown_path_raises(client):
    with pytest.raises(SRLError, match="Path not valid"):
        client.get("/nope")


def test_bad_password_raises_auth_error(fake):
    bad = SRLCredentials(username="admin", password=SecretStr("wrong"))
    with (
        SRLClient(TARGET, bad, transport=fake.transport) as c,
        pytest.raises(SRLError, match="authentication failed"),
    ):
        c.get("/")


def test_unreachable_device_raises_srl_error():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with (
        SRLClient(TARGET, CREDS, transport=httpx.MockTransport(refuse)) as c,
        pytest.raises(SRLError, match="cannot reach"),
    ):
        c.get("/")


def test_non_jsonrpc_response_raises():
    junk = httpx.MockTransport(lambda r: httpx.Response(200, json={"hello": "world"}))
    with SRLClient(TARGET, CREDS, transport=junk) as c, pytest.raises(SRLError):
        c.get("/")


# --- inventory / credentials --------------------------------------------------------------


def test_repo_inventory_matches_netpulse_mgmt_ips():
    inv = Inventory.load()
    assert {d: t.url for d, t in inv.devices.items()} == {
        "srl1": "http://10.80.80.11:80/jsonrpc",
        "srl2": "http://10.80.80.12:80/jsonrpc",
        "srl3": "http://10.80.80.13:80/jsonrpc",
    }


def test_unknown_device_is_refused():
    with pytest.raises(KeyError, match="not in inventory"):
        connect("srl9", Inventory.load(), CREDS)


def test_credentials_from_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SRL_USER", raising=False)
    monkeypatch.delenv("SRL_PASS", raising=False)
    env = tmp_path / ".env"
    env.write_text("# c\nSRL_USER=admin\nSRL_PASS='NokiaSrl1!'\n", encoding="utf-8")
    creds = SRLCredentials.load(env)
    assert (creds.username, creds.password.get_secret_value()) == ("admin", "NokiaSrl1!")
    assert "NokiaSrl1!" not in repr(creds)


def test_credentials_prefer_process_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SRL_USER", "ops")
    monkeypatch.setenv("SRL_PASS", "pw")
    assert SRLCredentials.load(tmp_path / "missing.env").username == "ops"


# --- diff ---------------------------------------------------------------------------------


def test_diff_identical_is_empty():
    assert diff(RUNNING, copy.deepcopy(RUNNING)) == []


def test_diff_reports_keyed_paths_without_module_prefixes():
    b = copy.deepcopy(RUNNING)
    bgp = b["srl_nokia-network-instance:network-instance"][0]["protocols"]["srl_nokia-bgp:bgp"]
    bgp["neighbor"][0]["peer-as"] = 65099
    b["srl_nokia-interfaces:interface"][1]["mtu"] = 1500
    assert diff(RUNNING, b) == [
        "/interface[name=ethernet-1/2]/mtu",
        "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.1.12.1]/peer-as",
    ]


def test_diff_added_and_removed_subtrees_are_one_path_each():
    b = copy.deepcopy(RUNNING)
    b["srl_nokia-interfaces:interface"].pop(1)
    b["srl_nokia-interfaces:interface"].append({"name": "ethernet-1/3", "admin-state": "enable"})
    b["srl_nokia-system:system"]["banner"] = {"login-banner": "hi"}
    assert diff(RUNNING, b) == [
        "/interface[name=ethernet-1/2]",
        "/interface[name=ethernet-1/3]",
        "/system/banner",
    ]


def test_diff_ignores_list_order():
    b = copy.deepcopy(RUNNING)
    b["srl_nokia-interfaces:interface"].reverse()
    assert diff(RUNNING, b) == []


def test_diff_ignores_volatile_keys():
    a = {"interface": [{"name": "e1", "statistics": {"in-octets": "1"}, "last-change": "t1"}]}
    b = {"interface": [{"name": "e1", "statistics": {"in-octets": "9"}, "last-change": "t2"}]}
    assert diff(a, b) == []
    assert {"statistics", "last-change", "current-datetime"} <= VOLATILE_KEYS


def test_diff_leaf_list_change_is_reported():
    a = {"group": [{"group-name": "EBGP", "export-policy": ["A"]}]}
    b = {"group": [{"group-name": "EBGP", "export-policy": ["A", "B"]}]}
    assert diff(a, b) == ["/group[group-name=EBGP]/export-policy"]


def test_diff_type_change_and_root():
    assert diff({"a": 1}, {"a": {"b": 1}}) == ["/a"]
    assert diff(1, 2) == ["/"]


# --- fake path parser ---------------------------------------------------------------------


def test_fake_parses_slashes_inside_keys():
    assert parse_path("/interface[name=ethernet-1/1]/subinterface[index=0]/admin-state") == [
        ("interface", {"name": "ethernet-1/1"}),
        ("subinterface", {"index": "0"}),
        ("admin-state", {}),
    ]


def test_diff_matches_entries_when_one_side_has_sorted_keys():
    """lkg written with sorted keys must still match list entries by their YANG key."""
    import json

    a = json.loads(json.dumps(RUNNING, sort_keys=True))
    b = copy.deepcopy(RUNNING)
    b["srl_nokia-interfaces:interface"][0]["description"] = "rogue"
    assert diff(a, b) == ["/interface[name=ethernet-1/1]/description"]


def test_diff_uses_two_field_key_when_one_repeats():
    a = {
        "prefix": [
            {"ip-prefix": "10.0.0.0/8", "mask-length-range": "8..24"},
            {"ip-prefix": "10.0.0.0/8", "mask-length-range": "32..32"},
        ]
    }
    b = copy.deepcopy(a)
    b["prefix"].pop()
    assert diff(a, b) == ["/prefix[ip-prefix=10.0.0.0/8][mask-length-range=32..32]"]
