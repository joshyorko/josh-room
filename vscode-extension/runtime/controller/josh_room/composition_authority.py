"""Append-only composition namespace, separate from legacy catalogs/Restic.

The namespace is a locator, not authorization. Credentials and age material
still come from the explicitly selected physical Dimension.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from botocore.exceptions import ClientError

from .composition_safety import (
    CompositionSafetyState,
    _digest,
    _identifier,
    retired_recovery_points,
)
from .composition_save_intent import (
    ABORT_FORMAT,
    INTENT_FORMAT,
    MAX_ABORTED_SAVES,
    MAX_COMPLETED_SAVES,
    MAX_DESCRIPTOR_CIPHERTEXT,
    require_writer,
    validate_intent,
    validate_intent_transition,
)
from .composition_transaction import canonical
from .crypto import decrypt, decrypt_bytes, encrypt
from .encryption_domain import physical_bucket_identity
from .local_store import ObjectRef

LIMIT = 2 * 1024 * 1024


def namespace_prefix(namespace):
    if (
        not isinstance(namespace, str)
        or re.fullmatch("[a-f0-9]{32}", namespace) is None
    ):
        raise ValueError("invalid composition namespace")
    return f"composition/v1/{namespace}/"


def dimension_binding(dimension, domain):
    # Path-bearing proxy aliases need separate provider key-mapping qualification.
    if urlsplit(dimension.endpoint).path not in ("", "/"):
        raise ValueError("composition requires a root provider endpoint")
    return {
        "provider": dimension.provider,
        "connection_id": dimension.connection_id or dimension.dimension_id,
        "dimension_id": dimension.dimension_id,
        "encryption_domain_id": domain,
        "physical_bucket": physical_bucket_identity(
            dimension.provider, dimension.endpoint, dimension.bucket
        ),
    }


class CompositionAuthority:
    """Specific S3-compatible encrypted CAS; deliberately no deletion API."""

    def __init__(self, backend, dimension, namespace, material, private_dir, *, receipt_dir=None, memory_only=False):
        self.backend = backend
        self.client = backend.client
        self.bucket = dimension.bucket
        self.namespace = namespace
        self.prefix = namespace_prefix(namespace)
        self.binding = dimension_binding(dimension, material.encryption_domain_id)
        self.material = material
        self.private = Path(private_dir)
        self.memory_only = memory_only
        self.receipt_dir = Path(receipt_dir) if receipt_dir is not None else self.private / "composition-receipts"
        self.recipients = list(
            dict.fromkeys([material.recipient, *material.keyset.recovery_recipients])
        )
        if len(self.recipients) < 2:
            raise ValueError(
                "composition requires distinct operational and recovery recipients"
            )

    def _read(self, suffix):
        try:
            response = self.client.get_object(
                Bucket=self.bucket, Key=self.prefix + suffix
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in (
                "NoSuchKey",
                "404",
                "NotFound",
            ):
                return None, None
            raise ValueError("composition object read failed") from None
        stream = response["Body"]
        try:
            raw = stream.read(LIMIT + 1)
        finally:
            stream.close()
        etag = response.get("ETag")
        if len(raw) > LIMIT or not isinstance(etag, str) or not etag:
            raise ValueError("composition object exceeds bounds or has no paired ETag")
        return raw, etag

    def read(self):
        raw, etag = self._read("authority.age")
        if raw is None:
            return None, etag
        body = self._decode(raw, "authority-read.age")
        self.validate(body)
        return body, etag

    def _decode(self, raw, filename):
        if self.memory_only:
            return json.loads(decrypt_bytes(raw, self.material.identity, LIMIT))
        path = self.private / filename
        path.write_bytes(raw)
        path.chmod(0o600)
        try:
            return json.loads(decrypt(path, [self.material.identity], LIMIT))
        finally:
            path.unlink(missing_ok=True)

    def validate(self, body):
        format_name = body.get("format") if isinstance(body, dict) else None
        has_retirements = format_name in ("composition-authority-v2", INTENT_FORMAT, ABORT_FORMAT)
        has_intent = format_name in (INTENT_FORMAT, ABORT_FORMAT)
        has_aborted = format_name == ABORT_FORMAT
        if (
            not isinstance(body, dict)
            or set(body)
            != {
                "format",
                "namespace",
                "binding",
                "request",
                "secret",
                "repository_id",
                "state",
                "capture_claims",
            }
            | ({'retirements'} if has_retirements else set())
            | ({'save_intent', 'completed_saves'} if has_intent else set())
            | ({'aborted_saves'} if has_aborted else set())
            or format_name not in ("composition-authority-v1", "composition-authority-v2", INTENT_FORMAT, ABORT_FORMAT)
            or body["namespace"] != self.namespace
            or body["binding"] != self.binding
            or not isinstance(body["secret"], str)
            or re.fullmatch("[A-Za-z0-9_-]{43}", body["secret"]) is None
        ):
            raise ValueError("composition authority binding differs")
        if (
            not isinstance(body["capture_claims"], dict)
            or len(body["capture_claims"]) > 192
        ):
            raise ValueError("invalid composition capture claims")
        if (
            body["repository_id"] is not None
            and re.fullmatch("[a-f0-9]{64}", body["repository_id"]) is None
        ):
            raise ValueError("invalid composition repository binding")
        if has_intent:
            if body["state"] is None:
                raise ValueError("Catalog Save intent requires an existing state")
            validate_intent(body["save_intent"])
            receipts = body["completed_saves"]
            if not isinstance(receipts, dict) or len(receipts) > MAX_COMPLETED_SAVES:
                raise ValueError("invalid completed Catalog Save approvals")
            for operation_id, approval in receipts.items():
                _identifier(operation_id)
                _digest(approval)
                if body["state"]["operations"].get(operation_id, {}).get("phase") != "committed":
                    raise ValueError("completed Catalog Save approval lacks a committed operation")
        if has_aborted:
            aborted = body["aborted_saves"]
            if not isinstance(aborted, dict) or len(aborted) > MAX_ABORTED_SAVES:
                raise ValueError("invalid aborted Catalog Save approvals")
            for operation_id, approval in aborted.items():
                _identifier(operation_id)
                _digest(approval)
                if operation_id in body["completed_saves"]:
                    raise ValueError("operation ID cannot be both completed and aborted")
                op = body["state"]["operations"].get(operation_id)
                if op is not None and op.get("phase") != "aborted":
                    raise ValueError("aborted Catalog Save approval conflicts with operation phase")
        if has_retirements:
            if not isinstance(body["retirements"], list) or len(body["retirements"]) > 4096:
                raise ValueError("invalid retirement ledger")
            if not body["retirements"] and not has_intent:
                raise ValueError("invalid retirement ledger")
        if len(canonical(body)) > LIMIT // 2:
            raise ValueError("composition authority exceeds size limit")
        if body["state"] is not None:
            state = CompositionSafetyState.from_envelope(body).to_dict()
            expected = {
                k: self.binding[k]
                for k in (
                    "provider",
                    "connection_id",
                    "dimension_id",
                    "encryption_domain_id",
                )
            }
            expected.update(
                repository_id=body["repository_id"], catalog_key="catalog.jroom.age"
            )
            if state["scope"] != expected:
                raise ValueError(
                    "composition state belongs to another namespace authority"
                )
        if has_retirements and body["retirements"]:
            from .composition_retirement import validate_retirements
            validate_retirements(body)

    def put(self, body, expected_etag, *, intent_id=None, require_pending_writer=False):
        self.validate(body)
        previous, observed_etag = self.read()
        if observed_etag != expected_etag:
            raise ValueError('composition authority changed before CAS')
        if require_pending_writer and (
            previous is None
            or (previous.get("save_intent") or {}).get("operation_id") != intent_id
        ):
            from .composition_lifecycle import CompositionAdmissionError

            raise CompositionAdmissionError(
                "composition-save-pending",
                "Catalog Save writer no longer owns the pending intent",
            )
        if previous is None and body['format'] != 'composition-authority-v1':
            raise ValueError('retirement or Save intent requires an existing authority')
        if previous is not None:
            require_writer(previous, intent_id)
            validate_intent_transition(previous, body, intent_id)
            if previous.get("state") is not None and (
                previous.get("save_intent") is not None
                or previous["format"] == ABORT_FORMAT
                or body["format"] == ABORT_FORMAT
            ):
                from .composition_transaction import _require_extension

                _require_extension(previous["state"], body["state"], retired_points=retired_recovery_points(body))
            old = previous.get('retirements', [])
            new = body.get('retirements', [])
            if new[:len(old)] != old or len(new) < len(old):
                raise ValueError('retirement history is immutable')
            if previous['format'] == 'composition-authority-v2' and body['format'] not in (previous['format'], INTENT_FORMAT, ABORT_FORMAT):
                raise ValueError('retirement authority cannot be downgraded')
            if len(new) != len(old):
                added = new[len(old):]
                if len(added) > 1:
                    from .composition_retirement import (
                        _catalog_deletion_targets,
                        _target,
                    )

                    points, children = _catalog_deletion_targets(previous)
                    if ([entry['target'] for entry in added] != [*points, *children, _target('catalog')]
                            or any(entry['approval_sha256'] != added[0]['approval_sha256'] for entry in added)):
                        raise ValueError('retirement batch differs from the complete Catalog inventory')
                before = {key: value for key, value in previous.items() if key not in ('format', 'retirements', 'save_intent')}
                after = {key: value for key, value in body.items() if key not in ('format', 'retirements', 'save_intent')}
                if before != after:
                    raise ValueError('retirement cannot rewrite historical authority')
            elif old:
                from .composition_retirement import validate_active_transition
                validate_active_transition(previous, body)
        if len(canonical(body)) > LIMIT // 2:
            raise ValueError("composition authority exceeds size limit")
        path = self.private / "authority-write.age"
        encrypt(canonical(body), self.recipients, path)
        try:
            encrypted = path.read_bytes()
            if len(encrypted) > LIMIT:
                raise ValueError("composition authority exceeds ciphertext size limit")
            kwargs = {
                "Bucket": self.bucket,
                "Key": self.prefix + "authority.age",
                "Body": encrypted,
            }
            kwargs.update(
                {"IfNoneMatch": "*"}
                if expected_etag is None
                else {"IfMatch": expected_etag}
            )
            try:
                self.client.put_object(**kwargs)
            except Exception:  # noqa: BLE001 - SDK errors may contain credentials; reconcile exact state, never repeat write.
                observed, etag = self.read()
                if canonical(observed) != canonical(body):
                    raise ValueError(
                        "composition commit unconfirmed; resume with the same namespace"
                    ) from None
                return etag
            observed, etag = self.read()
            if canonical(observed) != canonical(body):
                raise ValueError("composition commit readback differs")
            return etag
        finally:
            path.unlink(missing_ok=True)

    def put_descriptor(self, descriptor, *, intent_id=None, require_pending_writer=False):
        current, _ = self.read()
        require_writer(current or {}, intent_id)
        if require_pending_writer and (
            current is None
            or (current.get("save_intent") or {}).get("operation_id") != intent_id
        ):
            from .composition_lifecycle import CompositionAdmissionError

            raise CompositionAdmissionError(
                "composition-save-pending",
                "Catalog Save writer no longer owns the pending intent",
            )
        path = self.private / "descriptor-write.age"
        encrypt(descriptor.to_json().encode(), self.recipients, path)
        try:
            raw = path.read_bytes()
            if len(raw) > MAX_DESCRIPTOR_CIPHERTEXT:
                raise ValueError("composition descriptor exceeds ciphertext size limit")
            digest = hashlib.sha256(raw).hexdigest()
            key = "objects/sha256/" + digest
            current, _ = self.read()
            require_writer(current or {}, intent_id)
            if require_pending_writer and (
                current is None
                or (current.get("save_intent") or {}).get("operation_id") != intent_id
            ):
                from .composition_lifecycle import CompositionAdmissionError

                raise CompositionAdmissionError(
                    "composition-save-pending",
                    "Catalog Save writer no longer owns the pending intent",
                )
            self.client.put_object(
                Bucket=self.bucket, Key=self.prefix + key, Body=raw, IfNoneMatch="*"
            )
            observed, _ = self._read(key)
            if observed != raw:
                raise ValueError("composition descriptor readback differs")
            return ObjectRef(key, digest, len(raw))
        finally:
            path.unlink(missing_ok=True)

    def descriptor(self, record, *, envelope=None):
        from .composition_retirement import require_active
        from .logical_jat import LogicalJat

        if envelope is None:
            envelope, _ = self.read()
        if envelope is None:
            raise ValueError('composition authority is unavailable')
        require_active(envelope, record['room_id'], record['snapshot_id'])

        key = record["object_key"]
        if re.fullmatch("objects/sha256/[a-f0-9]{64}", key) is None:
            raise ValueError("invalid composition descriptor key")
        raw, _ = self._read(key)
        if (
            raw is None
            or len(raw) != record["ciphertext_size"]
            or hashlib.sha256(raw).hexdigest() != record["ciphertext_sha256"]
        ):
            raise ValueError("composition descriptor is missing or corrupt")
        return LogicalJat.from_dict(self._decode(raw, "descriptor-read.age"))
