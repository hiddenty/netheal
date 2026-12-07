from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from netheal.app import Settings, create_app

ROOT = Path(__file__).resolve().parent.parent
PAYLOADS = ROOT / "tests" / "payloads"
TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def load_payload(name: str) -> dict[str, Any]:
    return json.loads((PAYLOADS / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def audit_path(tmp_path: Path) -> Path:
    return tmp_path / "audit" / "actions.jsonl"


@pytest.fixture
def make_client(audit_path: Path) -> Callable[..., TestClient]:
    def _make(dry_run: bool = True, runbooks: Path | None = None) -> TestClient:
        settings = Settings(
            token=TOKEN,
            dry_run=dry_run,
            audit_path=audit_path,
            runbooks_path=runbooks or ROOT / "runbooks.yml",
        )
        return TestClient(create_app(settings))

    return _make


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


@pytest.fixture
def audit_lines(audit_path: Path) -> Callable[[], list[dict[str, Any]]]:
    def _read() -> list[dict[str, Any]]:
        if not audit_path.exists():
            return []
        return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]

    return _read


def post(client: TestClient, payload: dict[str, Any]) -> int:
    return client.post("/alerts", json=payload, headers=AUTH).status_code


def with_labels(payload: dict[str, Any], **changes: str | None) -> dict[str, Any]:
    """Copy of a single-alert payload with labels changed (None removes a label)."""
    p = copy.deepcopy(payload)
    labels = p["alerts"][0]["labels"]
    for key, value in changes.items():
        if value is None:
            labels.pop(key, None)
        else:
            labels[key] = value
    return p


@pytest.fixture
def netdrift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Empty netdrift repo, pointed to by NETDRIFT_REPO."""
    from git import Repo

    path = tmp_path / "netdrift"
    Repo.init(path, initial_branch="main")
    monkeypatch.setenv("NETDRIFT_REPO", str(path))
    return path
