# ADR 0003: one public evidence unit with internal ranges

- Status: accepted
- Date: 2026-09-01
- Decision owner: product owner
- Supersedes: the public-object shape in ADR 0002

## Context

A reviewed teaching event can rely on several separated moments in one source
video. Calling every moment a separate public clip made one video appear to
produce several independent evidence objects. It also caused shared fields such
as the visual observation to be repeated inside every clip, even when the text
described several moments together.

The product owner confirmed that the public mental model should be one evidence
unit for one reviewed teaching event in a video. Multiple time selections are
internal anchors, not separate public evidence items.

## Decision

1. A source video is one source identity. By default, one reviewed teaching
   event in that video exports as one public evidence unit. A video is split
   into several units only when a human deliberately creates unrelated teaching
   events.
2. Evidence boundary, modality, visual observation, viewing value, and watch
   focus are stored once on the public evidence unit.
3. The unit contains one or more ordered, non-overlapping `evidence_ranges`.
   Each range carries only its stable identity, start, end, and bounded
   transcript text. A range remains limited to 120 seconds and 500 characters.
4. Disjoint ranges are never flattened into a continuous interval. They may
   jointly support the one evidence unit without becoming separate citations.
5. The answer packet emits one evidence entry and one stable `Vn` label per
   evidence unit. Its internal ranges provide the exact places to watch.
6. Existing human approvals remain authoritative because this change removes a
   duplicated public representation; it does not alter approved transcript,
   source fact, domain judgment, projection ranges, or shared public wording.

## Consequences

- One source-backed teaching event appears once in an answer, even when users
  should inspect several moments.
- Shared visual wording cannot drift between duplicated range objects.
- Runtime consumers must read `evidence_ranges` instead of `evidence_clips`.
- ADR 0002 still explains why disjoint timing must be preserved, but its
  separate-public-clip object shape is no longer used.
