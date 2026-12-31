# Controlled Recovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an explicitly approved retry path for interrupted read-only tasks while preserving the original interrupted batch, approvals, snapshots, and reserved costs.

**Architecture:** Keep `TaskScheduler.resume` unchanged for ordinary recovery. Add a host-only recovery-attempt preparation flow in `TaskCommands` that validates an interrupted read-only task, creates a new session/task identity, binds the exact candidate and snapshot, and routes execution through the existing plan, approval, ChatRunner, and backend layers. Store source links and attempt metadata in SQLite/session state; never replay old tool calls.

**Tech Stack:** Python 3.12+, existing ChatRunner, TaskScheduler, TaskCommands, ChatConversation, SQLiteStore, DockerBackend, unittest.

**Spec:** Recovery constraints and review criteria are recorded below; local execution evidence remains outside the repository.

## Global Constraints

- Preserve original interrupted records byte-for-byte at the evidence layer.
- Only read-only tasks may create a recovery attempt; write paths or `propose_patch` are rejected.
- Require fresh plan approval, task approval, and Docker/result approval where applicable.
- Bind candidate commit, read paths, and snapshot SHA-256 before and after approval.
- Never replay an old pending operation or refund unknown usage reservations.
- Use shared production command paths for CLI and TUI; do not hard-code evaluation ledger paths in product code.
- No network or Docker call occurs on missing, expired, or mismatched approval.

## Review Focus

- Interrupted task with unknown tool/output counters stays unchanged while a new attempt is created.
- Candidate drift, snapshot drift, dirty worktree, and approval-time race reject before model or Docker execution.
- A task with write paths or `propose_patch` cannot enter recovery-attempt flow.
- Expired or digest-mismatched plan approval creates no attempt and no calls.
- New attempt cost is reported separately while original unknown reservation remains accounted.

### Task 1: Define recovery-attempt evidence and validation

**Files:**
- Modify: `app/agent/tasks.py`
- Modify: `app/agent/persistence.py`
- Test: `tests/test_task_scheduler.py`
- Test: `tests/test_persistence.py`

**Interfaces:**
- Produce a validated recovery-attempt record with `attempt_id`, `source_session_id`, `source_task_id`, `source_snapshot_sha256`, `candidate_commit`, `plan_version`, `plan_digest`, and `status`.
- Reject write paths, patch tools, missing candidate binding, invalid snapshot hashes, and mismatched task/session identities.

- [ ] **Step 1: Write failing tests**
  - Add tests for accepted read-only interrupted evidence and rejection of write-capable tasks, candidate drift, malformed hashes, and source identity mismatch.
- [ ] **Step 2: Run focused tests**
  - Run `python -m unittest tests.test_task_scheduler tests.test_persistence -v`.
  - Expected: new validation tests fail before implementation.
- [ ] **Step 3: Implement validation**
  - Add the smallest dataclass/serialization helpers following existing `TaskSpec` and persistence validation patterns.
  - Keep original task batch immutable; save attempts as separate records linked by source IDs.
- [ ] **Step 4: Run focused tests**
  - Expected: all new validation tests pass; existing scheduler and persistence tests remain green.

### Task 2: Add host-only recovery-attempt preparation

**Files:**
- Modify: `app/agent/task_commands.py`
- Modify: `app/agent/conversation.py`
- Test: `tests/test_task_commands.py`

**Interfaces:**
- Add a host-only preparation method/command that accepts a source session/task and returns a new attempt preview without calling a model or backend.
- Add explicit execution method requiring `{source, attempt_id, version, digest}` and fresh approval.

- [ ] **Step 1: Write failing tests**
  - Verify preparation creates a new attempt ID and source link, leaves original state unchanged, and rejects non-read-only tasks.
  - Verify missing/expired/mismatched approval performs zero model/tool calls.
- [ ] **Step 2: Run focused tests**
  - Run `python -m unittest tests.test_task_commands -v`.
- [ ] **Step 3: Implement preparation and persistence hooks**
  - Reuse plan publication, `TaskSpec.restore`, `verify_worktree`, and snapshot capture.
  - Persist source links and attempt status through existing `ChatConversation`/`SQLiteStore` APIs.
- [ ] **Step 4: Run focused tests**
  - Expected: original interrupted state is unchanged and new attempt remains pending until approval.

### Task 3: Execute recovery attempts through existing scheduler/backend

**Files:**
- Modify: `app/agent/task_commands.py`
- Modify: `app/agent/chat.py`
- Test: `tests/test_task_commands.py`
- Test: `tests/test_task_scheduler.py`

**Interfaces:**
- Recovery execution consumes only an approved attempt identity and produces independent task evidence and operation IDs.
- Docker approval uses existing `run_tests` scope checks; no old operation ID is reused.

- [ ] **Step 1: Write failing tests**
  - Assert new read-only attempt can run with a fake model/backend after fresh approvals.
  - Assert old operation IDs are not replayed and candidate/snapshot checks run before execution.
- [ ] **Step 2: Run focused tests**
  - Run `python -m unittest tests.test_task_commands tests.test_task_scheduler -v`.
- [ ] **Step 3: Implement execution**
  - Build a new task/session from the validated attempt, invoke existing `/tasks run` machinery, and attach source metadata to the result.
  - Keep ordinary `resume` behavior and interrupted records unchanged.
- [ ] **Step 4: Run focused tests**
  - Expected: fake recovery attempt completes; race, drift, and capability tests fail closed.

### Task 4: Add reporting and end-to-end regression coverage

**Files:**
- Modify: `app/agent/task_metrics.py`
- Modify: `docs/ARCHITECTURE.md`
- Test: `tests/test_task_metrics.py`
- Test: `tests/test_task_commands.py`

**Interfaces:**
- Reports expose original attempt and recovery attempt separately, including reported/unknown cost, source links, candidate, and snapshot.

- [ ] **Step 1: Write failing tests**
  - Verify totals do not double-count source evidence and unknown reservations remain present.
  - Verify report status distinguishes `interrupted` source from completed recovery attempt.
- [ ] **Step 2: Run focused tests**
  - Run `python -m unittest tests.test_task_metrics tests.test_task_commands -v`.
- [ ] **Step 3: Implement report fields and architecture notes**
  - Reuse existing metric pricing and redaction; document that recovery is a new authorized attempt, not continuation of an in-flight model call.
- [ ] **Step 4: Run focused tests**
  - Run `python -m unittest tests.test_task_metrics tests.test_task_commands tests.test_task_scheduler tests.test_persistence -v`.
  - Expected: all pass.

### Task 5: Quality gate and external evidence

**Files:**
- Create outside repo: `<external-evidence-directory>/controlled-recovery-validation.json`

- [ ] **Step 1: Run repository checks**
  - Run `python scripts/quality_gate.py --report <external-evidence-directory>/controlled-recovery-quality.json` with an absolute report path outside the repository.
- [ ] **Step 2: Run targeted recovery scenario**
  - Use a fake model/backend only; verify zero calls before approval and preserved original evidence after recovery.
- [ ] **Step 3: Record evidence**
  - Record commit/worktree identity, test commands, approval IDs, source/attempt links, and any limitations in the external JSON.
- [ ] **Step 4: Stop before real paid/Docker execution**
  - Real model and Docker runs require their own plan, operation, and human approvals.

## Execution Handoff

Plan saved to `docs/superpowers/plans/2026-12-16-controlled-recovery.md`. Review the plan before implementation. Implementation should use the native execution method through the current session, with each task reviewed and tested before the next.


## Implementation status (2026-12-16)

Implemented using the existing dirty development checkout, preserving its prior changes. The metadata contract lives in app/agent/recovery_attempt.py; SQLite session JSON stores validated immutable source links without a schema migration. Source-record digest additionally binds the evidence. The scheduler durably saves read-only candidate/snapshot evidence before the first model request. A separate session hosts each new attempt; ordinary resume remains unchanged.

Shared TaskCommands exposes preparation and validates fresh approval, candidate, clean worktree, snapshot, source record, and a host budget reservation callback before dispatch. SQLite atomically consumes an attempt identity. Reports separate source metrics from the new attempt. Default terminals have no monetary budget callback and reject execution.

Final focused recovery suite: 11 tests passed, including fake test-backend approval flow. Earlier scheduler/commands/persistence regression run: 78 tests passed. Compile, Ruff and mypy passed. Full quality gate and external evidence are recorded outside the repository. Real paid-model/Docker acceptance is intentionally pending.
