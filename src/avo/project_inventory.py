"""Preserved-set resolution, delete candidates, and cleanup safety for AVO projects.

Local-only: no network I/O. Delete execution uses ``npx rimraf`` via subprocess.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path, PureWindowsPath
from typing import Any

from avo import avo_state
from avo.master_artifacts import resolve_adjacent_master_sidecars, resolve_final_masters
from avo.session import diff_inventories as _session_diff_inventories
from avo.session import scan_inventory as _session_scan_inventory
from avo.telemetry import dir_size

FINAL_TRANSCRIPT_SUFFIXES = (".json", ".txt", ".md", ".srt")
RAW_SUBDIR = "raw"
TOP_LEVEL_EXCLUDE_NAMES = frozenset(
    {
        "edit",
        "avo.project.json",
        "EDITLOG.md",
        "SOURCE-LOG.md",
    }
)
TOP_LEVEL_EXCLUDE_PREFIXES = ("avo.wrap.",)
CANONICAL_INDEX_NAMES = ("cmap", "bmap", "tracks", "animation", "sync-map")
# Names under edit/ for promote-legacy when the five canonical indexes are
# absent. EDITLOG.md here means edit/EDITLOG.md — not footage-root EDITLOG.md.
# When the five indexes exist, promote is a no-op: the root file is a living
# parallel audit (not obsolete-legacy-only). Canonical cleanup walks only
# edit/, so <rawDir>/EDITLOG.md is never a delete candidate.
LEGACY_NAMED_SOURCES = (
    "edl.json",
    "EDITLOG.md",
    "AUDIO-EDITLOG.md",
    "cut-map.md",
    "takes_packed.md",
    "project.md",
)
CLEANUP_SAMPLE_DEFAULT = 50
PRESERVATION_RECEIPT = "edit/cleanup/preservation-result.json"


class PreservedSetViolation(Exception):
    """Raised when a delete list intersects the preserved set."""


@dataclass(frozen=True)
class FileEntry:
    path: str
    bytes: int


@dataclass
class FileDiff:
    added: list[FileEntry] = field(default_factory=list)
    removed: list[FileEntry] = field(default_factory=list)
    modified: list[FileEntry] = field(default_factory=list)
    unchanged: list[FileEntry] = field(default_factory=list)


@dataclass
class PreservedSetResult:
    raw_sources: list[Path]
    initial_transcript: Path | None
    final_transcripts: list[Path]
    final_master: list[Path]
    reconstruction_metadata: list[Path] = field(default_factory=list)

    @property
    def all_paths(self) -> list[Path]:
        paths: list[Path] = []
        paths.extend(self.raw_sources)
        if self.initial_transcript is not None:
            paths.append(self.initial_transcript)
        paths.extend(self.final_transcripts)
        paths.extend(self.final_master)
        paths.extend(self.reconstruction_metadata)
        return sorted(set(paths))


@dataclass
class InventoryReport:
    raw_dir: Path
    master_basename: str
    preserved: PreservedSetResult
    delete_candidates: list[Path]
    verify_errors: list[str]
    degraded_mode: bool
    pre_cleanup_project_bytes: int
    delete_candidate_bytes: int
    preserved_bytes: int
    leftover_candidates: int = 0
    file_diff: FileDiff | None = None

    def to_dict(self) -> dict[str, Any]:
        preserved_entries = [
            {"path": _relative_posix(self.raw_dir, path), "bytes": _file_size(path)}
            for path in self.preserved.all_paths
            if path.exists()
        ]
        delete_entries = [
            {"path": _relative_posix(self.raw_dir, path), "bytes": _file_size(path)}
            for path in self.delete_candidates
            if path.exists()
        ]
        files: dict[str, Any] = {
            "scheduledForDeletion": delete_entries,
            "preserved": preserved_entries,
            "degradedMode": self.degraded_mode,
        }
        if self.file_diff is not None:
            files["addedThenRemoved"] = [
                entry.__dict__ for entry in self.file_diff.added
            ]
            files["modified"] = [entry.__dict__ for entry in self.file_diff.modified]
            files["removed"] = [entry.__dict__ for entry in self.file_diff.removed]
        else:
            files["addedThenRemoved"] = []
            files["modified"] = []
            files["removed"] = []

        return {
            "rawDir": str(self.raw_dir.resolve()),
            "masterBasename": self.master_basename,
            "generatedAt": avo_state.now_iso(),
            "verifyErrors": self.verify_errors,
            "space": {
                "preCleanupProjectBytes": self.pre_cleanup_project_bytes,
                "deleteCandidateBytes": self.delete_candidate_bytes,
                "preservedBytes": self.preserved_bytes,
            },
            "files": files,
        }


def _relative_posix(raw_dir: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(raw_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _cleanup_sample_limit() -> int:
    try:
        from avo.stats import load_stats_config

        return int(load_stats_config().deleted_path_sample_limit)
    except Exception:
        return CLEANUP_SAMPLE_DEFAULT


def _as_rel_path(item: Path | str, raw_dir: Path | None) -> str:
    if isinstance(item, Path):
        if raw_dir is not None:
            return _relative_posix(raw_dir, item)
        return item.as_posix()
    return str(item)


def _count_or_len(value: int | None, items: list[str]) -> int:
    return len(items) if value is None else int(value)


def _space_out(space: dict[str, Any] | None) -> dict[str, Any]:
    data = space or {}
    return {
        "preCleanupProjectBytes": int(data.get("preCleanupProjectBytes", 0)),
        "deleteCandidateBytes": int(data.get("deleteCandidateBytes", 0)),
        "preservedBytes": int(data.get("preservedBytes", 0)),
        "freedBytes": data.get("freedBytes"),
    }


def compact_cleanup_result(
    *,
    status: str,
    candidates: Sequence[Path | str] = (),
    deleted: Sequence[Path | str] = (),
    preserved_count: int = 0,
    leftover_candidates: int = 0,
    space: dict[str, Any] | None = None,
    verify_errors: list[str] | None = None,
    session_id: str | None = None,
    scratch_report: str | None = None,
    scratch_meta: str | None = None,
    full_paths: bool = False,
    raw_dir: Path | None = None,
    candidate_count: int | None = None,
    deleted_count: int | None = None,
) -> dict[str, Any]:
    """Bounded JSON for inventory/cleanup stdout. Full path arrays only with ``full_paths``."""
    limit = _cleanup_sample_limit()
    rel_candidates = [_as_rel_path(item, raw_dir) for item in candidates]
    rel_deleted = [_as_rel_path(item, raw_dir) for item in deleted]
    payload: dict[str, Any] = {
        "status": status,
        "candidateCount": _count_or_len(candidate_count, rel_candidates),
        "deletedCount": _count_or_len(deleted_count, rel_deleted),
        "preservedCount": int(preserved_count),
        "leftoverCandidates": int(leftover_candidates),
        "space": _space_out(space),
        "verifyErrors": list(verify_errors or []),
        "candidateSample": rel_candidates[:limit],
        "deletedSample": rel_deleted[:limit],
        "sessionId": session_id,
        "scratchReport": scratch_report,
        "scratchMeta": scratch_meta,
    }
    if full_paths:
        payload["deleteCandidates"] = rel_candidates
        payload["deleted"] = rel_deleted
    return payload


def _file_size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return dir_size(path)
    except OSError:
        return 0
    return 0


def _is_hidden(name: str) -> bool:
    return name.startswith(".")


def _matches_wrap_sidecar(name: str) -> bool:
    return any(name.startswith(prefix) for prefix in TOP_LEVEL_EXCLUDE_PREFIXES)


def load_project(raw_dir: Path) -> dict[str, Any]:
    project_path = raw_dir / "avo.project.json"
    if not project_path.is_file():
        return {}
    return json.loads(project_path.read_text(encoding="utf-8-sig"))


def scan_inventory(root: Path, *, relative_to: Path | None = None) -> dict[str, int]:
    if _session_scan_inventory is not None:
        return _session_scan_inventory(root, relative_to=relative_to or root)

    root = root.resolve()
    base = (relative_to or root).resolve()
    inventory: dict[str, int] = {}
    if not root.exists():
        return inventory

    for path in root.rglob("*"):
        try:
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.resolve().relative_to(base).as_posix()
            inventory[rel] = path.stat().st_size
        except (OSError, ValueError):
            continue
    return inventory


def diff_inventories(pre: dict[str, int], post: dict[str, int]) -> FileDiff:
    if _session_diff_inventories is not None:
        return _session_diff_inventories(pre, post)

    pre_keys = set(pre)
    post_keys = set(post)
    added = [
        FileEntry(path=path, bytes=post[path]) for path in sorted(post_keys - pre_keys)
    ]
    removed = [
        FileEntry(path=path, bytes=pre[path]) for path in sorted(pre_keys - post_keys)
    ]
    modified: list[FileEntry] = []
    unchanged: list[FileEntry] = []
    for path in sorted(pre_keys & post_keys):
        if pre[path] != post[path]:
            modified.append(FileEntry(path=path, bytes=post[path]))
        else:
            unchanged.append(FileEntry(path=path, bytes=post[path]))
    return FileDiff(
        added=added, removed=removed, modified=modified, unchanged=unchanged
    )


def _resolve_raw_sources(raw_dir: Path) -> list[Path]:
    from avo.library.retention import library_sources

    indexed = library_sources(raw_dir)
    raw_subdir = raw_dir / RAW_SUBDIR
    if raw_subdir.is_dir():
        return sorted(
            set(indexed).union(
                path
                for path in raw_subdir.rglob("*")
                if path.is_file()
                and not path.is_symlink()
                and not _is_hidden(path.name)
            )
        )

    sources: list[Path] = []
    if not raw_dir.is_dir():
        return sources
    for entry in raw_dir.iterdir():
        if not entry.is_file() or entry.is_symlink():
            continue
        name = entry.name
        if _is_hidden(name):
            continue
        if name in TOP_LEVEL_EXCLUDE_NAMES or _matches_wrap_sidecar(name):
            continue
        sources.append(entry)
    return sorted(set(sources).union(indexed))


def _resolve_initial_transcript(
    raw_dir: Path,
    master_basename: str,
    *,
    override: Path | None = None,
) -> Path | None:
    if override is not None:
        override = override.resolve()
        if override.is_file():
            return override
        return None

    transcripts_dir = raw_dir / "edit" / "transcripts"
    if not transcripts_dir.is_dir():
        return None

    candidates: list[Path] = []
    for path in transcripts_dir.glob("*.json"):
        if path.stem == master_basename:
            continue
        if path.is_file() and not path.is_symlink():
            candidates.append(path)

    if not candidates:
        return None

    return min(candidates, key=lambda path: path.stat().st_mtime)


def _resolve_final_transcripts(raw_dir: Path, master_basename: str) -> list[Path]:
    from avo.master_artifacts import MasterArtifactError, resolve_final_transcript

    try:
        transcripts_dir = resolve_final_transcript(raw_dir, master_basename).parent
    except MasterArtifactError:
        transcripts_dir = raw_dir / "edit" / "transcripts"
    if not transcripts_dir.is_dir():
        return []

    paths: list[Path] = []
    for suffix in FINAL_TRANSCRIPT_SUFFIXES:
        path = transcripts_dir / f"{master_basename}{suffix}"
        if path.is_file() and not path.is_symlink():
            paths.append(path)
    return sorted(paths)


def _timeline_workspace(raw_dir, project_path=None):
    from avo.timeline.workspace import resolve_timeline_workspace

    edit = raw_dir / "edit"
    if project_path is None and not edit.exists() and not edit.is_symlink():
        return None
    return resolve_timeline_workspace(raw_dir, project_path=project_path)


def _timeline_directory(raw_dir, project_path=None):
    workspace = _timeline_workspace(raw_dir, project_path)
    return workspace.timeline_dir if workspace else raw_dir / "edit" / "timeline"


def _resolve_reconstruction_metadata(raw_dir: Path, *, project_path=None) -> list[Path]:
    workspace = _timeline_workspace(raw_dir, project_path)
    timeline = workspace.timeline_dir if workspace else raw_dir / "edit" / "timeline"
    bundle_path = timeline / "reconstruction-bundle.json"
    if bundle_path.is_file():
        try:
            from avo.timeline.reconstruction import verify_reconstruction_bundle

            bundle = verify_reconstruction_bundle(
                raw_dir, bundle_path, project_path=project_path
            )
            return sorted(
                {
                    bundle_path,
                    *(raw_dir / item["path"] for item in bundle["files"]),
                }
            )
        except Exception:
            return [bundle_path]
    return _fallback_reconstruction_metadata(raw_dir, timeline, workspace)


def _fallback_timeline_files(root, excluded):
    if not root.is_dir():
        return []
    return [
        path
        for path in root.rglob("*")
        if path.is_file()
        and not path.is_symlink()
        and not path.is_relative_to(root / "editor-handoff")
        and not any(path.is_relative_to(directory) for directory in excluded)
        and path.suffix.lower() in {".json", ".md"}
    ]


def _fallback_reconstruction_metadata(raw_dir, timeline, workspace):
    imports = timeline / "imports"
    roots = (
        timeline,
        workspace.review_dir if workspace else raw_dir / "edit" / "review",
    )
    excluded = [imports, roots[1] / "motion-plan"]
    if workspace is not None:
        # The repair journal and its pending attempts own this result directory.
        excluded.append(timeline / "cutting" / "preparation-results")
    paths: list[Path] = []
    for root in roots:
        paths.extend(_fallback_timeline_files(root, excluded))
    paths.extend(_retained_import_metadata(workspace, timeline))
    paths.extend(_retained_editor_metadata(workspace, timeline))
    if workspace is not None:
        from avo.timeline.motion_retention import retained_motion_paths
        from avo.timeline.preparation_retention import retained_preparation_files

        paths.extend(retained_motion_paths(workspace))
        paths.extend(retained_preparation_files(workspace))
    elif any(
        (raw_dir / "edit/motion" / name).exists()
        for name in ("proposals", "decisions", "receipts", "applications")
    ):
        raise PreservedSetViolation("Motion retention requires its declared project")
    # Living footage-root audits (not reconstruction-bundle graph members).
    # Listed as preserved metadata when no verified bundle is present so a
    # later edit/-only cleanup cannot treat them as skippable leftovers.
    for name in (
        "EDITLOG.md",
        "SOURCE-LOG.md",
        "AUDIO-EDITLOG.md",
        "AUDIO-SOURCE-LOG.md",
        "ANIMATION-EDITLOG.md",
        "ANIMATION-SOURCE-LOG.md",
    ):
        path = raw_dir / name
        if path.is_file() and not path.is_symlink():
            paths.append(path)
    return sorted(set(paths))


def _retained_editor_metadata(workspace, timeline):
    directory = timeline / "editor-handoff"
    if not directory.exists() and not directory.is_symlink():
        return []
    if workspace is None:
        raise PreservedSetViolation(
            "Editor handoff retention requires its declared project"
        )
    from avo.timeline.editor_retention import retained_editor_files

    return list(retained_editor_files(workspace))


def _import_storage_present(timeline):
    return any(
        path.exists() or path.is_symlink()
        for path in (timeline / "imports", timeline / "import-activation.pending.json")
    )


def _retained_import_metadata(workspace, timeline):
    if not _import_storage_present(timeline):
        return []
    if workspace is None:
        raise PreservedSetViolation("Import retention requires its declared project")
    from avo.timeline.import_retention import retained_import_paths

    return retained_import_paths(workspace)


def resolve_preserved_set(
    raw_dir: Path,
    master_basename: str,
    *,
    initial_transcript: Path | None = None,
    project_path: Path | None = None,
) -> PreservedSetResult:
    raw_dir = raw_dir.resolve()
    reconstruction = list(
        _resolve_reconstruction_metadata(raw_dir, project_path=project_path)
    )
    return _preserved_from_metadata(
        raw_dir,
        master_basename,
        reconstruction,
        initial_transcript=initial_transcript,
        project_path=project_path,
    )


def _preserved_from_metadata(
    raw_dir: Path,
    master_basename: str,
    reconstruction: list[Path],
    *,
    initial_transcript: Path | None = None,
    project_path: Path | None = None,
) -> PreservedSetResult:
    from avo.shorts_delivery import preserved_shorts_paths

    reconstruction.extend(preserved_shorts_paths(raw_dir))
    reconstruction.extend(_retained_paths(raw_dir, project_path=project_path))
    reconstruction.extend(resolve_adjacent_master_sidecars(raw_dir, master_basename))
    return PreservedSetResult(
        raw_sources=_resolve_raw_sources(raw_dir),
        initial_transcript=_resolve_initial_transcript(
            raw_dir, master_basename, override=initial_transcript
        ),
        final_transcripts=_resolve_final_transcripts(raw_dir, master_basename),
        final_master=resolve_final_masters(raw_dir, master_basename),
        reconstruction_metadata=sorted(set(reconstruction)),
    )


def _preserve_root(raw_dir: Path, value: str) -> Path:
    relative = Path(value.replace("\\", "/"))
    path = (raw_dir / relative).resolve()
    if (
        not value
        or PureWindowsPath(value).drive
        or relative.is_absolute()
        or ".." in relative.parts
        or path == raw_dir
        or not path.is_relative_to(raw_dir)
    ):
        raise PreservedSetViolation(f"unsafe cleanup preserve path: {value}")
    if not path.exists():
        raise PreservedSetViolation(f"cleanup preserve path missing: {value}")
    return path


def _files_under(path: Path) -> list[Path]:
    return (
        [path]
        if path.is_file()
        else [child.resolve() for child in path.rglob("*") if child.is_file()]
    )


def _project_retention(raw_dir: Path, *, project_path=None) -> list[str]:
    if project_path is None:
        project = (
            load_project(raw_dir) if (raw_dir / "avo.project.json").is_file() else {}
        )
    else:
        project = _timeline_workspace(raw_dir, project_path).project
    values = (project.get("cleanup") or {}).get("preservePaths", [])
    if not isinstance(values, list) or any(
        not isinstance(value, str) for value in values
    ):
        raise PreservedSetViolation(
            "cleanup preservePaths must be an array of relative paths"
        )
    return values


def _library_retention(raw_dir: Path) -> list[Path]:
    from avo.library.retention import library_paths
    from avo.library.rules import LibraryError

    try:
        return library_paths(raw_dir)
    except LibraryError as exc:
        raise PreservedSetViolation(str(exc)) from exc


def _retained_paths(raw_dir: Path, *, project_path=None) -> list[Path]:
    paths = [
        path
        for value in _project_retention(raw_dir, project_path=project_path)
        for path in _files_under(_preserve_root(raw_dir, value))
    ]
    paths.extend(_library_retention(raw_dir))
    cleanup = raw_dir / "edit" / "cleanup"
    paths.extend(path for path in cleanup.rglob("*") if path.is_file())
    costs = raw_dir / "edit" / "costs"
    if costs.exists():
        from avo.cost_store import CostStore

        store = CostStore(raw_dir)
        paths.extend(
            store.path(str(path.relative_to(costs)))
            for path in costs.rglob("*")
            if path.is_file()
        )
    ancestors = raw_dir / "edit" / "cost-ancestors"
    paths.extend(_retained_cost_ancestors(raw_dir, ancestors))
    if any(not path.is_relative_to(raw_dir) for path in paths):
        raise PreservedSetViolation(
            "cleanup preserve path contains a link outside project"
        )
    return paths


def _retained_cost_ancestors(raw_dir, directory):
    paths = [p for p in directory.rglob("*") if p.is_file()]
    if any(p.is_symlink() or not p.resolve().is_relative_to(raw_dir) for p in paths):
        raise PreservedSetViolation("cost archive contains a link outside project")
    return paths


def verify_preserved_complete(
    raw_dir: Path,
    master_basename: str,
    *,
    initial_transcript: Path | None = None,
    project_path: Path | None = None,
) -> list[str]:
    raw_dir = raw_dir.resolve()
    if not raw_dir.is_dir():
        return [f"rawDir does not exist: {raw_dir}"]

    preserved = resolve_preserved_set(
        raw_dir,
        master_basename,
        initial_transcript=initial_transcript,
        project_path=project_path,
    )
    errors = []
    external_sources = []

    timeline = _timeline_directory(raw_dir, project_path)
    if _canonical_cleanup_required(timeline):
        try:
            from avo.timeline.reconstruction import verify_reconstruction_bundle

            bundle = verify_reconstruction_bundle(
                raw_dir,
                timeline / "reconstruction-bundle.json",
                project_path=project_path,
            )
            external_sources = bundle.get("externalSources", [])
        except Exception as error:
            errors.append(f"invalid or missing reconstruction bundle: {error}")

    return [
        *_preserved_artifact_errors(
            raw_dir, master_basename, preserved, external_sources=external_sources
        ),
        *errors,
    ]


def _preserved_artifact_errors(
    raw_dir: Path,
    master_basename: str,
    preserved: PreservedSetResult,
    *,
    external_sources=None,
) -> list[str]:
    errors: list[str] = []

    if not any((preserved.raw_sources, external_sources)):
        errors.append("missing raw source file(s)")

    if preserved.initial_transcript is None:
        errors.append("missing initial transcript under edit/transcripts/")
    elif not preserved.initial_transcript.is_file():
        errors.append(
            f"missing initial transcript: "
            f"{_relative_posix(raw_dir, preserved.initial_transcript)}"
        )

    if not preserved.final_transcripts:
        errors.append(
            f"missing final transcript artifact(s) for master basename {master_basename!r}"
        )
    else:
        for path in preserved.final_transcripts:
            if not path.is_file():
                errors.append(
                    f"missing final transcript: {_relative_posix(raw_dir, path)}"
                )

    if not preserved.final_master:
        errors.append(
            "missing final master in edit/masters/ or delivery manifests "
            f"for basename {master_basename!r}"
        )
    else:
        for path in preserved.final_master:
            if not path.is_file():
                errors.append(f"missing final master: {_relative_posix(raw_dir, path)}")

    return errors


def _preservation_inventory(
    raw_dir: Path,
    master_basename: str,
    *,
    pre_json_path: Path | None = None,
    project_path: Path | None = None,
) -> tuple[InventoryReport, dict[str, Any]]:
    """Verify exact reconstruction bytes once, then inventory the retained scope."""
    from avo.shorts_delivery import preserved_shorts_paths
    from avo.timeline.contracts import file_fingerprint
    from avo.timeline.reconstruction import verify_reconstruction_bundle

    _require_integral_retention(raw_dir, project_path=project_path)
    workspace = _timeline_workspace(raw_dir, project_path)
    try:
        bundle_path = (
            _timeline_directory(raw_dir, project_path) / "reconstruction-bundle.json"
        )
        bundle = verify_reconstruction_bundle(
            raw_dir, bundle_path, project_path=project_path
        )
    except (OSError, ValueError, RuntimeError) as error:
        raise PreservedSetViolation(
            f"preservation reconstruction verification failed: {error}"
        ) from error
    preserved = PreservedSetResult(
        raw_sources=_resolve_raw_sources(raw_dir),
        initial_transcript=_resolve_initial_transcript(raw_dir, master_basename),
        final_transcripts=_resolve_final_transcripts(raw_dir, master_basename),
        final_master=resolve_final_masters(raw_dir, master_basename),
        reconstruction_metadata=sorted(
            {
                bundle_path,
                *(raw_dir / item["path"] for item in bundle["files"]),
                *preserved_shorts_paths(raw_dir),
                *_retained_paths(raw_dir, project_path=project_path),
            }
        ),
    )
    errors = _preserved_artifact_errors(
        raw_dir,
        master_basename,
        preserved,
        external_sources=bundle.get("externalSources", []),
    )
    masters = {path.resolve() for path in preserved.final_master}
    if masters != {(raw_dir / bundle["master"]["path"]).resolve()}:
        errors.append("preservation master does not match exact reconstruction master")
    if errors:
        raise PreservedSetViolation("; ".join(errors))
    candidates, leftover = scan_delete_candidates(raw_dir, preserved)
    if candidates or leftover:
        raise PreservedSetViolation(
            "preservation closure requires zero delete candidates and scan errors"
        )
    report = _preservation_report(raw_dir, master_basename, preserved, pre_json_path)
    identity = {
        "project": file_fingerprint(workspace.project_path),
        "master": bundle["master"],
        "reconstructionBundle": {
            **file_fingerprint(bundle_path),
            "bundleSha256": bundle["bundleSha256"],
        },
        "retainedFiles": _preservation_file_metadata(raw_dir, preserved.all_paths),
    }
    return report, identity


def _require_integral_retention(raw_dir: Path, *, project_path=None) -> None:
    workspace = _timeline_workspace(raw_dir, project_path)
    if workspace is None:
        raise PreservedSetViolation("Preservation requires its declared project")

    edit = raw_dir / "edit"
    if edit.is_symlink() or any(path.is_symlink() for path in edit.rglob("*")):
        raise PreservedSetViolation("preservation closure rejects links in edit/")
    roots = [
        _preserve_root(raw_dir, value)
        for value in _project_retention(raw_dir, project_path=workspace.project_path)
    ]
    if edit not in roots:
        raise PreservedSetViolation(
            "preservation closure requires cleanup.preservePaths to retain all of edit/"
        )


def _preservation_report(
    raw_dir: Path,
    master_basename: str,
    preserved: PreservedSetResult,
    pre_json_path: Path | None,
) -> InventoryReport:
    pre_inventory, degraded_mode = _load_pre_inventory(pre_json_path)
    return InventoryReport(
        raw_dir=raw_dir,
        master_basename=master_basename,
        preserved=preserved,
        delete_candidates=[],
        verify_errors=[],
        degraded_mode=degraded_mode,
        pre_cleanup_project_bytes=(
            sum(pre_inventory.values())
            if pre_inventory is not None
            else dir_size(raw_dir)
        ),
        delete_candidate_bytes=0,
        preserved_bytes=measure_footprint(preserved.all_paths),
        file_diff=(
            diff_inventories(pre_inventory, scan_inventory(raw_dir))
            if pre_inventory is not None
            else None
        ),
    )


def _preservation_file_metadata(
    raw_dir: Path, paths: list[Path]
) -> list[dict[str, Any]]:
    """Metadata coverage complements exact byte verification of the bundle inputs."""
    files = []
    receipt = raw_dir / PRESERVATION_RECEIPT
    for path in paths:
        if path == receipt:
            continue  # A receipt cannot fingerprint its own bytes.
        if path.is_symlink() or not path.is_relative_to(raw_dir) or not path.is_file():
            raise PreservedSetViolation(f"unsafe or missing preserved file: {path}")
        stat = path.stat()
        files.append(
            {
                "path": path.relative_to(raw_dir).as_posix(),
                "sizeBytes": stat.st_size,
                "modifiedNs": stat.st_mtime_ns,
            }
        )
    return sorted(files, key=lambda entry: entry["path"])


def record_preservation_closure(
    raw_dir: Path,
    master_basename: str,
    *,
    pre_json_path: Path | None = None,
    project_path: Path | None = None,
) -> tuple[InventoryReport, dict[str, Any]]:
    """Record verified retention without deleting, copying, or purging anything.

    No cleanup execution receipt is created. Existing evidence is verified, never
    silently replaced. The returned report and receipt are verified in this call;
    a later consumer must use ``verify_preservation_closure`` again.
    """
    from avo.timeline.contracts import content_hash
    from avo.timeline.store import write_immutable_json

    path = _preservation_receipt_path(raw_dir)
    raw_dir = Path(raw_dir).resolve()
    if path.exists():
        return verify_preservation_closure(
            raw_dir,
            master_basename,
            pre_json_path=pre_json_path,
            project_path=project_path,
        )
    report, identity = _preservation_inventory(
        raw_dir, master_basename, pre_json_path=pre_json_path, project_path=project_path
    )
    receipt = {
        "schemaVersion": 1,
        "status": "preservation-verified",
        "mode": "preservation",
        "rawDir": str(raw_dir),
        "masterBasename": master_basename,
        "generatedAt": avo_state.now_iso(),
        "cleanupExecuted": False,
        "candidateCount": 0,
        "leftoverCandidates": 0,
        "freedBytes": None,
        "verificationScope": "reconstruction-bytes-and-retained-file-metadata",
        "selfExcluded": PRESERVATION_RECEIPT,
        **identity,
    }
    receipt["receiptSha256"] = content_hash(receipt)
    path = _preservation_receipt_path(raw_dir)
    write_immutable_json(path, receipt)
    report.preserved.reconstruction_metadata.append(path)
    size = path.stat().st_size
    report.preserved_bytes += size
    if report.degraded_mode:
        report.pre_cleanup_project_bytes += size
    return report, receipt


def verify_preservation_closure(
    raw_dir: Path,
    master_basename: str,
    *,
    pre_json_path: Path | None = None,
    project_path: Path | None = None,
) -> tuple[InventoryReport, dict[str, Any]]:
    """Reject stale/tampered evidence using native exact-byte verification."""
    from avo.timeline.contracts import content_hash

    path = _preservation_receipt_path(raw_dir)
    raw_dir = Path(raw_dir).resolve()
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PreservedSetViolation("valid preservation receipt required") from error
    if not isinstance(receipt, dict):
        raise PreservedSetViolation("valid preservation receipt object required")
    expected = {
        "schemaVersion": 1,
        "status": "preservation-verified",
        "mode": "preservation",
        "rawDir": str(raw_dir),
        "masterBasename": master_basename,
        "cleanupExecuted": False,
        "candidateCount": 0,
        "leftoverCandidates": 0,
        "freedBytes": None,
        "verificationScope": "reconstruction-bytes-and-retained-file-metadata",
        "selfExcluded": PRESERVATION_RECEIPT,
    }
    actual_hash = content_hash(
        {key: value for key, value in receipt.items() if key != "receiptSha256"}
    )
    if receipt.get("receiptSha256") != actual_hash or any(
        (type(receipt.get(key)), receipt.get(key)) != (type(value), value)
        for key, value in expected.items()
    ):
        raise PreservedSetViolation(
            "preservation receipt changed or belongs to another master/project"
        )
    report, identity = _preservation_inventory(
        raw_dir, master_basename, pre_json_path=pre_json_path, project_path=project_path
    )
    if any(receipt.get(key) != value for key, value in identity.items()):
        raise PreservedSetViolation("preservation receipt is stale")
    return report, receipt


def _preservation_receipt_path(raw_dir: Path) -> Path:
    return preservation_output_path(raw_dir, PRESERVATION_RECEIPT)


def preservation_output_path(raw_dir: Path, relative: str) -> Path:
    """Fail closed before following output symlinks, junctions, or reparse points."""
    relative_path = Path(relative.replace("\\", "/"))
    if (
        not relative_path.parts
        or PureWindowsPath(relative).drive
        or relative_path.is_absolute()
        or ".." in relative_path.parts
    ):
        raise PreservedSetViolation(f"unsafe preservation output path: {relative}")
    path = Path(raw_dir).absolute() / relative_path
    for part in (path, *path.parents):
        if _is_link_or_reparse(part):
            raise PreservedSetViolation(
                f"unsafe preservation output link/reparse: {part}"
            )
    _require_single_link_output(path)
    return path.resolve()


def _is_link_or_reparse(path: Path) -> bool:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _require_single_link_output(path: Path) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink > 1:
        raise PreservedSetViolation(
            f"unsafe non-file or hard-linked preservation output: {path}"
        )


def _normalized_path_set(paths: list[Path]) -> set[str]:
    return {str(path.resolve()) for path in paths}


def _cleanup_preserved(path, preserved_set, *, publishing):
    # Kernel coordination must retain its inode, without becoming byte evidence.
    return (
        publishing
        or path.name == ".mutation.lock"
        or str(path.resolve()) in preserved_set
    )


def scan_delete_candidates(
    raw_dir: Path, preserved: PreservedSetResult
) -> tuple[list[Path], int]:
    raw_dir = raw_dir.resolve()
    return _scan_delete_candidates(raw_dir, _with_shared_artcraft(raw_dir, preserved))


def _scan_delete_candidates(
    raw_dir: Path, preserved: PreservedSetResult
) -> tuple[list[Path], int]:
    """Walk ``edit/`` for delete candidates. ``OSError`` skips increment leftover.

    Do not extend this walker to the footage root. ``EDITLOG.md`` at
    ``<rawDir>/`` is a living audit (and is in ``TOP_LEVEL_EXCLUDE_NAMES``);
    ``edit/EDITLOG.md`` may still be disposable after migration.
    """
    from avo.timeline.artcraft_packages import is_native_publication_stage

    edit_dir = raw_dir / "edit"
    if not edit_dir.is_dir():
        return [], 0

    preserved_set = _normalized_path_set(preserved.all_paths)
    candidates: list[Path] = []
    leftover = 0

    for path in sorted(edit_dir.rglob("*")):
        try:
            if _is_cost_archive(path, edit_dir):
                if not path.resolve().is_relative_to(raw_dir):
                    raise PreservedSetViolation("cost archive leaves the project")
                continue
            if path.is_relative_to(edit_dir / "costs"):
                from avo.cost_store import CostStore

                CostStore(raw_dir).path(str(path.relative_to(edit_dir / "costs")))
                continue
            if _cleanup_preserved(
                path,
                preserved_set,
                publishing=is_native_publication_stage(path.relative_to(edit_dir)),
            ):
                continue
            if path.is_file() and not path.is_symlink():
                candidates.append(path)
        except OSError:
            leftover += 1
            continue

    return candidates, leftover


def _is_cost_archive(path, edit_dir):
    return path.is_relative_to(edit_dir / "cost-ancestors")


def list_delete_candidates(raw_dir: Path, preserved: PreservedSetResult) -> list[Path]:
    candidates, _leftover = scan_delete_candidates(raw_dir, preserved)
    return candidates


def assert_no_preserved_in_delete_list(
    preserved: PreservedSetResult,
    delete_list: list[Path],
) -> None:
    preserved_set = _normalized_path_set(preserved.all_paths)
    for path in delete_list:
        resolved = str(path.resolve())
        if path.name == ".mutation.lock" or resolved in preserved_set:
            rel = path.as_posix()
            raise PreservedSetViolation(
                f"Cleanup refused: delete list includes preserved file: {rel}"
            )


def measure_footprint(paths: list[Path]) -> int:
    total = 0
    for path in paths:
        total += _file_size(path)
    return total


def _load_pre_inventory(
    pre_json_path: Path | None,
) -> tuple[dict[str, int] | None, bool]:
    if pre_json_path is None or not pre_json_path.is_file():
        return None, True

    payload = json.loads(pre_json_path.read_text(encoding="utf-8"))
    files = payload.get("files")
    if not isinstance(files, dict):
        return None, True
    inventory = {str(key): int(value) for key, value in files.items()}
    return inventory, False


def build_inventory_report(
    raw_dir: Path,
    master_basename: str,
    *,
    pre_json_path: Path | None = None,
    initial_transcript: Path | None = None,
    project_path: Path | None = None,
) -> InventoryReport:
    raw_dir = raw_dir.resolve()
    preserved = resolve_preserved_set(
        raw_dir,
        master_basename,
        initial_transcript=initial_transcript,
        project_path=project_path,
    )
    verify_errors = verify_preserved_complete(
        raw_dir,
        master_basename,
        initial_transcript=initial_transcript,
        project_path=project_path,
    )
    delete_candidates, leftover = scan_delete_candidates(raw_dir, preserved)

    pre_inventory, degraded_mode = _load_pre_inventory(pre_json_path)
    current_inventory = scan_inventory(raw_dir, relative_to=raw_dir)
    file_diff = (
        diff_inventories(pre_inventory, current_inventory)
        if pre_inventory is not None
        else None
    )

    pre_cleanup_bytes = (
        sum(pre_inventory.values()) if pre_inventory is not None else dir_size(raw_dir)
    )

    return InventoryReport(
        raw_dir=raw_dir,
        master_basename=master_basename,
        preserved=preserved,
        delete_candidates=delete_candidates,
        verify_errors=verify_errors,
        degraded_mode=degraded_mode,
        pre_cleanup_project_bytes=pre_cleanup_bytes,
        delete_candidate_bytes=measure_footprint(delete_candidates),
        preserved_bytes=measure_footprint(preserved.all_paths),
        leftover_candidates=leftover,
        file_diff=file_diff,
    )


def _canonical_indexes_complete(raw_dir: Path, project_path=None) -> bool:
    timeline = _timeline_directory(Path(raw_dir), project_path)
    return all((timeline / f"{name}.json").is_file() for name in CANONICAL_INDEX_NAMES)


def _cleanup_document(path):
    from avo.timeline.import_service import _document

    return _document(path)


def _real_canonical_index(path):
    if not path.exists() and not path.is_symlink():
        return False
    if path.is_symlink() or not path.is_file():
        return True
    try:
        document = _cleanup_document(path)
    except (OSError, ValueError, RuntimeError):
        return True
    return bool(
        {"artifactType", "headRevisionId", "revisionRefs"}.intersection(document)
    )


def _canonical_cleanup_required(timeline):
    bundle = timeline / "reconstruction-bundle.json"
    if bundle.exists() or bundle.is_symlink():
        return True
    indexes = [timeline / f"{name}.json" for name in CANONICAL_INDEX_NAMES]
    return all(path.is_file() for path in indexes) or any(
        _real_canonical_index(path) for path in indexes
    )


def _import_packet_document(packet):
    if (
        not re.fullmatch(r"[a-f0-9]{64}", packet.name)
        or packet.is_symlink()
        or not packet.is_dir()
    ):
        return None
    index = packet / "index.json"
    if index.is_symlink() or not index.is_file():
        return None
    from avo.timeline.contracts import validate_document

    try:
        document = _cleanup_document(index)
        validate_document(document, "avo.timeline-import.schema.json#/$defs/session")
        return document
    except (OSError, ValueError, RuntimeError):
        return None


def _unselected_import_packet(packet):
    document = _import_packet_document(packet)
    if document is None:
        return False
    unselected = {
        "prepared",
        "unresolved",
        "validated",
        "awaiting-sync",
        "ready-to-activate",
        "stale",
        "cancelled",
    }
    if document["importId"] != packet.name or document["state"] not in unselected:
        return False
    if {"activation", "return"}.intersection(document["refs"]):
        return False
    return not any(
        path.exists() or path.is_symlink()
        for path in (
            packet / "activation",
            packet / "activation-results",
            packet / "returns",
            packet / "return-results",
        )
    )


def _require_unselected_import_storage(timeline):
    imports = timeline / "imports"
    if not imports.exists() and not imports.is_symlink():
        return
    if imports.is_symlink() or not imports.is_dir():
        raise PreservedSetViolation(
            "Cannot qualify import history without canonical state"
        )
    for ordinal, packet in enumerate(imports.iterdir()):
        if ordinal >= 10000 or not _unselected_import_packet(packet):
            raise PreservedSetViolation(
                "Cannot discard uncertain selected import history; restore its canonical indexes and bundle"
            )


def _refuse_unknown_canonical_target(raw_dir):
    edit = raw_dir / "edit"
    names = {f"{name}.json" for name in CANONICAL_INDEX_NAMES}
    for ordinal, path in enumerate(edit.rglob("*")):
        if (
            ordinal >= 100000
            or path.is_symlink()
            or not path.resolve().is_relative_to(raw_dir)
        ):
            raise PreservedSetViolation(
                "Pass the explicit project before qualifying cleanup metadata"
            )
        if path.name in {"imports", "reconstruction-bundle.json"}:
            raise PreservedSetViolation(
                "Canonical import cleanup requires its explicit project declaration"
            )
        if path.name in names and _real_canonical_index(path):
            raise PreservedSetViolation(
                "Canonical cleanup requires its explicit project declaration"
            )


def _refuse_unknown_canonical_candidates(raw_dir, delete_list):
    reserved = {f"{name}.json" for name in CANONICAL_INDEX_NAMES}
    reserved.update(
        {
            "reconstruction-bundle.json",
            "import-activation.pending.json",
            "pipeline-run.json",
        }
    )
    for path in delete_list:
        if (
            path.name in reserved
            or "imports" in path.relative_to(raw_dir / "edit").parts
        ):
            raise PreservedSetViolation(
                "Canonical metadata arrived without a resolved cleanup project; refuse deletion"
            )


def _legacy_source_files(raw_dir: Path) -> list[Path]:
    edit = Path(raw_dir) / "edit"
    if not edit.is_dir():
        return []
    found: list[Path] = []
    for name in LEGACY_NAMED_SOURCES:
        path = edit / name
        if path.is_file() and not path.is_symlink():
            found.append(path)
    found.extend(
        sorted(
            path
            for path in edit.glob("edl-v*.json")
            if path.is_file() and not path.is_symlink()
        )
    )
    # Keep stable unique order
    seen: set[str] = set()
    unique: list[Path] = []
    for path in found:
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _legacy_destinations(raw_dir: Path, source: Path) -> list[Path]:
    raw_dir = Path(raw_dir)
    name = source.name
    dests = [raw_dir / "edit" / "review" / "legacy-reconstruction" / name]
    if name == "EDITLOG.md":
        dests.append(raw_dir / "EDITLOG.md")
    elif name == "AUDIO-EDITLOG.md":
        dests.append(raw_dir / "AUDIO-EDITLOG.md")
    return dests


def promote_legacy_reconstruction(
    raw_dir: Path, *, apply: bool, project_path=None
) -> list[Path]:
    """Copy legacy EDL/log files from ``edit/`` into reconstruction locations.

    ``apply=False`` (dry-run) writes nothing. Skip when all five canonical
    indexes exist — footage-root ``EDITLOG.md`` is then a living parallel
    audit, not obsolete-legacy-only. Destinations are returned so callers
    can treat them as preserved for listing.
    """
    raw_dir = Path(raw_dir)
    if _canonical_indexes_complete(raw_dir, project_path):
        return []
    sources = _legacy_source_files(raw_dir)
    dests: list[Path] = []
    for source in sources:
        dests.extend(_legacy_destinations(raw_dir, source))
    if apply:
        for source in sources:
            for dest in _legacy_destinations(raw_dir, source):
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    if dest.resolve() == source.resolve():
                        continue
                except OSError:
                    continue
                shutil.copy2(source, dest)
    return sorted(set(dests))


@dataclass
class CleanupRunResult:
    paths: list[Path]
    leftover: int
    preserved: PreservedSetResult
    pre_cleanup_project_bytes: int
    delete_candidate_bytes: int
    preserved_bytes: int
    freed_bytes: int = 0


def _safe_rimraf(runner: Any, path: Path) -> None:
    try:
        runner(path)
    except OSError:
        return


def _path_still_present(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return True


def _merge_reconstruction_metadata(
    preserved: PreservedSetResult, paths: list[Path]
) -> PreservedSetResult:
    if not paths:
        return preserved
    return replace(
        preserved,
        reconstruction_metadata=list(preserved.reconstruction_metadata) + paths,
    )


def _with_shared_artcraft(raw_dir, preserved):
    from avo.timeline.artcraft_packages import shared_native_package_paths

    try:
        paths = list(shared_native_package_paths(raw_dir / "edit"))
    except (OSError, ValueError, RuntimeError) as error:
        raise PreservedSetViolation(
            f"Cannot verify the shared ArtCraft library: {error}"
        ) from error
    return _merge_reconstruction_metadata(preserved, paths)


def _execute_deletes(delete_list: list[Path], runner: Any) -> int:
    unlink_skip = 0
    for path in delete_list:
        _safe_rimraf(runner, path)
        if _path_still_present(path):
            unlink_skip += 1
    return unlink_skip


def _maybe_purge_session(session_id: str | None, *, purge_session: bool) -> None:
    if not session_id or not purge_session:
        return
    from avo.scratch import ScratchError, purge_session_tmp

    try:
        purged = purge_session_tmp(session_id)
    except ScratchError:
        purged = False
    if purged:
        print(f"scratch purged: session {session_id}")


def _cleanup_preserved_set(
    raw_dir: Path,
    master_basename: str,
    initial_transcript: Path | None,
    *,
    project_path=None,
) -> PreservedSetResult:
    """Verify once here; never consume an externally cached reconstruction pass."""
    if not raw_dir.is_dir():
        raise SystemExit(f"rawDir does not exist: {raw_dir}")
    timeline = _timeline_directory(raw_dir, project_path)
    if not _canonical_cleanup_required(timeline):
        _require_unselected_import_storage(timeline)
        errors = verify_preserved_complete(
            raw_dir,
            master_basename,
            initial_transcript=initial_transcript,
            project_path=project_path,
        )
        if errors:
            raise SystemExit("\n".join(errors))
        return resolve_preserved_set(
            raw_dir,
            master_basename,
            initial_transcript=initial_transcript,
            project_path=project_path,
        )
    from avo.timeline.reconstruction import verify_reconstruction_bundle

    try:
        bundle = verify_reconstruction_bundle(
            raw_dir, timeline / "reconstruction-bundle.json", project_path=project_path
        )
    except Exception as error:
        raise SystemExit(
            f"invalid or missing reconstruction bundle: {error}"
        ) from error
    preserved = _preserved_from_metadata(
        raw_dir,
        master_basename,
        [
            timeline / "reconstruction-bundle.json",
            *(raw_dir / entry["path"] for entry in bundle["files"]),
        ],
        initial_transcript=initial_transcript,
        project_path=project_path,
    )
    errors = _preserved_artifact_errors(
        raw_dir,
        master_basename,
        preserved,
        external_sources=bundle.get("externalSources", []),
    )
    if errors:
        raise SystemExit("\n".join(errors))
    return preserved


def run_cleanup(
    raw_dir: Path,
    master_basename: str,
    *,
    dry_run: bool = False,
    initial_transcript: Path | None = None,
    rimraf_runner: Any | None = None,
    session_id: str | None = None,
    purge_session: bool = True,
    project_path: Path | None = None,
) -> CleanupRunResult:
    raw_dir = Path(raw_dir).resolve()
    workspace = _timeline_workspace(raw_dir, project_path)
    if workspace is None:
        _refuse_unknown_canonical_target(raw_dir)
    timeline = workspace.timeline_dir if workspace else raw_dir / "edit" / "timeline"
    has_imports = _import_storage_present(timeline)
    from avo.timeline.store import timeline_writer

    guard = (
        timeline_writer(timeline)
        if _canonical_cleanup_required(timeline) or has_imports
        else nullcontext()
    )
    with guard:
        return _run_guarded_cleanup(
            raw_dir,
            master_basename,
            dry_run=dry_run,
            initial_transcript=initial_transcript,
            rimraf_runner=rimraf_runner,
            session_id=session_id,
            purge_session=purge_session,
            project_path=project_path,
            known_target=workspace is not None,
        )


def _run_guarded_cleanup(
    raw_dir,
    master_basename,
    *,
    dry_run,
    initial_transcript,
    rimraf_runner,
    session_id,
    purge_session,
    project_path,
    known_target,
):
    preserved = _cleanup_preserved_set(
        raw_dir, master_basename, initial_transcript, project_path=project_path
    )
    dests = promote_legacy_reconstruction(
        raw_dir, apply=not dry_run, project_path=project_path
    )
    preserved = _merge_reconstruction_metadata(preserved, dests)
    delete_list, leftover = scan_delete_candidates(raw_dir, preserved)
    preserved = _with_shared_artcraft(raw_dir, preserved)
    if not known_target:
        _refuse_unknown_canonical_candidates(raw_dir, delete_list)
    assert_no_preserved_in_delete_list(preserved, delete_list)

    result = CleanupRunResult(
        paths=delete_list,
        leftover=leftover,
        preserved=preserved,
        pre_cleanup_project_bytes=dir_size(raw_dir),
        delete_candidate_bytes=measure_footprint(delete_list),
        preserved_bytes=measure_footprint(preserved.all_paths),
    )
    if dry_run:
        return result
    _recorded_deletes(
        raw_dir, master_basename, result, rimraf_runner or _default_rimraf_runner
    )
    _maybe_purge_session(
        session_id, purge_session=purge_session and not result.leftover
    )
    return result


def _recorded_deletes(
    raw_dir: Path, master_basename: str, result: CleanupRunResult, runner: Any
) -> None:
    from avo.timeline.store import atomic_write_json

    receipt_path = raw_dir / "edit" / "cleanup" / "cleanup-result.json"
    if receipt_path.exists():
        raise PreservedSetViolation(
            "cleanup receipt already exists; review it before another execution"
        )
    planned = [
        {"path": path.relative_to(raw_dir).as_posix(), "bytes": path.stat().st_size}
        for path in result.paths
    ]
    receipt = {
        "schemaVersion": 1,
        "rawDir": str(raw_dir),
        "masterBasename": master_basename,
        "generatedAt": avo_state.now_iso(),
        "status": "in-progress",
        "preCleanupProjectBytes": result.pre_cleanup_project_bytes,
        "deleteCandidateBytes": result.delete_candidate_bytes,
        "planned": planned,
        "deleted": [],
        "freedBytes": 0,
    }
    # Persist intent before any destructive operation; never infer success from a plan.
    atomic_write_json(receipt_path, receipt)
    for path in result.paths:
        if not path.resolve().is_relative_to(raw_dir / "edit"):
            raise PreservedSetViolation(
                f"cleanup target escapes edit directory: {path}"
            )
    result.leftover += _execute_deletes(result.paths, runner)
    receipt["deleted"] = [
        entry for entry in planned if not _path_still_present(raw_dir / entry["path"])
    ]
    result.paths = [raw_dir / entry["path"] for entry in receipt["deleted"]]
    result.freed_bytes = sum(entry["bytes"] for entry in receipt["deleted"])
    receipt.update(
        status="incomplete" if result.leftover else "completed",
        freedBytes=result.freed_bytes,
        leftoverCandidates=result.leftover,
    )
    atomic_write_json(receipt_path, receipt)


def execute_cleanup(
    raw_dir: Path,
    master_basename: str,
    *,
    dry_run: bool = False,
    initial_transcript: Path | None = None,
    rimraf_runner: Any | None = None,
    session_id: str | None = None,
    project_path: Path | None = None,
) -> list[Path]:
    return run_cleanup(
        raw_dir,
        master_basename,
        dry_run=dry_run,
        initial_transcript=initial_transcript,
        rimraf_runner=rimraf_runner,
        session_id=session_id,
        purge_session=True,
        project_path=project_path,
    ).paths


def _default_rimraf_runner(path: Path) -> None:
    import shutil

    try:
        if path.is_file() or path.is_symlink():
            path.unlink(missing_ok=True)
            return
        if path.is_dir():
            npx = "npx.cmd" if sys.platform == "win32" else "npx"
            try:
                subprocess.run([npx, "rimraf", str(path)], check=True)
            except (FileNotFoundError, subprocess.CalledProcessError):
                shutil.rmtree(path, ignore_errors=True)
    except OSError:
        return


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2))


def _cmd_verify(args: argparse.Namespace) -> int:
    errors = verify_preserved_complete(
        Path(args.raw_dir),
        args.master_basename,
        initial_transcript=args.initial_transcript,
    )
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("Preserved set complete.")
    return 0


def _cmd_delete_list(args: argparse.Namespace) -> int:
    raw_dir = Path(args.raw_dir)
    preserved = resolve_preserved_set(
        raw_dir,
        args.master_basename,
        initial_transcript=args.initial_transcript,
    )
    delete_list, leftover = scan_delete_candidates(raw_dir, preserved)
    assert_no_preserved_in_delete_list(preserved, delete_list)

    rel_paths = [_relative_posix(raw_dir, path) for path in delete_list]
    if args.json:
        _print_json(
            compact_cleanup_result(
                status="dry-run",
                candidates=delete_list,
                preserved_count=len(preserved.all_paths),
                leftover_candidates=leftover,
                raw_dir=raw_dir,
                full_paths=bool(getattr(args, "full_paths", False)),
            )
        )
    else:
        for rel in rel_paths:
            print(rel)
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    report = build_inventory_report(
        Path(args.raw_dir),
        args.master_basename,
        pre_json_path=args.pre,
        initial_transcript=args.initial_transcript,
    )
    payload = report.to_dict()
    scratch_report = None
    scratch_meta = None
    if args.scratch_out:
        if not args.session_id:
            print("error: --session-id required with --scratch-out", file=sys.stderr)
            return 1
        from avo.scratch import write_inventory_scratch

        report_path, meta_path = write_inventory_scratch(args.session_id, payload)
        scratch_report = str(report_path)
        scratch_meta = str(meta_path)
        print(f"scratch report: {report_path}")
        print(f"scratch meta: {meta_path}")
        if not args.json:
            print(f"rawDir: {payload['rawDir']}")
            print(f"masterBasename: {payload['masterBasename']}")
            print(f"deleteCandidates: {len(payload['files']['scheduledForDeletion'])}")
            return 0
    if args.json:
        _print_json(
            compact_cleanup_result(
                status="blocked" if report.verify_errors else "dry-run",
                candidates=report.delete_candidates,
                preserved_count=len(report.preserved.all_paths),
                leftover_candidates=report.leftover_candidates,
                space={
                    "preCleanupProjectBytes": report.pre_cleanup_project_bytes,
                    "deleteCandidateBytes": report.delete_candidate_bytes,
                    "preservedBytes": report.preserved_bytes,
                    "freedBytes": None,
                },
                verify_errors=report.verify_errors,
                session_id=args.session_id,
                scratch_report=scratch_report,
                scratch_meta=scratch_meta,
                full_paths=bool(getattr(args, "full_paths", False)),
                raw_dir=report.raw_dir,
            )
        )
    else:
        print(f"rawDir: {payload['rawDir']}")
        print(f"masterBasename: {payload['masterBasename']}")
        print(f"degradedMode: {payload['files']['degradedMode']}")
        print(f"deleteCandidates: {len(payload['files']['scheduledForDeletion'])}")
        print(f"preserved: {len(payload['files']['preserved'])}")
        if report.verify_errors:
            print("verifyErrors:")
            for error in report.verify_errors:
                print(f"  - {error}")
    return 0


def _print_inventory_cleanup_json(
    args: argparse.Namespace, outcome: CleanupRunResult
) -> None:
    dry = args.dry_run
    raw_dir = Path(args.raw_dir)
    _print_json(
        compact_cleanup_result(
            status="dry-run" if dry else "executed",
            candidates=outcome.paths if dry else (),
            deleted=() if dry else outcome.paths,
            preserved_count=len(outcome.preserved.all_paths),
            leftover_candidates=outcome.leftover,
            space={
                "preCleanupProjectBytes": outcome.pre_cleanup_project_bytes,
                "deleteCandidateBytes": outcome.delete_candidate_bytes,
                "preservedBytes": outcome.preserved_bytes,
                "freedBytes": None if dry else outcome.freed_bytes,
            },
            session_id=args.session_id,
            full_paths=bool(getattr(args, "full_paths", False)),
            raw_dir=raw_dir,
        )
    )


def _cmd_cleanup(args: argparse.Namespace) -> int:
    try:
        outcome = run_cleanup(
            Path(args.raw_dir),
            args.master_basename,
            dry_run=args.dry_run,
            initial_transcript=args.initial_transcript,
            session_id=args.session_id,
            purge_session=not args.dry_run,
        )
    except PreservedSetViolation as exc:
        print(str(exc), file=sys.stderr)
        return 1

    raw_dir = Path(args.raw_dir)
    rel_paths = [_relative_posix(raw_dir, path) for path in outcome.paths]
    if getattr(args, "json", False):
        _print_inventory_cleanup_json(args, outcome)
        if not args.dry_run:
            print(f"Deleted {len(rel_paths)} path(s).")
        return 0
    if args.dry_run:
        for rel in rel_paths:
            print(rel)
        return 0
    print(f"Deleted {len(rel_paths)} path(s).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--raw-dir", type=Path, required=True)
    parent.add_argument("--master-basename", required=True)
    parent.add_argument(
        "--initial-transcript",
        type=Path,
        default=None,
        help="Override initial transcript detection.",
    )

    p_verify = sub.add_parser("verify", parents=[parent], help="Check preserved set.")
    p_verify.set_defaults(func=_cmd_verify)

    p_delete = sub.add_parser(
        "delete-list", parents=[parent], help="List safe delete candidates."
    )
    p_delete.add_argument("--json", action="store_true")
    p_delete.add_argument(
        "--full-paths",
        action="store_true",
        help="Include the full relative path list (debug).",
    )
    p_delete.set_defaults(func=_cmd_delete_list)

    p_report = sub.add_parser(
        "report", parents=[parent], help="Build inventory report."
    )
    p_report.add_argument("--pre", type=Path, default=None, help="Path to pre.json.")
    p_report.add_argument("--json", action="store_true")
    p_report.add_argument(
        "--full-paths",
        action="store_true",
        help="Include the full relative path list in JSON (debug).",
    )
    p_report.add_argument(
        "--scratch-out",
        action="store_true",
        help="Write full report under .avo/tmp/learndown/<session-id>/.",
    )
    p_report.add_argument(
        "--session-id",
        default=None,
        help="Session id for scratch-out paths.",
    )
    p_report.set_defaults(func=_cmd_report)

    p_cleanup = sub.add_parser("cleanup", parents=[parent], help="Verify and delete.")
    p_cleanup.add_argument(
        "--dry-run",
        action="store_true",
        help="List delete candidates without calling rimraf.",
    )
    p_cleanup.add_argument("--json", action="store_true")
    p_cleanup.add_argument(
        "--full-paths",
        action="store_true",
        help="Include the full relative path list in JSON (debug).",
    )
    p_cleanup.add_argument(
        "--session-id",
        default=None,
        help=(
            "After successful cleanup, purge all .avo/tmp/<kind>/<session-id>/ "
            "kinds (not dry-run)."
        ),
    )
    p_cleanup.set_defaults(func=_cmd_cleanup)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
