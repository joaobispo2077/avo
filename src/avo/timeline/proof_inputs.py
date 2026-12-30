"""Reopen source bindings in a frozen native proof for preflight verification."""

from pathlib import Path

from . import materialize
from .materialize import (
    _audio_descriptor_origin,
    _locked_audio_trim_source,
    _proof_source_path,
    _required_proof_sources,
)


def _assembly_source_locator(key, item, expected):
    if (
        not isinstance(item, dict)
        or set(item) != {"locator", "sha256", "sizeBytes"}
        or item["sha256"] != expected
        or not isinstance(item["locator"], str)
        or not item["locator"]
        or type(item["sizeBytes"]) is not int
        or item["sizeBytes"] <= 0
    ):
        raise ValueError(f"invalid locked assembly fingerprint: {key}")
    return item["locator"]


def _assembly_source(key, item, expected, forbidden, raw_dir):
    path = _proof_source_path(raw_dir, _assembly_source_locator(key, item, expected))
    if (
        any(part.casefold() in forbidden for part in path.parts)
        or not path.is_file()
        or path.stat().st_size != item["sizeBytes"]
    ):
        raise ValueError(f"invalid assembly source: {key}")
    return {"path": path, "mediaClass": "source", "ancestry": []}


def _assembly_inputs(operation, required, lock, forbidden, raw_dir):
    """Reopen fingerprint-only originals. Preflight hashes the actual bytes."""
    if not operation["kind"].endswith("-assembly"):
        return
    sources = operation["parameters"].get("sources", {})
    for key in required.intersection(operation.get("inputs", [])):
        if key not in sources:
            continue
        yield (
            key,
            _assembly_source(
                key, sources[key], lock["source:" + key], forbidden, raw_dir
            ),
        )


def _merge_source(inputs, key, source):
    existing = inputs.setdefault(key, source)
    if {**existing, "path": Path(existing["path"]).resolve()} != source:
        raise ValueError(f"source ID conflicts with canonical input: {key}")


def _original_trim_origin(descriptor, forbidden):
    origin = _audio_descriptor_origin(descriptor)
    if (
        not origin
        or origin["mediaClass"] != "source"
        or origin["ancestry"] != []
        or any(part.casefold() in forbidden for part in origin["path"].parts)
    ):
        return None
    return origin


def review_proof_media_inputs(workspace, plan):
    inputs = materialize.canonical_proof_media_inputs(workspace, plan)
    if plan["checkpoint"] == "cut-proof":
        return inputs

    required = _required_proof_sources(plan)
    lock = plan["canonicalInputLock"]
    forbidden = plan.get("lineagePolicy", {}).get("prohibitedMediaClasses", ())
    described_ids = set()
    originals_by_hash = {}
    for name in ("videoGraph", "audioGraph"):
        for operation in plan.get(name, {}).get("operations", []):
            for key, source in _assembly_inputs(
                operation, required, lock, forbidden, workspace.raw_dir
            ):
                _merge_source(inputs, key, source)
            if operation["kind"] != "trim":
                continue
            value = _locked_audio_trim_source(
                operation["parameters"], required, lock, workspace.raw_dir
            )
            if value is None:
                continue
            source_id, descriptor = value
            described_ids.add(source_id)
            origin = _original_trim_origin(descriptor, forbidden)
            if origin is None:
                continue
            _merge_source(inputs, source_id, origin)
            digest = descriptor["sha256"]
            originals_by_hash.setdefault(digest, {})[origin["path"]] = origin

    # A recut can retain an unused ID for the same original.
    for source_id in required - inputs.keys() - described_ids:
        origins = originals_by_hash.get(lock["source:" + source_id], {})
        if len(origins) == 1:
            inputs[source_id] = next(iter(origins.values()))
    return inputs


def _master_graph_sources(plan):
    for graph in ("videoGraph", "audioGraph"):
        for operation in plan[graph]["operations"]:
            parameters = operation["parameters"]
            if operation["kind"] == "trim" and not parameters.get("generatedAudioRef"):
                yield parameters
            elif operation["kind"] == "source-layout":
                yield from parameters["placements"]


def _require_master_graph_source(source_id, source, observed):
    if (
        source.get("mediaClass") != "source"
        or source.get("ancestry", []) != []
        or source.get("sha256") != observed.get("sha256")
        or not source.get("locator")
        or Path(source["locator"]).resolve() != Path(observed["locator"])
    ):
        raise ValueError(
            f"Master source {source_id} differs from its locked original: "
            f"{source.get('locator')}"
        )


def _require_master_origin(source_id, observed, origin):
    if (
        origin is None
        or origin["mediaClass"] not in {"source", "generated-asset"}
        or origin["ancestry"] != []
        or Path(origin["path"]).resolve() != Path(observed["locator"])
    ):
        raise ValueError(
            f"Master source {source_id} lacks an exact original binding: "
            f"{observed['locator']}"
        )


def require_master_source_bindings(workspace, plan, fingerprints):
    """Compare actual render descriptors with both canonical and preflight inputs."""
    canonical = materialize.canonical_proof_media_inputs(workspace, plan)
    described = set()
    for item in _master_graph_sources(plan):
        if item.get("mediaKind") == "title" or "source" not in item:
            continue
        source_id = item["sourceId"]
        _require_master_graph_source(
            source_id, item["source"], fingerprints.get(source_id) or {}
        )
        described.add(source_id)
    for source_id, observed in fingerprints.items():
        origin = canonical.get(source_id)
        if origin is None and source_id in described:
            continue
        _require_master_origin(source_id, observed, origin)
