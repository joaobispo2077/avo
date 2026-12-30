"""Full raw render authority shared by master creation, approval and delivery."""

from pathlib import Path

from .contracts import validate_document
from .materialize import probe_display_dimensions


def _picture_streams(snapshot):
    if snapshot.get("layoutMode") != "placed":
        used = {segment["sourceId"] for segment in snapshot["segments"]}
        return {
            source["sourceId"]: source.get("streamMetadata", {}).get("videoStreamIndex")
            for source in snapshot["sources"]
            if source["sourceId"] in used
        }
    return _placed_picture_streams(snapshot["layout"])


def _placed_picture_streams(layout):
    enabled = {track["trackId"] for track in layout["tracks"] if track["enabled"]}
    return {
        item["sourceId"]: item["routing"]["videoStreamIndex"]
        for item in layout["placements"]
        if item["enabled"]
        and item["trackId"] in enabled
        and item["mediaKind"] == "video"
    }


def _camera_dimensions(workspace, snapshot, lock):
    streams = _picture_streams(snapshot)
    measured = {}
    for source in snapshot["sources"]:
        key = source["sourceId"]
        if key not in streams:
            continue
        fingerprint = source["fingerprint"]
        if lock is not None and lock.get("source:" + key) != fingerprint["sha256"]:
            raise ValueError(f"master requires the locked original: {key}")
        path = workspace.raw_dir / (source.get("locator") or fingerprint["locator"])
        measured[key] = probe_display_dimensions(path, streams[key])
    if not measured or measured.keys() != streams.keys():
        raise ValueError(
            "a full raw master requires the retained original video sources"
        )
    return measured


def _resolution_reason(workspace, canvas, sources):
    override = workspace.project.get("deliverable", {}).get("masterResolution")
    if override is not None:
        reason = override.get("reason")
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or any(override.get(k) != v for k, v in canvas.items())
        ):
            raise ValueError("master differs from documented delivery resolution")
        return {"resolutionReason": reason.strip()}
    if any(canvas[k] < source[k] for source in sources.values() for k in canvas):
        raise ValueError(
            "master below native camera resolution requires an explicit "
            "deliverable.masterResolution with dimensions and reason"
        )
    return {}


def _require_master_path(workspace, path):
    if Path(path).resolve().parent != workspace.raw_dir.resolve() / "edit" / "masters":
        raise ValueError("render the master directly into edit/masters")


def master_render_record(
    workspace, *, plan=None, revisions=None, contract=None, output_path
):
    """Measure retained originals before a new, uncached full-length render."""
    _require_master_path(workspace, output_path)
    if plan is not None:
        if plan["checkpoint"] != "deliver" or plan["renderProfile"] != "master":
            raise ValueError(
                "full raw render requires deliver checkpoint and master profile"
            )
        head = workspace.require_active("cmap")["headRevisionId"]
        revision = workspace.store("cmap").revision(head)
        contract = plan["output"]
        lock = plan["canonicalInputLock"]
    else:
        revision = revisions["cmap"]
        lock = None
    sources = _camera_dimensions(workspace, revision["snapshot"], lock)
    canvas = {key: contract[key] for key in ("width", "height")}
    return {
        "basis": "full-raw",
        **canvas,
        "sourceDimensions": sources,
        **_resolution_reason(workspace, canvas, sources),
    }


def _master_record(materialization):
    record = materialization.get("masterRender") or {}
    profile = materialization.get("renderProfile")
    if materialization.get("kind") == "proof-plan":
        eligible = (
            materialization.get("checkpoint") == "deliver" and profile == "master"
        )
    else:
        eligible = materialization.get("kind") == "assembly" and profile in {
            "master",
            "delivery",
        }
    if not eligible or record.get("basis") != "full-raw":
        raise ValueError("delivery requires a dedicated full raw master render")
    validate_document(record, "avo.materialization.schema.json#/$defs/masterRender")
    return record


def require_master_render(workspace, materialization, master):
    """A proof, a copy, or a legacy file without render evidence cannot be promoted."""
    record = _master_record(materialization)
    _require_master_path(workspace, master)
    if (
        Path(materialization["output"].get("locator", "")).resolve()
        != Path(master).resolve()
    ):
        raise ValueError("master must be the direct render output, never a copy")
    canvas = {key: record.get(key) for key in ("width", "height")}
    sources = record.get("sourceDimensions")
    if probe_display_dimensions(master) != canvas:
        raise ValueError(
            "encoded master dimensions differ from the recorded resolution"
        )
    reason = _resolution_reason(workspace, canvas, sources)
    if record.get("resolutionReason") != reason.get("resolutionReason"):
        raise ValueError("master resolution decision changed")
