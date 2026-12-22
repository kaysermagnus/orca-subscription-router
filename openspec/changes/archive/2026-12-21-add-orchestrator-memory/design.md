## Context

`add-phase-orchestration` owns authoritative task state in SQLite and builds
task-scoped briefs. This change layers long-term knowledge on top. It is
specified separately because consolidation, promotion and retrieval can only
be validated honestly against real executed tasks, not synthetic fixtures.

## Goals / Non-Goals

Remember verified lessons across tasks without becoming a second source of
truth. Do not store raw conversations, speculate into memory, share across
workspaces by default, or depend on any external service for correctness.

## Decisions

1. **One database, scoped rows.** Lessons live in the same coordinator SQLite
   database as task state, keyed by scope, scope identity and stable lesson
   ID. FTS5 indexes content for local retrieval and is rebuildable. Memory
   never lives only in Hindsight: the local row with its evidence reference
   is the canonical version, remote copies are derived indexes.
2. **Immutable expiry.** `expires_at` is stamped when an artifact is
   archived. Retention policy changes never rewrite existing stamps; they
   apply to future archives. Outcomes, decisions, evidence references and
   promoted lessons have no expiry.
3. **Promotion is explicit upward.** Consolidation may promote automatically
   only into repository scope. Workspace and global promotion is a user
   decision recorded with rationale. Withdrawal propagates to every scope the
   lesson reached, locally first, then remote cleanup; re-retention mints a
   new ID rather than resurrecting the old one.
4. **Recall is verification-first.** Hindsight (or FTS5) returns candidate
   IDs; each is resolved against the local row and excluded when withdrawn,
   superseded, stale-versioned, scope-mismatched or missing evidence.
   Generated reflections are never promoted to verified facts. When the
   adapter is enabled the local chain still always runs and the remote index
   augments it rather than replacing it: task-scope lessons are never
   published by design, and the mirror is eventually consistent, so a
   replacement architecture would make enablement silently reduce recall
   coverage. Candidates merge by lesson id with rank position as the
   relevance currency — ordinal and directionally coherent across sources
   where raw scores are not — and degradation is all-or-nothing within the
   remote augmentation, which never affects the local baseline.
5. **Fail closed on secrets.** Detection refuses retention and reports.
   No silent redaction: partial retention of secret-bearing content is worse
   than losing the lesson.

## Risks / Trade-offs

Workspace association is manual, so early cross-project sharing is limited;
that is the intended cost of isolation. Hindsight adds operational surface
(Docker or a service process); it stays strictly optional, and the acceptance
tests for consolidation and retrieval run against the stdlib-only path.

## Migration Plan

Implement after `add-phase-orchestration` execution is working. Existing task
databases gain memory tables through the same versioned migration mechanism.
Rollback means disabling recall: task execution is unaffected because memory
never authorizes anything.
