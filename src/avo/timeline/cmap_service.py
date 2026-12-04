"""Raw-only CMap authoring service with immutable stable-ID diffs."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from .contracts import file_fingerprint
from .diff import stable_id_diff
from .lineage import LineageError, validate_cmap_snapshot
from .store import serialized_timeline
from .workspace import TimelineWorkspace


def _placed_diff_state(snapshot):
    snapshot = snapshot or {}
    layout = snapshot.get("layout") or {}
    settings = {
        key: snapshot[key]
        for key in (
            "layoutMode",
            "sourceAssemblyPolicy",
            "importOutput",
            "originRef",
            "renderOutput",
        )
        if key in snapshot
    }
    settings.update(
        {
            f"layout.{key}": layout[key]
            for key in (
                "programClock",
                "duration",
                "displayOrigin",
                "background",
                "inactiveEffects",
                "resolveEffects",
                "importMode",
                "privacyMasks",
            )
            if key in layout
        }
    )
    return {
        "sources": snapshot.get("sources", []),
        "segments": snapshot.get("segments", []),
        **{
            f"layout.{key}": layout.get(key, [])
            for key in ("placements", "tracks", "gaps")
        },
        "settings": [
            {"settingId": key, "value": value} for key, value in settings.items()
        ],
    }


def _placed_diff(parent, child, reason):
    before, after = _placed_diff_state(parent), _placed_diff_state(child)
    changes = []
    for collection, id_key in (
        ("sources", "sourceId"),
        ("segments", "segmentId"),
        ("layout.placements", "placementId"),
        ("layout.tracks", "trackId"),
        ("layout.gaps", "gapId"),
        ("settings", "settingId"),
    ):
        changes.extend(
            stable_id_diff(
                before,
                after,
                reason,
                collection=collection,
                id_key=id_key,
                actor_intent="preserve approved editorial meaning",
            )
        )
    changes.sort(
        key=lambda change: (
            change["target"]["collection"],
            change["target"]["stableId"],
            change["op"],
        )
    )
    for ordinal, change in enumerate(changes, 1):
        change["opId"] = f"diff-{ordinal:04d}"
    return changes


class CMapService:
    def __init__(self, workspace: TimelineWorkspace):
        self.workspace = workspace
        if workspace.authority != "canonical":
            workspace.initialize()
        self.store = workspace.store("cmap")

    def _sync_basis(self) -> dict[str, Any]:
        sync_store = self.workspace.store("sync-map")
        approval = sync_store.effective_approval()
        if approval is None:
            raise LineageError(
                "CMap materialization requires approved current Sync or explicit approved N/A"
            )
        revision = sync_store.revision(approval["subject"]["revisionId"])
        return {
            "artifactType": "sync-map",
            "artifactId": sync_store.load_index()["artifactId"],
            "revisionId": revision["revisionId"],
            "contentSha256": revision["contentHash"],
        }

    def _verify_raw(self, snapshot: dict[str, Any]) -> None:
        edit_root = (self.workspace.raw_dir / "edit").resolve()
        for source in snapshot.get("sources") or []:
            locator = str(
                source.get("locator")
                or source.get("fingerprint", {}).get("locator")
                or ""
            )
            if not locator:
                raise LineageError(
                    f"raw source {source.get('sourceId')} requires locator"
                )
            path = Path(locator).resolve()
            if path == edit_root or edit_root in path.parents:
                raise LineageError(
                    f"derived edit/proof cannot be a CMap raw source: {path}"
                )
            if not path.is_file():
                raise LineageError(f"raw source missing: {path}")
            actual = file_fingerprint(path)
            if actual["sha256"] != (source.get("fingerprint") or {}).get("sha256"):
                raise LineageError(
                    f"raw source fingerprint mismatch: {source.get('sourceId')}"
                )

    @staticmethod
    def _diff(
        parent: dict[str, Any] | None, child: dict[str, Any], reason: str
    ) -> list[dict[str, Any]]:
        if {"layout", "renderOutput"}.intersection(child) or {
            "layout",
            "renderOutput",
        }.intersection(parent or {}):
            return _placed_diff(parent, child, reason)
        return stable_id_diff(
            parent,
            child,
            reason,
            collection="segments",
            id_key="segmentId",
            actor_intent="preserve approved editorial meaning",
        )

    @serialized_timeline(lambda self: self.workspace.timeline_dir)
    def author(
        self,
        snapshot: dict[str, Any],
        *,
        actor: str,
        reason: str,
        expected_head_hash: str | None = None,
        revision_id: str | None = None,
        created_at: str | None = None,
        evidence: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        snapshot = deepcopy(snapshot)
        validate_cmap_snapshot(snapshot)
        self._verify_raw(snapshot)
        basis = self._sync_basis()
        snapshot["syncRef"] = basis
        index = self.store.load_index()
        parent = None
        before = None
        if index["headRevisionId"]:
            current = self.store.revision(index["headRevisionId"])
            parent = current["snapshot"]
            before = current["contentHash"]
        expected = None if expected_head_hash == "empty" else expected_head_hash
        if expected_head_hash is not None and expected != before:
            raise LineageError("stale cutting proposal: CMap head changed")
        diff = self._diff(parent, snapshot, reason)
        revision = self.store.append_revision(
            snapshot=snapshot,
            actor=actor,
            reason=reason,
            diff=diff,
            dependencies=[basis],
            expected_head_hash=before or "empty",
            revision_id=revision_id,
            created_at=created_at,
            evidence=evidence,
        )
        if before and before != revision["contentHash"]:
            self.workspace.invalidate_descendants(
                "cmap",
                before_hash=before,
                after_hash=revision["contentHash"],
                reason="CMap revision changed",
                actor=actor,
            )
        revision["editlogRefresh"] = self.workspace.notify_editlog()
        return revision
