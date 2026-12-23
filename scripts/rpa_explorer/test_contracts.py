import copy
import json
import tempfile
import unittest
from pathlib import Path

from contracts import BudgetExceeded, Ledger, child_editor_uri, recovery_receipt_notice, validate_product_action


class ResourceContract(unittest.TestCase):
    def test_recovery_receipt_uses_the_installed_command_visibility(self):
        command = {"command": "joshRoom.showOperation"}
        current = json.loads((Path(__file__).resolve().parents[2] / "vscode-extension/package.json").read_text())
        self.assertEqual(recovery_receipt_notice(current["contributes"]),
                         ("Recovery point saved.", "Copy Recovery Receipt"))
        self.assertEqual(recovery_receipt_notice({"commands": []}),
                         ("Catalog saved with", "Copy recovery receipt"))
        self.assertIsNone(recovery_receipt_notice({"commands": [command]}))
        self.assertIsNone(recovery_receipt_notice({"commands": [command],
            "menus": {"commandPalette": [{"command": "other", "when": "false"}, dict(command, when="true")]}}))

    def test_child_editor_stays_bound_to_the_verified_path_and_server(self):
        path = "/pilot/cold/parent/a"
        uri = child_editor_uri(path, 12345)
        for prefix in ("file://", "vscode-remote://127.0.0.1:12345", "vscode-remote://127.0.0.1%3A12345"):
            self.assertRegex(prefix + path + "/README.md", uri)
        for prefix in ("file:///other", "vscode-remote://127.0.0.1:54321", "vscode-remote://elsewhere", "untitled:"):
            self.assertNotRegex(prefix + path + "/README.md", uri)
        with self.assertRaises(ValueError):
            child_editor_uri("/pilot/cold/parent/b", 12345)

    def test_product_actions_admit_only_the_synthetic_editor_contract(self):
        for action in (
            {"kind": "toggle", "label": "a", "checked": True},
            {"kind": "draft_edit", "marker": "durable"},
            {"kind": "draft_assert", "marker": "original", "dirty": False},
            {"kind": "draft_save", "via": "keyboard", "outcome": "committed"},
            {"kind": "draft_save", "via": "command", "outcome": "stale"},
            {"kind": "draft_tab", "index": 1},
            {"kind": "draft_close"},
            {"kind": "entry_ready", "surface": "full"},
            {"kind": "open_verified_child"},
            {"kind": "edit_verified_child"},
            {"kind": "child_save_ack"},
        ):
            with self.subTest(action=action):
                validate_product_action(action)

        for action in (
            {"kind": "toggle", "label": "a", "checked": 1},
            {"kind": "toggle", "label": "", "checked": True},
            {"kind": "draft_edit", "marker": "original"},
            {"kind": "draft_edit", "marker": "durable", "selector": "body"},
            {"kind": "draft_assert", "marker": "durable", "dirty": "false"},
            {"kind": "draft_save", "via": "Control+P", "outcome": "committed"},
            {"kind": "draft_save", "via": "command", "outcome": "whatever"},
            {"kind": "draft_tab", "index": -1},
            {"kind": "draft_tab", "index": True},
            {"kind": "entry_ready", "surface": "local"},
            {"kind": "workspace_readme", "path": "/somewhere/README.md"},
            {"kind": "open_verified_child", "path": "/pilot/workspace"},
            {"kind": "edit_verified_child", "text": "unapproved"},
            {"kind": "child_save_ack", "selector": "body"},
        ):
            with self.subTest(action=action), self.assertRaises(ValueError):
                validate_product_action(action)

    def test_limits_fail_closed_and_keep_uncertain_dispatch_spent(self):
        mission = json.loads(Path(__file__).with_name("mission.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            for resource in ["actions", "ui_calls", "batches", "evidence_bytes", "output_bytes", "model_calls"]:
                case = copy.deepcopy(mission)
                case["budgets"][resource] = 0 if resource == "model_calls" else 1
                ledger = Ledger(case, Path(folder))
                if resource != "model_calls":
                    ledger.charge(resource)  # Outcome can be uncertain; never refund.
                with self.assertRaises(BudgetExceeded):
                    ledger.charge(resource)
                self.assertEqual(ledger.counts[resource], case["budgets"][resource])

    def test_repetition_is_bounded(self):
        mission = json.loads(Path(__file__).with_name("mission.json").read_text())
        with tempfile.TemporaryDirectory() as folder:
            ledger = Ledger(mission, Path(folder))
            for _ in range(2):
                ledger.admit({"kind": "dismiss"})
            with self.assertRaises(BudgetExceeded):
                ledger.admit({"kind": "dismiss"})


if __name__ == "__main__":
    unittest.main()
