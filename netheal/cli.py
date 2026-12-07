"""netheal CLI.

  netheal get DEVICE [PATH] [--datastore running|state]
  netheal diff DEVICE                     running config vs lkg/<device>: changed paths
  netheal undrain DEVICE IFACE            restore a drained link (via the receiver: guard + audit)
  netheal pause | resume                  stop every action | lift the pause, close the circuit
  netheal bless DEVICE... | --all [--keep-existing]
                                          running config -> netdrift, commit, move lkg/<device>

Devices come from inventory.yml; credentials from .env (SRL_USER / SRL_PASS);
netdrift from $NETDRIFT_REPO. undrain, pause and resume go through the receiver
(NETHEAL_TOKEN, NETHEAL_URL).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from netheal.drivers.srl import (
    DEFAULT_ENV_FILE,
    DEFAULT_INVENTORY,
    Inventory,
    SRLCredentials,
    SRLError,
    connect,
    diff,
)
from netheal.links import drained_neighbors, mask_drains
from netheal.lkg import LKGError, bless, lkg_commit, lkg_config, open_repo


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="netheal", description="netheal operator CLI")
    p.add_argument("--inventory", type=Path, default=DEFAULT_INVENTORY)
    p.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    sub = p.add_subparsers(dest="command", required=True)

    get = sub.add_parser("get", help="print a device's config or state as JSON")
    get.add_argument("device")
    get.add_argument("path", nargs="?", default="/")
    get.add_argument("--datastore", choices=["running", "state"], default="running")

    d = sub.add_parser("diff", help="config paths where running differs from lkg/<device>")
    d.add_argument("device")

    b = sub.add_parser("bless", help="make the running config the new lkg/<device>")
    b.add_argument("devices", nargs="*")
    b.add_argument("--all", action="store_true", help="every device in the inventory")
    b.add_argument(
        "--keep-existing", action="store_true", help="skip devices that already have a tag"
    )
    u = sub.add_parser("undrain", help="restore a drained link's BGP policies (audited)")
    u.add_argument("device")
    u.add_argument("interface")
    u.add_argument("--url", default=os.environ.get("NETHEAL_URL", "http://127.0.0.1:9700"))
    for name, text in (
        ("pause", "refuse every action until resume (the receiver's POST /pause)"),
        ("resume", "lift the pause, close the circuit breaker, refill the rate limit"),
    ):
        g = sub.add_parser(name, help=text)
        g.add_argument("--url", default=os.environ.get("NETHEAL_URL", "http://127.0.0.1:9700"))
    return p


def _cmd_get(args: argparse.Namespace, inventory: Inventory) -> int:
    with connect(args.device, inventory, SRLCredentials.load(args.env_file)) as client:
        tree = client.get(args.path, args.datastore)
    print(json.dumps(tree, indent=2))
    return 0


def _cmd_diff(args: argparse.Namespace, inventory: Inventory) -> int:
    inventory.target(args.device)  # unknown device: fail before touching git
    with open_repo() as repo:
        sha = lkg_commit(args.device, repo)
        good = lkg_config(args.device, repo)
    with connect(args.device, inventory, SRLCredentials.load(args.env_file)) as client:
        running = client.running_config()
    good_m, running_m = mask_drains(good, running)
    paths = diff(good_m, running_m)
    print(f"{args.device}: running vs lkg/{args.device} ({sha[:8]}): {len(paths)} changed")
    for path in paths:
        print(f"  {path}")
    drained = drained_neighbors(running)
    if drained:
        print(f"  (netheal drain active toward {', '.join(drained)}: its policies are not drift)")
    return 0


def _receiver(url: str, path: str, body: dict[str, str] | None = None) -> dict[str, Any] | int:
    """POST to the receiver (it owns the guard and the audit log): JSON, or an exit code."""
    token = os.environ.get("NETHEAL_TOKEN", "")
    if not token:
        print("error: NETHEAL_TOKEN not set (run inside the netheal container)", file=sys.stderr)
        return 2
    try:
        resp = httpx.post(
            f"{url.rstrip('/')}{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=120.0,
        )
    except httpx.HTTPError as exc:
        print(f"error: receiver at {url} unreachable: {exc}", file=sys.stderr)
        return 1
    if resp.status_code != httpx.codes.OK:
        print(f"error: receiver answered HTTP {resp.status_code}: {resp.text}", file=sys.stderr)
        return 1
    data = resp.json()
    return data if isinstance(data, dict) else 1


def _cmd_pause_resume(args: argparse.Namespace, _inventory: Inventory) -> int:
    got = _receiver(args.url, f"/{args.command}")
    if isinstance(got, int):
        return got
    state = ", ".join(f"{k}={str(v).lower()}" for k, v in got.items())
    print(f"{args.command}d: {state}")
    if args.command == "resume" and got.get("paused"):
        print("  still paused: a PAUSE file exists in the repo root; remove it", file=sys.stderr)
    return 0


def _cmd_undrain(args: argparse.Namespace, inventory: Inventory) -> int:
    """Ask the receiver to undrain: it owns the guard (pause, circuit) and the audit log."""
    inventory.target(args.device)
    got = _receiver(args.url, "/undrain", {"device": args.device, "interface": args.interface})
    if isinstance(got, int):
        return got
    rec = got
    print(f"{args.device} {args.interface}: {rec['decision']} ({rec['reason']})")
    for item in (rec.get("facts") or {}).get("restored", []):
        print(f"  restored {item['device']} -> {item['peer']} (saved policies from {item['from']})")
    return 0 if rec["decision"] in ("success", "ignored") else 1


def _cmd_bless(args: argparse.Namespace, inventory: Inventory) -> int:
    devices = sorted(inventory.devices) if args.all else args.devices
    if not devices:
        print("error: name devices or use --all", file=sys.stderr)
        return 2
    for device in devices:
        inventory.target(device)
    creds = SRLCredentials.load(args.env_file)
    failures = 0
    with open_repo() as repo:
        for device in devices:
            try:
                with connect(device, inventory, creds) as client:
                    config = client.running_config()
                r = bless(device, config, repo, keep_existing=args.keep_existing)
            except (SRLError, LKGError) as exc:  # report every device, then fail
                failures += 1
                print(f"{device}: FAILED {exc}", file=sys.stderr)
                continue
            what = "committed" if r.committed else "unchanged"
            tag = f"lkg/{device} -> {r.commit[:8]}" if r.tagged else "tag kept (--keep-existing)"
            print(f"{device}: {what}, {tag}")
    return 1 if failures else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    commands = {
        "get": _cmd_get,
        "diff": _cmd_diff,
        "bless": _cmd_bless,
        "undrain": _cmd_undrain,
        "pause": _cmd_pause_resume,
        "resume": _cmd_pause_resume,
    }
    try:
        return commands[args.command](args, Inventory.load(args.inventory))
    except (SRLError, LKGError, KeyError, FileNotFoundError, ValueError) as exc:
        msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        print(f"error: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
