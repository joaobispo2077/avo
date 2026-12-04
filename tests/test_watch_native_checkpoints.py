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
