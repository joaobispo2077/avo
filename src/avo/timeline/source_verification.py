"""Read-only observations of retained original media, never proof authority."""

from __future__ import annotations

import re
import stat
from pathlib import Path

from .contracts import ContractError, content_hash, file_fingerprint, fingerprint_stage
from .lifecycle import PipelineRunStore


def _locator(root, value):
    path = Path(value)
    return path if path.is_absolute() else root / path


def _original_stat(root, path):
    if not path.is_relative_to(root) or ".." in path.parts or ":" in path.name:
        raise ValueError("locator must name a local original under the project root")
    # Inspect from the authorized root towards the leaf. Never traverse a link.
    current = root
    observed = root.lstat()
    for part in path.relative_to(root).parts:
        current /= part
        observed = current.lstat()
        if stat.S_ISLNK(observed.st_mode) or (
            getattr(observed, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("aliased locator")
    if not stat.S_ISREG(observed.st_mode):
        raise ValueError("locator is not a regular file")
    return observed


def _result(row, status, reason):
    return {**row, "status": status, "reason": reason}


def _expected_path(root, source, fingerprint):
    declared = source.get("locator") or fingerprint.get("locator")
    if not isinstance(declared, str) or not declared.strip():
        return None
    path = _locator(root, declared)
    other = fingerprint.get("locator")
    if other and _locator(root, other) != path:
        return None
    return path


def _strict_observation(root, path, first, row, expected):
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        return _result(row, "no-trusted-digest", "retained SHA-256 is unavailable")
    row["payloadBytesRead"] = None
    try:
        with fingerprint_stage():
            actual = file_fingerprint(path)
        last = _original_stat(root, path)
    except (ContractError, FileNotFoundError, ValueError):
        return _result(
            row, "changed-during-check", "media identity changed while reading"
        )
    except OSError:
        return _result(row, "unreadable", "could not read the media payload")
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if (
        any(getattr(last, key) != getattr(first, key) for key in fields)
        or actual["sizeBytes"] != first.st_size
    ):
        return _result(
            row, "changed-during-check", "media identity changed while reading"
        )
    row["payloadBytesRead"] = actual["sizeBytes"]
    status = "content-match" if actual["sha256"] == expected else "content-mismatch"
    return _result(row, status, "compared full payload against retained SHA-256")


def observe_source(root, source, *, mode="fast", override=None):
    root = Path(root).resolve()
    fingerprint = source.get("fingerprint") or {}
    path = _expected_path(root, source, fingerprint)
    size = fingerprint.get("sizeBytes")
    row = {
        "sourceId": source["sourceId"],
        "expectedLocator": str(path) if path else None,
        "expectedName": path.name if path else None,
        "expectedSizeBytes": size,
        "payloadBytesRead": 0,
    }
    if path is None or type(size) is not int or size < 0:
        return _result(
            row, "no-baseline", "exact retained path or size is missing or conflicting"
        )
    if override is not None and _locator(root, override) != path:
        return _result(
            row, "metadata-mismatch", "override differs from the expected path"
        )
    return _observe_file(root, path, size, row, mode, fingerprint.get("sha256"))


def _observe_file(root, path, size, row, mode, digest):
    try:
        measured = _original_stat(root, path)
    except ValueError:
        return _result(
            row,
            "unsafe-locator",
            "locator is aliased or not an authorized original file",
        )
    except FileNotFoundError:
        return _result(row, "missing", "retained path does not exist")
    except OSError:
        return _result(row, "unreadable", "could not examine retained path")
    row["observedSizeBytes"] = measured.st_size
    if size != measured.st_size:
        return _result(
            row, "metadata-mismatch", "file size differs from the retained size"
        )
    if mode == "strict":
        return _strict_observation(root, path, measured, row, digest)
    return _result(
        row, "metadata-match", "path, name and size match without reading media"
    )


def _retained_sources(workspace):
    store = workspace.store("cmap")
    if workspace.artifact_path("cmap").is_file():
        index = store.load_index()
        head = index["headRevisionId"]
        if head:
            state = index["activeState"]
            reference = {
                "kind": "cmap",
                "revisionId": head,
                "activeState": state,
                "sha256": next(
                    ref["contentSha256"]
                    for ref in index["revisionRefs"]
                    if ref["revisionId"] == head
                ),
            }
            if state != "valid":
                return reference, []
            return reference, store.revision(head)["snapshot"].get("sources", [])
    if workspace.pipeline_run_path.is_file():
        state = PipelineRunStore(workspace.pipeline_run_path).load()
        inventory = state["activeRefs"].get("rawInventory")
        if inventory:
            return {
                "kind": "raw-inventory",
                "sha256": content_hash(inventory),
            }, inventory["sources"]
    return None, []


def _plan_locks(plan):
    return {
        key.removeprefix("source:"): digest
        for key, digest in plan["canonicalInputLock"].items()
        if key.startswith("source:")
    }


def _observe_locked(root, source_id, records, locks, overrides, mode):
    matches = records.get(source_id, [])
    if len(matches) != 1:
        return _result(
            {"sourceId": source_id, "payloadBytesRead": 0},
            "no-baseline",
            "one exact retained original is required",
        )
    source = matches[0]
    if (
        locks is not None
        and (source.get("fingerprint") or {}).get("sha256") != locks[source_id]
    ):
        return _result(
            {"sourceId": source_id, "payloadBytesRead": 0},
            "no-baseline",
            "retained identity conflicts with the proof plan",
        )
    return observe_source(root, source, mode=mode, override=overrides.get(source_id))


def _select_sources(sources, source_ids, plan):
    records = {}
    for item in sources:
        records.setdefault(item["sourceId"], []).append(item)
    locks = _plan_locks(plan) if plan is not None else None
    if locks is not None:
        return records, locks, sorted(locks)
    unknown = set(source_ids) - records.keys()
    if unknown:
        raise ValueError(f"unknown source IDs: {', '.join(sorted(unknown))}")
    return records, None, sorted(set(source_ids) or records.keys())


def _retained_basis_conflicts(reference, plan):
    expected = plan["canonicalInputLock"].get("cmap") if plan else None
    return bool(expected and (reference or {}).get("sha256") != expected)


def source_verification(
    workspace, *, mode="fast", source_ids=(), plan=None, overrides=None
):
    """Use only the current retained source records. Never scan or initialize."""
    reference, sources = _retained_sources(workspace)
    stale = _retained_basis_conflicts(reference, plan)
    records, locks, selected = _select_sources(
        [] if stale else sources, source_ids, plan
    )
    rows = [
        _observe_locked(workspace.raw_dir, name, records, locks, overrides or {}, mode)
        for name in selected
    ]
    current, _ = _retained_sources(workspace)
    if current != reference:
        rows = [
            _result(row, "changed-during-check", "retained source baseline changed")
            for row in rows
        ]
    statuses = {row["status"] for row in rows}
    return {
        "schemaVersion": "1.0.0",
        "scope": "source-observation",
        "requestedMode": mode,
        "effectiveMode": mode,
        "status": next(iter(statuses))
        if len(statuses) == 1
        else "mixed"
        if statuses
        else "no-baseline",
        "reason": "retained sources only"
        if rows
        else "no retained sources selected; run sync inventory first",
        "reference": reference,
        "sources": rows,
        **_plan_scope(plan, overrides, selected),
    }


def _plan_scope(plan, overrides, selected):
    if plan is None:
        return {}
    return {
        "proofPlanHash": plan["proofPlanHash"],
        "uninspectedLockKeys": sorted(
            key for key in plan["canonicalInputLock"] if not key.startswith("source:")
        ),
        "uninspectedOverrides": sorted(set(overrides or ()) - set(selected)),
    }
