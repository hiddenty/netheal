"""In-process fake SR Linux JSON-RPC server for CI.

Holds a running config dict and speaks the same wire format as SR Linux v26.7.2
(see netheal/drivers/srl.py). Use `FakeSRL().transport` as the httpx transport.
No sockets: requests never leave the process.
"""

from __future__ import annotations

import base64
import copy
import json
import re
from typing import Any

import httpx

_SEGMENT = re.compile(r"([^/\[\]]+)((?:\[[^\]=]+=[^\]]*\])*)")
_KEY = re.compile(r"\[([^\]=]+)=([^\]]*)\]")


class PathError(ValueError):
    pass


def parse_path(path: str) -> list[tuple[str, dict[str, str]]]:
    """Split a path into (name, keys) pairs.

    '/interface[name=ethernet-1/1]/mtu' -> [('interface', {'name': 'ethernet-1/1'}), ('mtu', {})]
    """
    if not path.startswith("/"):
        raise PathError(f"path must start with '/': {path!r}")
    segments: list[tuple[str, dict[str, str]]] = []
    pos = 1
    while pos < len(path):
        m = _SEGMENT.match(path, pos)
        if not m:
            raise PathError(f"cannot parse path {path!r} at {pos}")
        segments.append((m.group(1), dict(_KEY.findall(m.group(2)))))
        pos = m.end()
        if pos < len(path):
            if path[pos] != "/":
                raise PathError(f"cannot parse path {path!r} at {pos}")
            pos += 1
    return segments


def _key_of(node: dict[str, Any], name: str) -> str | None:
    """Find `name` among node's keys, with or without a YANG module prefix."""
    for key in node:
        if key == name or key.rsplit(":", 1)[-1] == name:
            return key
    return None


def _find_entry(items: list[Any], keys: dict[str, str]) -> dict[str, Any] | None:
    for item in items:
        if isinstance(item, dict) and all(str(item.get(k)) == v for k, v in keys.items()):
            return item
    return None


class FakeSRL:
    def __init__(
        self,
        running: dict[str, Any] | None = None,
        state: dict[str, Any] | None = None,
        device: str = "srl1",
        username: str = "admin",
        password: str = "NokiaSrl1!",
    ) -> None:
        self.running: dict[str, Any] = copy.deepcopy(running or {})
        # State datastore = running config overlaid with this (counters, oper-state ...).
        self.state_overlay: dict[str, Any] = copy.deepcopy(state or {})
        self.device = device
        self._auth = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
        self.requests: list[dict[str, Any]] = []
        self.fail_next: str | None = None  # inject one JSON-RPC error

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # --- HTTP / JSON-RPC ---------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/jsonrpc":
            return httpx.Response(404)
        if request.headers.get("authorization") != self._auth:
            return httpx.Response(401)
        try:
            body = json.loads(request.content)
        except ValueError:
            return httpx.Response(200, json=self._error(None, -32700, "Parse error"))
        self.requests.append(body)
        rid = body.get("id")
        if self.fail_next is not None:
            message, self.fail_next = self.fail_next, None
            return httpx.Response(200, json=self._error(rid, -1, message))
        method = body.get("method")
        handler = {"get": self._get, "validate": self._validate, "set": self._set}.get(method)
        if handler is None:
            return httpx.Response(200, json=self._error(rid, -32601, "Method not found"))
        try:
            result = handler(body.get("params", {}).get("commands", []))
        except (PathError, KeyError, TypeError) as exc:
            return httpx.Response(200, json=self._error(rid, -1, str(exc)))
        return httpx.Response(200, json={"result": result, "id": rid, "jsonrpc": "2.0"})

    @staticmethod
    def _error(rid: Any, code: int, message: str) -> dict[str, Any]:
        return {"error": {"code": code, "message": message}, "id": rid, "jsonrpc": "2.0"}

    # --- methods -----------------------------------------------------------------------

    def _get(self, commands: list[dict[str, Any]]) -> list[Any]:
        out = []
        for cmd in commands:
            store = cmd.get("datastore", "running")
            if store == "running":
                tree = self.running
            elif store == "state":
                tree = _merge(copy.deepcopy(self.running), self.state_overlay)
            else:
                raise PathError(f"datastore {store!r} not supported by the fake")
            out.append(copy.deepcopy(_lookup(tree, cmd["path"])))
        return out

    def _validate(self, commands: list[dict[str, Any]]) -> list[Any]:
        scratch = copy.deepcopy(self.running)
        for cmd in commands:
            _apply(scratch, cmd)
        return [{}]

    def _set(self, commands: list[dict[str, Any]]) -> list[Any]:
        scratch = copy.deepcopy(self.running)  # all or nothing, like a commit
        for cmd in commands:
            _apply(scratch, cmd)
        self.running = scratch
        return [{}]


# --- tree helpers ----------------------------------------------------------------------


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def _step(node: Any, name: str, keys: dict[str, str], path: str, create: bool) -> Any:
    if not isinstance(node, dict):
        raise PathError(f"Path not valid - {path!r}: {name!r} is below a leaf")
    key = _key_of(node, name)
    if key is None:
        if not create:
            raise PathError(f"Path not valid - unknown element {name!r} in {path!r}")
        key = name
        node[key] = [] if keys else {}
    child = node[key]
    if not keys:
        return child
    if not isinstance(child, list):
        raise PathError(f"Path not valid - {name!r} is not a list in {path!r}")
    entry = _find_entry(child, keys)
    if entry is None:
        if not create:
            raise PathError(f"Path not valid - no {name} entry {keys} in {path!r}")
        entry = dict(keys)
        child.append(entry)
    return entry


def _lookup(tree: dict[str, Any], path: str) -> Any:
    node: Any = tree
    for name, keys in parse_path(path):
        node = _step(node, name, keys, path, create=False)
    return node


def _apply(tree: dict[str, Any], cmd: dict[str, Any]) -> None:
    action, path = cmd.get("action"), cmd.get("path", "")
    segments = parse_path(path)
    if action not in {"update", "replace", "delete"}:
        raise PathError(f"unknown action {action!r}")
    if not segments:
        if action == "delete":
            raise PathError("cannot delete /")
        if action == "replace":
            tree.clear()
        _merge(tree, cmd["value"])
        return

    parent: Any = tree
    for name, keys in segments[:-1]:
        parent = _step(parent, name, keys, path, create=action != "delete")
    name, keys = segments[-1]

    if action == "delete":
        key = _key_of(parent, name) if isinstance(parent, dict) else None
        if key is None and not keys and isinstance(parent, dict):
            return  # SR Linux: deleting an absent leaf is accepted (checked on v26.7.2)
        if key is None:
            raise PathError(f"Path not valid - unknown element {name!r} in {path!r}")
        if keys:
            entry = _find_entry(parent[key], keys)
            if entry is None:
                raise PathError(f"Path not valid - no {name} entry {keys} in {path!r}")
            parent[key].remove(entry)
        else:
            del parent[key]
        return

    value = cmd["value"]
    if keys:
        entry = _step(parent, name, keys, path, create=True)
        if action == "replace":
            entry.clear()
            entry.update(keys)
        if not isinstance(value, dict):
            raise TypeError(f"value for list entry {path!r} must be an object")
        _merge(entry, value)
        return

    if not isinstance(parent, dict):
        raise PathError(f"Path not valid - {path!r}")
    key = _key_of(parent, name) or name
    if action == "update" and isinstance(value, dict) and isinstance(parent.get(key), dict):
        _merge(parent[key], value)
    else:
        parent[key] = copy.deepcopy(value)
