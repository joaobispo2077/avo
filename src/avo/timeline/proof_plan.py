"""Compile immutable proof orchestration from canonical JSON authority."""

from __future__ import annotations

import json
from copy import deepcopy
from fractions import Fraction
from pathlib import Path
from typing import Any

from avo.capabilities import CapabilityRegistry, default_proof_capability_registry

from .contracts import (
    ContractError,
    content_hash,
    document_hash_excluding,
    file_fingerprint,
    validate_document,
    validate_proof_plan_document,
)
from .iterations import IterationLedgerService
from .store import StoreError, write_immutable_json


def _timestamp_picture_placements(graph):
    return [
        item
        for operation in graph.get("operations", [])
        if operation.get("kind") == "source-layout"
        for item in operation.get("parameters", {}).get("placements", [])
        if isinstance(item, dict) and item.get("pictureSampling") == "timestamp-cfr"
    ]


def _preview_declaration(request):
    return {
        key: deepcopy(request[key])
        for key in ("previewOnly", "importApproximation")
        if key in request
    }


def _proof_contract_header(camera_operations):
    if camera_operations:
        return {
            "schemaVersion": "2.0.0",
            "requiredReaderCapabilities": ["camera-transform-v1"],
        }
    return {"schemaVersion": "1.0.0"}


def _require_hyperframes_geometry(binding, parameters, output):
    canvas = binding["canonicalCanvas"]
    rate = output["frameRate"]
    canonical_rate = binding["renderContract"]["frameRate"]
    if Fraction(rate["num"], rate["den"]) != Fraction(
        canonical_rate["num"], canonical_rate["den"]
    ):
        raise ValueError("HyperFrames proof changes the canonical frame rate")
    scale = Fraction(output["width"], canvas["width"])
    if scale != Fraction(output["height"], canvas["height"]):
        raise ValueError("HyperFrames preview changes canonical canvas aspect ratio")
    placement = {}
    for key in ("x", "y", "width", "height"):
        value = Fraction(binding["placement"][key]) * scale
        if value.denominator != 1:
            raise ValueError("HyperFrames placement is not preview-pixel aligned")
        placement[key] = int(value)
    if (
        parameters["placement"] != placement
        or parameters["zOrder"] != binding["placement"]["zOrder"]
        or parameters["layerRole"] != binding["placement"]["layerRole"]
    ):
        raise ValueError("HyperFrames placement/order differs from canonical Tracks")


class ProofPlanError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        remediation: str,
        *,
        entity_ref: str | None = None,
        expected: Any = None,
        actual: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.remediation = remediation
        self.entity_ref = entity_ref
        self.expected = expected
        self.actual = actual

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "remediation": self.remediation,
            "blocking": True,
            "entityRef": self.entity_ref,
            "expected": self.expected,
            "actual": self.actual,
        }


class ProofPlanCompiler:
    CANONICAL_ARTIFACTS = ("cmap", "bmap", "tracks", "animation", "sync-map")
    CUT_OPTIONAL_ARTIFACTS = ("bmap", "tracks", "animation")

    def __init__(self, workspace: Any, registry: CapabilityRegistry | None = None):
        self.workspace = workspace
        self.registry = registry or default_proof_capability_registry()
        self.directory = Path(workspace.timeline_dir) / "proof-plans"

    def _import_assembly(self, request):
        store = self.workspace.store("cmap")
        index = store.load_index()
        if not index["headRevisionId"]:
            return {}
        revision = store.revision(index["headRevisionId"])
        snapshot = revision["snapshot"]
        self._require_supplemental_picture_clock(request, snapshot)
        if snapshot.get("sourceAssemblyPolicy") != "preserve-import":
            return {}
        from .resolve_export import require_renderable_import

        try:
            require_renderable_import(
                snapshot,
                approximation=request.get("importApproximation"),
                preview_only=request.get("previewOnly", False),
            )
        except ValueError as exc:
            raise ProofPlanError(
                "PROOF_IMPORT_TREATMENT_UNSUPPORTED",
                str(exc),
                "Retained imported treatments need renderer support before a strict proof can be produced. Continue editing the structural draft in AVO.",
            ) from exc
        self._verify_import_sources(revision)
        self._require_import_output(request["output"], snapshot["importOutput"])
        if request.get("checkpoint") == "cut-proof":
            self._require_preserved_source_graph(request)
        return {
            "sourceAssemblyPolicy": "preserve-import",
            "importOriginRef": deepcopy(snapshot["originRef"]),
            "importOutput": deepcopy(snapshot["importOutput"]),
        }

    @staticmethod
    def _require_supplemental_picture_clock(request, snapshot):
        sampled = _timestamp_picture_placements(request.get("videoGraph", {}))
        if not sampled:
            return
        output_rate = request["output"]["frameRate"]
        checkpoint = request.get("checkpoint", "pre-master")
        requirements = (
            checkpoint in {"motion-proof", "pre-master", "deliver"},
            snapshot.get("sourceAssemblyPolicy") == "preserve-import",
            snapshot.get("layoutMode") == "placed",
            Fraction(output_rate["num"], output_rate["den"]) == 60,
        )
        if not all(requirements):
            raise ProofPlanError(
                "PROOF_SUPPLEMENTAL_PICTURE_CLOCK_UNSUPPORTED",
                "Timestamp sampling requires supplemental post-cut 60 fps video",
                "Keep the original cut clock and add the new video on a supplemental layer",
            )
        layout = snapshot["layout"]
        imported_tracks = {item["trackId"] for item in layout["tracks"]}
        imported_placements = {item["placementId"] for item in layout["placements"]}
        imported_sources = {item["sourceId"] for item in snapshot["sources"]}
        imported_hashes = {
            item["fingerprint"]["sha256"] for item in snapshot["sources"]
        }
        for item in sampled:
            conflicts = (
                item.get("mediaKind") != "video",
                "pictureEndGapFrames" in item,
                item.get("placementId") in imported_placements,
                item.get("trackId") in imported_tracks,
                item.get("sourceId") in imported_sources,
                item.get("source", {}).get("sha256") in imported_hashes,
            )
            if any(conflicts):
                raise ProofPlanError(
                    "PROOF_SUPPLEMENTAL_PICTURE_CLOCK_UNSUPPORTED",
                    "Timestamp sampling cannot change a bound original cut placement or clock",
                    "Keep the original cut clock and use a separate fingerprinted video source on a supplemental layer",
                    entity_ref=item.get("placementId"),
                )

    def _verify_import_sources(self, revision):
        from .import_evidence import verify_import_origin
        from .media_admission import require_no_forbidden_outputs
        from .migration import inventory_historical_output_fingerprints

        try:
            verify_import_origin(self.workspace, revision)
            require_no_forbidden_outputs(
                revision["snapshot"]["sources"],
                known_outputs=inventory_historical_output_fingerprints(
                    self.workspace.raw_dir, timeline_dir=self.workspace.timeline_dir
                ),
            )
        except ValueError as exc:
            raise ProofPlanError(
                "PROOF_IMPORT_EVIDENCE_INVALID",
                str(exc),
                "Restore the exact activated import evidence and fingerprinted originals; revalidate unresolved imports",
            ) from exc

    @staticmethod
    def _require_import_output(output, canonical):
        clocks = (
            Fraction(output["frameRate"]["num"], output["frameRate"]["den"])
            == Fraction(canonical["frameRate"]["num"], canonical["frameRate"]["den"]),
            output["audioSampleRate"] == canonical["audioSampleRate"],
            output["channelLayout"] == canonical["channelLayout"],
            output["width"] * canonical["height"]
            == output["height"] * canonical["width"],
        )
        if not all(clocks):
            raise ProofPlanError(
                "PROOF_IMPORT_OUTPUT_CHANGED",
                "Proof output changes canonical imported clocks, routing or canvas aspect ratio",
                "Use the imported output settings; author an explicit canonical change before changing them",
            )

    def _require_preserved_source_graph(self, request):
        from .initial_cut import initial_cut_proof_request

        output = request["output"]
        expected = initial_cut_proof_request(
            self.workspace,
            iteration_id=request["iterationId"],
            output=Path(output["path"]),
            frame_rate=output["frameRate"],
            width=output["width"],
            height=output["height"],
            sample_rate=output["audioSampleRate"],
            import_approximation=request.get("importApproximation"),
        )
        requested = deepcopy(request)
        for operation in requested["videoGraph"]["operations"]:
            operation.pop("implementationId", None)
        if any(
            requested[key] != expected[key]
            for key in ("videoGraph", "audioGraph", "events")
        ):
            raise ProofPlanError(
                "PROOF_IMPORT_ASSEMBLY_CHANGED",
                "Cut-proof graph changes the canonical imported source assembly",
                "Author an explicit canonical edit before compiling a changed source reconstruction",
            )

    def _import_preflight(self, plan):
        try:
            expected = self._import_assembly(plan)
            if any(plan.get(key) != value for key, value in expected.items()):
                raise ProofPlanError(
                    "PROOF_IMPORT_ASSEMBLY_CHANGED",
                    "Proof policy/origin does not match the canonical import",
                    "Compile a new proof plan from the current canonical cut",
                )
        except ProofPlanError as exc:
            return [exc.to_dict()]
        except (StoreError, KeyError, ValueError, RuntimeError):
            # Canonical preflight reports missing/invalid authority separately.
            return [
                self._blocker(
                    "PROOF_IMPORT_ASSEMBLY_CHANGED",
                    "Cannot verify canonical import preservation",
                    "Restore current canonical authority and compile again",
                )
            ]
        return []

    def _source_mix_graph(self, request, *, require_applied=False):
        if request.get("checkpoint", "pre-master") == "cut-proof":
            return deepcopy(request["audioGraph"])
        index = self.workspace.require_active("tracks")
        tracks = self.workspace.store("tracks").revision(index["headRevisionId"])[
            "snapshot"
        ]
        audio = tracks.get("audioTracks") or {}
        if "sourceMixAdjustments" not in audio:
            return deepcopy(request["audioGraph"])
        if audio["sourceMixAdjustments"] == []:
            return deepcopy(request["audioGraph"])
        from .initial_cut import initial_cut_proof_request
        from .source_mix import apply_source_mix_adjustments

        cmap_index = self.workspace.require_active("cmap")
        cmap = self.workspace.store("cmap").revision(cmap_index["headRevisionId"])[
            "snapshot"
        ]
        output = request["output"]
        try:
            base = initial_cut_proof_request(
                self.workspace,
                iteration_id=request["iterationId"],
                output=Path(output["path"]),
                frame_rate=output["frameRate"],
                width=output["width"],
                height=output["height"],
                sample_rate=output["audioSampleRate"],
            )
            return apply_source_mix_adjustments(
                cmap,
                base["audioGraph"],
                request["audioGraph"],
                audio["sourceMixAdjustments"],
                require_applied=require_applied,
            )
        except (ValueError, KeyError, TypeError) as error:
            raise ProofPlanError(
                "PROOF_SOURCE_MIX_INVALID",
                str(error),
                "Restore exact source-mix targets and compile once from the canonical base audio graph",
            ) from error

    def _source_mix_preflight(self, plan):
        try:
            self._source_mix_graph(plan, require_applied=True)
        except (ValueError, RuntimeError, KeyError, TypeError) as error:
            return [
                self._blocker(
                    "PROOF_SOURCE_MIX_INVALID",
                    str(error),
                    "Compile a fresh proof plan from the current canonical source mix",
                )
            ]
        return []

    def _sound_execution(self, execution, *, require_applied=False):
        from .artcraft_audio import lock_generated_audio
        from .sound_proof import compile_canonical_sound

        try:
            composed = compile_canonical_sound(
                self.workspace, execution, require_applied=require_applied
            )
            return lock_generated_audio(
                self.workspace, composed, require_applied=require_applied
            )
        except (ValueError, RuntimeError, OSError, KeyError, TypeError) as error:
            raise ProofPlanError(
                "PROOF_SOUND_INVALID",
                str(error),
                "Restore or reselect the exact canonical sound publication, visual anchor and dialogue routing",
            ) from error

    def _sound_preflight(self, plan):
        try:
            self._sound_execution(plan, require_applied=True)
        except ProofPlanError as error:
            return [error.to_dict()]
        return []

    @staticmethod
    def _empty_index(index: dict[str, Any]) -> bool:
        return (
            index.get("headRevisionId") is None
            and index.get("approvedRevisionId") is None
            and not index.get("revisionRefs")
            and not index.get("eventRefs")
            and index.get("activeState") == "valid"
        )

    def _optional_cut_lock(self, artifact_type, checkpoint):
        if (
            checkpoint != "cut-proof"
            or artifact_type not in self.CUT_OPTIONAL_ARTIFACTS
        ):
            return None
        index = self.workspace.store(artifact_type).load_index()
        if self._empty_index(index):
            return {f"absent:{artifact_type}": content_hash(index)}
        if index.get("activeState") == "stale" and index.get("headRevisionId"):
            return {f"excluded:{artifact_type}": content_hash(index)}
        return None

    def _canonical_lock(
        self, source_fingerprints: dict[str, str], *, checkpoint: str, request=None
    ) -> dict[str, str]:
        if not source_fingerprints:
            raise ProofPlanError(
                "PROOF_SOURCE_LOCK_REQUIRED",
                "proof planning requires fingerprinted source media",
                "provide every source identity used by the canonical timeline",
            )
        lock: dict[str, str] = {}
        for artifact_type in self.CANONICAL_ARTIFACTS:
            optional = self._optional_cut_lock(artifact_type, checkpoint)
            if optional is not None:
                lock.update(optional)
                continue
            index = self.workspace.require_active(artifact_type)
            revision = self.workspace.store(artifact_type).revision(
                index["headRevisionId"]
            )
            lock[artifact_type] = str(revision["contentHash"])
        for source_id, sha256 in sorted(source_fingerprints.items()):
            lock[f"source:{source_id}"] = str(sha256)
        if any(key.startswith("excluded:") for key in lock):
            self.require_excluded_cut_descendant(
                {**(request or {}), "canonicalInputLock": lock}, "tracks"
            )
        return lock

    def _previous_cmap_hashes(self):
        store = self.workspace.store("cmap")
        head = store.revision(self.workspace.require_active("cmap")["headRevisionId"])
        ancestors = {}
        parent = head.get("parentRevisionId")
        while parent is not None:
            if parent in ancestors:
                raise ValueError("CMap revision ancestry contains a cycle")
            revision = store.revision(parent)
            ancestors[parent] = revision["contentHash"]
            parent = revision.get("parentRevisionId")
        return ancestors

    def _historical_cut_basis(self, artifact_type, revision_id, ancestors, seen):
        identity = (artifact_type, revision_id)
        if identity in seen:
            raise ValueError("Excluded descendant basis contains a cycle")
        revision = self.workspace.store(artifact_type).revision(revision_id)
        found = False
        for dependency in revision.get("dependencies") or []:
            name = dependency["artifactType"]
            if name not in ("cmap", *self.CUT_OPTIONAL_ARTIFACTS):
                continue
            store = self.workspace.store(name)
            parent = store.revision(dependency["revisionId"])
            if (
                dependency["artifactId"] != store.load_index()["artifactId"]
                or dependency["contentSha256"] != parent["contentHash"]
            ):
                raise ValueError(
                    "Excluded descendant basis does not match its revision"
                )
            if name == "cmap":
                if ancestors.get(parent["revisionId"]) != parent["contentHash"]:
                    raise ValueError(
                        "Excluded descendant is not based on a previous CMap"
                    )
                found = True
            else:
                found = (
                    self._historical_cut_basis(
                        name, parent["revisionId"], ancestors, seen | {identity}
                    )
                    or found
                )
        return found

    @staticmethod
    def _audio_span_contained(node, original):
        source, output = node["sourceRange"], node["outputRange"]
        old_source, old_output = original["sourceRange"], original["outputRange"]
        rate, old_rate = node["sourceSampleRate"], original["sourceSampleRate"]
        return (
            node["targetSampleRate"] == original["targetSampleRate"]
            and 0 <= source["startSample"] < source["endSampleExclusive"]
            and old_output["startSample"]
            <= output["startSample"]
            < output["endSampleExclusive"]
            <= old_output["endSampleExclusive"]
            and Fraction(source["startSample"], rate)
            >= Fraction(old_source["startSample"], old_rate)
            and Fraction(source["endSampleExclusive"], rate)
            <= Fraction(old_source["endSampleExclusive"], old_rate)
        )

    @staticmethod
    def _audio_span_clock_matches(node, original):
        source, output = node["sourceRange"], node["outputRange"]
        old_source, old_output = original["sourceRange"], original["outputRange"]
        rate, old_rate = node["sourceSampleRate"], original["sourceSampleRate"]
        target = node["targetSampleRate"]
        tolerance = Fraction(1, rate) + Fraction(1, target)
        source_offset = Fraction(source["startSample"], rate) - Fraction(
            old_source["startSample"], old_rate
        )
        output_offset = Fraction(
            output["startSample"] - old_output["startSample"], target
        )
        duration = Fraction(source["endSampleExclusive"] - source["startSample"], rate)
        output_duration = Fraction(
            output["endSampleExclusive"] - output["startSample"], target
        )
        original_quantization = abs(
            Fraction(
                old_source["endSampleExclusive"] - old_source["startSample"], old_rate
            )
            - Fraction(
                old_output["endSampleExclusive"] - old_output["startSample"], target
            )
        )
        return (
            abs(source_offset - output_offset) <= tolerance
            and abs(duration - output_duration) <= original_quantization + tolerance
        )

    def _source_cut_audio_span(self, node, source_id, expected):
        trims = {
            op["parameters"]["nodeId"]: op["parameters"]["sourceId"]
            for op in expected["audioGraph"]["operations"]
            if op["kind"] == "trim"
        }
        for original in expected["audioGraph"]["nodes"]:
            if trims.get(original["nodeId"]) != source_id:
                continue
            if self._audio_span_contained(
                node, original
            ) and self._audio_span_clock_matches(node, original):
                return True
        return False

    @staticmethod
    def _original_audio_nodes(graph):
        nodes = {node["nodeId"]: node for node in graph["nodes"]}
        if len(nodes) != len(graph["nodes"]) or any(
            node["kind"] not in {"source", "ambience", "bus"} for node in nodes.values()
        ):
            raise ValueError("Excluded cut audio must use original source nodes")
        return nodes

    @staticmethod
    def _original_audio_origin_matches(source, original):
        return (
            original is not None
            and {k: v for k, v in source.items() if k != "streamIndex"}
            == {k: v for k, v in original.items() if k != "streamIndex"}
            and type(source.get("streamIndex")) is int
            and source["streamIndex"] >= 0
        )

    def _require_source_audio_trim(self, operation, nodes, origins, trimmed, expected):
        parameters = operation["parameters"]
        identity, source_id = parameters["nodeId"], parameters["sourceId"]
        if (
            identity in trimmed
            or identity not in nodes
            or not self._original_audio_origin_matches(
                parameters["source"], origins.get(source_id)
            )
            or operation["range"] != nodes[identity]["outputRange"]
            or not self._source_cut_audio_span(nodes[identity], source_id, expected)
        ):
            raise ValueError("Excluded cut audio trim differs from retained originals")
        trimmed.add(identity)

    @staticmethod
    def _require_source_audio_events(events, nodes):
        for event in events:
            node = nodes.get((event.get("audio") or {}).get("nodeId"))
            if (
                event.get("role") != "source-audio"
                or node is None
                or node["kind"] not in {"source", "ambience"}
                or event.get("sourceRange") != node["sourceRange"]
                or event.get("entryEffectIds")
            ):
                raise ValueError(
                    "Excluded cut events must retain original source audio"
                )

    @staticmethod
    def _has_generated_audio_reference(value):
        if isinstance(value, dict):
            if {"generatedAudioRef", "generatedAssetRef", "inputLockRef"}.intersection(
                value
            ):
                return True
            return any(
                ProofPlanCompiler._has_generated_audio_reference(v)
                for v in value.values()
            )
        if isinstance(value, list):
            return any(
                ProofPlanCompiler._has_generated_audio_reference(v) for v in value
            )
        return False

    def _require_source_cut_audio(self, execution, expected):
        graph = execution["audioGraph"]
        if self._has_generated_audio_reference(graph):
            raise ValueError("Excluded cut cannot consume generated audio references")
        nodes = self._original_audio_nodes(graph)
        origins = {
            op["parameters"]["sourceId"]: op["parameters"]["source"]
            for op in expected["audioGraph"]["operations"]
            if op["kind"] == "trim"
        }
        trimmed = set()
        for operation in graph["operations"]:
            if operation["kind"] != "trim":
                continue
            self._require_source_audio_trim(
                operation, nodes, origins, trimmed, expected
            )
        if trimmed != {k for k, node in nodes.items() if node["kind"] != "bus"}:
            raise ValueError("Excluded cut audio nodes require exact original trims")
        self._require_source_audio_events(execution.get("events") or [], nodes)

    def _preview_cut_snapshot(self, execution):
        from .cutting_contracts import selection_graph_hash
        from .cutting_service import CuttingService, consolidate_removals

        binding = execution["validationPlan"]["cutting"]
        if binding.get("required") is not True:
            raise ValueError("Source-cut preview requires a cutting proposal binding")
        service = CuttingService(self.workspace)
        ref, proposal = service._proposal(binding["proposalRef"])
        original = service._current()["snapshot"]
        decisions = service._decisions(ref)
        selected = service._selected_edits(proposal, decisions, include_undecided=True)
        # A direct editorial preview may precede its decision; it grants no approval.
        direct = (
            proposal["edits"]
            if len(proposal["edits"]) == 1 and not decisions
            else selected
        )
        for edits in (selected, direct):
            snapshot = consolidate_removals(original, edits)
            if selection_graph_hash(snapshot) == binding["graphHash"]:
                service._revalidate_protections(original, edits)
                snapshot.pop("cuttingRef", None)
                snapshot.pop("protectionRef", None)
                return snapshot
        raise ValueError("Source-cut preview differs from its cutting proposal")

    def _source_cut_expected(self, execution):
        from .initial_cut import (
            _sequential_cut_proof_request,
            initial_cut_proof_request,
        )

        output = execution["output"]
        options = {
            "iteration_id": execution["iterationId"],
            "output": Path(output["path"]),
            "frame_rate": output["frameRate"],
            "width": output["width"],
            "height": output["height"],
            "sample_rate": output["audioSampleRate"],
        }
        if execution.get("previewOnly") is True:
            return _sequential_cut_proof_request(
                self.workspace, self._preview_cut_snapshot(execution), **options
            )
        return initial_cut_proof_request(
            self.workspace,
            import_approximation=execution.get("importApproximation"),
            **options,
        )

    def _require_source_cut_execution(self, execution):
        expected = self._source_cut_expected(execution)
        picture = deepcopy(execution["videoGraph"])
        for operation in picture.get("operations") or []:
            operation.pop("implementationId", None)
        lock = execution["canonicalInputLock"]
        sources = {
            k.removeprefix("source:"): v
            for k, v in lock.items()
            if k.startswith("source:")
        }
        if (
            picture != expected["videoGraph"]
            or sources != expected["sourceFingerprints"]
        ):
            raise ValueError(
                "Excluded cut must preserve the exact current CMap picture and originals"
            )
        if any(
            key.startswith(("generated:", "generated-still:", "generated-audio:"))
            for key in lock
        ):
            raise ValueError("Excluded cut cannot consume generated media")
        self._require_source_cut_audio(execution, expected)

    def _excluded_cut_types(self, plan):
        lock = plan.get("canonicalInputLock") or {}
        excluded = {
            key.removeprefix("excluded:") for key in lock if key.startswith("excluded:")
        }
        if excluded and (
            plan.get("checkpoint") != "cut-proof"
            or not excluded.issubset(self.CUT_OPTIONAL_ARTIFACTS)
        ):
            raise ValueError("Only source-cut descendants may be excluded")
        return excluded

    def _require_current_cut_authority(self, lock):
        from .cmap_service import CMapService

        if getattr(self.workspace, "authority", None) != "canonical":
            raise ValueError("Excluded cut requires canonical workspace authority")
        revisions = {}
        for name in ("cmap", "sync-map"):
            index = self.workspace.require_active(name)
            revisions[name] = self.workspace.store(name).revision(
                index["headRevisionId"]
            )
            if lock.get(name) != revisions[name]["contentHash"]:
                raise ValueError(f"Excluded cut has a stale {name} lock")
        if (
            revisions["cmap"]["snapshot"].get("syncRef")
            != CMapService(self.workspace)._sync_basis()
        ):
            raise ValueError(
                "Excluded cut requires the exact approved current Sync basis"
            )

    def _require_excluded_cut_index(self, name, lock, ancestors):
        index = self.workspace.store(name).load_index()
        if (
            name in lock
            or f"absent:{name}" in lock
            or index.get("activeState") != "stale"
            or not index.get("headRevisionId")
            or content_hash(index) != lock[f"excluded:{name}"]
            or not self._historical_cut_basis(
                name, index["headRevisionId"], ancestors, set()
            )
        ):
            raise ValueError(f"Excluded {name} state or previous-cut basis changed")

    def require_excluded_cut_descendant(self, plan, artifact_type):
        """Validate every excluded descendant state; never treat stale as absent."""
        lock = plan.get("canonicalInputLock") or {}
        try:
            excluded = self._excluded_cut_types(plan)
            if not excluded:
                return False
            self._require_current_cut_authority(lock)
            ancestors = self._previous_cmap_hashes()
            for name in sorted(excluded):
                self._require_excluded_cut_index(name, lock, ancestors)
            self._require_source_cut_execution(plan)
        except (KeyError, TypeError, ValueError, RuntimeError) as error:
            raise ProofPlanError(
                "PROOF_REVISION_STALE",
                str(error),
                "Compile a source-only cut proof from current CMap/Sync and exact descendant states",
                entity_ref=artifact_type,
            ) from error
        return artifact_type in excluded

    def _camera_operations(self, request, checkpoint, lock):
        if checkpoint == "cut-proof":
            return []
        from .contracts import required_animation_readers

        if any(
            operation.get("kind") == "camera-transform"
            for operation in request.get("videoGraph", {}).get("operations", [])
        ):
            raise ProofPlanError(
                "PROOF_CAMERA_AUTHORITY",
                "Camera operations must derive from the canonical selected strategy.",
                "Revise the selected camera component instead of injecting execution operations.",
            )
        store = self.workspace.store("animation")
        index = store.load_index()
        if index["headRevisionId"] is None:
            return []
        snapshot = store.revision(index["headRevisionId"])["snapshot"]
        if not required_animation_readers(snapshot):
            return []
        if (
            self.registry.resolve(
                "camera-transform-v1", implementation_id="impl-camera-transform"
            )
            is None
        ):
            raise ProofPlanError(
                "PROOF_CAMERA_UNAVAILABLE",
                "Selected camera intent requires the qualified camera proof implementation.",
                "Keep the camera intent pending until source-picture execution is qualified; do not render a v1 no-op.",
            )
        self._camera_basis(snapshot, lock)
        operations = self._compile_camera_operations(snapshot, request)
        for operation in operations:
            parameters = operation["parameters"]
            if (
                lock.get("source:" + parameters["sourceId"])
                != parameters["sourceSha256"]
            ):
                raise ProofPlanError(
                    "PROOF_CAMERA_SOURCE_CHANGED",
                    "Camera source fingerprint differs from the exact proof source lock.",
                    "Restore the selected original or revise the camera against its new source.",
                )
        return operations

    def _face_preflight(self, plan):
        from .face_analysis import read_face_anchor

        blockers = []
        for operation in (plan.get("videoGraph") or {}).get("operations", []):
            binding = (operation.get("parameters") or {}).get("faceAnchor")
            if operation.get("kind") != "camera-transform" or not binding:
                continue
            try:
                read_face_anchor(self.workspace, binding)
            except ValueError as error:
                blockers.append(
                    self._blocker(
                        "PROOF_FACE_EVIDENCE_INVALID",
                        str(error),
                        "Restore the selected face observation or compile a new camera proof",
                        entity_ref=operation.get("operationId"),
                    )
                )
        return blockers

    @staticmethod
    def _camera_basis(snapshot, lock):
        for name in ("cmap", "bmap", "tracks"):
            if snapshot.get("dependencies", {}).get(name) != lock[name]:
                raise ProofPlanError(
                    "PROOF_CAMERA_BASIS_CHANGED",
                    "Camera intent has a stale canonical " + name + " basis.",
                    "Rebase and review the selected camera intent before compiling.",
                )

    def _compile_camera_operations(self, snapshot, request):
        from .camera_plan import compile_camera_operations
        from .face_analysis import read_face_treatment

        def current(name):
            store = self.workspace.store(name)
            return store.revision(store.load_index()["headRevisionId"])["snapshot"]

        try:
            validate_document(
                request["output"], "avo.proof-plan.v2.schema.json#/$defs/output"
            )
            return compile_camera_operations(
                snapshot,
                bmap=current("bmap"),
                tracks=current("tracks"),
                video_graph=request.get("videoGraph", {}),
                output=request["output"],
                selection=None,
                read_face=lambda treatment: read_face_treatment(
                    self.workspace, treatment
                ),
            )
        except ValueError as error:
            raise ProofPlanError(
                "PROOF_CAMERA_INVALID",
                str(error),
                "Resolve the selected camera's frozen options, source geometry, cue and continuity.",
            ) from error

    def _require_recorded_motion_implementation(self, implementation):
        if not implementation.adapter_id.startswith("hyperframes"):
            return
        index = self.workspace.store("animation").load_index()
        if index["headRevisionId"] is None:
            return
        snapshot = self.workspace.store("animation").revision(index["headRevisionId"])[
            "snapshot"
        ]
        engine = snapshot.get("framework", "hyperframes")
        if engine != "hyperframes":
            raise ProofPlanError(
                "PROOF_ENGINE_INCOMPATIBLE",
                f"HyperFrames capability is incompatible with recorded {engine} animation.",
                "Use admitted generated-clip/overlay-video operations for code-drawn; engine selection does not convert provider kits.",
            )

    def _resolve_video_graph(
        self, graph: dict[str, Any]
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        operations: list[dict[str, Any]] = []
        resolution: list[dict[str, Any]] = []
        refs: dict[str, dict[str, Any]] = {}
        gaps: list[str] = []
        for requested in graph.get("operations") or []:
            operation = deepcopy(requested)
            capability = str(operation.pop("capability", operation.get("kind") or ""))
            requested_id = operation.get("implementationId")
            implementation = self.registry.resolve(
                capability,
                implementation_id=str(requested_id) if requested_id else None,
            )
            if implementation is None:
                operation_id = str(operation.get("operationId") or "unknown-operation")
                gaps.append(f"{operation_id}:{capability}")
                resolution.append(
                    {
                        "operationId": operation_id,
                        "capability": capability,
                        "implementationId": "impl-unsupported",
                        "status": "unsupported",
                    }
                )
                continue
            self._require_recorded_motion_implementation(implementation)
            operation["implementationId"] = implementation.implementation_id
            operations.append(operation)
            resolution.append(
                {
                    "operationId": operation["operationId"],
                    "capability": capability,
                    "implementationId": implementation.implementation_id,
                    "status": "resolved",
                }
            )
            refs[implementation.implementation_id] = implementation.proof_reference()
        if gaps:
            raise ProofPlanError(
                "PROOF_CAPABILITY_GAP",
                "proof operations have no registered compatible implementation: "
                + ", ".join(gaps),
                "register only the unsupported custom delta, then compile a new "
                "proof plan",
                entity_ref=gaps[0].split(":", 1)[0],
                expected="registered compatible capability",
                actual=gaps,
            )
        return {"operations": operations}, resolution, list(refs.values())

    def _generated_receipt(self, reference):
        from .generated_assets import GeneratedAssetService

        record = GeneratedAssetService(self.workspace).load(reference["assetId"])
        if reference["recordHash"] != record["recordHash"]:
            raise ValueError("Generated record changed before proof compilation")
        receipt = Path(reference["locator"])
        if json.loads(receipt.read_text(encoding="utf-8")) != record:
            raise ValueError(f"Generated receipt differs: {receipt}")
        return record

    @staticmethod
    def _generated_original_lock(parameters):
        input_ref = parameters["inputLockRef"]
        input_path = Path(input_ref["path"])
        if file_fingerprint(input_path)["sha256"] != input_ref["sha256"]:
            raise ValueError(f"Generated input lock changed: {input_path}")
        return json.loads(input_path.read_text(encoding="utf-8"))

    @staticmethod
    def _require_generated_output(record, parameters):
        actual = file_fingerprint(Path(record["output"]["locator"]))
        if any(actual[key] != record["output"][key] for key in ("sha256", "sizeBytes")):
            raise ValueError("Generated output fingerprint changed")
        if any(
            parameters["sourceFingerprint"].get(key) != record["output"].get(key)
            for key in ("locator", "sha256", "sizeBytes")
        ):
            raise ValueError("Generated operation source differs from its receipt")

    @staticmethod
    def _require_drawing_operation_geometry(operation, original):
        parameters = operation["parameters"]
        if operation["outputRange"] != original["range"]:
            raise ValueError("Generated output range differs from canonical Tracks")
        expected = {
            "startFrame": 0,
            "endFrameExclusive": original["range"]["endFrameExclusive"]
            - original["range"]["startFrame"],
        }
        if parameters["sourceRange"] != expected:
            raise ValueError("Generated source range differs from canonical drawing")
        if operation["kind"] != "overlay-video":
            return
        if any(
            parameters.get(key) != original["placement"][key]
            for key in ("zOrder", "layerRole")
        ):
            raise ValueError(
                "Generated overlay role/order differs from canonical Tracks"
            )
        if parameters.get("placement") != {
            key: original["placement"][key] for key in ("x", "y", "width", "height")
        }:
            raise ValueError(
                "Generated overlay placement differs from canonical Tracks"
            )

    def _require_canonical_generated(self, operation, record, original):
        from avo.motion import verify_code_drawn_lock

        extension = record["parameters"]["codeDrawn"]
        if original["bindingMode"] != "canonical":
            raise ValueError("Code-drawn proof input requires canonical binding")
        composition = Path(extension["manifestRef"]["path"])
        if not composition.is_absolute():
            composition = self.workspace.raw_dir / composition
        verify_code_drawn_lock(composition, original, workspace=self.workspace)
        self._require_drawing_operation_geometry(operation, original)
        if extension["inputLockRef"] != operation["parameters"]["inputLockRef"]:
            raise ValueError(
                "Frozen input-lock reference differs from the generated receipt"
            )

    def _require_hyperframes_generated(self, operation, record, original, output):
        from .hyperframes_binding import verify_binding

        binding = original["binding"]
        verify_binding(self.workspace, binding)
        extension = record["parameters"]["hyperframes"]
        parameters = operation["parameters"]
        if (
            extension["instanceHash"] != binding["instanceHash"]
            or extension["canonicalInputLock"] != binding["canonicalInputLock"]
            or extension["inputLockRef"] != parameters["inputLockRef"]
            or operation["kind"] != "overlay-video"
            or operation["outputRange"] != binding["range"]
            or parameters["sourceRange"]
            != {
                "startFrame": 0,
                "endFrameExclusive": binding["renderContract"]["frameCount"],
            }
        ):
            raise ValueError("HyperFrames operation differs from canonical binding")
        _require_hyperframes_geometry(binding, parameters, output)

    def _generated_lock(
        self, graph: dict[str, Any], output=None, *, checkpoint=None
    ) -> dict[str, str]:
        """Bind generated receipts and original locks without rewriting them."""
        from .artcraft_stills import generated_still_locks

        lock = generated_still_locks(
            self.workspace, graph, output, checkpoint=checkpoint
        )
        for operation in graph.get("operations") or []:
            parameters = operation.get("parameters") or {}
            reference = parameters.get("generatedAssetRef")
            if not reference:
                continue
            record = self._generated_receipt(reference)
            self._require_generated_output(record, parameters)
            lock["generated:" + record["assetId"]] = record["recordHash"]
            if record.get("parameters", {}).get("artcraft"):
                lock["input-lock:" + record["assetId"]] = (
                    self._require_artcraft_generated(operation, record, output)
                )
                continue
            original = self._generated_original_lock(parameters)
            if record.get("parameters", {}).get("codeDrawn"):
                self._require_canonical_generated(operation, record, original)
            if record.get("parameters", {}).get("hyperframes"):
                self._require_hyperframes_generated(operation, record, original, output)
            lock["input-lock:" + original["instanceId"]] = original["inputLockHash"]
        return lock

    def _require_artcraft_generated(self, operation, record, output):
        from .artcraft_binding import (
            read_artcraft_binding,
            require_artcraft_operation_binding,
            require_artcraft_output_geometry,
        )

        receipt = record["parameters"]["artcraft"]
        binding = read_artcraft_binding(self.workspace, receipt["bindingRef"])
        require_artcraft_operation_binding(operation, record, binding)
        require_artcraft_output_geometry(operation, receipt["output"], output)
        return binding["bindingHash"]

    def _generated_preflight(self, plan, readiness):
        blockers = []
        try:
            current = self._generated_lock(
                plan["videoGraph"], plan["output"], checkpoint=plan.get("checkpoint")
            )
            frozen = plan["canonicalInputLock"]
            if any(
                key.startswith("generated-still:") and key not in current
                for key in frozen
            ):
                raise ValueError(
                    "Proof generated still receipt has no current operation"
                )
            if any(frozen.get(key) != value for key, value in current.items()):
                raise ValueError(
                    "Generated receipt/input-lock differs from the frozen proof plan"
                )
            for key in current:
                if key.startswith("generated:") and readiness.get(key) is not True:
                    raise ValueError(
                        f"Current generated asset admission is required: {key}"
                    )
        except (ValueError, OSError, KeyError) as error:
            blockers.append(
                self._blocker(
                    "PROOF_GENERATED_ASSET_STALE",
                    str(error),
                    "Rematerialize or restore exact drawing sources and rerun selected-runtime admission.",
                )
            )
        return blockers

    @staticmethod
    def _contract_for_plan(contract: dict[str, Any]) -> dict[str, Any]:
        value = deepcopy(contract)
        value["historicalRiskWindows"] = [
            {
                "startFrame": item["startFrame"],
                "endFrameExclusive": item["endFrameExclusive"],
            }
            for item in value.get("historicalRiskWindows") or []
        ]
        return value

    def compile(
        self,
        request: dict[str, Any],
        *,
        regression_contract: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request = deepcopy(request)
        iteration_id = str(request["iterationId"])
        contract = regression_contract or IterationLedgerService(
            self.workspace
        ).compile_regression_contract(iteration_id)
        if contract.get("conflicts"):
            raise ProofPlanError(
                "PROOF_REGRESSION_CONFLICT",
                "regression contract contains unresolved human conflicts",
                "resolve or supersede the conflicting decisions before planning",
                entity_ref=str(contract.get("contractId")),
                actual=contract["conflicts"],
            )
        checkpoint = str(request.get("checkpoint", "pre-master"))
        lock = self._canonical_lock(
            dict(request.get("sourceFingerprints") or {}),
            checkpoint=checkpoint,
            request=request,
        )
        camera_operations = self._camera_operations(request, checkpoint, lock)
        request.setdefault("videoGraph", {}).setdefault("operations", []).extend(
            camera_operations
        )
        audio_graph = self._source_mix_graph(request)
        selected_audio = self._sound_execution(
            {
                "checkpoint": checkpoint,
                "output": request["output"],
                "audioGraph": audio_graph,
                "events": deepcopy(request.get("events") or []),
                "canonicalInputLock": lock,
            }
        )
        audio_graph, lock = (
            selected_audio["audioGraph"],
            selected_audio["canonicalInputLock"],
        )
        video_graph, resolution, implementation_refs = self._resolve_video_graph(
            dict(request.get("videoGraph") or {})
        )
        lock.update(
            self._generated_lock(video_graph, request["output"], checkpoint=checkpoint)
        )
        body: dict[str, Any] = {
            **_proof_contract_header(camera_operations),
            "proofPlanId": "proof-plan-pending",
            "iterationId": iteration_id,
            "checkpoint": checkpoint,
            "canonicalInputLock": lock,
            "regressionContract": self._contract_for_plan(contract),
            "renderProfile": str(request["renderProfile"]),
            "output": deepcopy(request["output"]),
            "capabilityResolution": resolution,
            "implementationRefs": sorted(
                implementation_refs, key=lambda item: item["implementationId"]
            ),
            "videoGraph": video_graph,
            "audioGraph": audio_graph,
            "events": selected_audio["events"],
            "validationPlan": deepcopy(request["validationPlan"]),
            "visionReviewPlanRef": deepcopy(request.get("visionReviewPlanRef")),
            "lineagePolicy": deepcopy(
                request.get("lineagePolicy")
                or {
                    "allowedMediaClasses": ["source", "generated-asset"],
                    "prohibitedMediaClasses": [
                        "proof",
                        "preview",
                        "proxy",
                        "master",
                        "delivery",
                    ],
                    "recursive": True,
                }
            ),
            "producer": deepcopy(
                request.get("producer")
                or {
                    "name": "avo",
                    "version": "development",
                    "compiler": "canonical-proof-plan",
                }
            ),
            "proofPlanHash": "",
        }
        body.update(_preview_declaration(request))
        body.update(self._import_assembly(request))
        identity_seed = deepcopy(body)
        identity_seed.pop("proofPlanHash", None)
        identity_seed.pop("proofPlanId", None)
        body["proofPlanId"] = f"proof-plan-{content_hash(identity_seed)[:12]}"
        body["proofPlanHash"] = document_hash_excluding(body, "proofPlanHash")
        try:
            validate_proof_plan_document(body)
        except ContractError as exc:
            raise ProofPlanError(
                "PROOF_PLAN_INVALID",
                f"compiled proof plan violates its contract: {exc}",
                "fix the canonical operation or output request and compile again",
                entity_ref=body["proofPlanId"],
            ) from exc
        try:
            write_immutable_json(self.path(body["proofPlanId"]), body)
        except StoreError as exc:
            raise ProofPlanError(
                "PROOF_PLAN_IMMUTABLE_CONFLICT",
                str(exc),
                "compile a new proof plan from the updated canonical inputs",
                entity_ref=body["proofPlanId"],
            ) from exc
        return deepcopy(body)

    def path(self, proof_plan_id: str) -> Path:
        return self.directory / f"{proof_plan_id}.json"

    def load(self, path_or_id: str | Path) -> dict[str, Any]:
        path = Path(path_or_id)
        if not path.is_file():
            path = self.path(str(path_or_id))
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ProofPlanError(
                "PROOF_PLAN_NOT_FOUND",
                f"cannot load proof plan: {exc}",
                "provide the path or ID of an immutable compiled proof plan",
            ) from exc
        if value.get("proofPlanHash") != document_hash_excluding(
            value, "proofPlanHash"
        ):
            raise ProofPlanError(
                "PROOF_PLAN_HASH_MISMATCH",
                "proof plan content changed after compilation",
                "restore the immutable plan or compile a new one",
                entity_ref=str(value.get("proofPlanId") or ""),
            )
        try:
            validate_proof_plan_document(value)
        except ContractError as exc:
            raise ProofPlanError(
                "PROOF_PLAN_INVALID",
                f"immutable proof plan violates its contract: {exc}",
                "restore the original plan or compile a new one",
                entity_ref=str(value.get("proofPlanId") or ""),
            ) from exc
        return value

    @staticmethod
    def _blocker(
        code: str,
        message: str,
        remediation: str,
        *,
        entity_ref: str | None = None,
        expected: Any = None,
        actual: Any = None,
    ) -> dict[str, Any]:
        return {
            "code": code,
            "message": message,
            "remediation": remediation,
            "blocking": True,
            "entityRef": entity_ref,
            "expected": expected,
            "actual": actual,
        }

    def _absence_matches(self, plan, artifact_type, lock):
        absent_key = f"absent:{artifact_type}"
        try:
            index = self.workspace.store(artifact_type).load_index()
            return (
                plan.get("checkpoint") == "cut-proof"
                and artifact_type in self.CUT_OPTIONAL_ARTIFACTS
                and self._empty_index(index)
                and artifact_type not in lock
                and lock[absent_key] == content_hash(index)
            )
        except Exception:
            return False

    def _canonical_preflight(self, plan: dict[str, Any]) -> list[dict[str, Any]]:
        blockers = []
        lock = plan.get("canonicalInputLock") or {}
        try:
            self.require_excluded_cut_descendant(plan, "tracks")
        except ProofPlanError as error:
            blockers.append(error.to_dict())
        for artifact_type in self.CANONICAL_ARTIFACTS:
            if f"excluded:{artifact_type}" in lock:
                continue
            absent_key = f"absent:{artifact_type}"
            if absent_key in lock:
                valid_absence = self._absence_matches(plan, artifact_type, lock)
                if not valid_absence:
                    blockers.append(
                        self._blocker(
                            "PROOF_REVISION_STALE",
                            f"canonical {artifact_type} absence no longer matches the proof plan",
                            "compile a new proof plan from the current canonical state",
                            entity_ref=artifact_type,
                        )
                    )
                continue
            try:
                index = self.workspace.require_active(artifact_type)
                revision = self.workspace.store(artifact_type).revision(
                    index["headRevisionId"]
                )
                actual = revision["contentHash"]
            except Exception as exc:
                blockers.append(
                    self._blocker(
                        "PROOF_REVISION_UNAVAILABLE",
                        f"canonical {artifact_type} head is unavailable: {exc}",
                        "restore or revalidate the canonical revision",
                        entity_ref=artifact_type,
                    )
                )
                continue
            expected = lock.get(artifact_type)
            if expected != actual:
                blockers.append(
                    self._blocker(
                        "PROOF_REVISION_STALE",
                        f"canonical {artifact_type} no longer matches the proof plan",
                        "compile a new proof plan from the current canonical heads",
                        entity_ref=artifact_type,
                        expected=expected,
                        actual=actual,
                    )
                )
        return blockers

    def _implementation_preflight(self, plan):
        blockers = []
        native_registry = default_proof_capability_registry()
        for item in plan.get("implementationRefs") or []:
            implementation_id = str(item.get("implementationId") or "")
            native = next(
                (
                    implementation
                    for implementation in native_registry.implementations()
                    if implementation.implementation_id == implementation_id
                ),
                None,
            )
            if (
                item.get("kind") == "built-in"
                and native is not None
                and item != native.proof_reference()
            ):
                blockers.append(
                    self._blocker(
                        "PROOF_IMPLEMENTATION_STALE",
                        f"native implementation changed: {implementation_id}",
                        "compile a new proof plan with the current implementation",
                        entity_ref=implementation_id,
                        expected=item.get("sha256"),
                        actual=native.sha256,
                    )
                )
        return blockers

    def _master_source_blockers(self, plan, fingerprints):
        from .media_admission import MediaAdmissionError, require_no_forbidden_outputs
        from .migration import inventory_historical_output_fingerprints
        from .proof_inputs import require_master_source_bindings

        if plan.get("checkpoint") != "deliver":
            return []
        if plan.get("renderProfile") != "master":
            return [
                self._blocker(
                    "PROOF_MASTER_PROFILE_REQUIRED",
                    "Delivery requires the master render profile",
                    "Compile a deliver plan with renderProfile master",
                )
            ]
        contributors = [
            {**fingerprint, "nodeId": source_id}
            for source_id, fingerprint in fingerprints.items()
        ]
        try:
            outputs = inventory_historical_output_fingerprints(
                self.workspace.raw_dir,
                timeline_dir=self.workspace.timeline_dir,
                candidate_sizes=frozenset(item["sizeBytes"] for item in contributors),
            )
            require_no_forbidden_outputs(contributors, known_outputs=outputs)
            require_master_source_bindings(self.workspace, plan, fingerprints)
        except MediaAdmissionError as error:
            finding = error.finding
            return [
                self._blocker(
                    error.code,
                    f"Master source {finding['nodeId']} at {finding['locator']} "
                    f"matches a prior {finding['outputRole']}",
                    "Restore the original media and compile a new delivery plan",
                    entity_ref=finding["nodeId"],
                    actual=finding,
                )
            ]
        except (OSError, ValueError, KeyError, TypeError) as error:
            return [
                self._blocker(
                    "PROOF_MASTER_SOURCES_UNVERIFIED",
                    str(error),
                    "Restore the original source bindings and project output history",
                )
            ]
        return []

    def preflight(
        self,
        plan: dict[str, Any],
        *,
        media_inputs: dict[str, Any],
        tool_readiness: dict[str, Any],
    ) -> dict[str, Any]:
        """Return deterministic blockers before any microproof or full render."""
        blockers: list[dict[str, Any]] = []
        if plan.get("proofPlanHash") != document_hash_excluding(plan, "proofPlanHash"):
            blockers.append(
                self._blocker(
                    "PROOF_PLAN_HASH_MISMATCH",
                    "proof plan bytes changed after compilation",
                    "restore the immutable plan or compile a new plan",
                    entity_ref=str(plan.get("proofPlanId") or ""),
                )
            )
        blockers.extend(self._canonical_preflight(plan))
        blockers.extend(self._import_preflight(plan))
        blockers.extend(self._source_mix_preflight(plan))
        blockers.extend(self._sound_preflight(plan))
        blockers.extend(self._face_preflight(plan))
        blockers.extend(self._generated_preflight(plan, tool_readiness))
        lock = plan.get("canonicalInputLock") or {}
        resolved_paths: dict[str, Path] = {}
        fingerprints = {}
        for key, expected in sorted(lock.items()):
            if not key.startswith("source:"):
                continue
            source_id = key.removeprefix("source:")
            media_input = media_inputs.get(source_id)
            if media_input is None:
                blockers.append(
                    self._blocker(
                        "PROOF_MEDIA_MISSING",
                        f"source media is not registered for {source_id}",
                        "provide the fingerprinted source locator",
                        entity_ref=source_id,
                    )
                )
                continue
            if isinstance(media_input, dict):
                locator = media_input.get("path") or media_input.get("locator")
                classes = {
                    str(media_input.get("mediaClass") or ""),
                    *(
                        str(item.get("mediaClass") or "")
                        for item in media_input.get("ancestry") or []
                        if isinstance(item, dict)
                    ),
                }
            else:
                locator = media_input
                classes = set()
            prohibited = set(
                (plan.get("lineagePolicy") or {}).get("prohibitedMediaClasses") or []
            )
            forbidden = sorted(classes.intersection(prohibited))
            if forbidden:
                blockers.append(
                    self._blocker(
                        "PROOF_FORBIDDEN_MEDIA_ANCESTRY",
                        f"source {source_id} descends from forbidden media",
                        "replace it with an original or admitted canonical source",
                        entity_ref=source_id,
                        actual=forbidden,
                    )
                )
            if not locator:
                blockers.append(
                    self._blocker(
                        "PROOF_MEDIA_MISSING",
                        f"source media locator is empty for {source_id}",
                        "provide the fingerprinted source locator",
                        entity_ref=source_id,
                    )
                )
                continue
            path = Path(locator).resolve()
            resolved_paths[source_id] = path
            if not path.is_file():
                blockers.append(
                    self._blocker(
                        "PROOF_MEDIA_MISSING",
                        f"source media does not exist: {path}",
                        "restore the source at its registered locator",
                        entity_ref=source_id,
                    )
                )
                continue
            fingerprints[source_id] = file_fingerprint(path)
            actual = fingerprints[source_id]["sha256"]
            if actual != expected:
                blockers.append(
                    self._blocker(
                        "PROOF_DEPENDENCY_LOCK_MISMATCH",
                        f"source fingerprint changed for {source_id}",
                        "restore the exact source or compile a new proof plan",
                        entity_ref=source_id,
                        expected=expected,
                        actual=actual,
                    )
                )
        blockers.extend(self._master_source_blockers(plan, fingerprints))
        output = Path(str((plan.get("output") or {}).get("path") or "")).resolve()
        aliases = [
            source_id for source_id, path in resolved_paths.items() if path == output
        ]
        if aliases:
            blockers.append(
                self._blocker(
                    "PROOF_OUTPUT_ALIASES_INPUT",
                    "proof output aliases source media",
                    "choose an output path outside every source locator",
                    entity_ref=aliases[0],
                    actual=str(output),
                )
            )
        refs = {
            item.get("implementationId")
            for item in plan.get("implementationRefs") or []
        }
        for item in plan.get("capabilityResolution") or []:
            if (
                item.get("status") != "resolved"
                or item.get("implementationId") not in refs
            ):
                blockers.append(
                    self._blocker(
                        "PROOF_CAPABILITY_GAP",
                        f"operation {item.get('operationId')} is not fully resolved",
                        "register a compatible implementation and compile a new plan",
                        entity_ref=str(item.get("operationId") or ""),
                    )
                )
        required_tools: set[str] = {"proof-plan-executor"}
        blockers.extend(self._implementation_preflight(plan))
        for item in plan.get("implementationRefs") or []:
            adapter = str(item.get("adapterId") or "").casefold()
            if "ffmpeg" in adapter:
                required_tools.add("ffmpeg")
            if "hyperframes" in adapter:
                required_tools.add("hyperframes")
        for tool in sorted(required_tools):
            if tool_readiness.get(tool) is not True:
                blockers.append(
                    self._blocker(
                        "PROOF_TOOL_NOT_READY",
                        f"required proof tool is not ready: {tool}",
                        f"install or repair {tool}, then rerun preflight",
                        entity_ref=tool,
                        expected=True,
                        actual=tool_readiness.get(tool),
                    )
                )
        from .workspace import TimelineWorkspace

        learning = TimelineWorkspace.provider_learning_diagnostic(self.workspace)
        report = {
            "schemaVersion": "1.0.0",
            "proofPlanId": plan.get("proofPlanId"),
            "proofPlanHash": plan.get("proofPlanHash"),
            "status": "blocked" if blockers else "pass",
            "blockers": blockers,
            "providerLearning": {
                "status": learning["status"],
                "warnings": learning["warnings"],
                "loadedFinalSnapshots": learning["loadedFinalSnapshots"],
                "snapshots": [
                    {
                        "snapshotId": item["snapshotId"],
                        "snapshotHash": item["snapshotHash"],
                        "preventionRules": deepcopy(item.get("preventionRules") or []),
                        "taxonomy": deepcopy(item.get("taxonomy") or []),
                    }
                    for item in learning["snapshots"]
                ],
                "binding": False,
                "inheritedApprovals": False,
            },
        }
        self._bind_camera_environment(report, plan, tool_readiness)
        report["reportHash"] = content_hash(report)
        return report

    def _bind_camera_environment(self, report, plan, tool_readiness):
        if any(
            operation.get("kind") == "camera-transform"
            for operation in plan.get("videoGraph", {}).get("operations", [])
        ):
            environment = tool_readiness.get("cameraEnvironmentHash")
            if (
                tool_readiness.get("camera-runtime") is not True
                or not isinstance(environment, str)
                or len(environment) != 64
                or any(character not in "0123456789abcdef" for character in environment)
            ):
                report["blockers"].append(
                    self._blocker(
                        "PROOF_CAMERA_RUNTIME_UNBOUND",
                        "Selected camera runtime lacks an observed rendering environment",
                        "Use the native camera renderer to inspect installed tools before preflight",
                    )
                )
                report["status"] = "blocked"
            else:
                report["cameraEnvironmentHash"] = environment

    def require_preflight(
        self,
        plan: dict[str, Any],
        *,
        media_inputs: dict[str, Any],
        tool_readiness: dict[str, Any],
    ) -> dict[str, Any]:
        report = self.preflight(
            plan,
            media_inputs=media_inputs,
            tool_readiness=tool_readiness,
        )
        if report["blockers"]:
            blocker = report["blockers"][0]
            raise ProofPlanError(
                blocker["code"],
                blocker["message"],
                blocker["remediation"],
                entity_ref=blocker.get("entityRef"),
                expected=blocker.get("expected"),
                actual=blocker.get("actual"),
            )
        return report
