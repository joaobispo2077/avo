"""Pin explicit ArtCraft intent without granting native execution authority."""

import hashlib
import json
from pathlib import Path

from .contracts import content_hash, validate_document

_SCHEMA = "avo.artcraft-profile.schema.json"
_MAX_SPEC_BYTES = 1024 * 1024
_OPERATIONS = {
    "filmcraft": {"source-linked-multisource-return": {"cli"}},
    "anicraft": {"lower-third": {"cli", "json-lines", "guided", "host-mcp"}},
    "effectcraft": {"editable-masked-lower-third": {"cli"}},
    "photocraft": {"layered-image-card": {"cli"}},
    "lightcraft": {"reusable-photo-treatment": {"cli"}},
}


def _read_document(path, root):
    if (
        not path.is_absolute()
        or not path.is_relative_to(root)
        or path.resolve() != path
    ):
        raise ValueError("ArtCraft profile and job documents must be owned local paths")
    if path.suffix.lower() != ".json" or not path.is_file():
        raise ValueError("ArtCraft references must name an owned JSON file")
    with path.open("rb") as handle:
        data = handle.read(_MAX_SPEC_BYTES + 1)
    if len(data) > _MAX_SPEC_BYTES:
        raise ValueError("ArtCraft request exceeds its document size limit")
    document = json.loads(data)
    if not isinstance(document, dict):
        raise ValueError("ArtCraft request must be a JSON object")
    return document, hashlib.sha256(data).hexdigest()


def _seal_step(root, step):
    modes = _OPERATIONS[step["app"]].get(step["operation"], ())
    if step["mode"] not in modes:
        raise ValueError("unsupported ArtCraft profile app, operation or mode")
    job = root / step["jobSpecRef"]
    _, digest = _read_document(job, root / "edit" / "artcraft")
    expected = step.get("specSha256")
    if expected is not None and digest != expected:
        raise ValueError("ArtCraft job specification differs from its declared SHA-256")
    return {**step, "specSha256": digest}


def read_profile(root, path):
    root = Path(root).resolve()
    document, _ = _read_document(Path(path), root)
    validate_document(document, _SCHEMA)
    steps = document["steps"]
    if len({step["id"] for step in steps}) != len(steps):
        raise ValueError("ArtCraft step IDs must be unique")
    return {"version": 1, "steps": [_seal_step(root, step) for step in steps]}


def require_profile_change(previous, profile, *, new_request):
    if (
        previous
        and (profile is None or previous["profileHash"] != content_hash(profile))
        and not new_request
    ):
        raise ValueError("changing a pinned ArtCraft profile requires --new-request")


def profile_status(selection):
    return {
        "requestId": selection["requestId"],
        "profileHash": selection["profileHash"],
        "steps": [
            {**step, "status": "selected"} for step in selection["profile"]["steps"]
        ],
        "execution": "not-started",
    }
