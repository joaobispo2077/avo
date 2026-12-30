import pytest

from avo.timeline.approval_service import (
    _require_accepted_cut_findings,
    _require_human_cut_review,
)
from avo.timeline.contracts import content_hash
from avo.timeline.review_runner import _covered_window_count, _resolved_review_state


def test_shared_windows_require_matching_gate_and_bytes(tmp_path):
    import json
    from types import SimpleNamespace

    from avo.timeline.contracts import file_fingerprint
    from avo.timeline.materialize import (
        ProofMaterializationError,
        _require_encoded_windows,
    )

    ws = SimpleNamespace(
        raw_dir=tmp_path, timeline_dir=tmp_path / "variant", project={}
    )
    root = tmp_path / "edit/timeline/microproofs/plan"
    root.mkdir(parents=True)
    video = root / "window-0001.mp4"
    video.write_bytes(b"original")
    plan = {"proofPlanId": "plan", "output": {"path": "proof.mp4"}}
    window = {"startFrame": 0, "endFrameExclusive": 1}
    gate = {
        "gateHash": "a" * 64,
        "requiredWindows": [window],
        "results": [{"window": window, "output": file_fingerprint(video)}],
    }
    path = root / "gate-aaaaaaaaaaaa.json"
    path.write_text("{}")
    with pytest.raises(ProofMaterializationError):
        _require_encoded_windows(ws, plan, gate)
    ws.project["timeline"] = {"reuseOriginalMicroproofs": True}
    with pytest.raises(ValueError, match="gate differs"):
        _require_encoded_windows(ws, plan, gate)
    path.write_text(json.dumps(gate))
    _require_encoded_windows(ws, plan, gate)
    video.write_bytes(b"changed")
    with pytest.raises(ProofMaterializationError):
        _require_encoded_windows(ws, plan, gate)


def test_window_roundoff_is_not_a_missing_frame():
    coverage = {
        "observedWindows": [{"start": 1084 / 60 - 0.25, "end": 1084 / 60 + 0.25}]
    }
    required = [{"start": 17.816666666666663, "end": 18.316666666666663}]
    assert _covered_window_count(coverage, required) == 1
    required[0]["start"] -= 1 / 60
    assert _covered_window_count(coverage, required) == 0


def review():
    return {
        "state": "fail",
        "checkpoint": "cut-proof",
        "evidence": [
            {"kind": kind, "status": "pass"}
            for kind in ("lineage", "sync", "technical-qc", "transcript-analysis")
        ]
        + [
            {
                "kind": "watch",
                "status": "fail",
                "findings": [
                    {
                        "findingId": "f",
                        "category": "pacing",
                        "severity": "blocking",
                        "status": "corroborated",
                        "message": "The intentional pause slows the opening.",
                    }
                ],
                "coverage": {
                    "requestedFrames": [1],
                    "decodedFrames": [1],
                    "observedFrames": [1],
                },
                "visionCoverageManifest": {
                    "aggregateStatus": "fail",
                    "reviewContractHash": "x",
                },
                "policy": {"reviewContractHash": "x"},
            }
        ],
    }


def test_human_cut_keeps_failure():
    payload = review()
    finding = payload["evidence"][-1]["findings"][0]
    assert _require_human_cut_review(payload) == [
        {"kind": "watch", "findingHash": content_hash(finding)}
    ]
    assert payload["state"] == payload["evidence"][-1]["status"] == "fail"


@pytest.mark.parametrize("index", [0, 1, 2])
def test_human_cut_never_waives_technical_failure(index):
    payload = review()
    payload["evidence"][index]["status"] = "fail"
    with pytest.raises(ValueError):
        _require_human_cut_review(payload)


@pytest.mark.parametrize(
    "change",
    [
        {"coverage": {}},
        {"status": "blocked"},
        {"findings": []},
        {"policy": {}},
    ],
)
def test_human_cut_requires_real_complete_review(change):
    payload = review()
    payload["evidence"][-1].update(change)
    with pytest.raises(ValueError):
        _require_human_cut_review(payload)


@pytest.mark.parametrize(
    "change",
    [
        {"category": "privacy"},
        {"category": "technical"},
        {"category": "rights"},
        {"category": "factual-risk"},
        {"classification": "technical"},
        {"evidenceKind": "waveform"},
        {"requiresHuman": True, "status": "needs-human"},
        {"requiresHuman": True},
        {"severity": "unknown"},
        {"message": ""},
    ],
)
def test_human_cut_rejects_non_editorial_or_incomplete_findings(change):
    payload = review()
    payload["evidence"][-1]["findings"][0].update(change)
    with pytest.raises(ValueError, match="editorial"):
        _require_human_cut_review(payload)


def test_approval_must_cover_each_failed_finding_exactly_once():
    payload = review()
    findings = payload["evidence"][-1]["findings"]
    findings.append({**findings[0], "findingId": "g", "category": "continuity"})
    expected = _require_human_cut_review(payload)
    _require_accepted_cut_findings({"acceptedFindings": expected[::-1]}, expected)
    for accepted in (
        None,
        expected[:1],
        [expected[0], expected[0]],
        [*expected, expected[0]],
        [expected[0], {**expected[1], "kind": "transcript-analysis"}],
    ):
        with pytest.raises(ValueError, match="every exact editorial finding"):
            _require_accepted_cut_findings({"acceptedFindings": accepted}, expected)


def test_cut_transcript_gap_stays_failed_and_protected_speech_cannot_be_waived():
    payload = review()
    watch = payload["evidence"][-1]
    watch.update(status="pass", findings=[])
    watch["visionCoverageManifest"]["aggregateStatus"] = "pass"
    finding = {
        "id": "transcript-gap-0.500",
        "classification": "cut-edge",
        "message": "no transcript words cover a required cut/risk window",
    }
    payload["evidence"][3].update(status="fail", findings=[finding])
    assert (
        _resolved_review_state(payload["evidence"], [finding], checkpoint="cut-proof")
        == "fail"
    )
    assert _require_human_cut_review(payload) == [
        {"kind": "transcript-analysis", "findingHash": content_hash(finding)}
    ]
    finding.update(code="protected-speech-regression", classification="meaning")
    with pytest.raises(ValueError, match="editorial"):
        _require_human_cut_review(payload)


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        (
            {"classification": "factual", "id": "missing-term-Ana"},
            "needs-human-judgment",
        ),
        (
            {"classification": "meaning", "code": "protected-speech-regression"},
            "needs-human-judgment",
        ),
        ({"classification": "tool-error"}, "blocked"),
        ({"classification": "cut-edge", "requiresHuman": True}, "needs-human-judgment"),
    ],
)
def test_transcript_gap_preserves_other_review_blockers(other, expected):
    gap = {"id": "transcript-gap-0.500", "classification": "cut-edge"}
    findings = [gap, other]
    evidence = [{"kind": "transcript-analysis", "status": "fail", "findings": findings}]
    assert (
        _resolved_review_state(evidence, findings, checkpoint="cut-proof") == expected
    )
