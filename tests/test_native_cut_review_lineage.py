from copy import deepcopy
from pathlib import Path

import pytest

from avo.cli import _materialization_dependencies
from avo.timeline.approval_service import (
    _decision_materialization_lock,
    native_cut_dependencies,
    require_candidate_regression,
    require_native_cut_materialization,
)
from avo.timeline.cmap_service import CMapService
from avo.timeline.contracts import content_hash, file_fingerprint
from avo.timeline.lifecycle import LifecycleError
from avo.timeline.materialize import (
    canonical_proof_media_inputs,
    materialize_proof_plan,
    render_proof_microproofs,
)
from avo.timeline.pipeline import TimelinePipeline
from avo.timeline.proof_plan import ProofPlanCompiler, ProofPlanError
from avo.timeline.store import atomic_write_json
from test_initial_cut_proof_plan import build_request, setup_cut


class Renderer:
    def proof_tool_readiness(self, plan):
        return {"proof-plan-executor": True, "ffmpeg": True, "hyperframes": True}

    def render_proof_plan(self, plan, output, *, window):
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"exact source-bound native candidate")
        return {"output": file_fingerprint(output), "graphHash": "a" * 64}


def _revised_request_with_stale_bmap(workspace, source):
    workspace.authority = "canonical"
    cmap = workspace.store("cmap")
    index = cmap.load_index()
    old_cut = cmap.revision(index["headRevisionId"])
    bmap = workspace.store("bmap")
    bmap.append_revision(
        snapshot={},
        dependencies=[
            {
                "artifactType": "cmap",
                "artifactId": index["artifactId"],
                "revisionId": old_cut["revisionId"],
                "contentSha256": old_cut["contentHash"],
            }
        ],
        actor="test",
        reason="map based on the original cut",
    )
    clock = {"num": 1, "den": 1000}
    request = build_request(
        workspace,
        {
            "syncRef": CMapService(workspace)._sync_basis(),
            "sources": [
                {
                    "sourceId": "camera",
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
            ],
            "segments": [
                {
                    "segmentId": "segment-1",
                    "sourceId": "camera",
                    "in": {"ticks": 0, "timebase": clock},
                    "out": {"ticks": 2000, "timebase": clock},
                }
            ],
        },
    )
    bmap.set_active_state("stale", reason="the source cut changed")
    request["validationPlan"]["microproof"] = [
        {"startFrame": 0, "endFrameExclusive": 60}
    ]
    return request


def native_materialization(tmp_path, *, stale_bmap=False, activate=False):
    workspace, request, contract, source = setup_cut(tmp_path)
    sync = workspace.store("sync-map")
    revision = sync.revision(sync.load_index()["headRevisionId"])
    sync.record_decision(
        decision="approved",
        revision_id=revision["revisionId"],
        revision_hash=revision["contentHash"],
        candidate_hash=revision["contentHash"],
        dependency_hashes={"sync-map": revision["contentHash"]},
        actor="creator",
        checkpoint="sync-map",
        scope="exact-sync",
        reason="verified fixture",
        evidence_bundle_hash="a" * 64,
    )
    if stale_bmap:
        request = _revised_request_with_stale_bmap(workspace, source)
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(request, regression_contract=contract)
    inputs = canonical_proof_media_inputs(workspace, plan)
    if activate:
        workspace.pipeline_run_path = workspace.timeline_dir / "pipeline-run.json"
        workspace.video_id = "video"
        pipeline = TimelinePipeline(workspace)
        pipeline.run_store.initialize(
            run_id="run-video",
            video_id="video",
            provider="bishop",
            project_path=tmp_path / "avo.project.json",
        )
    gate = render_proof_microproofs(
        workspace=workspace,
        proof_plan=plan,
        media_inputs=inputs,
        render_port=Renderer(),
    )
    if activate:
        result = pipeline.build_proof_candidate(
            proof_plan=plan,
            microproof_gate=gate,
            media_inputs=inputs,
            render_port=Renderer(),
            expected_active_snapshot_hash=None,
        )
        return workspace, plan, result, gate
    record = materialize_proof_plan(
        workspace=workspace,
        proof_plan=plan,
        microproof_gate=gate,
        media_inputs=inputs,
        render_port=Renderer(),
    )
    record.pop("path")
    return workspace, plan, record, gate


def test_native_initial_cut_retry_preserves_first_candidate_and_exact_lineage(tmp_path):
    workspace, plan, initial, gate = native_materialization(tmp_path, activate=True)
    pipeline = TimelinePipeline(workspace)
    first = Path(initial["materialization"]["output"]["locator"])
    result = pipeline.build_proof_candidate(
        proof_plan=plan,
        microproof_gate=gate,
        media_inputs=canonical_proof_media_inputs(workspace, plan),
        render_port=Renderer(),
        expected_active_snapshot_hash=initial["candidateSnapshot"]["snapshotHash"],
        retry=True,
    )
    record = result["materialization"]
    second = Path(record["output"]["locator"])
    assert str(first) == plan["output"]["path"]
    assert second.parent == first.parent and second != first
    assert first.read_bytes() == second.read_bytes()
    assert record["retryAttemptId"] in second.name
    assert record["proofPlanHash"] == plan["proofPlanHash"]
    assert (
        record["materializationId"] != initial["materialization"]["materializationId"]
    )
    assert result["candidateSnapshot"]["state"] == "rendered"
    assert (
        result["candidateSnapshot"]["supersedesSnapshotId"]
        == initial["candidateSnapshot"]["snapshotId"]
    )
    assert pipeline.active_candidate_snapshot() == result["candidateSnapshot"]
    record.pop("path")
    require_native_cut_materialization(workspace, record, second)

    counterfeit = first.with_name("different.mp4")
    counterfeit.write_bytes(second.read_bytes())
    record["output"] = file_fingerprint(counterfeit)
    record["materializationHash"] = content_hash(
        {k: v for k, v in record.items() if k != "materializationHash"}
    )
    with pytest.raises(ValueError, match="candidate path differs"):
        require_native_cut_materialization(workspace, record, counterfeit)

    attempt = "b" * 32
    counterfeit = first.with_name(
        f"proof-retry-{plan['proofPlanHash'][:12]}-{attempt}.mp4"
    )
    counterfeit.write_bytes(second.read_bytes())
    record["retryAttemptId"] = attempt
    record["output"] = file_fingerprint(counterfeit)
    artifact_suffix = content_hash([record["output"]["sha256"], attempt])[:12]
    record["materializationId"] = (
        f"proof-build-{plan['proofPlanHash'][:12]}-{artifact_suffix}"
    )
    record["materializationHash"] = content_hash(
        {k: v for k, v in record.items() if k != "materializationHash"}
    )
    with pytest.raises(ValueError, match="no immutable materialization"):
        require_native_cut_materialization(workspace, record, counterfeit)


def _bind_new_motion_request(pipeline):
    pipeline.run_store.bind_motion_selection(
        {
            "engine": "hyperframes",
            "source": "invocation",
            "advanced": False,
            "maskedChoices": [],
            "resolutionHash": "a" * 64,
        },
        request_id="motion-new-request",
        new_request=True,
    )


def test_native_initial_cut_retry_rejects_new_request_even_with_fresh_gate(tmp_path):
    workspace, plan, initial, _ = native_materialization(tmp_path, activate=True)
    pipeline = TimelinePipeline(workspace)
    _bind_new_motion_request(pipeline)
    inputs = canonical_proof_media_inputs(workspace, plan)
    gate = render_proof_microproofs(
        workspace=workspace,
        proof_plan=plan,
        media_inputs=inputs,
        render_port=Renderer(),
    )
    with pytest.raises(ValueError, match="request scope"):
        pipeline.build_proof_candidate(
            proof_plan=plan,
            microproof_gate=gate,
            media_inputs=inputs,
            render_port=Renderer(),
            expected_active_snapshot_hash=initial["candidateSnapshot"]["snapshotHash"],
            retry=True,
        )
    assert pipeline.active_candidate_snapshot() == initial["candidateSnapshot"]


def test_native_initial_cut_retry_does_not_activate_after_request_changes_mid_render(
    tmp_path,
):
    workspace, plan, initial, gate = native_materialization(tmp_path, activate=True)
    pipeline = TimelinePipeline(workspace)

    class ConcurrentRequestRenderer(Renderer):
        def render_proof_plan(self, plan, output, *, window):
            _bind_new_motion_request(pipeline)
            return super().render_proof_plan(plan, output, window=window)

    with pytest.raises(LifecycleError, match="request scope changed during render"):
        pipeline.build_proof_candidate(
            proof_plan=plan,
            microproof_gate=gate,
            media_inputs=canonical_proof_media_inputs(workspace, plan),
            render_port=ConcurrentRequestRenderer(),
            expected_active_snapshot_hash=initial["candidateSnapshot"]["snapshotHash"],
            retry=True,
        )
    assert pipeline.active_candidate_snapshot() == initial["candidateSnapshot"]


def test_native_retry_rechecks_scope_inside_activation_lock(tmp_path, monkeypatch):
    workspace, plan, initial, gate = native_materialization(tmp_path, activate=True)
    pipeline = TimelinePipeline(workspace)
    next_snapshot_id = pipeline._next_snapshot_id
    timestamp = pipeline.run_store.load()["updatedAt"]
    monkeypatch.setattr(pipeline.run_store, "clock", lambda: timestamp)

    def new_request_before_activation():
        _bind_new_motion_request(pipeline)
        return next_snapshot_id()

    monkeypatch.setattr(pipeline, "_next_snapshot_id", new_request_before_activation)
    with pytest.raises(LifecycleError, match="request scope changed during render"):
        pipeline.build_proof_candidate(
            proof_plan=plan,
            microproof_gate=gate,
            media_inputs=canonical_proof_media_inputs(workspace, plan),
            render_port=Renderer(),
            expected_active_snapshot_hash=initial["candidateSnapshot"]["snapshotHash"],
            retry=True,
        )
    assert pipeline.active_candidate_snapshot() == initial["candidateSnapshot"]


def test_native_cut_has_exact_cli_and_approval_dependencies_without_later_maps(
    tmp_path,
):
    workspace, plan, record, _ = native_materialization(tmp_path)
    candidate = plan["output"]["path"]
    dependencies = require_native_cut_materialization(workspace, record, candidate)
    assert dependencies == _materialization_dependencies(record)
    assert dependencies["proof-plan"] == plan["proofPlanHash"]
    revision = workspace.store("cmap").revision(
        workspace.store("cmap").load_index()["headRevisionId"]
    )
    lock = _decision_materialization_lock(workspace, record, revision, dependencies)
    assert lock["cmapRevisionHash"] == revision["contentHash"]
    for name in ("bmap", "tracks", "animation"):
        assert workspace.store(name).load_index()["headRevisionId"] is None


def test_native_cut_approval_rechecks_excluded_bmap_state(tmp_path):
    workspace, plan, record, _ = native_materialization(tmp_path, stale_bmap=True)
    assert "excluded:bmap" in plan["canonicalInputLock"]
    assert "absent:bmap" not in plan["canonicalInputLock"]
    dependencies = native_cut_dependencies(record)
    cmap = workspace.store("cmap")
    revision = cmap.revision(cmap.load_index()["headRevisionId"])
    lock = _decision_materialization_lock(workspace, record, revision, dependencies)
    assert lock["cmapRevisionHash"] == revision["contentHash"]

    bmap = workspace.store("bmap")
    bmap.set_active_state("stale", reason="another change to the excluded index")
    with pytest.raises(ProofPlanError, match="bmap"):
        _decision_materialization_lock(workspace, record, revision, dependencies)


@pytest.mark.parametrize(
    "field", ["proofPlanHash", "microproofGateHash", "canonicalInputLock"]
)
def test_rehashed_counterfeit_native_record_cannot_replace_plan_or_gate(
    tmp_path, field
):
    workspace, plan, record, _ = native_materialization(tmp_path)
    altered = deepcopy(record)
    altered[field] = {} if field == "canonicalInputLock" else "0" * 64
    altered["materializationHash"] = content_hash(
        {k: v for k, v in altered.items() if k != "materializationHash"}
    )
    with pytest.raises((ValueError, RuntimeError)):
        require_native_cut_materialization(workspace, altered, plan["output"]["path"])


def test_native_review_rechecks_absence_and_original_bytes(tmp_path):
    workspace, plan, record, _ = native_materialization(tmp_path)
    index = workspace.store("bmap").load_index()
    index["updatedAt"] = "2026-10-05T15:00:00Z"
    atomic_write_json(workspace.store("bmap").path, index)
    with pytest.raises(ProofPlanError, match="absence"):
        require_native_cut_materialization(workspace, record, plan["output"]["path"])


def test_native_review_rejects_changed_source_or_gate(tmp_path):
    workspace, plan, record, gate = native_materialization(tmp_path)
    (workspace.raw_dir / "camera.mkv").write_bytes(b"changed source")
    with pytest.raises(ProofPlanError, match="source"):
        require_native_cut_materialization(workspace, record, plan["output"]["path"])
    (workspace.raw_dir / "camera.mkv").write_bytes(b"fingerprinted raw source")
    gate.pop("path")
    gate["results"][0]["status"] = "fail"
    path = (
        workspace.timeline_dir
        / "microproofs"
        / plan["proofPlanId"]
        / f"gate-{gate['gateHash'][:12]}.json"
    )
    atomic_write_json(path, gate)
    with pytest.raises(RuntimeError, match="modified"):
        require_native_cut_materialization(workspace, record, plan["output"]["path"])


def test_native_later_checkpoint_cannot_enter_cut_review(tmp_path):
    _, _, record, _ = native_materialization(tmp_path)
    record["checkpoint"] = "pre-master"
    record["materializationHash"] = content_hash(
        {k: v for k, v in record.items() if k != "materializationHash"}
    )
    with pytest.raises(ValueError, match="explicit cut-proof"):
        native_cut_dependencies(record)


def test_native_qc_validates_plan_instead_of_legacy_projection(tmp_path, monkeypatch):
    from avo.adapters.qc import cut_proof

    workspace, plan, record, _ = native_materialization(tmp_path)
    dependencies = native_cut_dependencies(record)
    calls = []
    monkeypatch.setattr(
        cut_proof, "verify_projection", lambda _: pytest.fail("legacy projection used")
    )
    monkeypatch.setattr(
        cut_proof, "_require_current_cut_heads", lambda *args: calls.append(args)
    )
    cut_proof._require_cut_lineage(
        workspace, record, plan["output"]["path"], dependencies
    )
    assert len(calls) == 1
    dependencies["microproof-gate"] = "0" * 64
    with pytest.raises(ValueError, match="not exact"):
        cut_proof._require_cut_lineage(
            workspace, record, plan["output"]["path"], dependencies
        )


def test_rehashed_graph_under_existing_plan_identity_is_rejected(tmp_path):
    workspace, plan, record, _ = native_materialization(tmp_path)
    plan["validationPlan"]["fullReview"] = ["technical-qc"]
    plan["proofPlanHash"] = content_hash(
        {k: v for k, v in plan.items() if k != "proofPlanHash"}
    )
    atomic_write_json(ProofPlanCompiler(workspace).path(plan["proofPlanId"]), plan)
    record["proofPlanHash"] = plan["proofPlanHash"]
    record["materializationHash"] = content_hash(
        {k: v for k, v in record.items() if k != "materializationHash"}
    )
    with pytest.raises(ValueError, match="identity does not match"):
        require_native_cut_materialization(workspace, record, plan["output"]["path"])


def test_default_readiness_uses_materialization_boundary(monkeypatch):
    from avo.adapters.media import timeline_render
    from avo.timeline.materialize import default_proof_readiness

    plans = []

    class Probe:
        def proof_tool_readiness(self, plan):
            plans.append(plan)
            return {"ffmpeg": True}

        def render_proof_plan(self, *args, **kwargs):
            pytest.fail("readiness probe must not render")

    monkeypatch.setattr(timeline_render, "TimelineRenderAdapter", Probe)
    plan = {"proofPlanId": "probe-only"}
    assert default_proof_readiness(plan) == {
        "ffmpeg": True,
        "proof-plan-executor": True,
    }
    assert plans == [plan]


def _native_regression_review(tmp_path, monkeypatch):
    workspace, plan, record, _ = native_materialization(tmp_path)
    heads = {
        name: workspace.store(name).revision(
            workspace.require_active(name)["headRevisionId"]
        )["contentHash"]
        for name in ("cmap", "sync-map")
    }
    monkeypatch.setattr(
        workspace, "active_dependency_snapshot", lambda: heads, raising=False
    )
    snapshot = {
        "proofPlan": {
            "artifactId": plan["proofPlanId"],
            "sha256": plan["proofPlanHash"],
        },
        "iterationId": plan["iterationId"],
    }
    review = {
        "evidence": [],
        "candidate": {
            "sha256": record["output"]["sha256"],
            "dependencies": native_cut_dependencies(record),
        },
    }
    result = {
        "contractHash": plan["regressionContract"]["contractHash"],
        "candidateSha256": record["output"]["sha256"],
        "results": [],
        "exceptions": [],
        "summary": {},
    }
    path = tmp_path / "regression-result.json"
    atomic_write_json(path, result)
    return workspace, snapshot, review, record, path, result


def test_native_cut_regression_accepts_its_source_alias_lock(tmp_path, monkeypatch):
    workspace, snapshot, review, record, path, expected = _native_regression_review(
        tmp_path, monkeypatch
    )
    assert "rawFingerprints" not in record["canonicalInputLock"]
    assert (
        require_candidate_regression(
            workspace, snapshot, review, path, materialization=record
        )
        == expected
    )


def test_cut_regression_rechecks_native_evidence_before_excluding_stale_maps(
    monkeypatch,
):
    from avo.timeline import approval_service

    class Workspace:
        def active_dependency_snapshot(self):
            pytest.fail("cut regression must not require its excluded descendants")

    lock = {"excluded:tracks": "1" * 64, "source:camera": "2" * 64}
    plan = {
        "checkpoint": "cut-proof",
        "canonicalInputLock": lock,
        "proofPlanHash": "3" * 64,
    }
    materialization = {
        "kind": "proof-plan",
        "checkpoint": "cut-proof",
        "canonicalInputLock": lock,
        "proofPlanHash": plan["proofPlanHash"],
        "output": {"locator": "/exact-cut.mp4", "sha256": "4" * 64},
    }
    workspace = Workspace()
    expected = {"cmap": "5" * 64, "cutOutput": "4" * 64, "raw": "6" * 64}
    calls = []
    monkeypatch.setattr(
        approval_service,
        "_require_native_plan_binding",
        lambda record, current: calls.append(("plan", record, current)),
    )

    def recheck_native_record(ws, record, path):
        assert ws is workspace
        assert record == materialization
        assert path.name == "exact-cut.mp4"
        calls.append(("evidence", ws, record, path))
        return expected

    monkeypatch.setattr(
        approval_service,
        "require_native_cut_materialization",
        recheck_native_record,
    )
    monkeypatch.setattr(
        approval_service, "native_proof_dependencies", lambda _: expected
    )
    review = {
        "candidate": {"sha256": expected["cutOutput"], "dependencies": dict(expected)}
    }
    approval_service._require_plan_current_inputs(
        workspace, plan, review, materialization
    )
    assert [call[0] for call in calls] == ["plan", "evidence"]
    review["candidate"]["dependencies"]["cmap"] = "0" * 64
    with pytest.raises(ValueError, match="cut dependencies"):
        approval_service._require_plan_current_inputs(
            workspace, plan, review, materialization
        )


@pytest.mark.parametrize("damage", ["raw-review", "source-review", "source-lock"])
def test_native_cut_regression_rejects_stale_source_bindings(
    tmp_path, monkeypatch, damage
):
    workspace, snapshot, review, record, path, _ = _native_regression_review(
        tmp_path, monkeypatch
    )
    if damage == "raw-review":
        review["candidate"]["dependencies"]["raw"] = "0" * 64
    elif damage == "source-review":
        review["candidate"]["dependencies"]["source:camera"] = "0" * 64
    else:
        record["canonicalInputLock"]["source:camera"] = "0" * 64
        record["materializationHash"] = content_hash(
            {k: v for k, v in record.items() if k != "materializationHash"}
        )
        review["candidate"]["dependencies"] = native_cut_dependencies(record)
    with pytest.raises((ValueError, RuntimeError)):
        require_candidate_regression(
            workspace, snapshot, review, path, materialization=record
        )
