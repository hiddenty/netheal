"""Seed netdrift: pull each SR Linux node's running config into backups/<device>.json,
commit it, and tag lkg/<device>.

Run from the netheal repo root:  make seed   (or: python3 -m scripts.seed_netdrift --help)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from git import Repo
from pydantic import BaseModel

from netheal.drivers.srl import SRLClient, SRLCredentials, SRLTarget

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_NODES = ["srl1", "srl2", "srl3"]  # see docs/netpulse-integration.md


class SeedResult(BaseModel):
    device: str
    committed: bool
    tagged: bool
    commit: str


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--repo",
        type=Path,
        default=Path(os.environ.get("NETDRIFT_REPO", ROOT.parent / "netdrift")),
        help="netdrift repo (default: $NETDRIFT_REPO or ../netdrift)",
    )
    p.add_argument("--lab", default="netpulse", help="Containerlab lab name (default: netpulse)")
    p.add_argument("--nodes", nargs="+", default=DEFAULT_NODES, help="SR Linux node names")
    p.add_argument(
        "--host-template",
        default="clab-{lab}-{node}",
        help="how to reach a node (default: clab-{lab}-{node}, Containerlab's /etc/hosts name)",
    )
    p.add_argument("--scheme", choices=["http", "https"], default="https")
    p.add_argument("--env-file", type=Path, default=ROOT / ".env")
    p.add_argument("--force", action="store_true", help="move an existing lkg/<device> tag")
    return p.parse_args(argv)


def seed_device(repo: Repo, client: SRLClient, force: bool) -> SeedResult:
    device = client.target.device
    config = client.get("/", "running")
    rel = Path("backups") / f"{device}.json"
    out = Path(repo.working_tree_dir or ".") / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    repo.index.add([rel.as_posix()])
    has_head = repo.head.is_valid()
    changed = not has_head or bool(repo.index.diff(repo.head.commit))
    if changed:
        repo.index.commit(f"backup({device}): seed running config")

    tag = f"lkg/{device}"
    exists = tag in repo.tags
    tagged = False
    if not exists or force:
        repo.create_tag(tag, ref=repo.head.commit, message=f"last known good: {device}", force=True)
        tagged = True
    return SeedResult(
        device=device, committed=changed, tagged=tagged, commit=repo.head.commit.hexsha[:8]
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_path: Path = args.repo.resolve()
    if not (repo_path / ".git").is_dir():
        print(f"error: {repo_path} is not a git repo (set NETDRIFT_REPO)", file=sys.stderr)
        return 2
    creds = SRLCredentials.from_env_file(args.env_file)
    repo = Repo(repo_path)
    failures = 0
    for node in args.nodes:
        target = SRLTarget(
            device=node,
            host=args.host_template.format(lab=args.lab, node=node),
            scheme=args.scheme,
        )
        try:
            with SRLClient(target, creds) as client:
                r = seed_device(repo, client, args.force)
        except Exception as exc:  # report every node, then fail
            failures += 1
            print(f"{node}: FAILED {exc}", file=sys.stderr)
            continue
        tag_note = "tagged" if r.tagged else "tag exists (use --force to move)"
        commit_note = "committed" if r.committed else "unchanged"
        print(f"{r.device}: {commit_note} {r.commit}, lkg/{r.device} {tag_note}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
