"""Exercise native cut review and delivery from original placed sources."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from tests.integration.test_master_delivery_review import transcript_generator
from tests.integration.test_otio_placed_pipeline import _trial
from tests.test_proof_plan import regression_contract
from tests.test_timeline_review_integration import FakeWatch

from avo import cli
from avo.adapters.media.timeline_render import TimelineRenderAdapter
from avo.timeline.approval_service import ApprovalService, native_proof_dependencies
from avo.timeline.contracts import content_hash, dependency_lock_hash, file_fingerprint
from avo.timeline.delivery import DeliveryService
from avo.timeline.initial_cut import initial_cut_proof_request
from avo.timeline.materialize import (
    canonical_proof_media_inputs,
    materialize_proof_plan,
    render_proof_microproofs,
)
from avo.timeline.pipeline import TimelinePipeline
from avo.timeline.proof_plan import ProofPlanCompiler
from avo.timeline.store import atomic_write_json
from avo.transcribe import build_transcript_payload

pytestmark = pytest.mark.integration


def _fixture_transcript(self, candidate, **options):
    source = file_fingerprint(candidate)
    transcript = build_transcript_payload([], source, "small", "test")
    path = candidate.with_suffix(".json")
    path.write_text(json.dumps(transcript), encoding="utf-8")
    return {
        "status": "pass",
        "sourceSha256": source["sha256"],
        "transcriptPath": str(path),
        "words": [],
        "findings": [],
    }


def _fixture_watch(self, candidate, **request):
    result = FakeWatch().review(candidate, **request)
    result.update(
        status="fail",
        disposition="fail",
        findings=[
            {
                "category": "pacing",
                "severity": "blocking",
                "status": "corroborated",
                "message": "The source cut deliberately begins with a pause.",
            }
        ],
    )
    coverage = candidate.with_suffix(".coverage.json")
    coverage.write_bytes(b'{"status":"fail"}')
    result["visionCoverageManifest"].update(
        aggregateStatus="fail",
        artifact={
            "path": str(coverage),
            "sha256": file_fingerprint(coverage)["sha256"],
            "kind": "fixture-coverage",
        },
    )
    result["coverage"].update(
        requestedFrames=[0, 12, 24, 36, 48, 71],
        decodedFrames=[0, 12, 24, 36, 48, 71],
        observedFrames=[0, 12, 24, 36, 48, 71],
    )
    return result


def _review_cut(workspace, revision, record, regression, monkeypatch, capsys):
    monkeypatch.setattr(
        "avo.adapters.transcribe.candidate.CandidateTranscriptionAdapter.transcribe",
        _fixture_transcript,
    )
    monkeypatch.setattr(
        "avo.adapters.understand.watch_skill.WatchSkillAdapter.review", _fixture_watch
    )
    common = [
        "--project",
        str(workspace.raw_dir / "avo.project.json"),
        "--materialization",
        str(record["path"]),
        "--regression-result",
        str(regression),
    ]
    capsys.readouterr()
    status = cli.main(["review", "run", "--checkpoint", "cut-proof", *common])
    output = capsys.readouterr()
    assert status == 5, output
    result = json.loads(output.out)
    assert result["state"] == "fail"
    reviewed = result["humanCutReview"]
    snapshot = TimelinePipeline(workspace).active_candidate_snapshot()
    assert snapshot["state"] == "needs-human"
    assert snapshot["snapshotHash"] == reviewed["snapshotHash"]
    acceptance = {
        "decision": "accept-cut-findings",
        "actor": {"type": "user", "id": "creator"},
        "candidateSha256": record["output"]["sha256"],
        "reviewHash": reviewed["reviewHash"],
        "revisionId": revision["revisionId"],
        "reason": "The opening pause is intentional.",
        "acceptedFindings": reviewed["eligibleFindings"],
    }
    path = workspace.review_dir / "creator-acceptance.json"
    path.write_text(json.dumps(acceptance), encoding="utf-8")
    decision_args = [
        "review",
        "decide",
        "--decision",
        "approved",
        "--revision-id",
        revision["revisionId"],
        "--review",
        result["reviewPath"],
        "--actor",
        "creator",
        "--reason",
        acceptance["reason"],
        "--human-acceptance",
        str(path),
        *common,
    ]
    coverage = Path(record["output"]["locator"]).with_suffix(".coverage.json")
    original = coverage.read_bytes()
    coverage.write_bytes(b'{"status":"pass"}')
    assert cli.main(decision_args) != 0
    assert "candidate review artifact changed" in capsys.readouterr().err
    assert (
        TimelinePipeline(workspace).active_candidate_snapshot()["state"]
        == "needs-human"
    )
    assert workspace.store("cmap").effective_approval() is None
    coverage.write_bytes(original)
    status = cli.main(decision_args)
    output = capsys.readouterr()
    assert status == 0, output
    assert (
        TimelinePipeline(workspace).active_candidate_snapshot()["state"] == "approved"
    )
    review = json.loads(Path(result["reviewPath"]).read_text(encoding="utf-8"))
    assert review["state"] == "fail"
    assert content_hash(review) == reviewed["reviewHash"]


def _build_cut(workspace, request):
    pipeline = TimelinePipeline(workspace)
    plan = ProofPlanCompiler(workspace).compile(
        request, regression_contract=regression_contract()
    )
    inputs = canonical_proof_media_inputs(workspace, plan)
    renderer = TimelineRenderAdapter()
    gate = render_proof_microproofs(
        workspace=workspace,
        proof_plan=plan,
        media_inputs=inputs,
        render_port=renderer,
    )
    assert gate["status"] == "pass", gate
    build = pipeline.build_proof_candidate(
        proof_plan=plan,
        microproof_gate=gate,
        media_inputs=inputs,
        render_port=renderer,
        expected_active_snapshot_hash=None,
    )
    record = build["materialization"]
    result = {
        "contractHash": plan["regressionContract"]["contractHash"],
        "candidateSha256": record["output"]["sha256"],
        "results": [],
        "exceptions": [],
        "summary": {},
    }
    regression = workspace.review_dir / "cut-regression.json"
    regression.parent.mkdir(parents=True, exist_ok=True)
    regression.write_text(json.dumps(result), encoding="utf-8")
    return record, regression


def approved_placed_cut(tmp_path, monkeypatch, capsys):
    service, source, revision = _trial(tmp_path)
    workspace = service.workspace
    request = initial_cut_proof_request(
        workspace,
        iteration_id="iteration-0001",
        output=workspace.raw_dir / "edit/preview/cut.mkv",
        frame_rate={"num": 24, "den": 1},
        width=128,
        height=96,
    )
    request["output"].update(
        conformance=True, videoCodec="ffv1", audioCodec="pcm_s32le"
    )
    record, regression = _build_cut(workspace, request)
    _review_cut(workspace, revision, record, regression, monkeypatch, capsys)
    return workspace, source, request


def _full_master(workspace, cut_request):
    for name in ("bmap", "tracks", "animation"):
        workspace.store(name).append_revision(
            snapshot={}, actor="fixture", reason="Source-only delivery"
        )
    request = deepcopy(cut_request)
    request.update(checkpoint="deliver", renderProfile="master")
    master = workspace.raw_dir / "edit/masters/import-master-v001.mp4"
    request["output"].pop("conformance", None)
    request["output"].update(path=str(master), videoCodec="libx264", audioCodec="aac")
    compiler = ProofPlanCompiler(workspace)
    plan = compiler.compile(
        request, regression_contract=regression_contract(request["iterationId"])
    )
    kwargs = {
        "workspace": workspace,
        "proof_plan": plan,
        "media_inputs": canonical_proof_media_inputs(workspace, plan),
    }
    gate = render_proof_microproofs(**kwargs)
    assert gate["status"] == "pass", gate
    # No previously rendered program remains available as an input.
    Path(cut_request["output"]["path"]).unlink()
    record = materialize_proof_plan(**kwargs, microproof_gate=gate["path"])
    record_path = Path(record.pop("path"))
    assert record["masterRender"]["basis"] == "full-raw"
    assert record["masterRender"]["sourceDimensions"]
    assert record["output"] == file_fingerprint(master)
    return master, record_path, record, compiler.path(plan["proofPlanId"])


def _human_signoff(workspace, master, path, plan_path, deps):
    fingerprint = file_fingerprint(master)

    def evidence(name, **data):
        dest = workspace.raw_dir / "edit" / f"{name}.json"
        atomic_write_json(dest, {"candidateSha256": fingerprint["sha256"], **data})
        return dest

    creator = {"actor": {"type": "user", "id": "creator"}, "decision": "approved"}
    approval = evidence("creator-review", **creator, occurredAt="2026-10-14T12:00:00Z")
    decision = evidence(
        "creator-decision",
        **creator,
        authority="human-final",
        dependencyLockSha256=dependency_lock_hash(deps),
        automatedReviewDisposition="superseded-by-explicit-human-approval",
        instruction="I reviewed this exact master and approve it.",
    )
    disposition = ApprovalService(workspace).decide_human_final(
        actor="creator",
        reason="Synthetic final review",
        candidate=master,
        dependencies=deps,
        materialization_path=path,
        proof_plan_path=plan_path,
        decision_ref={"path": str(decision), **file_fingerprint(decision)},
        source_approval_ref={"path": str(approval), **file_fingerprint(approval)},
        automated_evidence_paths={
            name: evidence(name, status="pass")
            for name in ("qc", "transcript-analysis", "watch")
        },
    )
    return Path(disposition["path"])


def test_placed_cut_approval_then_full_raw_master_delivery(
    tmp_path, monkeypatch, capsys
):
    workspace, source, request = approved_placed_cut(tmp_path, monkeypatch, capsys)
    approval = workspace.store("cmap").effective_approval()
    assert approval["type"] == "approved"
    receipt = workspace.timeline_dir / "approvals" / f"{approval['scope']}.json"
    acceptance = json.loads(receipt.read_text(encoding="utf-8"))
    assert acceptance["acceptance"]["acceptedFindings"]
    assert acceptance["source"]["path"] == str(
        workspace.review_dir / "creator-acceptance.json"
    )
    master, path, record, plan_path = _full_master(workspace, request)
    deps = native_proof_dependencies(record)
    sidecars = transcript_generator(master, workspace.raw_dir / "edit")
    decision = _human_signoff(workspace, master, path, plan_path, deps)
    service = DeliveryService(workspace)
    manifest = service.adopt_existing(
        master=master,
        materialization=record,
        materialization_path=path,
        dependencies=deps,
        transcript_artifacts=sidecars,
        human_final_disposition_path=decision,
    )
    assert manifest["review"]["state"] == "human-approved"
    assert manifest["transcript"]["sourceSha256"] == record["output"]["sha256"]
    assert (
        manifest["transcriptArtifacts"]["srt"]["sha256"]
        == file_fingerprint(sidecars["srt"])["sha256"]
    )
    assert (
        service.approve(actor="creator", reason="Fixture delivery")["state"]
        == "delivered"
    )
    assert source.is_file()
