"""Canonical materialization application services."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from avo.proof_composition import create_sync_materializer, create_timeline_render_port


def probe_display_dimensions(path, stream_index=None):
    from avo.proof_composition import probe_display_dimensions as measure

    return measure(path, stream_index)


def _stat_identity(path: Path) -> dict[str, int]:
    stat = Path(path).stat()
    return {
        "sizeBytes": stat.st_size,
        "mtimeNs": stat.st_mtime_ns,
        "ctimeNs": stat.st_ctime_ns,
        "device": stat.st_dev,
        "inode": stat.st_ino,
    }


def _reuse_key(
    *,
    output_path: Path,
    canonical_input_lock: dict[str, Any],
    render_profile: str,
    projection_hash: str,
) -> str:
    from .contracts import content_hash

    return content_hash(
        {
            "canonicalInputLock": canonical_input_lock,
            "renderProfile": render_profile,
            "projectionHash": projection_hash,
            "outputPath": str(Path(output_path)),
        }
    )


def _reusable_cut_materialization(
    directory: Path,
    *,
    output_path: Path,
    canonical_input_lock: dict[str, Any],
    render_profile: str,
    projection_hash: str,
) -> dict[str, Any] | None:
    """Reuse exact unchanged output without rehashing or rerendering media."""
    import json

    cache_path = directory / "reuse-cache.json"
    if not cache_path.is_file() or not Path(output_path).is_file():
        return None
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    key = _reuse_key(
        output_path=output_path,
        canonical_input_lock=canonical_input_lock,
        render_profile=render_profile,
        projection_hash=projection_hash,
    )
    entry = (cache.get("entries") or {}).get(key)
    if not entry or entry.get("outputStat") != _stat_identity(output_path):
        return None
    record_path = directory / str(entry.get("recordFile") or "")
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    from .contracts import content_hash

    expected = content_hash(
        {name: value for name, value in record.items() if name != "materializationHash"}
    )
    output = record.get("output") or {}
    locator = str(output.get("locator") or output.get("path") or "")
    if (
        record.get("materializationHash") != expected
        or record.get("canonicalInputLock") != canonical_input_lock
        or record.get("renderProfile") != render_profile
        or record.get("projectionHash") != projection_hash
        or locator != str(Path(output_path))
    ):
        return None
    return record


def _remember_reusable_cut(
    directory: Path,
    *,
    record_path: Path,
    output_path: Path,
    canonical_input_lock: dict[str, Any],
    render_profile: str,
    projection_hash: str,
) -> None:
    import json

    from .store import atomic_write_json

    cache_path = directory / "reuse-cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {"schemaVersion": "1.0.0", "entries": {}}
    key = _reuse_key(
        output_path=output_path,
        canonical_input_lock=canonical_input_lock,
        render_profile=render_profile,
        projection_hash=projection_hash,
    )
    cache.setdefault("entries", {})[key] = {
        "recordFile": record_path.name,
        "outputStat": _stat_identity(output_path),
    }
    atomic_write_json(cache_path, cache)


def materialize_synced_raw(
    *,
    picture_path: Path,
    audio_path: Path,
    output_path: Path,
    sync_revision: dict[str, Any],
    expected_picture_sha256: str | None = None,
    expected_audio_sha256: str | None = None,
    materializer: Any | None = None,
) -> dict[str, Any]:
    snapshot = sync_revision.get("snapshot") or {}
    if snapshot.get("status") == "not-applicable":
        raise ValueError("not-applicable Sync has no correction to materialize")
    revision_hash = str(
        sync_revision.get("contentHash") or sync_revision.get("contentSha256") or ""
    )
    if len(revision_hash) != 64:
        raise ValueError("Sync materialization requires exact approved revision hash")
    return (materializer or create_sync_materializer()).materialize(
        picture_path=picture_path,
        audio_path=audio_path,
        output_path=output_path,
        transform=snapshot["transform"],
        sync_revision_hash=revision_hash,
        expected_picture_sha256=expected_picture_sha256,
        expected_audio_sha256=expected_audio_sha256,
    )


def _verify_imported_cut(workspace, revision):
    if revision["snapshot"].get("sourceAssemblyPolicy") == "preserve-import":
        from .proof_plan import ProofPlanCompiler

        ProofPlanCompiler(workspace)._verify_import_sources(revision)


def materialize_cut_proof(
    *,
    workspace: Any,
    cmap_revision_id: str,
    output_path: Path,
    render_port: Any | None = None,
    render_profile: str = "draft",
) -> dict[str, Any]:
    """Project current CMap and render an immutable hash-bound cut proof."""
    import json

    from .contracts import content_hash
    from .projection import write_cmap_projection
    from .store import atomic_write_json, now_iso

    store = workspace.store("cmap")
    revision = store.revision(cmap_revision_id)
    if revision["snapshot"].get("syncRef") is None:
        raise ValueError("CMap cut proof requires exact Sync/N/A basis")
    if store.load_index()["headRevisionId"] != cmap_revision_id:
        raise ValueError("cut proof must render the current CMap head")

    _verify_imported_cut(workspace, revision)

    edl_path, projection = write_cmap_projection(
        workspace,
        store.load(),
        revision_id=cmap_revision_id,
    )
    lock = {
        "cmapRevisionId": cmap_revision_id,
        "cmapRevisionHash": revision["contentHash"],
        "syncRevisionId": revision["snapshot"]["syncRef"]["revisionId"],
        "syncRevisionHash": revision["snapshot"]["syncRef"]["contentSha256"],
        "rawFingerprints": {
            source["sourceId"]: source["fingerprint"]["sha256"]
            for source in revision["snapshot"].get("sources") or []
        },
    }
    directory = workspace.timeline_dir / "materializations" / "cut-proof"
    reusable = _reusable_cut_materialization(
        directory,
        output_path=Path(output_path),
        canonical_input_lock=lock,
        render_profile=render_profile,
        projection_hash=projection["projectionHash"],
    )
    if reusable is not None:
        return reusable

    rendered = (render_port or create_timeline_render_port()).render(
        edl_path,
        Path(output_path),
        profile=render_profile,
    )
    materialization_id = (
        f"cut-proof-{cmap_revision_id}-{rendered['output']['sha256'][:12]}"
    )
    target = (
        workspace.timeline_dir
        / "materializations"
        / "cut-proof"
        / f"{materialization_id}.json"
    )
    invariant = {
        "schemaVersion": "1.0.0",
        "kind": "cut-proof",
        "materializationId": materialization_id,
        "cmapRevisionId": cmap_revision_id,
        "canonicalInputLock": lock,
        "renderProfile": render_profile,
        "projectionHash": projection["projectionHash"],
        "output": rendered["output"],
        "producer": rendered["producer"],
    }
    if target.is_file():
        existing = json.loads(target.read_text(encoding="utf-8"))
        existing_invariant = {
            key: value
            for key, value in existing.items()
            if key not in {"createdAt", "materializationHash"}
        }
        if existing_invariant != invariant:
            raise ValueError(f"immutable materialization collision: {target}")
        expected_hash = content_hash(
            {
                key: value
                for key, value in existing.items()
                if key != "materializationHash"
            }
        )
        if existing.get("materializationHash") != expected_hash:
            raise ValueError(f"immutable materialization hash mismatch: {target}")
        _remember_reusable_cut(
            directory,
            record_path=target,
            output_path=output_path,
            canonical_input_lock=lock,
            render_profile=render_profile,
            projection_hash=projection["projectionHash"],
        )
        return existing

    record = {**invariant, "createdAt": now_iso()}
    record["materializationHash"] = content_hash(record)
    atomic_write_json(target, record)
    _remember_reusable_cut(
        directory,
        record_path=target,
        output_path=output_path,
        canonical_input_lock=lock,
        render_profile=render_profile,
        projection_hash=projection["projectionHash"],
    )
    return record


def _assembly_reuse_key(
    *,
    output_path: Path,
    canonical_input_lock: dict[str, Any],
    render_profile: str,
    projection_hash: str,
    render_contract_hash: str,
    policy_hash: str,
) -> str:
    from .contracts import content_hash

    return content_hash(
        {
            "outputPath": str(Path(output_path).resolve()),
            "canonicalInputLock": canonical_input_lock,
            "renderProfile": render_profile,
            "projectionHash": projection_hash,
            "renderContractHash": render_contract_hash,
            "deliveryFidelityPolicyHash": policy_hash,
        }
    )


def _reusable_assembly_materialization(
    directory: Path,
    *,
    reuse_key: str,
    output_path: Path,
) -> dict[str, Any] | None:
    import json

    from .contracts import content_hash, file_fingerprint

    cache_path = directory / "reuse-cache.json"
    if not cache_path.is_file() or not output_path.is_file():
        return None
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        entry = (cache.get("entries") or {})[reuse_key]
        record_path = directory / str(entry["recordFile"])
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (KeyError, OSError, TypeError, ValueError):
        return None
    expected = content_hash(
        {key: value for key, value in record.items() if key != "materializationHash"}
    )
    if record.get("materializationHash") != expected:
        raise ValueError(
            f"immutable assembly materialization hash mismatch: {record_path}"
        )
    if file_fingerprint(output_path) != record.get("output"):
        return None
    return record


def _remember_reusable_assembly(
    directory: Path,
    *,
    reuse_key: str,
    record_path: Path,
) -> None:
    import json

    from .store import atomic_write_json

    cache_path = directory / "reuse-cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {"schemaVersion": "1.0.0", "entries": {}}
    cache.setdefault("entries", {})[reuse_key] = {"recordFile": record_path.name}
    atomic_write_json(cache_path, cache)


def _validated_policy_hash(
    render_contract: dict[str, Any], policy: dict[str, Any]
) -> str:
    from .contracts import content_hash

    if policy.get("renderContract") != render_contract:
        raise ValueError("delivery-fidelity policy and render contract disagree")
    policy_hash = content_hash(
        {key: value for key, value in policy.items() if key != "policyHash"}
    )
    if policy.get("policyHash") != policy_hash:
        raise ValueError("delivery-fidelity policy hash is invalid")
    return policy_hash


def _assembly_render_hash(
    *,
    lock: dict[str, Any],
    projection_hash: str,
    render_profile: str,
    contract_hash: str,
    policy_hash: str,
    output_path: Path,
) -> str:
    from .contracts import content_hash

    return content_hash(
        {
            "canonicalInputLock": lock,
            "projectionHash": projection_hash,
            "renderProfile": render_profile,
            "renderContractHash": contract_hash,
            "deliveryFidelityPolicyHash": policy_hash,
            "outputPath": str(output_path),
        }
    )


def _render_assembly_output(
    *,
    render_port: Any,
    projection_path: Path,
    output_path: Path,
    render_profile: str,
    render_contract: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    from .contracts import file_fingerprint

    rendered = render_port.render(
        projection_path,
        output_path,
        profile=render_profile,
        render_contract=render_contract,
    )
    actual_output = file_fingerprint(output_path)
    if (rendered.get("output") or {}).get("sha256") != actual_output["sha256"]:
        raise ValueError("renderer output fingerprint does not match rendered bytes")
    return rendered, actual_output


def _assembly_invariant(
    *,
    materialization_id: str,
    lock: dict[str, Any],
    projection_hash: str,
    render_profile: str,
    render_contract: dict[str, Any],
    contract_hash: str,
    render_hash: str,
    lineage: dict[str, Any],
    audiovisual_lineage: dict[str, Any],
    policy: dict[str, Any],
    policy_hash: str,
    output: dict[str, Any],
    producer: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "schemaVersion": "1.1.0",
        "kind": "assembly",
        "materializationId": materialization_id,
        "canonicalInputLock": lock,
        "projectionHash": projection_hash,
        "renderProfile": render_profile,
        "renderContract": render_contract,
        "renderContractHash": contract_hash,
        "renderHash": render_hash,
        "pictureLineage": lineage,
        "pictureLineageHash": lineage["pictureLineageHash"],
        "audiovisualLineage": audiovisual_lineage,
        "audiovisualLineageHash": audiovisual_lineage["lineageHash"],
        "deliveryFidelityPolicy": policy,
        "deliveryFidelityPolicyHash": policy_hash,
        "output": output,
        "producer": producer or {"name": "timeline-render", "version": "unknown"},
    }


def _require_materialized_layer(layer: dict) -> str:
    from .media_admission import is_code_drawn_asset

    source = layer.get("source") or {}
    generator = layer.get("generator") or source.get("generator")
    asset_id = str(
        source.get("generatedAssetId") or layer.get("generatedAssetId") or ""
    )
    code_drawn = is_code_drawn_asset({"generator": generator})
    if (layer.get("generatedSourceRef") or code_drawn) and not asset_id:
        raise ProofMaterializationError(
            "PROOF_GENERATED_ASSET_REQUIRED",
            f"Logical generated layer {layer.get('layerId', '')} is not materialized",
            "generate/admit the declared instance and compile its registered generated asset",
        )
    return asset_id


def _assembly_track_input(layer: dict, carrying: dict) -> dict | None:
    from .picture_lineage import _track_identity

    asset_id = _require_materialized_layer(layer)
    layer_id, source, generator, locator, generated = _track_identity(layer)
    if not locator and not source.get("sha256") and not generator:
        return None
    provenance = layer.get("provenance") or {}
    return {
        **source,
        "nodeId": f"track-{layer_id}",
        "kind": "generated" if generated else "source",
        "role": str(layer.get("role") or "media"),
        "mediaClass": "generated"
        if generated
        else str(provenance.get("mediaClass") or "source"),
        "locator": locator,
        "assetId": asset_id,
        **carrying,
    }


def _assembly_media_inputs(
    revisions: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    cmap_snapshot = revisions["cmap"].get("snapshot") or {}
    originals = list(cmap_snapshot.get("sources") or [])
    contributors: list[dict[str, Any]] = []
    for source in originals:
        fingerprint = source.get("fingerprint") or {}
        contributors.append(
            {
                "nodeId": f"source-{source.get('sourceId', '')}",
                "kind": "source",
                "role": "base",
                "mediaClass": source.get("mediaClass")
                or (
                    "camera-original"
                    if source.get("kind") == "raw"
                    else str(source.get("kind") or "source")
                ),
                "ancestry": source.get("ancestry") or [],
                "locator": str(
                    source.get("locator") or fingerprint.get("locator") or ""
                ),
                **fingerprint,
                "pictureCarrying": True,
                "audioCarrying": True,
            }
        )
    tracks = revisions["tracks"].get("snapshot") or {}
    for group, carrying in (
        ("videoTracks", {"pictureCarrying": True, "audioCarrying": False}),
        ("audioTracks", {"pictureCarrying": False, "audioCarrying": True}),
    ):
        for layer in (tracks.get(group) or {}).get("layers") or []:
            contributor = _assembly_track_input(layer, carrying)
            if contributor is not None:
                contributors.append(contributor)
    return contributors, originals


def _require_master_assembly_inputs(workspace, contributors, admission):
    from .contracts import file_fingerprint

    for item in contributors:
        if not item["locator"] or not item.get("sha256"):
            raise ValueError(
                f"Master requires a fingerprinted source: {item['nodeId']}"
            )
        path = _proof_source_path(workspace.raw_dir, item["locator"])
        if file_fingerprint(path)["sha256"] != item["sha256"]:
            raise ValueError(f"Master source changed: {item['nodeId']} at {path}")
        item["locator"] = str(path)
        if item.get("ancestry") or item.get("mediaClass") in {
            "unknown",
            "unverified",
        }:
            raise ValueError(
                f"Master source ancestry is unverified: {item['nodeId']} at {path}"
            )
        if item["kind"] == "generated" and admission is None:
            raise ValueError(
                f"Master requires generated asset admission: {item['nodeId']} at {path}"
            )


def _preflight_assembly_media(
    workspace: Any,
    revisions: dict[str, dict[str, Any]],
    admission: dict[str, Any] | None,
    *,
    master: bool = False,
) -> None:
    from .media_admission import (
        require_media_admission,
        require_no_forbidden_outputs,
    )
    from .migration import inventory_historical_output_fingerprints

    contributors, cmap_originals = _assembly_media_inputs(revisions)
    configured = admission or {}
    if master:
        _require_master_assembly_inputs(workspace, contributors, admission)
    known_outputs = [
        *(
            inventory_historical_output_fingerprints(
                workspace.raw_dir, timeline_dir=getattr(workspace, "timeline_dir", None)
            )
            if getattr(workspace, "raw_dir", None) is not None
            else []
        ),
        *(configured.get("knownOutputs") or []),
    ]
    require_no_forbidden_outputs(contributors, known_outputs=known_outputs)
    if admission is not None:
        require_media_admission(
            contributors,
            registered_originals=[
                *cmap_originals,
                *(configured.get("registeredOriginals") or []),
            ],
            generated_assets=configured.get("generatedAssets") or {},
            known_outputs=known_outputs,
            code_drawn_verifier=configured.get("codeDrawnVerifier"),
        )


def _persist_assembly_record(
    target: Path, invariant: dict[str, Any], *, clock: Any
) -> dict[str, Any]:
    import json

    from .contracts import content_hash, validate_document
    from .store import atomic_write_json

    if target.is_file():
        existing = json.loads(target.read_text(encoding="utf-8"))
        existing_invariant = {
            key: value
            for key, value in existing.items()
            if key not in {"createdAt", "materializationHash"}
        }
        if existing_invariant != invariant:
            raise ValueError(f"immutable assembly materialization collision: {target}")
        expected_hash = content_hash(
            {
                key: value
                for key, value in existing.items()
                if key != "materializationHash"
            }
        )
        if existing.get("materializationHash") != expected_hash:
            raise ValueError(
                f"immutable assembly materialization hash mismatch: {target}"
            )
        return existing
    record = {**invariant, "createdAt": clock()}
    record["materializationHash"] = content_hash(record)
    validate_document(record, "avo.materialization.schema.json")
    atomic_write_json(target, record)
    return record


def materialize_assembly(
    *,
    workspace: Any,
    output_path: Path,
    render_contract: dict[str, Any],
    delivery_fidelity_policy: dict[str, Any],
    render_port: Any | None = None,
    render_profile: str = "delivery",
    media_admission: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Render and immutably bind a complete canonical timeline assembly."""
    from .contracts import content_hash
    from .lineage import validate_audiovisual_lineage
    from .picture_lineage import (
        build_audiovisual_lineage,
        build_picture_lineage,
        current_assembly_lock,
    )
    from .projection import write_assembly_projection
    from .store import now_iso

    lock, revisions = current_assembly_lock(workspace)
    if ((revisions["tracks"].get("snapshot") or {}).get("audioTracks") or {}).get(
        "sourceMixAdjustments", []
    ) != []:
        raise ValueError(
            "Source-mix adjustments require the canonical ProofPlan renderer; "
            "the legacy assembly renderer cannot apply them"
        )
    master = render_profile in {"master", "delivery"}
    _preflight_assembly_media(workspace, revisions, media_admission, master=master)
    policy_hash = _validated_policy_hash(render_contract, delivery_fidelity_policy)
    projection_path, projection = write_assembly_projection(workspace)
    projection_hash = str(projection["projectionHash"])
    contract_hash = content_hash(render_contract)
    output_path = Path(output_path).resolve()
    render_hash = _assembly_render_hash(
        lock=lock,
        projection_hash=projection_hash,
        render_profile=render_profile,
        contract_hash=contract_hash,
        policy_hash=policy_hash,
        output_path=output_path,
    )
    directory = workspace.timeline_dir / "materializations" / "assembly"
    reuse_key = _assembly_reuse_key(
        output_path=output_path,
        canonical_input_lock=lock,
        render_profile=render_profile,
        projection_hash=projection_hash,
        render_contract_hash=contract_hash,
        policy_hash=policy_hash,
    )
    master_record = {}
    if master:
        master_record = _master_render_binding(
            workspace, output_path, revisions=revisions, contract=render_contract
        )
    else:
        reusable = _reusable_assembly_materialization(
            directory,
            reuse_key=reuse_key,
            output_path=output_path,
        )
        if reusable is not None:
            return reusable

    rendered, actual_output = _render_assembly_output(
        render_port=render_port or create_timeline_render_port(),
        projection_path=projection_path,
        output_path=output_path,
        render_profile=render_profile,
        render_contract=render_contract,
    )
    lineage = build_picture_lineage(
        cmap_revision=revisions["cmap"],
        tracks_revision=revisions["tracks"],
        canonical_input_lock=lock,
        projection_hash=projection_hash,
        output=actual_output,
        render_contract=render_contract,
    )
    audiovisual_lineage = build_audiovisual_lineage(
        cmap_revision=revisions["cmap"],
        tracks_revision=revisions["tracks"],
        canonical_input_lock=lock,
        projection_hash=projection_hash,
        output=actual_output,
        render_contract=render_contract,
        picture_lineage=lineage,
        generated_assets=(media_admission or {}).get("generatedAssets") or {},
    )
    validate_audiovisual_lineage(audiovisual_lineage)
    materialization_id = f"assembly-{render_hash[:12]}-{actual_output['sha256'][:12]}"
    target = directory / f"{materialization_id}.json"
    invariant = _assembly_invariant(
        materialization_id=materialization_id,
        lock=lock,
        projection_hash=projection_hash,
        render_profile=render_profile,
        render_contract=render_contract,
        contract_hash=contract_hash,
        render_hash=render_hash,
        lineage=lineage,
        audiovisual_lineage=audiovisual_lineage,
        policy=delivery_fidelity_policy,
        policy_hash=policy_hash,
        output=actual_output,
        producer=rendered.get("producer"),
    )
    invariant.update(master_record)
    record = _persist_assembly_record(target, invariant, clock=now_iso)
    if not master:
        _remember_reusable_assembly(
            directory,
            reuse_key=reuse_key,
            record_path=target,
        )
    return record


class ProofMaterializationError(RuntimeError):
    def __init__(self, code: str, message: str, remediation: str) -> None:
        super().__init__(message)
        self.code = code
        self.remediation = remediation

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "remediation": self.remediation,
            "blocking": True,
        }


def _validated_absent_tracks(workspace: Any, proof_plan: dict[str, Any]) -> bool:
    from .contracts import content_hash

    if proof_plan.get(
        "checkpoint"
    ) == "cut-proof" and "absent:tracks" in proof_plan.get("canonicalInputLock", {}):
        tracks_index = workspace.store("tracks").load_index()
        from .proof_plan import ProofPlanCompiler

        if (
            not ProofPlanCompiler._empty_index(tracks_index)
            or content_hash(tracks_index)
            != proof_plan["canonicalInputLock"]["absent:tracks"]
            or "tracks" in proof_plan["canonicalInputLock"]
        ):
            raise ProofMaterializationError(
                "PROOF_REVISION_STALE",
                "canonical Tracks absence no longer matches the proof plan",
                "compile a new proof plan from current canonical state",
            )
        return True
    return False


def _resolve_cut_without_tracks(workspace, proof_plan, required, inputs) -> bool:
    from .proof_plan import ProofPlanCompiler

    excluded = ProofPlanCompiler(workspace).require_excluded_cut_descendant(
        proof_plan, "tracks"
    )
    if not excluded and not _validated_absent_tracks(workspace, proof_plan):
        return False
    _require_original_only_plan(proof_plan)
    if excluded:
        _resolve_tracks_audio_inputs(workspace, proof_plan, {}, required, inputs)
    return True


def _required_proof_sources(proof_plan: dict[str, Any]) -> set[str]:
    return {
        key.removeprefix("source:")
        for key in proof_plan.get("canonicalInputLock") or {}
        if key.startswith("source:")
    }


def _require_generated_proof_binding(
    workspace: Any, extension: dict, proof_lock: dict, asset_id: str
) -> None:
    from avo.motion import canonical_code_drawn_binding

    binding = canonical_code_drawn_binding(workspace, extension["instanceId"])
    manifest = (
        Path(workspace.raw_dir) / binding["reference"]["manifestRef"]["path"]
    ).resolve()
    if (
        binding["canonicalInputLock"] != extension["canonicalInputLock"]
        or manifest != Path(extension["manifestRef"]["path"]).resolve()
        or binding["reference"]["manifestRef"]["sha256"]
        != extension["manifestRef"]["sha256"]
    ):
        raise ValueError(f"generated logical source is stale: {asset_id}")
    if (
        proof_lock.get("input-lock:" + extension["instanceId"])
        != extension["inputLockHash"]
    ):
        raise ValueError(f"generated input lock differs from proof lock: {asset_id}")


def _generated_proof_inputs(workspace: Any, proof_lock: dict) -> dict[str, dict]:
    if not any(key.startswith("generated:") for key in proof_lock):
        return {}
    from .generated_assets import GeneratedAssetService

    service = GeneratedAssetService(workspace)
    inputs = {}
    for key, expected in proof_lock.items():
        if not key.startswith("generated:"):
            continue
        asset_id = key.removeprefix("generated:")
        record = service.load(asset_id)
        if record["recordHash"] != expected:
            raise ValueError(f"generated receipt differs from proof lock: {asset_id}")
        if not record["output"].get("locator"):
            raise ValueError(f"generated output locator is missing: {asset_id}")
        value = {
            "path": Path(record["output"]["locator"]),
            "kind": "generated",
            "mediaClass": "generated",
            "generatedAssetRef": {
                "assetId": asset_id,
                "recordHash": record["recordHash"],
                "locator": str(service.path(asset_id)),
            },
            "ancestry": deepcopy(record["inputs"]),
        }
        input_lock = _generated_proof_input_lock(workspace, record, proof_lock)
        if input_lock is not None:
            value["inputLockRef"] = input_lock
        inputs[key] = value
    return inputs


def _generated_proof_input_lock(workspace, record, proof_lock):
    asset_id = record["assetId"]
    parameters = record.get("parameters") or {}
    code_drawn = parameters.get("codeDrawn")
    if code_drawn:
        _require_generated_proof_binding(workspace, code_drawn, proof_lock, asset_id)
        return deepcopy(code_drawn["inputLockRef"])
    artcraft = parameters.get("artcraft")
    if artcraft is None:
        return None
    if proof_lock.get("input-lock:" + asset_id) != artcraft["bindingHash"]:
        raise ValueError(f"ArtCraft input lock differs from proof lock: {asset_id}")
    reference = artcraft["bindingRef"]
    return {"path": reference["locator"], "sha256": reference["sha256"]}


def _require_original_only_plan(plan: dict) -> None:
    if any(
        key.startswith(("generated:", "generated-still:", "generated-audio:"))
        for key in plan.get("canonicalInputLock") or {}
    ):
        raise ValueError("generated proof inputs require current canonical Tracks")


def _proof_source_path(raw_dir: Path, locator: Any) -> Path:
    path = Path(str(locator))
    return (path if path.is_absolute() else Path(raw_dir) / path).resolve()


def _locked_audio_trim_source(parameters, required, proof_lock, raw_dir):
    source_id = str(parameters.get("sourceId") or "")
    source = parameters.get("source")
    if source_id not in required or not isinstance(source, dict):
        return None
    digest, locator = source.get("sha256"), source.get("locator")
    if digest is not None and digest != proof_lock["source:" + source_id]:
        raise ValueError(f"audio source ID differs from its proof lock: {source_id}")
    return source_id, {
        "sha256": digest,
        "path": _proof_source_path(raw_dir, locator) if locator else None,
        "mediaClass": source.get("mediaClass"),
        "ancestry": deepcopy(source.get("ancestry")),
    }


def _locked_audio_trim_sources(proof_plan, required, raw_dir):
    sources = {}
    lock = proof_plan.get("canonicalInputLock") or {}
    for operation in (proof_plan.get("audioGraph") or {}).get("operations") or []:
        if operation.get("kind") != "trim":
            continue
        value = _locked_audio_trim_source(
            operation.get("parameters") or {}, required, lock, raw_dir
        )
        if value is None:
            continue
        source_id, source = value
        if source_id in sources and sources[source_id] != source:
            raise ValueError(f"conflicting audio source ID descriptors: {source_id}")
        sources[source_id] = source
    return sources


def _audio_track_origin(layer, raw_dir):
    source = layer["source"]
    provenance = layer.get("provenance") or {}
    media_class = provenance.get("mediaClass", source.get("mediaClass", "source"))
    ancestry = provenance.get("ancestry", source.get("ancestry", []))
    if (
        source.get("mediaClass", media_class) != media_class
        or source.get("ancestry", ancestry) != ancestry
    ):
        raise ValueError("conflicting Tracks audio origin metadata")
    if provenance.get("originalOnly") is False:
        media_class = "unknown"
    return {
        "path": _proof_source_path(raw_dir, source["locator"]),
        "mediaClass": media_class,
        "ancestry": deepcopy(ancestry),
    }


def _audio_track_identity_matches(layer, descriptor, raw_dir):
    source = layer.get("source") or {}
    return (
        source.get("sha256") == descriptor["sha256"]
        and bool(source.get("locator"))
        and _proof_source_path(raw_dir, source["locator"]) == descriptor["path"]
    )


def _matching_audio_track_origin(snapshot, descriptor, raw_dir):
    origins = [
        _audio_track_origin(layer, raw_dir)
        for layer in (snapshot.get("audioTracks") or {}).get("layers") or []
        if _audio_track_identity_matches(layer, descriptor, raw_dir)
    ]
    if origins and any(origin != origins[0] for origin in origins[1:]):
        raise ValueError("ambiguous Tracks audio source origin metadata")
    return origins[0] if origins else None


def _audio_descriptor_origin(descriptor):
    if any(value is None for value in descriptor.values()):
        return None
    origin = deepcopy(descriptor)
    origin.pop("sha256")
    return origin


def _resolve_tracks_audio_inputs(workspace, proof_plan, snapshot, required, inputs):
    descriptors = _locked_audio_trim_sources(proof_plan, required, workspace.raw_dir)
    for source_id, descriptor in descriptors.items():
        origin = _audio_descriptor_origin(descriptor)
        if origin is None:
            continue
        if source_id in inputs:
            existing = {
                **inputs[source_id],
                "path": Path(inputs[source_id]["path"]).resolve(),
            }
            if existing != origin:
                raise ValueError(
                    f"audio source ID conflicts with canonical input: {source_id}"
                )
            continue
        candidate = _matching_audio_track_origin(
            snapshot, descriptor, workspace.raw_dir
        )
        if (
            candidate == origin
            and origin["mediaClass"] == "source"
            and origin["ancestry"] == []
        ):
            inputs[source_id] = origin


def _resolve_generated_audio_inputs(proof_plan, inputs):
    from .artcraft_audio import resolve_generated_audio_trim

    graph = proof_plan.get("audioGraph") or {}
    nodes = {node["nodeId"]: node for node in graph.get("nodes", [])}
    for operation in graph.get("operations", []):
        parameters = operation["parameters"]
        if operation["kind"] != "trim" or parameters.get("generatedAudioRef") is None:
            continue
        source_id = parameters["sourceId"]
        audio = resolve_generated_audio_trim(
            parameters, proof_plan["canonicalInputLock"], nodes[parameters["nodeId"]]
        )
        origin = {
            "path": Path(audio["locator"]),
            "mediaClass": "generated-asset",
            "ancestry": [],
        }
        if source_id in inputs and inputs[source_id] != origin:
            raise ValueError(
                f"Generated audio conflicts with a canonical source: {source_id}"
            )
        inputs[source_id] = origin


def canonical_proof_media_inputs(
    workspace: Any, proof_plan: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Resolve locked source IDs from canonical CMap/Tracks without proof media."""
    required = _required_proof_sources(proof_plan)
    inputs: dict[str, dict[str, Any]] = {}
    cmap_index = workspace.require_active("cmap")
    cmap = workspace.store("cmap").revision(cmap_index["headRevisionId"])
    for source in (cmap.get("snapshot") or {}).get("sources") or []:
        source_id = str(source.get("sourceId") or "")
        if source_id not in required:
            continue
        fingerprint = source.get("fingerprint") or {}
        locator = source.get("locator") or fingerprint.get("locator")
        if locator:
            path = Path(str(locator))
            if not path.is_absolute():
                path = Path(workspace.raw_dir) / path
            inputs[source_id] = {
                "path": path,
                "mediaClass": str(source.get("mediaClass") or "source"),
                "ancestry": deepcopy(source.get("ancestry") or []),
            }
    if _resolve_cut_without_tracks(workspace, proof_plan, required, inputs):
        return inputs
    tracks_index = workspace.require_active("tracks")
    tracks = workspace.store("tracks").revision(tracks_index["headRevisionId"])
    snapshot = tracks.get("snapshot") or {}
    for group in ("videoTracks", "audioTracks"):
        for layer in (snapshot.get(group) or {}).get("layers") or []:
            source = layer.get("source") or {}
            source_id = str(source.get("sourceId") or source.get("assetId") or "")
            if source_id not in required or source_id in inputs:
                continue
            locator = source.get("locator")
            if locator:
                path = Path(str(locator))
                if not path.is_absolute():
                    path = Path(workspace.raw_dir) / path
                inputs[source_id] = {
                    "path": path,
                    "mediaClass": str(
                        (layer.get("provenance") or {}).get("mediaClass") or "source"
                    ),
                    "ancestry": deepcopy(source.get("ancestry") or []),
                }
    _resolve_generated_audio_inputs(proof_plan, inputs)
    _resolve_tracks_audio_inputs(workspace, proof_plan, snapshot, required, inputs)
    inputs.update(
        _generated_proof_inputs(workspace, proof_plan.get("canonicalInputLock") or {})
    )
    return inputs


def _proof_plan_value(workspace: Any, proof_plan: dict[str, Any] | str | Path):
    from .proof_plan import ProofPlanCompiler

    compiler = ProofPlanCompiler(workspace)
    if isinstance(proof_plan, dict):
        value = proof_plan
        from .contracts import document_hash_excluding

        if value.get("proofPlanHash") != document_hash_excluding(
            value, "proofPlanHash"
        ):
            raise ProofMaterializationError(
                "PROOF_PLAN_HASH_MISMATCH",
                "proof plan changed after compilation",
                "restore the immutable plan or compile a new one",
            )
        from .contracts import validate_proof_plan_document

        validate_proof_plan_document(value)
        return compiler, value
    return compiler, compiler.load(proof_plan)


def _proof_readiness(render_port: Any, plan: dict[str, Any]) -> dict[str, Any]:
    if not hasattr(render_port, "proof_tool_readiness"):
        raise ProofMaterializationError(
            "PROOF_TOOL_READINESS_UNKNOWN",
            "proof renderer does not expose tool readiness",
            "use a registered proof renderer with a readiness probe",
        )
    result = render_port.proof_tool_readiness(plan)
    if not isinstance(result, dict):
        raise ProofMaterializationError(
            "PROOF_TOOL_READINESS_INVALID",
            "proof renderer returned invalid readiness evidence",
            "repair the renderer readiness adapter",
        )
    normalized = {
        str(key): value if key == "cameraEnvironmentHash" else bool(value)
        for key, value in result.items()
    }
    normalized.setdefault(
        "proof-plan-executor", hasattr(render_port, "render_proof_plan")
    )
    return normalized


def _configured_proof_port(render_port: Any, workspace: Any, plan: dict) -> Any:
    port = render_port or create_timeline_render_port()
    configure = getattr(port, "for_proof_plan", None)
    return configure(workspace, plan) if configure is not None else port


def default_proof_readiness(
    plan: dict[str, Any], *, workspace: Any = None
) -> dict[str, Any]:
    """Probe the selected default renderer through the outer composition boundary."""
    port = (
        _configured_proof_port(None, workspace, plan)
        if workspace is not None
        else create_timeline_render_port()
    )
    return _proof_readiness(port, plan)


def _proof_render(
    render_port: Any,
    plan: dict[str, Any],
    output: Path,
    *,
    window: dict[str, int] | None,
) -> dict[str, Any]:
    if not hasattr(render_port, "render_proof_plan"):
        raise ProofMaterializationError(
            "PROOF_RENDER_ADAPTER_UNAVAILABLE",
            "renderer cannot consume an immutable ProofPlan",
            "use the ProofPlan-aware timeline render adapter",
        )
    rendered = render_port.render_proof_plan(
        plan,
        Path(output),
        window=deepcopy(window),
    )
    if not Path(output).is_file():
        raise ProofMaterializationError(
            "PROOF_OUTPUT_MISSING",
            f"renderer did not create the declared output: {output}",
            "inspect the registered renderer failure and rerun this exact plan",
        )
    from .contracts import file_fingerprint

    actual = file_fingerprint(Path(output))
    declared = rendered.get("output") or {}
    if declared.get("sha256") != actual["sha256"]:
        raise ProofMaterializationError(
            "PROOF_OUTPUT_FINGERPRINT_MISMATCH",
            "renderer output identity differs from the produced bytes",
            "repair the renderer output record before review",
        )
    result = {**rendered, "output": actual}
    from .sound_mix_review import summarize_sound_mix

    sound_review = summarize_sound_mix(plan, result, window)
    if sound_review is not None:
        result["soundMixReview"] = sound_review
    return result


def _cutting_window_verification(port, plan, output, window):
    cutting = plan.get("validationPlan", {}).get("cutting") or {}
    if not cutting.get("required"):
        return None
    verifier = getattr(port, "verify_cutting_window", None)
    if verifier is None:
        return {"status": "blocked", "code": "CUTTING_VERIFICATION_REQUIRED"}
    report = verifier(plan, Path(output["locator"]), window=deepcopy(window))
    if not isinstance(report, dict):
        return {"status": "blocked", "code": "CUTTING_VERIFICATION_INVALID"}
    if (
        report.get("candidateSha256") != output["sha256"]
        or report.get("proofPlanHash") != plan["proofPlanHash"]
        or report.get("graphHash") != cutting["graphHash"]
    ):
        return {"status": "blocked", "code": "CUTTING_VERIFICATION_STALE"}
    return report


def _attach_cutting_verification(port, plan, result, frame_range):
    verification = _cutting_window_verification(
        port, plan, result["output"], frame_range
    )
    if verification is None:
        return
    result["verification"] = verification
    if verification.get("status") != "pass":
        result["status"] = str(verification.get("status") or "blocked")


_MICROPROOF_CHECKPOINT_BATCH = 16
_MICROPROOF_RESUME_SCHEMA = "2.0.0"


def _microproof_bounds(window):
    return {
        "startFrame": window["startFrame"],
        "endFrameExclusive": window["endFrameExclusive"],
    }


def _microproof_runtime_hash(port):
    from .contracts import content_hash

    observe = getattr(port, "proof_checkpoint_runtime", None)
    if observe is None:
        # Existing injected renderer/test ports remain bound to the compiled plan.
        return content_hash({})
    observed = observe()
    return content_hash(observed) if observed is not None else None


def _owned_microproof_directory(workspace, plan):
    directory = (
        Path(workspace.timeline_dir).resolve() / "microproofs" / plan["proofPlanId"]
    )
    if directory.resolve() != directory:
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_OUTPUT_STALE",
            "microproof directory is aliased outside its owned path",
            "restore the proof workspace's owned microproof directory",
        )
    return directory


def _persist_microproof_gate(directory, gate):
    import json

    from .contracts import content_hash
    from .store import write_immutable_json

    gate["gateHash"] = content_hash(
        {key: value for key, value in gate.items() if key != "gateHash"}
    )
    gate_path = directory / f"gate-{gate['gateHash'][:12]}.json"
    write_immutable_json(gate_path, gate)
    return {**json.loads(json.dumps(gate)), "path": str(gate_path)}


def render_proof_microproofs(
    *,
    workspace: Any,
    proof_plan: dict[str, Any] | str | Path,
    media_inputs: dict[str, Any],
    render_port: Any | None = None,
) -> dict[str, Any]:
    """Settle required windows from the exact graph, resuming verified checks."""
    from .proof_checkpoints import proof_request_scope
    from .review_runner import select_microproof_windows

    compiler, plan = _proof_plan_value(workspace, proof_plan)
    port = _configured_proof_port(render_port, workspace, plan)
    windows = select_microproof_windows(plan)
    directory = _owned_microproof_directory(workspace, plan)
    request_scope = proof_request_scope(workspace)
    preflight, results, runtime_hash, batch_count = _render_required_microproofs(
        port, plan, windows, directory, compiler, media_inputs, request_scope, workspace
    )
    gate = {
        "schemaVersion": _MICROPROOF_RESUME_SCHEMA,
        "proofPlanId": plan["proofPlanId"],
        "proofPlanHash": plan["proofPlanHash"],
        "preflightHash": preflight["reportHash"],
        "requestScope": request_scope,
        "checkpointRuntimeHash": runtime_hash,
        "requiredWindows": [_microproof_bounds(item) for item in windows],
        "results": results,
        "status": (
            "pass"
            if results and all(item["status"] == "pass" for item in results)
            else "fail"
        ),
        "gateHash": "",
    }
    _record_cutting_coverage(plan, gate)
    if gate["status"] == "pass" and batch_count > 1:
        _require_encoded_windows(workspace, plan, gate)
    if "cameraEnvironmentHash" in preflight:
        gate["cameraEnvironmentHash"] = preflight["cameraEnvironmentHash"]
    return _persist_microproof_gate(directory, gate)


def _render_microproof_window(port, plan, window, output):
    frame_range = _microproof_bounds(window)
    result = {
        "window": frame_range,
        "reasons": list(window["reasons"]),
        "operationIds": list(window["operationIds"]),
    }
    try:
        rendered = _proof_render(port, plan, output, window=frame_range)
        result.update(
            status=str(rendered.get("status") or "pass"),
            output=rendered["output"],
            graphHash=str(rendered.get("graphHash") or ""),
        )
        camera = (rendered.get("producer") or {}).get("camera")
        if camera is not None:
            result["cameraProvenance"] = deepcopy(camera)
        if "soundMixReview" in rendered:
            result["soundMixReview"] = rendered["soundMixReview"]
        _attach_cutting_verification(port, plan, result, frame_range)
    except Exception as exc:
        result.update(status="fail", error=str(exc))
    return result


def _reusable_microproof(checkpoint, plan, window, directory, index):
    result = checkpoint.load()
    if (
        not result
        or result.get("status") != "pass"
        or result.get("reasons") != window["reasons"]
        or result.get("operationIds") != window["operationIds"]
    ):
        return None
    if not _matches_encoded_window(
        result, _microproof_bounds(window), directory, plan, index, resumable=True
    ):
        return None
    cutting = plan.get("validationPlan", {}).get("cutting") or {}
    if cutting.get("required"):
        try:
            _require_cutting_result(plan, cutting, result)
        except ProofMaterializationError:
            return None
    return result


def _microproof_window_attempt(
    checkpoint, claims, port, plan, window, directory, index
):
    from uuid import uuid4

    if checkpoint is not None:
        cached = _reusable_microproof(checkpoint, plan, window, directory, index)
        if cached is not None:
            return cached, False
        claims.enter_context(checkpoint.claim())
        cached = _reusable_microproof(checkpoint, plan, window, directory, index)
        if cached is not None:
            return cached, False
    suffix = Path(plan["output"]["path"]).suffix or ".mp4"
    output = directory / f"window-{index:04d}-{uuid4().hex[:16]}{suffix}"
    return _render_microproof_window(port, plan, window, output), True


def _require_same_microproof_preflight(
    preflight, current, runtime_hash, observed_runtime
):
    if preflight is not None and (
        current["reportHash"] != preflight["reportHash"]
        or observed_runtime != runtime_hash
    ):
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_STALE",
            "proof preflight changed while checking required windows",
            "recheck the current immutable plan before resuming",
        )


def _save_microproof_batch(workspace, request_scope, pending):
    from .proof_checkpoints import proof_request_scope

    if proof_request_scope(workspace) != request_scope:
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_STALE",
            "the bound user request changed while checking proof windows",
            "restart proof verification for the current request",
        )
    for checkpoint, result in pending:
        if checkpoint is not None and result["status"] == "pass":
            checkpoint.save(result)


def _shared_video_stage(plan, windows):
    if len(windows) != 2:
        return len(windows) > 2
    for operation in plan.get("videoGraph", {}).get("operations", []):
        if operation.get("kind") != "source-layout":
            continue
        for item in operation["parameters"]["placements"]:
            if item["mediaKind"] != "video" or not item["enabled"]:
                continue
            region = item["outputRange"]
            if all(
                region["startFrame"] < window["endFrameExclusive"]
                and region["endFrameExclusive"] > window["startFrame"]
                for window in windows
            ):
                return True
    return False


def _render_required_microproofs(
    port, plan, windows, directory, compiler, media_inputs, request_scope, workspace
):
    from contextlib import ExitStack

    from .proof_checkpoints import ProofCheckpoint
    from .proof_validation_stage import proof_validation_batch

    preflight, results, runtime_hash = None, [], None
    batch_count = 0
    reuse_video_stages = _shared_video_stage(plan, windows)
    while preflight is None or len(results) < len(windows):
        batch_count += 1
        pending = []
        with ExitStack() as claims:
            with proof_validation_batch(reuse_video_stages=reuse_video_stages):
                # A completed checkpoint is safe only when this same group passes
                # the existing fresh source and generated-dependency closing checks.
                current = compiler.require_preflight(
                    plan,
                    media_inputs=media_inputs,
                    tool_readiness=_proof_readiness(port, plan),
                )
                observed_runtime = _microproof_runtime_hash(port)
                _require_same_microproof_preflight(
                    preflight, current, runtime_hash, observed_runtime
                )
                preflight, runtime_hash = current, observed_runtime
                for i in range(len(results), len(windows)):
                    window = windows[i]
                    checkpoint = (
                        ProofCheckpoint(
                            directory / "checkpoints",
                            {
                                "kind": "native-microproof",
                                "proofPlanHash": plan["proofPlanHash"],
                                "preflightHash": preflight["reportHash"],
                                "requestScope": request_scope,
                                "runtimeHash": runtime_hash,
                                "window": window,
                                "index": i + 1,
                            },
                        )
                        if runtime_hash is not None
                        else None
                    )
                    result, executed = _microproof_window_attempt(
                        checkpoint, claims, port, plan, window, directory, i + 1
                    )
                    results.append(result)
                    if executed:
                        pending.append((checkpoint, result))
                    if len(pending) >= _MICROPROOF_CHECKPOINT_BATCH:
                        break
            _save_microproof_batch(workspace, request_scope, pending)
    return preflight, results, runtime_hash, batch_count


def _load_microproof_gate(value: dict[str, Any] | str | Path) -> dict[str, Any]:
    import json

    if isinstance(value, dict):
        return deepcopy(value)
    try:
        result = json.loads(Path(value).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_MISSING",
            f"cannot load required microproof gate: {exc}",
            "render and validate the plan's required microproof windows",
        ) from exc
    if not isinstance(result, dict):
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_INVALID",
            "microproof gate must be a JSON object",
            "rerun microproof validation",
        )
    return result


def _record_cutting_coverage(plan, gate):
    cutting = plan.get("validationPlan", {}).get("cutting") or {}
    covered = {
        identity
        for result in gate["results"]
        for identity in (result.get("verification") or {}).get("verifiedJoinIds", [])
    }
    if cutting.get("required") and not set(cutting["joinIds"]) <= covered:
        gate["status"] = "fail"
        gate["missingCuttingJoinIds"] = sorted(set(cutting["joinIds"]) - covered)


def _require_cutting_result(plan, cutting, result):
    from .contracts import file_fingerprint

    report = result.get("verification") or {}
    output = result.get("output") or {}
    path = Path(output.get("locator") or "")
    if (
        report.get("status") != "pass"
        or report.get("proofPlanHash") != plan["proofPlanHash"]
        or report.get("graphHash") != cutting["graphHash"]
        or report.get("candidateSha256") != output.get("sha256")
        or not path.is_file()
        or file_fingerprint(path)["sha256"] != output.get("sha256")
    ):
        raise ProofMaterializationError(
            "CUTTING_VERIFICATION_REQUIRED",
            "current cutting speech verification is missing, failed or stale",
            "verify every required local candidate from the current original-source graph",
        )
    return report.get("verifiedJoinIds", [])


def _require_cutting_gate(plan, gate):
    cutting = plan.get("validationPlan", {}).get("cutting") or {}
    if not cutting.get("required"):
        return
    covered = set()
    for result in gate.get("results") or []:
        covered.update(_require_cutting_result(plan, cutting, result))
    if not set(cutting["joinIds"]) <= covered:
        raise ProofMaterializationError(
            "CUTTING_JOIN_COVERAGE_REQUIRED",
            "not every current cutting join was verified",
            "inspect and dispose every required join before full proof generation",
        )


def _microproof_gate_matches_scope(gate, workspace, render_port):
    from .proof_checkpoints import proof_request_scope

    if gate.get("schemaVersion") != _MICROPROOF_RESUME_SCHEMA:
        return True
    return (
        workspace is not None
        and gate.get("requestScope") == proof_request_scope(workspace)
        and (
            render_port is None
            or gate.get("checkpointRuntimeHash")
            == _microproof_runtime_hash(render_port)
        )
    )


def _require_current_microproof_gate(
    plan: dict[str, Any],
    gate: dict[str, Any],
    *,
    preflight_hash: str,
    workspace=None,
    render_port=None,
) -> None:
    from .contracts import content_hash
    from .review_runner import select_microproof_windows

    expected_hash = content_hash(
        {key: value for key, value in gate.items() if key not in {"gateHash", "path"}}
    )
    if gate.get("gateHash") != expected_hash:
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_HASH_MISMATCH",
            "microproof gate was modified after validation",
            "rerun microproof validation for this exact plan",
        )
    if (
        gate.get("proofPlanHash") != plan["proofPlanHash"]
        or gate.get("preflightHash") != preflight_hash
        or not _microproof_gate_matches_scope(gate, workspace, render_port)
    ):
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_STALE",
            "microproof evidence belongs to a different plan, request, preflight or runtime",
            "rerun microproofs from the current immutable plan",
        )
    required = [_microproof_bounds(item) for item in select_microproof_windows(plan)]
    if gate.get("requiredWindows") != required:
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_INCOMPLETE",
            "microproof gate does not cover every required window",
            "rerun every changed-operation and historical-risk window",
        )
    _require_cutting_gate(plan, gate)
    _require_window_statuses(gate, required)
    if workspace is not None:
        _require_encoded_windows(workspace, plan, gate)


def _require_window_statuses(gate, required):
    statuses = [str(item.get("status")) for item in gate.get("results") or []]
    if any(
        status in {"needs-human", "needs-human-judgment", "ambiguous"}
        for status in statuses
    ):
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_AMBIGUOUS",
            "required microproof evidence needs human judgment",
            "record the human disposition and rerun the gate",
        )
    if gate.get("status") != "pass" or len(statuses) != len(required):
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_FAILED",
            "required microproof evidence is missing or failed",
            "repair the reported regressions and rerun microproof validation",
        )
    if any(status != "pass" for status in statuses):
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_FAILED",
            "one or more required microproofs failed",
            "repair the defect and rerun the gate",
        )


def _matches_encoded_window(result, window, directory, plan, index, *, resumable):
    import re

    from .contracts import file_fingerprint

    suffix = Path(plan["output"]["path"]).suffix or ".mp4"
    prefix = f"window-{index:04d}"
    try:
        recorded = result["output"]
        locator = Path(recorded["locator"])
        if resumable:
            stem = re.escape(prefix) + r"-[0-9a-f]{16}" + re.escape(suffix)
            if not re.fullmatch(stem, locator.name):
                return False
            expected = directory / locator.name
        else:
            expected = directory / (prefix + suffix)
        return (
            result["window"] == window
            and expected.resolve() == expected
            and locator == expected
            and file_fingerprint(expected) == recorded
        )
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _encoded_window_directory(workspace, plan, gate):
    directory = (
        Path(workspace.timeline_dir).resolve() / "microproofs" / plan["proofPlanId"]
    )
    # A separate cut can retain the original run's immutable microproofs.
    policy = (getattr(workspace, "project", {}) or {}).get("timeline") or {}
    if policy.get("reuseOriginalMicroproofs") is True:
        original = (
            Path(workspace.raw_dir).resolve()
            / "edit"
            / "timeline"
            / "microproofs"
            / plan["proofPlanId"]
        )
        if original != directory and gate.get("results"):
            locator = Path(gate["results"][0]["output"]["locator"])
            if locator.parent == original and original.resolve() == original:
                source = original / f"gate-{gate['gateHash'][:12]}.json"
                if _load_microproof_gate(source) != gate:
                    raise ValueError("original microproof gate differs from cut")
                directory = original
    return directory


def _require_encoded_windows(workspace, plan, gate):
    directory = _encoded_window_directory(workspace, plan, gate)
    for index, (window, result) in enumerate(
        zip(gate["requiredWindows"], gate["results"], strict=True), 1
    ):
        if _matches_encoded_window(
            result,
            window,
            directory,
            plan,
            index,
            resumable=gate.get("schemaVersion") == _MICROPROOF_RESUME_SCHEMA,
        ):
            continue
        raise ProofMaterializationError(
            "PROOF_MICROPROOF_OUTPUT_STALE",
            f"encoded evidence changed for frames {window['startFrame']} to {window['endFrameExclusive'] - 1}",
            "rerender the required microproof windows from the current canonical plan",
        )


def proof_candidate_output_path(plan, retry_attempt_id=None):
    """Derive an immutable sibling for an explicit initial cut retry."""
    import re

    planned = Path(plan["output"]["path"])
    if retry_attempt_id is None:
        return planned
    if (
        plan.get("checkpoint") != "cut-proof"
        or not isinstance(retry_attempt_id, str)
        or not re.fullmatch(r"[a-f0-9]{32}", retry_attempt_id)
    ):
        raise ValueError("invalid initial cut proof retry attempt")
    path = planned.absolute().with_name(
        f"proof-retry-{plan['proofPlanHash'][:12]}-{retry_attempt_id}{planned.suffix}"
    )
    if path == planned.absolute() or path.resolve() != path:
        raise ValueError("initial cut proof retry output path is aliased")
    return path


def _proof_build_materialization_id(plan, output, retry_attempt_id=None):
    from .contracts import content_hash

    identity = output["sha256"]
    if retry_attempt_id is not None:
        identity = content_hash([identity, retry_attempt_id])
    return f"proof-build-{plan['proofPlanHash'][:12]}-{identity[:12]}"


def _require_retry_gate_scope(gate, scope):
    if (
        gate.get("schemaVersion") != _MICROPROOF_RESUME_SCHEMA
        or gate.get("requestScope") != scope
    ):
        raise ValueError(
            "initial cut proof retry requires the same current request scope"
        )


def _active_native_cut_record(workspace, plan, materialization_ref):
    import json
    import re

    from .contracts import document_hash_excluding

    identity = materialization_ref["artifactId"]
    if not re.fullmatch(r"proof-build-[a-f0-9]{12}-[a-f0-9]{12}", identity):
        raise ValueError("initial cut proof retry requires a native candidate")
    path = (
        Path(workspace.timeline_dir)
        / "materializations"
        / "proof-plan"
        / f"{identity}.json"
    )
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("cannot read the active native cut materialization") from exc
    expected_record = {
        "kind": "proof-plan",
        "checkpoint": "cut-proof",
        "proofPlanId": plan["proofPlanId"],
        "proofPlanHash": plan["proofPlanHash"],
        "materializationId": identity,
        "materializationHash": materialization_ref["sha256"],
    }
    if not isinstance(record, dict) or (
        any(record.get(key) != expected for key, expected in expected_record.items())
        or record["materializationHash"]
        != document_hash_excluding(record, "materializationHash")
    ):
        raise ValueError(
            "active native materialization is not bound to the exact proof plan"
        )
    return record


def initial_cut_retry_scope(workspace, plan, materialization_ref):
    """Read the previous candidate's request basis, never its media or verdicts."""
    import re

    from .contracts import document_hash_excluding
    from .proof_checkpoints import proof_request_scope

    record = _active_native_cut_record(workspace, plan, materialization_ref)
    digest = str(record.get("microproofGateHash") or "")
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("active native materialization lacks an exact microproof gate")
    gate = _load_microproof_gate(
        _owned_microproof_directory(workspace, plan) / f"gate-{digest[:12]}.json"
    )
    if (
        gate.get("gateHash") != digest
        or document_hash_excluding(gate, "gateHash") != digest
        or gate.get("proofPlanHash") != plan["proofPlanHash"]
    ):
        raise ValueError("active native materialization's microproof gate was modified")
    scope = proof_request_scope(workspace)
    _require_retry_gate_scope(gate, scope)
    return scope


def _master_render_binding(workspace, output_path, **inputs):
    from .master_render import master_render_record

    if output_path.exists() or output_path.is_symlink():
        raise ValueError(
            f"Full master render requires a fresh output path: {output_path}"
        )
    return {
        "masterRender": master_render_record(
            workspace, output_path=output_path, **inputs
        )
    }


def _render_full_proof_candidate(port, plan, gate, attempt, scope):
    output = proof_candidate_output_path(plan, attempt)
    if attempt is not None:
        _require_retry_gate_scope(gate, scope)
        if output.exists():
            raise ValueError("initial cut proof retry output already exists")
    rendered = _proof_render(port, plan, output, window=None)
    if attempt is not None:
        proof_candidate_output_path(plan, attempt)
    return rendered


def materialize_proof_plan(
    *,
    workspace: Any,
    proof_plan: dict[str, Any] | str | Path,
    microproof_gate: dict[str, Any] | str | Path,
    media_inputs: dict[str, Any],
    render_port: Any | None = None,
    retry_attempt_id: str | None = None,
    retry_request_scope: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a full candidate only after current required microproofs pass."""
    if isinstance(proof_plan, dict) and proof_plan.get("previewOnly"):
        raise ProofMaterializationError(
            "PROOF_PREVIEW_ONLY",
            "a proposed cutting preview cannot be promoted to a full proof",
            "apply the reviewed CMap and compile a new canonical full proof plan",
        )
    from .contracts import content_hash
    from .store import now_iso, write_immutable_json

    compiler, plan = _proof_plan_value(workspace, proof_plan)
    if plan.get("previewOnly"):
        raise ProofMaterializationError(
            "PROOF_PREVIEW_ONLY",
            "a proposed cutting preview cannot be promoted to a full proof",
            "apply the reviewed CMap and compile a new canonical full proof plan",
        )
    port = _configured_proof_port(render_port, workspace, plan)
    readiness = _proof_readiness(port, plan)
    from .proof_validation_stage import proof_validation_batch

    with proof_validation_batch():
        preflight = compiler.require_preflight(
            plan,
            media_inputs=media_inputs,
            tool_readiness=readiness,
        )
        gate = _load_microproof_gate(microproof_gate)
        _require_current_microproof_gate(
            plan,
            gate,
            preflight_hash=preflight["reportHash"],
            workspace=workspace,
            render_port=port,
        )
        master_record = {}
        if plan.get("checkpoint") == "deliver":
            output_path = proof_candidate_output_path(plan, retry_attempt_id)
            master_record = _master_render_binding(workspace, output_path, plan=plan)
        rendered = _render_full_proof_candidate(
            port, plan, gate, retry_attempt_id, retry_request_scope
        )
    record = {
        "schemaVersion": "1.0.0",
        "kind": "proof-plan",
        "checkpoint": plan.get("checkpoint", "pre-master"),
        "materializationId": _proof_build_materialization_id(
            plan, rendered["output"], retry_attempt_id
        ),
        "proofPlanId": plan["proofPlanId"],
        "proofPlanHash": plan["proofPlanHash"],
        "preflightHash": preflight["reportHash"],
        "microproofGateHash": gate["gateHash"],
        "canonicalInputLock": deepcopy(plan["canonicalInputLock"]),
        "renderProfile": plan["renderProfile"],
        "output": rendered["output"],
        "producer": deepcopy(rendered.get("producer") or {}),
        "createdAt": now_iso(),
        "materializationHash": "",
    }
    record.update(master_record)
    if retry_attempt_id is not None:
        record["retryAttemptId"] = retry_attempt_id
    if "soundMixReview" in rendered:
        record["soundMixReview"] = rendered["soundMixReview"]
    record["materializationHash"] = content_hash(
        {key: value for key, value in record.items() if key != "materializationHash"}
    )
    target = (
        Path(workspace.timeline_dir)
        / "materializations"
        / "proof-plan"
        / f"{record['materializationId']}.json"
    )
    write_immutable_json(target, record)
    return {**record, "path": str(target)}


def proof_build_status(
    *,
    workspace: Any,
    proof_plan: dict[str, Any] | str | Path,
    media_inputs: dict[str, Any],
    microproof_gate: dict[str, Any] | str | Path | None = None,
    render_port: Any | None = None,
) -> dict[str, Any]:
    """Return one non-mutating preflight/microproof build-gate summary."""
    compiler, plan = _proof_plan_value(workspace, proof_plan)
    port = _configured_proof_port(render_port, workspace, plan)
    readiness = _proof_readiness(port, plan)
    preflight = compiler.preflight(
        plan,
        media_inputs=media_inputs,
        tool_readiness=readiness,
    )
    gate_state = "missing"
    gate_hash = None
    gate_error = None
    if microproof_gate is not None:
        try:
            gate = _load_microproof_gate(microproof_gate)
            _require_current_microproof_gate(
                plan,
                gate,
                preflight_hash=preflight["reportHash"],
                workspace=workspace,
                render_port=port,
            )
            gate_state = "pass"
            gate_hash = gate["gateHash"]
        except ProofMaterializationError as exc:
            gate_state = "blocked"
            gate_error = exc.to_dict()
    if preflight["status"] != "pass":
        status = "blocked"
    elif gate_state == "pass":
        status = "ready-for-full-build"
    elif gate_state == "missing":
        status = "ready-for-microproof"
    else:
        status = "blocked"
    return {
        "status": status,
        "proofPlanId": plan["proofPlanId"],
        "proofPlanHash": plan["proofPlanHash"],
        "preflight": preflight,
        "microproofGate": {
            "state": gate_state,
            "gateHash": gate_hash,
            "error": gate_error,
        },
    }
