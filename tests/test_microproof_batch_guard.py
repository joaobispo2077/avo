"""The microproof gate is published only after fresh batch dependency checks."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from avo.timeline import materialize, proof_checkpoints
from avo.timeline.contracts import ContractError, file_fingerprint


@pytest.mark.parametrize("second_window_start,reusable", [(20, True), (30, False)])
def test_two_window_cache_requires_overlap_with_one_original_video_placement(
    second_window_start, reusable
):
    windows = [
        {"startFrame": 0, "endFrameExclusive": 5},
        {
            "startFrame": second_window_start,
            "endFrameExclusive": second_window_start + 5,
        },
    ]
    placements = [
        {
            "sourceId": "one-original",
            "mediaKind": "video",
            "enabled": True,
            "outputRange": {"startFrame": start, "endFrameExclusive": end},
        }
        for start, end in ((0, 30), (30, 60))
    ]
    plan = {
        "videoGraph": {
            "operations": [
                {"kind": "source-layout", "parameters": {"placements": placements}}
            ]
        }
    }
    assert materialize._shared_video_stage(plan, windows) is reusable


@pytest.mark.parametrize("change_source", [False, True])
def test_batch_source_guard_precedes_gate_publication(
    tmp_path, monkeypatch, change_source
):
    source = tmp_path / "raw.bin"
    source.write_bytes(b"original")
    stamp = source.stat()
    plan = {
        "proofPlanId": "proof-plan-batch",
        "proofPlanHash": "a" * 64,
        "output": {"path": str(tmp_path / "full.mp4")},
        "videoGraph": {"operations": []},
        "validationPlan": {
            "microproof": [
                {"startFrame": 0, "endFrameExclusive": 30},
                {"startFrame": 60, "endFrameExclusive": 90},
            ]
        },
    }

    class Compiler:
        def require_preflight(self, *args, **kwargs):
            file_fingerprint(source)
            return {"reportHash": "b" * 64}

    def render(port, value, output, *, window):
        file_fingerprint(source)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"internal check")
        if change_source and window["startFrame"] == 60:
            source.write_bytes(b"replaced")
            os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        return {
            "status": "pass",
            "output": file_fingerprint(output),
            "graphHash": "c" * 64,
        }

    monkeypatch.setattr(materialize, "_proof_plan_value", lambda *a: (Compiler(), plan))
    monkeypatch.setattr(materialize, "_configured_proof_port", lambda *a: object())
    monkeypatch.setattr(materialize, "_proof_readiness", lambda *a: {})
    monkeypatch.setattr(materialize, "_proof_render", render)
    workspace = SimpleNamespace(timeline_dir=tmp_path / "timeline")
    request = {"workspace": workspace, "proof_plan": plan, "media_inputs": {}}
    if change_source:
        with pytest.raises(ContractError, match="changed"):
            materialize.render_proof_microproofs(**request)
        assert not list(workspace.timeline_dir.rglob("gate-*.json"))
        assert not list(workspace.timeline_dir.rglob("receipt-*.json"))
    else:
        result = materialize.render_proof_microproofs(**request)
        assert result["status"] == "pass"
        assert len(result["results"]) == 2
        assert len(list(workspace.timeline_dir.rglob("gate-*.json"))) == 1


@pytest.mark.parametrize(
    ("count", "failed_indices", "interrupt", "frame_count"),
    [
        (3, {1}, False, 20),
        (50, {3, 48}, False, 100_000),
        (52, {50, 51}, False, 100_000),
        (100, set(range(0, 100, 2)), False, 100_000),
        (50, {48}, True, 100_000),
    ],
)
def test_same_plan_resumes_only_unverified_windows(
    tmp_path, monkeypatch, count, failed_indices, interrupt, frame_count
):
    origin, spacing = (0, 5) if frame_count == 20 else (50_000, 10)
    windows = [
        {
            "startFrame": origin + index * spacing,
            "endFrameExclusive": origin + index * spacing + 1,
        }
        for index in range(count)
    ]
    plan = {
        "proofPlanId": "proof-sparse-retry",
        "proofPlanHash": "a" * 64,
        "output": {"path": str(tmp_path / "full.mp4"), "frameCount": frame_count},
        "videoGraph": {"operations": []},
        "validationPlan": {"microproof": windows},
    }
    source = tmp_path / "source.bin"
    source.write_bytes(b"original")
    failed = {windows[index]["startFrame"] for index in failed_indices}
    renders = []
    runtime = {"ffmpeg": "first"}
    scope = {"motion": "original-request"}

    class Compiler:
        def require_preflight(self, *args, **kwargs):
            file_fingerprint(source)
            return {"reportHash": "b" * 64}

    port = SimpleNamespace(proof_checkpoint_runtime=lambda: runtime)

    def render(port, value, output, *, window):
        start = window["startFrame"]
        renders.append(start)
        if start in failed:
            if interrupt:
                raise KeyboardInterrupt
            raise RuntimeError("transient window error")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(str(start).encode())
        return {"status": "pass", "output": file_fingerprint(output)}

    monkeypatch.setattr(materialize, "_proof_plan_value", lambda *a: (Compiler(), plan))
    monkeypatch.setattr(materialize, "_configured_proof_port", lambda *a: port)
    monkeypatch.setattr(materialize, "_proof_readiness", lambda *a: {})
    monkeypatch.setattr(proof_checkpoints, "proof_request_scope", lambda _: dict(scope))
    monkeypatch.setattr(materialize, "_proof_render", render)
    workspace = SimpleNamespace(timeline_dir=tmp_path / "timeline")
    request = {"workspace": workspace, "proof_plan": plan, "media_inputs": {}}
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            materialize.render_proof_microproofs(**request)
        assert not list(workspace.timeline_dir.rglob("gate-*.json"))
        assert len(list(workspace.timeline_dir.rglob("receipt-*.json"))) == 48
        expected = [item["startFrame"] for item in windows[48:]]
    else:
        first = materialize.render_proof_microproofs(**request)
        assert first["status"] == "fail"
        assert len(renders) == count
        expected = sorted(failed)
    failed.clear()
    renders.clear()
    complete = materialize.render_proof_microproofs(**request)
    assert complete["status"] == "pass"
    assert renders == expected
    materialize._require_current_microproof_gate(
        plan, complete, preflight_hash="b" * 64, workspace=workspace
    )

    renders.clear()
    replay = materialize.render_proof_microproofs(**request)
    assert not renders
    assert replay["gateHash"] == complete["gateHash"]

    stale = complete["results"][1]["output"]["locator"]
    Path(stale).write_bytes(b"tampered")
    with pytest.raises(materialize.ProofMaterializationError, match="evidence changed"):
        materialize._require_current_microproof_gate(
            plan, complete, preflight_hash="b" * 64, workspace=workspace
        )
    restored = materialize.render_proof_microproofs(**request)
    assert renders == [windows[1]["startFrame"]]
    assert restored["status"] == "pass"
    assert restored["results"][1]["output"]["locator"] != stale

    if count == 50 and not interrupt:
        renders.clear()
        scope["motion"] = "changed-request"
        with pytest.raises(
            materialize.ProofMaterializationError, match="different plan"
        ):
            materialize._require_current_microproof_gate(
                plan, restored, preflight_hash="b" * 64, workspace=workspace
            )
        scoped = materialize.render_proof_microproofs(**request)
        assert len(renders) == count
        renders.clear()
        runtime["ffmpeg"] = "patched"
        with pytest.raises(
            materialize.ProofMaterializationError, match="different plan"
        ):
            materialize._require_current_microproof_gate(
                plan,
                scoped,
                preflight_hash="b" * 64,
                workspace=workspace,
                render_port=port,
            )
        assert materialize.render_proof_microproofs(**request)["status"] == "pass"
        assert len(renders) == count

    renders.clear()
    plan["proofPlanHash"] = "d" * 64
    assert materialize.render_proof_microproofs(**request)["status"] == "pass"
    assert len(renders) == count
