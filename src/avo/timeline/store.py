"""Validated index + immutable revision/event storage for external projects.

The JSON file at ``edit/timeline/<artifact>.json`` is a small mutable index.
Revision and event bodies are immutable sidecars. ``load()`` hydrates a legacy
view for the existing renderer-policy adapters; ``load_index()`` is canonical.
"""

from __future__ import annotations

import errno
import json
import os
import re
from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from threading import local
from typing import Any
from uuid import uuid4

from .contracts import (
    ContractError,
    content_hash,
    require_animation_reader,
    require_tracks_reader,
    required_animation_readers,
    required_tracks_readers,
    validate_document,
)

_SHA256 = re.compile(r"^[a-f0-9]{64}$")


class StoreError(RuntimeError):
    """Raised when a canonical write would violate immutable history."""


_WRITERS = local()
_WRITER_HANDLES = set()


def _required_revision_readers(body):
    if body["artifactType"] == "animation":
        return required_animation_readers(body["snapshot"])
    if body["artifactType"] == "tracks":
        return required_tracks_readers(body["snapshot"])
    return ()


def _close_forked_writers():
    # Close inherited descriptors without unlocking the parent's shared flock.
    for stream in list(_WRITER_HANDLES):
        stream.close()
    _WRITER_HANDLES.clear()
    _WRITERS.held = set()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_close_forked_writers)


def _release_writer(stream, owner_pid):
    _WRITER_HANDLES.discard(stream)
    if os.getpid() != owner_pid:
        return
    if os.name == "nt":
        import msvcrt

        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def _kernel_writer(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        owner_pid = os.getpid()
        try:
            if os.name == "nt":
                import msvcrt

                if stream.seek(0, 2) == 0:
                    stream.write(b"\0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise StoreError(
                "timeline has another writer; retry after it finishes"
            ) from exc
        _WRITER_HANDLES.add(stream)
        try:
            yield
        finally:
            _release_writer(stream, owner_pid)


def _owned_motion_marker(directory, marker):
    key = (os.getpid(), str(Path(directory).resolve()))
    access = getattr(_WRITERS, "motion_access", None)
    if access is None or access[0] != key:
        return False
    try:
        if marker.is_symlink() or marker.stat().st_size > 4096:
            return False
        return json.loads(marker.read_text(encoding="utf-8")) == access[1]
    except (OSError, ValueError, RecursionError):
        return False


@contextmanager
def motion_application_access(directory, expected_marker):
    """Permit only this writer's exact pending motion operation to read its basis."""
    key = (os.getpid(), str(Path(directory).resolve()))
    if key not in getattr(_WRITERS, "held", set()):
        raise StoreError(
            "Motion application access requires its owning timeline writer"
        )
    previous = getattr(_WRITERS, "motion_access", None)
    _WRITERS.motion_access = (key, deepcopy(expected_marker))
    try:
        yield
    finally:
        _WRITERS.motion_access = previous


def require_reconciled(directory):
    motion = Path(directory) / "motion-application.pending.json"
    if (motion.exists() or motion.is_symlink()) and not _owned_motion_marker(
        directory, motion
    ):
        raise StoreError(
            "MOTION_RECOVERY_REQUIRED: reconcile the pending motion application before editing or rendering"
        )
    marker = Path(directory) / "import-activation.pending.json"
    if marker.exists() or marker.is_symlink():
        raise StoreError(
            "OTIO_RECOVERY_REQUIRED: reconcile the pending timeline import before editing or rendering"
        )


@contextmanager
def timeline_writer(directory, *, recovery=False):
    """Serialize a complete canonical mutation, reentrant in the owning thread.

    The persistent kernel lock is released on process death; its file is never
    removed. Other threads/processes get a conflict rather than a stale write.
    """
    key = (os.getpid(), str(Path(directory).resolve()))
    held = getattr(_WRITERS, "held", set())
    if key in held:
        yield
        return
    with _kernel_writer(Path(key[1]) / ".mutation.lock"):
        if not recovery:
            require_reconciled(Path(key[1]))
        _WRITERS.held = held
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)


def serialized_timeline(root):
    """Hold one timeline writer around a method's whole read/compare/write."""

    def decorate(method):
        @wraps(method)
        def serialized(self, *args, **kwargs):
            with timeline_writer(root(self)):
                return method(self, *args, **kwargs)

        return serialized

    return decorate


def _check_expected_head(expected, actual):
    target = None if expected == "empty" else expected
    if expected is not None and actual != target:
        raise StoreError(
            f"compare-and-swap failed: expected head {expected}, actual {actual}"
        )


def now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _actor(
    value: str | dict[str, Any],
    *,
    default_type: str = "agent",
    tool_version: str = "avo",
) -> dict[str, str]:
    if isinstance(value, dict):
        actor = {
            key: str(item).strip() for key, item in value.items() if str(item).strip()
        }
    else:
        actor = {
            "type": default_type,
            "id": str(value).strip(),
            "toolVersion": tool_version,
        }
    if not actor.get("id"):
        raise StoreError("actor identity is required")
    actor.setdefault("type", default_type)
    return actor


def _require_sha256(value: str, label: str) -> str:
    value = str(value)
    if not _SHA256.fullmatch(value):
        raise StoreError(f"{label} must be an exact lowercase sha256")
    return value


def _slug(value: str) -> str:
    result = re.sub(r"[^a-zA-Z0-9-]+", "-", value).strip("-").lower()
    return result or "artifact"


def atomic_write_json(path: Path, value: Any) -> Path:
    """Write JSON through a sibling temp file and atomic replace.

    File fsync happens before replacement. Parent fsync is best-effort because it
    is unavailable on some Windows/file-share combinations.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    payload = json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
        try:
            descriptor = os.open(path.parent, os.O_RDONLY)
        except OSError:
            descriptor = None
        if descriptor is not None:
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    return path


def immutable_json_text(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def _publish_immutable_temp(temp: Path, path: Path) -> None:
    if os.name == "nt":
        # Windows rename is atomic and fails if the target already exists.
        os.rename(temp, path)
    else:
        os.link(temp, path)


def write_immutable_json(path: Path, value: Any) -> Path:
    """Create one immutable JSON document, allowing only byte-equivalent retries."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = immutable_json_text(value)
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            _publish_immutable_temp(temp, path)
        except FileExistsError:
            try:
                existing = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise StoreError(
                    f"cannot verify immutable document {path}: {exc}"
                ) from exc
            if existing != payload:
                raise StoreError(
                    f"immutable document already exists with different content: {path}"
                )
        except OSError as exc:
            unsupported = {
                errno.EINVAL,
                errno.EPERM,
                errno.EXDEV,
                getattr(errno, "ENOTSUP", errno.EINVAL),
                getattr(errno, "EOPNOTSUPP", errno.EINVAL),
            }
            if exc.errno not in unsupported and getattr(exc, "winerror", None) != 1:
                raise
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            except FileExistsError:
                existing = path.read_text(encoding="utf-8")
                if existing != payload:
                    raise StoreError(
                        "immutable document already exists with different content: "
                        f"{path}"
                    )
            else:
                try:
                    with os.fdopen(
                        descriptor, "w", encoding="utf-8", newline="\n"
                    ) as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                except Exception:
                    path.unlink(missing_ok=True)
                    raise
        return path
    finally:
        temp.unlink(missing_ok=True)


class ArtifactStore:
    """Canonical artifact index backed by immutable sidecar bodies."""

    def __init__(self, path: Path, *, clock: Callable[[], str] = now_iso):
        self.path = Path(path)
        self.clock = clock

    @property
    def timeline_dir(self) -> Path:
        return self.path.parent

    def _revision_dir(self, index: dict[str, Any]) -> Path:
        return (
            self.timeline_dir
            / "revisions"
            / str(index["artifactType"])
            / _slug(str(index["artifactId"]))
        )

    def _event_dir(self, index: dict[str, Any]) -> Path:
        return self.timeline_dir / "events" / _slug(str(index["artifactId"]))

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.timeline_dir).as_posix()

    @serialized_timeline(lambda self: self.timeline_dir)
    def initialize(
        self,
        *,
        artifact_type: str,
        artifact_id: str,
        video_id: str,
        provider: str,
        timeline_domain: str,
        schema_version: str = "1.0.0",
    ) -> dict[str, Any]:
        if self.path.exists():
            return self.load()
        timestamp = self.clock()
        index = {
            "schemaVersion": schema_version,
            "artifactType": artifact_type,
            "artifactId": artifact_id,
            "videoId": video_id,
            "provider": provider,
            "timelineDomain": timeline_domain,
            "headRevisionId": None,
            "approvedRevisionId": None,
            "revisionRefs": [],
            "eventRefs": [],
            "activeState": "valid",
            "updatedAt": timestamp,
        }
        self._validate_index(index)
        self._revision_dir(index).mkdir(parents=True, exist_ok=True)
        self._event_dir(index).mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.path, index)
        return self.load()

    def _read_json(self, path: Path) -> dict[str, Any]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StoreError(f"cannot load canonical document {path}: {exc}") from exc
        if not isinstance(value, dict):
            raise StoreError(f"canonical document must be an object: {path}")
        return value

    def _validate_index(self, index: dict[str, Any]) -> None:
        try:
            validate_document(index, "avo.timeline-index.schema.json")
        except ContractError as exc:
            raise StoreError(f"invalid artifact index {self.path}: {exc}") from exc
        ids = [str(item["revisionId"]) for item in index["revisionRefs"]]
        if len(ids) != len(set(ids)):
            raise StoreError("artifact index contains duplicate revision IDs")
        if index["headRevisionId"] is not None and index["headRevisionId"] not in ids:
            raise StoreError("head revision is not present in revisionRefs")
        if (
            index["approvedRevisionId"] is not None
            and index["approvedRevisionId"] not in ids
        ):
            raise StoreError("approved revision is not present in revisionRefs")

    def load_index(self) -> dict[str, Any]:
        index = self._read_json(self.path)
        if "revisionRefs" not in index:
            raise StoreError(
                f"legacy embedded artifact requires migration before canonical writes: {self.path}"
            )
        self._validate_index(index)
        for ref in index["revisionRefs"]:
            revision = self._read_json(self.timeline_dir / ref["path"])
            self._validate_revision(revision)
            if (
                revision["contentSha256"] != ref["contentSha256"]
                or revision["revisionId"] != ref["revisionId"]
                or revision["artifactType"] != index["artifactType"]
            ):
                raise StoreError(f"revision ref hash mismatch: {ref['revisionId']}")
            if revision["artifactType"] == "animation":
                require_animation_reader(index, revision["snapshot"])
            elif revision["artifactType"] == "tracks":
                require_tracks_reader(index, revision["snapshot"])
        for ref in index["eventRefs"]:
            event = self._read_json(self.timeline_dir / ref["path"])
            self._validate_event(event)
            if content_hash(event) != ref["sha256"]:
                raise StoreError(f"event ref hash mismatch: {ref['eventId']}")
        return deepcopy(index)

    def _validate_revision(self, revision: dict[str, Any]) -> None:
        try:
            validate_document(revision, "avo.timeline-revision.schema.json")
            _required_revision_readers(revision)
        except ContractError as exc:
            raise StoreError(f"invalid immutable revision: {exc}") from exc
        body = {key: value for key, value in revision.items() if key != "contentSha256"}
        if content_hash(body) != revision["contentSha256"]:
            raise StoreError(
                f"immutable revision hash mismatch: {revision.get('revisionId')}"
            )

    def _validate_event(self, event: dict[str, Any]) -> None:
        try:
            validate_document(event, "avo.timeline-event.schema.json")
        except ContractError as exc:
            raise StoreError(f"invalid immutable event: {exc}") from exc

    def _revision_body(self, index: dict[str, Any], revision_id: str) -> dict[str, Any]:
        ref = next(
            (
                item
                for item in index["revisionRefs"]
                if item["revisionId"] == revision_id
            ),
            None,
        )
        if ref is None:
            raise StoreError(f"revision does not exist: {revision_id}")
        revision = self._read_json(self.timeline_dir / ref["path"])
        self._validate_revision(revision)
        return revision

    @staticmethod
    def _compat_revision(revision: dict[str, Any]) -> dict[str, Any]:
        return {
            "revisionId": revision["revisionId"],
            "parentRevisionId": revision["parentRevisionId"],
            "createdAt": revision["createdAt"],
            "actor": revision["actor"]["id"],
            "reason": revision["reason"],
            "snapshot": deepcopy(revision["snapshot"]),
            "diff": deepcopy(revision["diff"]),
            "dependencies": deepcopy(revision["basis"]),
            "evidence": deepcopy(revision["inputEvidenceRefs"]),
            "state": "draft",
            "contentHash": revision["contentSha256"],
        }

    @staticmethod
    def _compat_event(event: dict[str, Any]) -> dict[str, Any]:
        return {
            "decisionId": event["eventId"],
            "decision": event["type"],
            "revisionId": event["subject"]["revisionId"],
            "revisionHash": event["subject"]["contentSha256"],
            "candidateHash": event.get("candidateSha256"),
            "dependencyHashes": deepcopy(event.get("dependencyHashes") or {}),
            "actor": event["actor"]["id"],
            "decidedAt": event["occurredAt"],
            "reason": event["reason"],
            "scope": event.get("scope"),
        }

    def load(self) -> dict[str, Any]:
        """Return a hydrated compatibility view; never write this representation."""
        index = self.load_index()
        revisions = [
            self._compat_revision(self._revision_body(index, ref["revisionId"]))
            for ref in index["revisionRefs"]
        ]
        decisions = []
        for ref in index["eventRefs"]:
            event = self._read_json(self.timeline_dir / ref["path"])
            if event["type"] in {
                "approved",
                "rejected",
                "changes-requested",
                "promotion-approved",
            }:
                decisions.append(self._compat_event(event))
        return {
            "schemaVersion": index["schemaVersion"],
            "artifactType": index["artifactType"],
            "artifactId": index["artifactId"],
            "videoId": index["videoId"],
            "provider": index["provider"],
            "timelineDomain": index["timelineDomain"],
            "currentRevisionId": index["headRevisionId"],
            "approvedRevisionId": index["approvedRevisionId"],
            "revisions": revisions,
            "decisions": decisions,
            "activeState": index["activeState"],
        }

    def _head_hash(self, index: dict[str, Any]) -> str | None:
        head = index["headRevisionId"]
        if head is None:
            return None
        return next(
            item["contentSha256"]
            for item in index["revisionRefs"]
            if item["revisionId"] == head
        )

    def head_hash(self) -> str | None:
        """Return the exact immutable identity used for revision CAS."""
        return self._head_hash(self.load_index())

    @staticmethod
    def _next_revision_id(artifact_type: str, existing: set[str]) -> str:
        sequence = len(existing) + 1
        while True:
            candidate = f"{artifact_type}-r{sequence:04d}"
            if candidate not in existing:
                return candidate
            sequence += 1

    def prepare_revision(
        self,
        *,
        snapshot: dict[str, Any],
        actor: str | dict[str, Any],
        reason: str,
        parent_revision_id: str | None = None,
        diff: list[dict[str, Any]] | None = None,
        dependencies: list[dict[str, Any]] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        state: str = "draft",
        revision_id: str | None = None,
        created_at: str | None = None,
        expected_head_hash: str | None = None,
    ) -> dict[str, Any]:
        del state  # effective state is derived; retained in API for legacy callers.
        if not str(reason).strip():
            raise StoreError("revision reason is required")
        index = self.load_index()
        actual_head_hash = self._head_hash(index)
        _check_expected_head(expected_head_hash, actual_head_hash)
        revision_id, parent_revision_id = self._prepared_identity(
            index, revision_id, parent_revision_id
        )
        timestamp = created_at or self.clock()
        body: dict[str, Any] = {
            "schemaVersion": "1.0.0",
            "artifactType": index["artifactType"],
            "artifactId": index["artifactId"],
            "revisionId": revision_id,
            "parentRevisionId": parent_revision_id,
            "createdAt": timestamp,
            "actor": _actor(actor),
            "reason": str(reason).strip(),
            "timelineDomain": index["timelineDomain"],
            "basis": deepcopy(dependencies or []),
            "snapshot": deepcopy(snapshot),
            "diff": deepcopy(diff or []),
            "inputEvidenceRefs": deepcopy(evidence or []),
        }
        body["contentSha256"] = content_hash(body)
        self._validate_revision(body)
        return body

    def _prepared_identity(self, index, revision_id, parent_revision_id):
        existing = {item["revisionId"] for item in index["revisionRefs"]}
        revision_id = revision_id or self._next_revision_id(
            str(index["artifactType"]), existing
        )
        if revision_id in existing:
            raise StoreError(f"revision id already exists: {revision_id}")
        if parent_revision_id is None:
            parent_revision_id = index["headRevisionId"]
        if parent_revision_id is not None and parent_revision_id not in existing:
            raise StoreError(f"parent revision does not exist: {parent_revision_id}")
        if parent_revision_id == revision_id:
            raise StoreError("revision cannot parent itself")
        return revision_id, parent_revision_id

    @serialized_timeline(lambda self: self.timeline_dir)
    def append_revision(self, **kwargs) -> dict[str, Any]:
        body = self.prepare_revision(**kwargs)
        return self._publish_revision(body)

    @serialized_timeline(lambda self: self.timeline_dir)
    def append_prepared_revision(self, prepared, *, expected_head_hash):
        """Publish an exactly prepared body only while its real parent is current."""
        self._validate_revision(prepared)
        args = {
            "snapshot": prepared["snapshot"],
            "actor": prepared["actor"],
            "reason": prepared["reason"],
            "parent_revision_id": prepared["parentRevisionId"],
            "diff": prepared["diff"],
            "dependencies": prepared["basis"],
            "evidence": prepared["inputEvidenceRefs"],
            "revision_id": prepared["revisionId"],
            "created_at": prepared["createdAt"],
            "expected_head_hash": expected_head_hash,
        }
        if self.prepare_revision(**args) != prepared:
            raise StoreError(
                "Prepared revision differs from its current canonical target"
            )
        return self._publish_revision(prepared)

    def _publish_revision(self, body):
        index = self.load_index()
        revision_id, timestamp = body["revisionId"], body["createdAt"]
        parent_revision_id = body["parentRevisionId"]
        revision_path = self._revision_dir(index) / f"{revision_id}.json"
        revision_existed = revision_path.exists()
        ref = {
            "revisionId": revision_id,
            "path": self._relative(revision_path),
            "contentSha256": body["contentSha256"],
            "createdAt": timestamp,
            "parentRevisionId": parent_revision_id,
        }
        updated = deepcopy(index)
        updated["revisionRefs"].append(ref)
        updated["headRevisionId"] = revision_id
        updated["activeState"] = "valid"
        updated.pop("stateReason", None)
        updated["updatedAt"] = timestamp
        required = _required_revision_readers(body)
        if required:
            updated["schemaVersion"] = "2.0.0"
            updated["requiredReaderCapabilities"] = sorted(
                set(updated.get("requiredReaderCapabilities", [])) | set(required)
            )
        self._validate_index(updated)
        write_immutable_json(revision_path, body)
        try:
            atomic_write_json(self.path, updated)
        except Exception:
            if not revision_existed and not self._revision_is_referenced(revision_id):
                revision_path.unlink(missing_ok=True)
            raise
        return self._compat_revision(body)

    def _revision_is_referenced(self, revision_id):
        # A replacement can commit before reporting a write error. Retain the
        # immutable body whenever selection is committed or cannot be inspected.
        try:
            return any(
                reference["revisionId"] == revision_id
                for reference in self.load_index()["revisionRefs"]
            )
        except (OSError, ValueError, RuntimeError):
            return True

    def revision(self, revision_id: str) -> dict[str, Any]:
        return self._compat_revision(
            self._revision_body(self.load_index(), revision_id)
        )

    def _append_event(
        self, index: dict[str, Any], event: dict[str, Any]
    ) -> dict[str, Any]:
        self._validate_event(event)
        event_path = self._event_dir(index) / f"{event['eventId']}.json"
        if event_path.exists():
            raise StoreError(f"immutable event already exists: {event['eventId']}")
        atomic_write_json(event_path, event)
        updated = deepcopy(index)
        updated["eventRefs"].append(
            {
                "eventId": event["eventId"],
                "path": self._relative(event_path),
                "sha256": content_hash(event),
                "type": event["type"],
                "occurredAt": event["occurredAt"],
            }
        )
        updated["updatedAt"] = event["occurredAt"]
        return updated

    @serialized_timeline(lambda self: self.timeline_dir)
    def record_decision(
        self,
        *,
        decision: str,
        revision_id: str,
        revision_hash: str,
        candidate_hash: str,
        dependency_hashes: dict[str, str],
        actor: str | dict[str, Any],
        checkpoint: str,
        scope: str,
        reason: str,
        evidence_bundle_hash: str,
        decided_at: str | None = None,
    ) -> dict[str, Any]:
        if decision not in {
            "approved",
            "rejected",
            "changes-requested",
            "promotion-approved",
        }:
            raise StoreError(f"unsupported decision: {decision}")
        if not dependency_hashes:
            raise StoreError("decision requires exact dependency hashes")
        dependency_hashes = {
            str(k): _require_sha256(v, f"dependency {k}")
            for k, v in sorted(dependency_hashes.items())
        }
        revision_hash = _require_sha256(revision_hash, "revision hash")
        candidate_hash = _require_sha256(candidate_hash, "candidate hash")
        evidence_bundle_hash = _require_sha256(
            evidence_bundle_hash, "evidence bundle hash"
        )
        if (
            not str(scope).strip()
            or not str(checkpoint).strip()
            or not str(reason).strip()
        ):
            raise StoreError("decision checkpoint, scope, and reason are required")
        index = self.load_index()
        revision = self._revision_body(index, revision_id)
        if revision["contentSha256"] != revision_hash:
            raise StoreError("decision revision hash does not match immutable body")
        timestamp = decided_at or self.clock()
        event_id = f"event-{decision}-{len(index['eventRefs']) + 1:04d}"
        event = {
            "schemaVersion": "1.0.0",
            "eventId": event_id,
            "type": decision,
            "occurredAt": timestamp,
            "actor": _actor(actor, default_type="user"),
            "subject": {
                "artifactId": index["artifactId"],
                "revisionId": revision_id,
                "contentSha256": revision_hash,
            },
            "checkpoint": str(checkpoint),
            "candidateSha256": candidate_hash,
            "dependencyHashes": dependency_hashes,
            "dependencyLockSha256": content_hash(dependency_hashes),
            "scope": str(scope),
            "reason": str(reason),
            "evidenceBundleSha256": evidence_bundle_hash,
        }
        updated = self._append_event(index, event)
        if decision in {"approved", "promotion-approved"}:
            updated["approvedRevisionId"] = revision_id
        self._validate_index(updated)
        atomic_write_json(self.path, updated)
        return deepcopy(event)

    def approve(
        self, revision_id: str, *, revision_hash: str, candidate_hash: str
    ) -> dict[str, Any]:
        self.record_decision(
            decision="approved",
            revision_id=revision_id,
            revision_hash=revision_hash,
            candidate_hash=candidate_hash,
            dependency_hashes={"revision": revision_hash},
            actor="human",
            checkpoint="legacy-compatibility",
            scope="exact-candidate",
            reason="Explicit exact-revision approval",
            evidence_bundle_hash=revision_hash,
        )
        return self.revision(revision_id)

    def effective_approval(self) -> dict[str, Any] | None:
        index = self.load_index()
        if (
            index["approvedRevisionId"] is None
            or index["approvedRevisionId"] != index["headRevisionId"]
        ):
            return None
        for ref in reversed(index["eventRefs"]):
            if ref["type"] not in {"approved", "promotion-approved"}:
                continue
            event = self._read_json(self.timeline_dir / ref["path"])
            if event["subject"]["revisionId"] == index["headRevisionId"]:
                return event
        return None

    @serialized_timeline(lambda self: self.timeline_dir)
    def set_active_state(
        self, state: str, *, reason: str, actor: str = "avo-lineage"
    ) -> dict[str, Any]:
        if state not in {"valid", "stale", "blocked", "superseded"}:
            raise StoreError(f"invalid active state: {state}")
        index = self.load_index()
        if index["headRevisionId"] is None:
            return index
        revision = self._revision_body(index, index["headRevisionId"])
        timestamp = self.clock()
        event = {
            "schemaVersion": "1.0.0",
            "eventId": f"event-invalidated-{len(index['eventRefs']) + 1:04d}",
            "type": "invalidated",
            "occurredAt": timestamp,
            "actor": _actor(actor),
            "subject": {
                "artifactId": index["artifactId"],
                "revisionId": revision["revisionId"],
                "contentSha256": revision["contentSha256"],
            },
            "reason": reason,
            "details": {"state": state},
        }
        updated = self._append_event(index, event)
        updated["activeState"] = state
        updated["stateReason"] = reason
        self._validate_index(updated)
        atomic_write_json(self.path, updated)
        return deepcopy(updated)
