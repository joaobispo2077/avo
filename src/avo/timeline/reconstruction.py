"""Verified compact reconstruction bundle for cleanup and archival."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from avo.master_artifacts import (
    resolve_adjacent_master_sidecars,
    resolve_final_masters,
    resolve_final_transcript,
)

from .contracts import (
    content_hash,
    document_hash_excluding,
    file_fingerprint,
    validate_document,
)
from .store import ArtifactStore, atomic_write_json, now_iso


class ReconstructionError(RuntimeError):
    pass


def _entry(raw_dir: Path, path: Path, role: str) -> dict[str, Any]:
    path = Path(path).resolve()
    if not path.is_file():
        raise ReconstructionError(f"required reconstruction file missing: {path}")
    fingerprint = file_fingerprint(path)
    return {
        "path": path.relative_to(raw_dir.resolve()).as_posix(),
        "sha256": fingerprint["sha256"],
        "sizeBytes": fingerprint["sizeBytes"],
        "role": role,
    }


def _fingerprinted_refs(value: Any):
    if isinstance(value, dict):
        if value.get("sha256") and (value.get("locator") or value.get("path")):
            yield value
        for child in value.values():
            yield from _fingerprinted_refs(child)
    elif isinstance(value, list):
        for child in value:
            yield from _fingerprinted_refs(child)


def _head_media_refs(raw_dir: Path, artifact: dict[str, Any]):
    store = ArtifactStore(raw_dir / artifact["path"])
    index = store.load_index()
    if index["artifactType"] not in ("cmap", "bmap", "tracks", "animation", "sync-map"):
        # Ledger snapshots retain historical identities, not current media requirements.
        return
    head = next(
        (
            ref
            for ref in index["revisionRefs"]
            if ref["revisionId"] == index["headRevisionId"]
        ),
        None,
    )
    if head is not None:
        revision = json.loads(
            (store.timeline_dir / head["path"]).read_text(encoding="utf-8")
        )
        yield from _fingerprinted_refs(revision["snapshot"])


def _local_media_path(raw_dir: Path, ref: dict[str, Any]) -> Path | None:
    locator = str(ref.get("locator") or ref["path"])
    if "://" in locator:
        return None
    path = Path(locator)
    path = (path if path.is_absolute() else raw_dir / path).resolve()
    return path if path.is_relative_to(raw_dir) else None


def _authoring_files(raw_dir: Path):
    suffixes = {
        ".json",
        ".md",
        ".txt",
        ".html",
        ".css",
        ".js",
        ".ts",
        ".py",
        ".srt",
        ".ass",
    }
    for name in (
        "delivery",
        "review",
        "tools",
        "animations",
        "learndown",
        "motion",
        "intermediates",
        "briefstart",
    ):
        for path in (raw_dir / "edit" / name).rglob("*"):
            if (
                path.is_file()
                and path.suffix.lower() in suffixes
                and "node_modules" not in path.parts
                and not _disposable_motion_path(raw_dir, path)
            ):
                yield path.resolve()
    for path in (raw_dir / "avo.project.json", raw_dir / "edit" / "edl.json"):
        if path.is_file():
            yield path.resolve()


def _disposable_motion_path(raw_dir: Path, path: Path) -> bool:
    relative = path.relative_to(raw_dir / "edit")
    if relative.parts[:2] == ("review", "motion-plan"):
        return True
    if relative.parts[:2] == ("motion", "sound"):
        return len(relative.parts) > 3 and relative.parts[2] in {
            "proposals",
            "requests",
            "receipts",
            "operations",
            "applications",
        }
    return (
        len(relative.parts) > 1
        and relative.parts[0] == "motion"
        and relative.parts[1]
        in {
            "proposals",
            "decisions",
            "requests",
            "receipts",
            "operations",
            "applications",
        }
    )


def _human_final_inputs(raw_dir: Path) -> dict[Path, str]:
    """Keep the delivered authority and its JSON evidence without adopting its claims."""
    manifest = raw_dir / "edit" / "delivery-manifest.json"
    if not manifest.is_file():
        return {}
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    reference = (payload.get("adoption") or {}).get("humanFinalDisposition")
    if not reference:
        return {}
    disposition = _bundled_path(raw_dir, str(reference["path"]))
    payload = json.loads(disposition.read_text(encoding="utf-8"))
    required = {}
    for ref in [reference, *_fingerprinted_refs(payload)]:
        path = _bundled_path(raw_dir, str(ref.get("locator") or ref["path"]))
        if path.suffix.lower() != ".json":
            raise ReconstructionError("human-final authority requires JSON evidence")
        expected = str(ref["sha256"])
        if path in required and required[path] != expected:
            raise ReconstructionError(f"conflicting human-final fingerprints: {path}")
        required[path] = expected
    return required


def _drawing_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ReconstructionError(
            f"cannot read retained drawing metadata: {path}"
        ) from error
    if not isinstance(value, dict):
        raise ReconstructionError(
            f"retained drawing metadata must be an object: {path}"
        )
    return value


def _code_drawn_records(raw_dir: Path):
    paths = set((raw_dir / "edit" / "timeline" / "generated-assets").rglob("*.json"))
    paths.update(
        (raw_dir / "edit" / "derived" / "components").rglob("*.generated-asset.json")
    )
    for path in sorted(paths):
        try:
            record = _drawing_json(path)
        except ReconstructionError:
            # Unidentified legacy metadata retains its existing preservation behavior.
            continue
        generator = record.get("generator")
        if isinstance(generator, dict) and generator.get("adapterId") == "code-drawn":
            yield path, record


def _drawing_disposable_outputs(raw_dir: Path) -> set[Path]:
    outputs = set()
    for _path, record in _code_drawn_records(raw_dir):
        output = record.get("output") or {}
        if isinstance(output, dict) and output.get("locator"):
            path = _local_media_path(raw_dir, output)
            if path is not None and path.suffix == ".mkv":
                outputs.add(path)
    return outputs


def _retain_drawing_ref(
    raw_dir: Path, required: dict[Path, str | None], reference: dict[str, Any]
) -> Path:
    locator = reference.get("locator") or reference.get("path")
    if not isinstance(locator, str) or not locator or "://" in locator:
        raise ReconstructionError(
            "retained drawing dependency requires a local locator"
        )
    path = _bundled_path(raw_dir, locator)
    entry = _entry(raw_dir, path, "drawing-dependency")
    if any(
        field in reference and entry[field] != reference[field]
        for field in ("sha256", "sizeBytes")
    ):
        raise ReconstructionError(
            f"retained drawing dependency fingerprint changed: {path}"
        )
    if path in required and required[path] not in (None, entry["sha256"]):
        raise ReconstructionError(f"conflicting retained drawing fingerprint: {path}")
    required[path] = entry["sha256"]
    return path


def _retain_drawing_manifest(raw_dir: Path, required: dict, reference: dict):
    from avo.motion import MotionError, load_composition

    path = _retain_drawing_ref(raw_dir, required, reference)
    try:
        manifest = load_composition(path)
    except MotionError as error:
        raise ReconstructionError(
            f"retained drawing source is invalid: {error}"
        ) from error
    inputs = {path}
    for section in ("files", "assets", "dependencies"):
        for item in manifest[section]:
            inputs.add(
                _retain_drawing_ref(
                    raw_dir,
                    required,
                    {**item, "path": str(path.parent / item["path"])},
                )
            )
    return path, manifest, inputs


def _retain_drawing_inputs(
    raw_dir: Path, required: dict, inputs: list[dict]
) -> set[Path]:
    return {
        _retain_drawing_ref(raw_dir, required, item["fingerprint"]) for item in inputs
    }


def _validate_retained_drawing_binding(
    manifest: dict, lock: dict, record: dict
) -> None:
    extension = record["parameters"]["codeDrawn"]
    identities = {
        "instanceId": lock["instanceId"],
        "manifestRef": lock["manifestRef"],
        "sourceRevision": manifest["sourceRevision"],
        "drawingRoute": manifest["drawingRoute"],
        "inputLockHash": lock["inputLockHash"],
        "renderContractHash": content_hash(manifest["renderContract"]),
        "inputsHash": lock["inputsHash"],
    }
    if any(extension.get(key) != expected for key, expected in identities.items()):
        raise ReconstructionError(
            "retained drawing receipt and original input lock disagree"
        )
    canonical = lock["bindingMode"] == "canonical"
    if ("canonicalInputLock" in extension) != canonical or extension.get(
        "canonicalInputLock"
    ) != lock.get("canonicalInputLock"):
        raise ReconstructionError(
            "retained drawing receipt changes its original binding mode"
        )
    observations = [
        (record["generator"], lock["generator"]),
        (lock["renderContractHash"], identities["renderContractHash"]),
        (extension["captureEvidence"].get("environment"), lock["environment"]),
        (record["environment"]["platform"], lock["environment"]["platform"]),
        (record["environment"]["dependencies"], lock["environment"]["dependencies"]),
    ]
    if any(actual != expected for actual, expected in observations):
        raise ReconstructionError(
            "retained drawing generator/render environment differs from its lock"
        )


def _retain_code_drawn_record(raw_dir: Path, required: dict, record: dict) -> None:
    from avo.motion import MotionError, validate_input_lock

    extension = record["parameters"]["codeDrawn"]
    _manifest_path, manifest, source_paths = _retain_drawing_manifest(
        raw_dir, required, extension["manifestRef"]
    )
    lock_path = _retain_drawing_ref(raw_dir, required, extension["inputLockRef"])
    try:
        lock = validate_input_lock(_drawing_json(lock_path))
    except MotionError as error:
        raise ReconstructionError(
            f"invalid retained drawing input lock: {error}"
        ) from error
    _validate_retained_drawing_binding(manifest, lock, record)
    locked_inputs = _retain_drawing_inputs(raw_dir, required, lock["inputs"])
    receipt_inputs = _retain_drawing_inputs(raw_dir, required, record["inputs"])
    if (
        not source_paths <= locked_inputs
        or not (locked_inputs | {lock_path}) <= receipt_inputs
    ):
        raise ReconstructionError(
            "retained drawing dependency/input-lock coverage is incomplete"
        )


def _retain_generated_record(
    raw_dir: Path,
    required: dict,
    path: Path,
    *,
    record_hash: str | None = None,
) -> None:
    from .contracts import ContractError

    path = _retain_drawing_ref(raw_dir, required, {"path": str(path)})
    record = _drawing_json(path)
    try:
        validate_document(record, "avo.generated-asset.schema.json")
    except ContractError as error:
        raise ReconstructionError(
            f"invalid retained generated receipt: {path}: {error}"
        ) from error
    seal = document_hash_excluding(record, "recordHash")
    if record.get("recordHash") != seal or record_hash not in (None, seal):
        raise ReconstructionError(f"retained generated receipt hash mismatch: {path}")
    if record["generator"]["adapterId"] == "code-drawn":
        _retain_code_drawn_record(raw_dir, required, record)


def _retain_generated_operation_inputs(
    raw_dir: Path, required: dict, operation: dict
) -> None:
    from .contracts import ContractError

    try:
        validate_document(operation, "avo.proof-plan.schema.json#/$defs/operation")
    except ContractError as error:
        raise ReconstructionError(
            f"invalid retained generated operation: {error}"
        ) from error
    parameters = operation["parameters"]
    reference = parameters["generatedAssetRef"]
    receipt = _bundled_path(raw_dir, reference["locator"])
    _retain_generated_record(
        raw_dir, required, receipt, record_hash=reference["recordHash"]
    )
    _retain_drawing_ref(raw_dir, required, parameters["inputLockRef"])


def _retain_generated_plan_inputs(raw_dir: Path, required: dict) -> None:
    for path in (raw_dir / "edit" / "timeline" / "proof-plans").rglob("*.json"):
        plan = _drawing_json(path)
        graph = plan.get("videoGraph") or {}
        for operation in graph.get("operations") or []:
            if operation.get("kind") in {"generated-clip", "overlay-video"}:
                _retain_generated_operation_inputs(raw_dir, required, operation)


def _retain_code_drawn_files(raw_dir: Path, required: dict) -> None:
    for path, expected in list(required.items()):
        if (
            path.name == "composition.json"
            and _drawing_json(path).get("engine") == "code-drawn"
        ):
            _retain_drawing_manifest(
                raw_dir,
                required,
                {
                    "path": str(path),
                    **({"sha256": expected} if expected is not None else {}),
                },
            )
    for path, _record in _code_drawn_records(raw_dir):
        _retain_generated_record(raw_dir, required, path)
    _retain_generated_plan_inputs(raw_dir, required)


def _required_files(
    raw_dir: Path,
    canonical: list[dict[str, Any]],
    *,
    workspace=None,
    external_artcraft=None,
) -> dict[Path, str | None]:
    """Current local media plus authoring/delivery evidence, not disposable caches."""
    from avo.library.retention import library_paths

    workspace = _canonical_workspace(raw_dir, canonical, workspace)
    required: dict[Path, str | None] = dict.fromkeys(_authoring_files(raw_dir))
    required.update(dict.fromkeys(library_paths(raw_dir)))
    required.update(_human_final_inputs(raw_dir))
    if workspace is not None:
        required.update(_motion_evidence_files(workspace))
        from .editor_retention import retained_editor_files
        from .preparation_retention import retained_preparation_files

        required.update(retained_editor_files(workspace))
        required.update(retained_preparation_files(workspace))
        _retain_sound_files(raw_dir, required, workspace)
        _retain_artcraft_sources(raw_dir, required, workspace, external_artcraft)
    for artifact in canonical:
        for ref in _head_media_refs(raw_dir, artifact):
            path = _local_media_path(raw_dir, ref)
            if path is None:
                continue
            expected = str(ref["sha256"])
            if path in required and required[path] not in (None, expected):
                raise ReconstructionError(
                    f"conflicting canonical media fingerprints: {path}"
                )
            required[path] = expected
    _retain_code_drawn_files(raw_dir, required)
    required.update(
        dict.fromkeys(_import_evidence_paths(raw_dir, canonical, workspace))
    )
    return required


def _retain_artcraft_sources(raw_dir, required, workspace, external):
    from .artcraft_retention import retained_artcraft_files

    try:
        references = retained_artcraft_files(workspace)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ReconstructionError(f"Cannot retain ArtCraft sources: {exc}") from exc
    for reference in references:
        path = Path(reference["locator"])
        if path.is_relative_to(raw_dir):
            if required.get(path) not in (None, reference["sha256"]):
                raise ReconstructionError(
                    f"Conflicting ArtCraft source fingerprint: {path}"
                )
            required[path] = reference["sha256"]
        elif external is not None:
            external.append(reference)


def _retain_sound_files(raw_dir, required, workspace):
    from .sound_sources import reconstruction_sound_sources

    for source in reconstruction_sound_sources(workspace):
        path = _local_media_path(raw_dir, {"locator": source["locator"]})
        if path is None:
            continue
        expected = source["fingerprint"]["sha256"]
        if required.get(path) not in (None, expected):
            raise ReconstructionError(f"conflicting selected sound fingerprint: {path}")
        required[path] = expected


def _motion_evidence_files(workspace):
    from .motion_retention import retained_motion_files

    try:
        return retained_motion_files(workspace)
    except (OSError, ValueError, RuntimeError) as error:
        raise ReconstructionError(
            f"Cannot retain motion authoring evidence: {error}"
        ) from error


def _canonical_workspace(raw_dir, canonical, workspace=None, project_path=None):
    from .workspace import resolve_timeline_workspace

    if workspace is not None:
        return workspace
    cmap = next((row for row in canonical if row.get("role") == "cmap-index"), None)
    if cmap is None:
        return None
    return resolve_timeline_workspace(
        raw_dir,
        project_path=project_path,
        canonical_cmap_path=_bundled_path(raw_dir, cmap["path"]),
    )


def _has_import_history(store):
    for reference in store.load_index()["revisionRefs"]:
        revision = store.revision(reference["revisionId"])
        if revision["snapshot"].get("originRef") or any(
            row.get("kind") == "timeline-import-return"
            for row in revision.get("inputEvidenceRefs", [])
        ):
            return True
    return False


def _import_evidence_paths(raw_dir, canonical, workspace):
    from .import_retention import retained_import_paths

    workspace = _canonical_workspace(raw_dir, canonical, workspace)
    if workspace is None:
        for row in canonical:
            if row.get("role") == "cmap-index" and _has_import_history(
                ArtifactStore(_bundled_path(raw_dir, row["path"]))
            ):
                raise ReconstructionError(
                    "Imported canonical history requires its declared project for evidence retention"
                )
        return []
    marker = workspace.timeline_dir / "import-activation.pending.json"
    if not _has_import_history(workspace.store("cmap")) and not (
        marker.exists() or marker.is_symlink()
    ):
        return []
    try:
        return retained_import_paths(workspace)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ReconstructionError(
            f"Cannot retain canonical import evidence: {exc}"
        ) from exc


def _external_original_refs(workspace):
    from .contracts import fingerprint_stage
    from .sound_sources import reconstruction_sound_sources

    if workspace is None:
        return []
    store = workspace.store("cmap")
    head = store.load_index()["headRevisionId"]
    sources = store.revision(head)["snapshot"].get("sources", []) if head else []
    try:
        sources = sources + reconstruction_sound_sources(workspace)
        with fingerprint_stage(verify_on_exit=True):
            refs = [
                _external_original(workspace.raw_dir.resolve(), source)
                for source in sources
            ]
        return sorted(
            (row for row in refs if row),
            key=lambda row: (row["sourceId"], row["locator"]),
        )
    except (OSError, ValueError) as exc:
        raise ReconstructionError(
            f"External original is missing or changed: {exc}"
        ) from exc


def _external_original(raw_dir, source):
    locator = source.get("locator") or source["fingerprint"].get("locator")
    if not locator:
        raise ReconstructionError(
            "Canonical original requires its fingerprinted locator"
        )
    path = Path(locator)
    path = (path if path.is_absolute() else raw_dir / path).resolve()
    if path.is_relative_to(raw_dir):
        return None
    actual = file_fingerprint(path)
    if any(
        actual[key] != source["fingerprint"][key] for key in ("sha256", "sizeBytes")
    ):
        raise ReconstructionError(f"External original fingerprint changed: {path}")
    return {
        "sourceId": source["sourceId"],
        "locator": str(path),
        "sha256": actual["sha256"],
        "sizeBytes": actual["sizeBytes"],
    }


def _bundled_path(raw_dir: Path, relative: str) -> Path:
    path = (raw_dir / relative).resolve()
    if not path.is_relative_to(raw_dir):
        raise ReconstructionError(f"reconstruction path escapes project: {relative}")
    return path


def _required_entries(
    raw_dir: Path,
    canonical: list[dict[str, Any]],
    *,
    workspace=None,
    external_artcraft=None,
) -> list[dict[str, Any]]:
    entries = []
    for path, expected in _required_files(
        raw_dir, canonical, workspace=workspace, external_artcraft=external_artcraft
    ).items():
        entry = _entry(raw_dir, path, "reconstruction-input")
        if expected is not None and entry["sha256"] != expected:
            raise ReconstructionError(f"canonical media fingerprint changed: {path}")
        entries.append(entry)
    return entries


def _verify_coverage(raw_dir: Path, bundle: dict[str, Any], *, project_path=None):
    workspace = _canonical_workspace(
        raw_dir, bundle["canonicalArtifacts"], project_path=project_path
    )
    files = {entry["path"]: entry for entry in bundle["files"]}
    external_artcraft = []
    for path, expected in _required_files(
        raw_dir,
        bundle["canonicalArtifacts"],
        workspace=workspace,
        external_artcraft=external_artcraft,
    ).items():
        relative = path.relative_to(raw_dir).as_posix()
        entry = files.get(relative)
        if entry is None or (expected is not None and entry["sha256"] != expected):
            raise ReconstructionError(
                f"reconstruction coverage missing or stale: {relative}"
            )
    if external_artcraft != bundle.get("externalArtCraftInputs", []):
        raise ReconstructionError(
            "Reconstruction bundle external ArtCraft inputs changed"
        )
    if _external_original_refs(workspace) != bundle.get("externalSources", []):
        raise ReconstructionError(
            "External original reference coverage is missing or stale"
        )


def _raw_sources(raw_dir: Path) -> list[Path]:
    from avo.library.retention import library_sources

    indexed = library_sources(raw_dir)
    raw_root = raw_dir / "raw"
    if raw_root.is_dir():
        return sorted(
            set(indexed).union(path for path in raw_root.rglob("*") if path.is_file())
        )
    excluded = {"avo.project.json", "EDITLOG.md", "SOURCE-LOG.md"}
    return sorted(
        set(indexed).union(
            path
            for path in raw_dir.iterdir()
            if path.is_file()
            and path.name not in excluded
            and not path.name.startswith(".")
            and not path.name.startswith("avo.wrap.")
        )
    )


def _final_artifacts(raw_dir: Path, master_basename: str) -> tuple[Path, Path]:
    masters = resolve_final_masters(raw_dir, master_basename)
    if not masters:
        raise ReconstructionError("final master is missing")
    master = masters[0]
    transcript = resolve_final_transcript(raw_dir, master_basename)
    if not transcript.is_file():
        raise ReconstructionError("final master JSON transcript is missing")
    payload = json.loads(transcript.read_text(encoding="utf-8"))
    if (payload.get("source") or {}).get("sha256") != file_fingerprint(master)[
        "sha256"
    ]:
        raise ReconstructionError("final transcript is not bound to exact master bytes")
    return master, transcript


def _artifact_graph(
    workspace: Any, raw_dir: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    canonical = []
    graph = []
    for artifact_type in ("cmap", "bmap", "tracks", "animation", "sync-map"):
        store = workspace.store(artifact_type)
        index = store.load_index()
        index_entry = _entry(raw_dir, store.path, f"{artifact_type}-index")
        canonical.append(index_entry)
        graph.append(index_entry)
        graph.extend(
            _entry(
                raw_dir,
                workspace.timeline_dir / ref["path"],
                f"{artifact_type}-revision",
            )
            for ref in index["revisionRefs"]
        )
        graph.extend(
            _entry(
                raw_dir,
                workspace.timeline_dir / ref["path"],
                f"{artifact_type}-event",
            )
            for ref in index["eventRefs"]
        )
    return canonical, graph


def _optional_state_entries(workspace: Any, raw_dir: Path) -> list[dict[str, Any]]:
    paths = (
        workspace.timeline_dir / "pipeline-run.json",
        workspace.timeline_dir / "projection.json",
        workspace.timeline_dir / "migration.json",
        workspace.raw_dir / "edit" / "delivery-manifest.json",
    )
    return [_entry(raw_dir, path, "timeline-state") for path in paths if path.is_file()]


def _review_artifact_refs(review_path: Path):
    review = json.loads(review_path.read_text(encoding="utf-8"))
    evidence = review.get("evidence") or []
    if isinstance(evidence, dict):
        for artifact in evidence.values():
            if not isinstance(artifact, dict) or not artifact.get("locator"):
                raise ReconstructionError(
                    f"invalid legacy review evidence: {review_path}"
                )
            yield artifact["locator"], artifact.get("sha256"), True
        return
    for item in evidence:
        for artifact in item.get("artifacts") or []:
            yield artifact.get("path"), artifact.get("sha256"), False


def _review_entries(workspace: Any, raw_dir: Path) -> list[dict[str, Any]]:
    if not workspace.review_dir.is_dir():
        return []
    roles = {
        "review.json": "review-evidence",
        "approval-gate.md": "review-projection",
        "approval-manifest.json": "review-projection",
    }
    entries = [
        _entry(raw_dir, path, role)
        for filename, role in roles.items()
        for path in sorted(workspace.review_dir.rglob(filename))
    ]
    referenced: dict[Path, str] = {}
    review_root = workspace.review_dir.resolve()
    for review_path in sorted(review_root.rglob("review.json")):
        for locator, expected, legacy in _review_artifact_refs(review_path):
            path = (raw_dir / str(locator or "")).resolve()
            if legacy and not path.is_relative_to(raw_dir):
                raise ReconstructionError(
                    f"legacy review artifact escapes project: {path}"
                )
            if not path.is_relative_to(raw_dir if legacy else review_root):
                continue
            if not path.is_file():
                raise ReconstructionError(
                    f"referenced review artifact is missing: {path}"
                )
            actual = file_fingerprint(path)["sha256"]
            if expected and expected != actual:
                raise ReconstructionError(f"referenced review artifact changed: {path}")
            referenced[path] = actual
    existing = {Path(raw_dir / item["path"]).resolve() for item in entries}
    entries.extend(
        _entry(raw_dir, path, "review-raw-artifact")
        for path in sorted(referenced)
        if path not in existing
    )
    return entries


def _shorts_entries(raw_dir: Path) -> list[dict[str, Any]]:
    from avo.shorts_delivery import preserved_shorts_paths

    return [
        _entry(raw_dir, path, "shorts-preservation")
        for path in preserved_shorts_paths(raw_dir)
    ]


def _json_entries(raw_dir: Path, root: Path, role: str) -> list[dict[str, Any]]:
    if not root.is_dir():
        return []
    return [
        _entry(raw_dir, path, role)
        for path in sorted(root.rglob("*.json"))
        if path.is_file()
    ]


def _lightweight_ancestry_entries(
    workspace: Any, raw_dir: Path
) -> list[dict[str, Any]]:
    return [
        entry
        for directory in ("materializations", "microproofs")
        for entry in _json_entries(
            raw_dir, workspace.timeline_dir / directory, "ancestry-evidence"
        )
    ]


def _iteration_state_groups(
    workspace: Any,
    raw_dir: Path,
    *,
    iteration_ledgers: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    directories = {
        "proofPlans": ("proof-plans", "proof-plan"),
        "candidateSnapshots": ("candidate-snapshots", "candidate-snapshot"),
        "regressionResults": ("regression-results", "regression-result"),
        "generatedAssets": ("generated-assets", "generated-asset"),
        "componentInstances": ("component-instances", "component-instance"),
        "stillExtractionRecords": ("stills", "still-extraction-record"),
        "timelineLearning": ("timeline-learning", "timeline-learning"),
    }
    groups = {
        name: _json_entries(raw_dir, workspace.timeline_dir / dirname, role)
        for name, (dirname, role) in directories.items()
    }
    groups["iterationLedgers"] = iteration_ledgers
    groups["promotionDecisions"] = _json_entries(
        raw_dir,
        workspace.timeline_dir / "promotion-decisions",
        "provider-animation-promotion-decision",
    )
    project_code: list[dict[str, Any]] = []
    disposable = _drawing_disposable_outputs(raw_dir)
    for directory in (
        raw_dir / "edit" / "derived" / "components",
        raw_dir / "edit" / "derived" / "provider-components",
    ):
        if not directory.is_dir():
            continue
        project_code.extend(
            _entry(raw_dir, path, "project-component-code")
            for path in sorted(directory.rglob("*"))
            if path.is_file() and path.resolve() not in disposable
        )
    groups["projectComponentCode"] = project_code
    return groups


def _validate_active_candidate_snapshot(
    workspace: Any, candidate_entries: list[dict[str, Any]]
) -> None:
    pipeline_path = workspace.timeline_dir / "pipeline-run.json"
    if not pipeline_path.is_file():
        return
    run = json.loads(pipeline_path.read_text(encoding="utf-8"))
    active_refs = run.get("activeRefs") or {}
    reference = active_refs.get("activeCandidateSnapshot")
    if reference is None:
        return
    stale_keys = {
        "candidatePath",
        "candidateSha256",
        "candidateIdentityHash",
        "cutCandidateSha256",
        "cutCandidateIdentityHash",
        "transcript",
        "materialization",
        "review",
        "reviewIdentityHash",
        "regressionResult",
        "approval",
        "masterSha256",
    }
    if stale_keys & set(active_refs):
        raise ReconstructionError(
            "candidate lifecycle has more than one active reference"
        )
    suffix = f"/{reference['snapshotId']}.json"
    matches = [entry for entry in candidate_entries if entry["path"].endswith(suffix)]
    if len(matches) != 1:
        raise ReconstructionError("active candidate snapshot is missing or ambiguous")
    snapshot_path = workspace.raw_dir / matches[0]["path"]
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    validate_document(snapshot, "avo.candidate-snapshot.schema.json")
    if snapshot.get("snapshotHash") != reference.get(
        "sha256"
    ) or document_hash_excluding(snapshot, "snapshotHash") != reference.get("sha256"):
        raise ReconstructionError("active candidate snapshot reference is stale")


def _iteration_ledger_graph(
    workspace: Any, raw_dir: Path
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    path = workspace.timeline_dir / "iteration-ledger.json"
    if not path.is_file():
        return None, []
    index = ArtifactStore(path).load_index()
    index_entry = _entry(raw_dir, path, "iteration-ledger-index")
    entries = [index_entry]
    entries.extend(
        _entry(
            raw_dir,
            workspace.timeline_dir / ref["path"],
            "iteration-ledger-revision",
        )
        for ref in index["revisionRefs"]
    )
    entries.extend(
        _entry(
            raw_dir,
            workspace.timeline_dir / ref["path"],
            "iteration-ledger-event",
        )
        for ref in index["eventRefs"]
    )
    return index_entry, entries


def build_reconstruction_bundle(
    workspace: Any,
    *,
    master_basename: str,
    actor: str,
) -> dict[str, Any]:
    raw_dir = workspace.raw_dir.resolve()
    master, transcript = _final_artifacts(raw_dir, master_basename)
    canonical, graph_files = _artifact_graph(workspace, raw_dir)
    graph_files.extend(_optional_state_entries(workspace, raw_dir))
    graph_files.extend(
        _json_entries(raw_dir, workspace.timeline_dir / "approvals", "creator-approval")
    )
    graph_files.extend(
        _entry(raw_dir, sidecar, "master-sidecar")
        for sidecar in resolve_adjacent_master_sidecars(raw_dir, master_basename)
    )
    review_entries = _review_entries(workspace, raw_dir)
    graph_files.extend(review_entries)
    graph_files.extend(_shorts_entries(raw_dir))
    ancestry_entries = _lightweight_ancestry_entries(workspace, raw_dir)
    graph_files.extend(ancestry_entries)
    ledger_index, ledger_entries = _iteration_ledger_graph(workspace, raw_dir)
    if ledger_index is not None:
        canonical.append(ledger_index)
    state_groups = _iteration_state_groups(
        workspace,
        raw_dir,
        iteration_ledgers=ledger_entries,
    )
    _validate_active_candidate_snapshot(workspace, state_groups["candidateSnapshots"])
    for entries in state_groups.values():
        graph_files.extend(entries)
    graph_paths = {entry["path"] for entry in graph_files}
    external_artcraft = []
    graph_files.extend(
        entry
        for entry in _required_entries(
            raw_dir, canonical, workspace=workspace, external_artcraft=external_artcraft
        )
        if entry["path"] not in graph_paths
    )

    raw_entries = [
        _entry(raw_dir, path, "raw-source") for path in _raw_sources(raw_dir)
    ]
    external = _external_original_refs(workspace)
    _require_original_inventory(raw_entries, external)
    master_entry = _entry(raw_dir, master, "final-master")
    transcript_entry = _entry(raw_dir, transcript, "final-transcript")
    files_by_path = {
        item["path"]: item
        for item in [*raw_entries, master_entry, transcript_entry, *graph_files]
    }
    body = {
        "schemaVersion": "1.0.0",
        "videoId": workspace.video_id,
        "createdAt": now_iso(),
        "master": master_entry,
        "finalTranscript": transcript_entry,
        "rawSources": raw_entries,
        **_bundle_external_inputs(external, external_artcraft),
        "canonicalArtifacts": canonical,
        "reviewEvidence": review_entries,
        **state_groups,
        "files": [files_by_path[key] for key in sorted(files_by_path)],
    }
    body["bundleSha256"] = content_hash(body)
    validate_document(body, "avo.reconstruction-bundle.schema.json")
    path = workspace.timeline_dir / "reconstruction-bundle.json"
    atomic_write_json(path, body)
    return body


def _bundle_external_inputs(originals, artcraft):
    references = {"externalSources": originals, "externalArtCraftInputs": artcraft}
    return {key: values for key, values in references.items() if values}


def _require_original_inventory(local, external):
    if not local and not external:
        raise ReconstructionError("raw source inventory is empty")


def _verify_bundle_files(raw_dir: Path, bundle: dict[str, Any]) -> dict[str, Any]:
    """Return only the master fingerprint freshly verified in this file pass."""
    verified_master = None
    for entry in bundle["files"]:
        path = _bundled_path(raw_dir, entry["path"])
        if not path.is_file():
            raise ReconstructionError(f"reconstruction file missing: {entry['path']}")
        current = file_fingerprint(path)
        if (
            current["sha256"] != entry["sha256"]
            or current["sizeBytes"] != entry["sizeBytes"]
        ):
            raise ReconstructionError(f"reconstruction file changed: {entry['path']}")
        if entry["path"] == bundle["master"]["path"]:
            verified_master = current
    if verified_master is None or any(
        verified_master[key] != bundle["master"][key] for key in ("sha256", "sizeBytes")
    ):
        raise ReconstructionError("reconstruction master entry is missing or stale")
    return verified_master


def verify_reconstruction_bundle(
    raw_dir: Path, bundle_path: Path | None = None, *, project_path=None
) -> dict[str, Any]:
    raw_dir = Path(raw_dir).resolve()
    if bundle_path is None:
        from .workspace import resolve_timeline_workspace

        workspace = resolve_timeline_workspace(raw_dir, project_path=project_path)
        directory = (
            workspace.timeline_dir
            if workspace is not None
            else raw_dir / "edit/timeline"
        )
        bundle_path = directory / "reconstruction-bundle.json"
    bundle_path = Path(bundle_path)
    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ReconstructionError(
            f"cannot load reconstruction bundle: {error}"
        ) from error
    validate_document(bundle, "avo.reconstruction-bundle.schema.json")
    expected = bundle["bundleSha256"]
    actual = content_hash(
        {key: value for key, value in bundle.items() if key != "bundleSha256"}
    )
    if expected != actual:
        raise ReconstructionError("reconstruction bundle hash mismatch")
    verified_master = _verify_bundle_files(raw_dir, bundle)
    _verify_coverage(raw_dir, bundle, project_path=project_path)
    transcript = json.loads(
        (raw_dir / bundle["finalTranscript"]["path"]).read_text(encoding="utf-8")
    )
    if (transcript.get("source") or {}).get("sha256") != verified_master["sha256"]:
        raise ReconstructionError(
            "reconstruction final transcript/master binding is stale"
        )
    return bundle
