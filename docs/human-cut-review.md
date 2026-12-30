# Human acceptance of cut findings

Run `avo review run --checkpoint cut-proof --project <project> --materialization <record> --regression-result <result>`
for an active native cut. An eligible failure still returns exit code 5.
The output includes `humanCutReview.reviewHash` and `humanCutReview.eligibleFindings`.
The active candidate moves to `needs-human` after the transcript, review and
regression result are verified and bound. Inspect the findings in the saved
`reviewPath` before recording the creator's decision.

Keep the acceptance JSON inside the project. Record the creator's words and
the following fields.

- Set `decision` to `accept-cut-findings` and `actor` to the user type and ID.
- Bind `candidateSha256`, `revisionId`, and `reviewHash` to the reviewed bytes,
  current CMap and canonical content hash of the complete review.
- Match `reason` to the decision and document the inspected findings.
- Set `acceptedFindings` to the exact list of accepted references. Each contains
  `kind` and `findingHash`, the canonical SHA-256 of that finding. The creator
  must explicitly accept every eligible finding once. Partial, duplicate and
  additional references block approval.

Use `avo review decide --decision approved --project <project> --revision-id <revision> --review <reviewPath> --materialization <record> --actor <user> --reason <reason> --human-acceptance <acceptance> --regression-result <result>`.
Only completed Watch findings about pacing, editorial choices or continuity and
transcript gaps at cut boundaries qualify. Lineage, technical QC, sync, full
Watch coverage and regression checks must pass. The event scope records the
acceptance file digest. The immutable receipt at
`<timeline>/approvals/<event-scope>.json` preserves the decision, original file
path and fingerprint. Retain the original failed review and its artifacts.
The decision applies to this cut only.

For separate timelines in the same project, `timeline.reuseOriginalMicroproofs`
can reference the original run's encoded windows in `edit/timeline/microproofs`.
The original and variant gates must match, and the normal plan, preflight,
request and byte checks still apply. The default remains local to each timeline.
