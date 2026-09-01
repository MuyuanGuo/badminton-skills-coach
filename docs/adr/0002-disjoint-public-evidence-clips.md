# ADR 0002: disjoint public evidence clips

- Status: superseded by ADR 0003
- Date: 2026-08-31
- Decision owner: product owner
- Supersedes: the single-window assumption in the initial M1 publication shape

## Context

A source-verified teaching event may intentionally reference the complete formal
transcript. One approved claim can still depend on two separated moments in that
event. Treating their outer bounds as one continuous public window misrepresents
the evidence, while splitting the complete transcript into size-limited chunks
would leak material that the claim does not need.

The second vertical-slice source exposed this case: the frame-height explanation
and the force-timing demonstration are separated by more than one minute, but
both support the approved bounded diagnosis.

## Decision

1. The private teaching event keeps its complete, source-verified transcript
   window.
2. The sanitized publication stores one or more ordered, non-overlapping
   `evidence_clips` for that event. Every clip is limited to 120 seconds and 500
   characters.
3. A bounded event can project to one clip automatically. An event that exceeds
   either public limit requires a separate `publication_projection` entity.
4. Automated systems may create a projection draft. Only a human reviewer may
   approve it. The approved projection is fingerprint-bound to the current
   teaching event and becomes stale when that event changes.
5. Segment identifiers and unselected transcript text remain private. Public
   runtime packets expose only clip times, bounded text, modality, and approved
   visual observations.

## Consequences

- Disjoint evidence is never presented as a continuous timestamp range.
- A published claim can remain unavailable to shadow runtime until its required
  projection is approved; `published` alone is not sufficient when the private
  event exceeds public limits.
- The v3 runtime and answer packet consume `evidence_clips` instead of one flat
  `start_ms` / `end_ms` / `evidence_text` tuple.
- A draft projection cannot make a claim exportable, and an automated reviewer
  cannot approve one.
