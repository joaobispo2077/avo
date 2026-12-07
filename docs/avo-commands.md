# AVO slash commands

Pipeline-shaped entry points for Cursor and compatible agents. Footage-editing commands need
**Provider** and **where the footage lives** (plain path or “this folder”); the
agent maps that to `rawDir` internally. Content authoring uses ProjectDir/Source.
Native preference inspection, global set/reset and standalone drawing utilities
need no footage project.

Install Cursor commands (from AVO repo root):

```bash
mkdir -p .cursor/commands
cp -r commands/avo .cursor/commands/
```

Windows:

```powershell
New-Item -ItemType Directory -Force -Path .cursor/commands/avo | Out-Null
Copy-Item -Recurse commands/avo/* .cursor/commands/avo/
```

Gateway skill (agent auto-load): [`agent-skills/avo-pipeline/SKILL.md`](../agent-skills/avo-pipeline/SKILL.md)

Spoken alias: **`/avo --help`** → `/avo.help`

---

## Native motion commands

These are native operations under the existing animation/pipeline groups.
Installed prefix: `avo cli`. Checkout prefix: `python -m avo.cli`.
Paths are absolute; `--json` is available.

| Native operation | Arguments |
| --- | --- |
| `animation engine-show` | Optional `--project <avo.project.json>`, `--provider <slug>`, `--motion-engine hyperframes\|remotion\|code-drawn` |
| `animation engine-set` | `--scope global\|provider\|project --engine <id>`; provider/project scope requires its exact target |
| `animation engine-reset` | `--scope global\|provider\|project`; same target rules |
| `animation runtime-install` | `--engine code-drawn`, optional `--brush`; explicit provisioning |
| `animation code-drawn-scaffold` | `--destination <new-dir> --route canvas\|svg\|brush --width <int> --height <int> --fps <num/den> --frames <int>`; opaque needs `--background-color '#121212'` (example explicit color), or choose `--background transparent` |
| `animation code-drawn-check` | `--composition <composition.json>`, optional `--input-lock <existing-lock>` / `--output-lock <new-lock>` |
| `animation code-drawn-snapshot` | `--composition <composition.json> --frame <index> --output <new.png>`, optional `--input-lock <lock>` |
| `animation code-drawn-render` | `--composition <composition.json> --input-lock <lock> --output <new.mkv>` |
| `pipeline run` | `--project <avo.project.json>`, optional `--motion-engine <id>` / `--new-request` |
| `sync source-check` | `--project <avo.project.json>`, optional repeatable `--source-id`, `--integrity fast\|strict` |
| `proof status` | `--project <avo.project.json>`, optional `--proof-plan <ref>`, `--integrity fast\|strict`. Fast is observational only. |
| `animation author` | `--project <avo.project.json> --strategy <json> --actor <actor> --reason <reason>`, optional `--motion-engine <id>` agreeing with source `framework` |

IDs are exactly `hyperframes`, `remotion`, `code-drawn`. HyperFrames is the
built-in default; Remotion currently reports an unsupported adapter. Canvas,
SVG and brush are drawing routes. There are no new dotted per-engine slash commands.

No footage/provider is required for global preferences:

```bash
avo cli animation engine-show --json
avo cli animation engine-set --scope global --engine code-drawn --json
avo cli animation engine-reset --scope global --json
```

Resolution is invocation > project > provider/channel > global > built-in default.
Readiness is separate. A recorded request survives resume; `--new-request`
refreshes that context without resetting editorial lifecycle. Defaults cannot
rewrite existing animation. Explicit different source authoring uses existing
revision/invalidation services, never automatic conversion. See the
[portable selection guide](../agent-skills/avo-pipeline/references/code-drawn/selection.md)
and [advanced guide index](code-drawn-motion.md).

## Command index

### Discovery

| Command | Purpose |
| ------- | ------- |
| `/avo.help` | Master command index ([source](../commands/avo/help.md)) |
| `/avo.organize` | Visual folder review, searchable footage, approved moves and bounded local transcription ([guide](library-organize.md), [source](../commands/avo/organize.md)) |
| `/avo.docs` | Route to topic docs ([source](../commands/avo/docs.md)) |
| `/avo.issues` | Prepare GitHub issue with environment context ([source](../commands/avo/issues.md)) |
| `/avo.supporters` | Sponsor links + backlog policy ([source](../commands/avo/supporters.md)) |
| `/avo.creators` | Creators showcase ([source](../commands/avo/creators.md)) |

### Guidelines

| Command | Purpose |
| ------- | ------- |
| `/avo.guidelines --youtube` | YouTube format diagnosis + playbooks ([source](../commands/avo/guidelines.md)) |
| `/avo.guidelines --eq` | Audio EQ, restoration, loudness |
| `/avo.guidelines --breathing` | Opt-in dialogue breathing policies |
| `/avo.guidelines --tiktok` | TikTok vertical short-form |
| `/avo.guidelines --shorts` | YouTube Shorts |
| `/avo.format` | Format diagnosis before edit ([source](../commands/avo/format.md)) |

### Pipeline

| Command | Purpose |
| ------- | ------- |
| `/avo.pipeline` | Full pipeline with Footage, SFX, B-roll, Music ([source](../commands/avo/pipeline.md)) |
| `/avo.trim` | Transcribe + cut only ([source](../commands/avo/trim.md)) |
| `/avo.voiceover` | Lite concat + external VO, no motion ([source](../commands/avo/voiceover.md)) |
| `/avo.transcribe` | Transcribe only, no cut ([source](../commands/avo/transcribe.md)) |
| `/avo.sync` | Audio sync diagnosis ([source](../commands/avo/sync.md)) |
| `/avo.sound` | Noise reduction, mix, SFX/Music ([source](../commands/avo/sound.md)) |
| `/avo.sound create` | Creative SFX brief ([reference](../agent-skills/avo-pipeline/references/sound-create.md)) |
| `/avo.audit` | Scoped QC ([source](../commands/avo/audit.md)) |
| `/avo.motion` | Motion with selected engine (HyperFrames default) ([source](../commands/avo/motion.md)) |
| `/avo.captions` | Embedded captions after overlays ([source](../commands/avo/captions.md)) |
| `/avo.watch` | Full watch-skill LOOP ([source](../commands/avo/watch.md)) |

### Motion & composition

| Command | Purpose |
| ------- | ------- |
| `/avo.framework` | Motion engine/preference intake ([source](../commands/avo/framework.md)) |
| `/avo.motion-graphics` | Short motion graphic ([source](../commands/avo/motion-graphics.md)) |
| `/avo.general` | Custom composition with selected engine ([source](../commands/avo/general.md)) |
| `/avo.remotion-port` | Remotion → HyperFrames port ([source](../commands/avo/remotion-port.md)) |
| `/avo.screencast` | Screencast + oversized cursor ([source](../commands/avo/screencast.md)) |

### Format orchestrators

| Command | Purpose |
| ------- | ------- |
| `/avo.shorts` | Orchestrated YouTube Shorts workflow ([source](../commands/avo/shorts.md)) |

`/avo.shorts` batch mode persists a request and immutable plan, then exposes
`validate`, `resolve`, `build --stage proof`, `qc`, `status`, and `promote` via
`python -m avo.shorts`. Select the engine before graphics generation and verify
that native path supports it; a standalone drawing render is not proof of
canonical Shorts integration. HyperFrames remains the default compatible adapter;
unsupported kits/operations block without fallback. Do not hand-edit generated
composition state.
| `/avo.reframe` | Vertical clip from long-form master ([source](../commands/avo/reframe.md)) |
| `/avo.podcast-clip` | Podcast / interview clip extraction ([source](../commands/avo/podcast-clip.md)) |
| `/avo.trailer` | Teaser / trailer from long-form master ([source](../commands/avo/trailer.md)) |
| `/avo.talking-head` | Talking-head graphic overlays ([source](../commands/avo/talking-head.md)) |

### Upload prep

| Command | Purpose |
| ------- | ------- |
| `/avo.chapters` | YouTube chapters from final transcript ([source](../commands/avo/chapters.md)) |
| `/avo.thumbnail` | Thumbnail candidate stills ([source](../commands/avo/thumbnail.md)) |
| `/avo.end-screen` | End-screen safe zone checklist ([source](../commands/avo/end-screen.md)) |

### QC & deliver

| Command | Purpose |
| ------- | ------- |
| `/avo.rights` | Rights and SOURCE-LOG audit ([source](../commands/avo/rights.md)) |
| `/avo.audio-qc` | Master loudness / true peak QC ([source](../commands/avo/audio-qc.md)) |
| `/avo.color` | Color / evidence QC ([source](../commands/avo/color.md)) |
| `/avo.grade` | Creative grade during edit ([source](../commands/avo/grade.md)) |
| `/avo.retention` | Retention diagnosis (no render) ([source](../commands/avo/retention.md)) |
| `/avo.animation-qc` | Motion render QC before composite ([source](../commands/avo/animation-qc.md)) |
| `/avo.audit` | Scoped QC window ([source](../commands/avo/audit.md)) |
| `/avo.deliver` | Full master QC + delivery manifest ([source](../commands/avo/deliver.md)) |

### Content (non-footage)

| Command | Purpose |
| ------- | ------- |
| `/avo.pr-video` | GitHub PR → explainer video ([source](../commands/avo/pr-video.md)) |
| `/avo.changelog-video` | Changelog → branded video ([source](../commands/avo/changelog-video.md)) |
| `/avo.explainer` | Article → faceless explainer ([source](../commands/avo/explainer.md)) |
| `/avo.slideshow` | Slide outline → supported video/deck workflow ([source](../commands/avo/slideshow.md)) |
| `/avo.launch` | Product launch video ([source](../commands/avo/launch.md)) |
| `/avo.music-video` | Music → visual video ([source](../commands/avo/music-video.md)) |
| `/avo.beat-edit` | Beat-synced insert edit ([source](../commands/avo/beat-edit.md)) |
| `/avo.figma` | Figma import ([source](../commands/avo/figma.md)) |
| `/avo.media` | Media catalog router ([source](../commands/avo/media.md)) |

Use `ProjectDir` + `Source` instead of footage paths — see [Shared arguments](#shared-arguments).

### Install & maintenance

| Command | Purpose |
| ------- | ------- |
| `/avo.update` | Refresh AVO from GitHub; full skills + toolchain sync; preserves your providers ([source](../commands/avo/update.md)) |
| `/avo.provider` | Create or configure a provider — brand, manifest, scope ([source](../commands/avo/provider.md)) |

Skill: [`avo-provider`](../agent-skills/avo-provider/SKILL.md) · Concept: [`docs/providers.md`](providers.md)

### Post-master ops

| Command | Purpose |
| ------- | ------- |
| `/avo.telemetry` | Disk/progress/ETA report ([source](../commands/avo/telemetry.md)) |
| `/avo.learndown` | ai-memory consolidation + draft wrap ([source](../commands/avo/learndown.md)) |
| `/avo.cleanup` | Preserved-set cleanup + final wrap + stats record ([source](../commands/avo/cleanup.md)) |
| `/avo.stats` | Local aggregate metrics ([source](../commands/avo/stats.md)) |
| `/avo.models` | Inspect catalog pins and resolved sources ([source](../commands/avo/models.md)) |

Shipped command files: [`../commands/avo/`](../commands/avo/) (58 commands)

---

## Shared arguments

```text
Provider: my-channel
The footage is at C:/Videos/my-edit
Footage: C:/Videos/my-edit/raw/main.mp4
SFX: D:/assets/sfx/
B-roll: D:/assets/broll/
Music: D:/assets/music/
from: 9:30
to: 9:35
ProjectDir: /path/to/animation-project
Motion engine: code-drawn
Source: https://github.com/owner/repo/pull/123
```

Say **this folder** when you already opened the footage directory in Cursor.
Power users may still write `rawDir: /abs/path`.

Full schema: [`../agent-skills/avo-pipeline/references/arguments.md`](../agent-skills/avo-pipeline/references/arguments.md)

---

## Quick examples

**Help:**

```text
/avo.help
```

**Guidelines before a review:**

```text
/avo.guidelines --youtube
Provider: my-gaming-channel
The footage is at C:/Videos/review-001
```

**Transcribe only:**

```text
/avo.transcribe
Provider: my-channel
The footage is at C:/Videos/review
Footage: C:/Videos/review/raw/take.mp4
```

**Review a footage library before organizing:**

```text
/avo.organize
Provider: my-channel
The footage is at D:/Footage/library
```

Default: inventory and visual/text folder proposal. Include subfolders explicitly; source moves and local batch transcription need exact prepared-packet approval. See [library organization](library-organize.md) for native operations, search, resource controls and acceptance status.

**Full pipeline:**

```text
/avo.pipeline
Provider: my-channel
The footage is at C:/Videos/review
Footage: C:/Videos/review/raw/take.mp4
SFX: D:/assets/sfx/
Music: D:/assets/music/
```

**After master approved:**

```text
/avo.learndown
Provider: my-channel
The footage is at C:/Videos/review

/avo.cleanup
The footage is at C:/Videos/review

/avo.stats
```

**Captions on approved edit:**

```text
/avo.captions
Provider: my-channel
The footage is at C:/Videos/review
identity: anchor
```

**Shorts (native vertical):**

```text
/avo.shorts
Provider: my-channel
The footage is at C:/Videos/short-001
identity: anchor
```

**Deliver before upload:**

```text
/avo.rights
Provider: my-channel
The footage is at C:/Videos/review

/avo.audio-qc
Provider: my-channel
The footage is at C:/Videos/review
Footage: edit/masters/20260801-review-master-v001.mp4

/avo.deliver
Provider: my-channel
The footage is at C:/Videos/review
```

---

Pipeline detail: [`avo-workflow.md`](avo-workflow.md) · Canonical rules: [`../AGENTS.md`](../AGENTS.md)

## Knowing where you are

Every `/avo.*` response ends with the same compact orientation block: active
workflow, current declared step and status, next declared step, and the next
expected update or exact user action. Durable project artifacts—not chat
memory—decide the reported state. See
[`avo-agent-step-status.md`](avo-agent-step-status.md) for resume, approval,
blocker, completion, and prompt-authoring rules.

## Canonical proof and review commands

`/avo.pipeline` compiles the current canonical JSON state into an immutable
ProofPlan, reports preflight blockers, selects historical-risk microproofs, and
only permits the full build after their exact gate passes. Proof status reports
the active CandidateSnapshot rather than combining paths, hashes, transcripts,
reviews, or approvals from different revisions.

`/avo.watch` reviews the exact candidate under an explicit model capability and
context budget. It reports sampled and deterministic coverage honestly and
routes uncertain findings to precise human-review windows.

`/avo.learndown` exports the final iteration taxonomy and prevention rules. A
provider animation component is proposed and approved separately; reuse creates
a fresh project-local ComponentInstance with new parameters, assets, timing,
rights evidence, review, and approval.

`/avo.thumbnail` extracts a deterministic frame from a source, program time, or
candidate. Cut-boundary side, anomalous VFR frame index, display geometry, and
HDR color policy must be explicit whenever inference would be ambiguous.

## Recorded video costs

Use /avo.costs (/avo.metrics alias) during editing or with --history after completion. Learndown and cleanup automatically display saved cost/token summaries with coverage and cutoff. Model/service switches preserve original usage attribution. [Collection, fallbacks and pricing disclosures](video-cost-transparency.md).
