"""Execute source-only sequential ProofPlan cuts, with one final audio encode.

Unsupported composition operations fail before media creation. Microproofs use
the same source routing and complete segment fade envelope as the full graph.
Lossless temporary segments are never reused across plans.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from contextvars import copy_context
from fractions import Fraction
from pathlib import Path
from typing import Any

from avo.adapters.media.cutting_audio import _observed_source_fingerprint
from avo.audio_restoration import (
    afftdn_filter,
    dialogue_treatment_filter,
    validate_dialogue_noise_policy,
    validate_dialogue_treatment_policy,
)
from avo.capabilities import default_proof_capability_registry
from avo.loudness_profiles import limiter_filter_for
from avo.timeline.contracts import file_fingerprint, fingerprint_stage
from avo.timeline.proof_validation_stage import (
    in_proof_validation_batch,
    proof_pixel_observations,
)

from .ffprobe import INVENTORY_ENTRIES
from .local_source import local_source_arguments

PROOF_AUDIO_BITRATE = "192k"


def _run(arguments: list[str]) -> None:
    long_filter = next(
        (
            index
            for index, argument in enumerate(arguments[:-1])
            if argument in {"-vf", "-filter_complex"}
            and len(arguments[index + 1]) > 16000
        ),
        None,
    )
    if long_filter is not None:
        with tempfile.TemporaryDirectory(prefix="avo-proof-filter-") as directory:
            script = Path(directory) / "proof.ffgraph"
            script.write_text(arguments[long_filter + 1], encoding="utf-8")
            option = (
                "-filter_script:v"
                if arguments[long_filter] == "-vf"
                else "-filter_complex_script"
            )
            _run(
                [
                    *arguments[:long_filter],
                    option,
                    str(script),
                    *arguments[long_filter + 2 :],
                ]
            )
        return
    result = subprocess.run(arguments, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"ProofPlan ffmpeg failed: {result.stderr[-4000:]}")


def _bounds(value: dict[str, Any], first: str, last: str) -> tuple[int, int]:
    start, end = value[first], value[last]
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (start, end)):
        raise RuntimeError("ProofPlan boundaries must be integers")
    if start < 0 or end <= start:
        raise RuntimeError("ProofPlan requires nonempty half-open ranges")
    return start, end


def _seconds(ticks: int, timebase: dict[str, int]) -> Fraction:
    return Fraction(ticks * timebase["num"], timebase["den"])


def _validate_ancestry(value: Any) -> None:
    if isinstance(value, dict):
        if value.get("mediaClass") in {
            "proof",
            "preview",
            "proxy",
            "master",
            "delivery",
        }:
            raise RuntimeError(
                f"Prohibited recursive ProofPlan ancestry: {value.get('locator')}"
            )
        if "locator" in value and any(
            p.casefold() in {"proof", "preview", "proxy", "master", "delivery"}
            for p in Path(value["locator"]).parts
        ):
            raise RuntimeError(
                f"Prohibited recursive ProofPlan ancestry: {value['locator']}"
            )
        for item in value.values():
            _validate_ancestry(item)
    elif isinstance(value, list):
        for item in value:
            _validate_ancestry(item)


def _source_identity(parameters, lock):
    source = parameters["source"]
    path = Path(source["locator"])
    if set(source) - {"locator", "sha256", "mediaClass", "streamIndex", "ancestry"}:
        raise RuntimeError(f"Unsupported source metadata or ancestry: {path}")
    _validate_ancestry(source.get("ancestry", []))
    if source.get("mediaClass") != "source" or any(
        part.casefold() in {"preview", "proof", "proxy", "master", "delivery"}
        for part in path.parts
    ):
        raise RuntimeError(f"Prohibited ProofPlan ancestry: {path}")
    expected = lock.get(f"source:{parameters['sourceId']}")
    if not expected or expected != source.get("sha256"):
        raise RuntimeError(f"ProofPlan source lock mismatch: {path}")
    return source, path, expected


def _stream_index(source, path):
    stream = source["streamIndex"]
    if isinstance(stream, bool) or not isinstance(stream, int) or stream < 0:
        raise RuntimeError(f"Invalid source stream: {path}")
    return stream


def _selected_stream(source, path, streams, audio_node):
    stream = _stream_index(source, path)
    metadata = next((s for s in streams if s["index"] == stream), {})
    expected_type = "audio" if audio_node is not None else "video"
    if metadata.get("codec_type") != expected_type:
        raise RuntimeError(f"Selected stream is not {expected_type}: {path}:{stream}")
    if audio_node is not None and (
        int(metadata["sample_rate"]) != audio_node["sourceSampleRate"]
        or int(metadata["channels"])
        != {"mono": 1, "stereo": 2}[audio_node["sourceLayout"]]
    ):
        raise RuntimeError(
            f"Actual audio source rate/layout differs from graph: {path}:{stream}"
        )
    return path, stream


def _source(
    parameters: dict[str, Any],
    lock: dict[str, str],
    cache: dict[str, dict],
    *,
    audio_node: dict | None = None,
    literal_still: bool = False,
) -> tuple[Path, int]:
    source, path, expected = _proof_source_identity(parameters, lock, audio_node)
    key = str(path.resolve())
    if key not in cache:
        actual_hash = _observed_source_fingerprint(path, observe=file_fingerprint)[
            "sha256"
        ]
        if actual_hash != expected:
            raise RuntimeError(f"ProofPlan source bytes changed: {path}")
        probe = json.loads(
            subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    *local_source_arguments(path, literal_still=literal_still),
                    "-show_entries",
                    INVENTORY_ENTRIES,
                    "-of",
                    "json",
                    "-i",
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
            ).stdout
        )
        cache[key] = {
            "sha256": actual_hash,
            "streams": probe["streams"],
            "format": probe.get("format", {}),
        }
    if cache[key]["sha256"] != expected:
        raise RuntimeError(f"ProofPlan source bytes changed: {path}")
    return _selected_stream(source, path, cache[key]["streams"], audio_node)


def _proof_source_identity(parameters, lock, audio_node):
    if parameters.get("generatedAudioRef") is None:
        return _source_identity(parameters, lock)
    if audio_node is None:
        raise RuntimeError("Generated audio is available only to an audio mix node")
    from avo.timeline.artcraft_audio import resolve_generated_audio_trim

    fingerprint = resolve_generated_audio_trim(parameters, lock, audio_node)
    return parameters["source"], Path(fingerprint["locator"]), fingerprint["sha256"]


def _clock_header_integer(value):
    return None if value in (None, "N/A", "") else int(value)


def _verify_picture_clock(path, stream, cache, fps, *, end_gap_frames=0):
    from .video_clock import verify_video_clock

    source = cache[str(path.resolve())]
    clocks = source.setdefault("videoClocks", {})
    key = (stream, fps, end_gap_frames)
    if key not in clocks:
        metadata = next(item for item in source["streams"] if item["index"] == stream)
        try:
            evidence = verify_video_clock(
                path,
                stream,
                fps,
                time_base=metadata.get("time_base"),
                expected_sha256=source["sha256"],
                expected_frames=_clock_header_integer(metadata.get("nb_frames")),
                start_ticks=_clock_header_integer(metadata.get("start_pts")),
                allow_end_gap=bool(end_gap_frames),
            )
            if evidence.get("endGapFrames", 0) != end_gap_frames:
                raise ValueError(
                    "Original video end gap differs from its canonical declaration"
                )
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(
                f"Original picture clock is unverified: {path}:{stream}: {exc}"
            ) from exc
        clocks[key] = evidence
    return clocks[key]


def _validate_audio_node(node, rate):
    if node["kind"] not in {"source", "silence"}:
        raise RuntimeError(f"Unsupported ProofPlan audio node: {node['kind']}")
    if node["targetLayout"] != "stereo" or node["targetSampleRate"] != rate:
        raise RuntimeError("Unsupported ProofPlan audio target mapping")
    if node["latencyCompensationSamples"]:
        raise RuntimeError("Explicit latency reconciliation is not implemented")
    count = {"mono": 1, "stereo": 2}.get(node["sourceLayout"], 0)
    if len(node["channelMap"]) != 2 or any(
        v < 0 or v >= count for v in node["channelMap"]
    ):
        raise RuntimeError("Invalid ProofPlan source channel mapping")


def _audio_nodes(nodes: list[dict[str, Any]], rate: int) -> dict:
    node_by_range = {}
    for node in nodes:
        bounds = _bounds(node["outputRange"], "startSample", "endSampleExclusive")
        if bounds in node_by_range:
            raise RuntimeError("Unsupported overlapping ProofPlan audio nodes")
        _validate_audio_node(node, rate)
        node_by_range[bounds] = node
    return node_by_range


def _video_parameters(operation: dict, refs: dict, registry: Any) -> dict:
    if operation["kind"] != "trim":
        raise RuntimeError(
            f"Unsupported ProofPlan video operation: {operation['kind']}"
        )
    implementation = registry.resolve(
        "trim", implementation_id=operation["implementationId"]
    )
    if (
        implementation is None
        or refs.get(operation["implementationId"]) != implementation.proof_reference()
    ):
        raise RuntimeError("ProofPlan trim implementation is unsupported or stale")
    parameters = operation["parameters"]
    required = {"sourceId", "source", "sourceRange"}
    if not required <= set(parameters) or set(parameters) - required - {
        "videoTailPolicy"
    }:
        raise RuntimeError("Unsupported video trim parameters")
    if operation["inputs"] != [parameters["sourceId"]]:
        raise RuntimeError("Unconsumed video trim input")
    return parameters


def _tail_policy(value):
    if not isinstance(value, dict) or set(value) != {"mode", "maxHoldMilliseconds"}:
        raise RuntimeError("Invalid explicit video tail policy")
    budget = value["maxHoldMilliseconds"]
    if (
        value["mode"] != "hold-last-frame"
        or type(budget) is not int
        or not 1 <= budget <= 200
    ):
        raise RuntimeError("Video tail policy requires hold-last-frame budget 1..200ms")
    return Fraction(budget, 1000)


def _video_eof(path, stream, metadata):
    if "duration" not in metadata:
        raise RuntimeError("Explicit video tail policy requires video duration")
    probe = json.loads(
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                str(stream),
                "-show_packets",
                "-show_entries",
                "packet=pts_time,duration_time",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    packets = probe.get("packets", [])
    if not packets or any(
        "pts_time" not in p or "duration_time" not in p for p in packets
    ):
        raise RuntimeError(
            "Explicit video tail policy requires packet timestamps/durations"
        )
    if any(Fraction(p["duration_time"]) <= 0 for p in packets):
        raise RuntimeError(
            "Explicit video tail policy requires positive packet durations"
        )
    return max(Fraction(p["pts_time"]) + Fraction(p["duration_time"]) for p in packets)


def _video_tail(
    parameters, picture, cache, source_start, source_duration, target_duration
):
    if "videoTailPolicy" not in parameters:
        return None
    budget = _tail_policy(parameters["videoTailPolicy"])
    path, stream = picture
    probe = cache[str(path.resolve())]
    metadata = next(s for s in probe["streams"] if s["index"] == stream)
    container_duration = probe["format"].get("duration")
    if container_duration is None or source_start + source_duration > Fraction(
        container_duration
    ):
        raise RuntimeError("Explicit video tail range exceeds container duration")
    # Input -ss uses the container-relative clock, whereas packet PTS may be offset.
    eof = _video_eof(path, stream, metadata) - Fraction(
        probe["format"].get("start_time", "0")
    )
    if source_start >= eof:
        raise RuntimeError("Explicit video tail requires an available source frame")
    hold = max(Fraction(0), source_start + max(source_duration, target_duration) - eof)
    if hold > budget:
        raise RuntimeError("Explicit video tail hold exceeds declared budget")
    return {
        "sourceId": parameters["sourceId"],
        "policy": parameters["videoTailPolicy"],
        "sourceVideoEndSeconds": float(eof),
        "actualHoldMilliseconds": float(hold * 1000),
        "padSeconds": float(budget),
    }


def _require_output_pixel_format(spec, conformance):
    if "pixelFormat" not in spec:
        return
    supported = (
        {"gbrp16le", "yuv420p", "yuv420p10le", "yuv444p10le"}
        if conformance
        else {"yuv420p"}
    )
    if spec["pixelFormat"] not in supported:
        raise RuntimeError(
            "ProofPlan pixel format is not qualified for selected output codec"
        )


def _output_settings(execution: dict) -> tuple:
    spec = execution["output"]
    fps = Fraction(spec["frameRate"]["num"], spec["frameRate"]["den"])
    rate = spec["audioSampleRate"]
    if (
        spec["channelLayout"] != "stereo"
        or rate != execution["audioGraph"]["sampleRate"]
    ):
        raise RuntimeError("ProofPlan requires consistent stereo output/sample rate")
    conformance = spec.get("conformance", False)
    if type(conformance) is not bool:
        raise RuntimeError("Conformance selection must be a boolean")
    codecs = (spec["videoCodec"], spec["audioCodec"])
    if conformance:
        valid = codecs == ("ffv1", "pcm_s32le")
    else:
        valid = codecs[0] in {"libx264", "h264_nvenc"} and codecs[1] == "aac"
    if not valid:
        raise RuntimeError("Unsupported ProofPlan output codec")
    if "audioMastering" in spec:
        _require_placed_mastering(execution)
    _require_output_pixel_format(spec, conformance)
    if not execution["audioGraph"]["singleFinalEncode"]:
        raise RuntimeError("ProofPlan requires one final audio encode")
    return spec, fps, rate


def _require_placed_mastering(execution):
    spec = execution["output"]
    operations = execution.get("videoGraph", {}).get("operations", [])
    if (
        spec["audioCodec"] != "aac"
        or execution.get("checkpoint") == "cut-proof"
        or not any(op["kind"] == "source-layout" for op in operations)
    ):
        raise RuntimeError("Proof audio mastering requires a placed finishing AAC mix")
    _mastering_filter(spec["audioMastering"])


def _mastering_filter(policy):
    required = {"gainDb", "peakCeilingDbfs"}
    if not isinstance(policy, dict) or not required <= policy.keys() <= required | {
        "perceptualNoiseSubstitution"
    }:
        raise RuntimeError("Proof audio mastering requires gain and peak ceiling")
    if type(policy.get("perceptualNoiseSubstitution", True)) is not bool:
        raise RuntimeError(
            "Proof audio mastering noise substitution requires a boolean"
        )
    for key, lower, upper in (("gainDb", -12, 12), ("peakCeilingDbfs", -12, -1)):
        value = policy[key]
        if type(value) not in (int, float) or not lower <= value <= upper:
            raise RuntimeError(f"Proof audio mastering {key} is outside its bounds")
    limiter = limiter_filter_for(policy["peakCeilingDbfs"], latency_compensated=True)
    return f"volume={policy['gainDb']:g}dB,{limiter},"


def _audio_operations(graph: dict) -> tuple:
    audio_trims, encodes = {}, []
    for operation in graph["operations"]:
        if operation["kind"] == "resample":
            continue
        if operation["kind"] == "encode":
            if operation["parameters"]:
                raise RuntimeError("Unsupported final encode parameters")
            encodes.append(operation)
        elif operation["kind"] == "trim":
            parameters = operation["parameters"]
            if set(parameters) - {
                "nodeId",
                "sourceId",
                "source",
                "fadeInSamples",
                "fadeOutSamples",
                "dialogueNoiseReductionPolicy",
                "dialogueTreatmentPolicy",
            }:
                raise RuntimeError("Unsupported audio trim parameters")
            if "dialogueTreatmentPolicy" in parameters:
                validate_dialogue_treatment_policy(
                    parameters["dialogueTreatmentPolicy"]
                )
            if parameters["nodeId"] in audio_trims:
                raise RuntimeError("Duplicate audio trim operation")
            audio_trims[parameters["nodeId"]] = operation
        else:
            raise RuntimeError(
                f"Unsupported ProofPlan audio operation: {operation['kind']}"
            )
    return audio_trims, encodes


def _resample_operations(graph: dict) -> dict:
    operations = {}
    for operation in graph["operations"]:
        if operation["kind"] != "resample":
            continue
        parameters = operation["parameters"]
        if set(parameters) != {"nodeId", "sourceSampleRate", "targetSampleRate"}:
            raise RuntimeError("Unsupported resample parameters")
        node_id = parameters["nodeId"]
        if node_id in operations:
            raise RuntimeError("Duplicate resample operation")
        operations[node_id] = operation
    return operations


def _validate_resampling(graph: dict, nodes: list[dict], rate: int) -> None:
    operations = _resample_operations(graph)
    required = {
        n["nodeId"]
        for n in nodes
        if n["kind"] in {"source", "music", "sfx", "ambience"}
        and n["sourceSampleRate"] != rate
    }
    if set(operations) != required:
        raise RuntimeError("Missing or unused explicit resample operation")
    for node in nodes:
        if node["nodeId"] in required:
            operation = operations[node["nodeId"]]
            if operation["range"] != node["outputRange"] or operation["parameters"] != {
                "nodeId": node["nodeId"],
                "sourceSampleRate": node["sourceSampleRate"],
                "targetSampleRate": rate,
            }:
                raise RuntimeError(
                    "Resample operation differs from source/target contract"
                )


def _segment_audio(node, audio_trims, execution, cache, sample_bounds, rate, fps):
    audio = None
    fades = (0, 0)
    if node["kind"] == "source":
        trim = audio_trims.get(node["nodeId"])
        if trim is None or trim["range"] != node["outputRange"]:
            raise RuntimeError("Missing exact audio source trim operation")
        audio = _source(
            trim["parameters"],
            execution["canonicalInputLock"],
            cache,
            audio_node=node,
        )
        fades = tuple(
            trim["parameters"].get(key, 0)
            for key in ("fadeInSamples", "fadeOutSamples")
        )
        if any(not isinstance(v, int) or v < 0 for v in fades):
            raise RuntimeError("Audio fades require nonnegative sample counts")
        astart, aend = _bounds(node["sourceRange"], "startSample", "endSampleExclusive")
        if (
            abs(
                round(Fraction(aend - astart, node["sourceSampleRate"]) * rate)
                - (sample_bounds[1] - sample_bounds[0])
            )
            > rate / fps
            or max(fades) > sample_bounds[1] - sample_bounds[0]
        ):
            raise RuntimeError(
                "Audio source duration/fades differ from target duration"
            )
    return audio, fades


def _dialogue_noise_policy(node, audio_trims):
    parameters = audio_trims.get(node["nodeId"], {}).get("parameters", {})
    if "dialogueNoiseReductionPolicy" not in parameters:
        return None
    if node["targetSampleRate"] != 48000:
        raise ValueError("Dialogue noise policy requires calibrated 48 kHz output")
    return validate_dialogue_noise_policy(
        parameters["dialogueNoiseReductionPolicy"],
        parameters["source"]["streamIndex"],
        node["channelMap"],
    )


def _validate_consumed(cursor, used_audio, nodes, audio_trims):
    if (
        not cursor
        or len(used_audio) != len(nodes)
        or set(audio_trims) != {n["nodeId"] for n in nodes if n["kind"] == "source"}
    ):
        raise RuntimeError("Unconsumed or empty ProofPlan graph")


def _audio_frame_ranges(node_by_range, fps, rate):
    result, cursor = [], 0
    for (start, end), node in sorted(node_by_range.items()):
        first, last = (
            round(Fraction(start, rate) * fps),
            round(Fraction(end, rate) * fps),
        )
        if start != cursor or any(
            round(Fraction(frame, 1) / fps * rate) != sample
            for frame, sample in ((first, start), (last, end))
        ):
            raise RuntimeError("Audio graph requires contiguous frame-aligned coverage")
        result.append((first, last, node))
        cursor = end
    if not result:
        raise RuntimeError("ProofPlan requires complete audio coverage")
    return result


def _picture_source(operation, generated, execution, cache, fps):
    parameters = operation["parameters"]
    region = operation["outputRange"]
    start, end = _bounds(region, "startFrame", "endFrameExclusive")
    if operation["kind"] == "generated-clip":
        asset = generated[operation["operationId"]]
        source = parameters["sourceRange"]
        return (
            (asset["path"], asset["video"]["index"]),
            Fraction(source["startFrame"], 1) / fps,
            Fraction(end - start, 1) / fps,
            None,
        )
    picture = _source(parameters, execution["canonicalInputLock"], cache)
    source_range = parameters["sourceRange"]
    raw_start, raw_end = _bounds(source_range, "startTicks", "endTicks")
    source_start = _seconds(raw_start, source_range["timebase"])
    source_duration = _seconds(raw_end - raw_start, source_range["timebase"])
    if execution.get("sourceAssemblyPolicy") == "preserve-import":
        evidence = _verify_picture_clock(*picture, cache, fps)
        if (source_start + source_duration) * fps > evidence["packetCount"]:
            raise RuntimeError("Trim exceeds verified available picture frames")
    if abs(source_duration - Fraction(end - start, 1) / fps) > 1 / fps:
        raise RuntimeError("Source/video duration differs by more than one frame")
    tail = _video_tail(
        parameters,
        picture,
        cache,
        source_start,
        source_duration,
        Fraction(end - start, 1) / fps,
    )
    return picture, source_start, source_duration, tail


def _base_parameters(operation, refs, registry):
    if operation["kind"] == "trim":
        _video_parameters(operation, refs, registry)
    elif operation["kind"] != "generated-clip":
        raise RuntimeError(
            f"Unsupported ProofPlan video operation: {operation['kind']}"
        )


def _camera_groups(execution, registry):
    if not any(
        op["kind"] == "camera-transform" for op in execution["videoGraph"]["operations"]
    ):
        return {}
    from .camera import camera_groups

    return camera_groups(execution, registry)


def _camera_piece_key(segment):
    return segment[0], segment[1], segment[2], segment[3]


def _bind_camera_picture(
    operations, operation, picture, source_start, execution, cache, fps, bindings
):
    if not operations:
        return
    if bindings is None:
        raise RuntimeError("camera execution requires its source staging context")
    from .camera import bind_camera_source

    path, stream = picture
    observed = cache[str(path.resolve())]
    metadata = next(item for item in observed["streams"] if item["index"] == stream)
    clock = _verify_picture_clock(path, stream, cache, fps)
    region = operation["outputRange"]
    _require_camera_source_extent(operation, source_start, fps, clock)
    binding = bind_camera_source(
        operations,
        metadata=metadata,
        output=execution["output"],
        source_sha256=observed["sha256"],
        first_frame=region["startFrame"],
        end_frame=region["endFrameExclusive"],
    )
    bindings[
        (region["startFrame"], region["endFrameExclusive"], picture, source_start)
    ] = binding


def _require_camera_source_extent(operation, source_start, fps, clock):
    region = operation["outputRange"]
    source = operation["parameters"]["sourceRange"]
    duration = _seconds(source["endTicks"] - source["startTicks"], source["timebase"])
    frames = duration * fps
    expected = region["endFrameExclusive"] - region["startFrame"]
    if (
        frames != expected
        or (source_start * fps).denominator != 1
        or (source_start + duration) * fps > clock["packetCount"]
    ):
        raise RuntimeError(
            "Camera requires exact original frames without retiming or padding"
        )


def _segments(
    execution,
    node_by_range,
    audio_trims,
    fps,
    rate,
    nodes,
    generated,
    *,
    camera_bindings=None,
):
    operations = [
        item
        for item in execution["videoGraph"]["operations"]
        if not _is_auxiliary_picture(item)
    ]
    registry = default_proof_capability_registry()
    refs = {item["implementationId"]: item for item in execution["implementationRefs"]}
    camera = _camera_groups(execution, registry)
    audio_ranges = _audio_frame_ranges(node_by_range, fps, rate)
    cursor, segments, cache, used_audio = 0, [], {}, set()
    for operation in operations:
        _base_parameters(operation, refs, registry)
        start, end = _bounds(
            operation["outputRange"], "startFrame", "endFrameExclusive"
        )
        if start != cursor:
            raise RuntimeError(
                "Base picture intervals must completely cover a sequential output"
            )
        cursor = end
        picture, source_start, source_duration, tail = _picture_source(
            operation, generated, execution, cache, fps
        )
        _bind_camera_picture(
            camera.get(operation["operationId"]),
            operation,
            picture,
            source_start,
            execution,
            cache,
            fps,
            camera_bindings,
        )
        for astart, aend, node in audio_ranges:
            if max(astart, start) >= min(aend, end):
                continue
            used_audio.add(node["nodeId"])
            bounds = _bounds(node["outputRange"], "startSample", "endSampleExclusive")
            audio, fades = _segment_audio(
                node, audio_trims, execution, cache, bounds, rate, fps
            )
            segments.append(
                (
                    start,
                    end,
                    picture,
                    source_start,
                    source_duration,
                    node,
                    audio,
                    fades,
                    audio_trims.get(node["nodeId"], {})
                    .get("parameters", {})
                    .get("dialogueTreatmentPolicy"),
                    tail,
                    _dialogue_noise_policy(node, audio_trims),
                )
            )
    _validate_consumed(cursor, used_audio, nodes, audio_trims)
    if audio_ranges[-1][1] != cursor:
        raise RuntimeError("Audio graph coverage differs from complete picture")
    return cursor, segments


def _is_auxiliary_picture(operation):
    from .proof_generated import is_overlay

    return operation["kind"] == "camera-transform" or is_overlay(operation)


def _generated_inputs(execution, spec, fps, validator):
    from avo.timeline.artcraft_stills import is_generated_still

    from . import proof_generated

    registry = default_proof_capability_registry()
    refs = {item["implementationId"]: item for item in execution["implementationRefs"]}
    generated, checked_assets = {}, {}
    observations = proof_pixel_observations()
    if observations is None:
        observations = {}
    for operation in execution["videoGraph"]["operations"]:
        if operation["kind"] != "generated-clip" and not proof_generated.is_overlay(
            operation
        ):
            continue
        if operation["operationId"] in generated:
            raise RuntimeError("Duplicate generated operation identity")
        proof_generated.parameters(operation, refs, registry)
        if is_generated_still(operation):
            generated[operation["operationId"]] = (
                proof_generated.inspect_generated_still(
                    operation, execution["canonicalInputLock"], spec
                )
            )
            continue
        asset = proof_generated.verify_cached(
            operation,
            execution["canonicalInputLock"],
            validator,
            _validate_ancestry,
            checked_assets,
        )
        generated[operation["operationId"]] = proof_generated.inspect(
            asset, spec, fps, observations=observations
        )
    proof_generated.validate_layers(list(generated.values()))
    return generated


def _validate_events(execution, generated=None):
    from .proof_audio_bridge import validate_audio_events
    from .proof_rendered_events import bound_visual_event

    audio_events = validate_audio_events(execution)
    visual = {
        "main-scene",
        "overlay-video",
        "overlay-image",
        "authored-graphic",
        "caption",
    }
    ranges = [item["outputRange"] for item in execution["videoGraph"]["operations"]]
    for event in execution["events"]:
        if event.get("eventId") in audio_events:
            continue
        region = event.get("visibleRange")
        if (
            event.get("role") not in visual
            or (region not in ranges and not bound_visual_event(event, generated))
            or event.get("audio")
        ):
            raise RuntimeError(
                "ProofPlan timed event requires an implemented event renderer"
            )
        start, end = _bounds(region, "startFrame", "endFrameExclusive")
        if not start <= event.get("programFrame", -1) < end:
            raise RuntimeError(
                "ProofPlan timed event lies outside its frozen visual range"
            )


def _revalidate_inputs(execution, generated, validator):
    with fingerprint_stage(reuse_current=in_proof_validation_batch()):
        _revalidate_fresh_inputs(execution, generated, validator)


def _revalidate_fresh_inputs(execution, generated, validator):
    from avo.timeline.artcraft_stills import is_generated_still

    from . import proof_generated

    observed_sources = {}
    audio_nodes = {
        node["nodeId"]: node for node in execution["audioGraph"].get("nodes", [])
    }
    for operation in (
        execution["videoGraph"]["operations"] + execution["audioGraph"]["operations"]
    ):
        parameters = operation.get("parameters", {})
        if parameters.get("generatedAudioRef") is not None:
            _proof_source_identity(
                parameters,
                execution["canonicalInputLock"],
                audio_nodes.get(parameters.get("nodeId")),
            )
        if "source" in parameters:
            source = parameters["source"]
            path = Path(source["locator"]).resolve()
            if path not in observed_sources:
                fresh = file_fingerprint(path)
                _observed_source_fingerprint(path, observe=lambda _, value=fresh: value)
                observed_sources[path] = fresh["sha256"]
            if observed_sources[path] != source["sha256"]:
                raise RuntimeError(
                    f"ProofPlan source changed during render: {source['locator']}"
                )
    checked_assets = {}
    for asset in generated.values():
        if is_generated_still(asset["operation"]):
            proof_generated.inspect_generated_still(
                asset["operation"], execution["canonicalInputLock"], execution["output"]
            )
            continue
        proof_generated.verify_cached(
            asset["operation"],
            execution["canonicalInputLock"],
            validator,
            _validate_ancestry,
            checked_assets,
        )


def _dialogue_noise_filter(policy, node):
    if policy is None:
        return f",pan=stereo|c0=c{node['channelMap'][0]}|c1=c{node['channelMap'][1]}"
    channel = policy["channelIndex"]
    denoise = afftdn_filter(policy["strengthPercent"])
    chain = f",pan=mono|c0=c{channel}"
    if denoise:
        # afftdn retains two 12.5 ms windows. Feed its tail, then remove
        # exactly that 25 ms buffering delay without shifting raw words.
        chain += f",apad=pad_len=1200,{denoise},atrim=start_sample=1200,asetpts=N/SR/TB"
    return chain + ",pan=stereo|c0=c0|c1=c0"


def _noise_policy_records(graph):
    return [
        {
            "sourceId": operation["parameters"]["sourceId"],
            "nodeId": operation["parameters"]["nodeId"],
            "policy": operation["parameters"]["dialogueNoiseReductionPolicy"],
            "filter": afftdn_filter(
                operation["parameters"]["dialogueNoiseReductionPolicy"][
                    "strengthPercent"
                ]
            ),
            "latencyCompensationSamples": 1200
            if operation["parameters"]["dialogueNoiseReductionPolicy"][
                "strengthPercent"
            ]
            else 0,
        }
        for operation in graph["operations"]
        if operation["kind"] == "trim"
        and "dialogueNoiseReductionPolicy" in operation["parameters"]
    ]


def _source_audio_read(node, path, stream, preserve):
    start = node["sourceRange"]["startSample"]
    end = node["sourceRange"]["endSampleExclusive"]
    if preserve:
        # ponytail: decode imported audio from origin for exact samples; use a
        # fingerprint-bound seek index if long-source throughput needs it.
        return (
            [*local_source_arguments(path), "-i", str(path)],
            f"[1:{stream}]atrim=start_sample={start}:end_sample={end},asetpts=PTS-STARTPTS",
        )
    return [
        *local_source_arguments(path),
        "-ss",
        str(start / node["sourceSampleRate"]),
        "-i",
        str(path),
    ], f"[1:{stream}]atrim=end_sample={end - start},asetpts=PTS-STARTPTS"


def _piece_stop(left, right, fps, preserve):
    return [] if preserve else ["-t", str(float(Fraction(right - left, 1) / fps))]


def _piece_video_filter(segment, left, right, spec, fps, camera):
    start, _, picture, _, source_duration, *rest = segment
    tail = rest[-2]
    pad_seconds = tail["padSeconds"] if tail else float(1 / fps)
    prefix = f"[0:{picture[1]}]trim=duration={float(source_duration)},setpts=PTS-STARTPTS,fps={fps.numerator}/{fps.denominator},tpad=stop_mode=clone:stop_duration={pad_seconds},trim=start_frame={left - start}:end_frame={right - start},setpts=PTS-STARTPTS,"
    if camera:
        from .camera import camera_filter

        chain = camera_filter(
            camera["operations"],
            metadata=camera["metadata"],
            output=camera["output"],
            source_sha256=camera["sourceSha256"],
            first_frame=left,
            end_frame=right,
        )
    else:
        pixel_format = spec.get("pixelFormat") or (
            "bgra" if spec.get("conformance") is True else "yuv420p"
        )
        chain = f"scale={spec['width']}:{spec['height']}:force_original_aspect_ratio=decrease,pad={spec['width']}:{spec['height']}:(ow-iw)/2:(oh-ih)/2,setsar=1,format={pixel_format}"
    return prefix + chain + "[v]"


def _render_piece(
    segment, left, right, spec, fps, rate, piece, *, preserve_audio=False, camera=None
):
    (
        _start,
        _end,
        picture,
        source_start,
        _source_duration,
        node,
        audio,
        fades,
        treatment_policy,
        _tail,
        noise_policy,
    ) = segment
    path, _stream = picture
    picture_options = []
    if camera:
        from .camera import camera_input_arguments

        picture_options = camera_input_arguments(_stream)
    arguments = [
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        *local_source_arguments(path),
        *picture_options,
        "-ss",
        str(float(source_start)),
        "-i",
        str(path),
    ]
    vfilter = _piece_video_filter(segment, left, right, spec, fps, camera)
    target_start = round(Fraction(left, 1) / fps * rate)
    target_end = round(Fraction(right, 1) / fps * rate)
    length = target_end - target_start
    if audio:
        apath, astream = audio
        full_length = (
            node["outputRange"]["endSampleExclusive"]
            - node["outputRange"]["startSample"]
        )
        offset = target_start - node["outputRange"]["startSample"]
        source_arguments, afilter = _source_audio_read(
            node, apath, astream, preserve_audio
        )
        arguments += source_arguments
        if node["sourceSampleRate"] != rate:
            afilter += f",aresample={rate}"
        afilter += _dialogue_noise_filter(noise_policy, node)
        if treatment_policy is not None:
            afilter += "," + dialogue_treatment_filter(treatment_policy)
        afilter += f",apad,atrim=end_sample={full_length}"
        if fades[0]:
            afilter += f",afade=t=in:ss=0:ns={fades[0]}"
        if fades[1]:
            afilter += f",afade=t=out:ss={full_length - fades[1]}:ns={fades[1]}"
        afilter += f",atrim=start_sample={offset}:end_sample={offset + length},asetpts=PTS-STARTPTS[a]"
    else:
        afilter = f"anullsrc=r={rate}:cl=stereo,atrim=end_sample={length}[a]"
    _run(
        arguments
        + [
            "-filter_complex",
            vfilter + ";" + afilter,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s32le",
            "-ar",
            str(rate),
            *_piece_stop(left, right, fps, preserve_audio),
            str(piece),
        ]
    )


def _encode_arguments(spec, fps, count):
    arguments = [
        "-c:v",
        spec["videoCodec"],
        "-c:a",
        spec["audioCodec"],
        "-ar",
        str(spec["audioSampleRate"]),
        "-r",
        f"{fps.numerator}/{fps.denominator}",
        "-frames:v",
        str(count),
    ]
    if spec.get("conformance") is True:
        return arguments + [
            "-pix_fmt",
            spec.get("pixelFormat", "bgra"),
            "-f",
            "matroska",
        ]
    if spec["videoCodec"] == "h264_nvenc":
        arguments += [
            "-preset",
            "p5",
            "-tune",
            "hq",
            "-rc",
            "vbr",
            "-cq",
            "19",
            "-b:v",
            "12M",
            "-maxrate",
            "18M",
            "-bufsize",
            "36M",
            "-profile:v",
            "high",
        ]
    mastering = spec.get("audioMastering", {})
    if "perceptualNoiseSubstitution" in mastering:
        arguments += ["-aac_pns", str(int(mastering["perceptualNoiseSubstitution"]))]
    # MP4's default millisecond movie clock can truncate an AAC tail at a frame edge.
    return arguments + [
        "-color_range",
        "tv",
        "-colorspace",
        "bt709",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-b:a",
        PROOF_AUDIO_BITRATE,
        "-movie_timescale",
        str(spec["audioSampleRate"]),
        "-movflags",
        "+faststart",
    ]


def _final_arguments(
    picture_arguments, candidate, overlays, spec, fps, wstart, wend, mixed_audio=None
):
    from . import proof_generated

    extra, filters, metadata = proof_generated.overlay_filters(
        overlays,
        fps,
        wstart,
        wend,
        conformance=spec.get("conformance") is True,
        **(
            {
                "pixel_format": spec["pixelFormat"],
                "canvas": (spec["width"], spec["height"]),
            }
            if "pixelFormat" in spec
            else {}
        ),
    )
    timebase = f"{fps.denominator}/{fps.numerator}"
    working_format = "gbrp16le" if "pixelFormat" in spec else "rgba"
    display = ",setsar=1" if "pixelFormat" in spec else ""
    video = f"[0:v:0]settb=expr={timebase},setpts=N,format={working_format}{display}[picture]"
    audio_index = 1 + len(extra) // 2 if mixed_audio is not None else 0
    audio_filter = ""
    if "audioMastering" in spec:
        if mixed_audio is None:
            raise RuntimeError("Proof audio mastering needs the same-proof PCM mix")
        audio_filter = _mastering_filter(spec["audioMastering"])
    audio = f"[{audio_index}:a:0]{audio_filter}asetpts=N/SR/TB[a]"
    encode_arguments = _encode_arguments(spec, fps, wend - wstart)
    # A frame-count output stop can discard a final PCM packet, including when
    # a stateful dialogue filter changes packet boundaries. Let finite audio end.
    stop = encode_arguments.index("-frames:v")
    del encode_arguments[stop : stop + 2]
    filters.append(f"[v]trim=end_frame={wend - wstart}[bounded-picture]")
    video_map = "[bounded-picture]"
    return (
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            *picture_arguments,
            *extra,
            *(["-i", str(mixed_audio)] if mixed_audio is not None else []),
            "-filter_complex",
            ";".join([video, *filters, audio]),
            "-map",
            video_map,
            "-map",
            "[a]",
            *encode_arguments,
            str(candidate),
        ],
        metadata,
    )


def _check_encoded(candidate, fps, count):
    media = json.loads(
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-count_frames",
                "-show_streams",
                "-of",
                "json",
                str(candidate),
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    stream = next(item for item in media["streams"] if item["codec_type"] == "video")
    actual = int(stream.get("nb_read_frames") or stream.get("nb_frames") or 0)
    if actual != count or Fraction(stream["r_frame_rate"]) != fps:
        raise RuntimeError("Encoded proof violates its exact frame contract")
    return media


def _render_final(
    listing, candidate, overlays, spec, fps, wstart, wend, mixed_audio=None
):
    arguments, metadata = _final_arguments(
        ["-f", "concat", "-safe", "1", "-i", str(listing)],
        candidate,
        overlays,
        spec,
        fps,
        wstart,
        wend,
        mixed_audio,
    )
    _run(arguments)
    return _check_encoded(candidate, fps, wend - wstart), metadata


def _render_media(
    output,
    segments,
    spec,
    fps,
    rate,
    wstart,
    wend,
    overlays,
    verify_inputs,
    audio_mix=None,
    preserve_audio=False,
    camera_bindings=None,
):
    if output.exists():
        raise RuntimeError(f"Refusing to replace existing proof: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Originals retain the enclosing byte guard; disposable segments stay private.
    verification_context = copy_context()
    with (
        fingerprint_stage(),
        tempfile.TemporaryDirectory(prefix="proof-plan-", dir=output.parent) as folder,
    ):
        directory = Path(folder)
        pieces = []
        for segment in segments:
            start, end, _, _, _, node, *_ = segment
            astart = round(Fraction(node["outputRange"]["startSample"], rate) * fps)
            aend = round(
                Fraction(node["outputRange"]["endSampleExclusive"], rate) * fps
            )
            left, right = max(start, wstart, astart), min(end, wend, aend)
            if left >= right:
                continue
            piece = directory / f"{len(pieces):06d}.mkv"
            _render_piece(
                segment,
                left,
                right,
                spec,
                fps,
                rate,
                piece,
                preserve_audio=preserve_audio,
                **(
                    {"camera": camera_bindings[_camera_piece_key(segment)]}
                    if camera_bindings and _camera_piece_key(segment) in camera_bindings
                    else {}
                ),
            )
            pieces.append(piece)
        listing = directory / "concat.txt"
        listing.write_text(
            "".join(f"file '{piece.name}'\n" for piece in pieces), encoding="utf-8"
        )
        candidate = directory / (
            "candidate.mkv" if spec.get("conformance") is True else "candidate.mp4"
        )
        mixed_audio = None
        if audio_mix is not None:
            from .proof_audio_bridge import render_mix

            mixed_audio = render_mix(
                listing,
                directory,
                audio_mix,
                start_sample=round(Fraction(wstart, 1) / fps * rate),
                end_sample=round(Fraction(wend, 1) / fps * rate),
            )
        media, metadata = _render_final(
            listing, candidate, overlays, spec, fps, wstart, wend, mixed_audio
        )
        if in_proof_validation_batch():
            verification_context.run(verify_inputs)
        else:
            verify_inputs()
        candidate.replace(output)
    return media, metadata


def _proof_window(execution, cursor, encodes, fps, rate):
    total_samples = round(Fraction(cursor, 1) / fps * rate)
    if len(encodes) != 1 or encodes[0]["range"] != {
        "startSample": 0,
        "endSampleExclusive": total_samples,
    }:
        raise RuntimeError("One encode must cover the complete audio graph")
    window = execution["window"]
    wstart, wend = (
        (0, cursor)
        if window is None
        else _bounds(window, "startFrame", "endFrameExclusive")
    )
    if wend > cursor:
        raise RuntimeError("Microproof window exceeds ProofPlan output")
    return wstart, wend


def _proof_overlays(generated, cursor):
    from .proof_generated import is_overlay

    overlays = [asset for asset in generated.values() if is_overlay(asset["operation"])]
    if any(
        asset["operation"]["outputRange"]["endFrameExclusive"] > cursor
        for asset in overlays
    ):
        raise RuntimeError("Overlay exceeds complete program picture")
    return overlays


def execute_ffmpeg_proof(
    execution: dict[str, Any],
    output: Path,
    *,
    generated_asset_validator=None,
) -> dict[str, Any]:
    from .camera_provenance import camera_render_provenance

    camera = camera_render_provenance(execution)
    with fingerprint_stage(reuse_current=in_proof_validation_batch()):
        rendered = _execute_ffmpeg_proof(
            execution, output, generated_asset_validator=generated_asset_validator
        )
    if camera is not None:
        if camera != camera_render_provenance(execution):
            raise RuntimeError(
                "Camera runtime, implementation or recipe changed during render"
            )
        rendered = {
            **rendered,
            "producer": {**(rendered.get("producer") or {}), "camera": camera},
        }
    return rendered


def _import_audio_kinds(execution):
    if any(
        op["kind"] == "source-layout" for op in execution["videoGraph"]["operations"]
    ):
        return {"trim", "resample", "gain", "mix", "encode"}
    return {"trim", "resample", "encode"}


def _require_import_audio(execution):
    if (
        execution.get("sourceAssemblyPolicy") != "preserve-import"
        or execution.get("checkpoint") != "cut-proof"
    ):
        return
    for operation in execution["audioGraph"]["operations"]:
        parameters = operation.get("parameters", {})
        if operation["kind"] not in _import_audio_kinds(execution) or any(
            parameters.get(key)
            for key in (
                "fadeInSamples",
                "fadeOutSamples",
                "dialogueNoiseReductionPolicy",
                "dialogueTreatmentPolicy",
            )
        ):
            raise RuntimeError(
                "Imported source-only audio treatment contradicts canonical preservation"
            )


def _require_output_container(spec, output):
    if spec.get("conformance") is True and output.suffix != ".mkv":
        raise RuntimeError("Lossless conformance output requires .mkv")


def _camera_binding_arguments(execution):
    if any(
        op["kind"] == "camera-transform" for op in execution["videoGraph"]["operations"]
    ):
        return {"camera_bindings": {}}
    return {}


def _execute_ffmpeg_proof(
    execution: dict[str, Any], output: Path, *, generated_asset_validator=None
) -> dict[str, Any]:
    """Render the frozen graph; code-drawn reuse requires injected freshness checks."""
    from . import proof_generated

    _require_import_audio(execution)
    output = Path(output)
    spec, fps, rate = _output_settings(execution)
    _require_output_container(spec, output)
    if any(
        op["kind"] == "source-layout" for op in execution["videoGraph"]["operations"]
    ):
        from .proof_placed import execute_placed_proof

        return execute_placed_proof(
            execution,
            output,
            spec,
            fps,
            rate,
            generated_asset_validator=generated_asset_validator,
        )
    from .proof_audio_bridge import prepare_mix

    source_cache = {}
    lead_execution, audio_mix = prepare_mix(
        execution,
        lambda node, parameters: _source(
            parameters, execution["canonicalInputLock"], source_cache, audio_node=node
        ),
    )
    nodes = lead_execution["audioGraph"]["nodes"]
    node_by_range = _audio_nodes(nodes, rate)
    _validate_resampling(lead_execution["audioGraph"], nodes, rate)
    audio_trims, encodes = _audio_operations(lead_execution["audioGraph"])
    generated = _generated_inputs(execution, spec, fps, generated_asset_validator)
    _validate_events(execution, generated)
    camera_kwargs = _camera_binding_arguments(execution)
    cursor, segments = _segments(
        execution,
        node_by_range,
        audio_trims,
        fps,
        rate,
        nodes,
        generated,
        **camera_kwargs,
    )
    wstart, wend = _proof_window(execution, cursor, encodes, fps, rate)
    overlays = _proof_overlays(generated, cursor)
    media, overlay_metadata = _render_media(
        output,
        segments,
        spec,
        fps,
        rate,
        wstart,
        wend,
        overlays,
        lambda: _revalidate_inputs(execution, generated, generated_asset_validator),
        audio_mix,
        preserve_audio=execution.get("sourceAssemblyPolicy") == "preserve-import",
        **camera_kwargs,
    )
    return {
        "status": "pass",
        "output": file_fingerprint(output),
        "path": str(output),
        "audioEncodeCount": 1,
        "audioMix": audio_mix.get("result") if audio_mix else None,
        "producer": {"name": "avo.ffmpeg-proof-plan", "version": "1"},
        "media": media,
        "sourceVideoTailPolicies": [
            segment[-2] for segment in segments if segment[-2] is not None
        ],
        "sourceDialogueNoisePolicies": _noise_policy_records(execution["audioGraph"]),
        "sourceDialogueTreatmentPolicies": [
            {
                "nodeId": operation["parameters"]["nodeId"],
                "policy": operation["parameters"]["dialogueTreatmentPolicy"],
                "filter": dialogue_treatment_filter(
                    operation["parameters"]["dialogueTreatmentPolicy"]
                ),
            }
            for operation in execution["audioGraph"]["operations"]
            if operation["kind"] == "trim"
            and "dialogueTreatmentPolicy" in operation["parameters"]
        ],
        "generatedOperations": [
            proof_generated.operation_metadata(asset["operation"])
            for asset in generated.values()
        ],
        "overlayOperations": overlay_metadata,
    }
