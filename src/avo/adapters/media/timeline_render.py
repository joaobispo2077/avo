"""Render a generated EDL projection through the AVO ffmpeg pipeline."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

from avo.timeline.contracts import content_hash, file_fingerprint

_MODE_BY_DIMENSIONS = {
    (1280, 720): "--draft",
    (1920, 1080): "--preview",
    (3840, 2160): "--youtube-4k",
}
_YOUTUBE_4K_PROFILES = {"4k", "master-4k", "youtube-4k", "youtube_4k"}


def _render_mode_args(
    profile: str,
    render_contract: dict[str, Any] | None,
) -> list[str]:
    """Map a render contract or profile name to one avo.render mode flag."""
    dimensions = (
        (
            int(render_contract.get("width") or 0),
            int(render_contract.get("height") or 0),
        )
        if render_contract
        else None
    )
    if dimensions:
        mode = _MODE_BY_DIMENSIONS.get(dimensions)
        if mode is None:
            raise RuntimeError(
                "unsupported render contract dimensions: "
                f"{dimensions[0]}x{dimensions[1]}"
            )
        return [mode]
    if profile == "draft":
        return ["--draft"]
    if profile == "preview":
        return ["--preview"]
    if profile in _YOUTUBE_4K_PROFILES:
        return ["--youtube-4k"]
    return []


def _reject_contract_mismatch(
    media: dict[str, Any] | None,
    render_contract: dict[str, Any] | None,
) -> None:
    """Fail when probed picture geometry disagrees with the render contract."""
    if render_contract and media:
        expected_fps = float(render_contract["frameRate"]["num"]) / float(
            render_contract["frameRate"]["den"]
        )
        tolerance = float(render_contract["frameRate"].get("tolerance") or 0)
        mismatches = [
            field
            for field in ("width", "height")
            if int(media[field]) != int(render_contract[field])
        ]
        if abs(float(media["frameRate"]) - expected_fps) > tolerance:
            mismatches.append("frameRate")
        if mismatches:
            raise RuntimeError(
                "rendered output does not match render contract: "
                + ", ".join(mismatches)
            )


class TimelineRenderAdapter:
    """TimelineRenderPort: projection JSON in, hash-bound media out."""

    def __init__(
        self, *, proof_executor: Any | None = None, generated_asset_validator=None
    ) -> None:
        if proof_executor is None:
            from .proof_executor import execute_ffmpeg_proof

            proof_executor = execute_ffmpeg_proof
        self.proof_executor = proof_executor
        self.generated_asset_validator = generated_asset_validator
        self.camera_environment = None

    def for_proof_plan(self, workspace, proof_plan):
        """Compose fresh source/runtime checks at the existing adapter seam."""
        port = self
        if any(
            (operation.get("parameters") or {}).get("generatedAssetRef")
            for operation in proof_plan.get("videoGraph", {}).get("operations", [])
        ):
            from avo.proof_composition import create_generated_asset_validator

            port = TimelineRenderAdapter(
                proof_executor=self.proof_executor,
                generated_asset_validator=create_generated_asset_validator(workspace),
            )
        if not proof_plan.get("validationPlan", {}).get("cutting", {}).get("required"):
            return port
        from .cutting_preview import CuttingPreviewAdapter

        return CuttingPreviewAdapter(workspace, render_port=port)

    def proof_tool_readiness(self, proof_plan: dict[str, Any]) -> dict[str, Any]:
        self.camera_environment = None
        adapters = {
            str(item.get("adapterId") or "").casefold()
            for item in proof_plan.get("implementationRefs") or []
        }
        readiness = {
            "ffmpeg": shutil.which("ffmpeg") is not None,
            "hyperframes": (
                shutil.which("hyperframes") is not None
                if any("hyperframes" in item for item in adapters)
                else True
            ),
            "proof-plan-executor": self.proof_executor is not None,
        }
        readiness.update(self._generated_readiness(proof_plan))
        if any(
            operation.get("kind") == "camera-transform"
            for operation in proof_plan.get("videoGraph", {}).get("operations", [])
        ):
            try:
                from .camera_provenance import camera_render_provenance

                self.camera_environment = camera_render_provenance(proof_plan)[
                    "environmentHash"
                ]
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                readiness["camera-runtime"] = False
            else:
                readiness["camera-runtime"] = True
                readiness["cameraEnvironmentHash"] = self.camera_environment
        return readiness

    def proof_checkpoint_runtime(self):
        """Observe executable bytes only when checking durable proof progress."""
        from .camera_provenance import _runtime_binary
        from .proof_executor import execute_ffmpeg_proof

        if self.proof_executor is not execute_ffmpeg_proof:
            return None
        result = {}
        for name in ("ffmpeg", "ffprobe"):
            executable = shutil.which(name)
            if executable is None:
                return None
            path = Path(executable).resolve()
            try:
                result[name] = {"path": str(path), **_runtime_binary(path)}
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                return None
        return result

    def _generated_readiness(self, proof_plan):
        readiness = {}
        for operation in proof_plan.get("videoGraph", {}).get("operations", []):
            parameters = operation.get("parameters") or {}
            reference = parameters.get("generatedAssetRef")
            if reference:
                key = "generated:" + reference["assetId"]
                try:
                    if self.generated_asset_validator is None:
                        raise ValueError("Generated asset validator is not configured")
                    self.generated_asset_validator(
                        reference,
                        parameters["inputLockRef"],
                        proof_plan["canonicalInputLock"],
                    )
                    readiness[key] = True
                except (OSError, ValueError, RuntimeError):
                    readiness[key] = False
        return readiness

    def render_proof_plan(
        self,
        proof_plan: dict[str, Any],
        output: Path,
        *,
        window: dict[str, int] | None,
    ) -> dict[str, Any]:
        """Pass the immutable operation/event graph to one registered executor."""
        from avo.timeline.contracts import (
            document_hash_excluding,
            validate_proof_plan_document,
        )

        validate_proof_plan_document(proof_plan)
        if proof_plan.get("proofPlanHash") != document_hash_excluding(
            proof_plan, "proofPlanHash"
        ):
            raise RuntimeError("ProofPlan hash mismatch")
        if self.proof_executor is None:
            raise RuntimeError("ProofPlan execution backend is not configured")
        execution = {
            "proofPlanId": proof_plan["proofPlanId"],
            "proofPlanHash": proof_plan["proofPlanHash"],
            "videoGraph": deepcopy(proof_plan["videoGraph"]),
            "audioGraph": deepcopy(proof_plan["audioGraph"]),
            "events": deepcopy(proof_plan["events"]),
            "implementationRefs": deepcopy(proof_plan["implementationRefs"]),
            "output": deepcopy(proof_plan["output"]),
            "renderProfile": proof_plan["renderProfile"],
            "canonicalInputLock": deepcopy(proof_plan["canonicalInputLock"]),
            "lineagePolicy": deepcopy(proof_plan["lineagePolicy"]),
            "window": deepcopy(window),
        }
        if proof_plan["schemaVersion"] == "2.0.0":
            execution["schemaVersion"] = proof_plan["schemaVersion"]
            execution["requiredReaderCapabilities"] = deepcopy(
                proof_plan["requiredReaderCapabilities"]
            )
        for key in ("sourceAssemblyPolicy", "importOriginRef", "checkpoint"):
            if key in proof_plan:
                execution[key] = deepcopy(proof_plan[key])
        graph_hash = content_hash(
            {
                key: execution[key]
                for key in (
                    "videoGraph",
                    "audioGraph",
                    "events",
                    "implementationRefs",
                )
            }
        )
        if self.generated_asset_validator is None:
            result = self.proof_executor(execution, Path(output))
        else:
            result = self.proof_executor(
                execution,
                Path(output),
                generated_asset_validator=self.generated_asset_validator,
            )
        if not isinstance(result, dict):
            raise RuntimeError("ProofPlan executor returned an invalid result")
        self._require_camera_environment(result)
        return {
            **result,
            "graphHash": graph_hash,
            "proofPlanHash": proof_plan["proofPlanHash"],
            "window": deepcopy(window),
        }

    def _require_camera_environment(self, result):
        if (
            self.camera_environment is not None
            and ((result.get("producer") or {}).get("camera") or {}).get(
                "environmentHash"
            )
            != self.camera_environment
        ):
            raise RuntimeError("Camera rendering environment differs from preflight")

    def render(self, projection: Path, output: Path, **request: Any) -> dict[str, Any]:
        from avo.adapters.media.audio_tracks import compile_continuous_audio_graph
        from avo.render import main as render_main

        projection = Path(projection)
        output = Path(output)
        profile = str(
            request.get("profile") or request.get("render_profile") or "draft"
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        audio_graph = request.get("audio_graph")
        compiled_audio = None
        if audio_graph is not None:
            compiled_audio = compile_continuous_audio_graph(
                audio_graph.get("nodes") or [],
                audio_graph.get("operations") or [],
                sample_rate=int(audio_graph.get("sampleRate") or 48_000),
            )
        render_contract = request.get("render_contract")
        argv = [
            "avo.render",
            str(projection),
            "-o",
            str(output),
            "--no-subtitles",
            *_render_mode_args(profile, render_contract),
        ]
        previous = sys.argv
        try:
            sys.argv = argv
            render_main()
        except SystemExit as exc:
            if exc.code not in (0, None):
                raise RuntimeError(f"timeline render failed: {output}") from exc
        finally:
            sys.argv = previous
        fingerprint = file_fingerprint(output)
        media = self._probe_output(output) if render_contract else None
        _reject_contract_mismatch(media, render_contract)
        return {
            "status": "pass",
            "output": {**fingerprint, "locator": str(output)},
            "path": str(output),
            "renderProfile": profile,
            "renderContractHash": (
                content_hash(render_contract) if render_contract is not None else None
            ),
            "producer": {"name": "avo.render", "version": "1"},
            "media": media,
            "audioGraphHash": (
                compiled_audio["graphHash"] if compiled_audio is not None else None
            ),
            "audioEncodeCount": 1 if compiled_audio is not None else None,
        }

    @staticmethod
    def _probe_output(path: Path) -> dict[str, Any]:
        probe = json.loads(
            subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height,r_frame_rate",
                    "-of",
                    "json",
                    str(path),
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        stream = (probe.get("streams") or [None])[0]
        if not stream:
            raise RuntimeError(f"rendered output has no video stream: {path}")
        numerator, denominator = str(stream["r_frame_rate"]).split("/", 1)
        return {
            "width": int(stream["width"]),
            "height": int(stream["height"]),
            "frameRate": float(numerator) / float(denominator),
        }
