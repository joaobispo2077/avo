"""Delivery authority is separate from editorial judgement and preview quality."""

from types import SimpleNamespace

import pytest

from avo.timeline import master_render
from avo.timeline.approval_service import _require_human_proof_binding
from avo.timeline.contracts import file_fingerprint


@pytest.fixture
def setup_master(tmp_path, monkeypatch):
    canvas = {"width": 1920, "height": 1080}
    camera = {"width": 3840, "height": 2160}
    path = tmp_path / "edit" / "masters" / "v001.mp4"
    path.parent.mkdir(parents=True)
    original = tmp_path / "camera.mov"
    original.write_bytes(b"camera original")
    snapshot = {
        "sources": [{"sourceId": "camera", "fingerprint": file_fingerprint(original)}],
        "segments": [{"sourceId": "camera"}],
    }
    workspace = SimpleNamespace(raw_dir=tmp_path, project={})
    monkeypatch.setattr(
        master_render,
        "probe_display_dimensions",
        lambda media, index=None: camera if media == original else canvas,
    )
    kwargs = {
        "contract": canvas.copy(),
        "output_path": path,
        "revisions": {"cmap": {"snapshot": snapshot}},
    }
    return workspace, kwargs, canvas


def test_lower_canvas_needs_a_matching_documented_decision_and_final_probe(
    setup_master,
):
    ws, kwargs, encoded = setup_master
    with pytest.raises(ValueError, match="native camera"):
        master_render.master_render_record(ws, **kwargs)
    override = {"width": 1280, "height": 720, "reason": "Contract specifies HD"}
    ws.project["deliverable"] = {"masterResolution": override}
    with pytest.raises(ValueError, match="documented delivery"):
        master_render.master_render_record(ws, **kwargs)
    override.update(encoded)
    record = master_render.master_render_record(ws, **kwargs)
    assert record["sourceDimensions"]["camera"] == {"width": 3840, "height": 2160}
    assert record["resolutionReason"] == override["reason"]
    master = kwargs["output_path"]
    master.write_bytes(b"fresh full encode")
    receipt = {
        "kind": "assembly",
        "renderProfile": "delivery",
        "masterRender": record,
        "output": file_fingerprint(master),
    }
    master_render.require_master_render(ws, receipt, master)
    encoded["height"] = 720
    with pytest.raises(ValueError, match="encoded master dimensions"):
        master_render.require_master_render(ws, receipt, master)


@pytest.mark.parametrize(
    "checkpoint, profile",
    [
        ("pre-master", "master"),
        ("deliver", "review"),
        ("motion-proof", "master"),
    ],
)
def test_human_final_validator_rejects_proof_before_binding_dependencies(
    checkpoint, profile
):
    with pytest.raises(ValueError, match="full raw"):
        _require_human_proof_binding(
            None, {"checkpoint": checkpoint, "renderProfile": profile}, {}
        )


def test_master_cannot_be_a_relocated_copy_or_an_old_assembly(setup_master):
    ws, kwargs, _ = setup_master
    kwargs["contract"] = {"width": 3840, "height": 2160}
    record = master_render.master_render_record(ws, **kwargs)
    path = kwargs["output_path"]
    path.write_bytes(b"immutable master")
    duplicate = path.with_name("copy.mp4")
    duplicate.write_bytes(path.read_bytes())
    receipt = {
        "kind": "assembly",
        "renderProfile": "master",
        "output": file_fingerprint(path),
    }
    with pytest.raises(ValueError, match="full raw"):
        master_render.require_master_render(ws, receipt, path)
    with pytest.raises(ValueError, match="never a copy"):
        master_render.require_master_render(
            ws, {**receipt, "masterRender": record}, duplicate
        )
