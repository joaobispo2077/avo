"""Deterministic cut-proof lineage, decode, duration, and risk-window checks."""

from __future__ import annotations

import json
import subprocess
from itertools import pairwise
from pathlib import Path
from typing import Any

from avo.timeline.contracts import content_hash, file_fingerprint, validate_document
from avo.timeline.import_layout import audio_sample_ranges
from avo.timeline.lineage import (
    lineage_from_materialization,
    validate_audiovisual_lineage,
)
from avo.timeline.projection import ProjectionError, verify_projection

from .source_fidelity import media_from_probe, source_fidelity_evidence


def _seconds(value: dict[str, Any]) -> float:
    timebase = value["timebase"]
    return float(value["ticks"]) * float(timebase["num"]) / float(timebase["den"])


def _join_windows(workspace: Any) -> list[dict[str, Any]]:
    if workspace is None:
        return []
    store = workspace.store("cmap")
    index = store.load_index()
    if not index["headRevisionId"]:
        return []
    revision = store.revision(index["headRevisionId"])
    elapsed = 0.0
    windows = []
    segments = revision["snapshot"].get("segments") or []
    for ordinal, segment in enumerate(segments):
        elapsed += _seconds(segment["out"]) - _seconds(segment["in"])
        if ordinal < len(segments) - 1:
            windows.append(
                {
                    "start": max(0.0, elapsed - 0.25),
                    "end": elapsed + 0.25,
                    "reason": f"join:{segment['segmentId']}->{segments[ordinal + 1]['segmentId']}",
                }
            )
    return windows


def _retained_dialogue_edge(node, source_id, ranges, *, entering):
    source_range = node.get("sourceRange") or {}
    if not source_range:
        return False
    if entering:
        sample = source_range["startSample"]
    else:
        sample = source_range["endSampleExclusive"] - 1
    position = sample / node["sourceSampleRate"]
    return any(start <= position < end for start, end in ranges.get(source_id, ()))


def _audio_key(source_id, stream, source, output):
    return (
        source_id,
        stream,
        source["startSample"],
        source["endSampleExclusive"],
        output["startSample"],
        output["endSampleExclusive"],
    )


def _placed_audio_tracks(layout):
    active = {
        track["trackId"]
        for track in layout["tracks"]
        if track["kind"] == "audio" and track["enabled"] and not track["muted"]
    }
    tracks = {}
    for item in layout["placements"]:
        if (
            item["trackId"] not in active
            or item["mediaKind"] != "audio"
            or not item["enabled"]
            or item.get("muted", False)
        ):
            continue
        stream = item["routing"]["audioSelection"]["streamIndex"]
        key = _audio_key(item["sourceId"], stream, *audio_sample_ranges(item))
        tracks.setdefault(key, set()).add(item["trackId"])
    return tracks


def _native_speech_join_windows(plan, retained_ranges, *, placed_tracks=None):
    graph = plan["audioGraph"]
    rate = graph["sampleRate"]
    trims = {
        op["parameters"]["nodeId"]: op["parameters"]
        for op in graph["operations"]
        if op["kind"] == "trim"
    }
    groups = {}
    for node in graph["nodes"]:
        if node["kind"] not in {"source", "silence"}:
            continue
        if placed_tracks is None:
            groups.setdefault(None, []).append(node)
        elif node["kind"] == "source":
            trim = trims[node["nodeId"]]
            key = _audio_key(
                trim["sourceId"],
                trim["source"]["streamIndex"],
                node["sourceRange"],
                node["outputRange"],
            )
            for track in placed_tracks.get(key, ()):
                groups.setdefault(track, []).append(node)
    windows = []
    for lead in groups.values():
        lead.sort(key=lambda node: node["outputRange"]["startSample"])
        windows.extend(_speech_joins(lead, trims, rate, retained_ranges))
    return windows


def _speech_joins(lead, trims, rate, retained_ranges):
    windows = []
    for left, right in pairwise(lead):
        boundary = right["outputRange"]["startSample"]
        left_id, right_id = left["nodeId"], right["nodeId"]
        if left["outputRange"]["endSampleExclusive"] != boundary:
            continue
        if retained_ranges is not None and not (
            _retained_dialogue_edge(
                left,
                trims.get(left_id, {}).get("sourceId"),
                retained_ranges,
                entering=False,
            )
            and _retained_dialogue_edge(
                right,
                trims.get(right_id, {}).get("sourceId"),
                retained_ranges,
                entering=True,
            )
        ):
            continue
        center = boundary / rate
        windows.append(
            {
                "start": max(0.0, center - 0.25),
                "end": center + 0.25,
                "reason": f"join:{left_id}->{right_id}",
            }
        )
    return windows


def _native_review_windows(workspace, materialization):
    from avo.timeline.proof_plan import ProofPlanCompiler

    plan = ProofPlanCompiler(workspace).load(materialization["proofPlanId"])
    store = workspace.store("cmap")
    index = workspace.require_active("cmap")
    cmap = store.revision(index["headRevisionId"])["snapshot"]
    if cmap.get("layoutMode") == "placed":
        speech = _native_speech_join_windows(
            plan, None, placed_tracks=_placed_audio_tracks(cmap["layout"])
        )
    else:
        retained_ranges = {}
        for segment in cmap["segments"]:
            retained_ranges.setdefault(segment["sourceId"], []).append(
                (_seconds(segment["in"]), _seconds(segment["out"]))
            )
        speech = _native_speech_join_windows(plan, retained_ranges)
    rate = plan["output"]["frameRate"]
    seconds_per_frame = rate["den"] / rate["num"]
    visual = [
        {
            "start": window["startFrame"] * seconds_per_frame,
            "end": window["endFrameExclusive"] * seconds_per_frame,
            "reason": f"microproof:{index + 1}",
        }
        for index, window in enumerate(plan["validationPlan"].get("microproof", []))
    ]
    visual.extend(
        {
            "start": op["outputRange"]["startFrame"] * seconds_per_frame,
            "end": op["outputRange"]["endFrameExclusive"] * seconds_per_frame,
            "reason": f"overlay:{op['operationId']}",
        }
        for op in plan["videoGraph"]["operations"]
        if op["kind"] == "overlay-video"
    )
    return speech, visual


def _require_assembly_dependencies(workspace, materialization, dependencies):
    lock = materialization["canonicalInputLock"]
    expected = {
        "materialization": materialization["materializationHash"],
        "assembly-output": materialization["output"]["sha256"],
        "picture-lineage": materialization["pictureLineageHash"],
        "delivery-fidelity-policy": materialization["deliveryFidelityPolicyHash"],
        "raw": content_hash(lock["rawFingerprints"]),
    }
    for name, prefix in (
        ("cmap", "cmap"),
        ("sync-map", "sync"),
        ("bmap", "bmap"),
        ("tracks", "tracks"),
    ):
        index = workspace.require_active(name)
        head = next(
            item
            for item in index["revisionRefs"]
            if item["revisionId"] == index["headRevisionId"]
        )
        if (
            lock[f"{prefix}RevisionId"] != head["revisionId"]
            or lock[f"{prefix}RevisionHash"] != head["contentSha256"]
        ):
            raise ProjectionError(f"assembly {name} dependency is not current")
        expected[name] = head["contentSha256"]
    if any(dependencies.get(key) != value for key, value in expected.items()):
        raise ProjectionError("assembly review dependencies are not exact")
    sync = workspace.store("sync-map").effective_approval()
    if sync is None or sync["subject"]["contentSha256"] != expected["sync-map"]:
        raise ProjectionError("current approved Sync/N/A is missing or stale")


def _require_generated_node_binding(node, record):
    generator = node["generator"]
    if node.get("kind") != "generated" or node.get("mediaClass") != "generated":
        raise ProjectionError("code-drawn generated lineage was relabelled")
    expected = (
        generator.get("recordHash") == record["recordHash"],
        generator.get("inputLockRef")
        == record["parameters"]["codeDrawn"]["inputLockRef"],
        node.get("sha256") == record["output"]["sha256"],
    )
    if not all(expected):
        raise ProjectionError(
            "code-drawn generated lineage identity/input lock mismatch"
        )


def _require_generated_node(workspace, node, environment):
    from avo.timeline.generated_assets import GeneratedAssetError, GeneratedAssetService
    from avo.timeline.media_admission import is_code_drawn_asset

    generator = node.get("generator") or {}
    selected = generator.get("adapterId") == "code-drawn"
    if selected and environment is None:
        raise ProjectionError(
            "code-drawn generated receipt requires fresh environment observations"
        )
    if not hasattr(workspace, "timeline_dir"):
        raise ProjectionError("generated receipt canonical workspace is missing")
    service = GeneratedAssetService(workspace)
    try:
        record = service.load(str(generator.get("assetId") or ""))
        if not is_code_drawn_asset(record) and not selected:
            return
        admitted = service.admit(record["assetId"], code_drawn_environment=environment)
    except GeneratedAssetError as error:
        raise ProjectionError(
            f"generated receipt is unavailable or stale: {error}"
        ) from error
    _require_generated_node_binding(node, admitted)


def _require_generated_receipts(workspace, materialization, environment):
    graphs = [materialization["pictureLineage"]]
    if materialization.get("audiovisualLineage"):
        graphs.append(materialization["audiovisualLineage"])
    for graph in graphs:
        for node in graph.get("nodes") or []:
            generator = node.get("generator") or {}
            if generator.get("adapterId") == "code-drawn" or generator.get("assetId"):
                _require_generated_node(workspace, node, environment)


def _require_assembly_lineage(
    workspace,
    materialization,
    candidate,
    dependencies,
    materialization_path,
    probe,
    code_drawn_environment=None,
):
    if materialization_path is None:
        raise ProjectionError("persisted assembly materialization is required")
    persisted = json.loads(Path(materialization_path).read_text(encoding="utf-8"))
    if persisted != materialization:
        raise ProjectionError("persisted assembly materialization differs")
    validate_document(materialization, "avo.materialization.schema.json")
    actual = file_fingerprint(candidate)
    output = materialization["output"]
    if (
        actual["sha256"] != output["sha256"]
        or actual["sizeBytes"] != output["sizeBytes"]
        or Path(output["locator"]).resolve() != candidate.resolve()
    ):
        raise ProjectionError("assembly candidate differs from materialization")
    _require_assembly_dependencies(workspace, materialization, dependencies)
    _require_assembly_graph(materialization, candidate, actual)
    _require_generated_receipts(workspace, materialization, code_drawn_environment)
    result = source_fidelity_evidence(
        checkpoint="pre-master",
        candidate=media_from_probe(
            probe or {},
            locator=str(candidate),
            size_bytes=actual["sizeBytes"],
            sha256=actual["sha256"],
        ),
        materialization=materialization,
    )
    if result["status"] != "pass":
        raise ProjectionError(
            f"assembly fidelity validation failed: {result['findings']}"
        )


def _require_assembly_graph(materialization, candidate, actual):
    graphs = [materialization["pictureLineage"]]
    if "audiovisualLineage" in materialization:
        graph = lineage_from_materialization(materialization)
        if graph["lineageHash"] != materialization.get("audiovisualLineageHash"):
            raise ProjectionError("assembly audiovisual lineage hash differs")
        graphs.append(graph)
    for graph in graphs:
        validate_audiovisual_lineage(graph)
        if (
            graph["canonicalInputLock"] != materialization["canonicalInputLock"]
            or graph["projectionHash"] != materialization["projectionHash"]
        ):
            raise ProjectionError("assembly lineage canonical binding differs")
        for node in graph["nodes"]:
            if node["nodeId"] in graph["rootIds"] and (
                node["sha256"] != actual["sha256"]
                or Path(node["locator"]).resolve() != candidate.resolve()
            ):
                raise ProjectionError("assembly lineage output differs from candidate")


def _require_cut_lineage(
    workspace,
    materialization,
    candidate,
    dependencies,
    *,
    materialization_path=None,
    probe=None,
    code_drawn_environment=None,
):
    if workspace is None:
        raise ProjectionError("canonical workspace is required")
    if materialization and materialization.get("kind") == "assembly":
        _require_assembly_lineage(
            workspace,
            materialization,
            Path(candidate),
            dependencies,
            materialization_path,
            probe,
            code_drawn_environment,
        )
        return
    if materialization and materialization.get("kind") == "proof-plan":
        from avo.timeline.approval_service import require_native_proof_materialization

        expected = require_native_proof_materialization(
            workspace, materialization, candidate
        )
        if any(dependencies.get(key) != value for key, value in expected.items()):
            raise ProjectionError("candidate native proof dependencies are not exact")
    else:
        verify_projection(workspace)
    _require_current_cut_heads(workspace, candidate, dependencies)


def _require_current_cut_heads(workspace, candidate, dependencies):
    cmap_store = workspace.store("cmap")
    cmap_index = cmap_store.load_index()
    cmap_ref = next(
        item
        for item in cmap_index["revisionRefs"]
        if item["revisionId"] == cmap_index["headRevisionId"]
    )
    if dependencies.get("cmap") != cmap_ref["contentSha256"]:
        raise ProjectionError("candidate CMap dependency is not current")
    sync_event = workspace.store("sync-map").effective_approval()
    if sync_event is None:
        raise ProjectionError("current approved Sync/N/A is missing")
    if dependencies.get("sync-map") != sync_event["subject"]["contentSha256"]:
        raise ProjectionError("candidate Sync dependency is not current")
    candidate_hash = file_fingerprint(candidate)["sha256"]
    if dependencies.get("cutOutput") and dependencies["cutOutput"] != candidate_hash:
        raise ProjectionError("cut-output dependency does not match candidate bytes")


class CutProofQcAdapter:
    def check(self, candidate: Path, **request: Any) -> dict[str, Any]:
        candidate = Path(candidate)
        findings: list[dict[str, Any]] = []
        duration = 0.0
        probe: dict[str, Any] = {}
        try:
            probe = json.loads(
                subprocess.run(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_streams",
                        "-show_format",
                        "-of",
                        "json",
                        str(candidate),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
            )
            duration = float((probe.get("format") or {}).get("duration") or 0)
            if duration <= 0:
                findings.append(
                    {
                        "id": "duration",
                        "classification": "technical",
                        "message": "candidate duration is invalid",
                    }
                )
            if not any(
                item.get("codec_type") == "video" for item in probe.get("streams") or []
            ):
                findings.append(
                    {
                        "id": "video-stream",
                        "classification": "technical",
                        "message": "video stream missing",
                    }
                )
            subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(candidate), "-f", "null", "-"],
                check=True,
                capture_output=True,
            )
        except Exception as error:
            findings.append(
                {"id": "decode", "classification": "technical", "message": str(error)}
            )

        workspace = request.get("workspace")
        dependencies = request.get("dependencies") or {}
        materialization = request.get("materialization") or {}
        native_clock = (
            materialization.get("kind") == "proof-plan"
            and materialization.get("checkpoint") != "cut-proof"
        )
        speech = []
        picture = []
        try:
            _require_cut_lineage(
                workspace,
                request.get("materialization"),
                candidate,
                dependencies,
                materialization_path=request.get("materialization_path"),
                probe=probe,
                code_drawn_environment=request.get("code_drawn_environment"),
            )
            if native_clock:
                speech, picture = _native_review_windows(workspace, materialization)
        except (
            OSError,
            ProjectionError,
            StopIteration,
            KeyError,
            ValueError,
            RuntimeError,
        ) as error:
            findings.append(
                {"id": "lineage", "classification": "lineage", "message": str(error)}
            )

        if not dependencies or any(
            len(str(value)) != 64 for value in dependencies.values()
        ):
            findings.append(
                {
                    "id": "dependency-lock",
                    "classification": "lineage",
                    "message": "exact dependency lock missing",
                }
            )

        transcript_windows = list(request.get("risk_windows") or [])
        for window in speech if native_clock else _join_windows(workspace):
            if window not in transcript_windows:
                transcript_windows.append(window)
        required_windows = transcript_windows + [
            window for window in picture if window not in transcript_windows
        ]
        lineage_findings = [
            item for item in findings if item["classification"] == "lineage"
        ]
        technical_findings = [
            item for item in findings if item["classification"] == "technical"
        ]
        sync_findings = [
            item for item in lineage_findings if "Sync" in item.get("message", "")
        ]
        return {
            "status": "pass" if not findings else "fail",
            "evidence": [
                {
                    "kind": "lineage",
                    "status": "pass" if not lineage_findings else "fail",
                    "findings": lineage_findings,
                },
                {
                    "kind": "technical-qc",
                    "status": "pass" if not technical_findings else "fail",
                    "findings": technical_findings,
                },
                {
                    "kind": "sync",
                    "status": "pass" if not sync_findings else "fail",
                    "findings": sync_findings,
                },
            ],
            "duration": duration,
            "candidate": file_fingerprint(candidate),
            "requiredWindows": required_windows,
            "requiredTranscriptionWindows": transcript_windows,
            "nativeProgramClock": native_clock,
            "coverage": {"mode": "full", "windows": required_windows},
            "findings": findings,
            "tool": "avo-cut-qc",
            "toolVersion": "1.0.0",
        }
