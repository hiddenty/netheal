"""Links and BGP neighbours, read from SR Linux running config (never hard-coded).

A link end is an interface whose subinterface IPv4 prefix contains a BGP neighbour's
peer-address (eBGP over the /31 in the netpulse lab). Drains are netheal's own policies
(DRAIN_EXPORT / DRAIN_IMPORT) chained in front of a neighbour's export/import policies.
"""

from __future__ import annotations

import copy
import ipaddress
from collections.abc import Iterator, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

DRAIN_EXPORT = "netheal-drain"
DRAIN_IMPORT = "netheal-drain-import"
DRAIN_POLICIES = (DRAIN_EXPORT, DRAIN_IMPORT)
NETWORK_INSTANCE = "default"

type Config = Mapping[str, Any]


class LinkError(LookupError):
    """The config does not describe the link or neighbour asked for."""


class LinkEnd(BaseModel):
    """One side of a routed link, as seen from `device`."""

    model_config = ConfigDict(frozen=True)

    device: str
    interface: str
    local_address: str  # this side's IPv4 address on the link
    peer_address: str  # the BGP neighbour on the other side


class NeighborPolicies(BaseModel):
    """A neighbour's own export/import-policy leaves (None: inherited from its group)."""

    model_config = ConfigDict(frozen=True)

    peer_address: str
    export_policy: list[str] | None
    import_policy: list[str] | None
    group_export_policy: list[str]
    group_import_policy: list[str]

    @property
    def effective_export(self) -> list[str]:
        return self.export_policy if self.export_policy is not None else self.group_export_policy

    @property
    def effective_import(self) -> list[str]:
        return self.import_policy if self.import_policy is not None else self.group_import_policy

    @property
    def drained(self) -> bool:
        return DRAIN_EXPORT in self.effective_export or DRAIN_IMPORT in self.effective_import


# --- tree access (keys may carry a YANG module prefix) ---------------------------------


def _child(node: Any, name: str) -> Any:  # noqa: ANN401 - raw JSON tree
    if not isinstance(node, Mapping):
        return None
    for key, value in node.items():
        if key == name or key.rsplit(":", 1)[-1] == name:
            return value
    return None


def _entries(node: Any, name: str) -> list[dict[str, Any]]:  # noqa: ANN401
    value = _child(node, name)
    return [e for e in value if isinstance(e, dict)] if isinstance(value, list) else []


def _entry(node: Any, name: str, key: str, value: str) -> dict[str, Any] | None:  # noqa: ANN401
    return next((e for e in _entries(node, name) if str(e.get(key)) == value), None)


def bgp(config: Config) -> dict[str, Any]:
    ni = _entry(config, "network-instance", "name", NETWORK_INSTANCE)
    tree = _child(_child(ni, "protocols"), "bgp")
    if not isinstance(tree, dict):
        raise LinkError(f"no BGP in network-instance {NETWORK_INSTANCE}")
    return tree


def asn(config: Config) -> int:
    value = bgp(config).get("autonomous-system")
    if not isinstance(value, int):
        raise LinkError("BGP autonomous-system not set")
    return value


def _addresses(config: Config) -> Iterator[tuple[str, ipaddress.IPv4Interface]]:
    for intf in _entries(config, "interface"):
        for sub in _entries(intf, "subinterface"):
            for addr in _entries(_child(sub, "ipv4"), "address"):
                try:
                    yield str(intf.get("name")), ipaddress.IPv4Interface(addr.get("ip-prefix"))
                except (ValueError, TypeError):
                    continue


def loopback(config: Config, interface: str = "system0") -> str:
    for name, ip in _addresses(config):
        if name == interface:
            return str(ip.ip)
    raise LinkError(f"no IPv4 address on {interface}")


def links(device: str, config: Config) -> dict[str, LinkEnd]:
    """interface -> link end, for every interface with a BGP neighbour on its subnet."""
    peers = [str(n.get("peer-address")) for n in _entries(bgp(config), "neighbor")]
    out: dict[str, LinkEnd] = {}
    for name, ip in _addresses(config):
        for peer in peers:
            try:
                in_subnet = ipaddress.IPv4Address(peer) in ip.network
            except ValueError:
                continue
            if in_subnet and peer != str(ip.ip) and name not in out:
                out[name] = LinkEnd(
                    device=device, interface=name, local_address=str(ip.ip), peer_address=peer
                )
    return out


def link_key(peer_address: str) -> str | None:
    """The link a BGP neighbour address sits on, the same from both ends: its /31
    (IPv6: /127). netpulse's routed links are point-to-point /31s."""
    try:
        ip = ipaddress.ip_address(peer_address)
    except ValueError:
        return None
    return str(ipaddress.ip_interface(f"{ip}/{31 if ip.version == 4 else 127}").network)


def owner(address: str, configs: Mapping[str, Config]) -> tuple[str, str] | None:
    """(device, interface) that owns `address`, among `configs`."""
    for device, config in configs.items():
        for name, ip in _addresses(config):
            if str(ip.ip) == address:
                return device, name
    return None


def neighbor_policies(config: Config, peer_address: str) -> NeighborPolicies:
    tree = bgp(config)
    nb = _entry(tree, "neighbor", "peer-address", peer_address)
    if nb is None:
        raise LinkError(f"no BGP neighbor {peer_address}")
    group = _entry(tree, "group", "group-name", str(nb.get("peer-group"))) or {}

    def leaf(node: Mapping[str, Any], name: str) -> list[str] | None:
        value = _child(node, name)
        return [str(v) for v in value] if isinstance(value, list) else None

    return NeighborPolicies(
        peer_address=peer_address,
        export_policy=leaf(nb, "export-policy"),
        import_policy=leaf(nb, "import-policy"),
        group_export_policy=leaf(group, "export-policy") or [],
        group_import_policy=leaf(group, "import-policy") or [],
    )


def policy_names(config: Config) -> set[str]:
    return {str(p.get("name")) for p in _entries(_child(config, "routing-policy"), "policy")}


def all_neighbor_policies(config: Config) -> list[NeighborPolicies]:
    return [
        neighbor_policies(config, str(nb.get("peer-address")))
        for nb in _entries(bgp(config), "neighbor")
    ]


def drained_neighbors(config: Config) -> list[str]:
    return [p.peer_address for p in all_neighbor_policies(config) if p.drained]


def mask_drains(good: Config, running: Config) -> tuple[dict[str, Any], dict[str, Any]]:
    """Copies of both trees without netheal's drain config, for drift comparison.

    A drain is intended: it must not count as drift, or ConfigDrift would roll it back.
    Removed from both sides: the netheal-drain* policies, and the export/import-policy
    leaves of every neighbour that is drained in `running`. Anything else still diffs.
    """
    g, r = copy.deepcopy(dict(good)), copy.deepcopy(dict(running))
    try:
        drained = drained_neighbors(r)
    except LinkError:
        return g, r
    for tree in (g, r):
        rp = _child(tree, "routing-policy")
        policies = _child(rp, "policy")
        if isinstance(policies, list):
            policies[:] = [p for p in policies if p.get("name") not in DRAIN_POLICIES]
        try:
            neighbors = _entries(bgp(tree), "neighbor")
        except LinkError:
            continue
        for nb in neighbors:
            if str(nb.get("peer-address")) in drained:
                for key in list(nb):
                    if key.rsplit(":", 1)[-1] in ("export-policy", "import-policy"):
                        del nb[key]
    return g, r
