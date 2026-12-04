from pathlib import Path

import pytest

from avo.timeline.proof_checkpoints import ProofCheckpoint, proof_request_scope
from avo.timeline.store import StoreError


def test_checkpoints_survive_reopen_and_separate_exact_scopes(tmp_path):
    root = tmp_path / "checks"
    basis = {"plan": "p1", "window": [20, 30], "candidate": "first"}
    unit = ProofCheckpoint(root, basis)
    assert unit.load() is None
    with unit.claim():
        unit.save({"status": "pass", "frames": [20, 29]})
    assert ProofCheckpoint(root, dict(reversed(list(basis.items())))).load() == {
        "status": "pass",
        "frames": [20, 29],
    }
    assert ProofCheckpoint(root, {**basis, "plan": "p2"}).load() is None
    assert ProofCheckpoint(root, {**basis, "candidate": "next"}).load() is None


def test_invalid_receipt_is_not_a_pass_and_replacement_keeps_history(tmp_path):
    unit = ProofCheckpoint(tmp_path, {"plan": "exact"})
    with unit.claim():
        first = unit.save({"status": "pass", "revision": 1})
    first.write_text('{"result":{"status":"pass","revision":9}}', encoding="utf-8")
    assert unit.load() is None
    with unit.claim():
        assert not unit.begin_dispatch()
        second = unit.save({"status": "pass", "revision": 2})
    assert first != second and first.exists()
    assert unit.load() == {"status": "pass", "revision": 2}


def test_dispatch_is_fenced_by_durable_state_and_budget(tmp_path):
    unit = ProofCheckpoint(tmp_path, {"candidate": "a", "pass": "risk"})
    with unit.claim():
        assert unit.dispatch_attempts == 0
        assert unit.begin_dispatch(max_attempts=2)
        unit.finish_dispatch()  # A known response that did not pass validators.
        assert unit.begin_dispatch(max_attempts=2)
    retry = ProofCheckpoint(tmp_path, {"candidate": "a", "pass": "risk"})
    with retry.claim():
        assert retry.dispatch_pending
        assert retry.dispatch_attempts == 2
        assert not retry.begin_dispatch(max_attempts=3)
        with pytest.raises(StoreError, match="own"):
            retry.finish_dispatch()
    other = ProofCheckpoint(tmp_path, {"candidate": "b", "pass": "risk"})
    with other.claim():
        assert other.begin_dispatch(max_attempts=1)
        other.finish_dispatch()
        assert not other.begin_dispatch(max_attempts=1)


def test_settled_result_survives_crash_before_dispatch_mark_is_cleared(tmp_path):
    unit = ProofCheckpoint(tmp_path, {"check": "paid"})
    with unit.claim():
        assert unit.begin_dispatch()
        unit.save({"status": "pass"})
    resumed = ProofCheckpoint(tmp_path, {"check": "paid"})
    with resumed.claim():
        assert resumed.load() == {"status": "pass"}
        assert not resumed.begin_dispatch()


def test_claim_required_for_checkpoint_writes(tmp_path):
    unit = ProofCheckpoint(tmp_path, {"check": "proof"})
    with pytest.raises(StoreError, match="own"):
        unit.save({"status": "pass"})
    with pytest.raises(StoreError, match="own"):
        unit.begin_dispatch()


def test_request_scope_is_stable_when_no_pipeline_request_is_bound(tmp_path):
    class Workspace:
        pipeline_run_path = tmp_path / "not-created.json"

    assert proof_request_scope(Workspace()) == {}
    assert proof_request_scope(None) == {}
    assert not Path(Workspace.pipeline_run_path).exists()


def test_deleted_head_cannot_repeat_a_settled_paid_request(tmp_path):
    unit = ProofCheckpoint(tmp_path, {"check": "charged"})
    with unit.claim():
        assert unit.begin_dispatch()
        unit.save({"status": "pass"})
        unit.finish_dispatch()
        (unit.directory / "head.json").unlink()
        assert unit.load() is None
        assert not unit.begin_dispatch()
