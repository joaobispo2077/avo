# Cut process reference

CMap cuts always point directly to fingerprinted brute/raw source timestamps.
BMap cues always use the exact effective approved CMap output clock. A CMap
change stales BMap and requires deterministic rebase; raw/semantic anchors are
rebase hints only.

## Source-first rule

1. Log user notes in **source time** on the main camera file (`blocked_source_ranges`).
2. When the user reports a problem on a **proof render**, convert with  
   `python -m avo.edl_timeline map <edl.json> <seconds> --from output`  
   before editing ranges.
3. Inspect original audio, waveform, continuous VAD and observed aligned word
   edges. Locate complete attempts and protected holds before proposing cuts.
4. Commit the new raw-based CMap revision and render its generated cut output.
5. Only after exact CMap approval, author overlay/SFX timing in BMap
   **`cmap-output`** time. Preserve raw/transcript anchors only as rebase hints.

## Required artifacts (before human review)

| File | Purpose |
| --- | --- |
| `edit/timeline/cmap.json` | Raw-only immutable cuts and timestamp diffs |
| `edit/timeline/bmap.json` | Beats on the exact approved CMap output |
| `edit/edl.json` | Generated renderer projection; never editorial authority |

Generate docs:

```bash
python -m avo.edl_timeline write-docs edit/edl.json
```

## Agent pre-human gate (blocking)

Before writing `approval-gate.md` or asking the creator to watch:

1. **Canonical lineage/projection validation** — CMap is raw-only and the generated EDL hash is current. For the source-only cut proof, the native plan may exclude recorded stale maps from the previous cut. For a proof with inserts, BMap must still use the exact approved cut.
2. **Local speech evidence** — transcript timestamps locate searches. Original
   audio, acoustic space, observed word edges and encoded checks establish safe
   selections; fades cannot recover speech that was removed.
3. **`/avo.watch` (watch-skill)** on the proof with `--timestamps` at:
   - every range join (±2s),
   - every `blocked_source_ranges` mapped B-window,
   - every overlay `start_in_output`.
4. Review contextual previews before the full proof. Persist source-bound choices
   and reserve selection attempts before repair. After two automatic attempts,
   preserve uncertainty for human disposition instead of repeating indefinitely.

High watch-skill confidence **does not** skip this gate and **does not** replace
human approval (workflow §4b).

Audit every current join, including inherited selections. Two-frame islands,
restarts, clipped consonants, disconnected words and unexpected silence require
source/context evidence; duration alone never authorizes deletion. Preserve valid
interjections, short inserts, meaningful pauses, introduction cadence and quiz
response windows. Select complete equivalent retakes by corroborated delivery
quality rather than always choosing the last attempt. Substantive content reduction
requires its own explicit editorial approval.

## Common failure (this project)

Applying privacy cut at uncut **10:30–10:46** after removing **08:05–08:28**
cut the wrong speech (Xbox line) and left the wife segment at **B ~09:51–10:07**.
Always remap privacy cuts from the **current** proof timeline.

## Canonical CMap rule

CMap is the sole cut authority. Every revision is an immutable snapshot plus
stable-ID timestamp diff, and every kept segment points directly to a
fingerprinted brute/raw source in `raw-source` time. Review proxies are locators
only and require verified raw mapping. Never base a new CMap on a trimmed,
synchronized, rendered, or previously approved output.

`edit/edl.json`, cut-map Markdown, and proofs are generated projections. CMap
approval binds the exact revision hash and generated cut-output fingerprint.
A changed raw or sync fingerprint stales CMap and all descendants.

