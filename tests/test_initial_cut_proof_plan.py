from copy import deepcopy
from types import SimpleNamespace

import pytest

from avo.timeline.contracts import content_hash, file_fingerprint
from avo.timeline.initial_cut import initial_cut_proof_request
from avo.timeline.materialize import (
    ProofMaterializationError,
    canonical_proof_media_inputs,
)
from avo.timeline.proof_plan import ProofPlanCompiler, ProofPlanError
from avo.timeline.store import ArtifactStore, atomic_write_json


class Workspace(SimpleNamespace):
    def store(self, name):
        return self.stores[name]

    def require_active(self, name):
        index = self.store(name).load_index()
        if index["headRevisionId"] is None or index["activeState"] != "valid":
            raise RuntimeError(f"{name} has no valid active revision")
        return index


@pytest.mark.parametrize(
    "bound_field,bound_value",
    [
        (None, None),
        ("placementId", "base-clip"),
        ("trackId", "base-track"),
        ("sourceId", "base-source"),
        ("source", {"sha256": "a" * 64}),
    ],
)
def test_timestamp_conform_is_exclusive_to_supplemental_originals(
    bound_field, bound_value
):
    snapshot = {
        "sourceAssemblyPolicy": "preserve-import",
        "layoutMode": "placed",
        "layout": {
            "tracks": [{"trackId": "base-track"}],
            "placements": [{"placementId": "base-clip"}],
        },
        "sources": [{"sourceId": "base-source", "fingerprint": {"sha256": "a" * 64}}],
    }
    placement = {
        "placementId": "supplemental-clip",
        "trackId": "supplemental-track",
        "sourceId": "supplemental-original",
        "source": {"sha256": "b" * 64},
        "mediaKind": "video",
        "pictureSampling": "timestamp-cfr",
    }
    request = {
        "checkpoint": "pre-master",
        "output": {"frameRate": {"num": 60, "den": 1}},
        "videoGraph": {
            "operations": [
                {"kind": "source-layout", "parameters": {"placements": [placement]}}
            ]
        },
    }
    if bound_field is None:
        ProofPlanCompiler._require_supplemental_picture_clock(request, snapshot)
    else:
        placement[bound_field] = bound_value
        with pytest.raises(
            ProofPlanError, match="bound original cut placement or clock"
        ):
            ProofPlanCompiler._require_supplemental_picture_clock(request, snapshot)


def setup_cut(tmp_path):
    source = tmp_path / "camera.mkv"
    source.write_bytes(b"fingerprinted raw source")
    stores = {}
    for name in ProofPlanCompiler.CANONICAL_ARTIFACTS:
        store = ArtifactStore(tmp_path / "edit" / "timeline" / f"{name}.json")
        store.initialize(
            artifact_type=name,
            artifact_id=f"video:{name}",
            video_id="video",
            provider="bishop",
            timeline_domain="raw-source"
            if name in {"cmap", "sync-map"}
            else "cmap-output",
        )
        if name in {"cmap", "sync-map"}:
            store.append_revision(
                snapshot={
                    "sources": [
                        {"sourceId": "camera", "fingerprint": file_fingerprint(source)}
                    ]
                },
                actor="test",
                reason="raw cut basis",
            )
        stores[name] = store
    workspace = Workspace(
        stores=stores,
        raw_dir=tmp_path,
        timeline_dir=tmp_path / "edit" / "timeline",
        project={"provider": "bishop"},
    )
    request = {
        "checkpoint": "cut-proof",
        "iterationId": "iteration-0001",
        "sourceFingerprints": {"camera": file_fingerprint(source)["sha256"]},
        "renderProfile": "cut-360p",
        "output": {
            "path": str(tmp_path / "edit" / "preview" / "proof.mp4"),
            "width": 640,
            "height": 360,
            "frameRate": {"num": 25, "den": 1},
            "audioSampleRate": 48000,
            "channelLayout": "stereo",
            "videoCodec": "libx264",
            "audioCodec": "aac",
        },
        "videoGraph": {"operations": []},
        "audioGraph": {
            "sampleRate": 48000,
            "nodes": [],
            "operations": [],
            "singleFinalEncode": True,
        },
        "events": [],
        "validationPlan": {
            "preflight": ["lineage"],
            "microproof": [{"startFrame": 0, "endFrameExclusive": 25}],
            "fullReview": ["watch"],
            "historicalRegression": [],
        },
    }
    contract = {
        "contractId": "contract-initial-cut",
        "ledgerHash": "a" * 64,
        "iterationId": "iteration-0001",
        "obligations": [],
        "historicalRiskWindows": [],
        "conflicts": [],
        "contractHash": "b" * 64,
    }
    return workspace, request, contract, source


def test_initial_cut_locks_absent_maps_and_resolves_raw_without_tracks(tmp_path):
    workspace, request, contract, source = setup_cut(tmp_path)
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    for name in compiler.CUT_OPTIONAL_ARTIFACTS:
        assert plan["canonicalInputLock"][f"absent:{name}"] == content_hash(
            workspace.store(name).load_index()
        )
        assert workspace.store(name).load_index()["headRevisionId"] is None
    inputs = canonical_proof_media_inputs(workspace, plan)
    assert inputs["camera"]["path"] == source
    assert (
        compiler.preflight(
            plan, media_inputs=inputs, tool_readiness={"proof-plan-executor": True}
        )["status"]
        == "pass"
    )


@pytest.mark.parametrize("name", ["bmap", "tracks", "animation"])
@pytest.mark.parametrize("change", ["revision", "header"])
def test_initial_cut_absence_stales_on_new_revision_or_index_change(
    tmp_path, name, change
):
    workspace, request, contract, source = setup_cut(tmp_path)
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    store = workspace.store(name)
    if change == "revision":
        store.append_revision(
            snapshot={"changed": True}, actor="test", reason="new phase"
        )
    else:
        index = store.load_index()
        index["updatedAt"] = "2026-10-05T12:00:00Z"
        atomic_write_json(store.path, index)
    report = compiler.preflight(
        plan,
        media_inputs={"camera": source},
        tool_readiness={"proof-plan-executor": True},
    )
    assert any(
        item["code"] == "PROOF_REVISION_STALE" and item["entityRef"] == name
        for item in report["blockers"]
    )
    if name == "tracks":
        with pytest.raises(ProofMaterializationError, match="Tracks absence"):
            canonical_proof_media_inputs(workspace, plan)


@pytest.mark.parametrize("checkpoint", [None, "motion-proof", "pre-master", "deliver"])
def test_later_and_unspecified_checkpoints_still_require_all_maps(tmp_path, checkpoint):
    workspace, request, contract, _source = setup_cut(tmp_path)
    request = deepcopy(request)
    if checkpoint is None:
        request.pop("checkpoint")
    else:
        request["checkpoint"] = checkpoint
    with pytest.raises(RuntimeError, match="bmap has no valid active revision"):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)


def test_cut_proof_cannot_lock_stale_empty_index(tmp_path):
    workspace, request, contract, _source = setup_cut(tmp_path)
    store = workspace.store("bmap")
    index = store.load_index()
    index["activeState"] = "stale"
    atomic_write_json(store.path, index)
    with pytest.raises(RuntimeError, match="bmap has no valid active revision"):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)


def builder_workspace(tmp_path):
    workspace, _, _, source = setup_cut(tmp_path)
    sources = []
    segments = []
    for ordinal in (1, 2):
        source_id = f"camera-{ordinal}"
        sources.append(
            {
                "sourceId": source_id,
                "fingerprint": file_fingerprint(source),
                "streamMetadata": {
                    "videoStreamIndex": 0,
                    "audioSelection": {
                        "streamIndex": 2,
                        "sourceSampleRate": 48000,
                        "sourceLayout": "stereo",
                        "channels": [0],
                        "outputLayout": "dual-mono",
                    },
                },
            }
        )
        segments.append(
            {
                "segmentId": f"segment-{ordinal}",
                "sourceId": source_id,
                "in": {"ticks": 0, "timebase": {"num": 1, "den": 1000}},
                "out": {"ticks": 1000, "timebase": {"num": 1, "den": 1000}},
            }
        )
    return workspace, {"sources": sources, "segments": segments}


def build_request(workspace, snapshot):
    workspace.store("cmap").append_revision(
        snapshot=snapshot, actor="test", reason="explicit source metadata"
    )
    return initial_cut_proof_request(
        workspace,
        iteration_id="iteration-0001",
        output=workspace.raw_dir / "edit" / "preview" / "cut.mp4",
        frame_rate={"num": 60, "den": 1},
    )


@pytest.mark.parametrize("budget", [1, 200])
def test_video_tail_policy_is_explicit_source_scoped_and_deepcopied(tmp_path, budget):
    workspace, snapshot = builder_workspace(tmp_path)
    policy = {"mode": "hold-last-frame", "maxHoldMilliseconds": budget}
    snapshot["sources"][0]["streamMetadata"]["videoTailPolicy"] = policy
    request = build_request(workspace, snapshot)
    trims = request["videoGraph"]["operations"]
    assert trims[0]["parameters"]["videoTailPolicy"] == policy
    assert "videoTailPolicy" not in trims[1]["parameters"]
    trims[0]["parameters"]["videoTailPolicy"]["maxHoldMilliseconds"] = 201
    assert policy["maxHoldMilliseconds"] == budget
    assert all(
        "videoTailPolicy" not in op["parameters"]
        for op in request["audioGraph"]["operations"]
    )


def test_no_automatic_video_tail_policy_for_untagged_sources(tmp_path):
    workspace, snapshot = builder_workspace(tmp_path)
    request = build_request(workspace, snapshot)
    assert all(
        "videoTailPolicy" not in op["parameters"]
        for op in request["videoGraph"]["operations"]
    )


@pytest.mark.parametrize(
    "policy",
    [
        None,
        [],
        {},
        {"mode": "pad-black", "maxHoldMilliseconds": 200},
        {"mode": "hold-last-frame"},
        {"mode": "hold-last-frame", "maxHoldMilliseconds": 200, "extra": True},
        *(
            {"mode": "hold-last-frame", "maxHoldMilliseconds": value}
            for value in (0, -1, 201, True, 1.5, "200")
        ),
    ],
)
def test_invalid_canonical_video_tail_policy_fails_closed(tmp_path, policy):
    workspace, snapshot = builder_workspace(tmp_path)
    snapshot["sources"][0]["streamMetadata"]["videoTailPolicy"] = policy
    with pytest.raises(ValueError, match="video tail policy"):
        build_request(workspace, snapshot)


def stale_descendant_cut(tmp_path):
    workspace, snapshot = builder_workspace(tmp_path)
    workspace.authority = "canonical"
    sync = workspace.store("sync-map")
    revision = sync.revision(sync.load_index()["headRevisionId"])
    sync.approve(
        revision["revisionId"],
        revision_hash=revision["contentHash"],
        candidate_hash="c" * 64,
    )
    snapshot["syncRef"] = {
        "artifactType": "sync-map",
        "artifactId": sync.load_index()["artifactId"],
        "revisionId": revision["revisionId"],
        "contentSha256": revision["contentHash"],
    }
    build_request(workspace, snapshot)
    parent_type = "cmap"
    for name in ProofPlanCompiler.CUT_OPTIONAL_ARTIFACTS:
        parent = workspace.store(parent_type)
        index = parent.load_index()
        revision = parent.revision(index["headRevisionId"])
        workspace.store(name).append_revision(
            snapshot={},
            actor="test",
            reason="previous cut descendant",
            dependencies=[
                {
                    "artifactId": index["artifactId"],
                    "artifactType": parent_type,
                    "revisionId": revision["revisionId"],
                    "contentSha256": revision["contentHash"],
                }
            ],
        )
        parent_type = name
    snapshot["segments"][0]["out"]["ticks"] = 900
    request = build_request(workspace, snapshot)
    for name in ProofPlanCompiler.CUT_OPTIONAL_ARTIFACTS:
        workspace.store(name).set_active_state("stale", reason="CMap revision changed")
    contract = {
        "contractId": "contract-source-cut",
        "ledgerHash": "a" * 64,
        "iterationId": "iteration-0001",
        "obligations": [],
        "historicalRiskWindows": [],
        "conflicts": [],
        "contractHash": "b" * 64,
    }
    return workspace, request, contract


def test_source_cut_excludes_only_verified_stale_descendant_states(tmp_path):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    for name in compiler.CUT_OPTIONAL_ARTIFACTS:
        assert name not in plan["canonicalInputLock"]
        assert plan["canonicalInputLock"][f"excluded:{name}"] == content_hash(
            workspace.store(name).load_index()
        )
        assert compiler.require_excluded_cut_descendant(plan, name)
    inputs = {
        key: workspace.raw_dir / "camera.mkv" for key in request["sourceFingerprints"]
    }
    assert (
        compiler.preflight(
            plan,
            media_inputs=inputs,
            tool_readiness={"ffmpeg": True, "proof-plan-executor": True},
        )["status"]
        == "pass"
    )


def proposed_stale_cut(tmp_path, *, selected=False):
    from avo.timeline.cmap_service import CMapService
    from avo.timeline.cutting_contracts import selection_graph_hash
    from avo.timeline.cutting_service import CuttingService, consolidate_removals
    from avo.timeline.initial_cut import _sequential_cut_proof_request
    from cutting_fixtures import cutting_workspace, source_snapshot

    workspace, source = cutting_workspace(tmp_path)
    service = CMapService(workspace)
    original = service.author(source_snapshot(source), actor="test", reason="original")
    parent_type, parent = "cmap", original
    for name in ProofPlanCompiler.CUT_OPTIONAL_ARTIFACTS:
        parent = workspace.store(name).append_revision(
            snapshot={},
            actor="test",
            reason="prior cut descendant",
            dependencies=[
                {
                    "artifactType": parent_type,
                    "artifactId": workspace.store(parent_type).load_index()[
                        "artifactId"
                    ],
                    "revisionId": parent["revisionId"],
                    "contentSha256": parent["contentHash"],
                }
            ],
        )
        parent_type = name
    snapshot = deepcopy(original["snapshot"])
    snapshot["segments"][0]["out"]["ticks"] = 45000
    current = service.author(snapshot, actor="test", reason="new current cut")
    cutting = CuttingService(workspace)
    selections = [
        {
            "segmentId": "unit-one",
            "removeRange": {
                "sourceId": "dialogue",
                "startTicks": 19200,
                "endTicksExclusive": 24000,
                "timebase": {"num": 1, "den": 48000},
            },
        }
    ]
    ref = cutting.propose_editor_trims(
        selections,
        expected_cmap=current["contentHash"],
        frame_rate={"num": 25, "den": 1},
        editor_ref={"locator": "editor-note", "sha256": "f" * 64},
    )
    proposal = cutting.store.load_document(ref)["payload"]
    edits = [] if selected else proposal["edits"]
    candidate = consolidate_removals(current["snapshot"], edits)
    candidate.pop("cuttingRef", None)
    candidate.pop("protectionRef", None)
    request = _sequential_cut_proof_request(
        workspace,
        candidate,
        iteration_id="cutting-preview-fixture",
        output=workspace.raw_dir / "edit/preview/proposed.mp4",
        frame_rate={"num": 25, "den": 1},
    )
    request["previewOnly"] = True
    request["validationPlan"]["cutting"] = {
        "required": True,
        "proposalRef": ref,
        "graphHash": selection_graph_hash(candidate),
        "joinIds": [],
    }
    contract = {
        "contractId": "contract-preview",
        "ledgerHash": "a" * 64,
        "iterationId": request["iterationId"],
        "obligations": [],
        "historicalRiskWindows": [],
        "conflicts": [],
        "contractHash": "b" * 64,
    }
    return workspace, request, contract, cutting


@pytest.mark.parametrize("selected", [False, True])
def test_stale_source_preview_uses_immutable_proposed_selection(tmp_path, selected):
    from avo.timeline.materialize import materialize_proof_plan

    workspace, request, contract, cutting = proposed_stale_cut(
        tmp_path, selected=selected
    )
    assert cutting._decisions(request["validationPlan"]["cutting"]["proposalRef"]) == {}
    compiler = ProofPlanCompiler(workspace)
    before = workspace.store("cmap").head_hash()
    plan = compiler.compile(request, regression_contract=contract)
    assert plan["previewOnly"] is True
    assert compiler.require_excluded_cut_descendant(plan, "tracks")
    canonical_proof_media_inputs(workspace, plan)
    assert workspace.store("cmap").head_hash() == before
    with pytest.raises(ProofMaterializationError, match="proposed cutting preview"):
        materialize_proof_plan(
            workspace=workspace,
            proof_plan=plan,
            microproof_gate={},
            media_inputs={},
        )


@pytest.mark.parametrize(
    "change", ["picture", "source", "hash", "proposal", "full", "cmap", "sync"]
)
def test_proposed_preview_cannot_forge_or_promote_selection(tmp_path, change):
    workspace, request, contract, _cutting = proposed_stale_cut(tmp_path)
    if change == "picture":
        request["videoGraph"]["operations"][0]["parameters"]["sourceRange"][
            "endTicks"
        ] -= 1
    elif change == "source":
        request["sourceFingerprints"]["dialogue"] = "a" * 64
    elif change == "hash":
        request["validationPlan"]["cutting"]["graphHash"] = "a" * 64
    elif change == "proposal":
        request["validationPlan"]["cutting"]["proposalRef"]["sha256"] = "a" * 64
    elif change == "cmap":
        from avo.timeline.cmap_service import CMapService

        store = workspace.store("cmap")
        snapshot = store.revision(store.load_index()["headRevisionId"])["snapshot"]
        snapshot["segments"][0]["out"]["ticks"] = 44000
        CMapService(workspace).author(snapshot, actor="test", reason="changed basis")
    elif change == "sync":
        workspace.store("sync-map").append_revision(
            snapshot={}, actor="test", reason="unapproved changed Sync"
        )
    else:
        request.pop("previewOnly")
    with pytest.raises(ProofPlanError):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)


@pytest.mark.parametrize("disposition", ["remove", "keep"])
def test_source_preview_respects_native_selected_decisions(
    tmp_path, monkeypatch, disposition
):
    from avo.timeline.cutting_service import CuttingService

    workspace, request, contract, cutting = proposed_stale_cut(tmp_path)
    ref = request["validationPlan"]["cutting"]["proposalRef"]
    edit = cutting.store.load_document(ref)["payload"]["edits"][0]
    monkeypatch.setattr(
        CuttingService,
        "_decisions",
        lambda self, reference: {
            edit["occurrenceId"]: {
                "disposition": disposition,
                "editorialApproval": True,
            }
        },
    )
    compiler = ProofPlanCompiler(workspace)
    if disposition == "keep":
        with pytest.raises(ProofPlanError, match="cutting proposal"):
            compiler.compile(request, regression_contract=contract)
    else:
        plan = compiler.compile(request, regression_contract=contract)
        assert compiler.require_excluded_cut_descendant(plan, "tracks")


@pytest.mark.parametrize("name", ProofPlanCompiler.CUT_OPTIONAL_ARTIFACTS)
@pytest.mark.parametrize("change", ["header", "head", "state"])
def test_excluded_descendant_mutation_stales_plan(tmp_path, name, change):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    store = workspace.store(name)
    if change == "head":
        store.append_revision(
            snapshot={"changed": True}, actor="test", reason="new head"
        )
    elif change == "state":
        store.set_active_state("blocked", reason="cannot exclude blocked state")
    else:
        index = store.load_index()
        index["updatedAt"] = "2026-11-30T12:00:00Z"
        atomic_write_json(store.path, index)
    with pytest.raises(ProofPlanError):
        compiler.require_excluded_cut_descendant(plan, "tracks")
    assert compiler._canonical_preflight(plan)


@pytest.mark.parametrize("conflict", ["bmap", "absent:bmap", "excluded:sync-map"])
def test_excluded_lock_cannot_claim_active_absent_or_required_map(tmp_path, conflict):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    plan["canonicalInputLock"][conflict] = "a" * 64
    with pytest.raises(ProofPlanError):
        compiler.require_excluded_cut_descendant(plan, "tracks")


@pytest.mark.parametrize("state", ["blocked", "superseded"])
def test_source_cut_does_not_exclude_other_invalid_states(tmp_path, state):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    workspace.store("bmap").set_active_state(state, reason="not stale descendants")
    with pytest.raises(RuntimeError):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)


@pytest.mark.parametrize("checkpoint", ["motion-proof", "pre-master", "deliver"])
def test_stale_descendant_exception_never_applies_to_later_proofs(tmp_path, checkpoint):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    request["checkpoint"] = checkpoint
    with pytest.raises(RuntimeError):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)


@pytest.mark.parametrize(
    "change",
    [
        "picture",
        "source-lock",
        "audio-kind",
        "audio-source",
        "audio-duration",
        "generated-audio",
        "event",
    ],
)
def test_stale_exclusion_rejects_non_source_cut_graph(tmp_path, change):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    if change == "picture":
        request["videoGraph"]["operations"][0]["parameters"]["sourceRange"][
            "startTicks"
        ] += 1
    elif change == "source-lock":
        request["sourceFingerprints"]["camera-1"] = "f" * 64
    elif change == "audio-kind":
        request["audioGraph"]["nodes"][0]["kind"] = "sfx"
    elif change == "audio-source":
        request["audioGraph"]["operations"][0]["parameters"]["source"]["sha256"] = (
            "f" * 64
        )
    elif change == "audio-duration":
        request["audioGraph"]["nodes"][0]["sourceRange"]["endSampleExclusive"] -= 2400
    elif change == "generated-audio":
        request["audioGraph"]["operations"][0]["parameters"]["generatedAudioRef"] = {
            "sha256": "a" * 64
        }
    else:
        request["events"] = [{"role": "sfx"}]
    with pytest.raises(ProofPlanError):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)


def test_active_optional_maps_keep_their_normal_locks(tmp_path):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    parent_type = "cmap"
    for name in ProofPlanCompiler.CUT_OPTIONAL_ARTIFACTS:
        parent = workspace.store(parent_type)
        index = parent.load_index()
        revision = parent.revision(index["headRevisionId"])
        workspace.store(name).append_revision(
            snapshot={"current": True},
            actor="test",
            reason="current optional map",
            dependencies=[
                {
                    "artifactType": parent_type,
                    "artifactId": index["artifactId"],
                    "revisionId": revision["revisionId"],
                    "contentSha256": revision["contentHash"],
                }
            ],
        )
        parent_type = name
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    for name in compiler.CUT_OPTIONAL_ARTIFACTS:
        store = workspace.store(name)
        assert (
            plan["canonicalInputLock"][name]
            == store.revision(store.load_index()["headRevisionId"])["contentHash"]
        )
        assert not compiler.require_excluded_cut_descendant(plan, name)


@pytest.mark.parametrize(
    "basis",
    [
        [],
        [
            {
                "artifactType": "cmap",
                "artifactId": "video:cmap",
                "revisionId": "cmap-r0002",
                "contentSha256": "f" * 64,
            }
        ],
    ],
)
def test_stale_flag_without_verified_previous_cut_basis_is_rejected(tmp_path, basis):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    store = workspace.store("bmap")
    store.append_revision(
        snapshot={}, actor="test", reason="unverified basis", dependencies=basis
    )
    store.set_active_state("stale", reason="unverified stale state")
    with pytest.raises(ProofPlanError):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)


@pytest.mark.parametrize("name", ["cmap", "sync-map"])
def test_required_cut_authority_cannot_be_stale(tmp_path, name):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    workspace.store(name).set_active_state("stale", reason="required authority changed")
    with pytest.raises(RuntimeError):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)


def test_excluded_cut_allows_original_audio_split_gain_and_pc_event(tmp_path):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    graph = request["audioGraph"]
    first = graph["nodes"][0]
    tail = deepcopy(first)
    tail["nodeId"] += "-tail"
    tail["sourceRange"]["startSample"] = tail["outputRange"]["startSample"] = 21600
    first["sourceRange"]["endSampleExclusive"] = first["outputRange"][
        "endSampleExclusive"
    ] = 21600
    graph["nodes"].insert(1, tail)
    trim = graph["operations"][0]
    tail_trim = deepcopy(trim)
    tail_trim["operationId"] += "-tail"
    tail_trim["parameters"]["nodeId"] = tail["nodeId"]
    tail_trim["range"] = deepcopy(tail["outputRange"])
    trim["range"] = deepcopy(first["outputRange"])
    graph["operations"].insert(1, tail_trim)
    graph["operations"].insert(
        -1,
        {
            "operationId": "gain-original-tail",
            "kind": "gain",
            "range": deepcopy(tail["outputRange"]),
            "parameters": {"nodeId": tail["nodeId"], "gainDb": -3},
        },
    )
    pc = deepcopy(first)
    pc.update(nodeId="original-pc", kind="ambience", channelMap=[0, 1])
    pc["sourceRange"] = {"startSample": 2400, "endSampleExclusive": 4800}
    pc["outputRange"] = deepcopy(pc["sourceRange"])
    pc_trim = deepcopy(trim)
    pc_trim["operationId"] = "trim-original-pc"
    pc_trim["parameters"]["nodeId"] = pc["nodeId"]
    pc_trim["parameters"]["source"]["streamIndex"] = 1
    pc_trim["range"] = deepcopy(pc["outputRange"])
    graph["nodes"].append(pc)
    graph["operations"].insert(-1, pc_trim)
    request["events"].append(
        {
            "eventId": "preserve-original-pc",
            "role": "source-audio",
            "programFrame": 3,
            "visibleRange": None,
            "sourceRange": deepcopy(pc["sourceRange"]),
            "audio": {"nodeId": pc["nodeId"]},
            "transientOffset": None,
            "resolvedImpactSample": 2400,
            "entryEffectIds": [],
            "validation": {"intent": "Retain native PC audio from the same original"},
        }
    )
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    assert compiler.require_excluded_cut_descendant(plan, "tracks")
    assert plan["audioGraph"] == request["audioGraph"]


def test_excluded_cut_preserves_native_audio_frame_quantization(tmp_path):
    workspace, _, contract = stale_descendant_cut(tmp_path)
    store = workspace.store("cmap")
    snapshot = store.revision(store.load_index()["headRevisionId"])["snapshot"]
    snapshot["segments"][0]["out"]["ticks"] = 913
    request = build_request(workspace, snapshot)
    first = request["audioGraph"]["nodes"][0]
    assert (
        first["sourceRange"]["endSampleExclusive"]
        != first["outputRange"]["endSampleExclusive"]
    )
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    assert compiler.require_excluded_cut_descendant(plan, "tracks")


def test_exclusion_never_initializes_a_noncanonical_workspace(tmp_path):
    workspace, request, contract = stale_descendant_cut(tmp_path)
    workspace.authority = "legacy"
    workspace.initialize = lambda: pytest.fail("exclusion initialized canonical state")
    with pytest.raises(ProofPlanError, match="canonical workspace authority"):
        ProofPlanCompiler(workspace).compile(request, regression_contract=contract)
