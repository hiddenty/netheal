"""Remediation actions: pre-check, act, verify."""

from netheal.actions.base import Action, ActionResult, Plan, Target
from netheal.actions.drain import Drain, Undrain
from netheal.actions.notify import Notify
from netheal.actions.rollback import Rollback

ACTIONS: dict[str, Action] = {a.name: a for a in (Rollback(), Drain(), Notify())}

__all__ = ["ACTIONS", "Action", "ActionResult", "Plan", "Target", "Undrain"]
