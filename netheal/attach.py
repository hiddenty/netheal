"""Merge netheal's rules, scrape jobs, Alertmanager route and Grafana dashboard into netpulse,
or take them out.

  python -m netheal.attach attach|detach --netpulse DIR --src DIR     (token: $NETHEAL_TOKEN)

Run by scripts/attach.sh (`make attach` / `make detach`), which also validates and reloads.
Edits are text inserts between "# >>> netheal" / "# <<< netheal" marker lines, so netpulse's
comments survive and detach restores each file byte for byte. Attach is idempotent: it
strips old blocks first. Every changed netpulse file is printed as a unified diff.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, DirectoryPath, Field, SecretStr, model_validator

MARK_BEGIN = "# >>> netheal: added by `make attach` (netheal repo); `make detach` removes it"
MARK_END = "# <<< netheal"
RECEIVER = "netheal"

PROM_YML = Path("prometheus/prometheus.yml")
RULES_DST = Path("prometheus/rules/netheal.rules.yml")
AM_YML = Path("alertmanager/alertmanager.yml")
TOKEN_DST = Path("alertmanager/netheal.token")
GIT_EXCLUDE = Path(".git/info/exclude")
# netpulse's Grafana provider loads every JSON file in grafana/dashboards/ (30 s refresh).
DASHBOARD_DST = Path("grafana/dashboards/netheal.json")

RULES_SRC = Path("prometheus/netheal.rules.yml")
SCRAPE_SRC = Path("prometheus/netheal-scrape.yml")
ROUTE_SRC = Path("alertmanager/netheal-route.yml")
DASHBOARD_SRC = Path("grafana/dashboards/netheal.json")


class AttachError(RuntimeError):
    pass


# --- inputs ---------------------------------------------------------------------------


class Paths(BaseModel):
    model_config = ConfigDict(frozen=True)

    netpulse: DirectoryPath
    src: DirectoryPath


class ScrapeJob(BaseModel):
    model_config = ConfigDict(extra="allow")

    job_name: str = Field(min_length=1)


class RouteFragment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: dict[str, Any]
    receiver: dict[str, Any]

    @model_validator(mode="after")
    def _consistent(self) -> RouteFragment:
        if self.receiver.get("name") != RECEIVER or self.route.get("receiver") != RECEIVER:
            raise ValueError(f"route.receiver and receiver.name must both be {RECEIVER!r}")
        if self.route.get("continue") is not True:
            raise ValueError("the netheal route needs continue: true")
        return self


def load_yaml(path: Path) -> Any:  # noqa: ANN401 - raw YAML, validated by the caller
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise AttachError(f"cannot read {path}: {exc}") from exc


# --- text helpers ---------------------------------------------------------------------


def strip_blocks(text: str) -> str:
    """Remove every marker block (marker lines included)."""
    out: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        s = line.strip()
        if s.startswith("# >>> netheal"):
            inside = True
            continue
        if inside and s == MARK_END:
            inside = False
            continue
        if not inside:
            out.append(line)
    if inside:
        raise AttachError("unterminated '# >>> netheal' block: fix the file by hand")
    return "".join(out)


def _block(body: list[str], indent: int, note: str | None = None) -> list[str]:
    pad = " " * indent
    lines = [pad + MARK_BEGIN]
    if note:
        lines += [f"{pad}# {n}" for n in note.splitlines()]
    return [*lines, *(pad + b if b else b for b in body), pad + MARK_END]


def _dump(obj: Any) -> list[str]:  # noqa: ANN401 - any YAML-able value
    return yaml.safe_dump(obj, sort_keys=False, default_flow_style=False, width=1000).splitlines()


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _top_key(lines: list[str], key: str) -> int:
    pat = re.compile(rf"^{re.escape(key)}:\s*(#.*)?$")
    hits = [i for i, ln in enumerate(lines) if pat.match(ln)]
    if len(hits) != 1:
        raise AttachError(f"expected one top-level '{key}:' line, found {len(hits)}")
    return hits[0]


def _block_end(lines: list[str], start: int, parent_indent: int) -> int:
    """Index after the last content line nested deeper than parent_indent, from start+1."""
    end = start + 1
    for i in range(start + 1, len(lines)):
        if _is_content(lines[i]):
            if _indent(lines[i]) <= parent_indent:
                break
            end = i + 1
    return end


def _item_indent(lines: list[str], start: int, end: int, default: int) -> int:
    for i in range(start + 1, end):
        if lines[i].lstrip().startswith("- "):
            return _indent(lines[i])
    return default


def _join(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


# --- merges ---------------------------------------------------------------------------


def attach_prometheus(text: str, jobs: list[ScrapeJob]) -> str:
    base = strip_blocks(text)
    data = yaml.safe_load(base) or {}
    existing = {j.get("job_name") for j in data.get("scrape_configs") or []}
    clash = existing & {j.job_name for j in jobs}
    if clash:
        raise AttachError(f"netpulse already has scrape jobs {sorted(clash)}")
    lines = base.splitlines()
    i = _top_key(lines, "scrape_configs")
    if any(_is_content(ln) and _indent(ln) == 0 for ln in lines[i + 1 :]):
        raise AttachError("scrape_configs is not the last top-level key in prometheus.yml")
    end = _block_end(lines, i, 0)
    indent = _item_indent(lines, i, end, 2)
    body = _dump([j.model_dump() for j in jobs])
    return _join(lines[:end] + _block(body, indent) + lines[end:])


def attach_alertmanager(text: str, frag: RouteFragment) -> str:
    base = strip_blocks(text)
    data = yaml.safe_load(base) or {}
    root = data.get("route") or {}
    root_receiver = root.get("receiver")
    if not root_receiver:
        raise AttachError("alertmanager.yml has no route.receiver")
    if any(r.get("name") == RECEIVER for r in data.get("receivers") or []):
        raise AttachError(f"alertmanager.yml already has a receiver named {RECEIVER!r}")

    lines = base.splitlines()
    i_route = _top_key(lines, "route")
    route_end = _block_end(lines, i_route, 0)
    child = next((_indent(ln) for ln in lines[i_route + 1 : route_end] if _is_content(ln)), 2)
    routes_pat = re.compile(rf"^ {{{child}}}routes:\s*(#.*)?$")
    i_routes = next((i for i in range(i_route + 1, route_end) if routes_pat.match(lines[i])), None)
    fallback_note = (
        f"Catch-all to netpulse's root receiver ({root_receiver}). A child route match stops\n"
        "Alertmanager handing the alert to the parent receiver, even with continue: true."
    )
    if i_routes is not None:
        routes_end = _block_end(lines, i_routes, child)
        item = _item_indent(lines, i_routes, routes_end, child + 2)
        first = _block(_dump([frag.route]), item)
        last = _block(_dump([{"receiver": root_receiver}]), item, fallback_note)
        lines = (
            lines[: i_routes + 1]
            + first
            + lines[i_routes + 1 : routes_end]
            + last
            + lines[routes_end:]
        )
    else:
        pad = " " * child
        body = [f"{pad}routes:"]
        body += [pad + "  " + ln for ln in _dump([frag.route, {"receiver": root_receiver}])]
        lines = lines[:route_end] + _block(body, 0, fallback_note) + lines[route_end:]

    i_recv = _top_key(lines, "receivers")
    recv_end = _block_end(lines, i_recv, 0)
    item = _item_indent(lines, i_recv, recv_end, 2)
    lines = lines[: i_recv + 1] + _block(_dump([frag.receiver]), item) + lines[i_recv + 1 :]
    merged = _join(lines)

    check = yaml.safe_load(merged)
    routes = check["route"]["routes"]
    if routes[0].get("receiver") != RECEIVER or routes[-1] != {"receiver": root_receiver}:
        raise AttachError("merge check failed: netheal route not first or catch-all not last")
    if not any(r.get("name") == RECEIVER for r in check["receivers"]):
        raise AttachError("merge check failed: netheal receiver missing")
    return merged


def attach_exclude(text: str) -> str:
    base = strip_blocks(text)
    body = _block([f"/{TOKEN_DST.as_posix()}"], 0, "bearer token for the netheal webhook")
    return base + ("" if not base or base.endswith("\n") else "\n") + _join(body)


# --- file I/O -------------------------------------------------------------------------


class Change(BaseModel):
    path: Path  # relative to netpulse
    before: str | None  # None: file did not exist
    after: str | None  # None: file is removed
    secret: bool = False


def _write(path: Path, content: str, mode: int | None = None) -> None:
    """Atomic replace (new inode: netpulse bind-mounts the folders, not the files)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        if path.exists():
            shutil.copymode(path, tmp)
        os.chmod(tmp, mode if mode is not None else (os.stat(tmp).st_mode | 0o644) & 0o777)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def plan_attach(paths: Paths, token: str) -> list[Change]:
    np, src = paths.netpulse, paths.src
    jobs = [ScrapeJob.model_validate(j) for j in load_yaml(src / SCRAPE_SRC) or []]
    if not jobs:
        raise AttachError(f"{SCRAPE_SRC} has no scrape jobs")
    frag = RouteFragment.model_validate(load_yaml(src / ROUTE_SRC))
    rules = (src / RULES_SRC).read_text(encoding="utf-8")
    load_yaml(src / RULES_SRC)  # parses
    dashboard = (src / DASHBOARD_SRC).read_text(encoding="utf-8")
    try:
        if json.loads(dashboard).get("uid") != "netheal":
            raise AttachError(f"{DASHBOARD_SRC}: uid must be 'netheal'")
    except ValueError as exc:
        raise AttachError(f"{DASHBOARD_SRC} is not valid JSON: {exc}") from exc

    prom, am = _read(np / PROM_YML), _read(np / AM_YML)
    if prom is None or am is None:
        raise AttachError(f"{np} has no {PROM_YML} or {AM_YML}: is NETPULSE_REPO right?")
    changes = [
        Change(path=PROM_YML, before=prom, after=attach_prometheus(prom, jobs)),
        Change(path=RULES_DST, before=_read(np / RULES_DST), after=rules),
        Change(path=DASHBOARD_DST, before=_read(np / DASHBOARD_DST), after=dashboard),
        Change(path=AM_YML, before=am, after=attach_alertmanager(am, frag)),
        Change(path=TOKEN_DST, before=_read(np / TOKEN_DST), after=token, secret=True),
    ]
    if (np / ".git").is_dir():
        excl = _read(np / GIT_EXCLUDE) or ""
        changes.append(Change(path=GIT_EXCLUDE, before=excl, after=attach_exclude(excl)))
    return changes


def plan_detach(paths: Paths) -> list[Change]:
    np = paths.netpulse
    changes: list[Change] = []
    for rel in (PROM_YML, AM_YML, GIT_EXCLUDE):
        text = _read(np / rel)
        if text is not None:
            changes.append(Change(path=rel, before=text, after=strip_blocks(text)))
    for rel, secret in ((RULES_DST, False), (DASHBOARD_DST, False), (TOKEN_DST, True)):
        text = _read(np / rel)
        if text is not None:
            changes.append(Change(path=rel, before=text, after=None, secret=secret))
    return changes


def apply(paths: Paths, changes: Sequence[Change]) -> int:
    """Write changes, print a diff of each. Returns the number of files changed."""
    n = 0
    for c in changes:
        if c.before == c.after:
            continue
        n += 1
        target = paths.netpulse / c.path
        if c.after is None:
            target.unlink()
        else:
            # LAB SHORTCUT: the token is world-readable (Alertmanager runs as nobody and
            # reads it through a bind mount). Production: a secret mount owned by its user.
            _write(target, c.after, 0o644 if c.secret else None)
        _print_diff(c)
    return n


def _print_diff(c: Change) -> None:
    rel = c.path.as_posix()
    if c.secret:
        what = "new file" if c.before is None else "removed" if c.after is None else "changed"
        print(f"--- {rel}: {what} (bearer token, mode 0644, git-excluded; content not shown)")
        return
    a = (c.before or "").splitlines(keepends=True)
    b = (c.after or "").splitlines(keepends=True)
    fromfile = f"a/{rel}" if c.before is not None else "/dev/null"
    tofile = f"b/{rel}" if c.after is not None else "/dev/null"
    sys.stdout.writelines(difflib.unified_diff(a, b, fromfile, tofile, n=2))


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m netheal.attach", description=__doc__)
    p.add_argument("mode", choices=["attach", "detach"])
    p.add_argument("--netpulse", type=Path, required=True)
    p.add_argument("--src", type=Path, default=Path("."))
    args = p.parse_args(argv)
    try:
        paths = Paths(netpulse=args.netpulse, src=args.src)
        if args.mode == "attach":
            token = SecretStr(os.environ.get("NETHEAL_TOKEN", "").strip())
            if not token.get_secret_value():
                raise AttachError("NETHEAL_TOKEN is empty")
            changes = plan_attach(paths, token.get_secret_value())
        else:
            changes = plan_detach(paths)
        n = apply(paths, changes)
    except (AttachError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{args.mode}: {n} netpulse file(s) changed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
