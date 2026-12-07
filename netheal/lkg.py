"""Last known good configs in netdrift: backups/<device>.json at tag lkg/<device>.

The repo is $NETDRIFT_REPO (default ../netdrift). Reads never touch the working tree:
the config comes from the tagged commit, so an uncommitted edit cannot become "good".
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from git import Actor, BadName, Repo
from git.exc import GitCommandError, InvalidGitRepositoryError, NoSuchPathError
from pydantic import BaseModel, ConfigDict

DEFAULT_REPO = Path("../netdrift")

# One writer at a time inside a process (bless from the CLI and the API share it).
_write_lock = threading.Lock()


class LKGError(RuntimeError):
    """No usable last known good config for a device."""


class BlessResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    device: str
    commit: str
    committed: bool  # False: running config equals what was already in netdrift
    tagged: bool  # False: tag existed and keep_existing was set


def tag_name(device: str) -> str:
    return f"lkg/{device}"


def backup_path(device: str) -> str:
    return f"backups/{device}.json"


def repo_path() -> Path:
    return Path(os.environ.get("NETDRIFT_REPO") or DEFAULT_REPO)


def open_repo(path: Path | None = None) -> Repo:
    path = path or repo_path()
    try:
        return Repo(path)
    except (InvalidGitRepositoryError, NoSuchPathError) as exc:
        raise LKGError(f"{path} is not a git repo (set NETDRIFT_REPO)") from exc


def lkg_commit(device: str, repo: Repo | None = None) -> str:
    """Full sha of the commit tagged lkg/<device>."""
    repo = repo or open_repo()
    try:
        return repo.commit(tag_name(device)).hexsha
    except (BadName, ValueError, GitCommandError) as exc:
        raise LKGError(f"no tag {tag_name(device)} in {repo.working_dir}: run make bless") from exc


def lkg_config(device: str, repo: Repo | None = None) -> dict[str, Any]:
    """backups/<device>.json as it is in the commit tagged lkg/<device>."""
    repo = repo or open_repo()
    sha = lkg_commit(device, repo)
    try:
        blob = repo.commit(sha).tree / backup_path(device)
    except KeyError as exc:
        raise LKGError(f"{backup_path(device)} missing at {tag_name(device)} ({sha[:8]})") from exc
    data = json.loads(blob.data_stream.read())
    if not isinstance(data, dict):
        raise LKGError(f"{backup_path(device)} at {tag_name(device)} is not a JSON object")
    return data


def _actor() -> Actor:
    return Actor(
        os.environ.get("NETHEAL_GIT_NAME", "netheal"),
        os.environ.get("NETHEAL_GIT_EMAIL", "netheal@localhost"),
    )


def bless(
    device: str, config: dict[str, Any], repo: Repo | None = None, keep_existing: bool = False
) -> BlessResult:
    """Write `config` to backups/<device>.json, commit "bless: <device>", move lkg/<device>.

    keep_existing: leave an existing tag where it is (first-time seeding).
    """
    repo = repo or open_repo()
    rel = backup_path(device)
    tag = tag_name(device)
    with _write_lock:
        if keep_existing and tag in repo.tags:
            return BlessResult(
                device=device, commit=lkg_commit(device, repo), committed=False, tagged=False
            )
        out = Path(repo.working_tree_dir or ".") / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        repo.index.add([rel])
        changed = not repo.head.is_valid() or bool(repo.index.diff(repo.head.commit, paths=[rel]))
        actor = _actor()
        if changed:
            repo.index.commit(f"bless: {device}", author=actor, committer=actor)
        env = {"GIT_COMMITTER_NAME": actor.name or "", "GIT_COMMITTER_EMAIL": actor.email or ""}
        with repo.git.custom_environment(**env):
            repo.create_tag(
                tag, ref=repo.head.commit, message=f"last known good: {device}", force=True
            )
        return BlessResult(
            device=device, commit=repo.head.commit.hexsha, committed=changed, tagged=True
        )
