"""Durable exact-scope checkpoints for bounded proof and review work."""

import json
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .contracts import content_hash
from .store import StoreError, atomic_write_json, timeline_writer, write_immutable_json

_DIGEST = re.compile(r"[a-f0-9]{64}")
_VERSION = "1.0.0"
_FILE_KEY_LENGTH = 24


def _read_object(path):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        if getattr(info, "st_file_attributes", 0) & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
        ):
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def proof_request_scope(workspace):
    """Observe bound request identities, excluding mutable progress and approvals."""
    path = getattr(workspace, "pipeline_run_path", None)
    if path is None or not Path(path).is_file():
        return {}
    from .lifecycle import PipelineRunStore

    run = PipelineRunStore(Path(path)).load()
    choices = run.get("executionChoices") or {}
    scope = {"runId": run["runId"]}
    for name in ("editingCraft", "motion", "artcraft"):
        request = (choices.get(name) or {}).get("requestId")
        if request:
            scope[name] = request
    return scope


class ProofCheckpoint:
    """One logical unit; callers independently validate its inputs and artifacts."""

    def __init__(self, root: Path, identity: dict):
        self.key = content_hash(identity)
        self.directory = Path(root).absolute() / self.key[:_FILE_KEY_LENGTH]
        self._claimed = False
        self._dispatch_id = None

    def _require_owned_path(self):
        if self.directory.resolve() != self.directory:
            raise StoreError("proof checkpoint is not in its owned directory")

    @contextmanager
    def claim(self):
        """Fence this unit, not the pipeline, while its owner executes it."""
        self._require_owned_path()
        with timeline_writer(self.directory):
            self._require_owned_path()
            self._claim_directory()
            previous = self._claimed
            self._claimed = True
            try:
                yield self
            finally:
                self._claimed = previous

    def _claim_directory(self):
        owner = self.directory / "owner.json"
        expected = {"checkpointSha256": self.key}
        if not _present(owner):
            write_immutable_json(owner, expected)
        elif _read_object(owner) != expected:
            raise StoreError(
                "proof checkpoint directory belongs to another exact scope"
            )

    def _receipt_path(self, digest):
        return self.directory / f"receipt-{digest[:_FILE_KEY_LENGTH]}.json"

    def _require_claim(self):
        if not self._claimed:
            raise StoreError("own the proof checkpoint before updating it")
        self._require_owned_path()

    @property
    def _head_path(self):
        return self.directory / "head.json"

    def load(self):
        """Read checked receipt metadata, never an unchecked result or approval."""
        self._require_owned_path()
        head = _read_object(self._head_path)
        digest = (head or {}).get("receiptSha256")
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            return None
        receipt = _read_object(self._receipt_path(digest))
        if (
            not receipt
            or receipt.get("schemaVersion") != _VERSION
            or receipt.get("checkpointSha256") != self.key
            or not isinstance(receipt.get("result"), dict)
        ):
            return None
        try:
            if content_hash(receipt) == digest:
                return receipt["result"]
        except (ValueError, RecursionError):
            pass
        return None

    def save(self, result: dict):
        self._require_claim()
        if not isinstance(result, dict):
            raise StoreError("proof checkpoint result must be an object")
        receipt = {
            "schemaVersion": _VERSION,
            "checkpointSha256": self.key,
            "result": result,
        }
        digest = content_hash(receipt)
        path = self._receipt_path(digest)
        if path.is_symlink():
            raise StoreError("proof checkpoint receipt cannot be a link")
        write_immutable_json(path, receipt)
        atomic_write_json(self._head_path, {"receiptSha256": digest})
        return path

    @property
    def _dispatch_path(self):
        return self.directory / "dispatch.json"

    def _dispatch_state(self):
        self._require_owned_path()
        state = _read_object(self._dispatch_path)
        if state is None:
            return None if _present(self._dispatch_path) else {"attempts": 0}
        attempts, pending = state.get("attempts"), state.get("pending")
        if (
            state.get("checkpointSha256") != self.key
            or isinstance(attempts, bool)
            or not isinstance(attempts, int)
            or attempts < 1
            or (pending is not None and not isinstance(pending, str))
        ):
            return None
        return state

    @property
    def dispatch_attempts(self):
        state = self._dispatch_state()
        return None if state is None else state["attempts"]

    @property
    def dispatch_pending(self):
        state = self._dispatch_state()
        return state is None or bool(state.get("pending"))

    def begin_dispatch(self, max_attempts=None):
        """Reserve a paid call durably, without blindly resending an unknown call."""
        self._require_claim()
        state = self._dispatch_state()
        if (
            state is None
            or state.get("pending")
            or state.get("completed")
            or _present(self._head_path)
            or next(self.directory.glob("receipt-*.json"), None) is not None
        ):
            return False
        attempts = state["attempts"]
        if max_attempts is not None and attempts >= max_attempts:
            return False
        dispatch_id = uuid4().hex
        self._write_dispatch(attempts + 1, dispatch_id)
        self._dispatch_id = dispatch_id
        return True

    def finish_dispatch(self):
        """Settle only this worker's known response; a crash leaves it unknown."""
        self._require_claim()
        state = self._dispatch_state()
        if (
            self._dispatch_id is None
            or state is None
            or state.get("pending") != self._dispatch_id
        ):
            raise StoreError("cannot settle a dispatch this worker does not own")
        self._write_dispatch(
            state["attempts"], None, completed=_present(self._head_path)
        )
        self._dispatch_id = None

    def _write_dispatch(self, attempts, pending, *, completed=False):
        atomic_write_json(
            self._dispatch_path,
            {
                "checkpointSha256": self.key,
                "attempts": attempts,
                "pending": pending,
                "completed": completed,
            },
        )
