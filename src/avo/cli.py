"""AVO core command-line entry points backed by timeline application services."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from avo.proof_composition import (
    create_motion_materializer,
    create_timeline_render_port,
    probe_audio_sample_rate,
)
from avo.timeline.lifecycle import (
    LifecycleError,
    PipelineRunStore,
    PipelineState,
    TransitionFacts,
)
from avo.timeline.store import StoreError
from avo.timeline.workspace import TimelineWorkspace, WorkspaceError


def _project_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--video-id", default="")
    parser.add_argument("--json", action="store_true", dest="as_json")


def _watch_policy_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--watch-whisper-model")
    parser.add_argument("--watch-device")
    parser.add_argument("--watch-max-frames", type=int)
    parser.add_argument("--watch-repair-max-frames", type=int)
    parser.add_argument("--watch-analysis-attempts", type=int)
    parser.add_argument("--watch-tool-attempts", type=int)
    parser.add_argument("--watch-working-directory")
    parser.add_argument("--watch-format")
    parser.add_argument("--watch-language")
    parser.add_argument("--watch-acceptance-criterion", action="append")
    parser.add_argument("--watch-risk-note", action="append")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="avo")
    sub = parser.add_subparsers(dest="command", required=True)

    from avo.library_cli import configure as configure_library

    configure_library(sub)

    from avo.sfx_cli import configure as configure_sfx

    configure_sfx(sub)

    from avo.preparation_cli import configure as configure_preparation

    configure_preparation(sub)

    from avo.timeline_export_cli import configure as configure_timeline_export

    configure_timeline_export(sub)

    from avo.costs_cli import configure as configure_costs
    from avo.costs_cli import cost_context_argument

    configure_costs(sub)

    from avo.breathing import configure_parser

    configure_parser(sub.add_parser("breathing"))

    from avo.direction_cli import configure as configure_direction

    configure_direction(sub)

    from avo.timeline_import_cli import configure as configure_timeline_import

    configure_timeline_import(sub)

    from avo.artcraft_cli import configure as configure_artcraft

    configure_artcraft(sub)

    _trim_parser(sub)

    pipeline = sub.add_parser("pipeline")
    pipeline_sub = pipeline.add_subparsers(dest="pipeline_command", required=True)
    for name in ("run", "status", "verify-commands"):
        item = pipeline_sub.add_parser(name)
        _project_arg(item)
        _add_pipeline_entry_args(item, name)
    pipeline_work = pipeline_sub.add_parser("work-decide")
    _project_arg(pipeline_work)
    pipeline_work.add_argument("--request", type=Path, required=True)
    pipeline_work.add_argument("--request-sha256", help=argparse.SUPPRESS)
    pipeline_resume = pipeline_sub.add_parser("resume")
    _project_arg(pipeline_resume)
    pipeline_resume.add_argument("--actor", required=True)
    pipeline_resume.add_argument("--reason", required=True)
    pipeline_resume.add_argument("--recovery-event", required=True)
    pipeline_resume.add_argument("--cost-context", type=cost_context_argument)
    pipeline_stage = pipeline_sub.add_parser("stage")
    _project_arg(pipeline_stage)
    pipeline_stage.add_argument("--stage", required=True)
    pipeline_stage.add_argument("--payload", type=Path)
    pipeline_stage.add_argument("--actor", default="avo.pipeline")
    pipeline_stage.add_argument("--reason", default="")
    pipeline_adopt = pipeline_sub.add_parser("adopt-delivery")
    _project_arg(pipeline_adopt)
    pipeline_adopt.add_argument("--approval", type=Path, required=True)
    pipeline_adopt.add_argument("--regression", type=Path)
    pipeline_adopt.add_argument("--actor", required=True)
    pipeline_adopt.add_argument("--reason", required=True)
    human_adopt = pipeline_sub.add_parser("adopt-human-final-delivery")
    _project_arg(human_adopt)
    human_adopt.add_argument("--human-final-disposition", type=Path, required=True)
    human_adopt.add_argument("--actor", required=True)
    human_adopt.add_argument("--reason", required=True)
    human_adopt.add_argument("--archive", action="store_true")

    timeline = sub.add_parser("timeline")
    timeline_sub = timeline.add_subparsers(dest="timeline_command", required=True)
    for name in ("init", "status", "validate"):
        item = timeline_sub.add_parser(name)
        _project_arg(item)
    resume = timeline_sub.add_parser("resume")
    _project_arg(resume)
    resume.add_argument("--actor", required=True)
    resume.add_argument("--reason", required=True)
    resume.add_argument("--recovery-event", required=True)

    sync = sub.add_parser("sync")
    sync_sub = sync.add_subparsers(dest="sync_command", required=True)
    inventory = sync_sub.add_parser("inventory")
    _project_arg(inventory)
    inventory.add_argument("--source", type=Path, action="append", required=True)
    source_check = sync_sub.add_parser("source-check")
    _project_arg(source_check)
    source_check.add_argument("--source-id", action="append", default=[])
    source_check.add_argument("--integrity", choices=("fast", "strict"), default="fast")
    calibrate = sync_sub.add_parser("calibrate")
    _project_arg(calibrate)
    calibrate.add_argument(
        "--kind",
        choices=("constant-offset", "linear-drift", "piecewise", "not-applicable"),
        required=True,
    )
    calibrate.add_argument("--picture", type=Path)
    calibrate.add_argument("--audio", type=Path)
    calibrate.add_argument("--picture-stream", default="v:0")
    calibrate.add_argument("--audio-stream", default="a:0")
    calibrate.add_argument("--channel", type=int, action="append", default=[0])
    calibrate.add_argument("--offset-ms", type=int, default=0)
    calibrate.add_argument("--tolerance-ms", type=int, default=20)
    calibrate.add_argument("--sample", action="append", default=[])
    calibrate.add_argument("--control-point", action="append", default=[])
    calibrate.add_argument("--rate-num", type=int, default=1)
    calibrate.add_argument("--rate-den", type=int, default=1)
    calibrate.add_argument("--source", type=Path, action="append", default=[])
    calibrate.add_argument("--actor", required=True)
    calibrate.add_argument("--reason", required=True)
    validate_sync = sync_sub.add_parser("validate")
    _project_arg(validate_sync)
    decide_sync = sync_sub.add_parser("decide")
    _project_arg(decide_sync)
    decide_sync.add_argument(
        "--decision",
        choices=("approved", "rejected", "changes-requested"),
        required=True,
    )
    decide_sync.add_argument("--candidate-sha256", required=True)
    decide_sync.add_argument("--evidence-sha256", required=True)
    decide_sync.add_argument("--actor", required=True)
    decide_sync.add_argument("--reason", required=True)

    animation = sub.add_parser("animation")
    animation_sub = animation.add_subparsers(dest="animation_command", required=True)
    _add_motion_preferences(animation_sub)
    _add_code_drawn_commands(animation_sub)
    materialize_animation = animation_sub.add_parser("materialize")
    _project_arg(materialize_animation)
    materialize_animation.add_argument("--instance-id", required=True)
    materialize_animation.add_argument("--output", type=Path, required=True)
    author_animation = animation_sub.add_parser("author")
    _project_arg(author_animation)
    author_animation.add_argument("--strategy", type=Path, required=True)
    from avo.motion import ENGINE_IDS

    author_animation.add_argument("--motion-engine", choices=ENGINE_IDS)
    author_animation.add_argument("--actor", required=True)
    author_animation.add_argument("--reason", required=True)
    propose_animation = animation_sub.add_parser("propose")
    propose_animation.add_argument("--catalog", type=Path, required=True)
    propose_animation.add_argument("--provider", required=True)
    propose_animation.add_argument("--pattern", type=Path, required=True)
    propose_animation.add_argument("--actor", required=True)
    propose_animation.add_argument("--intent-reference", required=True)
    decide_animation = animation_sub.add_parser("decide")
    decide_animation.add_argument("--catalog", type=Path, required=True)
    decide_animation.add_argument("--provider", required=True)
    decide_animation.add_argument("--proposal", type=Path, required=True)
    decide_animation.add_argument(
        "--decision", choices=("approved", "rejected"), required=True
    )
    decide_animation.add_argument("--actor", required=True)
    decide_animation.add_argument("--reason", required=True)
    recommend_animation = animation_sub.add_parser("recommend")
    recommend_animation.add_argument("--catalog", type=Path, required=True)
    recommend_animation.add_argument("--provider", required=True)
    recommend_animation.add_argument("--diagnosis", type=Path, required=True)
    recommend_animation.add_argument("--evidence-sha256", required=True)
    reject_animation = animation_sub.add_parser("reject-recommendation")
    reject_animation.add_argument("--catalog", type=Path, required=True)
    reject_animation.add_argument("--provider", required=True)
    reject_animation.add_argument("--pattern-id", required=True)
    reject_animation.add_argument("--evidence-sha256", required=True)
    reject_animation.add_argument("--actor", required=True)
    reject_animation.add_argument("--reason", required=True)

    tracks = sub.add_parser("tracks")
    tracks_sub = tracks.add_subparsers(dest="tracks_command", required=True)
    resolve_tracks = tracks_sub.add_parser("resolve")
    _project_arg(resolve_tracks)
    resolve_tracks.add_argument("--snapshot", type=Path, required=True)
    resolve_tracks.add_argument("--actor", required=True)
    resolve_tracks.add_argument("--reason", required=True)
    inspect_tracks = tracks_sub.add_parser("inspect")
    _project_arg(inspect_tracks)
    render_tracks = tracks_sub.add_parser("render")
    _project_arg(render_tracks)
    render_tracks.add_argument("--output", type=Path, required=True)
    render_tracks.add_argument("--profile", default="preview")
    render_tracks.add_argument("--render-contract", type=Path, required=True)
    render_tracks.add_argument("--fidelity-policy", type=Path)

    bmap = sub.add_parser("bmap")
    bmap_sub = bmap.add_subparsers(dest="bmap_command", required=True)
    for operation in ("create", "revise"):
        item = bmap_sub.add_parser(operation)
        _project_arg(item)
        item.add_argument("--snapshot", type=Path, required=True)
        item.add_argument("--actor", required=True)
        item.add_argument("--reason", required=True)
    bmap_status = bmap_sub.add_parser("status")
    _project_arg(bmap_status)
    bmap_rebase = bmap_sub.add_parser("rebase")
    _project_arg(bmap_rebase)
    bmap_rebase.add_argument("--mapped-ranges", type=Path, required=True)
    bmap_rebase.add_argument("--actor", required=True)
    bmap_rebase.add_argument("--reason", required=True)

    cmap = sub.add_parser("cmap")
    cmap_sub = cmap.add_subparsers(dest="cmap_command", required=True)
    create_cmap = cmap_sub.add_parser("create")
    _project_arg(create_cmap)
    create_cmap.add_argument("--snapshot", type=Path, required=True)
    create_cmap.add_argument("--actor", required=True)
    create_cmap.add_argument("--reason", required=True)
    project_cmap = cmap_sub.add_parser("project")
    _project_arg(project_cmap)
    project_cmap.add_argument("--revision-id", required=True)
    render_cmap = cmap_sub.add_parser("render")
    _project_arg(render_cmap)
    render_cmap.add_argument("--revision-id", required=True)
    render_cmap.add_argument("--output", type=Path, required=True)
    render_cmap.add_argument("--profile", default="draft")

    review = sub.add_parser("review")
    review_sub = review.add_subparsers(dest="review_command", required=True)
    run_review = review_sub.add_parser("run")
    _project_arg(run_review)
    run_review.add_argument(
        "--checkpoint",
        default="cut-proof",
        choices=("cut-proof", "motion-proof", "pre-master", "deliver"),
    )
    run_review.add_argument("--candidate", type=Path)
    run_review.add_argument("--materialization", type=Path)
    run_review.add_argument(
        "--regression-result",
        type=Path,
        help="Bind a failed native cut review and its verified regression for human inspection",
    )
    run_review.add_argument("--dependency", action="append", default=[])
    run_review.add_argument("--window", action="append", default=[])
    run_review.add_argument("--term", action="append", default=[])
    run_review.add_argument("--name", action="append", default=[])
    run_review.add_argument("--profile", default="draft")
    run_review.add_argument(
        "--reuse-transcript",
        action="store_true",
        help="require an existing exact transcript; never start ASR",
    )
    run_review.add_argument(
        "--adoption-review",
        action="store_true",
        help="verify the union of motion, pre-master and delivery requirements",
    )
    _watch_policy_args(run_review)
    batch_review = review_sub.add_parser("batch")
    _project_arg(batch_review)
    batch_review.add_argument("--manifest", type=Path, required=True)
    batch_review.add_argument("--force", action="store_true")
    policy_review = review_sub.add_parser("policy")
    _project_arg(policy_review)
    _watch_policy_args(policy_review)
    decide_review = review_sub.add_parser("decide")
    _project_arg(decide_review)
    decide_review.add_argument(
        "--decision",
        choices=("approved", "rejected", "changes-requested"),
        required=True,
    )
    decide_review.add_argument("--revision-id", required=True)
    decide_review.add_argument("--review", type=Path, required=True)
    decide_review.add_argument("--materialization", type=Path, required=True)
    decide_review.add_argument("--actor", required=True)
    decide_review.add_argument("--reason", required=True)
    decide_review.add_argument("--human-acceptance", type=Path)
    decide_review.add_argument("--regression-result", type=Path)
    candidate_decision = review_sub.add_parser("decide-candidate")
    _project_arg(candidate_decision)
    candidate_decision.add_argument(
        "--checkpoint", choices=("motion-proof", "pre-master", "deliver"), required=True
    )
    candidate_decision.add_argument("--review", type=Path, required=True)
    candidate_decision.add_argument("--materialization", type=Path, required=True)
    candidate_decision.add_argument("--actor", required=True)
    candidate_decision.add_argument("--reason", required=True)
    candidate_decision.add_argument("--source-approval", type=Path)
    candidate_decision.add_argument("--regression", type=Path)
    candidate_decision.add_argument("--defer-snapshot", action="store_true")
    _add_human_final_decision_parser(review_sub)

    _add_delivery_subparsers(sub)

    migrate = sub.add_parser("migrate-timeline")
    migrate_sub = migrate.add_subparsers(dest="migration_command", required=True)
    for operation in ("inspect", "plan", "apply", "validate", "activate", "rollback"):
        item = migrate_sub.add_parser(operation)
        _project_arg(item)
        item.add_argument("--edl", type=Path, required=True)
        if operation in {"apply", "validate", "activate", "rollback"}:
            item.add_argument("--actor", required=True)
            item.add_argument("--reason", required=True)
        if operation == "activate":
            item.add_argument("--confirm-unknown-approvals", action="store_true")

    cleanup = sub.add_parser("cleanup")
    _add_cleanup_subparsers(cleanup)

    editlog = sub.add_parser("editlog")
    editlog_sub = editlog.add_subparsers(dest="editlog_command", required=True)
    refresh = editlog_sub.add_parser("refresh")
    refresh.add_argument("--project", type=Path, default=None)
    refresh.add_argument("--raw-dir", type=Path, dest="raw_dir", default=None)
    refresh.add_argument("--video-id", default="")
    refresh.add_argument("--json", action="store_true", dest="as_json")

    proof = sub.add_parser("proof")
    proof_sub = proof.add_subparsers(dest="proof_command", required=True)
    iteration_record = proof_sub.add_parser("iteration-record")
    _project_arg(iteration_record)
    iteration_record.add_argument("--request", type=Path, required=True)
    for name in ("component-scaffold", "component-register"):
        item = proof_sub.add_parser(name)
        _project_arg(item)
        item.add_argument("--request", type=Path, required=True)
    proof_plan = proof_sub.add_parser("plan")
    _project_arg(proof_plan)
    proof_plan.add_argument("--request", type=Path)
    proof_plan.add_argument("--iteration-id", required=True)
    proof_plan.add_argument("--output", type=Path, required=True)
    proof_plan.add_argument("--profile", required=True)
    for name in ("microproof", "build", "validate"):
        item = proof_sub.add_parser(name)
        _project_arg(item)
        item.add_argument("--proof-plan", required=True)
        item.add_argument("--media-input", action="append", default=[])
        if name == "build":
            item.add_argument("--microproof-gate")
            item.add_argument(
                "--retry",
                action="store_true",
                help="Rebuild an active unapproved initial cut proof under the same plan and request",
            )
    proof_status = proof_sub.add_parser("status")
    _project_arg(proof_status)
    proof_status.add_argument("--proof-plan")
    proof_status.add_argument("--microproof-gate")
    proof_status.add_argument("--media-input", action="append", default=[])
    proof_status.add_argument("--integrity", choices=("fast", "strict"), default="fast")

    still = sub.add_parser("still")
    still_sub = still.add_subparsers(dest="still_command", required=True)
    extract_still = still_sub.add_parser("extract")
    _project_arg(extract_still)
    extract_still.add_argument(
        "--purpose",
        choices=("thumbnail", "review", "reference", "canonical-generated-asset"),
        required=True,
    )
    extract_still.add_argument("--source-id")
    extract_still.add_argument("--source-time-num", type=int)
    extract_still.add_argument("--source-time-den", type=int)
    extract_still.add_argument("--program-frame", type=int)
    extract_still.add_argument("--frame-rate-num", type=int)
    extract_still.add_argument("--frame-rate-den", type=int)
    extract_still.add_argument("--candidate", type=Path)
    extract_still.add_argument("--candidate-frame", type=int)
    extract_still.add_argument("--candidate-state", choices=("current", "approved"))
    extract_still.add_argument("--candidate-sha256")
    extract_still.add_argument("--side", choices=("incoming", "outgoing"))
    extract_still.add_argument("--decoded-frame-index", type=int)
    extract_still.add_argument("--color-policy")
    extract_still.add_argument("--width", type=int)
    extract_still.add_argument("--format", choices=("png",), default="png")
    return parser


def _add_pipeline_entry_args(parser, operation):
    if operation == "run":
        from avo.costs_cli import cost_context_argument
        from avo.motion import ENGINE_IDS

        parser.add_argument("--motion-engine", choices=ENGINE_IDS)
        parser.add_argument("--new-request", action="store_true")
        profile = parser.add_mutually_exclusive_group()
        profile.add_argument("--artcraft-profile", type=Path)
        profile.add_argument("--no-artcraft-profile", action="store_true")
        parser.add_argument("--cost-context", type=cost_context_argument)
        parser.add_argument("--direction")
        parser.add_argument("--brief-context", type=Path)
        parser.add_argument("--direction-reference", type=Path, action="append")
        parser.add_argument("--timeline-import", type=Path)
        parser.add_argument("--import-mappings", type=Path)
        parser.add_argument("--import-declarations", type=Path)
        parser.add_argument("--import-media-root", type=Path, action="append")
        parser.add_argument("--actor", default="avo.pipeline")
        parser.add_argument("--reason", default="Stage imported timeline for review")


def _add_cleanup_subparsers(cleanup: argparse.ArgumentParser) -> None:
    cleanup_sub = cleanup.add_subparsers(dest="cleanup_command", required=True)
    for operation in ("verify", "bundle", "dry-run", "execute"):
        item = cleanup_sub.add_parser(operation)
        _project_arg(item)
        item.add_argument("--master-basename", required=True)
        if operation == "bundle":
            item.add_argument("--actor", required=True)
        if operation in {"dry-run", "execute"}:
            item.add_argument(
                "--full-paths",
                action="store_true",
                help="Include the full relative path list in JSON (debug).",
            )
        if operation == "dry-run":
            item.add_argument(
                "--session-id",
                default=None,
                help="Session id for optional --scratch-out inventory.",
            )
            item.add_argument(
                "--scratch-out",
                action="store_true",
                help="Write full inventory JSON under .avo/tmp/learndown/<session-id>/.",
            )
        if operation == "execute":
            item.add_argument(
                "--session-id",
                default=None,
                help="After successful cleanup, purge .avo/tmp/<kind>/<session-id>/ for all kinds.",
            )


def _emit(value: dict, *, as_json: bool = True) -> None:
    if as_json:
        print(
            json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, default=str)
        )
    else:
        print(value)


def _initialize_pipeline_run(pipeline, args: argparse.Namespace) -> dict:
    workspace = pipeline.workspace
    from avo.direction_cli import prepare_pipeline
    from avo.motion import inspect_motion

    selected_profile = _pipeline_artcraft_intent(pipeline, args)
    shown = inspect_motion(
        project=workspace.project_path, invocation=args.motion_engine
    )
    previous = (
        (pipeline.run_store.load().get("executionChoices") or {}).get("motion")
        if pipeline.run_store.path.is_file()
        else None
    )
    changed_explicit_engine = bool(
        args.motion_engine and previous and previous["engine"] != args.motion_engine
    )
    preparation = prepare_pipeline(args)
    result = pipeline.initialize(
        motion_selection=shown["selection"],
        new_request=args.new_request or changed_explicit_engine,
    )
    if selected_profile:
        pipeline.run_store.bind_artcraft_profile(
            selected_profile[0], new_request=args.new_request
        )
        result = pipeline.status()
    _pipeline_cost_context(workspace, result, getattr(args, "cost_context", None))
    result["briefingPreparation"] = preparation
    result["motion"] = inspect_motion(
        project=workspace.project_path, invocation=args.motion_engine
    )
    return result


def _pipeline_artcraft_intent(pipeline, args):
    path = args.artcraft_profile
    if path is None and not args.no_artcraft_profile:
        return None
    if path is None and not args.new_request:
        raise ValueError("--no-artcraft-profile requires --new-request")
    from avo.timeline.artcraft_profile import read_profile, require_profile_change

    profile = (
        read_profile(pipeline.workspace.raw_dir, path) if path is not None else None
    )
    if pipeline.run_store.path.is_file():
        existing = pipeline.run_store.load().get("executionChoices") or {}
        require_profile_change(
            existing.get("artcraft"), profile, new_request=args.new_request
        )
    return (profile,)


def _pipeline_cost_context(workspace, result, descriptor):
    from uuid import uuid4

    from avo.cost_participation import register_context
    from avo.cost_sources import collect_context
    from avo.cost_store import CostStore

    store = CostStore(workspace.raw_dir)
    identity = store.initialize(workspace.project["provider"], workspace.video_id)
    result["accountingVideoId"] = identity["accountingVideoId"]
    alias = str(result.get("runId") or workspace.video_id)
    result["costContext"] = register_context(
        store, descriptor, run_alias=alias, operation_id="pipeline:" + uuid4().hex
    )
    result["costContext"]["collection"] = collect_context(store, result["costContext"])


def _pipeline_import_requested(args):
    from avo.timeline.otio_import import ImportError

    configured = any(
        (args.import_mappings, args.import_declarations, args.import_media_root)
    )
    if not args.timeline_import:
        if configured:
            raise ImportError(
                "OTIO_INPUT_INVALID", "Import options require --timeline-import"
            )
        return False
    if args.artcraft_profile or args.no_artcraft_profile:
        raise ImportError(
            "OTIO_INPUT_INVALID",
            "ArtCraft profile and timeline import are separate choices",
        )
    if any(
        (
            args.motion_engine,
            args.new_request,
            args.direction,
            args.brief_context,
            args.direction_reference,
            args.cost_context,
        )
    ):
        raise ImportError(
            "OTIO_INPUT_INVALID",
            "Stage the timeline separately from new creative authoring, engine selection or cost setup",
        )
    return True


def _pipeline_import(pipeline, args):
    from avo.timeline_import_cli import _options_document, _report_json, create_service

    result = pipeline.prepare_timeline_import(
        create_service(args),
        args.timeline_import,
        media_roots=args.import_media_root,
        mappings=_options_document(args.import_mappings),
        declarations=_options_document(args.import_declarations),
        actor=args.actor,
        reason=args.reason,
    )
    print(_report_json(result))
    return (
        3
        if result["status"]
        in {"blocked", "awaiting-sync", "recovery-required", "stale"}
        else 0
    )


def _pipeline(args: argparse.Namespace) -> int:
    if args.pipeline_command == "work-decide":
        from avo.motion_plan_cli import run_work_decision_command

        return run_work_decision_command(args)

    return _pipeline_command(args)


def _pipeline_command(args: argparse.Namespace) -> int:
    from avo.timeline.command_registry import registry_document
    from avo.timeline.pipeline import TimelinePipeline

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    if args.pipeline_command == "run" and _pipeline_import_requested(args):
        return _pipeline_import(TimelinePipeline(workspace), args)
    pipeline = TimelinePipeline(
        workspace, motion_materializer=create_motion_materializer()
    )
    if args.pipeline_command == "run":
        result = _initialize_pipeline_run(pipeline, args)
    elif args.pipeline_command == "status":
        from avo.motion import inspect_motion

        result = pipeline.status()
        result["motion"] = inspect_motion(project=workspace.project_path)
    elif args.pipeline_command == "verify-commands":
        result = registry_document()
    elif args.pipeline_command == "resume":
        result = pipeline.resume(
            actor=args.actor,
            reason=args.reason,
            recovery_event=args.recovery_event,
        )
        _pipeline_cost_context(workspace, result, getattr(args, "cost_context", None))
    elif args.pipeline_command == "adopt-delivery":
        result = pipeline.adopt_delivery(
            approval_path=args.approval,
            regression_path=args.regression,
            actor=args.actor,
            reason=args.reason,
        )
    elif args.pipeline_command == "adopt-human-final-delivery":
        result = pipeline.adopt_human_final_delivery(
            human_final_disposition_path=args.human_final_disposition,
            actor=args.actor,
            reason=args.reason,
            archive=args.archive,
        )
    else:
        result = _advance_pipeline_stage(pipeline, args)
    _emit(result)
    return 0


def _advance_pipeline_stage(pipeline, args):
    payload = _load_json(args.payload) if args.payload else {}
    payload.setdefault("actor", args.actor)
    payload.setdefault("reason", args.reason or f"pipeline stage {args.stage}")
    if args.stage == "motion-materialize":
        return pipeline.materialize_motion(
            payload["instanceId"], output=Path(payload["output"])
        )
    else:
        return pipeline.advance(args.stage, **payload)


def _timeline(args: argparse.Namespace) -> int:
    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    if args.timeline_command == "init":
        result = workspace.initialize()
    elif args.timeline_command == "status":
        result = workspace.status()
    elif args.timeline_command == "validate":
        result = workspace.validate()
    elif args.timeline_command == "resume":
        result = PipelineRunStore(workspace.pipeline_run_path).resume(
            actor=args.actor,
            reason=args.reason,
            recovery_event=args.recovery_event,
        )
    else:  # pragma: no cover - argparse protects this
        raise WorkspaceError(f"unknown timeline operation: {args.timeline_command}")
    _emit(result, as_json=True)
    return 0


def _add_delivery_subparsers(sub: argparse._SubParsersAction) -> None:
    deliver = sub.add_parser("deliver")
    deliver_sub = deliver.add_subparsers(dest="deliver_command", required=True)
    prepare_delivery = deliver_sub.add_parser("prepare")
    _project_arg(prepare_delivery)
    prepare_delivery.add_argument("--candidate", type=Path)
    prepare_delivery.add_argument("--materialization", type=Path, required=True)
    prepare_delivery.add_argument("--master", type=Path, required=True)
    prepare_delivery.add_argument("--dependency", action="append", default=[])
    prepare_delivery.add_argument("--model", default="small")
    prepare_delivery.add_argument("--motion-review", type=Path)
    _add_existing_adoption_parser(deliver_sub, "adopt", "--review")
    _add_existing_adoption_parser(
        deliver_sub, "adopt-human-final", "--human-final-disposition"
    )
    validate_delivery = deliver_sub.add_parser("validate")
    _project_arg(validate_delivery)
    approve_delivery = deliver_sub.add_parser("approve")
    _project_arg(approve_delivery)
    approve_delivery.add_argument("--actor", required=True)
    approve_delivery.add_argument("--reason", required=True)


def _add_existing_adoption_parser(
    sub: argparse._SubParsersAction, command: str, reference_flag: str
) -> None:
    item = sub.add_parser(command)
    _project_arg(item)
    item.add_argument("--master", type=Path, required=True)
    item.add_argument("--materialization", type=Path, required=True)
    item.add_argument(reference_flag, type=Path, required=True)
    item.add_argument("--dependency", action="append", default=[])
    for suffix in ("json", "txt", "md", "srt"):
        item.add_argument(f"--transcript-{suffix}", type=Path, required=True)


def _add_human_final_decision_parser(sub: argparse._SubParsersAction) -> None:
    item = sub.add_parser("decide-human-final")
    _project_arg(item)
    for flag in (
        "--candidate",
        "--materialization",
        "--proof-plan",
        "--decision-record",
        "--source-approval",
    ):
        item.add_argument(flag, type=Path, required=True)
    item.add_argument("--dependency", action="append", default=[])
    item.add_argument("--evidence", action="append", required=True)
    item.add_argument("--actor", required=True)
    item.add_argument("--reason", required=True)


def _parse_tuple(value: str, size: int) -> tuple[int, ...]:
    try:
        result = tuple(int(item.strip()) for item in value.split(":"))
    except ValueError as exc:
        raise ValueError(f"invalid numeric tuple: {value}") from exc
    if len(result) != size:
        raise ValueError(f"expected {size} colon-separated integers: {value}")
    return result


def _sync_dispatch(args):
    if args.sync_command != "source-check":
        return _sync(args)
    from avo.timeline.source_verification import source_verification

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    _emit(
        {
            "sourceVerification": source_verification(
                workspace, mode=args.integrity, source_ids=args.source_id
            )
        }
    )
    return 0


def _sync(args: argparse.Namespace) -> int:
    from avo.adapters.media.ffprobe import FfprobeMediaAdapter
    from avo.timeline.sync_service import SyncService

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    if workspace.authority != "canonical":
        workspace.initialize()
    service = SyncService(workspace)
    adapter = FfprobeMediaAdapter()
    if args.sync_command == "inventory":
        result = adapter.inventory(args.source)
        run = PipelineRunStore(workspace.pipeline_run_path)
        state = run.load()
        if (
            state["mainState"] == PipelineState.INTAKE.value
            and state["sideState"] is None
        ):
            run.advance(
                PipelineState.SOURCES_READY,
                TransitionFacts(),
                actor="avo.sync",
                reason="raw inventory completed",
                active_refs={"rawInventory": result},
            )
    elif args.sync_command == "validate":
        result = service.validate_current()
    elif args.sync_command == "decide":
        result = service.decide(
            decision=args.decision,
            candidate_hash=args.candidate_sha256,
            evidence_bundle_hash=args.evidence_sha256,
            actor=args.actor,
            reason=args.reason,
        )
        run = PipelineRunStore(workspace.pipeline_run_path)
        state = run.load()
        if (
            args.decision == "approved"
            and state["mainState"] == PipelineState.SOURCES_READY.value
            and state["sideState"] is None
        ):
            run.advance(
                PipelineState.SYNC_READY,
                TransitionFacts(sync_ready=True),
                actor=args.actor,
                reason=args.reason,
                active_refs={"syncRevisionId": result["subject"]["revisionId"]},
            )
    else:
        if args.kind == "not-applicable":
            inventory = adapter.inventory(args.source)
            fingerprints = {
                item["sourceId"]: item["fingerprint"]["sha256"]
                for item in inventory["sources"]
            }
            result = service.author_not_applicable(
                raw_fingerprints=fingerprints, actor=args.actor, reason=args.reason
            )
        else:
            if args.picture is None or args.audio is None:
                raise ValueError("calibration requires --picture and --audio")
            picture_fp = adapter.fingerprint(args.picture)
            audio_fp = adapter.fingerprint(args.audio)
            picture = {
                "sourceId": "picture",
                "kind": "raw",
                "fingerprint": picture_fp,
                "stream": args.picture_stream,
            }
            audio = {
                "sourceId": "audio",
                "kind": "raw",
                "fingerprint": audio_fp,
                "stream": args.audio_stream,
                "channels": args.channel,
            }
            if args.kind == "constant-offset":
                samples = [_parse_tuple(item, 2) for item in args.sample]
                result = service.author_constant(
                    picture=picture,
                    audio=audio,
                    offset_ticks=args.offset_ms,
                    timebase={"num": 1, "den": 1000},
                    samples=samples,
                    tolerance_ticks=args.tolerance_ms,
                    actor=args.actor,
                    reason=args.reason,
                )
            elif args.kind == "linear-drift":
                samples = [_parse_tuple(item, 3) for item in args.sample]
                result = service.author_linear(
                    picture=picture,
                    audio=audio,
                    rate_ratio={"num": args.rate_num, "den": args.rate_den},
                    offset_ticks=args.offset_ms,
                    timebase={"num": 1, "den": 1000},
                    samples=samples,
                    tolerance_ticks=args.tolerance_ms,
                    actor=args.actor,
                    reason=args.reason,
                )
            else:
                points = [
                    dict(zip(("pictureTicks", "audioTicks"), _parse_tuple(item, 2)))
                    for item in args.control_point
                ]
                samples = [_parse_tuple(item, 3) for item in args.sample]
                result = service.author_piecewise(
                    picture=picture,
                    audio=audio,
                    control_points=points,
                    timebase={"num": 1, "den": 1000},
                    samples=samples,
                    tolerance_ticks=args.tolerance_ms,
                    actor=args.actor,
                    reason=args.reason,
                )
    _emit(result)
    return 0


def _load_json(path: Path) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot load JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"JSON input must be an object: {path}")
    return value


def _complete_hashes(required: dict[str, Any], label: str) -> dict[str, str]:
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError(f"{label} is incomplete: " + ", ".join(sorted(missing)))
    return {key: str(value) for key, value in required.items()}


def _materialization_dependencies(materialization: dict) -> dict[str, str]:
    from avo.timeline.contracts import content_hash

    if materialization.get("kind") == "proof-plan":
        from avo.timeline.approval_service import native_proof_dependencies

        return native_proof_dependencies(materialization)
    lock = materialization.get("canonicalInputLock") or {}
    kind = str(materialization.get("kind") or "")
    output_sha = (materialization.get("output") or {}).get("sha256")
    required = {
        "cmap": lock.get("cmapRevisionHash"),
        "sync-map": lock.get("syncRevisionHash"),
        "materialization": materialization.get("materializationHash"),
    }
    raw = lock.get("rawFingerprints")
    if raw:
        required["raw"] = content_hash(raw)
    if kind == "cut-proof":
        required["cutOutput"] = output_sha
        return _complete_hashes(required, "cut-proof materialization")
    required.update(
        {
            "bmap": lock.get("bmapRevisionHash"),
            "tracks": lock.get("tracksRevisionHash"),
            "assembly-output": output_sha,
            "delivery-fidelity-policy": materialization.get(
                "deliveryFidelityPolicyHash"
            ),
            "picture-lineage": materialization.get("pictureLineageHash"),
        }
    )
    return _complete_hashes(required, "assembly materialization")


def _add_motion_preferences(subparsers) -> None:
    from avo.motion import ENGINE_IDS

    for operation in ("engine-show", "engine-set", "engine-reset"):
        item = subparsers.add_parser(operation)
        item.add_argument("--project", type=Path)
        item.add_argument("--provider")
        item.add_argument("--json", action="store_true", dest="as_json")
        if operation == "engine-show":
            item.add_argument("--motion-engine", choices=ENGINE_IDS)
        else:
            item.add_argument(
                "--scope", choices=("global", "provider", "project"), required=True
            )
            if operation == "engine-set":
                item.add_argument("--engine", choices=ENGINE_IDS, required=True)

    from avo.motion_plan_cli import add_options_parsers, add_plan_parsers

    add_options_parsers(subparsers)
    add_plan_parsers(subparsers)


def _add_code_drawn_commands(subparsers) -> None:
    runtime = subparsers.add_parser("runtime-install")
    runtime.add_argument("--engine", choices=("code-drawn",), required=True)
    runtime.add_argument("--brush", action="store_true")
    runtime.add_argument("--json", action="store_true", dest="as_json")

    scaffold = subparsers.add_parser("code-drawn-scaffold")
    scaffold.add_argument("--destination", type=Path, required=True)
    scaffold.add_argument("--route", choices=("canvas", "svg", "brush"), required=True)
    scaffold.add_argument("--width", type=int, required=True)
    scaffold.add_argument("--height", type=int, required=True)
    scaffold.add_argument("--fps", required=True)
    scaffold.add_argument("--frames", type=int, required=True)
    scaffold.add_argument(
        "--background", choices=("opaque", "transparent"), default="opaque"
    )
    scaffold.add_argument("--background-color")
    scaffold.add_argument("--json", action="store_true", dest="as_json")

    review = subparsers.add_parser("code-drawn-review")
    review.add_argument("--candidate", type=Path, required=True)
    review.add_argument("--source-receipt", type=Path, action="append", required=True)
    review.add_argument("--output", type=Path, required=True)
    review.add_argument("--project", type=Path)
    review.add_argument("--video-id", default="")
    review.add_argument("--render-profile", default="code-drawn")
    review.add_argument("--materialization", type=Path)
    review.add_argument("--dependency", action="append", default=[])
    review.add_argument("--sample-frame", type=int, action="append")
    review.add_argument("--transition", action="append", default=[])
    review.add_argument("--loop", action="store_true")
    review.add_argument("--json", action="store_true", dest="as_json")

    for operation in ("check", "snapshot", "render"):
        item = subparsers.add_parser(f"code-drawn-{operation}")
        item.add_argument("--composition", type=Path, required=True)
        item.add_argument("--input-lock", type=Path, required=operation == "render")
        item.add_argument("--json", action="store_true", dest="as_json")
        if operation == "check":
            item.add_argument("--output-lock", type=Path)
        else:
            item.add_argument("--output", type=Path, required=True)
            if operation == "snapshot":
                item.add_argument("--frame", type=int, required=True)


def _code_drawn_error(error) -> int:
    print(json.dumps(error.to_dict(), ensure_ascii=False), file=sys.stderr)
    return {
        "CODE_DRAWN_CANCELLED": 130,
        "CODE_DRAWN_RENDER_FAILED": 1,
        "CODE_DRAWN_OUTPUT_INVALID": 1,
    }.get(error.code, 2)


def _code_drawn(args: argparse.Namespace) -> int:
    from avo.adapters.motion.code_drawn import CodeDrawnAdapter, install_runtime
    from avo.motion import MotionError, scaffold_code_drawn

    try:
        for field in (
            "destination",
            "composition",
            "input_lock",
            "output_lock",
            "output",
        ):
            value = getattr(args, field, None)
            if value is not None and not value.is_absolute():
                raise MotionError(
                    "CODE_DRAWN_INPUT_INVALID",
                    f"{field} must be an absolute path: {value}",
                    field=field,
                )
        operation = args.animation_command
        if operation == "runtime-install":
            result = install_runtime(brush=args.brush)
        elif operation == "code-drawn-scaffold":
            result = scaffold_code_drawn(
                destination=args.destination,
                route=args.route,
                width=args.width,
                height=args.height,
                fps=args.fps,
                frames=args.frames,
                background=args.background,
                background_color=args.background_color,
            )
        else:
            adapter = CodeDrawnAdapter()
            if operation == "code-drawn-check":
                result = adapter.check(
                    args.composition,
                    input_lock=args.input_lock,
                    output_lock=args.output_lock,
                )
            elif operation == "code-drawn-snapshot":
                result = adapter.snapshot(
                    args.composition,
                    frame=args.frame,
                    output=args.output,
                    input_lock=args.input_lock,
                )
            else:
                result = adapter.render(
                    args.composition, input_lock=args.input_lock, output=args.output
                )
    except MotionError as error:
        return _code_drawn_error(error)
    except KeyboardInterrupt:
        return _code_drawn_error(
            MotionError(
                "CODE_DRAWN_CANCELLED",
                "Drawing attempt cancelled; no successful output was published.",
            )
        )
    _emit(result)
    return 0


def _review_drawing_sources(args, workspace):
    from avo.motion import MotionError, verify_code_drawn_lock
    from avo.proof_composition import observe_code_drawn_environment
    from avo.timeline.contracts import (
        document_hash_excluding,
        file_fingerprint,
        validate_document,
    )

    dependencies = {}
    for receipt_path in args.source_receipt:
        record = _load_json(receipt_path)
        validate_document(record, "avo.generated-asset.schema.json")
        if record["generator"]["adapterId"] != "code-drawn":
            raise MotionError(
                "CODE_DRAWN_INPUT_INVALID",
                "Review requires code-drawn source receipts.",
            )
        if record["recordHash"] != document_hash_excluding(record, "recordHash"):
            raise MotionError(
                "CODE_DRAWN_LOCK_STALE", "Review source receipt seal changed."
            )
        extension = record["parameters"]["codeDrawn"]
        lock_path = Path(extension["inputLockRef"]["path"])
        if file_fingerprint(lock_path)["sha256"] != extension["inputLockRef"]["sha256"]:
            raise MotionError(
                "CODE_DRAWN_LOCK_STALE", f"Review input lock changed: {lock_path}"
            )
        lock = _load_json(lock_path)
        composition = Path(extension["manifestRef"]["path"])
        if workspace is not None:
            from avo.timeline.generated_assets import GeneratedAssetService

            GeneratedAssetService(workspace).validate_code_drawn_inputs(lock["inputs"])
        environment = observe_code_drawn_environment(
            composition, expected_evidence=extension["captureEvidence"]
        )
        verify_code_drawn_lock(
            composition, lock, workspace=workspace, environment=environment
        )
        if workspace is not None:
            from avo.timeline.generated_assets import GeneratedAssetService

            admitted = GeneratedAssetService(workspace).admit(
                record["assetId"], code_drawn_environment=environment
            )
            if admitted != record:
                raise MotionError(
                    "CODE_DRAWN_LOCK_STALE",
                    "Supplied receipt differs from the currently registered/admitted asset.",
                )
        instance = extension["instanceId"]
        dependencies.update(
            {
                "generated:" + record["assetId"]: record["recordHash"],
                "input-lock:" + instance: lock["inputLockHash"],
            }
        )
        dependencies.update(extension.get("canonicalInputLock") or {})
    return dependencies


def _code_drawn_review(args):
    from avo.motion import MotionError

    try:
        targets = [args.candidate, args.output, *args.source_receipt]
        if args.materialization is not None:
            targets.append(args.materialization)
        if not all(target.is_absolute() for target in targets):
            raise MotionError(
                "CODE_DRAWN_INPUT_INVALID", "Review paths must be absolute."
            )
        workspace = (
            TimelineWorkspace.from_project(args.project, video_id=args.video_id or None)
            if args.project
            else None
        )
        dependencies = _review_drawing_sources(args, workspace)
        dependencies = _review_candidate_dependencies(args, workspace, dependencies)
        result = _prepare_native_drawing_review(args, dependencies)
    except (OSError, ValueError) as error:
        failure = (
            error
            if isinstance(error, MotionError)
            else MotionError("CODE_DRAWN_INPUT_INVALID", str(error))
        )
        return _code_drawn_error(failure)
    _emit(result)
    return 0


def _require_direct_review_asset(args):
    from avo.motion import MotionError
    from avo.timeline.contracts import file_fingerprint

    if len(args.source_receipt) != 1:
        raise MotionError(
            "CODE_DRAWN_INPUT_INVALID",
            "A composite candidate requires canonical materialization context.",
        )
    source = _load_json(args.source_receipt[0])["output"]
    candidate = file_fingerprint(args.candidate)
    if any(candidate[key] != source[key] for key in ("sha256", "sizeBytes")):
        raise MotionError(
            "CODE_DRAWN_INPUT_INVALID",
            "Composite candidate review requires its canonical materialization.",
        )


def _require_review_source_coverage(workspace, dependencies, observed):
    from avo.motion import MotionError
    from avo.timeline.generated_assets import GeneratedAssetService

    service = GeneratedAssetService(workspace)
    expected = {
        key
        for key in dependencies
        if key.startswith("generated:")
        and service.load(key.removeprefix("generated:"))["generator"]["adapterId"]
        == "code-drawn"
    }
    actual = {key for key in observed if key.startswith("generated:")}
    if actual != expected:
        raise MotionError(
            "CODE_DRAWN_INPUT_INVALID",
            "Review requires every code-drawn receipt used by this canonical candidate.",
        )


def _review_candidate_dependencies(args, workspace, observed):
    from avo.motion import MotionError

    materialization_path = args.materialization
    if materialization_path is not None:
        if workspace is None:
            raise MotionError(
                "CODE_DRAWN_INPUT_INVALID",
                "Canonical candidate review requires project context.",
            )
        from avo.timeline.approval_service import require_native_proof_materialization

        materialization = _load_json(materialization_path)
        dependencies = require_native_proof_materialization(
            workspace, materialization, args.candidate
        )
        if any(dependencies.get(key) != value for key, value in observed.items()):
            raise MotionError(
                "CODE_DRAWN_LOCK_STALE",
                "Review receipt is absent from the canonical candidate input lock.",
            )
        _require_review_source_coverage(workspace, dependencies, observed)
    else:
        _require_direct_review_asset(args)
        dependencies = dict(observed)
    supplied = _parse_dependency(args.dependency)
    if any(
        key in dependencies and dependencies[key] != value
        for key, value in supplied.items()
    ):
        raise MotionError(
            "CODE_DRAWN_LOCK_STALE",
            "Supplied review dependency conflicts with observed identity.",
        )
    return {**dependencies, **supplied}


def _prepare_native_drawing_review(args, dependencies):
    from avo.adapters.motion.code_drawn import motion_result
    from avo.adapters.qc.code_drawn_review import CodeDrawnReviewProducer
    from avo.motion import prepare_code_drawn_review
    from avo.timeline.contracts import file_fingerprint
    from avo.timeline.review import validate_code_drawn_review

    transitions = []
    for value in args.transition:
        first, last = _parse_tuple(value, 2)
        transitions.append({"startFrame": first, "endFrameExclusive": last})
    producer = CodeDrawnReviewProducer()
    package = prepare_code_drawn_review(
        args.candidate,
        dependencies=dependencies,
        render_profile=args.render_profile,
        candidate_contract=producer.probe_contract(args.candidate),
        source_receipts=args.source_receipt,
        output_dir=args.output,
        producer=producer,
        sample_frames=args.sample_frame,
        transition_ranges=transitions,
        loop_requested=args.loop,
    )
    evidence = validate_code_drawn_review(
        package,
        candidate=args.candidate,
        dependencies=dependencies,
        render_profile=args.render_profile,
    )
    package_path = Path(package["packagePath"])
    return motion_result(
        "code-drawn-review",
        artifacts=[{"path": str(package_path), **file_fingerprint(package_path)}],
        checks=[
            {"name": "exact-candidate-review", "ready": True, "evidence": evidence}
        ],
    )


def _motion_preferences(args: argparse.Namespace) -> int:
    from avo.motion import (
        MotionError,
        inspect_motion,
        reset_motion_preference,
        set_motion_preference,
    )

    context = {"project": args.project, "provider": args.provider}
    try:
        if args.animation_command == "engine-show":
            result = inspect_motion(invocation=args.motion_engine, **context)
        elif args.animation_command == "engine-set":
            result = set_motion_preference(
                scope=args.scope, engine=args.engine, **context
            )
        else:
            result = reset_motion_preference(scope=args.scope, **context)
    except MotionError as error:
        print(json.dumps(error.to_dict(), ensure_ascii=False), file=sys.stderr)
        return 2
    _emit(result)
    return 0


def _author_animation(args: argparse.Namespace) -> dict:
    from avo.motion import MotionError, validate_engine
    from avo.timeline.animation import AnimationService

    strategy = _load_json(args.strategy)
    source_engine = validate_engine(strategy.get("framework"))
    if args.motion_engine is not None and args.motion_engine != source_engine:
        raise MotionError(
            "MOTION_ENGINE_CONFLICT",
            f"Explicit engine {args.motion_engine} conflicts with strategy framework "
            f"{source_engine}; provide source authored for the selected engine.",
            field="framework",
            remediation="Choose one engine and provide compatible strategy source; "
            "engine selection does not convert existing components.",
        )
    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    from avo.motion import inspect_motion

    selected = inspect_motion(project=workspace.project_path, invocation=source_engine)[
        "selection"
    ]
    if workspace.pipeline_run_path.is_file():
        run = PipelineRunStore(workspace.pipeline_run_path)
        previous = (run.load().get("executionChoices") or {}).get("motion")
        run.bind_motion_selection(
            selected,
            new_request=bool(previous and previous["engine"] != source_engine),
        )
    result = AnimationService(workspace).author(
        strategy,
        actor=args.actor,
        reason=args.reason,
    )
    from avo.motion_plan_cli import publish_after_authoring

    result["motionPlanReport"] = publish_after_authoring(workspace)
    return result


def _is_code_drawn_command(operation):
    return operation == "runtime-install" or operation.startswith("code-drawn-")


def _animation(args: argparse.Namespace) -> int:
    if args.animation_command in {
        "options-show",
        "options-set",
        "options-reset",
        "plan-show",
        "plan-publish",
        "plan-propose",
        "plan-select",
        "plan-apply",
        "camera-propose",
        "camera-apply",
        "face-analyze",
        "reference-analyze",
        "reference-decide",
        "asset-review",
    }:
        from avo.motion_plan_cli import run_craft_command

        return run_craft_command(args)
    if args.animation_command.startswith("engine-"):
        return _motion_preferences(args)
    if _is_code_drawn_command(args.animation_command):
        handler = {"code-drawn-review": _code_drawn_review}.get(
            args.animation_command, _code_drawn
        )
        return handler(args)
    from avo.timeline.animation import AnimationService
    from avo.timeline.provider_animation import ProviderAnimationService

    if args.animation_command == "materialize":
        from avo.timeline.pipeline import TimelinePipeline

        workspace = TimelineWorkspace.from_project(
            args.project, video_id=args.video_id or None
        )
        result = TimelinePipeline(
            workspace, motion_materializer=create_motion_materializer()
        ).materialize_motion(args.instance_id, output=args.output)
    elif args.animation_command == "author":
        result = _author_animation(args)
    else:
        service = ProviderAnimationService(args.catalog, provider=args.provider)
        if args.animation_command == "propose":
            result = service.propose(
                _load_json(args.pattern),
                actor=args.actor,
                intent_reference=args.intent_reference,
            )
        elif args.animation_command == "decide":
            result = service.decide(
                args.proposal,
                decision=args.decision,
                actor=args.actor,
                reason=args.reason,
            )
        elif args.animation_command == "recommend":
            catalog = service.initialize()
            result = {
                "recommendations": AnimationService.recommend(
                    catalog,
                    _load_json(args.diagnosis),
                    evidence_sha256=args.evidence_sha256,
                ),
                "applied": False,
            }
        else:
            result = service.reject_recommendation(
                pattern_id=args.pattern_id,
                evidence_sha256=args.evidence_sha256,
                actor=args.actor,
                reason=args.reason,
            )
    _emit(result)
    return 0


def _tracks(args: argparse.Namespace) -> int:
    from avo.delivery_fidelity import resolve_delivery_fidelity_policy
    from avo.timeline.materialize import materialize_assembly
    from avo.timeline.tracks import TracksService

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    service = TracksService(workspace)
    if args.tracks_command == "resolve":
        result = service.author(
            _load_json(args.snapshot),
            actor=args.actor,
            reason=args.reason,
        )
    elif args.tracks_command == "inspect":
        result = service.inspect()
    else:
        render_contract = _load_json(args.render_contract)
        overrides = _load_json(args.fidelity_policy) if args.fidelity_policy else {}
        policy = resolve_delivery_fidelity_policy(
            profile_id=str(overrides.get("profileId") or args.profile),
            render_contract=render_contract,
            prohibited_base_classes=overrides.get("prohibitedBaseClasses"),
            role_rules=overrides.get("roleRules"),
            setting_sources={
                "profileId": "invocation",
                "renderContract": "invocation",
                **dict(overrides.get("settingSources") or {}),
            },
        )
        result = materialize_assembly(
            workspace=workspace,
            output_path=args.output,
            render_contract=policy["renderContract"],
            delivery_fidelity_policy=policy,
            render_profile=args.profile,
            render_port=create_timeline_render_port(),
        )
    _emit(result)
    return 0


def _bmap(args: argparse.Namespace) -> int:
    from avo.timeline.bmap_service import BMapService

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    service = BMapService(workspace)
    if args.bmap_command in {"create", "revise"}:
        result = service.author(
            _load_json(args.snapshot),
            actor=args.actor,
            reason=args.reason,
        )
    elif args.bmap_command == "status":
        result = service.status()
    else:
        result = service.rebase(
            _load_json(args.mapped_ranges),
            actor=args.actor,
            reason=args.reason,
        )
    _emit(result)
    if args.bmap_command == "rebase" and result.get("blockers"):
        return 4
    return 0


def _cmap(args: argparse.Namespace) -> int:
    from avo.timeline.cmap_service import CMapService
    from avo.timeline.materialize import materialize_cut_proof
    from avo.timeline.projection import write_cmap_projection

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    if workspace.authority != "canonical":
        workspace.initialize()
    service = CMapService(workspace)
    if args.cmap_command == "create":
        result = service.author(
            _load_json(args.snapshot),
            actor=args.actor,
            reason=args.reason,
        )
        run = PipelineRunStore(workspace.pipeline_run_path)
        state = run.load()
        if (
            state["mainState"] == PipelineState.SYNC_READY.value
            and state["sideState"] is None
        ):
            run.advance(
                PipelineState.CMAP_DRAFT,
                TransitionFacts(),
                actor=args.actor,
                reason=args.reason,
                active_refs={
                    **state["activeRefs"],
                    "cmapRevisionId": result["revisionId"],
                },
            )
    elif args.cmap_command == "project":
        edl, manifest = write_cmap_projection(
            workspace,
            service.store.load(),
            revision_id=args.revision_id,
        )
        result = {"edlPath": str(edl), "projection": manifest}
    else:
        result = materialize_cut_proof(
            workspace=workspace,
            cmap_revision_id=args.revision_id,
            output_path=args.output,
            render_profile=args.profile,
            render_port=create_timeline_render_port(),
        )
    _emit(result)
    return 0


def _parse_dependency(values: list[str]) -> dict[str, str]:
    result = {}
    for value in values:
        key, separator, digest = value.partition("=")
        if not separator or not key or len(digest) != 64:
            raise ValueError(f"dependency must be name=sha256: {value}")
        result[key] = digest
    return dict(sorted(result.items()))


def _parse_window(value: str) -> dict:
    parts = value.split(":", 2)
    if len(parts) != 3:
        raise ValueError(f"window must be start:end:reason: {value}")
    start, end = float(parts[0]), float(parts[1])
    if end <= start:
        raise ValueError(f"window end must be after start: {value}")
    return {"start": start, "end": end, "reason": parts[2]}


def _watch_invocation(args: argparse.Namespace) -> dict[str, object]:
    mapping = {
        "whisperModel": "watch_whisper_model",
        "device": "watch_device",
        "maxFrames": "watch_max_frames",
        "repairMaxFrames": "watch_repair_max_frames",
        "analysisAttempts": "watch_analysis_attempts",
        "toolAttempts": "watch_tool_attempts",
        "workingDirectory": "watch_working_directory",
        "format": "watch_format",
        "language": "watch_language",
        "acceptanceCriteria": "watch_acceptance_criterion",
        "riskNotes": "watch_risk_note",
    }
    return {
        key: value
        for key, attr in mapping.items()
        if (value := getattr(args, attr, None)) is not None
    }


def _workspace_watch_policy(
    workspace: TimelineWorkspace,
    *,
    invocation: dict[str, object] | None = None,
) -> object:
    from avo.video_context import VideoContext, resolve_context_watch_policy

    context = VideoContext(
        provider=str(workspace.project.get("provider") or ""),
        video_id=workspace.video_id,
        raw_dir=workspace.raw_dir,
        video_key=None,
        project=workspace.project,
    )
    return resolve_context_watch_policy(context, invocation=invocation)


def _review_inputs(
    args: argparse.Namespace,
) -> tuple[Path, dict[str, str], dict[str, Any] | None]:
    dependencies = _parse_dependency(args.dependency)
    candidate = args.candidate
    materialization = None
    if args.materialization:
        materialization = _load_json(args.materialization)
        if materialization.get("kind") not in {
            "assembly",
            "proof-plan",
        } and args.checkpoint in {
            "pre-master",
            "deliver",
        }:
            raise ValueError(
                "pre-master/deliver requires canonical assembly or native proof-plan materialization"
            )
        output = materialization["output"]
        candidate = candidate or Path(
            str(output.get("locator") or output.get("path") or "")
        )
        dependencies = _merge_materialization_dependencies(
            dependencies, materialization
        )
    elif args.checkpoint in {"pre-master", "deliver"}:
        raise ValueError(
            f"review run --checkpoint {args.checkpoint} requires --materialization; "
            "re-materialize the current assembly"
        )
    if candidate is None:
        raise ValueError("review run requires --candidate or --materialization")
    if not dependencies:
        raise ValueError(
            "review run requires exact --dependency values or --materialization"
        )
    return Path(candidate), dependencies, materialization


def _merge_materialization_dependencies(
    dependencies: dict[str, str], materialization: dict[str, Any]
) -> dict[str, str]:
    derived = _materialization_dependencies(materialization)
    conflicts = {
        key
        for key, value in dependencies.items()
        if key in derived and derived[key] != value
    }
    if conflicts:
        raise ValueError(
            "explicit dependencies disagree with materialization: "
            + ", ".join(sorted(conflicts))
        )
    return {**dependencies, **derived}


def _start_cut_review(
    workspace: TimelineWorkspace, args: argparse.Namespace, candidate: Path
) -> PipelineRunStore:
    run_store = PipelineRunStore(workspace.pipeline_run_path)
    state = run_store.load()
    should_advance = (
        args.checkpoint == "cut-proof"
        and state["mainState"] == PipelineState.CMAP_DRAFT.value
        and state["sideState"] is None
    )
    if should_advance:
        run_store.advance(
            PipelineState.CUT_AI_REVIEW,
            TransitionFacts(),
            actor="avo.review",
            reason="starting exact cut-proof AI review",
            active_refs={**state["activeRefs"], "candidatePath": str(candidate)},
        )
    return run_store


def _record_review_side_state(
    run_store: PipelineRunStore, result: dict[str, Any]
) -> None:
    if result["state"] not in {"blocked", "needs-human-judgment"}:
        return
    if run_store.load()["sideState"] is not None:
        return
    side = (
        PipelineState.BLOCKED
        if result["state"] == "blocked"
        else PipelineState.NEEDS_HUMAN_JUDGMENT
    )
    message = result.get("blocker") or result["state"]
    run_store.enter_side_state(
        side,
        actor="avo.review",
        reason=message,
        blockers=[
            {
                "code": "AVO-TL-023",
                "message": message,
                "remediation": "resolve the review finding and resume explicitly",
            }
        ],
    )


def _decide_candidate_review(
    args: argparse.Namespace, workspace: TimelineWorkspace
) -> dict:
    from avo.timeline.approval_service import ApprovalService
    from avo.timeline.contracts import file_fingerprint

    source_ref = None
    if args.source_approval:
        fingerprint = file_fingerprint(args.source_approval)
        source_ref = {
            "path": str(args.source_approval),
            "sha256": fingerprint["sha256"],
            "sizeBytes": fingerprint["sizeBytes"],
        }
    return ApprovalService(workspace).decide_candidate(
        checkpoint=args.checkpoint,
        review_path=args.review,
        materialization_path=args.materialization,
        actor=args.actor,
        reason=args.reason,
        source_approval_ref=source_ref,
        regression_path=args.regression,
        finalize_snapshot=not args.defer_snapshot,
    )


def _human_evidence_paths(values: list[str]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for value in values:
        name, separator, path = value.partition("=")
        if not separator or not name or not path or name in result:
            raise ValueError("evidence must have a unique name=path")
        result[name] = Path(path)
    return result


def _document_reference(path: Path) -> dict:
    from avo.timeline.contracts import file_fingerprint

    fingerprint = file_fingerprint(path)
    return {"path": str(path), **fingerprint}


def _decide_human_final(args: argparse.Namespace, workspace: TimelineWorkspace) -> dict:
    from avo.timeline.approval_service import ApprovalService

    materialization = _load_json(args.materialization)
    return ApprovalService(workspace).decide_human_final(
        candidate=args.candidate,
        dependencies=_merge_materialization_dependencies(
            _parse_dependency(args.dependency), materialization
        ),
        materialization_path=args.materialization,
        proof_plan_path=args.proof_plan,
        decision_ref=_document_reference(args.decision_record),
        source_approval_ref=_document_reference(args.source_approval),
        automated_evidence_paths=_human_evidence_paths(args.evidence),
        actor=args.actor,
        reason=args.reason,
    )


def _dispatch_review_decision(
    args: argparse.Namespace, workspace: TimelineWorkspace
) -> dict:
    handlers = {
        "decide-candidate": _decide_candidate_review,
        "decide-human-final": _decide_human_final,
    }
    return handlers[args.review_command](args, workspace)


def _human_cut_snapshot(workspace, args, materialization):
    from avo.timeline.pipeline import TimelinePipeline

    if getattr(args, "regression_result", None) is None:
        return None
    if (
        args.checkpoint != "cut-proof"
        or (materialization or {}).get("kind") != "proof-plan"
    ):
        raise ValueError(
            "--regression-result requires a native cut-proof materialization"
        )
    snapshot = TimelinePipeline(workspace).active_candidate_snapshot()
    if snapshot is None:
        raise ValueError("human cut review requires an active candidate")
    return snapshot


def _review(args: argparse.Namespace) -> int:
    from avo.adapters.qc.registry import CheckpointQcRegistry
    from avo.adapters.transcribe.candidate import CandidateTranscriptionAdapter
    from avo.adapters.understand.watch_skill import WatchSkillAdapter
    from avo.timeline.approval_service import ApprovalService
    from avo.timeline.review_runner import ReviewRunner
    from avo.timeline.store import now_iso

    if args.review_command == "batch":
        return _review_batch(args)
    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    if args.review_command == "policy":
        policy = _workspace_watch_policy(
            workspace,
            invocation=_watch_invocation(args),
        )
        _emit(policy.payload(redact_working_directory=True))
        return 0
    if args.review_command in {"decide-candidate", "decide-human-final"}:
        _emit(_dispatch_review_decision(args, workspace))
        return 0
    if args.review_command == "decide":
        result = ApprovalService(workspace).decide(
            decision=args.decision,
            revision_id=args.revision_id,
            review_path=args.review,
            materialization_path=args.materialization,
            actor=args.actor,
            reason=args.reason,
            human_acceptance=args.human_acceptance,
            regression_path=args.regression_result,
        )
        _emit(result)
        return 0

    candidate, dependencies, materialization = _review_inputs(args)
    if args.adoption_review and args.checkpoint != "deliver":
        raise ValueError("adoption review requires the deliver checkpoint")
    snapshot = _human_cut_snapshot(workspace, args, materialization)
    run_store = _start_cut_review(workspace, args, candidate)

    watch_policy = _workspace_watch_policy(
        workspace,
        invocation=_watch_invocation(args),
    )
    result = ReviewRunner(
        review_root=workspace.review_dir,
        transcription=CandidateTranscriptionAdapter(
            model=watch_policy.whisper_model,
            reuse_only=args.reuse_transcript,
        ),
        watch=WatchSkillAdapter(),
        deterministic_qc=CheckpointQcRegistry(adoption=args.adoption_review),
        workspace=workspace,
        clock=now_iso,
        watch_policy=watch_policy,
    ).run(
        checkpoint=args.checkpoint,
        candidate=candidate,
        dependencies=dependencies,
        render_profile=args.profile,
        risk_windows=[_parse_window(value) for value in args.window],
        terms=args.term,
        names=args.name,
        materialization=materialization,
        materialization_path=args.materialization,
    )
    _record_review_side_state(run_store, result)
    if all((snapshot is not None, result["state"] == "fail")):
        result["humanCutReview"] = ApprovalService(workspace).record_human_cut_review(
            snapshot, result["reviewPath"], materialization, args.regression_result
        )
    _emit(result)
    return _review_exit_code([result["state"]])


def _file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _review_exit_code(states: list[str]) -> int:
    if "blocked" in states:
        return 4
    return 5 if "fail" in states else 0


def _batch_window(value: Any) -> str:
    if isinstance(value, str):
        _parse_window(value)
        return value
    if isinstance(value, dict):
        return f"{float(value['start'])}:{float(value['end'])}:{value['reason']}"
    raise ValueError("review batch windows must be strings or window objects")


def _review_batch(args: argparse.Namespace) -> int:
    try:
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot load review batch manifest: {error}") from error
    if isinstance(manifest, dict):
        from avo.timeline.contracts import validate_document

        validate_document(manifest, "avo.review-batch.schema.json")
        jobs = manifest.get("jobs")
        defaults = dict(manifest.get("defaults") or {})
    else:
        jobs = None
        defaults = {}
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("review batch manifest requires a non-empty jobs array")
    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    summaries: list[dict[str, Any]] = []
    for item in jobs:
        if not isinstance(item, dict):
            raise ValueError("review batch jobs must be objects")
        job_id = str(item.get("id") or "").strip()
        candidate = Path(str(item.get("candidate") or ""))
        if not job_id or not candidate.is_file():
            raise ValueError(
                f"review batch job {job_id or '<unknown>'} has no candidate"
            )
        digest = _file_sha256(candidate)
        expected_hash = str(item.get("sha256") or "")
        if expected_hash and digest != expected_hash:
            raise ValueError(f"review batch job {job_id} candidate hash mismatch")
        expected_bytes = item.get("bytes")
        if expected_bytes is not None and candidate.stat().st_size != int(
            expected_bytes
        ):
            raise ValueError(f"review batch job {job_id} candidate size mismatch")
        checkpoint = str(
            item.get("checkpoint") or defaults.get("checkpoint") or "motion-proof"
        )
        existing_path = workspace.review_dir / checkpoint / digest[:12] / "review.json"
        if not args.force and existing_path.is_file():
            existing = _load_json(existing_path)
            watch = next(
                (e for e in existing.get("evidence") or [] if e.get("kind") == "watch"),
                {},
            )
            manifest_record = watch.get("visionCoverageManifest") or {}
            if existing.get("candidate", {}).get(
                "sha256"
            ) == digest and manifest_record.get("aggregateStatus") in {
                "pass",
                "needs-human-judgment",
            }:
                summaries.append(
                    {
                        "id": job_id,
                        "status": "skipped-current",
                        "reviewPath": str(existing_path),
                    }
                )
                continue
        invocation = argparse.Namespace(
            command="review",
            review_command="run",
            project=args.project,
            video_id=args.video_id,
            as_json=True,
            checkpoint=checkpoint,
            candidate=candidate,
            materialization=None,
            dependency=[f"candidate={digest}"],
            window=[_batch_window(value) for value in item.get("windows") or []],
            term=list(item.get("terms") or []),
            name=list(item.get("names") or []),
            profile=str(item.get("profile") or defaults.get("profile") or "draft"),
            watch_whisper_model=None,
            watch_device=None,
            watch_max_frames=None,
            watch_repair_max_frames=None,
            watch_analysis_attempts=None,
            watch_tool_attempts=None,
            watch_working_directory=None,
            watch_format=None,
            watch_language=None,
            watch_acceptance_criterion=None,
            watch_risk_note=[str(item.get("risk") or "declared batch review")],
        )
        candidate_path, dependencies, materialization = _review_inputs(invocation)
        policy = _workspace_watch_policy(
            workspace, invocation=_watch_invocation(invocation)
        )
        from avo.adapters.qc.registry import CheckpointQcRegistry
        from avo.adapters.transcribe.candidate import CandidateTranscriptionAdapter
        from avo.adapters.understand.watch_skill import WatchSkillAdapter
        from avo.timeline.review_runner import ReviewRunner
        from avo.timeline.store import now_iso

        result = ReviewRunner(
            review_root=workspace.review_dir,
            transcription=CandidateTranscriptionAdapter(model=policy.whisper_model),
            watch=WatchSkillAdapter(),
            deterministic_qc=CheckpointQcRegistry(),
            workspace=workspace,
            clock=now_iso,
            watch_policy=policy,
        ).run(
            checkpoint=checkpoint,
            candidate=candidate_path,
            dependencies=dependencies,
            render_profile=invocation.profile,
            risk_windows=[_parse_window(value) for value in invocation.window],
            terms=invocation.term,
            names=invocation.name,
            materialization=materialization,
            materialization_path=None,
        )
        summaries.append(
            {
                "id": job_id,
                "status": result["state"],
                "reviewPath": str(result["reviewPath"]),
                "candidateSha256": digest,
            }
        )
    payload = {
        "schemaVersion": "1.0.0",
        "manifest": str(Path(args.manifest)),
        "forced": bool(args.force),
        "jobs": summaries,
    }
    _emit(payload, as_json=True)
    return _review_exit_code([str(item["status"]) for item in summaries])


def _migrate(args: argparse.Namespace) -> int:
    from avo.timeline.migration import MigrationService

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    service = MigrationService(workspace, args.edl)
    if args.migration_command in {"inspect", "plan"}:
        result = service.plan()
    elif args.migration_command == "apply":
        result = service.apply(actor=args.actor, reason=args.reason)
    elif args.migration_command == "validate":
        result = service.validate(actor=args.actor, reason=args.reason)
    elif args.migration_command == "activate":
        result = service.activate(
            actor=args.actor,
            reason=args.reason,
            confirm_unknown_approvals=args.confirm_unknown_approvals,
        )
    else:
        result = service.rollback(actor=args.actor, reason=args.reason)
    _emit(result)
    return 0


def _systemexit_errors(exc: SystemExit) -> list[str]:
    message = exc.code if isinstance(exc.code, str) else str(exc)
    return [line for line in str(message).splitlines() if line]


def _space_payload(
    *,
    pre_cleanup: int = 0,
    delete_bytes: int = 0,
    preserved_bytes: int = 0,
    freed_bytes: int | None = None,
) -> dict:
    return {
        "preCleanupProjectBytes": pre_cleanup,
        "deleteCandidateBytes": delete_bytes,
        "preservedBytes": preserved_bytes,
        "freedBytes": freed_bytes,
    }


def _emit_blocked_cleanup(
    *,
    verify_errors: list[str],
    session_id: str | None,
    raw_dir: Path,
    full_paths: bool,
) -> int:
    from avo.project_inventory import compact_cleanup_result

    _emit(
        compact_cleanup_result(
            status="blocked",
            verify_errors=verify_errors,
            session_id=session_id,
            raw_dir=raw_dir,
            full_paths=full_paths,
        )
    )
    return 3


def _compact_from_outcome(
    *,
    status: str,
    outcome,
    session_id: str | None,
    full_paths: bool,
    raw_dir: Path,
    scratch_report: str | None = None,
    scratch_meta: str | None = None,
) -> dict:
    from avo.project_inventory import compact_cleanup_result

    dry = status == "dry-run"
    return compact_cleanup_result(
        status=status,
        candidates=outcome.paths if dry else (),
        deleted=() if dry else outcome.paths,
        preserved_count=len(outcome.preserved.all_paths),
        leftover_candidates=outcome.leftover,
        space=_space_payload(
            pre_cleanup=outcome.pre_cleanup_project_bytes,
            delete_bytes=outcome.delete_candidate_bytes,
            preserved_bytes=outcome.preserved_bytes,
            freed_bytes=None if dry else outcome.freed_bytes,
        ),
        session_id=session_id,
        scratch_report=scratch_report,
        scratch_meta=scratch_meta,
        full_paths=full_paths,
        raw_dir=raw_dir,
    )


def _write_dry_run_scratch(
    raw_dir: Path, master_basename: str, session_id: str
) -> tuple[str, str]:
    from avo.project_inventory import build_inventory_report
    from avo.scratch import write_inventory_scratch

    report = build_inventory_report(raw_dir, master_basename)
    report_path, meta_path = write_inventory_scratch(session_id, report.to_dict())
    return str(report_path), str(meta_path)


def _purge_session_stderr(session_id: str | None) -> None:
    if not session_id:
        return
    from avo.scratch import ScratchError, purge_session_tmp

    try:
        purged = purge_session_tmp(session_id)
    except ScratchError:
        purged = False
    if purged:
        print(f"scratch purged: session {session_id}", file=sys.stderr)


def _cleanup_status(command: str, leftover: int) -> tuple[str, int]:
    if command == "dry-run":
        return "dry-run", 0
    return ("incomplete", 3) if leftover else ("executed", 0)


def _cleanup(args: argparse.Namespace) -> int:
    from avo.project_inventory import (
        PreservedSetViolation,
        compact_cleanup_result,
        resolve_preserved_set,
        run_cleanup,
        verify_preserved_complete,
    )
    from avo.timeline.reconstruction import build_reconstruction_bundle

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    raw_dir = workspace.raw_dir
    session_id = getattr(args, "session_id", None)
    full_paths = bool(getattr(args, "full_paths", False))

    if args.cleanup_command == "bundle":
        result = build_reconstruction_bundle(
            workspace,
            master_basename=args.master_basename,
            actor=args.actor,
        )
        _emit(result)
        return 0

    if args.cleanup_command == "verify":
        errors = verify_preserved_complete(
            raw_dir, args.master_basename, project_path=workspace.project_path
        )
        preserved = resolve_preserved_set(
            raw_dir, args.master_basename, project_path=workspace.project_path
        )
        _emit(
            compact_cleanup_result(
                status="pass" if not errors else "blocked",
                preserved_count=len(preserved.all_paths),
                verify_errors=errors,
                space=_space_payload(preserved_bytes=0),
                raw_dir=raw_dir,
            )
        )
        return 0 if not errors else 3

    try:
        outcome = run_cleanup(
            raw_dir,
            args.master_basename,
            project_path=workspace.project_path,
            dry_run=args.cleanup_command == "dry-run",
            session_id=session_id,
            purge_session=False,
        )
    except PreservedSetViolation as exc:
        return _emit_blocked_cleanup(
            verify_errors=[str(exc)],
            session_id=session_id,
            raw_dir=raw_dir,
            full_paths=full_paths,
        )
    except SystemExit as exc:
        return _emit_blocked_cleanup(
            verify_errors=_systemexit_errors(exc),
            session_id=session_id,
            raw_dir=raw_dir,
            full_paths=full_paths,
        )

    scratch_report = scratch_meta = None
    if args.cleanup_command == "dry-run" and getattr(args, "scratch_out", False):
        if not session_id:
            print("error: --session-id required with --scratch-out", file=sys.stderr)
            return 1
        scratch_report, scratch_meta = _write_dry_run_scratch(
            raw_dir, args.master_basename, session_id
        )

    status, exit_code = _cleanup_status(args.cleanup_command, outcome.leftover)
    _emit(
        _compact_from_outcome(
            status=status,
            outcome=outcome,
            session_id=session_id,
            full_paths=full_paths,
            raw_dir=raw_dir,
            scratch_report=scratch_report,
            scratch_meta=scratch_meta,
        )
    )
    if status == "executed":
        _purge_session_stderr(session_id)
    return exit_code


def _prepare_delivery(args: argparse.Namespace, workspace: TimelineWorkspace) -> dict:
    from avo.adapters.qc.registry import CheckpointQcRegistry
    from avo.adapters.transcribe.candidate import CandidateTranscriptionAdapter
    from avo.adapters.understand.watch_skill import WatchSkillAdapter
    from avo.timeline.delivery import DeliveryService
    from avo.timeline.review_runner import ReviewRunner
    from avo.timeline.store import now_iso

    materialization = _load_json(args.materialization)
    if materialization.get("kind") not in {"assembly", "proof-plan"}:
        raise ValueError(
            "deliver prepare requires a canonical assembly or native proof-plan materialization"
        )
    output = materialization.get("output") or {}
    candidate = args.candidate or Path(
        str(output.get("locator") or output.get("path") or "")
    )
    dependencies = _merge_materialization_dependencies(
        _parse_dependency(args.dependency), materialization
    )
    runner = ReviewRunner(
        review_root=workspace.review_dir,
        transcription=CandidateTranscriptionAdapter(
            model=_workspace_watch_policy(workspace).whisper_model
        ),
        watch=WatchSkillAdapter(),
        deterministic_qc=CheckpointQcRegistry(),
        workspace=workspace,
        clock=now_iso,
        watch_policy=_workspace_watch_policy(workspace),
    )
    return DeliveryService(workspace).prepare(
        candidate=candidate,
        master=args.master,
        dependencies=dependencies,
        materialization=materialization,
        materialization_path=args.materialization,
        review_runner=runner,
        transcript_options={"model": args.model},
        motion_review=getattr(args, "motion_review", None),
    )


def _deliver(args: argparse.Namespace) -> int:
    from avo.timeline.delivery import DeliveryService

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    service = DeliveryService(workspace)
    if args.deliver_command == "validate":
        result = service.validate_current()
    elif args.deliver_command == "approve":
        result = service.approve(actor=args.actor, reason=args.reason)
    elif args.deliver_command in {"adopt", "adopt-human-final"}:
        materialization = _load_json(args.materialization)
        dependencies = _merge_materialization_dependencies(
            _parse_dependency(args.dependency), materialization
        )
        result = service.adopt_existing(
            master=args.master,
            dependencies=dependencies,
            materialization=materialization,
            materialization_path=args.materialization,
            transcript_artifacts={
                suffix: getattr(args, f"transcript_{suffix}")
                for suffix in ("json", "txt", "md", "srt")
            },
            review_path=getattr(args, "review", None),
            human_final_disposition_path=getattr(args, "human_final_disposition", None),
        )
    else:
        result = _prepare_delivery(args, workspace)
    _emit(result)
    return 0


def _editlog(args: argparse.Namespace) -> int:
    from avo.editlog import EditlogError, refresh_editlog, resolve_editlog_raw_dir

    if args.editlog_command != "refresh":
        raise ValueError(f"unhandled editlog command: {args.editlog_command}")
    try:
        raw_dir = resolve_editlog_raw_dir(project=args.project, raw_dir=args.raw_dir)
        result = refresh_editlog(raw_dir)
    except EditlogError as exc:
        payload = {
            "ok": False,
            "code": exc.code,
            "message": exc.message,
            "path": None,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))
        return 3
    _emit(result, as_json=True)
    return 0


def _request(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot load proof request {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("proof request must be a JSON object")
    return value


def _proof_request_from_cmap(request, args, workspace):
    if not request.pop("fromCMap", False):
        return request
    from avo.timeline.initial_cut import initial_cut_proof_request

    if set(request) - {"output"}:
        raise ValueError("fromCMap accepts only an output contract")
    output_contract = request.get("output") or {}
    if set(output_contract) - {"frameRate", "width", "height", "audioSampleRate"}:
        raise ValueError("fromCMap output contains unsupported fields")
    return initial_cut_proof_request(
        workspace,
        iteration_id=args.iteration_id,
        output=args.output,
        frame_rate=output_contract["frameRate"],
        width=output_contract.get("width", 640),
        height=output_contract.get("height", 360),
        sample_rate=output_contract.get("audioSampleRate", 48000),
        sample_rate_probe=probe_audio_sample_rate,
    )


def _proof_status(args, workspace):
    from avo.timeline.materialize import (
        canonical_proof_media_inputs,
        proof_build_status,
    )
    from avo.timeline.proof_plan import ProofPlanCompiler
    from avo.timeline.source_verification import source_verification

    if not args.proof_plan:
        return {"status": "no-proof-plan-selected", "timeline": workspace.status()}
    plan = ProofPlanCompiler(workspace).load(args.proof_plan)
    overrides = _proof_media_inputs(args.media_input)
    if args.integrity == "fast":
        return {
            "status": "observation-only",
            "proofPlanHash": plan["proofPlanHash"],
            "sourceVerification": source_verification(
                workspace, plan=plan, overrides=overrides
            ),
            "microproofGateEvaluated": False,
            "readinessEvaluated": False,
            "nextAction": "use proof status --integrity strict for proof readiness",
        }
    media_inputs = canonical_proof_media_inputs(workspace, plan)
    media_inputs.update(overrides)
    result = proof_build_status(
        workspace=workspace,
        proof_plan=plan,
        media_inputs=media_inputs,
        microproof_gate=args.microproof_gate,
        render_port=create_timeline_render_port(),
    )
    return {
        **result,
        "integrity": {
            "requestedMode": "strict",
            "effectiveMode": "strict",
            "scope": "proof-readiness",
        },
    }


def _proof(args: argparse.Namespace) -> int:
    from avo.adapters.registry import default_proof_capability_registry
    from avo.timeline.component_instances import ComponentInstanceService
    from avo.timeline.generated_assets import GeneratedAssetService
    from avo.timeline.iterations import IterationLedgerService
    from avo.timeline.materialize import (
        canonical_proof_media_inputs,
        proof_build_status,
        render_proof_microproofs,
    )
    from avo.timeline.pipeline import TimelinePipeline
    from avo.timeline.proof_plan import ProofPlanCompiler, ProofPlanError

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    operation = args.proof_command
    if operation == "status":
        _emit(_proof_status(args, workspace))
        return 0
    if operation == "iteration-record":
        request = _request(args.request)
        result = IterationLedgerService(workspace).record_iteration(
            request.get("iteration") or request,
            actor=request.get("actor") or "avo.proof",
            reason=request.get("reason") or "record proof iteration",
            expected_head_hash=request.get("expectedHeadHash"),
        )
        ledger = result["ledger"]
        rework_counts = {
            "scopeChange": 0,
            "regressionOrCapability": 0,
            "externalOrSource": 0,
            "unknown": 0,
        }
        for item in ledger["reworkItems"]:
            origin = item.get("origin")
            if origin in {"user-scope-change", "creator-preference-refinement"}:
                rework_counts["scopeChange"] += 1
            elif origin in {
                "agent-reasoning-defect",
                "implementation-defect",
                "avo-capability-gap",
            }:
                rework_counts["regressionOrCapability"] += 1
            elif origin in {
                "source-limitation",
                "external-dependency-failure",
            }:
                rework_counts["externalOrSource"] += 1
            else:
                rework_counts["unknown"] += 1
        _emit(
            {
                "iterationId": result["iteration"]["iterationId"],
                "ledgerHash": ledger["ledgerHash"],
                "activeDecisionCount": sum(
                    item["status"] in {"active", "awaiting-human", "rejected"}
                    for item in ledger["decisions"]
                ),
                "reworkCount": len(ledger["reworkItems"]),
                "reworkCounts": rework_counts,
            }
        )
        return 0
    if operation == "component-scaffold":
        from avo.artcraft import guard_legacy_component_request

        request = _request(args.request)
        guard_legacy_component_request(request)
        gap = request.get("capabilityGap") or {}
        if gap.get("status") != "unsupported":
            raise ProofPlanError(
                "PROOF_CUSTOMIZATION_NOT_JUSTIFIED",
                "component scaffold requires an unsupported capability gap",
                "run proof plan preflight and attach its unsupported capability result",
            )
        _emit(ComponentInstanceService(workspace).scaffold(str(request["componentId"])))
        return 0
    if operation == "component-register":
        from avo.artcraft import guard_legacy_component_request

        request = _request(args.request)
        guard_legacy_component_request(request)
        if request.get("recordType") == "generated-asset":
            result = GeneratedAssetService(workspace).register(request["record"])
        else:
            service = ComponentInstanceService(workspace)
            instance = service.register(
                request.get("instance") or request,
                parameter_schema=request.get("parameterSchema"),
            )
            result = {"instance": instance}
            if request.get("adapterId"):
                result["implementationRef"] = service.implementation_reference(
                    instance["instanceId"],
                    adapter_id=str(request["adapterId"]),
                    kind=str(request.get("kind") or "project-component"),
                )
        _emit(result)
        return 0
    registry = default_proof_capability_registry()
    if operation == "plan":
        request = _proof_request_from_cmap(_request(args.request), args, workspace)
        for record in request.pop("capabilityImplementations", []):
            registry.register_record(record)
        request["iterationId"] = args.iteration_id
        request["renderProfile"] = args.profile
        output = dict(request.get("output") or {})
        output.setdefault("path", str(args.output))
        request["output"] = output
        _emit(ProofPlanCompiler(workspace, registry).compile(request))
        return 0
    compiler = ProofPlanCompiler(workspace, registry)
    plan = compiler.load(args.proof_plan)
    media_inputs = canonical_proof_media_inputs(workspace, plan)
    media_inputs.update(_proof_media_inputs(args.media_input))
    if operation == "microproof":
        _emit(
            render_proof_microproofs(
                workspace=workspace,
                proof_plan=plan,
                media_inputs=media_inputs,
                render_port=create_timeline_render_port().for_proof_plan(
                    workspace, plan
                ),
            )
        )
        return 0
    if operation == "build":
        if not args.microproof_gate:
            raise ProofPlanError(
                "PROOF_MICROPROOF_MISSING",
                "proof build requires an explicit current microproof gate",
                "run proof microproof and pass its immutable gate path",
                entity_ref=plan["proofPlanId"],
            )
        pipeline = TimelinePipeline(workspace)
        active = pipeline.active_candidate_snapshot()
        result = pipeline.build_proof_candidate(
            proof_plan=plan,
            microproof_gate=args.microproof_gate,
            media_inputs=media_inputs,
            render_port=create_timeline_render_port(),
            expected_active_snapshot_hash=(
                active["snapshotHash"] if active is not None else None
            ),
            retry=args.retry,
        )
        _emit(result)
        return 0
    if operation == "validate":
        _emit(
            proof_build_status(
                workspace=workspace,
                proof_plan=plan,
                media_inputs=media_inputs,
                render_port=create_timeline_render_port(),
            )
        )
        return 0
    raise ValueError(f"unhandled proof operation: {operation}")


def _proof_media_inputs(values: list[str]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for value in values:
        source_id, separator, locator = str(value).partition("=")
        if not separator or not source_id or not locator:
            raise ValueError("--media-input must use SOURCE_ID=PATH")
        result[source_id] = Path(locator)
    return result


def _still(args: argparse.Namespace) -> int:
    from avo.adapters.media.still_extract import StillExtractAdapter
    from avo.timeline.stills import StillExtractionService

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    frame_rate = None
    if args.frame_rate_num is not None or args.frame_rate_den is not None:
        if args.frame_rate_num is None or args.frame_rate_den is None:
            raise ValueError("frame rate requires both numerator and denominator")
        frame_rate = {"num": args.frame_rate_num, "den": args.frame_rate_den}
    result = StillExtractionService(workspace, adapter=StillExtractAdapter()).extract(
        purpose=args.purpose,
        source_id=args.source_id,
        source_time_num=args.source_time_num,
        source_time_den=args.source_time_den,
        program_frame=args.program_frame,
        frame_rate=frame_rate,
        candidate=args.candidate,
        candidate_frame=args.candidate_frame,
        candidate_state=args.candidate_state,
        candidate_sha256=args.candidate_sha256,
        side=args.side,
        decoded_frame_index=args.decoded_frame_index,
        color_policy=args.color_policy,
        width=args.width,
    )
    _emit(result)
    return 0


def _trim_parser(sub):
    trim = sub.add_parser("trim")
    trim_sub = trim.add_subparsers(dest="trim_command", required=True)
    for operation in ("analyze", "preview", "decide", "apply", "status"):
        item = trim_sub.add_parser(operation)
        _project_arg(item)
        if operation in {"preview", "decide", "apply", "status"}:
            item.add_argument("--proposal", type=Path, required=operation != "status")
        if operation in {"analyze", "decide"}:
            item.add_argument("--request", type=Path, required=operation == "decide")


def _trim(args: argparse.Namespace) -> int:
    from avo.adapters.registry import build_cutting_service
    from avo.timeline.command_handlers import CommandHandlers
    from avo.timeline.pipeline import TimelinePipeline

    workspace = TimelineWorkspace.from_project(
        args.project, video_id=args.video_id or None
    )
    request = _load_json(args.request) if getattr(args, "request", None) else None
    service = build_cutting_service(workspace, invocation=request)
    payload = {}
    if request is not None:
        payload["request"] = request
    if getattr(args, "proposal", None) is not None:
        payload["proposalRef"] = args.proposal
    if args.trim_command == "apply":
        payload["mutation"] = "cmap"
    result = CommandHandlers(
        TimelinePipeline(workspace), cutting_service=service
    ).execute("trim", args.trim_command, payload)
    _emit(result)
    return 3 if result["result"].get("status") in {"blocked", "fail"} else 0


def _run_cli(args: argparse.Namespace) -> int:
    if args.command == "timeline-export":
        from avo.timeline_export_cli import run as timeline_export_run

        return timeline_export_run(args)
    if args.command == "preparation":
        from avo.preparation_cli import run as preparation_run

        return preparation_run(args)
    if args.command == "sfx":
        from avo.sfx_cli import run as sfx_run

        return sfx_run(args)
    if args.command == "timeline-import":
        from avo.timeline_import_cli import run as timeline_import_run

        return timeline_import_run(args)
    if args.command == "organize":
        from avo.library_cli import run as library_run

        return library_run(args)
    if args.command in {"costs", "metrics"}:
        from avo.costs_cli import run as costs_run

        return costs_run(args)
    if args.command in {"direction", "briefstart"}:
        from avo.direction_cli import run as direction_run

        return direction_run(args)
    if args.command == "breathing":
        from avo.breathing import run as breathing_run

        return breathing_run(args)
    from avo.artcraft_cli import run as artcraft_run

    handlers = {
        "artcraft": artcraft_run,
        "trim": _trim,
        "pipeline": _pipeline,
        "timeline": _timeline,
        "sync": _sync_dispatch,
        "cmap": _cmap,
        "bmap": _bmap,
        "tracks": _tracks,
        "animation": _animation,
        "review": _review,
        "deliver": _deliver,
        "migrate-timeline": _migrate,
        "cleanup": _cleanup,
        "editlog": _editlog,
        "proof": _proof,
        "still": _still,
    }
    handler = handlers.get(args.command)
    if handler is None:
        raise ValueError(f"unhandled command: {args.command}")
    return handler(args)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run_cli(args)
    except Exception as exc:
        from avo.direction.rules import DirectionError

        if isinstance(exc, DirectionError):
            from avo.direction_cli import emit_error

            return emit_error(exc, args.command)
        if hasattr(exc, "to_dict") and callable(exc.to_dict):
            print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
            return 3
        if not isinstance(
            exc,
            (
                WorkspaceError,
                StoreError,
                LifecycleError,
                ValueError,
                RuntimeError,
            ),
        ):
            raise
        print(
            json.dumps(
                {
                    "code": "AVO-TL-011",
                    "message": str(exc),
                    "remediation": (
                        "run timeline status/validate and resolve the reported "
                        "dependency"
                    ),
                    "blocking": True,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
