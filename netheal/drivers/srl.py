"""SR Linux JSON-RPC client: get, validate, set, running_config, diff.

Wire format checked against SR Linux v26.7.2 (netpulse lab, 2026-12-06):
  POST http://<mgmt-ip>/jsonrpc, basic auth
  {"jsonrpc":"2.0","id":N,"method":"get","params":{"commands":[{"path":P,"datastore":"running"}]}}
  {"jsonrpc":"2.0","id":N,"method":"validate"|"set",
   "params":{"commands":[{"action":"update"|"replace"|"delete","path":P,"value":V}]}}
  ok:    {"result":[...],"id":N,"jsonrpc":"2.0"}   (validate/set -> [{}])
  error: {"error":{"code":-1,"message":"..."},"id":N,"jsonrpc":"2.0"}; bad login -> HTTP 401
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

type JSONValue = dict[str, JSONValue] | list[JSONValue] | str | int | float | bool | None
type Datastore = Literal["running", "state"]

DEFAULT_INVENTORY = Path("inventory.yml")
DEFAULT_ENV_FILE = Path(".env")

# Keys whose values change without anyone touching the config, compared without the
# YANG module prefix. Found by reading srl1 twice, 20 s and 35 s apart (v26.7.2): the running
# datastore never changed; these moved in /interface, BGP and /system/information state.
# Subtrees under them are skipped.
VOLATILE_KEYS: frozenset[str] = frozenset(
    {
        "statistics",  # interface/subinterface packet and octet counters
        "traffic-rate",  # in-bps / out-bps
        "carrier-transitions",
        "interface-transitions",
        "link-transitions",
        "established-transitions",  # BGP neighbor
        "received-messages",  # BGP neighbor message counters (keepalives)
        "sent-messages",
        "last-change",
        "last-established",
        "expiration-time",  # ARP / ND entries
        "current-datetime",  # /system/information
        "up-time",
        "up-time-counter",
        "last-booted",
    }
)


class SRLError(RuntimeError):
    """The device returned a JSON-RPC error or an unusable response."""

    def __init__(self, device: str, message: str, code: int | None = None) -> None:
        super().__init__(f"{device}: {message}" + (f" (code {code})" if code is not None else ""))
        self.device = device
        self.code = code


class SRLCredentials(BaseModel):
    username: str = Field(min_length=1)
    password: SecretStr

    @classmethod
    def from_env_file(cls, path: Path = DEFAULT_ENV_FILE) -> SRLCredentials:
        """Read SRL_USER / SRL_PASS from a .env file."""
        if not path.is_file():
            raise FileNotFoundError(f"{path} not found: cp .env.example .env and fill it in")
        values: dict[str, str] = {}
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip("'\"")
        return cls._from_mapping(values, str(path))

    @classmethod
    def load(cls, env_file: Path = DEFAULT_ENV_FILE) -> SRLCredentials:
        """Process env first (the container gets .env through compose env_file), else .env."""
        if os.environ.get("SRL_USER") and os.environ.get("SRL_PASS"):
            return cls._from_mapping(os.environ, "environment")
        return cls.from_env_file(env_file)

    @classmethod
    def _from_mapping(cls, values: Mapping[str, str], where: str) -> SRLCredentials:
        missing = [k for k in ("SRL_USER", "SRL_PASS") if not values.get(k)]
        if missing:
            raise ValueError(f"{where} is missing {', '.join(missing)}")
        return cls(username=values["SRL_USER"], password=SecretStr(values["SRL_PASS"]))


class SRLTarget(BaseModel):
    model_config = ConfigDict(frozen=True)

    device: str
    host: str
    scheme: Literal["http", "https"] = "http"
    port: int | None = None  # None: 80 for http, 443 for https
    # Lab shortcut for https: containerlab issues self-signed certs. Production: verify.
    verify_tls: bool = False

    @property
    def url(self) -> str:
        port = self.port or (80 if self.scheme == "http" else 443)
        return f"{self.scheme}://{self.host}:{port}/jsonrpc"


class Inventory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    devices: dict[str, SRLTarget]

    @model_validator(mode="before")
    @classmethod
    def _fill_device_names(cls, data: Any) -> Any:  # noqa: ANN401 - raw YAML
        if isinstance(data, dict) and isinstance(data.get("devices"), dict):
            data = {
                **data,
                "devices": {
                    name: {"device": name, **(spec or {})} for name, spec in data["devices"].items()
                },
            }
        return data

    @classmethod
    def load(cls, path: Path = DEFAULT_INVENTORY) -> Inventory:
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))

    def target(self, device: str) -> SRLTarget:
        try:
            return self.devices[device]
        except KeyError:
            known = ", ".join(sorted(self.devices)) or "none"
            raise KeyError(f"device {device!r} not in inventory (known: {known})") from None


class Command(BaseModel):
    """One edit in a validate/set call."""

    model_config = ConfigDict(frozen=True)

    action: Literal["update", "replace", "delete"]
    path: str = Field(min_length=1)
    value: JSONValue = None

    @model_validator(mode="after")
    def _value_matches_action(self) -> Command:
        if self.action == "delete" and self.value is not None:
            raise ValueError("delete takes no value")
        if self.action != "delete" and self.value is None:
            raise ValueError(f"{self.action} needs a value")
        return self

    def wire(self) -> dict[str, JSONValue]:
        body: dict[str, JSONValue] = {"action": self.action, "path": self.path}
        if self.action != "delete":
            body["value"] = self.value
        return body


class JsonRpcError(BaseModel):
    code: int
    message: str
    data: Any = None


class JsonRpcResponse(BaseModel):
    jsonrpc: str
    id: int | str | None = None
    result: list[Any] | None = None
    error: JsonRpcError | None = None


class SRLClient:
    """JSON-RPC client for one SR Linux node."""

    def __init__(
        self,
        target: SRLTarget,
        creds: SRLCredentials,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.target = target
        self._next_id = 0
        self._http = httpx.Client(
            auth=(creds.username, creds.password.get_secret_value()),
            verify=target.verify_tls,
            timeout=timeout,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, params: dict[str, Any]) -> list[Any]:
        device = self.target.device
        self._next_id += 1
        body = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        try:
            resp = self._http.post(self.target.url, json=body)
        except httpx.TransportError as exc:
            raise SRLError(device, f"cannot reach {self.target.url}: {exc}") from exc
        if resp.status_code == httpx.codes.UNAUTHORIZED:
            raise SRLError(device, "authentication failed (check SRL_USER / SRL_PASS in .env)")
        if resp.is_error:
            raise SRLError(device, f"HTTP {resp.status_code} from {self.target.url}")
        try:
            parsed = JsonRpcResponse.model_validate(resp.json())
        except ValueError as exc:
            raise SRLError(device, f"response is not JSON-RPC: {exc}") from exc
        if parsed.error is not None:
            raise SRLError(device, parsed.error.message, parsed.error.code)
        if parsed.result is None:
            raise SRLError(device, "response has neither result nor error")
        return parsed.result

    def get(self, path: str = "/", datastore: Datastore = "running") -> JSONValue:
        """Return the JSON tree at `path` from `datastore`."""
        result = self._call("get", {"commands": [{"path": path, "datastore": datastore}]})
        if len(result) != 1:
            raise SRLError(self.target.device, f"get returned {len(result)} results, expected 1")
        return result[0]

    def validate(self, commands: Sequence[Command]) -> None:
        """Check the edits against the device's schema and config. Commits nothing."""
        self._edit("validate", commands)

    def set(self, commands: Sequence[Command]) -> None:
        """Apply the edits as one transaction (all or nothing)."""
        self._edit("set", commands)

    def _edit(self, method: Literal["validate", "set"], commands: Sequence[Command]) -> None:
        if not commands:
            raise ValueError(f"{method} needs at least one command")
        self._call(method, {"commands": [c.wire() for c in commands]})

    def running_config(self) -> dict[str, Any]:
        tree = self.get("/", "running")
        if not isinstance(tree, dict):
            raise SRLError(self.target.device, "running config at / is not a JSON object")
        return tree


def connect(
    device: str,
    inventory: Inventory | None = None,
    creds: SRLCredentials | None = None,
    transport: httpx.BaseTransport | None = None,
) -> SRLClient:
    """Client for a device named in the inventory, with credentials from .env."""
    target = (inventory or Inventory.load()).target(device)
    return SRLClient(target, creds or SRLCredentials.load(), transport=transport)


def running_config(
    device: str,
    inventory: Inventory | None = None,
    creds: SRLCredentials | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Full running datastore of `device` at path "/"."""
    with connect(device, inventory, creds, transport) as client:
        return client.running_config()


# --- diff -------------------------------------------------------------------------------


def _name(key: str) -> str:
    """Drop the YANG module prefix: 'srl_nokia-system:system' -> 'system'."""
    return key.rsplit(":", 1)[-1]


# YANG list keys seen in the netpulse running config (v26.7.2), tried in this order.
# Two-field entries follow their single-field form, for lists where one field repeats
# (acl-filter: name+type; routing-policy prefix: ip-prefix+mask-length-range).
LIST_KEYS: tuple[tuple[str, ...], ...] = (
    ("name",),
    ("name", "type"),
    ("index",),
    ("ip-prefix",),
    ("ip-prefix", "mask-length-range"),
    ("peer-address",),
    ("sequence-id",),
    ("group-name",),
    ("afi-safi-name",),
    ("facility-name",),
    ("file-name",),
    ("buffer-name",),
)


def _list_keys(*sides: Sequence[Any]) -> tuple[str, ...] | None:
    """Key fields of a list of objects, so entries are matched by identity, not position.

    First a known key from LIST_KEYS; otherwise the 1-3 leading fields of an entry
    (SR Linux emits keys first). A candidate must be scalar in every entry and unique
    within each side. None: compare by position.
    """
    entries = [e for side in sides for e in side]
    if not entries or not all(isinstance(e, dict) and e for e in entries):
        return None

    def usable(fields: tuple[str, ...]) -> bool:
        if not all(f in e and not isinstance(e[f], dict | list) for e in entries for f in fields):
            return False
        return all(_unique([tuple(str(e[f]) for f in fields) for e in side]) for side in sides)

    for fields in LIST_KEYS:
        if usable(fields):
            return fields
    for side in reversed(sides):  # diff(lkg, running): prefer the device's own order
        if not side:
            continue
        first = list(side[0])
        for n in range(1, min(3, len(first)) + 1):
            if usable(tuple(first[:n])):
                return tuple(first[:n])
    return None


def _unique(ids: Sequence[tuple[str, ...]]) -> bool:
    return len(set(ids)) == len(ids)


def _selector(entry: dict[str, Any], fields: tuple[str, ...]) -> str:
    return "".join(f"[{_name(f)}={entry[f]}]" for f in fields)


def diff(a: JSONValue, b: JSONValue) -> list[str]:
    """Paths (SR Linux style, keyed lists as [key=value]) where `a` and `b` differ.

    A subtree present on one side only is one path. Keys in VOLATILE_KEYS are skipped.
    """
    out: list[str] = []
    _diff(a, b, "", out)
    return sorted(out)


def _diff(a: JSONValue, b: JSONValue, path: str, out: list[str]) -> None:
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if _name(key) in VOLATILE_KEYS:
                continue
            sub = f"{path}/{_name(key)}"
            if key not in a or key not in b:
                out.append(sub)
            else:
                _diff(a[key], b[key], sub, out)
        return

    if isinstance(a, list) and isinstance(b, list):
        fields = _list_keys(a, b) if a and b else None
        if fields is None:
            if a and b and all(isinstance(x, dict) for x in [*a, *b]) and len(a) == len(b):
                for i, (x, y) in enumerate(zip(a, b, strict=True)):
                    _diff(x, y, f"{path}[{i}]", out)
            elif a != b:
                out.append(path or "/")
            return
        left = {_selector(e, fields): e for e in a}
        right = {_selector(e, fields): e for e in b}
        for sel in sorted(set(left) | set(right)):
            if sel not in left or sel not in right:
                out.append(f"{path}{sel}")
            else:
                _diff(left[sel], right[sel], f"{path}{sel}", out)
        return

    if a != b:
        out.append(path or "/")
