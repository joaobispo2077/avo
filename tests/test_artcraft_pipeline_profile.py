from __future__ import annotations

import json

import pytest

from avo.cli import main
from avo.timeline.artcraft_profile import read_profile


def _project(tmp_path):
    project = tmp_path / "avo.project.json"
    project.write_text(
        json.dumps({"provider": "bishop", "videoId": "demo", "rawDir": str(tmp_path)})
    )
    job = tmp_path / "edit" / "artcraft" / "requests" / "opening.json"
    job.parent.mkdir(parents=True)
    job.write_text("{}")
    profile = tmp_path / "profile.json"
    spec = {
        "version": 1,
        "steps": [
            {
                "id": "opening",
                "app": "anicraft",
                "operation": "lower-third",
                "mode": "cli",
                "required": True,
                "jobSpecRef": job.relative_to(tmp_path).as_posix(),
            }
        ],
    }
    profile.write_text(json.dumps(spec))
    return project, profile, job, spec


def test_does_not_promote_unsealed_or_unknown_roles(tmp_path):
    _, profile, _, spec = _project(tmp_path)
    assert read_profile(tmp_path, profile)["steps"][0]["specSha256"]
    spec["steps"][0]["operation"] = "unregistered"
    profile.write_text(json.dumps(spec))
    with pytest.raises(ValueError, match="operation"):
        read_profile(tmp_path, profile)


def test_pinned_profile_is_explicit_and_does_not_execute(tmp_path, capsys):
    project, profile, job, _ = _project(tmp_path)
    base = ["pipeline", "run", "--project", str(project)]
    assert main(base) == 0
    assert "artcraft" not in json.loads(capsys.readouterr().out)
    assert main([*base, "--artcraft-profile", str(profile)]) == 0
    pinned = json.loads(capsys.readouterr().out)["artcraft"]
    assert pinned["steps"][0]["status"] == "selected"
    job.write_text('{"changed": true}')
    assert main(base) == 0
    assert json.loads(capsys.readouterr().out)["artcraft"] == pinned
    assert main([*base, "--artcraft-profile", str(profile)]) != 0
    capsys.readouterr()
    assert main([*base, "--no-artcraft-profile", "--new-request"]) == 0
    assert "artcraft" not in json.loads(capsys.readouterr().out)
