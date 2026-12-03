"""Metadata-only checks of whole-Catalog admission bounds."""
import copy

import pytest
from test_composition_retirement import Authority
from test_composition_updates import reserved

from josh_room import composition_save_intent as intent_module
from josh_room.composition_safety import plan_digest
from josh_room.composition_save_intent import (
    ABORT_FORMAT,
    INTENT_FORMAT,
    IntentWriter,
    projected_capacity,
    validate_intent_transition,
)


def example():
    envelope = Authority().body
    _, pending = reserved()
    child_plan = pending["child_updates"]["update"]["plan"]
    intent = {
        "operation_id": "aggregate", "room_id": "parent", "baseline": "jat-parent",
        "approval_sha256": "a" * 64, "root_approval": "b" * 64, "parent_output": "jat-parent-new",
        "retained_missing_children": [],
        "children": [{"path": "child", "room_id": "child", "operation_id": "update",
                      "approved_output": "jat-update", "approval_sha256": "c" * 64, "writes_snapshot": True}],
    }
    plan = {
        "source_path_sha256": "d" * 64, "capture_policy_sha256": "e" * 64,
        "parent_room_id": "parent", "parent_logical_jat_id": "jat-parent-new",
        "expected_parent_logical_jat_id": "jat-parent", "capture_mode": "source-only",
        "children": [{"path": "child", "room_id": "child", "logical_jat_id": "jat-update"}],
    }
    intent["parent_plan_sha256"] = plan_digest(plan)
    return envelope, intent, {"update": child_plan}, plan


@pytest.mark.parametrize(("collection", "limit", "reserved_count"), [
    ("operations", 32, 1), ("child_updates", 128, 1), ("capture_claims", 192, 2),
])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_projected_capacity_at_each_count_bound(collection, limit, reserved_count, delta):
    envelope, intent, plans, parent = example()
    table = envelope["capture_claims"] if collection == "capture_claims" else envelope["state"].setdefault(collection, {})
    table.update({f"synthetic{i}": {} for i in range(limit - reserved_count + delta - len(table))})
    if delta == 1:
        with pytest.raises(ValueError, match="remaining operation"):
            projected_capacity(envelope, intent, plans, parent)
    else:
        projected_capacity(envelope, intent, plans, parent)


def test_capacity_accounts_for_terminal_records_and_escaped_metadata(monkeypatch):
    envelope, intent, plans, parent = example()
    envelope["state"]["dimension_catalog"]["projects"]["parent"]["display_name"] = "\u2028" * 300
    calls = []
    original = intent_module.canonical

    def capture(value):
        encoded = original(value)
        if isinstance(value, dict) and ("operations" in value or "save_intent" in value):
            calls.append(len(encoded))
        return encoded

    monkeypatch.setattr(intent_module, "canonical", capture)
    projected_capacity(envelope, intent, plans, parent)
    state_size, outer_size, aborted_size = calls[-3:]
    assert outer_size > state_size
    assert aborted_size > outer_size
    reserved = {**envelope, "format": INTENT_FORMAT, "save_intent": intent, "retirements": []}
    assert len(original(reserved)) < outer_size
    for delta in (-1, 0, 1):
        monkeypatch.setattr(intent_module, "MAX_BYTES", aborted_size + delta)
        if delta < 0:
            with pytest.raises(ValueError, match="encrypted authority capacity"):
                projected_capacity(envelope, intent, plans, parent)
        else:
            projected_capacity(envelope, intent, plans, parent)


def test_projected_capacity_reserves_abort_receipt_count_for_legacy_and_v4():
    for format_name in ("composition-authority-v1", ABORT_FORMAT):
        envelope, intent, plans, parent = example()
        envelope["format"] = format_name
        if format_name == ABORT_FORMAT:
            envelope["aborted_saves"] = {
                f"aborted-{index}": "a" * 64 for index in range(63)
            }
            projected_capacity(envelope, intent, plans, parent)
            envelope["aborted_saves"]["aborted-63"] = "b" * 64
            with pytest.raises(ValueError, match="terminal receipt capacity"):
                projected_capacity(envelope, intent, plans, parent)
        else:
            assert "aborted_saves" not in envelope
            projected_capacity(envelope, intent, plans, parent)


def test_projected_capacity_reserves_completed_receipt_count():
    envelope, intent, plans, parent = example()
    envelope["completed_saves"] = {
        f"completed-{index}": "a" * 64 for index in range(32)
    }
    with pytest.raises(ValueError, match="terminal receipt capacity"):
        projected_capacity(envelope, intent, plans, parent)


def test_aborted_intent_writer_cannot_mutate_authority_or_write_descriptor(tmp_path):
    from josh_room.composition_authority import CompositionAuthority

    envelope, intent, _, _ = example()
    envelope.update(
        format=ABORT_FORMAT,
        save_intent=None,
        aborted_saves={"aggregate": intent["approval_sha256"]},
    )

    class Client:
        writes = 0

        def put_object(self, **_kwargs):
            self.writes += 1

    authority = object.__new__(CompositionAuthority)
    authority.client = Client()
    authority.private = tmp_path
    authority.recipients = []
    authority.read = lambda: (envelope, "fresh-etag")
    authority.validate = lambda _body: None
    writer = IntentWriter(authority, "aggregate")

    with pytest.raises(ValueError, match="no longer owns"):
        writer.put(envelope, "fresh-etag")
    with pytest.raises(ValueError, match="no longer owns"):
        writer.put_descriptor(object())
    assert authority.client.writes == 0


def test_competing_writer_and_early_intent_release_fail_closed():
    original, intent, _, _ = example()
    admitted = {**original, "format": INTENT_FORMAT, "save_intent": intent, "retirements": []}
    validate_intent_transition(original, admitted, "aggregate")
    with pytest.raises(ValueError, match="exact operation"):
        validate_intent_transition(admitted, admitted, "different-operation")
    with pytest.raises(ValueError, match="verified publication"):
        validate_intent_transition(admitted, {**admitted, "save_intent": None,
            "completed_saves": {"aggregate": intent["approval_sha256"]}}, "aggregate")
    competing = copy.deepcopy(admitted)
    competing["state"]["child_updates"] = {"different-child": {}}
    with pytest.raises(ValueError, match="another operation"):
        validate_intent_transition(admitted, competing, "aggregate")


def test_lost_admission_cas_only_resumes_matching_intent(monkeypatch):
    from josh_room.composition_updates import _start_save

    envelope, intent, children, parent = example()
    monkeypatch.setattr("josh_room.composition_retirement.completed_capture_claims", lambda _: set())

    class LostCAS:
        def __init__(self, accepted):
            self.accepted = accepted
            self.attempts = 0

        def put(self, body, etag, *, intent_id):
            assert etag == "synthetic-etag"
            assert intent_id == "aggregate"
            self.attempts += 1
            if self.accepted:
                self.current = body
            else:
                self.current = envelope
            raise ValueError("synthetic lost reply")

        def read(self):
            return self.current, "new-etag"

    rejected = LostCAS(False)
    with pytest.raises(ValueError, match="changed before exclusive admission"):
        _start_save(rejected, envelope, "synthetic-etag", intent, children, parent)
    assert rejected.attempts == 1
    accepted = LostCAS(True)
    writer = _start_save(accepted, envelope, "synthetic-etag", intent, children, parent)
    assert writer.operation_id == intent["operation_id"]
    assert accepted.attempts == 1


def test_completed_operation_cannot_be_admitted_again_or_overwrite_receipt():
    previous, intent, _, _ = example()
    previous["state"]["operations"]["aggregate"] = {
        "phase": "committed", "parent_pin": {"logical_jat_id": intent["parent_output"]},
    }
    receipts = {"aggregate": "a" * 64}
    previous.update(format=INTENT_FORMAT, save_intent=None, completed_saves=receipts)
    foreign = {**intent, "approval_sha256": "f" * 64}
    with pytest.raises(ValueError, match="already belongs"):
        validate_intent_transition(previous, {**previous, "save_intent": foreign}, "aggregate")
    with pytest.raises(ValueError, match="already recorded"):
        validate_intent_transition({**previous, "save_intent": foreign},
                                   {**previous, "completed_saves": {"aggregate": "f" * 64}}, "aggregate")


def test_abort_pending_save_clears_intent_reservation_and_claim_and_unblocks_retirement():
    from josh_room.composition_retirement import (
        preview_retirement_batch,
        retire_batch,
    )
    from josh_room.composition_save_intent import ABORT_FORMAT
    from josh_room.composition_updates import (
        abort_pending_save,
        inspect_catalog_save,
        preview_abort_pending_save,
    )

    _, pending_state = reserved()
    authority = Authority(pending_state)
    _, intent, _, _ = example()
    authority.body.update(
        format=INTENT_FORMAT,
        save_intent=intent,
        retirements=[],
        completed_saves={},
    )
    authority.body["capture_claims"] = {"jat-update": "a" * 32}

    blocked = preview_retirement_batch(authority, authority.namespace)
    assert not blocked["can_apply"]
    assert blocked["plan"]["blockers"] == [
        {"reason": "incomplete-reservation"},
        {"reason": "incomplete-reservation"},
        {"reason": "incomplete-capture-claim"},
    ]

    preview = preview_abort_pending_save(authority, authority.namespace)
    assert preview["can_apply"] is True
    assert preview["plan"]["action"] == "abort-pending-save"
    assert preview["plan"]["operation_id"] == "aggregate"
    assert preview["plan"]["pending_child_updates"] == ["update"]

    with pytest.raises(ValueError, match="stale"):
        abort_pending_save(authority, authority.namespace, approved_plan_sha256="0" * 64)

    aborted = abort_pending_save(authority, authority.namespace, approved_plan_sha256=preview["approval_sha256"])
    assert aborted["status"] == "aborted"
    assert authority.body["format"] == ABORT_FORMAT
    assert authority.body["save_intent"] is None
    assert authority.body["aborted_saves"] == {"aggregate": intent["approval_sha256"]}
    assert authority.body["state"]["child_updates"]["update"]["phase"] == "aborted"
    assert authority.body["capture_claims"] == {"jat-update": "a" * 32}
    assert inspect_catalog_save(authority, authority.namespace) == {"ok": True, "status": "no-pending-save"}

    # Aborted operation ID cannot be re-admitted, nor can the authority downgrade.
    with pytest.raises(ValueError, match="already belongs"):
        validate_intent_transition(authority.body, {**authority.body, "save_intent": intent}, "aggregate")
    with pytest.raises(ValueError, match="downgraded"):
        validate_intent_transition(authority.body, {**authority.body, "format": INTENT_FORMAT}, None)

    # Retirement is now unblocked and preserves ABORT_FORMAT.
    unblocked = preview_retirement_batch(authority, authority.namespace)
    assert unblocked["can_apply"] is True
    assert unblocked["plan"]["blockers"] == []
    retired = retire_batch(authority, authority.namespace, approved_plan_sha256=unblocked["approval_sha256"])
    assert retired["status"] == "retired"
    assert authority.body["format"] == ABORT_FORMAT


def test_stray_unbound_capture_claim_cannot_be_aborted_away():
    from josh_room.composition_updates import (
        abort_pending_save,
        preview_abort_pending_save,
    )

    _, pending_state = reserved()
    authority = Authority(pending_state)
    _, intent, _, _ = example()
    authority.body.update(format=INTENT_FORMAT, save_intent=intent, retirements=[], completed_saves={})
    authority.body["capture_claims"] = {"jat-update": "a" * 32, "jat-stray-unknown": "b" * 32}

    preview = preview_abort_pending_save(authority, authority.namespace)
    assert preview["can_apply"] is False
    assert preview["unresolved_capture_claims"] == ["jat-stray-unknown"]
    with pytest.raises(ValueError, match="unresolved capture claims"):
        abort_pending_save(authority, authority.namespace, approved_plan_sha256=preview["approval_sha256"])


def test_abort_cannot_abort_committed_parent_and_instead_finalizes():
    from josh_room.composition_save_intent import ABORT_FORMAT

    previous, intent, _, _ = example()
    previous["state"]["operations"]["aggregate"] = {
        "phase": "committed", "parent_pin": {"logical_jat_id": intent["parent_output"]},
    }
    previous.update(format=INTENT_FORMAT, save_intent=intent, retirements=[], completed_saves={})
    attempted_abort = {
        **previous, "format": ABORT_FORMAT, "save_intent": None,
        "aborted_saves": {"aggregate": intent["approval_sha256"]},
    }
    with pytest.raises(ValueError, match="cannot be aborted"):
        validate_intent_transition(previous, attempted_abort, "aggregate")
