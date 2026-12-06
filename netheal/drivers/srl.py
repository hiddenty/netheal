"""SR Linux JSON-RPC client: get (validate and set land in later phases)."""

from __future__ import annotations

from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self

import httpx
from pydantic import BaseModel, SecretStr

type JSONValue = dict[str, JSONValue] | list[JSONValue] | str | int | float | bool | None


class SRLError(RuntimeError):
    """The device returned a JSON-RPC error or an unusable response."""


class SRLCredentials(BaseModel):
    username: str
    password: SecretStr

    @classmethod
    def from_env_file(cls, path: Path) -> SRLCredentials:
        """Read SRL_USER / SRL_PASS from a .env file. Credentials come from .env only."""
        if not path.is_file():
            raise FileNotFoundError(f"{path} not found: cp .env.example .env and fill it in")
        values: dict[str, str] = {}
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip("'\"")
        missing = [k for k in ("SRL_USER", "SRL_PASS") if not values.get(k)]
        if missing:
            raise ValueError(f"{path} is missing {', '.join(missing)}")
        return cls(username=values["SRL_USER"], password=SecretStr(values["SRL_PASS"]))


class SRLTarget(BaseModel):
    device: str
    host: str
    scheme: Literal["http", "https"] = "https"
    port: int | None = None
    # Lab shortcut: Containerlab issues self-signed certs. Production: verify against the CA.
    verify_tls: bool = False

    @property
    def url(self) -> str:
        port = f":{self.port}" if self.port else ""
        return f"{self.scheme}://{self.host}{port}/jsonrpc"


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
    """Minimal JSON-RPC client for one SR Linux node."""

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
        self._next_id += 1
        body = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        resp = self._http.post(self.target.url, json=body)
        resp.raise_for_status()
        parsed = JsonRpcResponse.model_validate(resp.json())
        if parsed.error is not None:
            raise SRLError(f"{self.target.device}: {parsed.error.code} {parsed.error.message}")
        if parsed.result is None:
            raise SRLError(f"{self.target.device}: response has neither result nor error")
        return parsed.result

    def get(
        self,
        path: str = "/",
        datastore: Literal["running", "state", "candidate", "tools"] = "running",
    ) -> JSONValue:
        """Return the JSON tree at `path` from `datastore`."""
        result = self._call("get", {"commands": [{"path": path, "datastore": datastore}]})
        return result[0]
