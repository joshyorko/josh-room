"""Reusable visible-workbench actions; no product API patches or arbitrary eval."""
import json
import hashlib
import re
import time
from pathlib import PurePosixPath

from playwright.sync_api import expect
from robocorp import browser
from contracts import DRAFT_MARKERS, DRAFT_OUTCOMES, child_editor_uri, recovery_receipt_notice, validate_product_action
from ownership import SessionFence


DRAFT_TAB = '.tabs-container .tab[data-resource-name="README.md"]'


def read_receipt(page, call):
    deadline = time.monotonic() + 5
    while True:
        raw = call(page.evaluate, "navigator.clipboard.readText()")
        try:
            value = json.loads(raw)
            if isinstance(value, dict) and value.get("parent_snapshot_id") and value.get("namespace"):
                return value
        except ValueError:
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError("Public recovery receipt clipboard write did not complete")
        page.wait_for_timeout(100)


class Workbench:
    def __init__(self, target, ledger):
        self.target, self.ledger = target, ledger
        browser.configure(browser_engine="chrome", headless=True, install=False, screenshot="off")
        browser.configure_context(viewport={"width": 1280, "height": 800})
        self.page = browser.goto(target.url)
        self.page.set_default_timeout(20000)
        self.page.locator(".monaco-workbench").wait_for(timeout=60000)
        self.titles = {item["command"]: item["title"] for item in target.package["contributes"]["commands"]}
        self.dispatched_commands = set()
        self.entry_started = None
        self.fence = SessionFence(target.name, 1, target.provenance["vsix_sha256"], "0" * 64, (target.name,))

    def call(self, function, *args, **kwargs):
        self.ledger.charge("ui_calls")
        return function(*args, **kwargs)

    def transition(self, previous):
        self.page.wait_for_function("""previous => {
            const input = document.querySelector('.quick-input-widget input');
            return !input || !input.getBoundingClientRect().height || input.value !== previous;
        }""", arg=previous)

    def command(self, command):
        if command not in self.ledger.mission["commands"]:
            raise ValueError("Command outside mission")
        title = self.titles[command]
        if command in {"joshRoom.openRoomFile", "joshRoom.enter"}:
            self.entry_started = time.monotonic()
        if command == "joshRoom.save":
            self.workspace_save_started = time.monotonic()
        self.call(self.page.keyboard.press, "F1")
        value = ">" + title
        self.call(self.page.locator(".quick-input-widget input").first.fill, value)
        self.call(self.page.locator(".quick-input-list .monaco-list-row").filter(has_text=title).first.click)
        self.dispatched_commands.add(command)
        self.transition(value)

    def choose(self, label):
        self.call(self.page.locator(".quick-input-widget input").first.fill, label)
        exact = self.page.locator(".quick-input-list").get_by_text(label, exact=True)
        selected = exact.first if exact.count() else self.page.locator(".quick-input-list .monaco-list-row").filter(has_text=label).first
        self.call(selected.click)
        self.transition(label)

    def toggle(self, label, checked):
        # Checkbox changes leave Quick Input open. Scope to the checkbox itself:
        # clicking a duplicate label can hit an action or a different row.
        picker = self.page.locator(".quick-input-widget:visible .quick-input-list")
        checkbox = picker.locator(".monaco-list-row .monaco-custom-toggle").and_(
            picker.get_by_role("checkbox", name=label, exact=True))
        checkbox.wait_for()
        before = str(not checked).lower()
        if checkbox.get_attribute("aria-checked") != before:
            raise AssertionError("Picker checkbox did not start in the opposite state")
        self.call(checkbox.click)
        checkbox.and_(picker.locator(f'[aria-checked="{str(checked).lower()}"]')).wait_for()

    def draft_tab(self, state=""):
        return self.page.locator(f"{DRAFT_TAB}.active{state}")

    def draft_editor(self):
        # The synthetic file fits within the first viewport. Do not inspect
        # Monaco models or set editor contents through a hidden API.
        return self.page.locator('.editor-instance .monaco-editor[data-uri^="josh-room-draft://"][data-uri$="/README.md"]:visible')

    def workspace_editor(self):
        return self.page.locator('.editor-instance .monaco-editor[data-uri$="/materialized/synthetic-draft-ordinary/README.md"]:visible')

    def verified_child_path(self):
        if not self.target.provider:
            raise ValueError("Child Save requires the synthetic provider")
        receipt = json.loads((self.target.root / "hydration-receipt.json").read_bytes())
        if (receipt.get("child_path") not in {"a", "projects/a"} or receipt.get("child_pin_verified") is not True
                or receipt.get("git_identity_verified") is not True):
            raise ValueError("Synthetic child hydration must be verified before editing")
        child = self.target.root / "cold/parent" / receipt["child_path"]
        file = child / "README.md"
        if file.resolve(strict=True) != file or not file.is_file() or file.stat().st_nlink != 1:
            raise ValueError("Unsafe synthetic child editor target")
        return "/pilot/cold/parent/" + receipt["child_path"]

    def editor_line(self, editor, marker):
        line = re.compile(r"^" + r"\s+".join(map(re.escape, DRAFT_MARKERS[marker].split())) + r"$")
        editor.locator(".view-line").filter(has_text=line).wait_for()

    def draft_assert(self, marker, dirty):
        self.draft_tab(".dirty" if dirty else ":not(.dirty)").wait_for()
        self.editor_line(self.draft_editor(), marker)

    def edit(self, editor, marker):
        self.call(editor.locator(".view-line").first.click)
        self.call(self.page.keyboard.press, "Control+End")
        self.call(self.page.keyboard.insert_text, DRAFT_MARKERS[marker])
        self.call(self.page.keyboard.press, "Enter")

    def draft_edit(self, marker):
        self.draft_tab(":not(.dirty)").wait_for()
        self.edit(self.draft_editor(), marker)
        self.draft_assert(marker, True)

    def draft_save(self, via, outcome):
        self.draft_tab(".dirty").wait_for()
        self.draft_editor().wait_for()
        toasts = self.page.locator(".notifications-toasts .notification-list-item")
        success = toasts.filter(has_text=DRAFT_OUTCOMES["committed"])
        notice = toasts.filter(has_text=DRAFT_OUTCOMES[outcome])
        # A previously displayed toast cannot satisfy a second save assertion.
        success.wait_for(state="hidden")
        if outcome != "committed":
            notice.wait_for(state="hidden")
        started = time.monotonic()
        if via == "command":
            self.command("joshRoom.saveRoomDraft")
        else:
            self.call(self.page.keyboard.press, "Control+s")
        notice.wait_for(timeout=60000)
        acknowledged = time.monotonic()
        committed = outcome == "committed"
        self.draft_tab(":not(.dirty)" if committed else ".dirty").wait_for()
        if not committed and success.is_visible():
            raise AssertionError("Rejected save emitted a success notice")
        timing = {"draft_save_outcome": outcome, "via": via,
                  "save_to_notice_seconds": round(acknowledged - started, 3)}
        if self.entry_started is not None:
            timing["open_command_to_notice_seconds"] = round(acknowledged - self.entry_started, 3)
        self.fixture_receipts.append(timing)

    def folder(self, path):
        parsed = PurePosixPath(path)
        if ".." in parsed.parts or not (path == "/pilot/workspace" or path.startswith("/pilot/workspace/") or path.startswith("/pilot/cold/")):
            raise ValueError("Folder outside synthetic workspace")
        widget = self.page.locator(".quick-input-widget")
        box = widget.get_by_placeholder("Folder path")
        box.wait_for()
        if box.input_value().rstrip("/") != path:
            self.call(box.fill, path + "/")
            self.page.wait_for_function("""path => {
                const widget = document.querySelector('.quick-input-widget');
                const input = widget?.querySelector('input');
                return input?.value.replace(/\\/$/, '') === path &&
                    [...widget.querySelectorAll('.monaco-list-row')].some(row => row.innerText.trim() === '..');
            }""", arg=path)
        self.call(widget.get_by_role("button", name=re.compile(r"^(OK|Save this folder)$")).click)
        box.wait_for(state="hidden")

    def observe(self, batch):
        self.call(self.page.locator("body").inner_text)  # Waits for an attached workbench.
        state = self.page.evaluate("""() => {
            const widget = document.querySelector('.quick-input-widget');
            const visible = widget && widget.getBoundingClientRect().height > 0;
            return {title: visible ? widget.querySelector('.quick-input-title')?.innerText || '' : '',
                placeholder: visible ? widget.querySelector('input')?.placeholder || '' : '',
                rows: visible ? [...widget.querySelectorAll('.monaco-list-row')].slice(0,10).map(x=>x.innerText) : [],
                checked: visible ? [...widget.querySelectorAll('[role=checkbox]')].map(x=>({label:x.getAttribute('aria-label'),checked:x.getAttribute('aria-checked')})) : [],
                notices: [...document.querySelectorAll('.notification-list-item')].map(x=>x.innerText.slice(0,500)),
                dialog: document.querySelector('.monaco-dialog-box')?.innerText?.slice(0,1000) || ''};
        }""")
        text = self.page.locator("body").inner_text()[:18000]
        refs = [self.ledger.write(f"batch-{batch:02}.txt", text.encode()),
                self.ledger.write(f"batch-{batch:02}.png", self.page.screenshot())]
        return {"schema_version": 1, "batch": batch, "state": state, "receipts": refs}

    def action(self, action):
        self.ledger.admit(action)
        validate_product_action(action)
        kind = action["kind"]
        if kind == "command":
            self.command(action["command"])
        elif kind == "choose":
            self.choose(action["label"])
        elif kind == "toggle":
            self.toggle(action["label"], action["checked"])
        elif kind == "draft_assert":
            self.draft_assert(action["marker"], action["dirty"])
        elif kind == "draft_edit":
            self.draft_edit(action["marker"])
        elif kind == "draft_save":
            self.draft_save(action["via"], action["outcome"])
        elif kind == "draft_tab":
            tabs = self.page.locator(DRAFT_TAB)
            expect(tabs).to_have_count(2, timeout=20000)
            self.call(tabs.nth(action["index"]).click)
            tabs.nth(action["index"]).and_(self.draft_tab()).wait_for()
            self.draft_editor().wait_for()
        elif kind == "draft_close":
            tab = self.draft_tab(":not(.dirty)")
            self.draft_editor().wait_for()
            tabs = self.page.locator(DRAFT_TAB)
            count = tabs.count()
            self.call(tab.locator(".tab-actions .action-label.codicon-close-small").click)
            expect(tabs).to_have_count(count - 1)
        elif kind in {"entry_ready", "workspace_readme", "workspace_edit", "workspace_save_ack"}:
            if not self.target.performance:
                raise ValueError("Action requires the matched performance fixture")
            if kind == "workspace_readme":
                self.page.wait_for_url(re.compile(r"folder=.*synthetic-draft-ordinary"), timeout=60000)
                self.call(self.page.locator(".explorer-folders-view").get_by_text("README.md", exact=True).click)
            elif kind == "entry_ready":
                surface = action["surface"]
                editor = self.draft_editor() if surface == "selective" else self.workspace_editor()
                self.editor_line(editor, "original")
                assert self.entry_started is not None
                self.fixture_receipts.append({"entry_surface": surface,
                    "palette_to_editable_seconds": round(time.monotonic() - self.entry_started, 3)})
            elif kind == "workspace_edit":
                editor = self.workspace_editor()
                self.editor_line(editor, "original")
                self.edit(editor, "durable")
                self.draft_tab(".dirty").wait_for()
                self.call(self.page.keyboard.press, "Control+s")
                self.draft_tab(":not(.dirty)").wait_for()
                self.editor_line(editor, "durable")
            else:
                status = self.page.locator(".statusbar-item").filter(has_text="Synthetic Draft Ordinary")
                status.filter(has=self.page.locator(".codicon-pass")).wait_for(timeout=60000)
                self.fixture_receipts.append({"workspace_save_to_notice_seconds":
                    round(time.monotonic() - self.workspace_save_started, 3)})
        elif kind == "folder":
            self.folder(action["path"])
        elif kind == "text":
            self.call(self.page.locator(".quick-input-widget input").first.fill, action["value"])
            self.call(self.page.keyboard.press, "Enter")
        elif kind == "dismiss":
            self.call(self.page.keyboard.press, "Escape")
        elif kind == "button":
            self.call(self.page.get_by_role("button", name=action["label"], exact=True).click)
        elif kind == "assert_text":
            timeout = action.get("timeout_ms", 60000)
            if not 1 <= timeout <= 60000:
                raise ValueError("Assertion wait outside budget")
            self.page.get_by_text(action["text"], exact=False).first.wait_for(timeout=timeout)
        elif kind == "assert_selection":
            self.page.wait_for_function("""() => /Catalog children — [1-9][0-9]* selected|Select either/.test(document.body.innerText)""", timeout=5000)
            assert "Select either" not in self.page.locator("body").inner_text(), "KNOWN_CONTROL: Catalog bulk selection rejected its own overlap"
        elif kind == "fixture":
            self.fixture_receipts.append(self.target.fixture_operation(action["operation"]))
        elif kind == "copy_recovery_receipt":
            # Private browser context; this is the product's explicit public receipt action.
            self.page.context.grant_permissions(["clipboard-read", "clipboard-write"])
            self.call(self.page.evaluate, "navigator.clipboard.writeText('')")
            if self.call(self.page.evaluate, "navigator.clipboard.readText()") != "":
                raise AssertionError("Disposable clipboard did not clear")
            notice = recovery_receipt_notice(self.target.package["contributes"])
            if notice is None:
                self.command("joshRoom.showOperation")
                self.choose("Copy Recovery Receipt")
            else:
                message, label = notice
                saved_notice = self.page.locator(".notification-list-item").filter(has_text=message)
                receipt_button = saved_notice.get_by_text(label, exact=True).filter(visible=True)
                if not receipt_button.is_visible():
                    self.call(self.page.locator('[id="status.notifications"]').click)
                self.call(receipt_button.click)
            point = read_receipt(self.page, self.call)
            if set(point) != {"dimension_id", "namespace", "parent_room_id", "parent_snapshot_id"} or any(not isinstance(x, str) or not re.fullmatch(r"[a-z0-9-]{1,100}", x) for x in point.values()):
                raise ValueError("Unexpected recovery receipt contract")
            payload = json.dumps(point, indent=2).encode()
            self.ledger.write("ui-recovery-receipt.json", payload)
            (self.target.root / "ui-recovery-receipt.json").write_bytes(payload)
            self.fixture_receipts.append({"ui_recovery_receipt": point})
        elif kind == "open_verified_child":
            path = self.verified_child_path()
            self.call(self.page.goto, self.target.url.replace("/pilot/workspace", path))
            self.page.locator(".monaco-workbench").wait_for(timeout=60000)
        elif kind == "edit_verified_child":
            path = self.verified_child_path()
            self.call(self.page.locator(".explorer-folders-view").get_by_text("README.md", exact=True).click)
            editor = self.page.locator(f'.editor-instance .monaco-editor[data-uri$="{path}/README.md"]:visible')
            self.call(expect(editor).to_have_attribute, "data-uri", child_editor_uri(path, self.target.port))
            self.editor_line(editor, "original")
            self.draft_tab(":not(.dirty)").wait_for()
            self.edit(editor, "durable")
            self.draft_tab(".dirty").wait_for()
            self.call(self.page.keyboard.press, "Control+s")
            self.draft_tab(":not(.dirty)").wait_for()
            self.editor_line(editor, "durable")
        elif kind == "child_save_ack":
            self.verified_child_path()
            if not getattr(self, "workspace_save_started", None):
                raise ValueError("A Save dispatch is required")
            self.page.locator(".statusbar-item").filter(has=self.page.locator(".codicon-pass")).filter(
                has_text=re.compile(r"Room|Saved|\ba\b", re.I)).first.wait_for(timeout=60000)
            self.fixture_receipts.append({"child_save_to_notice_seconds":
                round(time.monotonic() - self.workspace_save_started, 3)})
        elif kind == "open_cold_parent":
            if not (self.target.root / "cold-receipt.json").exists():
                raise ValueError("Cold parent restore receipt required before navigation")
            self.call(self.page.goto, self.target.url.replace("/pilot/workspace", "/pilot/cold/parent"))
            self.page.locator(".monaco-workbench").wait_for(timeout=60000)
        elif kind == "decision":
            if not self.ledger.records:
                raise ValueError("Adaptive decision requires a prior UI observation")
            self.ledger.decisions.append({"after_batch": len(self.ledger.records), "reason": action["reason"], "classification": action["classification"]})
        else:
            raise ValueError("Unsupported action")

    def batch(self, request):
        if request.get("schema_version") != 1 or not isinstance(request.get("actions"), list) or len(request["actions"]) > 12:
            raise ValueError("Invalid batch contract")
        self.ledger.charge("batches")
        number = self.ledger.counts["batches"]
        self.fixture_receipts = []
        error = None
        try:
            self.fence.admit(request)
            for action in request["actions"]:
                self.fence.admit(request)
                self.action(action)
        except Exception as failure:
            error = {"type": type(failure).__name__, "message": str(failure)[:1000]}
        result = self.observe(number)
        if self.fixture_receipts:
            result["fixture_receipts"] = self.fixture_receipts
        observed = hashlib.sha256(json.dumps({"state": result["state"], "receipts": result["receipts"]}, sort_keys=True).encode()).hexdigest()
        self.fence = self.fence.observe(observed)
        result["binding"] = self.fence.binding()
        result.update(ok=error is None, error=error, counts=dict(self.ledger.counts))
        self.ledger.records.append({"request": request, "result": result})
        surface_path = self.ledger.output / "surface.json"
        surface = json.loads(surface_path.read_text())
        for command in self.dispatched_commands:
            surface["coverage"][command] = "DISPATCHED; see the batch receipt for the observed outcome"
        surface_path.write_text(json.dumps(surface, indent=2) + "\n")
        payload = json.dumps(result, separators=(",", ":"))
        self.ledger.persist()
        return result
