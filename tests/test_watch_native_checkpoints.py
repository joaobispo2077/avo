import json
import re
from fractions import Fraction
from pathlib import Path

import pytest

from avo.adapters.understand import watch_skill as watch
from avo.timeline.ports import ToolError


@pytest.fixture(params=[20, 90])
def native_review(tmp_path, monkeypatch, request):
    candidate = tmp_path / "proof.mkv"
    candidate.write_bytes(b"candidate-bits")
    settings = {
        "concurrency": 1,
        "operatorManagedLifecycle": True,
        "vramCeilingBytes": 7 * 1024**3,
        "contextLimit": 8192,
        "maxImagesPerPass": 3,
        "maxOutputTokens": 64,
        "imageLongSide": 64,
        "timeoutSeconds": 5,
        "analysisAttempts": 2,
    }
    pin = {
        "id": "test-model",
        "source": {
            "kind": "endpoint",
            "endpoint": {"baseUrl": "http://invalid.local", "servedName": "test-model"},
        },
    }
    frame_count = request.param
    duration = frame_count / 30
    monkeypatch.setattr(
        watch, "_video_geometry", lambda path: (Fraction(30), frame_count, duration)
    )

    def prefetch(candidate, frames, directory, long_side, **kwargs):
        directory.mkdir(parents=True, exist_ok=True)
        return {
            frame: watch._store_prefetched_frame(directory, frame, bytes([frame]))
            for frame in frames
        }

    monkeypatch.setattr(watch, "_prefetch_exact_frames", prefetch)
    calls = []
    failures = {}

    def post(url, payload, **kwargs):
        prompt = payload["messages"][0]["content"][0]["text"]
        named = re.search(r"This pass is ([^.]+)\.", prompt)
        active = named[1] if named else "probe"
        calls.append(active)
        if active in failures:
            result = failures[active].pop(0)
            if not failures[active]:
                del failures[active]
            if isinstance(result, BaseException):
                raise result
            return result
        answer = {"vision": True} if not named else {"status": "pass", "findings": []}
        response = {
            "model": "test-model",
            "choices": [{"message": {"content": json.dumps(answer)}}],
        }
        if active != "sparse-1":
            response["usage"] = {
                "prompt_tokens": 4,
                "completion_tokens": 2,
                "total_tokens": 6,
            }
        return response

    monkeypatch.setattr(watch, "_post_json", post)
    monkeypatch.setattr("avo.cost_services.try_record_response", lambda *a, **k: None)

    def run(scope="request-a", expected=None):
        request = watch._review_request(
            candidate,
            {
                "artifact_dir": tmp_path / "watch",
                "policy": {"effective": settings},
                "windows": [
                    {"start": duration / 3, "end": duration * 13 / 30, "reason": "join"}
                ],
                "contract_context": {
                    "requestScope": scope,
                    "candidateSha256": expected,
                },
            },
        )
        return watch._native_review(request, pin)

    return run, calls, failures


def test_settled_native_passes_and_probe_replay_without_model_calls(native_review):
    run, calls, _ = native_review
    first = run()
    first_calls = list(calls)
    assert len(first_calls) == 3
    assert first["checkpointRecovery"]["newRequests"] == 3
    assert first["checkpointRecovery"]["newReportedTokens"]["total_tokens"] == 12
    assert first["checkpointRecovery"]["unknownTokenRequests"] == 1
    original_evidence = Path(first["artifacts"][0])
    original_bytes = original_evidence.read_bytes()
    replay = run()
    assert calls == first_calls
    assert replay["status"] == "pass"
    assert replay["passResults"] == first["passResults"]
    assert replay["reviewContractHash"] == first["reviewContractHash"]
    assert replay["checkpointRecovery"]["replayedPasses"] == 2
    assert replay["checkpointRecovery"]["newRequests"] == 0
    assert Path(replay["artifacts"][0]) != original_evidence
    assert original_evidence.read_bytes() == original_bytes
    run(scope="new-authorized-request")
    assert calls == first_calls * 2


def test_timed_out_native_pass_does_not_dispatch_again(native_review):
    run, calls, failures = native_review
    failures["dense-required-001"] = [TimeoutError("response lost after dispatch")]
    with pytest.raises(ToolError) as first:
        run()
    assert not first.value.retryable
    assert first.value.checkpoint_recovery["newRequests"] == 3
    assert first.value.checkpoint_recovery["unknownTokenRequests"] == 2
    first_calls = list(calls)
    assert len(first_calls) == 3
    with pytest.raises(ToolError) as repeated:
        run()
    assert not repeated.value.retryable
    assert repeated.value.checkpoint_recovery["newRequests"] == 0
    assert calls == first_calls


def test_settled_bad_native_response_can_retry_only_affected_pass(native_review):
    run, calls, failures = native_review
    failures["dense-required-001"] = [
        {"model": "test-model", "choices": [{"message": {"content": "malformed"}}]}
    ]
    with pytest.raises(ValueError) as malformed:
        run()
    assert malformed.value.checkpoint_recovery["newRequests"] == 3
    first_calls = list(calls)
    assert len(first_calls) == 3
    repaired = run()
    assert calls == [*first_calls, first_calls[-1]]
    assert repaired["status"] == "pass"
    assert repaired["checkpointRecovery"]["replayedPasses"] == 1


def test_timed_out_capability_probe_is_not_billed_again(native_review):
    run, calls, failures = native_review
    failures["probe"] = [TimeoutError("probe response lost")]
    for _ in range(2):
        with pytest.raises(ToolError) as blocked:
            run()
        assert not blocked.value.retryable
    assert calls == ["probe"]


def test_changed_native_response_artifact_blocks_instead_of_rebilling(native_review):
    run, calls, _ = native_review
    first = run()
    first_calls = list(calls)
    Path(first["rawArtifactRefs"][0]["path"]).write_bytes(b"replaced response")
    with pytest.raises(ToolError, match="saved Watch evidence") as blocked:
        run()
    assert not blocked.value.retryable
    assert calls == first_calls


def test_settled_bad_responses_spend_same_durable_attempt_budget(native_review):
    run, calls, failures = native_review
    failures["dense-required-001"] = [
        {"model": "test-model", "choices": [{"message": {"content": "malformed"}}]}
    ] * 2
    for _ in range(2):
        with pytest.raises(ValueError):
            run()
    first_calls = list(calls)
    assert first_calls == [
        "probe",
        "sparse-1",
        "dense-required-001",
        "dense-required-001",
    ]
    with pytest.raises(ToolError, match="exhausted") as blocked:
        run()
    assert not blocked.value.retryable
    assert calls == first_calls


def test_expected_candidate_mismatch_never_posts_a_probe(native_review):
    run, calls, _ = native_review
    with pytest.raises(ToolError, match="WATCH_CANDIDATE_CHANGED"):
        run(expected="0" * 64)
    assert calls == []


def test_prepare_failure_before_dispatch_does_not_block_unchanged_resume(
    native_review, monkeypatch
):
    run, calls, _ = native_review
    prepare = watch._native_pass_payload
    failed = False

    def once(review, review_pass, model, refs):
        nonlocal failed
        if review_pass["passId"] == "dense-required-001" and not failed:
            failed = True
            raise MemoryError("local encoding failed before dispatch")
        return prepare(review, review_pass, model, refs)

    monkeypatch.setattr(watch, "_native_pass_payload", once)
    with pytest.raises(MemoryError):
        run()
    assert calls == ["probe", "sparse-1"]
    result = run()
    assert calls == ["probe", "sparse-1", "dense-required-001"]
    assert result["checkpointRecovery"]["newRequests"] == 1


@pytest.fixture
def local_repair_review(tmp_path, monkeypatch):
    candidates = {
        "original": tmp_path / "original-proof.mkv",
        "repaired": tmp_path / "repaired-proof.mkv",
    }
    for revision, candidate in candidates.items():
        candidate.write_bytes(revision.encode())
    monkeypatch.setattr(
        watch, "_video_geometry", lambda path: (Fraction(30), 20, 20 / 30)
    )

    def prefetch(candidate, frames, directory, long_side, **kwargs):
        directory.mkdir(parents=True, exist_ok=True)
        return {
            frame: watch._store_prefetched_frame(
                directory,
                frame,
                bytes(
                    [frame, int(candidate == candidates["repaired"] and frame == 14)]
                ),
            )
            for frame in frames
        }

    monkeypatch.setattr(watch, "_prefetch_exact_frames", prefetch)
    calls: list[str] = []
    active_backend = "test-backend"

    def post(url, payload, **kwargs):
        prompt = payload["messages"][0]["content"][0]["text"]
        named = re.search(r"This pass is ([^.]+)\.", prompt)
        calls.append(named[1] if named else "probe")
        answer = {"vision": True}
        if named:
            answer = {
                "status": "pass",
                "findings": [
                    {
                        "category": "visual-quality",
                        "severity": "info",
                        "message": "The sampled picture has the expected overlay.",
                        "requiresHuman": False,
                    }
                ],
            }
        return {
            "model": "test-model",
            "system_fingerprint": active_backend,
            "choices": [{"message": {"content": json.dumps(answer)}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
        }

    monkeypatch.setattr(watch, "_post_json", post)
    monkeypatch.setattr("avo.cost_services.try_record_response", lambda *a, **k: None)

    def run(
        revision="original",
        *,
        scope="request-a",
        plan="a" * 64,
        coverage="windows",
        transcript_words=None,
        backend="test-backend",
        require_current_request=None,
    ):
        nonlocal active_backend
        active_backend = backend
        candidate = candidates[revision]
        candidate_sha = watch.file_fingerprint(candidate)["sha256"]
        transcript_ref = None
        transcript_content_hash = None
        if transcript_words is not None:
            transcript_ref = candidate.with_suffix(".transcript.json")
            transcript = {"status": "pass", "words": list(transcript_words)}
            transcript_content_hash = watch.content_hash(transcript)
            transcript_ref.write_text(
                json.dumps({**transcript, "sourceSha256": candidate_sha}),
                encoding="utf-8",
            )
        request = watch._review_request(
            candidate,
            {
                "artifact_dir": tmp_path / "watch" / revision,
                "checkpoint_root": tmp_path / "checkpoints",
                "scope": coverage,
                "require_current_request": require_current_request,
                "transcript_ref": transcript_ref,
                "policy": {"effective": {"maxImagesPerPass": 3, "imageLongSide": 64}},
                "context": {"sourceContextObservation": True},
                "windows": [
                    {"start": 0, "end": 6 / 30, "reason": "bounded overlay check"},
                    {"start": 12 / 30, "end": 18 / 30, "reason": "bounded logo check"},
                ],
                "contract_context": {
                    "requestScope": {"runId": "run-a", "editingCraft": scope},
                    "candidateSha256": candidate_sha,
                    "candidateIdentityHash": candidate_sha,
                    "localDependencies": {"proof-plan": plan},
                    "transcriptContentSha256": transcript_content_hash,
                    "dependencies": {
                        "proof-plan": plan,
                        "materialization": candidate_sha,
                    },
                    "renderProfile": {"frameRate": {"num": 30, "den": 1}},
                },
            },
        )
        pin = {
            "id": "test-model",
            "source": {
                "kind": "endpoint",
                "endpoint": {
                    "baseUrl": "http://invalid.local",
                    "servedName": "test-model",
                },
            },
        }
        return watch._native_review(request, pin)

    return run, calls, candidates


def test_exact_unchanged_window_replays_after_another_window_is_repaired(
    local_repair_review,
):
    run, calls, candidates = local_repair_review
    first = run()
    planned_passes = ["dense-required-001", "dense-required-002"]
    assert calls == ["probe", *planned_passes]
    assert first["coverage"]["observedFrames"] == [0, 2, 5, 12, 14, 17]
    repaired = run("repaired")
    assert calls == ["probe", *planned_passes, "probe", "dense-required-002"]
    recovery = repaired["checkpointRecovery"]
    assert recovery["newRequests"] == 2
    assert recovery["newReportedTokens"]["total_tokens"] == 12
    assert not recovery["replayedProbe"]
    assert recovery["replayedPasses"] == 1
    assert repaired["candidate"] == str(candidates["repaired"])
    assert repaired["reviewContractHash"] != first["reviewContractHash"]
    assert repaired["status"] == "pass"
    assert repaired["coverage"]["observedFrames"] == first["coverage"]["observedFrames"]
    assert len(repaired["coverage"]["observedWindows"]) == 2

    first_pass, repaired_pass = (
        review["passResults"][0] for review in (first, repaired)
    )
    previous_refs, new_refs = (
        result["findings"][0]["evidenceRefs"] for result in (first_pass, repaired_pass)
    )
    assert [ref["sha256"] for ref in new_refs] == [
        ref["sha256"] for ref in previous_refs
    ]
    for old, new in zip(previous_refs, new_refs, strict=True):
        assert old["path"] != new["path"]
        current_path = Path(new["path"])
        assert current_path.is_relative_to(
            candidates["repaired"].parent / "watch" / "repaired"
        )
        assert watch.file_fingerprint(current_path)["sha256"] == new["sha256"]
    ancestor = first_pass["rawArtifactRefs"][0]
    derived = next(
        ref
        for ref in repaired_pass["rawArtifactRefs"]
        if ref["kind"] == "watch-local-reuse"
    )
    derived_path = Path(derived["path"])
    assert watch.file_fingerprint(derived_path)["sha256"] == derived["sha256"]
    derivation = json.loads(derived_path.read_text(encoding="utf-8"))
    assert (
        derivation["candidateSha256"]
        == watch.file_fingerprint(candidates["repaired"])["sha256"]
    )
    assert (
        derivation["predecessorCandidateSha256"]
        == watch.file_fingerprint(candidates["original"])["sha256"]
    )
    assert derivation["responseRef"] == ancestor
    assert derivation["inputFrameRefs"] == new_refs
    assert derivation["capabilityIdentityHash"] == repaired["capabilityIdentityHash"]
    assert (
        derivation["predecessorCapabilityIdentityHash"]
        == first["capabilityIdentityHash"]
    )
    replay = run("repaired")
    assert calls == ["probe", *planned_passes, "probe", "dense-required-002"]
    assert replay["checkpointRecovery"]["replayedProbe"]
    assert replay["checkpointRecovery"]["newRequests"] == 0


@pytest.mark.parametrize("new_identity", [{"scope": "request-b"}, {"plan": "b" * 64}])
def test_new_generation_cannot_replay_even_exact_local_windows(
    local_repair_review,
    new_identity,
):
    run, calls, _ = local_repair_review
    first = run()
    previous_calls = list(calls)
    changed = run(**new_identity)
    assert calls == previous_calls * 2
    assert changed["reviewContractHash"] != first["reviewContractHash"]
    assert changed["checkpointRecovery"]["replayedPasses"] == 0
    assert changed["checkpointRecovery"]["newRequests"] == 3


def test_full_review_keeps_overview_candidate_bound_during_local_repair(
    local_repair_review,
):
    run, calls, _ = local_repair_review
    first = run(coverage="full")
    previous_calls = list(calls)
    assert previous_calls == [
        "probe",
        "sparse-1",
        "dense-required-001",
        "dense-required-002",
    ]
    repaired = run("repaired", coverage="full")
    assert calls == [*previous_calls, "probe", "sparse-1", "dense-required-002"]
    assert repaired["checkpointRecovery"]["replayedPasses"] == 1
    assert repaired["checkpointRecovery"]["newRequests"] == 3
    assert repaired["coverage"]["observedFrames"] == first["coverage"]["observedFrames"]


def test_semantically_identical_candidate_transcript_keeps_local_reuse(
    local_repair_review,
):
    run, calls, candidates = local_repair_review
    words = ("unchanged", "transcript")
    first = run(transcript_words=words)
    first_calls = list(calls)
    repaired = run("repaired", transcript_words=words)
    assert calls == [*first_calls, "probe", "dense-required-002"]
    original = candidates["original"].with_suffix(".transcript.json")
    replacement = candidates["repaired"].with_suffix(".transcript.json")
    assert original.read_bytes() != replacement.read_bytes()
    assert repaired["reviewContractHash"] != first["reviewContractHash"]
    assert repaired["checkpointRecovery"]["scopedReplays"] == 1
    assert repaired["checkpointRecovery"]["newRequests"] == 2


def test_changed_transcript_content_cannot_replay_local_windows(local_repair_review):
    run, calls, _ = local_repair_review
    run(transcript_words=("old", "claim"))
    first_calls = list(calls)
    changed = run("repaired", transcript_words=("new", "claim"))
    assert calls == first_calls * 2
    assert changed["checkpointRecovery"]["replayedPasses"] == 0


def test_backend_rollover_same_model_pin_gets_fresh_local_passes(local_repair_review):
    run, calls, _ = local_repair_review
    run(coverage="full")
    original_calls = list(calls)
    replaced = run("repaired", coverage="full", backend="rolled-backend")
    assert len(original_calls) == 4
    assert calls == original_calls * 2
    assert replaced["status"] == "pass"
    assert replaced["checkpointRecovery"]["newRequests"] == 4
    assert replaced["checkpointRecovery"]["replayedPasses"] == 0


def test_stale_request_blocks_next_paid_dispatch_without_ambiguous_marker(
    local_repair_review,
):
    run, calls, _ = local_repair_review

    def require_current():
        if len(calls) == 2:
            raise ToolError(
                "WATCH_REQUEST_CHANGED", "cancelled active Watch request", False
            )

    with pytest.raises(ToolError, match="WATCH_REQUEST_CHANGED") as error:
        run(require_current_request=require_current)
    assert not error.value.retryable
    assert calls == ["probe", "dense-required-001"]
    resumed = run()
    assert calls == ["probe", "dense-required-001", "dense-required-002"]
    assert resumed["checkpointRecovery"]["newRequests"] == 1
    assert resumed["checkpointRecovery"]["replayedPasses"] == 1
