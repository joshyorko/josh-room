"""Version 1 mission/action/observation admission and resource accounting."""
import hashlib
import json
import re
import time
from collections import Counter


class BudgetExceeded(RuntimeError):
    pass


def recovery_receipt_notice(contributes):
    """Return the receipt notice and button when the palette has no operation command."""
    command = "joshRoom.showOperation"
    if not any(item["command"] == command for item in contributes["commands"]):
        return "Catalog saved with", "Copy recovery receipt"
    palette = contributes.get("menus", {}).get("commandPalette", [])
    if any(item.get("command") == command and item.get("when") == "false" for item in palette):
        return "Recovery point saved.", "Copy Recovery Receipt"
    return None


def child_editor_uri(child, port):
    """Match only the verified fixture in this mission's code-server."""
    if child not in ("/pilot/cold/parent/a", "/pilot/cold/parent/projects/a"):
        raise ValueError("Unexpected child editor")
    return re.compile(rf"^(?:file://|vscode-remote://127\.0\.0\.1(?::|%3[Aa]){int(port)}){child}/README\.md$")


DRAFT_MARKERS = {
    "original": "Synthetic project a",
    "catalog": "Synthetic Catalog parent",
    "durable": "Room draft durability control",
    "rejected": "Room draft rejection control",
}
DRAFT_OUTCOMES = {
    "committed": "Encrypted draft saved to Room storage",
    "stale": "Another writer changed this Room edit object",
    "rejected": "Room storage could not confirm the encrypted write",
}
PRODUCT_ACTION_FIELDS = {
    "toggle": {"label", "checked"},
    "draft_assert": {"marker", "dirty"},
    "draft_edit": {"marker"},
    "draft_save": {"via", "outcome"},
    "draft_tab": {"index"},
    "draft_close": set(),
    "workspace_readme": set(),
    "workspace_edit": set(),
    "entry_ready": {"surface"},
    "workspace_save_ack": set(),
    "open_verified_child": set(),
    "edit_verified_child": set(),
    "child_save_ack": set(),
}


def validate_product_action(action):
    kind = action["kind"]
    if kind not in PRODUCT_ACTION_FIELDS:
        return
    if action.keys() != PRODUCT_ACTION_FIELDS[kind] | {"kind"}:
        raise ValueError("Unexpected product action fields")
    if kind == "toggle":
        label = action["label"]
        valid = isinstance(label, str) and 0 < len(label) <= 160 and type(action["checked"]) is bool
    elif kind == "draft_assert":
        valid = action["marker"] in tuple(DRAFT_MARKERS) and type(action["dirty"]) is bool
    elif kind == "draft_edit":
        valid = action["marker"] in ("durable", "rejected")
    elif kind == "draft_save":
        valid = action["via"] in ("command", "keyboard") and action["outcome"] in tuple(DRAFT_OUTCOMES)
    elif kind == "draft_tab":
        valid = type(action["index"]) is int and action["index"] in (0, 1)
    elif kind == "entry_ready":
        valid = action["surface"] in ("selective", "full")
    else:
        valid = True
    if not valid:
        raise ValueError("Invalid product action")


class Ledger:
    def __init__(self, mission, output):
        if mission.get("schema_version") != 1 or mission.get("target") != "task-owned-code-server":
            raise ValueError("Unsupported mission")
        self.mission = mission
        self.output = output
        self.started = time.monotonic()
        self.counts = Counter()
        self.repeats = Counter()
        self.decisions = []
        self.records = []
        self.limits = mission["budgets"]
        if set(self.limits) != {"seconds", "actions", "ui_calls", "batches", "model_calls", "evidence_bytes", "repetitions", "output_bytes"}:
            raise ValueError("Incomplete budgets")
        if any(type(x) is not int or x < 0 for x in self.limits.values()):
            raise ValueError("Budgets must be nonnegative integers")
        if self.limits["seconds"] > 900 or self.limits["actions"] > 100 or self.limits["model_calls"] != 0:
            raise ValueError("Pilot ceiling exceeded")

    def charge(self, resource, amount=1):
        if time.monotonic() - self.started > self.limits["seconds"]:
            raise BudgetExceeded("seconds")
        if self.counts[resource] + amount > self.limits[resource]:
            raise BudgetExceeded(resource)
        self.counts[resource] += amount

    def admit(self, action):
        signature = json.dumps(action, sort_keys=True)
        if self.repeats[signature] >= self.limits["repetitions"]:
            raise BudgetExceeded("repetitions")
        self.charge("actions")
        self.repeats[signature] += 1

    def write(self, name, data):
        self.charge("evidence_bytes", len(data))
        (self.output / name).write_bytes(data)
        return {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

    def persist(self, **extra):
        summary = {"schema_version": 1, "mission": self.mission, "counts": dict(self.counts),
                   "elapsed_seconds": round(time.monotonic() - self.started, 2),
                   "decisions": self.decisions, "batches": self.records, **extra}
        (self.output / "ledger.json").write_text(json.dumps(summary, indent=2) + "\n")
        return summary
