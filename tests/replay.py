"""Payload replay: start the receiver, post every recorded payload, check the audit.

    python -m tests.replay

Starts the real app (uvicorn on 127.0.0.1, NETHEAL_DRY_RUN=true) with every device wired
to an in-process FakeSRL, posts each file in tests/payloads/ over HTTP with the bearer
token, then checks one audit line per payload with the expected decision and runbook, and
that no request reached a device. A payload with no entry in EXPECTED fails the run.
Exit code 0 when everything matches. CI runs this; tests/test_replay.py runs it too.
"""

from __future__ import annotations

import json
import logging
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from pydantic import BaseModel, SecretStr

from netheal.actions.base import ActionContext
from netheal.app import Settings, create_app
from netheal.drivers.srl import Inventory, SRLCredentials
from tests.fake_srl import FakeSRL

ROOT = Path(__file__).resolve().parent.parent
PAYLOADS = ROOT / "tests" / "payloads"
TOKEN = "replay-token"


class Expect(BaseModel):
    decision: str
    runbook: str | None
    device: str
    reason: str | None = None


EXPECTED: dict[str, Expect] = {
    "config_drift_firing": Expect(decision="dry_run", runbook="rollback", device="srl1"),
    "config_drift_resolved": Expect(
        decision="ignored", runbook=None, device="srl1", reason="resolved"
    ),
    "link_flapping_firing": Expect(decision="dry_run", runbook="drain", device="srl2"),
    "link_flapping_resolved": Expect(
        decision="ignored", runbook=None, device="srl2", reason="resolved"
    ),
    "bgp_session_down_firing": Expect(decision="dry_run", runbook="notify", device="srl1"),
    "bgp_session_down_resolved": Expect(
        decision="ignored", runbook=None, device="srl1", reason="resolved"
    ),
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _audit(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def main() -> int:
    names = sorted(p.stem for p in PAYLOADS.glob("*.json"))
    problems = [f"{n}: no expected decision in tests/replay.py" for n in names if n not in EXPECTED]
    missing = sorted(EXPECTED.keys() - set(names))
    problems += [f"{n}: expected, but tests/payloads/{n}.json is missing" for n in missing]

    inventory = Inventory.load(ROOT / "inventory.yml")
    fakes = {device: FakeSRL(device=device) for device in inventory.devices}
    ctx = ActionContext(
        inventory=inventory,
        creds=SRLCredentials(username="admin", password=SecretStr("NokiaSrl1!")),
        transport_for=lambda device: fakes[device].transport,
    )

    with tempfile.TemporaryDirectory() as tmp:
        audit_path = Path(tmp) / "actions.jsonl"
        env = {
            "NETHEAL_TOKEN": TOKEN,
            "NETHEAL_DRY_RUN": "true",
            "NETHEAL_AUDIT_PATH": str(audit_path),
            "NETHEAL_RUNBOOKS": str(ROOT / "runbooks.yml"),
            "NETHEAL_INVENTORY": str(ROOT / "inventory.yml"),
        }
        settings = Settings.from_env(env)
        port = _free_port()
        app = create_app(settings, ctx)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with httpx.Client(base_url=base, timeout=5) as client:
                deadline = time.monotonic() + 10
                while not server.started:
                    if time.monotonic() > deadline:
                        print("receiver did not start", file=sys.stderr)
                        return 1
                    time.sleep(0.05)
                assert client.get("/healthz").json()["dry_run"] is True
                posted = [n for n in names if n in EXPECTED]
                for name in posted:
                    r = client.post(
                        "/alerts",
                        content=(PAYLOADS / f"{name}.json").read_bytes(),
                        headers={
                            "Authorization": f"Bearer {TOKEN}",
                            "Content-Type": "application/json",
                        },
                    )
                    if r.status_code != 202:
                        problems.append(f"{name}: HTTP {r.status_code} {r.text[:200]}")
                    # Background task writes the line after the 202; wait for it.
                    want = posted.index(name) + 1
                    deadline = time.monotonic() + 10
                    while len(_audit(audit_path)) < want and time.monotonic() < deadline:
                        time.sleep(0.05)
        finally:
            server.should_exit = True
            thread.join(timeout=10)

        lines = _audit(audit_path)

    if len(lines) != len(posted):
        problems.append(f"{len(lines)} audit lines for {len(posted)} payloads")
    print(f"{'':5}{'payload':26} {'decision':9} {'runbook':9} {'device':7} reason")
    for name, line in zip(posted, lines, strict=False):
        exp = EXPECTED[name]
        got = (line.get("decision"), line.get("runbook"), line.get("device"))
        ok = got == (exp.decision, exp.runbook, exp.device) and (
            exp.reason is None or line.get("reason") == exp.reason
        )
        if line.get("dry_run") is not True:
            ok = False
        mark = "ok  " if ok else "FAIL"
        print(f"{mark} {name:26} {got[0]!s:9} {got[1]!s:9} {got[2]!s:7} {line.get('reason')}")
        if not ok:
            problems.append(f"{name}: got {got}, reason {line.get('reason')!r}; expected {exp}")
    touched = {d: len(f.requests) for d, f in fakes.items() if f.requests}
    if touched:
        problems.append(f"dry run reached devices: {touched}")

    for p in problems:
        print(f"FAIL {p}", file=sys.stderr)
    print(f"{len(posted)} payloads replayed, {len(problems)} problems, device requests: {touched}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
