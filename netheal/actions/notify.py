"""Notify action: record and forward, never touches a device."""

from __future__ import annotations

from netheal.actions.base import Action, Plan, Target


class Notify(Action):
    name = "notify"

    def plan(self, target: Target) -> Plan:
        d, p = target.device, target.peer
        return Plan(
            action=self.name,
            target=target,
            pre_check=["none: no device change"],
            act=[f"record BGP session {d} -> {p} down in the audit log"],
            verify=["audit line written"],
            undo=["none"],
        )
