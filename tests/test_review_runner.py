from __future__ import annotations

from pathlib import Path

import pytest

from avo.adapters.transcribe.candidate import CandidateTranscriptionAdapter
from avo.adapters.understand.watch_policy import resolve_watch_policy
from avo.timeline.review_runner import (
    ReviewRunner,
    actual_coverage,
    fuse_review_evidence,
)
from tests.test_timeline_review_integration import FakeQc, FakeTranscript, FakeWatch


class RecordingTranscript(FakeTranscript):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict] = []

    def transcribe(self, candidate: Path, **options):
        self.calls.append({"candidate": candidate, **options})
        return super().transcribe(candidate, **options)


@pytest.mark.parametrize(
    ("asr_scope", "speech", "input_risks", "expected_windows", "expected_gaps"),
    [
        ("join", True, True, ["join"], []),
        ("join", False, True, ["join"], ["transcript-gap-0.200"]),
        ("empty", False, False, [], []),
        ("empty", False, True, ["join"], ["transcript-gap-0.200"]),
        ("absent", True, True, ["join", "cue:title"], ["transcript-gap-1.200"]),
    ],
)
def test_native_transcription_scope_preserves_visual_windows(
    tmp_path, asr_scope, speech, input_risks, expected_windows, expected_gaps
):
    join = {"start": 0.2, "end": 0.4, "reason": "join"}
    cue = {"start": 1.2, "end": 1.4, "reason": "cue:title"}

    class ScopedQc(FakeQc):
        def check(self, candidate, **request):
            result = super().check(candidate, **request)
            result["requiredWindows"] = [join, cue]
            if asr_scope != "absent":
                result["requiredTranscriptionWindows"] = (
                    [join] if asr_scope == "join" else []
                )
            return result

    class SpeechPayload(FakeTranscript):
        def transcribe(self, candidate, **request):
            result = super().transcribe(candidate, **request)
            result["words"] = (
                [{"start": 0.1, "end": 0.5, "word": "oi", "probability": 1.0}]
                if speech
                else []
            )
            return result

    candidate = tmp_path / "proof.mp4"
    candidate.write_bytes(b"current candidate")
    watch = FakeWatch()
    result = ReviewRunner(
        review_root=tmp_path / "review",
        transcription=CandidateTranscriptionAdapter(runtime=SpeechPayload()),
        watch=watch,
        deterministic_qc=ScopedQc(),
        clock=lambda: "2026-09-02T00:00:00Z",
    ).run(
        checkpoint="cut-proof",
        candidate=candidate,
        dependencies={"cmap": "b" * 64, "sync-map": "c" * 64},
        render_profile="proof",
        risk_windows=[join] if input_risks else [],
    )
    transcript = next(
        e for e in result["evidence"] if e["kind"] == "transcript-analysis"
    )
    visual = next(e for e in result["evidence"] if e["kind"] == "watch")
    technical = next(e for e in result["evidence"] if e["kind"] == "technical-qc")
    assert [w["reason"] for w in transcript["scope"]["windows"]] == expected_windows
    assert [f["id"] for f in transcript["findings"]] == expected_gaps
    assert watch.requests[0]["windows"] == [join, cue]
    assert visual["scope"]["windows"] == [join, cue]
    assert visual["coverage"]["requiredWindows"] == 2
    assert visual["coverage"]["reviewedWindows"] == 2
    assert technical["scope"]["windows"] == [join, cue]


def _run(tmp_path: Path, policy, watch: FakeWatch) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    candidate = tmp_path / "proof.mp4"
    candidate.write_bytes(b"candidate")
    return ReviewRunner(
        review_root=tmp_path / "review",
        transcription=FakeTranscript(),
        watch=watch,
        deterministic_qc=FakeQc(),
        clock=lambda: "2026-09-02T00:00:00Z",
        watch_policy=policy,
    ).run(
        checkpoint="cut-proof",
        candidate=candidate,
        dependencies={"cmap": "b" * 64, "sync-map": "c" * 64},
        render_profile="proof",
        risk_windows=[{"start": 0.2, "end": 0.4, "reason": "join"}],
        terms=["API"],
        names=["Alex"],
    )


class SampledWatch(FakeWatch):
    def review(self, candidate: Path, **request):
        result = super().review(candidate, **request)
        result["coverage"] = {
            "mode": "sampled",
            "windows": [],
            "requestedWindows": request["windows"],
            "maxFrames": 18,
        }
        return result


class RequestedWindowsWatch(FakeWatch):
    def review(self, candidate: Path, **request):
        result = super().review(candidate, **request)
        result["coverage"] = {
            "mode": "full",
            "sampling": "frames",
            "windows": [],
            "requestedWindows": request["windows"],
            "maxFrames": 18,
        }
        return result


class AutomatedFailWatch(FakeWatch):
    def review(self, candidate: Path, **request):
        result = super().review(candidate, **request)
        result["status"] = "fail"
        result["disposition"] = "fail"
        result["visionCoverageManifest"]["aggregateStatus"] = "fail"
        return result


def test_requested_windows_do_not_claim_actual_full_review_when_observations_empty(
    tmp_path: Path,
) -> None:
    result = _run(tmp_path, None, RequestedWindowsWatch())
    assert result["state"] == "blocked"
    assert "every required" in result["blocker"]


def test_sampled_watch_evidence_cannot_satisfy_full_review(tmp_path: Path) -> None:
    result = _run(tmp_path, None, SampledWatch())
    assert result["state"] == "blocked"
    assert "full Watch evidence required" in result["blocker"]


def test_automated_fail_is_terminal_and_never_opens_human_gate(tmp_path: Path) -> None:
    result = _run(tmp_path, None, AutomatedFailWatch())
    assert result["state"] == "fail"
    assert result["approvalGatePath"] is None
    assert not (Path(result["reviewPath"]).parent / "approval-gate.md").exists()


def test_actual_coverage_never_infers_duration_from_nominal_full_scope() -> None:
    coverage = actual_coverage(
        {"mode": "full", "durationSeconds": 100, "inspectedRanges": []},
        required_windows=[],
    )
    assert coverage["reviewedSeconds"] == 0
    actual = actual_coverage(
        {
            "mode": "full",
            "durationSeconds": 100,
            "inspectedRanges": [{"start": 0, "end": 10}, {"start": 8, "end": 12}],
            "partiallyInspectedRanges": [{"start": 20, "end": 25}],
            "deterministicallyCheckedRanges": [{"start": 30, "end": 40}],
        },
        required_windows=[],
    )
    assert actual["reviewedSeconds"] == 17
    assert actual["deterministicallyCheckedSeconds"] == 10
    assert actual["uninspectedRanges"] == [
        {"start": 12.0, "end": 20.0},
        {"start": 25.0, "end": 30.0},
        {"start": 40.0, "end": 100.0},
    ]


def test_actual_coverage_accepts_observed_frame_ranges() -> None:
    actual = actual_coverage(
        {
            "durationSeconds": 10,
            "frameRate": {"num": 30, "den": 1},
            "inspectedRanges": [
                {"startFrame": 0, "endFrameExclusive": 90},
            ],
            "deterministicallyCheckedRanges": [
                {"startFrame": 150, "endFrameExclusive": 180},
            ],
        },
        required_windows=[],
    )
    assert actual["reviewedSeconds"] == 3
    assert actual["deterministicallyCheckedSeconds"] == 1
    assert actual["uninspectedRanges"] == [
        {"start": 3.0, "end": 5.0},
        {"start": 6.0, "end": 10.0},
    ]


def test_explicitly_empty_watch_observations_leave_the_entire_program_unobserved():
    result = actual_coverage(
        {
            "mode": "full",
            "durationSeconds": 10,
            "windows": [{"start": 1, "end": 4}],
            "observedWindows": [],
            "inspectedRanges": [],
        },
        required_windows=[{"start": 1, "end": 4}],
    )
    assert result["reviewedSeconds"] == 0
    assert result["reviewedWindows"] == 0
    assert result["uninspectedRanges"] == [{"start": 0.0, "end": 10.0}]


def test_watch_coverage_checks_exact_required_intervals():
    import pytest

    from avo.timeline.ports import ToolError
    from avo.timeline.review_runner import _validate_watch_coverage

    required = [{"start": 1.0, "end": 4.0}, {"start": 5.0, "end": 6.0}]
    matching = {
        "mode": "full",
        "observedWindows": [
            {"start": 0.0, "end": 2.0},
            {"start": 2.0, "end": 4.0},
            {"start": 5.0, "end": 6.0},
        ],
    }
    _validate_watch_coverage(matching, required)
    with pytest.raises(ToolError, match="did not cover every required"):
        _validate_watch_coverage(
            {**matching, "observedWindows": [{"start": 7, "end": 8}] * 2}, required
        )
    with pytest.raises(ToolError, match="did not cover every required"):
        _validate_watch_coverage(
            {**matching, "windows": required, "observedWindows": []}, required
        )


def test_evidence_fusion_routes_conflicts_to_exact_human_windows() -> None:
    fused = fuse_review_evidence(
        watch_findings=[
            {
                "findingId": "watch-motion",
                "category": "movement",
                "status": "corroborated",
                "severity": "blocking",
                "programRange": {"startFrame": 100, "endFrameExclusive": 120},
                "observed": "insert appears frozen",
                "message": "insert appears frozen",
            }
        ],
        deterministic={
            "sequentialDecode": {"status": "pass", "findings": []},
            "movement": {"status": "pass", "findings": []},
            "transcript": {"status": "pass", "findings": []},
            "waveform": {
                "status": "needs-human-judgment",
                "findings": [],
                "listeningWindows": [{"startFrame": 300, "endFrameExclusive": 315}],
            },
            "flash": {"status": "pass", "findings": []},
            "pacing": {"status": "pass", "findings": []},
        },
    )
    assert fused["status"] == "needs-human-judgment"
    assert {tuple(window.values()) for window in fused["humanReviewWindows"]} == {
        (100, 120),
        (300, 315),
    }


def test_review_transcribes_into_edit_dir_not_nested_transcripts(
    tmp_path: Path,
) -> None:
    policy = resolve_watch_policy(scopes=[("project", {"language": "pt-BR"})])
    tmp_path.mkdir(parents=True, exist_ok=True)
    candidate = tmp_path / "proof.mp4"
    candidate.write_bytes(b"candidate")
    transcription = RecordingTranscript()
    ReviewRunner(
        review_root=tmp_path / "review",
        transcription=transcription,
        watch=FakeWatch(),
        deterministic_qc=FakeQc(),
        clock=lambda: "2026-09-02T00:00:00Z",
        watch_policy=policy,
    ).run(
        checkpoint="cut-proof",
        candidate=candidate,
        dependencies={"cmap": "b" * 64, "sync-map": "c" * 64},
        render_profile="proof",
        risk_windows=[{"start": 0.2, "end": 0.4, "reason": "join"}],
    )
    assert transcription.calls[0]["edit_dir"] == tmp_path


def test_policy_context_and_facts_are_forwarded_and_identity_bound(
    tmp_path: Path,
) -> None:
    policy = resolve_watch_policy(
        scopes=[
            (
                "project",
                {
                    "format": "tutorial",
                    "language": "en",
                    "acceptanceCriteria": ["labels readable"],
                },
            )
        ]
    )
    watch = FakeWatch()
    result = _run(tmp_path, policy, watch)
    request = watch.requests[0]
    assert request["policy"]["policyHash"] == policy.policy_hash
    assert request["context"]["format"] == "tutorial"
    assert request["terms"] == ["API"]
    assert request["names"] == ["Alex"]
    assert result["candidate"]["dependencies"]["watch-policy"] == policy.policy_hash


def test_unrelated_policy_resolutions_have_distinct_evidence_identity(
    tmp_path: Path,
) -> None:
    first = resolve_watch_policy(scopes=[("project", {"language": "pt-BR"})])
    second = resolve_watch_policy(scopes=[("project", {"language": "ja"})])
    left = _run(tmp_path / "left", first, FakeWatch())
    right = _run(tmp_path / "right", second, FakeWatch())
    assert first.context["language"] == "pt-BR"
    assert second.context["language"] == "ja"
    assert left["candidate"]["identityHash"] != right["candidate"]["identityHash"]


class MaterializationQc:
    def __init__(self, *, blocked: bool = False) -> None:
        self.blocked = blocked
        self.requests = []

    def check(self, candidate: Path, **request):
        self.requests.append(request)
        fidelity = {
            "kind": "source-fidelity",
            "status": "error" if self.blocked else "pass",
            "disposition": "blocked" if self.blocked else "pass",
            "details": {"offendingNodeIds": ["base-001"] if self.blocked else []},
            "findings": (
                [
                    {
                        "id": "canonical-lock-stale",
                        "classification": "prerequisite",
                        "message": "re-materialize the current assembly",
                    }
                ]
                if self.blocked
                else []
            ),
        }
        return {
            "status": "fail" if self.blocked else "pass",
            "duration": 2,
            "coverage": {"mode": "full", "windows": []},
            "requiredWindows": [],
            "findings": fidelity["findings"],
            "tool": "qc-fixture",
            "toolVersion": "1",
            "evidence": [
                {"kind": kind, "status": "pass", "findings": []}
                for kind in (
                    "lineage",
                    "technical-qc",
                    "sync",
                    "audio-qc",
                    "visual-qc",
                    "accessibility",
                    "rights",
                )
            ]
            + [fidelity],
        }


class CurrentWorkspace:
    project = {
        "models": {
            "understand": {
                "id": "qwen3.5-4b",
                "source": {
                    "kind": "endpoint",
                    "endpoint": {
                        "baseUrl": "http://127.0.0.1:1234/v1",
                        "servedName": "qwen3.5-4b",
                    },
                },
            }
        }
    }

    def active_dependency_snapshot(self):
        return {
            "cmap": "a" * 64,
            "sync-map": "b" * 64,
            "bmap": "c" * 64,
            "tracks": "d" * 64,
        }


def _materialization() -> dict:
    return {
        "materializationHash": "1" * 64,
        "deliveryFidelityPolicyHash": "2" * 64,
        "pictureLineageHash": "3" * 64,
        "canonicalInputLock": {
            "cmapRevisionHash": "a" * 64,
            "syncRevisionHash": "b" * 64,
            "bmapRevisionHash": "c" * 64,
            "tracksRevisionHash": "d" * 64,
        },
    }


def test_final_review_forwards_and_identity_binds_materialization(
    tmp_path: Path,
) -> None:
    candidate = tmp_path / "master.mp4"
    candidate.write_bytes(b"master")
    qc = MaterializationQc()
    materialization = _materialization()
    result = ReviewRunner(
        review_root=tmp_path / "review",
        transcription=FakeTranscript(),
        watch=FakeWatch(),
        deterministic_qc=qc,
        workspace=CurrentWorkspace(),
        clock=lambda: "2026-09-02T00:00:00Z",
    ).run(
        checkpoint="pre-master",
        candidate=candidate,
        dependencies={"raw": "e" * 64, "sourceUsage": "f" * 64},
        render_profile="master",
        materialization=materialization,
        materialization_path=tmp_path / "assembly.json",
    )
    assert result["state"] == "ai-passed"
    assert result["candidate"]["dependencies"]["materialization"] == "1" * 64
    assert result["candidate"]["dependencies"]["delivery-fidelity-policy"] == "2" * 64
    assert result["candidate"]["dependencies"]["picture-lineage"] == "3" * 64
    assert qc.requests[0]["materialization"] is materialization
    assert qc.requests[0]["current_revision_hashes"]["tracksRevisionHash"] == "d" * 64
    evidence = next(
        item for item in result["evidence"] if item["kind"] == "source-fidelity"
    )
    assert evidence["fidelityDetails"]["offendingNodeIds"] == []


def test_project_understand_pin_is_forwarded_to_watch(tmp_path: Path) -> None:
    candidate = tmp_path / "proof.mp4"
    candidate.write_bytes(b"candidate")
    watch = FakeWatch()
    ReviewRunner(
        review_root=tmp_path / "review",
        transcription=FakeTranscript(),
        watch=watch,
        deterministic_qc=FakeQc(),
        workspace=CurrentWorkspace(),
        clock=lambda: "2026-09-02T00:00:00Z",
    ).run(
        checkpoint="cut-proof",
        candidate=candidate,
        dependencies={"cmap": "b" * 64, "sync-map": "c" * 64},
        render_profile="proof",
    )
    request = watch.requests[0]
    assert request["option_id"] == "qwen3.5-4b"
    assert request["model_pin"] == CurrentWorkspace.project["models"]["understand"]


def test_fidelity_prerequisite_classification_blocks_without_fixing(
    tmp_path: Path,
) -> None:
    candidate = tmp_path / "master.mp4"
    candidate.write_bytes(b"master")
    result = ReviewRunner(
        review_root=tmp_path / "review",
        transcription=FakeTranscript(),
        watch=FakeWatch(),
        deterministic_qc=MaterializationQc(blocked=True),
        workspace=CurrentWorkspace(),
        clock=lambda: "2026-09-02T00:00:00Z",
    ).run(
        checkpoint="deliver",
        candidate=candidate,
        dependencies={},
        render_profile="master",
        materialization=_materialization(),
    )
    assert result["state"] == "blocked"
    assert result["approvalGatePath"] is None


@pytest.mark.parametrize("change_request", [False, True])
def test_watch_review_is_bound_to_current_request_scope(
    tmp_path, monkeypatch, change_request
):
    from avo.timeline import review_runner

    current = {"runId": "run-1", "editingCraft": "request-1"}
    monkeypatch.setattr(
        review_runner, "proof_request_scope", lambda _: dict(current), raising=False
    )

    class RequestWatch(FakeWatch):
        def review(self, candidate, **request):
            result = super().review(candidate, **request)
            if change_request:
                current["editingCraft"] = "new-request"
            return result

    watch = RequestWatch()
    result = _run(tmp_path, None, watch)
    assert watch.requests[0]["contract_context"]["requestScope"] == {
        "runId": "run-1",
        "editingCraft": "request-1",
    }
    if change_request:
        assert result["state"] == "blocked"
        assert "request changed" in result["blocker"]
        assert not result["approvalGatePath"]


def test_watch_local_scope_ignores_only_candidate_outputs(tmp_path, monkeypatch):
    from avo.timeline import review_runner
    from avo.timeline.contracts import file_fingerprint

    scope = {"runId": "test-run", "motion": "same-request"}
    monkeypatch.setattr(review_runner, "proof_request_scope", lambda _: scope)
    watch = FakeWatch()
    review_dir = tmp_path / "review"
    candidate = tmp_path / "proof.mp4"
    runner = ReviewRunner(
        review_root=review_dir,
        transcription=FakeTranscript(),
        watch=watch,
        deterministic_qc=FakeQc(),
        clock=lambda: "2026-09-02T00:00:00Z",
    )
    plan = {"proof-plan": "b" * 64, "cmap": "c" * 64, "sync-map": "d" * 64}
    for version in (1, 2):
        candidate.write_bytes(f"render attempt {version}".encode())
        candidate_hash = file_fingerprint(candidate)["sha256"]
        materialization_hash = str(version) * 64
        result = runner.run(
            checkpoint="cut-proof",
            candidate=candidate,
            dependencies={
                **plan,
                "cutOutput": candidate_hash,
                "microproof-gate": str(version + 2) * 64,
            },
            render_profile="proof",
            materialization={
                "kind": "proof-plan",
                "checkpoint": "cut-proof",
                "proofPlanHash": plan["proof-plan"],
                "materializationHash": materialization_hash,
                "output": {"sha256": candidate_hash},
            },
            materialization_path=tmp_path / "materialization.json",
        )
        assert result["candidate"]["sha256"] == candidate_hash
        assert (
            result["candidate"]["dependencies"]["materialization"]
            == materialization_hash
        )

    first, second = watch.requests
    assert first["checkpoint_root"] == second["checkpoint_root"]
    assert first["artifact_dir"] != second["artifact_dir"]
    prior, repaired = (item["contract_context"] for item in (first, second))
    assert prior["localDependencies"] == repaired["localDependencies"] == plan
    assert prior["candidateSha256"] != repaired["candidateSha256"]
    assert prior["dependencies"] != repaired["dependencies"]
    assert prior["transcriptContentSha256"] == repaired["transcriptContentSha256"]
