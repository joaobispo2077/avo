from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from avo.cli import main
from avo.timeline.contracts import file_fingerprint
from avo.timeline.source_verification import observe_source, source_verification
from avo.timeline.workspace import TimelineWorkspace


def _source(path):
    return {"sourceId": "camera", "fingerprint": file_fingerprint(path)}


def test_fast_observes_metadata_without_opening_media(tmp_path, monkeypatch):
    path = tmp_path / "camera.mkv"
    path.write_bytes(b"before")
    original = _source(path)
    before = path.stat()
    path.write_bytes(b"edited")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (
        observe_source(tmp_path, original, mode="strict")["status"]
        == "content-mismatch"
    )

    def no_payload(*_args, **_kwargs):
        pytest.fail("fast observation opened a file")

    monkeypatch.setattr(Path, "open", no_payload)
    result = observe_source(tmp_path, original)
    assert result["status"] == "metadata-match"
    assert result["payloadBytesRead"] == 0


def test_observation_distinguishes_absence_size_and_unauthorized_override(tmp_path):
    path = tmp_path / "camera.mkv"
    path.write_bytes(b"original")
    source = _source(path)
    assert observe_source(tmp_path, source, mode="strict")["status"] == "content-match"
    assert (
        observe_source(tmp_path, source, override=tmp_path / "other" / path.name)[
            "status"
        ]
        == "metadata-mismatch"
    )
    path.write_bytes(b"short")
    assert observe_source(tmp_path, source)["status"] == "metadata-mismatch"
    path.unlink()
    assert observe_source(tmp_path, source)["status"] == "missing"
    assert observe_source(tmp_path / "other", source)["status"] == "unsafe-locator"


def test_missing_digest_never_reports_content_match(tmp_path):
    path = tmp_path / "camera.mkv"
    path.write_bytes(b"original")
    source = _source(path)
    source["fingerprint"].pop("sha256")
    assert observe_source(tmp_path, source)["status"] == "metadata-match"
    assert (
        observe_source(tmp_path, source, mode="strict")["status"] == "no-trusted-digest"
    )


def test_strict_result_does_not_certify_a_file_that_changed_during_read(
    tmp_path, monkeypatch
):
    from avo.timeline import source_verification as observer

    path = tmp_path / "camera.mkv"
    path.write_bytes(b"original")
    source = _source(path)

    def racing_read(candidate):
        result = file_fingerprint(candidate)
        candidate.write_bytes(b"replacement")
        return result

    monkeypatch.setattr(observer, "file_fingerprint", racing_read)
    assert (
        observe_source(tmp_path, source, mode="strict")["status"]
        == "changed-during-check"
    )


def test_retained_inventory_selection_and_cli_do_not_initialize(tmp_path, capsys):
    project = tmp_path / "avo.project.json"
    project.write_text(json.dumps({"rawDir": str(tmp_path), "provider": "bishop"}))
    assert main(["sync", "source-check", "--project", str(project)]) == 0
    assert (
        json.loads(capsys.readouterr().out)["sourceVerification"]["status"]
        == "no-baseline"
    )
    assert not (tmp_path / "edit").exists()
    workspace = TimelineWorkspace.from_project(project)
    with pytest.raises(ValueError, match="unknown source"):
        source_verification(workspace, source_ids=["unknown"])
