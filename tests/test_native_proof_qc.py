"""Later native proofs use the same current-source QC authority as native cuts."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from avo.adapters.qc import cut_proof
from avo.timeline import approval_service
from avo.timeline.projection import ProjectionError


@pytest.fixture
def native_qc(monkeypatch):
    calls = []
    heads = []
    workspace = SimpleNamespace()
    dependencies = {"proof-plan": "a" * 64, "microproof-gate": "b" * 64}

    def verify(actual_workspace, materialization, candidate):
        assert actual_workspace is workspace
        calls.append((materialization, candidate))
        return dependencies

    def cut_only(*_args):
        pytest.fail("a later native proof entered the strict initial-cut verifier")

    monkeypatch.setattr(
        approval_service, "require_native_proof_materialization", verify
    )
    monkeypatch.setattr(
        approval_service, "require_native_cut_materialization", cut_only
    )
    monkeypatch.setattr(
        cut_proof, "_require_current_cut_heads", lambda *args: heads.append(args)
    )
    return SimpleNamespace(
        workspace=workspace, dependencies=dependencies, calls=calls, heads=heads
    )


@pytest.mark.parametrize("checkpoint", ["motion-proof", "pre-master", "deliver"])
def test_later_native_qc_uses_generic_current_source_and_microproof_authority(
    native_qc,
    checkpoint,
):
    case = native_qc
    record = {"kind": "proof-plan", "checkpoint": checkpoint}
    candidate = Path("exact-native-candidate.mkv")
    cut_proof._require_cut_lineage(
        case.workspace, record, candidate, dict(case.dependencies)
    )
    assert case.calls == [(record, candidate)]
    assert case.heads == [(case.workspace, candidate, case.dependencies)]


def test_later_native_qc_rejects_mismatched_frozen_dependencies(native_qc):
    case = native_qc
    with pytest.raises(ProjectionError, match="dependenc"):
        cut_proof._require_cut_lineage(
            case.workspace,
            {"kind": "proof-plan", "checkpoint": "pre-master"},
            Path("exact-native-candidate.mkv"),
            {**case.dependencies, "microproof-gate": "0" * 64},
        )
    assert not case.heads


def test_later_native_qc_cannot_skip_current_source_or_microproof_failure(
    native_qc,
    monkeypatch,
):
    case = native_qc

    def reject(*_args):
        raise ValueError("current original source or microproof gate is stale")

    monkeypatch.setattr(
        approval_service, "require_native_proof_materialization", reject
    )
    with pytest.raises(ValueError, match="source|microproof"):
        cut_proof._require_cut_lineage(
            case.workspace,
            {"kind": "proof-plan", "checkpoint": "deliver"},
            Path("exact-native-candidate.mkv"),
            dict(case.dependencies),
        )
    assert not case.heads


def test_native_source_registry_recovers_frozen_originals_and_exact_alias(tmp_path):
    from avo.timeline.contracts import file_fingerprint
    from avo.timeline.proof_inputs import review_proof_media_inputs

    clip = tmp_path / "external-camera.mp4"
    clip.write_bytes(b"original")
    digest = file_fingerprint(clip)["sha256"]
    descriptor = {
        "locator": str(clip),
        "sha256": digest,
        "mediaClass": "source",
        "ancestry": [],
    }
    snapshots = {"cmap": {"sources": []}, "tracks": {}}
    workspace = SimpleNamespace(
        raw_dir=tmp_path,
        timeline_dir=tmp_path / "edit/timeline",
        require_active=lambda name: {"headRevisionId": name},
        store=lambda name: SimpleNamespace(
            revision=lambda _: {"snapshot": snapshots[name]},
            load_index=lambda: {"headRevisionId": name},
        ),
    )
    plan = {
        "checkpoint": "motion-proof",
        "canonicalInputLock": {
            "source:camera": digest,
            "source:old-camera-alias": digest,
            "source:derived": "f" * 64,
        },
        "videoGraph": {
            "operations": [
                {
                    "kind": "trim",
                    "parameters": {"sourceId": "camera", "source": descriptor},
                },
                {
                    "kind": "trim",
                    "parameters": {
                        "sourceId": "derived",
                        "source": {
                            **descriptor,
                            "sha256": "f" * 64,
                            "mediaClass": "preview",
                        },
                    },
                },
            ]
        },
    }
    original = {"path": clip, "mediaClass": "source", "ancestry": []}
    assert review_proof_media_inputs(workspace, plan) == {
        "camera": original,
        "old-camera-alias": original,
    }


def test_frozen_assembly_reopens_only_declared_locked_originals(tmp_path, monkeypatch):
    from avo.timeline import proof_inputs
    from avo.timeline.contracts import file_fingerprint

    monkeypatch.setattr(
        "avo.timeline.materialize.canonical_proof_media_inputs", lambda *_: {}
    )
    clip = tmp_path / "insert.mp4"
    clip.write_bytes(b"source")
    fingerprint = file_fingerprint(clip)
    sources = {"insert": fingerprint}
    operation = {
        "kind": "custom-assembly",
        "inputs": ["insert"],
        "parameters": {"sources": sources},
    }
    plan = {
        "checkpoint": "pre-master",
        "canonicalInputLock": {"source:insert": fingerprint["sha256"]},
        "videoGraph": {"operations": [operation]},
        "lineagePolicy": {"prohibitedMediaClasses": ["preview"]},
    }
    workspace = SimpleNamespace(raw_dir=tmp_path)
    assert proof_inputs.review_proof_media_inputs(workspace, plan) == {
        "insert": {"path": clip, "mediaClass": "source", "ancestry": []}
    }
    for change in (
        {"sha256": "a" * 64},
        {"locator": str(tmp_path / "preview" / clip.name)},
        {"mediaClass": "preview"},
        {"ancestry": ["preview"]},
        {"sizeBytes": 0},
    ):
        sources["insert"] = {**fingerprint, **change}
        with pytest.raises(ValueError, match="insert"):
            proof_inputs.review_proof_media_inputs(workspace, plan)
    sources["insert"] = fingerprint
    operation["inputs"] = []
    assert not proof_inputs.review_proof_media_inputs(workspace, plan)


def test_native_program_joins_check_speech_on_the_rendered_audio_clock():
    def node(name, start, end, kind="source", *, unselected=False):
        return {
            "nodeId": name,
            "kind": kind,
            "outputRange": {
                "startSample": start * 48000,
                "endSampleExclusive": end * 48000,
            },
            "sourceSampleRate": 48000,
            "sourceRange": {
                "startSample": (start + 100 * unselected) * 48000,
                "endSampleExclusive": (end + 100 * unselected) * 48000,
            },
        }

    lead = [
        node("announcer", 0, 12),
        node("narrator-1", 12, 30),
        node("narrator-2", 30, 50),
        node("game-trailer", 50, 60),
        node("narrator-3", 60, 70),
        node("narrator-4", 70, 80),
        node("narrator-camera-insert", 80, 82, unselected=True),
        node("narrator-5", 82, 90),
        node("game-ambience", 67, 78, kind="ambience"),
    ]
    plan = {
        "audioGraph": {
            "sampleRate": 48000,
            "nodes": lead,
            "operations": [
                {
                    "kind": "trim",
                    "parameters": {
                        "nodeId": item["nodeId"],
                        "sourceId": (
                            "camera"
                            if item["nodeId"].startswith("narrator")
                            else item["nodeId"]
                        ),
                    },
                }
                for item in lead
            ],
        }
    }
    windows = cut_proof._native_speech_join_windows(plan, {"camera": [(12, 90)]})
    assert [window["start"] for window in windows] == [29.75, 69.75]


@pytest.mark.parametrize("placed", [False, True])
def test_native_qc_keeps_visual_cues_out_of_transcript_windows(
    native_qc, tmp_path, monkeypatch, placed
):
    from avo.adapters.qc.registry import CheckpointQcRegistry
    from avo.timeline.proof_plan import ProofPlanCompiler
    from tests.integration.test_otio_placed_render_runtime import _audio_placement
    from tests.test_timeline_import_layout import placed_snapshot

    case = native_qc
    snapshot = placed_snapshot()
    layout = snapshot["layout"]
    for name in ("dialogue", "ambience"):
        layout["tracks"].append(
            {"trackId": name, "kind": "audio", "enabled": True, "muted": False}
        )
    audio = [
        _audio_placement("left", "dialogue", "camera", 0, 24),
        _audio_placement("bed", "ambience", "music", 12, 36),
        _audio_placement("right", "dialogue", "camera", 24, 48),
    ]
    layout["placements"].extend(audio)
    if not placed:
        snapshot = {"segments": [audio[0], audio[2]]}
        audio = [audio[0], audio[2]]
    nodes, trims = [], []
    for item in audio:
        start = item["start"]["ticks"] * 2000
        nodes.append(
            {
                "nodeId": item["placementId"],
                "kind": "source",
                "sourceSampleRate": 48000,
                "sourceRange": {"startSample": 0, "endSampleExclusive": 48000},
                "outputRange": {
                    "startSample": start,
                    "endSampleExclusive": start + 48000,
                },
            }
        )
        trims.append(
            {
                "kind": "trim",
                "parameters": {
                    "nodeId": item["placementId"],
                    "sourceId": item["sourceId"],
                    "source": {"streamIndex": 0},
                },
            }
        )
    plan = {
        "output": {"frameRate": {"num": 24, "den": 1}},
        "audioGraph": {"sampleRate": 48000, "nodes": nodes, "operations": trims},
        "videoGraph": {"operations": []},
        "validationPlan": {"microproof": [{"startFrame": 0, "endFrameExclusive": 6}]},
    }
    snapshots = {
        "cmap": snapshot,
        "bmap": {
            "cues": [
                {
                    "cueId": "title",
                    "start": {"ticks": 36, "timebase": {"num": 1, "den": 24}},
                    "end": {"ticks": 42, "timebase": {"num": 1, "den": 24}},
                }
            ]
        },
    }
    case.workspace.timeline_dir = tmp_path / "timeline"
    case.workspace.require_active = lambda name: {"headRevisionId": name}
    case.workspace.store = lambda name: SimpleNamespace(
        revision=lambda _: {"snapshot": snapshots[name]}
    )
    monkeypatch.setattr(ProofPlanCompiler, "load", lambda *_args: plan)
    monkeypatch.setattr(
        cut_proof.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            stdout='{"format":{"duration":"2"},"streams":[{"codec_type":"video"}]}'
        ),
    )
    monkeypatch.setattr(
        CheckpointQcRegistry, "_checkpoint_evidence", lambda *a, **kw: []
    )
    candidate = tmp_path / "candidate.mp4"
    candidate.write_bytes(b"candidate")
    result = CheckpointQcRegistry().check(
        candidate,
        checkpoint="motion-proof",
        workspace=case.workspace,
        dependencies=case.dependencies,
        materialization={
            "kind": "proof-plan",
            "checkpoint": "motion-proof",
            "proofPlanId": "p",
        },
    )
    assert result["status"] == "pass", result["findings"]
    assert result["requiredTranscriptionWindows"] == [
        {"start": 0.75, "end": 1.25, "reason": "join:left->right"}
    ]
    assert [window["reason"] for window in result["requiredWindows"]] == [
        "join:left->right",
        "microproof:1",
        "cue:title",
    ]


@pytest.fixture(scope="module")
def native_fidelity_media(tmp_path_factory):
    """Real FFmpeg media; canonical verification is an injected unit boundary."""
    import json
    import shutil

    from avo.adapters.media.proof_executor import execute_ffmpeg_proof
    from avo.timeline.contracts import content_hash, file_fingerprint
    from tests.integration.test_ffmpeg_proof_executor import _execution

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe required")
    root = tmp_path_factory.mktemp("native-fidelity")
    plan = _execution(root)
    candidate = root / "candidate.mp4"
    execute_ffmpeg_proof(plan, candidate)
    plan["output"]["path"] = str(candidate)
    plan.update(
        proofPlanId="proof-plan-" + "a" * 12,
        proofPlanHash="a" * 64,
        renderProfile="master",
    )
    body = {
        "kind": "proof-plan",
        "checkpoint": "pre-master",
        "proofPlanId": plan["proofPlanId"],
        "proofPlanHash": plan["proofPlanHash"],
        "preflightHash": "b" * 64,
        "microproofGateHash": "c" * 64,
        "output": file_fingerprint(candidate),
        "producer": {"name": "avo.ffmpeg-proof-plan", "version": "1"},
        "canonicalInputLock": plan["canonicalInputLock"],
        "renderProfile": "master",
    }
    record = {**body, "materializationHash": content_hash(body)}
    record_path = root / "materialization.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    return SimpleNamespace(
        root=root,
        plan=plan,
        candidate=candidate,
        record=record,
        record_path=record_path,
    )


@pytest.fixture
def native_fidelity(native_fidelity_media, monkeypatch):
    import copy

    from avo.adapters.qc import source_fidelity
    from avo.timeline.proof_plan import ProofPlanCompiler

    data = native_fidelity_media
    plan = copy.deepcopy(data.plan)
    workspace = SimpleNamespace(raw_dir=data.root, timeline_dir=data.root / "timeline")
    calls = []

    def verify(actual_workspace, materialization, candidate):
        calls.append((actual_workspace, materialization, candidate))
        return {"proof-plan": plan["proofPlanHash"]}

    monkeypatch.setattr(
        approval_service, "require_native_proof_materialization", verify
    )
    monkeypatch.setattr(ProofPlanCompiler, "load", lambda *_args: plan)
    return SimpleNamespace(
        data=data,
        plan=plan,
        workspace=workspace,
        calls=calls,
        source_fidelity=source_fidelity,
    )


def _native_fidelity(case, checkpoint="pre-master"):
    return case.source_fidelity.source_fidelity_evidence(
        checkpoint=checkpoint,
        candidate={
            "locator": str(case.data.candidate),
            "sha256": case.data.record["output"]["sha256"],
        },
        materialization=case.data.record,
        materialization_path=str(case.data.record_path),
        workspace=case.workspace,
    )


@pytest.mark.parametrize("checkpoint", ["pre-master", "deliver"])
def test_native_fidelity_uses_actual_sdr_media_and_frozen_native_contract(
    native_fidelity,
    checkpoint,
):
    case = native_fidelity
    result = _native_fidelity(case, checkpoint)
    assert result["status"] == "pass", result
    assert result["disposition"] == "pass"
    assert result["findings"] == []
    assert case.calls
    basis = result["details"]["nativeBasis"]
    assert basis["proofPlanHash"] == case.plan["proofPlanHash"]
    assert basis["materializationHash"] == case.data.record["materializationHash"]
    assert basis["microproofGateHash"] == case.data.record["microproofGateHash"]
    assert basis["frameCount"] == 60
    assert basis["scope"] == "8-bit-sdr-native"
    assert "deliveryFidelityPolicy" not in result["details"]
    assert "pictureLineage" not in result["details"]


def test_native_fidelity_accepts_metadata_from_supported_producer(
    native_fidelity, monkeypatch
):
    import json

    from avo.timeline.contracts import content_hash

    case = native_fidelity
    body = {
        key: value
        for key, value in case.data.record.items()
        if key != "materializationHash"
    }
    body["producer"] = {
        **body["producer"],
        "audioFinishRecipe": "a" * 64,
        "videoQuality": {"encoder": "libx264", "preset": "slow"},
    }
    record = {**body, "materializationHash": content_hash(body)}
    monkeypatch.setattr(case.data, "record", record)
    monkeypatch.setattr(
        case.data, "record_path", case.data.root / "render-metadata.json"
    )
    case.data.record_path.write_text(json.dumps(record), encoding="utf-8")

    result = _native_fidelity(case)
    assert result["status"] == "pass", result


def test_native_fidelity_checks_placed_graph_with_independent_audio(tmp_path):
    import shutil

    from avo.adapters.qc import source_fidelity
    from tests.integration.test_otio_placed_render_runtime import _execution

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe required")
    plan, _ = _execution(tmp_path)
    plan["checkpoint"] = "pre-master"
    workspace = SimpleNamespace(raw_dir=tmp_path, timeline_dir=tmp_path / "timeline")
    _spec, _fps, _rate, frames = source_fidelity._native_graph_contract(plan, workspace)
    assert frames == 96
    plan["audioGraph"]["operations"][-1]["range"]["endSampleExclusive"] -= 1
    with pytest.raises(RuntimeError, match="exact program"):
        source_fidelity._native_graph_contract(plan, workspace)


def test_native_fidelity_checks_supported_mixed_audio_graph(native_fidelity):
    from tests.integration.test_proof_audio_mix_executor import _with_music

    case = native_fidelity
    plan = _with_music(case.plan)
    _spec, _fps, _rate, frames = case.source_fidelity._native_graph_contract(
        plan, case.workspace
    )
    assert frames == 60


@pytest.mark.parametrize("mutation", ["codec", "mix", "graph"])
def test_native_fidelity_blocks_unsupported_frozen_contract_features(
    native_fidelity, mutation
):
    case = native_fidelity
    if mutation == "codec":
        case.plan["output"]["videoCodec"] = "hevc"
    elif mutation == "mix":
        case.plan["audioGraph"]["operations"].append({"kind": "mix"})
    else:
        case.plan["videoGraph"]["operations"][0]["kind"] = "reframe"
    result = _native_fidelity(case)
    assert result["status"] == "error"
    assert result["disposition"] == "blocked"
    assert "unsupported" in str(result["findings"]).lower()


def test_native_fidelity_requires_persisted_record_and_current_source_authority(
    native_fidelity,
    monkeypatch,
):
    case = native_fidelity

    def reject(*_args):
        raise ValueError("current generated input or original source is stale")

    monkeypatch.setattr(
        approval_service, "require_native_proof_materialization", reject
    )
    result = _native_fidelity(case)
    assert result["disposition"] == "blocked"
    assert "stale" in str(result["findings"])
    assert result["status"] == "error"


@pytest.mark.parametrize(
    "mutation",
    [
        "width",
        "fps",
        "frames",
        "codec",
        "audio-rate",
        "audio-channels",
        "audio-duration",
        "audio-layout",
        "duration",
        "pixel-depth",
        "hdr-output",
        "hdr-source",
    ],
)
def test_native_fidelity_rejects_incompatible_actual_streams(
    native_fidelity,
    monkeypatch,
    mutation,
):
    import copy

    case = native_fidelity
    probe = case.source_fidelity._native_probe

    def observe(path, *, count_frames=False, timeout=120):
        value = copy.deepcopy(probe(path, count_frames=count_frames, timeout=timeout))
        video = next(item for item in value["streams"] if item["codec_type"] == "video")
        if Path(path) != case.data.candidate:
            if mutation == "hdr-source":
                video["color_transfer"] = "smpte2084"
            return value
        audio = next(item for item in value["streams"] if item["codec_type"] == "audio")
        if mutation == "width":
            video["width"] += 2
        elif mutation == "fps":
            video["avg_frame_rate"] = "24/1"
        elif mutation == "frames":
            video["nb_read_frames"] = "61"
        elif mutation == "codec":
            video["codec_name"] = "hevc"
        elif mutation == "audio-rate":
            audio["sample_rate"] = "44100"
        elif mutation == "audio-channels":
            audio["channels"] = 6
        elif mutation == "audio-duration":
            audio["duration"] = "1"
        elif mutation == "audio-layout":
            audio["channel_layout"] = "downmix"
        elif mutation == "duration":
            value["format"]["duration"] = "10"
        elif mutation == "pixel-depth":
            video["pix_fmt"] = "yuv420p10le"
        elif mutation == "hdr-output":
            video["color_transfer"] = "arib-std-b67"
        return value

    monkeypatch.setattr(case.source_fidelity, "_native_probe", observe)
    result = _native_fidelity(case)
    assert result["status"] in {"error", "fail"}
    assert result["disposition"] in {"blocked", "fail"}
    assert result["findings"]


def test_native_fidelity_rejects_missing_persisted_materialization(native_fidelity):
    case = native_fidelity
    result = case.source_fidelity.source_fidelity_evidence(
        checkpoint="deliver",
        candidate={"locator": str(case.data.candidate)},
        materialization=case.data.record,
        workspace=case.workspace,
    )
    assert result["disposition"] == "blocked"
    assert "persisted" in str(result["findings"])


def test_resumable_native_gate_revalidates_the_current_request(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from avo.timeline import approval_service, materialize, proof_inputs
    from avo.timeline.proof_plan import ProofPlanCompiler

    workspace = SimpleNamespace(timeline_dir=tmp_path)
    gate = {
        "schemaVersion": "2.0.0",
        "proofPlanId": "test",
        "gateHash": "b" * 64,
    }
    monkeypatch.setattr(ProofPlanCompiler, "__init__", lambda *args: None)
    monkeypatch.setattr(
        ProofPlanCompiler,
        "require_preflight",
        lambda *args, **kw: {"reportHash": "a" * 64},
    )
    monkeypatch.setattr(proof_inputs, "review_proof_media_inputs", lambda *args: {})
    monkeypatch.setattr(materialize, "default_proof_readiness", lambda *args, **kw: {})
    monkeypatch.setattr(materialize, "_load_microproof_gate", lambda *args: gate)

    def verify(*args, **kwargs):
        assert kwargs.get("workspace") is workspace

    monkeypatch.setattr(materialize, "_require_current_microproof_gate", verify)
    approval_service._require_native_proof_gate(
        workspace,
        {"preflightHash": "a" * 64, "microproofGateHash": "b" * 64},
        {"proofPlanId": "test"},
    )
